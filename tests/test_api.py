"""API checks with synthetic, temporary data and no network or real database."""

import asyncio
import importlib.util
import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from fastapi import HTTPException

import finvault.api
from finvault.categories import TomlCategoryStore
from finvault.database.database import Database
from finvault.models.category import Category, CategoryGroup, CategoryRule, CategorySettings
from tests.fixtures import email, transaction


class ApiTests(unittest.TestCase):
    def test_optional_comment_round_trip_and_validation(self):
        from fastapi import Response
        from pydantic import ValidationError
        from finvault.api.transactions import CommentUpdate, ManualTransactionCreate

        self.save_transaction("comment")
        record = self.api.get_transactions()[0]
        self.assertIsNone(record["comment"])
        saved = self.api.update_transaction_comment(record["id"], CommentUpdate(comment="  Team lunch  "), Response())
        self.assertEqual(saved["comment"], "Team lunch")
        self.assertEqual(self.api.get_transactions()[0]["comment"], "Team lunch")
        self.api.update_transaction_comment(record["id"], CommentUpdate(comment="  "), Response())
        self.assertIsNone(self.api.get_transactions()[0]["comment"])
        for value in [123, "x" * 501]:
            with self.assertRaises(ValidationError):
                CommentUpdate(comment=value)
        with self.assertRaises(ValidationError):
            CommentUpdate()
        with self.assertRaises(HTTPException) as missing:
            self.api.update_transaction_comment(99999, CommentUpdate(comment=None), Response())
        self.assertEqual(missing.exception.status_code, 404)
        entry = ManualTransactionCreate(amount="10", transaction_type="debit", merchant="Cafe", transaction_date="2026-11-28T12:00", comment="  Coffee with team  ")
        created = self.api.create_manual_transaction(entry, Response())
        self.assertEqual(created["comment"], "Coffee with team")

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Database(str(Path(directory.name) / "test.db"))
        self.addCleanup(self.database.close)
        self.category_store = TomlCategoryStore(Path(directory.name) / "categories.toml")
        example = Path(__file__).resolve().parents[1] / "categories.example.toml"
        self.category_store.save(TomlCategoryStore(example).load())
        # The module opens a database at import time. Load an isolated instance
        # while substituting our temporary DB, so real data is never opened.
        path = Path(finvault.api.__file__).with_name("main.py")
        spec = importlib.util.spec_from_file_location("finvault_api_fixture", path)
        module = importlib.util.module_from_spec(spec)
        with patch("finvault.database.database.Database", return_value=self.database), \
                patch("finvault.categories.TomlCategoryStore", return_value=self.category_store):
            spec.loader.exec_module(module)
        self.api = module

    def save_transaction(self, message_id, **values):
        self.database.save_email(email(message_id), "UPI")
        self.database.save_transaction(transaction(message_id, **values))

    def save_calendar_transactions(self):
        for message_id, date, amount, kind, source in (
            ("fixture-2000-dec", "2000-12-31T23:59:59", "5", "debit", "Credit card"),
            ("fixture-2001-jan", "2001-01-01T00:00:00", "10", "debit", "UPI"),
            ("fixture-2001-feb", "2001-02-28T12:00:00", "20", "credit", "Credit"),
            ("fixture-2001-mar-debit", "2001-03-01T00:00:00", "30", "debit", "Credit card"),
            ("fixture-2001-mar-credit", "2001-03-31T23:59:59", "40", "credit", "Credit"),
            ("fixture-2001-apr", "2001-04-01T00:00:00", "50", "credit", "Credit"),
            ("fixture-2002-jan", "2002-01-01T00:00:00", "60", "debit", "UPI"),
            ("fixture-2002-dec", "2002-12-31T23:59:59", "70", "credit", "Credit"),
            ("fixture-2003-jan", "2003-01-01T00:00:00", "80", "credit", "Credit"),
        ):
            self.save_transaction(message_id, transaction_date=datetime.fromisoformat(date),
                                  amount=Decimal(amount), transaction_type=kind, source=source)

    def request(self, path, parameters=(), *, method="GET", body=None, json_response=True):
        """Exercise ASGI query validation and responses without HTTP dependencies.

        Execute sync handlers and file reads inline; worker-thread scheduling is outside these
        tests. All request handling and SQL still use the real application.
        """
        async def inline(function, *args, **kwargs):
            return function(*args, **kwargs)

        async def inline_thread(function, *args, **thread_options):
            return function(*args)

        async def run():
            messages = []
            if isinstance(body, bytes):
                payload = body
            else:
                payload = json.dumps(body).encode() if body is not None else b""

            async def receive():
                return {"type": "http.request", "body": payload, "more_body": False}

            async def send(message):
                messages.append(message)

            scope = {
                "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                "method": method, "scheme": "http", "path": path,
                "raw_path": path.encode(), "root_path": "",
                "headers": [(b"content-type", b"application/json")] if body is not None else [],
                "query_string": urlencode(parameters).encode(),
                "server": ("testserver", 80), "client": ("127.0.0.1", 1234),
            }
            with patch("fastapi.routing.run_in_threadpool", new=inline), \
                    patch("anyio.to_thread.run_sync", new=inline_thread):
                await asyncio.wait_for(self.api.app(scope, receive, send), timeout=3)
            status = next(message["status"] for message in messages
                          if message["type"] == "http.response.start")
            response_body = b"".join(message.get("body", b"") for message in messages
                                     if message["type"] == "http.response.body")
            return status, json.loads(response_body) if json_response else response_body.decode()

        return asyncio.run(run())

    def backfill_fixture(self):
        self.category_store.save(CategorySettings(
            categories=(Category(id="custom", label="Custom"),),
            rules=(CategoryRule(category="custom", keywords=("synthetic",), transaction_type="debit"),),
        ))
        self.save_transaction("fixture-match", transaction_date=datetime(2001, 1, 2))
        self.save_transaction("fixture-next-month", transaction_date=datetime(2001, 2, 2))
        self.save_transaction("fixture-assigned", category="custom")
        self.save_transaction("fixture-no-match", transaction_type="credit")
        self.save_transaction("fixture-empty")
        self.database.connection.execute("UPDATE emails SET body_text = '' WHERE gmail_id = 'fixture-empty'")
        self.database.connection.commit()

    def test_delete_manual_transaction_protects_email_rows_and_updates_totals(self):
        self.save_transaction("fixture-protected")
        status, manual = self.request("/transactions", method="POST", body=self.manual_entry())
        self.assertEqual(status, 201)
        protected = next(row for row in self.api.get_transactions() if not row["is_manual"])
        self.assertEqual(self.request(f'/transactions/{protected["id"]}', method="DELETE")[0], 409)
        before = self.api.get_overview()["total_debits"]
        self.assertEqual(self.request(f'/transactions/{manual["id"]}', method="DELETE"), (200, {"id": manual["id"], "deleted": True}))
        self.assertAlmostEqual(self.api.get_overview()["total_debits"], before - 12.30)
        self.assertEqual(self.api.get_transactions(), [protected])
        self.assertEqual(self.database.connection.execute("SELECT COUNT(*) FROM emails").fetchone()[0], 1)
        self.assertEqual(self.request(f'/transactions/{manual["id"]}', method="DELETE")[0], 404)
        self.assertEqual(self.request("/transactions/0", method="DELETE")[0], 422)
        with patch.object(self.database, "delete_manual_transaction", side_effect=sqlite3.OperationalError("synthetic")):
            self.assertEqual(self.request("/transactions/1", method="DELETE")[0], 503)

    def manual_entry(self, **overrides):
        return {"amount": "12.30", "transaction_type": "debit", "merchant": "Example Shop",
                "transaction_date": "2001-01-02T10:30:00", **overrides}

    def test_manual_creation_saves_without_email_and_uses_existing_dashboard_and_category_apis(self):
        self.database.record_ingestion_completed()
        before_status = self.database.runtime_status()
        self.save_transaction("fixture-existing", amount=Decimal("5.00"))
        original = self.api.get_transactions()
        status, body = self.request("/transactions", method="POST", body=self.manual_entry(
            amount="12.3", merchant="  Example café '); DROP TABLE transactions; --  ",
            source="UPI", account="  Example account  ", reference="  FIXTURE-MANUAL  ", category="necessary",
        ))
        self.assertEqual(status, 201)
        self.assertEqual(body, {
            "id": 2, "amount": "12.30", "transaction_type": "debit",
            "merchant": "Example café '); DROP TABLE transactions; --", "transaction_date": "2001-01-02T10:30:00+05:30",
            "currency": "INR", "source": "UPI", "account": "Example account", "reference": "FIXTURE-MANUAL", "category": "necessary", "is_manual": True, "comment": None,
        })
        self.assertEqual(self.database.connection.execute("SELECT email_id FROM transactions WHERE id=2").fetchone(), (None,))
        self.assertEqual(self.database.connection.execute("SELECT COUNT(*) FROM emails").fetchone(), (1,))
        self.assertEqual(self.database.runtime_status(), before_status)
        self.assertIn(body, self.api.get_transactions())
        self.assertIn(original[0], self.api.get_transactions())
        self.assertEqual(self.api.get_overview()["total_debits"], 17.30)
        status, analysis = self.request("/analysis/summary")
        self.assertEqual(status, 200)
        necessary = next(group for group in analysis["groups"] if group["id"] == "necessary")
        self.assertEqual(necessary["total_debits"], "12.30")
        self.assertEqual(self.request("/transactions/2/category", method="PATCH", body={"category": "lifestyle"})[0], 200)
        status, preview = self.request("/settings/categories/backfill/preview", method="POST", body={"source_categories": ["lifestyle"]})
        self.assertEqual((status, preview["missing_body"], preview["changes"]), (200, 1, 0))

    def test_manual_creation_defaults_and_timezone_conversion_preserve_calendar_filters(self):
        for amount, timestamp in (("1", "2001-01-31T20:15:00Z"), ("1.00", "2001-02-01T01:45:00+05:30")):
            status, body = self.request("/transactions", method="POST", body=self.manual_entry(
                amount=amount, transaction_type="credit", transaction_date=timestamp,
                account=None, reference=" ", category="salary",
            ))
            self.assertEqual(status, 201)
            self.assertEqual(body["amount"], "1.00")
            self.assertEqual(body["transaction_date"], "2001-02-01T01:45:00+05:30")
            self.assertEqual((body["source"], body["account"], body["reference"]), ("Cash", "", None))
        status, rows = self.request("/transactions", [("years", 2001), ("months", "2001-02")])
        self.assertEqual((status, len(rows)), (200, 2))
        self.assertEqual(len({row["id"] for row in rows}), 2)
        self.assertEqual(self.request("/transactions", [("years", 2001), ("months", "2001-01")])[1], [])
        self.assertEqual(self.api.get_overview()["total_credits"], 2.00)
        self.assertEqual(self.database.get_emails(), [])
        status, analysis = self.request("/analysis/summary")
        self.assertEqual(analysis["income_total"], "2.00")
        status, body = self.request("/transactions", method="POST", body=self.manual_entry())
        self.assertEqual((status, body["category"]), (201, None))

    def test_manual_creation_rejects_invalid_amounts_dates_categories_and_extra_fields_without_writes(self):
        cases = [
            {"amount": value} for value in ("0", "-1", "NaN", "Infinity", "1.001", "1000000000000000000", True)
        ] + [
            {"transaction_date": value} for value in ("2001-01-02", "not a date", 978307200)
        ] + [
            {"merchant": " "}, {"source": " "}, {"transaction_type": "transfer"},
            {"category": "missing_category"}, {"currency": "USD"}, {"email_id": "fixture-spoof"}, {"id": 99},
        ]
        for overrides in cases:
            with self.subTest(overrides=overrides):
                self.assertEqual(self.request("/transactions", method="POST", body=self.manual_entry(**overrides))[0], 422)
        for field in ("amount", "transaction_type", "merchant", "transaction_date"):
            payload = self.manual_entry(); del payload[field]
            with self.subTest(missing=field):
                self.assertEqual(self.request("/transactions", method="POST", body=payload)[0], 422)
        self.assertEqual(self.api.get_transactions(), [])
        self.assertEqual(self.database.get_emails(), [])

    def test_manual_creation_handles_old_schema_missing_database_and_write_errors_safely(self):
        legacy = self.database.db_path.with_name("legacy.db")
        with sqlite3.connect(legacy) as connection:
            connection.execute("CREATE TABLE transactions (email_id TEXT NOT NULL UNIQUE)")
        with patch.object(self.database, "db_path", legacy):
            status, body = self.request("/transactions", method="POST", body=self.manual_entry())
        self.assertEqual(status, 409)
        self.assertIn("manual-entry update", body["detail"])
        missing = self.database.db_path.with_name("missing.db")
        with patch.object(self.database, "db_path", missing):
            self.assertEqual(self.request("/transactions", method="POST", body=self.manual_entry())[0], 503)
        self.assertFalse(missing.exists())
        self.database.connection.execute("""
            CREATE TRIGGER reject_manual BEFORE INSERT ON transactions
            BEGIN SELECT RAISE(ABORT, 'fictional private detail'); END
        """)
        self.database.connection.commit()
        status, body = self.request("/transactions", method="POST", body=self.manual_entry())
        self.assertEqual((status, body), (503, {"detail": "Could not save the transaction. Try again."}))
        self.assertEqual(self.api.get_transactions(), [])

    def test_browser_backfill_preview_is_read_only_and_month_is_optional(self):
        self.backfill_fixture()
        before = list(self.database.connection.iterdump())
        status, body = self.request("/settings/categories/backfill/preview", method="POST", body={})
        self.assertEqual(status, 200)
        self.assertEqual(body, {
            "month": None, "considered": 4, "matched": 2, "unmatched": 1,
            "missing_body": 1, "unsupported_type": 0, "updated": None, "skipped": 0,
            "source_categories": [None], "changes": 2,
            "proposals": [
                {"id": 1, "date": "2001-01-02", "previous_category": None, "category": "custom"},
                {"id": 2, "date": "2001-02-02", "previous_category": None, "category": "custom"},
            ],
        })
        status, body = self.request("/settings/categories/backfill/preview", method="POST", body={"month": "2001-01"})
        self.assertEqual(status, 200)
        self.assertEqual((body["considered"], body["matched"]), (3, 1))
        self.assertEqual(list(self.database.connection.iterdump()), before)

    def test_browser_backfill_applies_current_saved_rules_and_preserves_other_fields(self):
        self.backfill_fixture()
        before = self.api.get_transactions()
        # Apply uses the latest saved rules, rather than an earlier preview.
        self.request("/settings/categories/backfill/preview", method="POST", body={})
        self.category_store.save(CategorySettings(
            categories=(Category(id="new", label="New"),),
            rules=(CategoryRule(category="new", keywords=("synthetic",), transaction_type="debit"),),
        ))
        status, body = self.request("/settings/categories/backfill/apply", method="POST", body={"month": "2001-01"})
        self.assertEqual(status, 200)
        self.assertEqual(body["updated"], 1)
        after = self.api.get_transactions()
        self.assertEqual([{k: v for k, v in row.items() if k != "category"} for row in before],
                         [{k: v for k, v in row.items() if k != "category"} for row in after])
        categories = {row["id"]: row["category"] for row in after}
        self.assertEqual(categories, {1: "new", 2: None, 3: "custom", 4: None, 5: None})
        status, body = self.request("/settings/categories/backfill/apply", method="POST", body={})
        self.assertEqual(body["updated"], 1)
        status, body = self.request("/settings/categories/backfill/apply", method="POST", body={})
        self.assertEqual(body["updated"], 0)

    def test_browser_backfill_rejects_bad_input_and_get_cannot_apply(self):
        for body in ({"month": "0000-01"}, {"month": "2001-13"}, {"month": "2001-2"},
                     {"month": "2001-01' OR 1=1 --"}, {"month": ""}, {"database": "other.db"},
                     {"source_categories": []}, {"source_categories": ["missing"]},
                     {"source_categories": [1]}, {"source_categories": "custom"},
                     {"source_categories": ["custom; DROP TABLE transactions"]}):
            with self.subTest(body=body):
                self.assertEqual(self.request("/settings/categories/backfill/apply", method="POST", body=body)[0], 422)
        self.assertEqual(self.request("/settings/categories/backfill/unknown", method="POST", body={})[0], 422)
        self.assertEqual(self.request("/settings/categories/backfill/apply")[0], 405)

    def test_browser_source_selection_previews_changes_and_keeps_unmatched_and_unselected_categories(self):
        self.backfill_fixture()
        self.database.update_transaction_category(4, "custom")  # Credit has no matching rule.
        self.database.update_transaction_category(5, "custom")  # Missing body must be preserved.
        self.save_transaction("fixture-protected-income", category="salary")
        self.category_store.save(CategorySettings(
            categories=(Category(id="new", label="New"), Category(id="custom", label="Custom"),
                        Category(id="salary", label="Salary")),
            rules=(CategoryRule(category="new", keywords=("synthetic",), transaction_type="debit"),),
            groups=(CategoryGroup(id="spending_fixture", label="Lifestyle"),),
            category_groups={"custom": "spending_fixture", "new": "spending_fixture"},
        ))
        before = list(self.database.connection.iterdump())
        request = {"month": "2001-01", "source_categories": [None, "custom"]}
        status, body = self.request("/settings/categories/backfill/preview", method="POST", body=request)
        self.assertEqual(status, 200)
        self.assertEqual((body["considered"], body["matched"], body["changes"]), (4, 2, 2))
        self.assertEqual(body["proposals"], [
            {"id": 1, "date": "2001-01-02", "previous_category": None, "category": "new"},
            {"id": 3, "date": "2001-01-02", "previous_category": "custom", "category": "new"},
        ])
        self.assertEqual(list(self.database.connection.iterdump()), before)
        status, body = self.request("/settings/categories/backfill/apply", method="POST", body=request)
        self.assertEqual((status, body["updated"], body["skipped"]), (200, 2, 0))
        categories = dict(self.database.connection.execute("SELECT id, category FROM transactions"))
        self.assertEqual(categories, {1: "new", 2: None, 3: "new", 4: "custom", 5: "custom", 6: "salary"})
        status, body = self.request("/settings/categories/backfill/apply", method="POST", body=request)
        self.assertEqual((body["matched"], body["changes"], body["updated"]), (0, 0, 0))

    def test_browser_backfill_database_failure_rolls_back_and_hides_details(self):
        self.backfill_fixture()
        self.database.connection.execute("""
            CREATE TRIGGER reject_test_update BEFORE UPDATE OF category ON transactions
            WHEN NEW.id = 2 BEGIN SELECT RAISE(ABORT, 'fictional private database detail'); END
        """)
        self.database.connection.commit()
        status, body = self.request("/settings/categories/backfill/apply", method="POST", body={})
        self.assertEqual(status, 503)
        self.assertEqual(body, {"detail": "Could not read or update categories. Try again."})
        self.assertIsNone(self.database.connection.execute("SELECT category FROM transactions WHERE id = 1").fetchone()[0])

    def test_browser_backfill_uses_sanitized_config_errors_and_refuses_missing_database(self):
        self.category_store.path.write_text("not valid TOML")
        status, body = self.request("/settings/categories/backfill/preview", method="POST", body={})
        self.assertEqual(status, 503)
        self.assertNotIn("not valid TOML", body["detail"])
        self.category_store.save(CategorySettings(categories=()))
        missing = self.database.db_path.with_name("missing.db")
        with patch.object(self.database, "db_path", missing):
            for action in ("preview", "apply"):
                self.assertEqual(self.request(f"/settings/categories/backfill/{action}", method="POST", body={})[0], 503)
        self.assertFalse(missing.exists())

    def test_dashboard_points_to_existing_html(self):
        response = self.api.dashboard()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.media_type, "text/html")
        self.assertIn("FinVault", Path(response.path).read_text())

    def test_settings_page_points_to_existing_html(self):
        response = self.api.settings_page()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.media_type, "text/html")
        self.assertIn('id="settings-form"', Path(response.path).read_text())

    def test_analysis_page_and_navigation_are_served(self):
        response = self.api.analysis_page()
        self.assertEqual(response.status_code, 307)
        self.assertEqual(response.headers["location"], "/#overview-heading")
        status, html = self.request("/", json_response=False)
        self.assertEqual(status, 200)
        self.assertIn('id="analysis-results"', html)
        self.assertIn('id="transactions-table"', html)
        self.assertEqual(html.count('class="period-selector"'), 1)
        self.assertIn('href="#calendar-heading"', html)
        self.assertIn('href="#overview-heading"', html)
        self.assertLess(html.index('id="net-cashflow"'), html.index('id="average-daily-expense"'))

    def test_system_status_reports_only_metadata_and_the_running_commit(self):
        with patch.object(self.api.runtime_info, "commit_id", "a" * 40):
            status, body = self.request("/settings/status")
            self.assertEqual(status, 200)
            self.assertEqual(body, {"last_ingestion_at": None, "last_deploy_check_at": None,
                                    "last_deploy_check_status": None, "commit_id": "a" * 40})
            self.database.record_ingestion_completed()
            self.database.connection.executemany("INSERT INTO app_metadata VALUES (?, ?)", [
                ("last_deploy_check_at", "2001-01-01T00:00:00+00:00"),
                ("last_deploy_check_status", "unchanged"), ("unrelated_private_value", "not exposed"),
            ])
            self.database.connection.commit()
            status, body = self.request("/settings/status")
            self.assertEqual(body, {**self.database.runtime_status(), "commit_id": "a" * 40})

    def test_shared_ui_assets_are_served(self):
        for name, expected in (("ui.css", ".page-header"), ("ui.js", "class CategoryMenu"),
                               ("category-drag.js", "class CategoryDrag"),
                               ("category-picker.js", "class GroupedCategoryMenu"),
                               ("summary-controls.js", "class PeriodSelection"),
                               ("summary-controls.css", ".period-selector"),
                               ("analysis.js", "class AnalysisView"), ("analysis.css", ".analysis-card")):
            with self.subTest(name=name):
                status, body = self.request(f"/static/{name}", json_response=False)
                self.assertEqual(status, 200)
                self.assertIn(expected, body)

    def test_public_category_catalog_exposes_groups_and_assignments_without_rules(self):
        settings = self.category_store.load().model_dump(mode="json")
        settings["rules"] = [{"category": "salary", "transaction_type": "credit", "keywords": ["fictional private keyword"]}]
        self.category_store.save(CategorySettings.model_validate(settings))
        expected = {key: settings[key] for key in ("categories", "groups", "category_groups")}
        self.assertEqual(self.request("/categories/catalog"), (200, expected))
        self.assertNotIn("fictional private keyword", json.dumps(expected))
        self.assertEqual(self.request("/categories"), (200, settings["categories"]))
        settings["category_groups"] = {}
        self.category_store.save(CategorySettings.model_validate(settings))
        self.assertEqual(self.request("/categories/catalog")[1]["category_groups"], {})
        self.category_store.path.write_text('invalid = "fictional private keyword"\n')
        status, body = self.request("/categories/catalog")
        self.assertEqual(status, 503)
        self.assertNotIn("fictional private keyword", json.dumps(body))

    def test_empty_database_returns_zero_summary_and_empty_transactions(self):
        self.assertEqual(self.api.get_overview(period="month"), {
            "total_debits": 0, "total_credits": 0, "net_cashflow": 0,
            "upi_debits": 0, "credit_card_debits": 0, "average_daily_expense": 0,
        })
        self.assertIsNone(self.api.get_overview()["average_daily_expense"])
        self.assertEqual(self.api.get_transactions(), [])
        self.assertEqual(self.api.get_years(), [])

    def test_analysis_accounts_for_groups_independent_removed_and_uncategorized_without_writes(self):
        self.category_store.save(CategorySettings(
            categories=tuple(Category(id=key, label=label) for key, label in (
                ("housing", "Housing"), ("goods", "Goods"), ("pay", "Pay"),
                ("lend", "Lend"), ("refunds", "Refunds"), ("unused", "Unused"),
            )),
            groups=(CategoryGroup(id="needs", label="Needs"), CategoryGroup(id="earnings", label="Earnings"),
                    CategoryGroup(id="empty", label="Empty group")),
            category_groups={"housing": "needs", "goods": "needs", "pay": "earnings"},
            rules=(CategoryRule(category="pay", keywords=("fictional private keyword",)),),
        ))
        for index, (category, kind, amount) in enumerate((
            ("housing", "debit", "0.10"), ("goods", "debit", "0.20"), ("goods", "credit", "0.07"),
            ("pay", "credit", "1200.05"), ("pay", "debit", "0.05"), ("lend", "debit", "100.00"),
            ("refunds", "credit", "10.00"), ("removed", "debit", "30.00"), (None, "debit", "5.00"),
        )):
            self.save_transaction(f"fixture-analysis-{index}", category=category,
                                  transaction_type=kind, amount=Decimal(amount))
        before = list(self.database.connection.iterdump())
        config_before = self.category_store.path.read_bytes()
        with patch.object(self.api, "datetime") as clock:
            clock.now.return_value = datetime(2001, 1, 2)
            status, body = self.request("/analysis/summary")
        self.assertEqual(status, 200)
        self.assertEqual(body, {
            "income_group": None, "income_total": None,
            "totals": {"total_debits": "135.35", "total_credits": "1210.12", "transaction_count": 9},
            "groups": [
                {"id": "needs", "label": "Needs", "total_debits": "0.30", "total_credits": "0.07", "transaction_count": 3, "income_percentage": None, "daily_average": "0.30",
                 "categories": [
                     {"id": "goods", "label": "Goods", "total_debits": "0.20", "total_credits": "0.07", "transaction_count": 2, "income_percentage": None},
                     {"id": "housing", "label": "Housing", "total_debits": "0.10", "total_credits": "0.00", "transaction_count": 1, "income_percentage": None},
                 ]},
                {"id": "earnings", "label": "Earnings", "total_debits": "0.05", "total_credits": "1200.05", "transaction_count": 2, "income_percentage": None, "daily_average": "0.05",
                 "categories": [{"id": "pay", "label": "Pay", "total_debits": "0.05", "total_credits": "1200.05", "transaction_count": 2, "income_percentage": None}]},
                {"id": "empty", "label": "Empty group", "total_debits": "0.00", "total_credits": "0.00", "transaction_count": 0, "income_percentage": None, "daily_average": "0.00", "categories": []},
            ],
            "independent": [
                {"id": "lend", "label": "Lend", "total_debits": "100.00", "total_credits": "0.00", "transaction_count": 1},
                {"id": "refunds", "label": "Refunds", "total_debits": "0.00", "total_credits": "10.00", "transaction_count": 1},
                {"id": "unused", "label": "Unused", "total_debits": "0.00", "total_credits": "0.00", "transaction_count": 0},
                {"id": "removed", "label": "removed (unavailable)", "total_debits": "30.00", "total_credits": "0.00", "transaction_count": 1},
            ],
            "uncategorized": {"total_debits": "5.00", "total_credits": "0.00", "transaction_count": 1},
        })
        self.assertEqual(list(self.database.connection.iterdump()), before)
        self.assertEqual(self.category_store.path.read_bytes(), config_before)

    def test_main_category_daily_averages_use_elapsed_debits_and_income_credits(self):
        for index, (day, category, kind, amount) in enumerate((
            ("2024-02-28", None, "debit", "100"),
            ("2024-02-29", "necessary", "debit", "29"),
            ("2024-03-01", "necessary", "debit", "18"),
            ("2024-03-01", "necessary", "credit", "10"),
            ("2024-03-01", "lifestyle", "debit", "5"),
            ("2024-03-01", "investment", "debit", "40"),
            ("2024-03-02T00:05:00+05:30", "salary", "credit", "100"),
            ("2024-03-02", "salary", "debit", "18"),
            ("2024-03-03", "necessary", "debit", "300"),
            ("2024-03-03", "salary", "credit", "500"),
            ("2024-04-01", "investment", "debit", "500"),
        )):
            self.save_transaction(f"daily-group-{index}", transaction_date=datetime.fromisoformat(day),
                                  category=category, transaction_type=kind, amount=Decimal(amount))

        now = datetime(2024, 3, 1, 20, tzinfo=timezone.utc)
        cases = (
            ([], ("11.75", "1.25", "10.00", "1.67")),
            ([("years", 2024)], ("0.76", "0.08", "0.65", "1.10")),
            ([("years", 2023), ("years", 2024), ("years", 2025)], ("0.11", "0.01", "0.09", "0.22")),
            ([("years", 2024), ("months", "2024-01"), ("months", "2024-03"), ("months", "2024-04")],
             ("0.55", "0.15", "1.21", "1.61")),
            ([("years", 2024), ("months", "2024-02")], ("1.00", "0.00", "0.00", "0.00")),
            ([("years", 2024), ("months", "2024-03")], ("9.00", "2.50", "20.00", "3.23")),
            ([("years", 2024), ("months", "2024-02"), ("months", "2024-03"), ("months", "2024-04")],
             ("1.52", "0.16", "1.29", "1.67")),
            ([("years", 2024), ("months", "2024-04")], (None, None, None, None)),
        )
        with patch.object(self.api, "datetime") as clock:
            clock.now.side_effect = now.astimezone
            for parameters, averages in cases:
                with self.subTest(parameters=parameters):
                    status, body = self.request("/analysis/summary", parameters)
                    self.assertEqual(status, 200)
                    self.assertEqual({group["id"]: group["daily_average"] for group in body["groups"]},
                                     dict(zip(("necessary", "lifestyle", "investments", "income"), averages)))

    def test_analysis_uses_current_group_assignments_and_legacy_config_without_rewriting_transactions(self):
        settings = CategorySettings(
            categories=(Category(id="custom", label="Custom"),),
            groups=(CategoryGroup(id="first", label="First"), CategoryGroup(id="second", label="Second")),
            category_groups={"custom": "first"},
        )
        self.category_store.save(settings)
        self.save_transaction("fixture-group-move", category="custom")
        before = self.api.get_transactions()
        self.assertEqual(self.request("/analysis/summary")[1]["groups"][0]["total_debits"], "42.50")
        updated = settings.model_dump()
        updated["category_groups"] = {"custom": "second"}
        updated["groups"][1]["label"] = "Renamed"
        self.category_store.save(CategorySettings.model_validate(updated))
        body = self.request("/analysis/summary")[1]
        self.assertEqual([group["total_debits"] for group in body["groups"]], ["0.00", "42.50"])
        self.assertEqual(body["groups"][1]["label"], "Renamed")
        self.category_store.path.write_text('[categories]\ncustom = "Custom"\n')
        body = self.request("/analysis/summary")[1]
        self.assertEqual(body["groups"], [])
        self.assertEqual(body["independent"], [
            {"id": "custom", "label": "Custom", "total_debits": "42.50", "total_credits": "0.00", "transaction_count": 1},
        ])
        self.assertEqual(self.api.get_transactions(), before)

    def test_analysis_period_filters_match_transactions_including_ist_month_boundary(self):
        self.save_calendar_transactions()
        self.database.connection.execute("""
            UPDATE transactions SET category = CASE
                WHEN transaction_type = 'debit' THEN 'necessary' ELSE 'salary' END
        """)
        self.database.connection.commit()
        self.save_transaction("fixture-analysis-ist", amount=Decimal("0.01"),
                              transaction_date=datetime.fromisoformat("2001-01-01T00:15:00+05:30"))
        for parameters in (
            [], [("years", 1999)], [("years", 2001)],
            [("years", 2001), ("months", "2001-01"), ("months", "2001-03")],
            [("years", 2000), ("years", 2002), ("months", "2002-01")],
            [("years", 2001), ("years", 2002), ("months", "2001-01"), ("months", "2002-12")],
            [("years", 2001), ("years", 2001), ("months", "2001-01"), ("months", "2001-01")],
            [("period", "month")], [("period", "year")],
        ):
            with self.subTest(parameters=parameters):
                status, summary = self.request("/analysis/summary", parameters)
                self.assertEqual(status, 200)
                rows = self.request("/transactions", parameters)[1]
                self.assertEqual(summary["totals"]["transaction_count"], len(rows))
                buckets = summary["groups"] + summary["independent"] + [summary["uncategorized"]]
                self.assertEqual(sum(bucket["transaction_count"] for bucket in buckets), len(rows))
                for kind in ("debit", "credit"):
                    expected = sum((Decimal(row["amount"]) for row in rows if row["transaction_type"] == kind), Decimal(0))
                    self.assertEqual(Decimal(summary["totals"][f"total_{kind}s"]), expected)
                    self.assertEqual(sum(Decimal(bucket[f"total_{kind}s"]) for bucket in buckets), expected)

    def test_analysis_empty_database_missing_config_and_invalid_config(self):
        zero = {"total_debits": "0.00", "total_credits": "0.00", "transaction_count": 0}
        body = self.request("/analysis/summary")[1]
        self.assertEqual(body["totals"], zero)
        self.assertEqual(body["uncategorized"], zero)
        self.assertEqual([group["id"] for group in body["groups"]],
                         [group.id for group in self.category_store.load().groups])
        for entry in body["groups"] + body["independent"]:
            self.assertEqual({key: entry[key] for key in zero}, zero)
        self.category_store.path.unlink()
        self.assertEqual(self.request("/analysis/summary"), (200, {
            "totals": zero, "groups": [], "independent": [], "uncategorized": zero,
            "income_group": None, "income_total": None,
        }))
        self.category_store.path.write_text('invalid = "fictional private keyword"\n')
        status, body = self.request("/analysis/summary")
        self.assertEqual(status, 503)
        self.assertNotIn("fictional private keyword", json.dumps(body))

    def test_analysis_percentages_use_configured_income_credits_and_the_selected_period(self):
        self.category_store.save(CategorySettings(
            categories=tuple(Category(id=key, label=key.title()) for key in ("shop", "pay", "other_income", "refund")),
            groups=(CategoryGroup(id="living", label="Living"), CategoryGroup(id="earnings", label="Earnings")),
            category_groups={"shop": "living", "pay": "earnings", "other_income": "earnings"}, income_group="earnings",
        ))
        for index, (category, kind, amount, month) in enumerate((
            ("shop", "debit", "1250.00", 1), ("shop", "credit", "20.00", 1),
            ("pay", "credit", "600.00", 1), ("other_income", "credit", "400.00", 1), ("pay", "debit", "7.00", 1),
            ("refund", "credit", "5000.00", 1), ("shop", "debit", "10.00", 2),
        )):
            self.save_transaction(f"fixture-percentage-{index}", category=category, amount=Decimal(amount),
                                  transaction_type=kind, transaction_date=datetime(2001, month, 1))
        january = self.request("/analysis/summary", [("years", 2001), ("months", "2001-01")])[1]
        self.assertEqual(january["income_total"], "1000.00")
        self.assertEqual([group["income_percentage"] for group in january["groups"]], ["125.0", "100.0"])
        self.assertEqual({category["id"]: category["income_percentage"] for category in january["groups"][1]["categories"]},
                         {"other_income": "40.0", "pay": "60.0"})
        self.assertNotIn("income_percentage", january["independent"][0])
        february = self.request("/analysis/summary", [("years", 2001), ("months", "2001-02")])[1]
        self.assertEqual(february["income_total"], "0.00")
        self.assertTrue(all(group["income_percentage"] is None for group in february["groups"]))
        self.assertEqual(self.request("/analysis/summary")[1]["groups"][0]["income_percentage"], "126.0")
        settings = self.category_store.load().model_dump()
        settings["income_group"] = None
        self.category_store.save(CategorySettings.model_validate(settings))
        self.assertTrue(all(group["income_percentage"] is None
                            for group in self.request("/analysis/summary")[1]["groups"]))
        # An existing Income group works without adding the optional setting.
        settings["groups"][1]["label"] = "Income"
        self.category_store.save(CategorySettings.model_validate(settings))
        automatic = self.request("/analysis/summary", [("years", 2001), ("months", "2001-01")])[1]
        self.assertEqual(automatic["income_group"], "earnings")
        self.assertEqual(automatic["income_total"], "1000.00")
        self.assertEqual([group["income_percentage"] for group in automatic["groups"]], ["125.0", "100.0"])
        self.assertNotIn('income_group =', self.category_store.path.read_text())
        self.assertIsNone(self.category_store.load().income_group)

    def test_overview_totals_and_period_filters(self):
        # Match SQLite's current UTC date without using any real transaction data.
        today = datetime.fromisoformat(self.database.connection.execute("SELECT date('now')").fetchone()[0])
        for message_id, amount, kind, source in (
            ("fixture-upi", "10.25", "debit", "UPI"),
            ("fixture-card", "2.50", "debit", "Credit card"),
            ("fixture-credit", "20.00", "credit", "Credit"),
        ):
            self.save_transaction(message_id, amount=Decimal(amount), transaction_type=kind,
                                  source=source, transaction_date=today)
        first_transaction = today.replace(year=today.year - 2, month=1, day=1)
        self.save_transaction(
            "fixture-old", amount=Decimal("5.00"), transaction_type="credit",
            transaction_date=first_transaction,
        )
        for period, start in (("month", today.replace(day=1)), ("year", today.replace(month=1, day=1)),
                              ("all", first_transaction)):
            with self.subTest(period=period), patch.object(self.api, "datetime") as clock:
                clock.now.return_value = today
                self.assertEqual(self.api.get_overview(period=period), {
                    "total_debits": 12.75,
                    "total_credits": 25.0 if period == "all" else 20.0,
                    "net_cashflow": 12.25 if period == "all" else 7.25,
                    "upi_debits": 10.25, "credit_card_debits": 2.5,
                    "average_daily_expense": round(12.75 / ((today - start).days + 1), 2),
                })

    def test_average_daily_expense_counts_only_elapsed_selected_calendar_days(self):
        for message_id, timestamp, kind, amount in (
            ("earliest", "2023-12-31T12:00:00", "credit", "100"),
            ("leap-day", "2024-02-29T18:00:00", "debit", "58"),
            ("income", "2024-03-01T15:00:00", "credit", "400"),
            ("today", "2024-03-02T00:05:00+05:30", "debit", "9"),
            ("tomorrow", "2024-03-03T00:10:00+05:30", "debit", "300"),
            ("future-month", "2024-12-31T12:00:00", "debit", "500"),
            ("future-year", "2025-01-01T12:00:00", "debit", "500"),
        ):
            self.save_transaction(message_id, transaction_date=datetime.fromisoformat(timestamp),
                                  transaction_type=kind, amount=Decimal(amount))

        now = datetime(2024, 3, 1, 20, tzinfo=timezone.utc)
        with patch.object(self.api, "datetime") as clock:
            clock.now.side_effect = now.astimezone
            status, overview = self.request("/overview", [("years", 2024), ("months", "2024-03")])
            self.assertEqual(status, 200)
            self.assertEqual(overview["average_daily_expense"], 4.50)
            self.assertEqual(overview["total_debits"], 309)
            cases = (
                ({}, 1.06),
                ({"years": [2024]}, 1.08),
                ({"years": [2024, 2025], "months": ["2024-02", "2024-03", "2024-12"]}, 2.16),
                ({"years": [2024], "months": ["2024-12"]}, None),
                ({"years": [2025]}, None),
            )
            for selection, expected in cases:
                with self.subTest(selection=selection):
                    self.assertEqual(self.api.get_overview(**selection)["average_daily_expense"], expected)

    def test_average_daily_expense_excludes_investments_and_lend(self):
        settings = CategorySettings(
            categories=(Category(id="brokerage", label="Brokerage"),
                        Category(id="investment", label="Funds"),
                        Category(id="lend", label="Receivables"),
                        Category(id="loans", label="Lend"),
                        Category(id="groceries", label="Groceries")),
            groups=(CategoryGroup(id="portfolio", label="Investments"),),
            category_groups={"brokerage": "portfolio"},
        )
        self.category_store.save(settings)
        for message_id, day, category, amount in (
            ("first-transaction", datetime(2024, 2, 28), "investment", "200"),
            ("groceries", datetime(2024, 3, 1), "groceries", "36"),
            ("uncategorized", datetime(2024, 3, 1), None, "14"),
            ("brokerage", datetime(2024, 3, 2), "brokerage", "400"),
            ("lend", datetime(2024, 3, 2), "lend", "150"),
            ("loan", datetime(2024, 3, 2), "loans", "100"),
        ):
            self.save_transaction(message_id, transaction_date=day, category=category, amount=Decimal(amount))

        with patch.object(self.api, "datetime") as clock:
            clock.now.return_value = datetime(2024, 3, 2)
            selection = [("years", 2024), ("months", "2024-03")]
            status, overview = self.request("/overview", selection)
            self.assertEqual(status, 200)
            self.assertEqual(overview["average_daily_expense"], 25)
            self.assertEqual(overview["total_debits"], 700)
            self.assertEqual(overview["net_cashflow"], -700)
            self.assertEqual(self.api.get_overview()["average_daily_expense"], 12.50)

            self.category_store.save(settings.model_copy(update={"category_groups": {}}))
            self.assertEqual(self.request("/overview", selection)[1]["average_daily_expense"], 225)

            self.category_store.path.write_text("invalid = true\n")
            status, unavailable = self.request("/overview", selection)
            self.assertEqual(status, 200)
            self.assertEqual(unavailable, {**overview, "average_daily_expense": None})

    def test_transactions_are_newest_first_and_preserve_fields(self):
        older = datetime(2001, 1, 1)
        newer = older + timedelta(days=1)
        self.save_transaction("fixture-old", transaction_date=older)
        self.save_transaction("fixture-new", transaction_date=newer)
        rows = self.api.get_transactions()
        self.assertEqual([row["transaction_date"] for row in rows], [newer.isoformat(), older.isoformat()])
        self.assertEqual(rows[0], {
            "id": 2, "transaction_date": newer.isoformat(), "amount": "42.50",
            "currency": "INR", "transaction_type": "debit", "merchant": "Example Merchant",
            "account": "HDFC XX0000", "source": "UPI", "reference": "FIXTURE-REFERENCE",
            "category": None, "is_manual": False, "comment": None,
        })

    def test_available_years_are_distinct_newest_first_and_ignore_unprocessed_emails(self):
        self.save_calendar_transactions()
        self.database.save_email(email("fixture-email-only"), "Credit")
        self.assertEqual(self.api.get_years(), [2003, 2002, 2001, 2000])
        self.assertEqual(self.request("/years"), (200, [2003, 2002, 2001, 2000]))

    def test_category_update_accepts_each_category_and_changes_only_the_target_category(self):
        self.save_transaction("fixture-one")
        self.save_transaction("fixture-two", transaction_date=datetime(2001, 1, 1))
        original_rows = self.api.get_transactions()
        with patch.object(self.api, "datetime") as clock:
            clock.now.return_value = datetime(2001, 1, 2)
            original_totals = self.api.get_overview()
            for category in self.category_store.load().categories:
                with self.subTest(category=category.id):
                    self.assertEqual(self.request(
                        "/transactions/1/category", method="PATCH", body={"category": category.id},
                    ), (200, {"id": 1, "category": category.id}))
                    expected = [{**row, "category": category.id if row["id"] == 1 else row["category"]}
                                for row in original_rows]
                    self.assertEqual(self.request("/transactions"), (200, expected))
                    average = 21.25 if category.id in {"investment", "lend"} else 42.50
                    self.assertEqual(self.api.get_overview(), {**original_totals, "average_daily_expense": average})

    def test_category_update_can_clear_a_category_with_null(self):
        self.save_transaction("fixture-one")
        self.request("/transactions/1/category", method="PATCH", body={"category": "investment"})
        self.assertEqual(self.request(
            "/transactions/1/category", method="PATCH", body={"category": None},
        ), (200, {"id": 1, "category": None}))
        self.assertIsNone(self.api.get_transactions()[0]["category"])

    def test_settings_save_persists_custom_categories_and_keeps_keywords_out_of_catalog(self):
        self.save_transaction("fixture-one")
        payload = {
            "categories": [{"id": "travel", "label": "Travel"}, {"id": "custom", "label": "Custom"}],
            "rules": [
                {"category": "custom", "keywords": ["fictional private keyword"], "transaction_type": "credit"},
                {"category": "travel", "keywords": ["example transport"], "transaction_type": None},
            ],
            "groups": [],
            "category_groups": {},
            "income_group": None,
        }
        self.assertEqual(self.request("/settings/categories", method="PUT", body=payload), (200, payload))
        self.assertEqual(self.request("/settings/categories"), (200, payload))
        self.assertEqual(TomlCategoryStore(self.category_store.path).load().model_dump(mode="json"), payload)
        self.assertEqual(self.request("/categories"), (200, payload["categories"]))
        self.assertEqual(self.request("/transactions/1/category", method="PATCH", body={"category": "travel"}),
                         (200, {"id": 1, "category": "travel"}))
        payload["categories"][0]["label"] = "Trips"
        self.assertEqual(self.request("/settings/categories", method="PUT", body=payload)[0], 200)
        self.assertEqual(self.request("/categories")[1][0]["label"], "Trips")
        self.assertEqual(self.api.get_transactions()[0]["category"], "travel")

    def test_group_settings_round_trip_without_rewriting_transactions_or_rules(self):
        self.save_transaction("fixture-grouped", category="custom")
        self.save_transaction("fixture-independent", category="lend")
        before = list(self.database.connection.iterdump())
        payload = {
            "categories": [{"id": "custom", "label": "Custom"}, {"id": "lend", "label": "Lend"}],
            "rules": [{"category": "custom", "keywords": ["example merchant"], "transaction_type": None}],
            "groups": [{"id": "needs", "label": "Example needs"}],
            "category_groups": {"custom": "needs"},
            "income_group": "needs",
        }
        self.assertEqual(self.request("/settings/categories", method="PUT", body=payload), (200, payload))
        self.assertEqual(self.request("/settings/categories"), (200, payload))
        payload["groups"][0]["label"] = "Renamed needs"
        self.assertEqual(self.request("/settings/categories", method="PUT", body=payload), (200, payload))
        payload["category_groups"] = {}
        self.assertEqual(self.request("/settings/categories", method="PUT", body=payload), (200, payload))
        self.assertEqual(list(self.database.connection.iterdump()), before)
        self.assertEqual(self.category_store.load().rules[0].category, "custom")
        self.assertEqual(self.request("/categories"), (200, payload["categories"]))

    def test_group_settings_reject_invalid_links_without_replacing_saved_config(self):
        original = self.category_store.path.read_bytes()
        for extra in (
            {"income_group": "missing"},
            {"category_groups": {"missing": "needs"}},
            {"category_groups": {"custom": "missing"}},
            {"category_groups": {"custom": ["needs", "other"]}},
            {"groups": [{"id": "needs", "label": "One"}, {"id": "needs", "label": "Two"}]},
        ):
            payload = {"categories": [{"id": "custom", "label": "Custom"}],
                       "groups": [{"id": "needs", "label": "Needs"}], **extra}
            with self.subTest(extra=extra):
                self.assertEqual(self.request("/settings/categories", method="PUT", body=payload)[0], 422)
                self.assertEqual(self.category_store.path.read_bytes(), original)

    def test_legacy_settings_request_defaults_to_no_groups_or_assignments(self):
        payload = {"categories": [{"id": "custom", "label": "Custom"}], "rules": []}
        status, body = self.request("/settings/categories", method="PUT", body=payload)
        self.assertEqual(status, 200)
        self.assertEqual(body, {**payload, "groups": [], "category_groups": {}, "income_group": None})

    def test_invalid_settings_are_rejected_without_changing_private_file(self):
        original = self.category_store.path.read_bytes()
        for payload in (
            {},
            {"categories": [{"id": "custom", "label": ""}]},
            {"categories": [{"id": "custom", "label": "One"}, {"id": "custom", "label": "Two"}]},
            {"rules": [{"category": "missing", "keywords": ["example"]}]},
            {"extra": "example"},
            [],
        ):
            with self.subTest(payload=payload):
                self.assertEqual(self.request("/settings/categories", method="PUT", body=payload)[0], 422)
                self.assertEqual(self.category_store.path.read_bytes(), original)

    def test_config_edits_are_live_and_missing_file_has_no_builtin_fallback(self):
        self.category_store.path.unlink()
        self.assertEqual(self.request("/categories"), (200, []))
        self.assertEqual(self.request("/settings/categories"), (200, {"categories": [], "rules": [], "groups": [], "category_groups": {}, "income_group": None}))
        self.save_transaction("fixture-one")
        self.assertEqual(self.request("/transactions/1/category", method="PATCH", body={"category": "salary"})[0], 422)
        self.category_store.path.write_text('[categories]\ncustom = "Custom"\n')
        self.assertEqual(self.request("/categories"), (200, [{"id": "custom", "label": "Custom"}]))
        self.assertEqual(self.request("/transactions/1/category", method="PATCH", body={"category": "custom"})[0], 200)
        self.assertEqual(self.request("/settings/categories", method="PUT", body={"categories": [], "rules": []})[0], 200)
        self.assertEqual(self.api.get_transactions()[0]["category"], "custom")
        self.assertEqual(self.request("/transactions/1/category", method="PATCH", body={"category": "custom"})[0], 422)
        self.assertEqual(self.request("/transactions/1/category", method="PATCH", body={"category": None})[0], 200)

    def test_invalid_file_returns_safe_errors_and_can_be_repaired_through_settings_api(self):
        self.category_store.path.write_text('private = "fictional private keyword"\n')
        for path in ("/categories", "/settings/categories"):
            with self.subTest(path=path):
                status, body = self.request(path)
                self.assertEqual(status, 503)
                self.assertNotIn("fictional private keyword", json.dumps(body))
        self.assertEqual(self.request("/settings/categories", method="PUT", body={"categories": [], "rules": []})[0], 200)
        self.assertEqual(self.request("/categories"), (200, []))

    def test_category_update_returns_404_for_a_missing_transaction(self):
        self.save_transaction("fixture-one")
        self.assertEqual(self.request(
            "/transactions/999/category", method="PATCH", body={"category": "salary"},
        ), (404, {"detail": "Transaction not found"}))
        self.assertEqual(len(self.api.get_transactions()), 1)
        self.assertIsNone(self.api.get_transactions()[0]["category"])

    def test_category_update_rejects_invalid_ids_and_bodies_without_changing_data(self):
        self.save_transaction("fixture-one")
        self.database.update_transaction_category(1, "necessary")
        original_rows = self.api.get_transactions()
        for value in ("", "Salary", "salary ", "unknown", 1, True, [], {}, "salary'; DROP TABLE transactions; --"):
            with self.subTest(value=value):
                status, body = self.request(
                    "/transactions/1/category", method="PATCH", body={"category": value},
                )
                self.assertEqual(status, 422)
                self.assertIn("detail", body)
        for payload in ({}, {"category": "salary", "amount": "999"}, [], "salary", b"null", b'{"category":'):
            with self.subTest(payload=payload):
                self.assertEqual(self.request(
                    "/transactions/1/category", method="PATCH", body=payload,
                )[0], 422)
        self.assertEqual(self.request("/transactions/1/category", method="PATCH")[0], 422)
        for transaction_id in ("0", "-1", "not-an-id", "1 OR 1=1"):
            with self.subTest(transaction_id=transaction_id):
                self.assertEqual(self.request(
                    f"/transactions/{transaction_id}/category", method="PATCH", body={"category": "salary"},
                )[0], 422)
        self.assertEqual(self.api.get_transactions(), original_rows)

    def test_no_selection_and_explicit_empty_selection_return_all_time(self):
        self.save_calendar_transactions()
        for selection in ({}, {"years": [], "months": []}, {"period": "all"}):
            with self.subTest(selection=selection), patch.object(self.api, "datetime") as clock:
                clock.now.return_value = datetime(2003, 1, 1)
                self.assertEqual(len(self.api.get_transactions(**selection)), 9)
                self.assertEqual(self.api.get_overview(**selection), {
                    "total_debits": 105, "total_credits": 260, "net_cashflow": 155,
                    "upi_debits": 70, "credit_card_debits": 35, "average_daily_expense": 0.14,
                })

    def test_year_and_month_selections_filter_rows_and_every_card_consistently(self):
        self.save_calendar_transactions()
        cases = (
            ({"years": [2001]}, [6, 5, 4, 3, 2], (40, 110, 70, 10, 30, 0.11)),
            ({"years": [2001], "months": ["2001-01", "2001-03"]},
             [5, 4, 2], (40, 40, 0, 10, 30, 0.65)),
            ({"years": [2000, 2002], "months": ["2002-01"]},
             [7, 1], (65, 0, -65, 60, 5, 0.16)),
            ({"years": [2001, 2002], "months": ["2001-01", "2002-12"]},
             [8, 2], (10, 70, 60, 10, 0, 0.16)),
            ({"years": [2001, 2002]}, [8, 7, 6, 5, 4, 3, 2], (100, 180, 80, 70, 30, 0.14)),
            ({"years": [2001, 2001], "months": ["2001-01", "2001-01"]},
             [2], (10, 0, -10, 10, 0, 0.32)),
            ({"years": [1999]}, [], (0, 0, 0, 0, 0, 0)),
            ({"years": [2001], "period": "month"},
             [6, 5, 4, 3, 2], (40, 110, 70, 10, 30, 0.11)),
        )
        keys = ("total_debits", "total_credits", "net_cashflow", "upi_debits", "credit_card_debits",
                "average_daily_expense")
        for selection, ids, totals in cases:
            with self.subTest(selection=selection):
                rows = self.api.get_transactions(**selection)
                self.assertEqual([row["id"] for row in rows], ids)
                overview = self.api.get_overview(**selection)
                self.assertEqual(overview, dict(zip(keys, totals)))
                # Verify the summary independently against the selected rows.
                net = sum(Decimal(row["amount"]) * (1 if row["transaction_type"] == "credit" else -1)
                          for row in rows)
                self.assertEqual(Decimal(str(overview["net_cashflow"])), net)

    def test_removing_last_month_returns_full_year_and_clearing_years_returns_all(self):
        self.save_calendar_transactions()
        self.assertEqual(len(self.api.get_transactions(years=[2001], months=["2001-01"])), 1)
        self.assertEqual(len(self.api.get_transactions(years=[2001], months=[])), 5)
        self.assertEqual(len(self.api.get_transactions(years=[], months=[])), 9)

    def test_leap_day_and_timestamp_offsets_use_the_displayed_calendar_date(self):
        self.save_transaction("fixture-leap", transaction_date=datetime(2000, 2, 29, 23, 59, 59))
        self.save_transaction("fixture-after-leap", transaction_date=datetime(2000, 3, 1))
        self.save_transaction("fixture-offset", transaction_date=datetime(
            2001, 1, 1, 0, 15, tzinfo=timezone(timedelta(hours=5, minutes=30))))
        self.assertEqual(self.api.get_years(), [2001, 2000])
        rows = self.api.get_transactions(years=[2000], months=["2000-02"])
        self.assertEqual([row["id"] for row in rows], [1])
        rows = self.api.get_transactions(years=[2001], months=["2001-01"])
        self.assertEqual([row["id"] for row in rows], [3])

    def test_legacy_periods_exclude_dates_beyond_the_current_month_or_year(self):
        today, next_month, next_year = self.database.connection.execute("""
            SELECT date('now'), date('now', 'start of month', '+1 month'),
                   date('now', 'start of year', '+1 year')
        """).fetchone()
        for message_id, date, amount in (
            ("fixture-today", today, "10"), ("fixture-next-month", next_month, "20"),
            ("fixture-next-year", next_year, "30"),
        ):
            self.save_transaction(message_id, transaction_date=datetime.fromisoformat(date),
                                  amount=Decimal(amount), transaction_type="credit")
        self.assertEqual(self.api.get_overview(period="month")["total_credits"], 10)
        self.assertEqual([row["id"] for row in self.api.get_transactions(period="month")], [1])
        expected = 30 if next_month[:4] == today[:4] else 10
        self.assertEqual(self.api.get_overview(period="year")["total_credits"], expected)
        self.assertNotIn(3, [row["id"] for row in self.api.get_transactions(period="year")])

    def test_invalid_calendar_selections_are_rejected_by_both_handlers(self):
        selections = (
            {"years": [0]}, {"years": [10000]}, {"months": ["2001-01"]},
            {"years": [2001], "months": ["2002-01"]}, {"period": "week"},
        ) + tuple({"years": [2001], "months": [month]} for month in (
            "2001-00", "2001-13", "2001-1", "2001-01-01", "", "not-a-month",
            "2001-01' OR 1=1 --",
        ))
        for selection in selections:
            for handler in (self.api.get_overview, self.api.get_transactions):
                with self.subTest(selection=selection, handler=handler.__name__):
                    with self.assertRaises(HTTPException) as raised:
                        handler(**selection)
                    self.assertEqual(raised.exception.status_code, 422)

    def test_requests_parse_repeated_year_and_month_query_parameters(self):
        self.save_calendar_transactions()
        parameters = [("years", 2000), ("years", 2002), ("months", "2002-01")]
        status, overview = self.request("/overview", parameters)
        self.assertEqual(status, 200)
        self.assertEqual(overview["total_debits"], 65)
        status, rows = self.request("/transactions", parameters)
        self.assertEqual(status, 200)
        self.assertEqual([row["id"] for row in rows], [7, 1])
        self.assertEqual(len(self.request("/transactions")[1]), 9)
        self.assertEqual(self.request("/overview")[1]["total_credits"], 260)

    def test_invalid_query_parameters_return_422_responses(self):
        for parameters in (
            [("years", "not-a-year")], [("years", 0)], [("years", 10000)],
            [("months", "2001-01")], [("years", 2001), ("months", "2002-01")],
            [("years", 2001), ("months", "2001-13")], [("period", "week")],
        ):
            for path in ("/overview", "/transactions", "/analysis/summary"):
                with self.subTest(path=path, parameters=parameters):
                    status, body = self.request(path, parameters)
                    self.assertEqual(status, 422)
                    self.assertIn("detail", body)
