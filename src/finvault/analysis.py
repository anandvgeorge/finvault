"""Read-only summaries using the current category-to-group assignments."""

from calendar import monthrange
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from finvault.models.category import CategorySettings


def daily_expense_excluded_categories(settings: CategorySettings | None) -> set[str]:
    """Identify investment and lending categories, including members of those groups."""
    excluded = {"investment", "investments", "lend"}
    if settings is None:
        return excluded
    excluded_groups = {
        group.id for group in settings.groups
        if group.id in excluded or group.label.casefold() in excluded
    }
    return excluded | {
        category.id for category in settings.categories
        if category.label.casefold() in excluded or settings.category_groups.get(category.id) in excluded_groups
    }


def elapsed_calendar_days(
    *,
    today: date,
    period: str,
    years: list[int] | None,
    months: list[str] | None,
    first_transaction_day: str | None,
    legacy_calendar_day: str,
) -> int:
    """Count selected calendar days up to and including today."""
    if not years and period != "all":
        # The legacy SQL filters use the current UTC month or year.
        years = [int(legacy_calendar_day[:4])]
        months = [legacy_calendar_day[:7]] if period == "month" else None
    if years:
        return _selected_calendar_days(years, months, today)
    if first_transaction_day is None:
        return 0
    return max(0, (today - date.fromisoformat(first_transaction_day)).days + 1)


def daily_average(amount: Decimal | float, days: int) -> Decimal | float | None:
    return round(amount / days, 2) if days > 0 else None


def _selected_calendar_days(years: list[int], months: list[str] | None, today: date) -> int:
    month_starts = {date.fromisoformat(f"{month}-01") for month in months or []}
    full_years = set(years) - {start.year for start in month_starts}
    year_days = sum(
        (min(date(year, 12, 31), today) - date(year, 1, 1)).days + 1
        for year in full_years if year <= today.year
    )
    month_days = sum(
        (min(start.replace(day=monthrange(start.year, start.month)[1]), today) - start).days + 1
        for start in month_starts if start <= today
    )
    return year_days + month_days


@dataclass
class _Totals:
    debits: Decimal = Decimal("0.00")
    credits: Decimal = Decimal("0.00")
    count: int = 0

    def add(self, amount: Decimal, transaction_type: str) -> None:
        if transaction_type == "debit":
            self.debits += amount
        elif transaction_type == "credit":
            self.credits += amount
        else:
            raise ValueError("Unknown transaction type")
        self.count += 1

    def as_dict(self) -> dict:
        # Decimal strings preserve the stored monetary precision in JSON.
        return {
            "total_debits": format(self.debits, "f"),
            "total_credits": format(self.credits, "f"),
            "transaction_count": self.count,
        }


def summarize_groups(
    rows: Iterable[tuple[str | None, str, str, str, str]],
    settings: CategorySettings,
    *,
    today: date,
    period: str,
    years: list[int] | None,
    months: list[str] | None,
) -> dict:
    """Account for each transaction row exactly once.

    Configured groups and independent categories retain their config order,
    including empty ones. Removed category IDs stay visible as independent
    entries; they are distinct from genuinely uncategorized transactions.
    """
    totals, uncategorized = _Totals(), _Totals()
    groups = {group.id: _Totals() for group in settings.groups}
    income_group = settings.resolved_income_group
    elapsed_amounts = dict.fromkeys(groups, Decimal(0))
    today_key = today.isoformat()
    # A legacy selection with no rows still has elapsed days and zero amounts.
    legacy_calendar_day = today_key
    first_transaction_day = None
    category_totals = {category: _Totals() for category in settings.category_groups}
    labels = {category.id: category.label for category in settings.categories}
    independent = {
        category.id: _Totals() for category in settings.categories
        if category.id not in settings.category_groups
    }
    for category, transaction_type, stored_amount, transaction_day, legacy_calendar_day in rows:
        amount = Decimal(stored_amount)
        if first_transaction_day is None or transaction_day < first_transaction_day:
            first_transaction_day = transaction_day
        if category is None:
            target = uncategorized
        elif (group_id := settings.category_groups.get(category)) is not None:
            target = groups[group_id]
            category_totals[category].add(amount, transaction_type)
            average_type = "credit" if group_id == income_group else "debit"
            if transaction_type == average_type and transaction_day <= today_key:
                elapsed_amounts[group_id] += amount
        else:
            if category not in independent:
                independent[category] = _Totals()
            target = independent[category]
        target.add(amount, transaction_type)
        totals.add(amount, transaction_type)

    income = groups[income_group].credits if income_group is not None else None

    def days_through(last_day: date, first_day: str | None) -> int:
        return elapsed_calendar_days(
            today=last_day, period=period, years=years, months=months,
            first_transaction_day=first_day, legacy_calendar_day=legacy_calendar_day,
        )

    days = days_through(today, first_transaction_day)
    month_end = today.replace(day=monthrange(today.year, today.month)[1])
    # All time starts with the full month of the first recorded transaction for income.
    first_month_start = first_transaction_day[:7] + "-01" if first_transaction_day else None
    income_days = days_through(month_end, first_month_start) if days and income_group is not None else 0

    def group_daily_average(group_id: str) -> str | None:
        average = daily_average(elapsed_amounts[group_id], income_days if group_id == income_group else days)
        return format(average, "f") if average is not None else None

    def percentage(group_id: str, values: _Totals) -> str | None:
        if income is None or income <= 0:
            return None
        amount = values.credits if group_id == income_group else values.debits
        return str((amount / income * 100).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))

    return {
        "income_group": income_group,
        "income_total": format(income, "f") if income is not None else None,
        "totals": totals.as_dict(),
        "groups": [
            {"id": group.id, "label": group.label, **groups[group.id].as_dict(),
             "income_percentage": percentage(group.id, groups[group.id]),
             "daily_average": group_daily_average(group.id),
             "categories": [
                 {"id": category.id, "label": category.label, **category_totals[category.id].as_dict(),
                  "income_percentage": percentage(group.id, category_totals[category.id])}
                 for category in sorted(settings.categories, key=lambda item: item.label.casefold())
                 if settings.category_groups.get(category.id) == group.id
             ]}
            for group in settings.groups
        ],
        "independent": [
            {"id": category, "label": labels.get(category, f"{category} (unavailable)"), **values.as_dict()}
            for category, values in independent.items()
        ],
        "uncategorized": uncategorized.as_dict(),
    }
