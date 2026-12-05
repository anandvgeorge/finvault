from contextlib import closing
from datetime import datetime
from pathlib import Path
import sqlite3
from typing import Annotated, Literal

from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi import FastAPI, HTTPException, Path as PathParameter, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from finvault.analysis import daily_average, daily_expense_excluded_categories, elapsed_calendar_days, summarize_groups
from finvault.api.filters import Months, Period, Years, transaction_date_filter
from finvault.api.transactions import IST, CommentUpdate, ManualTransactionCreate
from finvault.backfill_categories import apply_categories, calendar_month, preview_categories
from finvault.categories import CategoryConfigError, CategoryStore, TomlCategoryStore
from finvault.category_matching import KeywordCategoryMatcher
from finvault.database.database import Database, ManualTransactionsUnavailable
from finvault.models.category import Category, CategoryId, CategorySettings
from finvault.models.transaction import Transaction
from finvault.runtime import RuntimeInfo

app = FastAPI()
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")

database = Database()
category_store: CategoryStore = TomlCategoryStore()
runtime_info = RuntimeInfo(Path(__file__).resolve().parents[3])


@app.get("/settings/status")
def get_system_status(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return {**database.runtime_status(), "commit_id": runtime_info.commit_id}


class CategoryUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: CategoryId | None


def category_settings() -> CategorySettings:
    try:
        return category_store.load()
    except CategoryConfigError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error


@app.get("/categories", response_model=list[Category])
def get_categories():
    """Public catalog for transaction dropdowns; never includes keyword rules."""
    return list(category_settings().categories)


@app.get("/categories/catalog")
def get_category_catalog(response: Response):
    """Category picker structure only; private keyword rules are excluded."""
    response.headers["Cache-Control"] = "no-store"
    settings = category_settings()
    return {
        "categories": settings.categories,
        "groups": settings.groups,
        "category_groups": settings.category_groups,
    }


@app.get("/settings/categories", response_model=CategorySettings)
def get_category_settings():
    return category_settings()


@app.put("/settings/categories", response_model=CategorySettings)
def save_category_settings(settings: CategorySettings):
    try:
        category_store.save(settings)
    except CategoryConfigError as error:
        raise HTTPException(status_code=503, detail=str(error)) from error
    return settings


class BackfillRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    month: str | None = None
    source_categories: list[CategoryId | None] = Field(default_factory=lambda: [None], min_length=1, max_length=501)

    @field_validator("month")
    @classmethod
    def valid_month(cls, value):
        return calendar_month(value) if value is not None else None


@app.post("/settings/categories/backfill/{action}")
def backfill_category_settings(
    action: Literal["preview", "apply"], request: BackfillRequest, response: Response,
):
    """Run saved rules on stored transactions, optionally replacing assignments."""
    response.headers["Cache-Control"] = "no-store"
    settings = category_settings()
    known = {category.id for category in settings.categories}
    if any(category is not None and category not in known for category in request.source_categories):
        raise HTTPException(status_code=422, detail="Choose source categories from your saved settings.")
    matcher = KeywordCategoryMatcher(settings)
    mode = "ro" if action == "preview" else "rw"
    uri = database.db_path.resolve().as_uri() + f"?mode={mode}"
    try:
        # A separate connection keeps a bulk update's transaction independent
        # of dashboard requests. URI modes also refuse a missing database.
        with closing(sqlite3.connect(uri, uri=True, timeout=10)) as connection:
            preview = preview_categories(connection, matcher, month=request.month, source_categories=request.source_categories)
            updated = apply_categories(connection, preview.proposals) if action == "apply" else None
    except sqlite3.Error:
        raise HTTPException(status_code=503, detail="Could not read or update categories. Try again.") from None
    return {
        "month": request.month,
        "source_categories": request.source_categories,
        "considered": preview.considered,
        "matched": preview.matched,
        "changes": len(preview.proposals),
        "proposals": [
            {"id": proposal.transaction_id, "date": proposal.transaction_date[:10],
             "previous_category": proposal.previous_category, "category": proposal.category}
            for proposal in preview.proposals
        ] if action == "preview" else [],
        "unmatched": preview.unmatched,
        "missing_body": preview.missing_body,
        "unsupported_type": preview.unsupported_type,
        "updated": updated,
        "skipped": len(preview.proposals) - updated if updated is not None else 0,
    }


@app.get("/")
def dashboard():
    return FileResponse(
        Path(__file__).parent / "static" / "index.html"
    )


@app.get("/settings")
def settings_page():
    return FileResponse(Path(__file__).parent / "static" / "settings.html")


@app.get("/analysis")
def analysis_page():
    return RedirectResponse("/#overview-heading")


@app.get("/years")
def get_years() -> list[int]:
    """Return years represented by transactions, newest first."""
    cursor = database.connection.execute(
        """
        SELECT DISTINCT substr(transaction_date, 1, 4) AS year
        FROM transactions
        ORDER BY year DESC
        """
    )
    return [int(row[0]) for row in cursor.fetchall()]


@app.get("/overview")
def get_overview(
    period: Period = "all",
    years: Years = None,
    months: Months = None,
):
    """Return selected totals and average daily expense through today."""
    where, parameters = transaction_date_filter(period, years, months)
    today = datetime.now(IST).date()
    try:
        settings = category_store.load()
    except CategoryConfigError:
        # The other overview totals are available without category settings.
        settings = None
    excluded_categories = sorted(daily_expense_excluded_categories(settings))
    excluded_placeholders = ", ".join("?" for _ in excluded_categories)
    cursor = database.connection.execute(
        f"""
        SELECT
            SUM(CASE WHEN transaction_type = 'debit'
                THEN CAST(amount AS REAL) ELSE 0 END) AS total_debits,

            SUM(CASE WHEN transaction_type = 'credit'
                THEN CAST(amount AS REAL) ELSE 0 END) AS total_credits,

            SUM(CASE
                WHEN transaction_type = 'credit'
                THEN CAST(amount AS REAL)
                WHEN transaction_type = 'debit'
                THEN -CAST(amount AS REAL)
                ELSE 0
            END) AS net_cashflow,

            SUM(CASE
                WHEN transaction_type = 'debit'
                AND source = 'UPI'
                THEN CAST(amount AS REAL) ELSE 0
            END) AS upi_debits,

            SUM(CASE
                WHEN transaction_type = 'debit'
                AND source = 'Credit card'
                THEN CAST(amount AS REAL) ELSE 0
            END) AS credit_card_debits,

            SUM(CASE WHEN transaction_type = 'debit'
                AND substr(transaction_date, 1, 10) <= ?
                AND COALESCE(category, '') NOT IN ({excluded_placeholders})
                THEN CAST(amount AS REAL) ELSE 0 END) AS elapsed_expenses,
            substr(MIN(transaction_date), 1, 10) AS first_transaction_day,
            date('now') AS legacy_calendar_day

        FROM transactions

        WHERE {where}
        """,
        [today.isoformat(), *excluded_categories, *parameters],
    )

    row = cursor.fetchone()
    elapsed_expenses, first_transaction_day, legacy_calendar_day = row[5:]
    daily_expense = None
    if settings is not None:
        days = elapsed_calendar_days(
            today=today, period=period, years=years, months=months,
            first_transaction_day=first_transaction_day, legacy_calendar_day=legacy_calendar_day,
        )
        daily_expense = daily_average(elapsed_expenses or 0, days)

    return {
        "total_debits": row[0] or 0,
        "total_credits": row[1] or 0,
        "net_cashflow": row[2] or 0,
        "average_daily_expense": daily_expense,
        "upi_debits": row[3] or 0,
        "credit_card_debits": row[4] or 0,
    }


@app.get("/analysis/summary")
def get_analysis_summary(
    response: Response,
    period: Period = "all",
    years: Years = None,
    months: Months = None,
):
    """Group selected transactions using current settings, with exact decimal strings."""
    response.headers["Cache-Control"] = "no-store"
    where, parameters = transaction_date_filter(period, years, months)
    settings = category_settings()
    today = datetime.now(IST).date()
    cursor = database.connection.execute(
        f"""
        SELECT category, transaction_type, amount, substr(transaction_date, 1, 10), date('now')
        FROM transactions WHERE {where} ORDER BY category
        """,
        parameters,
    )
    return summarize_groups(cursor, settings, today=today, period=period, years=years, months=months)


@app.get("/transactions")
def get_transactions(
    period: Period = "all",
    years: Years = None,
    months: Months = None,
):
    """Return rows for the same calendar selection accepted by /overview."""
    where, parameters = transaction_date_filter(period, years, months)
    cursor = database.connection.execute(
        f"""
        SELECT
            id,
            transaction_date,
            amount,
            currency,
            transaction_type,
            merchant,
            account,
            source,
            reference,
            category,
            email_id IS NULL,
            comment
        FROM transactions
        WHERE {where}
        ORDER BY transaction_date DESC
        """,
        parameters,
    )

    rows = cursor.fetchall()

    return [
        {
            "id": row[0],
            "transaction_date": row[1],
            "amount": row[2],
            "currency": row[3],
            "transaction_type": row[4],
            "merchant": row[5],
            "account": row[6],
            "source": row[7],
            "reference": row[8],
            "category": row[9],
            "is_manual": bool(row[10]),
            "comment": row[11],
        }
        for row in rows
    ]


@app.post("/transactions", status_code=201)
def create_manual_transaction(entry: ManualTransactionCreate, response: Response):
    """Add a manual INR transaction. Naive date/times are interpreted as IST."""
    response.headers["Cache-Control"] = "no-store"
    if entry.category is not None and entry.category not in {category.id for category in category_settings().categories}:
        raise HTTPException(status_code=422, detail="Unknown category")
    try:
        transaction_id = database.create_manual_transaction(Transaction(**entry.model_dump()))
    except ManualTransactionsUnavailable:
        raise HTTPException(status_code=409, detail="This database needs the manual-entry update before transactions can be added.") from None
    except sqlite3.Error:
        raise HTTPException(status_code=503, detail="Could not save the transaction. Try again.") from None
    return {"id": transaction_id, **entry.model_dump(mode="json"), "is_manual": True}


@app.delete("/transactions/{transaction_id}")
def delete_manual_transaction(transaction_id: Annotated[int, PathParameter(gt=0)], response: Response):
    """Email-based transactions are protected even for direct API requests."""
    response.headers["Cache-Control"] = "no-store"
    try:
        result = database.delete_manual_transaction(transaction_id)
    except sqlite3.Error:
        raise HTTPException(status_code=503, detail="Could not delete the transaction. Try again.") from None
    if result == "protected":
        raise HTTPException(status_code=409, detail="Only manually entered transactions can be deleted.")
    if result == "missing":
        raise HTTPException(status_code=404, detail="Transaction not found")
    return {"id": transaction_id, "deleted": True}


@app.patch("/transactions/{transaction_id}/category")
def update_transaction_category(
    transaction_id: Annotated[int, PathParameter(gt=0)],
    update: CategoryUpdate,
):
    """Save a category for one transaction; null clears its category."""
    if update.category is not None and update.category not in {category.id for category in category_settings().categories}:
        raise HTTPException(status_code=422, detail="Unknown category")
    if not database.update_transaction_category(transaction_id, update.category):
        raise HTTPException(status_code=404, detail="Transaction not found")
    return {"id": transaction_id, "category": update.category}


@app.patch("/transactions/{transaction_id}/comment")
def update_transaction_comment(
    transaction_id: Annotated[int, PathParameter(gt=0)],
    update: CommentUpdate,
    response: Response,
):
    response.headers["Cache-Control"] = "no-store"
    try:
        found = database.update_transaction_comment(transaction_id, update.comment)
    except sqlite3.Error:
        raise HTTPException(status_code=503, detail="Could not save the comment. Try again.") from None
    if not found:
        raise HTTPException(status_code=404, detail="Transaction not found")
    return {"id": transaction_id, "comment": update.comment}
