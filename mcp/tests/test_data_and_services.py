"""The repositories, tenant schemas, service, model extractor and Gmail worker, over fake connections."""

import tempfile
import threading
import unittest
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock

from app.core import tenancy
from app.data import tenants
from app.data.repositories import DriveImportRepository, FinanceRepository
from app.integrations.ollama import OllamaExtractor
from app.services.application import FioraService
from app.services.workers import GmailWorker


class FakeCursor:
    """Records each query and answers from queued results."""
    def __init__(self, results=()): self.queries = []; self.results = list(results)
    def execute(self, query, params=()): self.queries.append((" ".join(str(query).split()), list(params))); return self
    def _next(self): return self.results.pop(0) if self.results else None
    def fetchone(self): return self._next()
    def fetchall(self): return self._next() or []


class FakeDB:
    def __init__(self, *results): self.c = FakeCursor(results)
    @contextmanager
    def cursor(self): yield self.c


class FinanceRepositoryTests(unittest.TestCase):
    def test_list_filters_transactions_by_dates_only(self):
        db = FakeDB([{"id": 1}])
        repo = FinanceRepository(db)
        self.assertEqual(repo.list("transactions", date(2026, 1, 1), date(2026, 1, 31)), [{"id": 1}])
        repo.list("goals")
        (first, params), (second, _) = db.c.queries
        self.assertIn("BETWEEN", first)
        self.assertEqual(params, [date(2026, 1, 1), date(2026, 1, 31)])
        self.assertEqual(second, "SELECT * FROM goals ORDER BY id DESC")

    def test_unknown_tables_are_refused(self):
        repo = FinanceRepository(FakeDB())
        for call in (lambda: repo.list("users"), lambda: repo.create("users", {}),
                     lambda: repo.update("users", 1, {}), lambda: repo.delete("users", 1)):
            with self.assertRaisesRegex(ValueError, "Unsupported"):
                call()

    def test_create_update_and_delete(self):
        db = FakeDB({"id": 2}, {"id": 2, "name": "Bike"}, None, {"id": 2}, None)
        repo = FinanceRepository(db)
        self.assertEqual(repo.create("goals", {"name": "Bike", "notes": None}), {"id": 2})
        self.assertEqual(db.c.queries[-1], ("INSERT INTO goals (name,notes) VALUES (%s,%s) RETURNING *", ["Bike", None]))
        self.assertEqual(repo.update("goals", 2, {"name": "Bike", "notes": None})["name"], "Bike")
        self.assertEqual(db.c.queries[-1], ("UPDATE goals SET name=%s WHERE id=%s RETURNING *", ["Bike", 2]))
        with self.assertRaisesRegex(ValueError, "Goal not found"):
            repo.update("goals", 9, {"name": "x"})
        self.assertTrue(repo.delete("goals", 2))
        self.assertFalse(repo.delete("goals", 3))

    def test_analytics_totals_and_nets(self):
        totals = [{"kind": "income", "total": Decimal(100)}, {"kind": "expense", "total": Decimal(30)}]
        repo = FinanceRepository(FakeDB(totals, [{"category": "Food"}], [{"day": date(2026, 1, 2)}]))
        result = repo.analytics(date(2026, 1, 1), date(2026, 1, 31))
        self.assertEqual((result["income"], result["expense"], result["net"]), (100, 30, 70))
        self.assertEqual(result["categories"], [{"category": "Food"}])
        empty = FinanceRepository(FakeDB()).analytics(date(2026, 1, 1), date(2026, 1, 31))
        self.assertEqual((empty["net"], empty["trend"]), (0, []))


class DriveImportRepositoryTests(unittest.TestCase):
    def test_connection_and_jobs(self):
        db = FakeDB({"email": "me@example.com"}, {"job_id": "j1"}, {"folder_id": "f"}, {"job_id": "j1"},
                    [{"job_id": "j1"}], [{"job_id": "j1"}, {"job_id": "j2"}], [{"file_id": "a"}])
        repo = DriveImportRepository(db)
        self.assertEqual(repo.connection()["email"], "me@example.com")
        repo.save_connection("me@example.com", "secret")
        repo.delete_connection()
        self.assertEqual(repo.create_job("f", "Statements", True), "j1")
        self.assertEqual(repo.job_request("j1"), {"folder_id": "f"})
        self.assertEqual(repo.job("j1"), {"job_id": "j1"})
        self.assertEqual(repo.jobs(5), [{"job_id": "j1"}])
        self.assertEqual(repo.unfinished_jobs(), ["j1", "j2"])
        self.assertEqual(repo.files("j1"), [{"file_id": "a"}])
        repo.update_job("j1", started=True, finished=True, status="done", total=3)
        query, params = db.c.queries[-1]
        self.assertIn("status=%s,total=%s,started_at=COALESCE(started_at,NOW()),finished_at=NOW()", query)
        self.assertEqual(params, ["done", 3, "j1"])

    def test_files_seen_and_recorded(self):
        db = FakeDB({"found": 1}, None, {"found": 1})
        repo = DriveImportRepository(db)
        self.assertTrue(repo.file_recorded("j1", "a"))
        self.assertFalse(repo.file_recorded("j1", "b"))
        self.assertTrue(repo.already_imported("a", "v1"))
        file = {"file_id": "a", "version": "v1", "name": "s.pdf", "path": "/s.pdf", "outcome": "imported",
                "added": 2, "matched": 1, "rejected": 0, "error": None}
        repo.record_file("j1", file)
        self.assertEqual(db.c.queries[-1][1][:3], ["j1", "a", "v1"])

    def test_new_transactions_skip_the_ones_already_there(self):
        when = datetime(2026, 1, 5)
        rows = [{"occurred_at": when, "amount": 5, "kind": "expense", "external_id": "drive:1"},
                {"occurred_at": when, "amount": 7, "kind": "expense", "external_id": "drive:2"},
                {"occurred_at": when, "amount": 9, "kind": "income", "external_id": "drive:3"}]
        # Row 1 matches one from Gmail; row 2 is added; row 3 was added before (conflict, nothing returned).
        db = FakeDB({"1": 1}, None, {"id": 8}, None, None)
        self.assertEqual(DriveImportRepository(db).add_new_transactions(rows, "drive:%"), (1, 1))


class FakeConnection:
    def __init__(self, answers=None): self.queries = []; self.answers = answers or {}
    def execute(self, query, params=()):
        text = query if isinstance(query, str) else repr(query)
        self.queries.append(text)
        return FakeCursor([next((rows for key, rows in self.answers.items() if key in text), [])])


class TenantSchemasTests(unittest.TestCase):
    def schemas(self, **answers):
        self.connection = FakeConnection(answers)
        self.created = []

        @contextmanager
        def transaction(): yield self.connection
        return tenants.TenantSchemas(transaction, self.created.append)

    def test_ensure_creates_once_and_fills_defaults_as_the_person(self):
        schemas = self.schemas()
        seen = []
        schemas.after_create = lambda: seen.append(tenancy.current())
        schemas.ensure("new91")
        schemas.ensure("new91")
        self.assertEqual((self.created, seen), ([self.connection], ["new91"]))
        self.assertTrue(any("u_new91" in query for query in self.connection.queries))

    def test_a_failed_creation_is_tried_again(self):
        schemas = self.schemas()
        schemas.create_tables = mock.Mock(side_effect=[RuntimeError("down"), None])
        with self.assertRaises(RuntimeError):
            schemas.ensure("new92")
        schemas.ensure("new92")
        self.assertEqual(schemas.create_tables.call_count, 2)

    def test_adopting_public_tables(self):
        self.assertEqual(self.schemas().adopt_public_tables(), 0)
        schemas = self.schemas(**{"c.relname": [{"name": "goals"}, ("reminders",)], "regprocedure": [("f()",)]})
        self.assertEqual(schemas.adopt_public_tables(), 2)
        self.assertEqual(sum("SET SCHEMA" in query for query in self.connection.queries), 3)

    def test_users_owner_first_and_finding_who_has_a_row(self):
        schemas = self.schemas(nspname=[("u_zz",), {"nspname": "u_owner"}, ("u_BAD",)])
        self.assertEqual(schemas.users(), ["owner", "zz"])
        self.connection.answers["FROM links"] = [{"x": 1}]
        self.assertEqual(schemas.user_with("SELECT 1 FROM links WHERE id=%s", ("l",)), "owner")
        self.connection.answers.pop("FROM links")
        self.assertIsNone(schemas.user_with("SELECT 1 FROM links WHERE id=%s", ("l",)))

    def test_removing_a_person_drops_their_schema(self):
        schemas = self.schemas()
        schemas.ensure("gone91")
        schemas.remove("gone91")
        self.assertTrue(any("DROP SCHEMA" in query for query in self.connection.queries))
        self.assertNotIn("gone91", schemas._ready)

    def test_vault_folders(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "loose.txt").write_text("x")
            self.assertEqual(tenants.adopt_loose_files(root), 1)
            self.assertTrue((root / "u_owner" / "loose.txt").exists())
            self.assertEqual(tenants.adopt_loose_files(root), 0)
            (root / "loose.txt").write_text("again")
            with self.assertRaisesRegex(RuntimeError, "already exists"):
                tenants.adopt_loose_files(root)
            (root / "u_gone91").mkdir()
            tenants.remove_folder(root, "gone91")
            tenants.remove_folder(root, "gone91")
            self.assertFalse((root / "u_gone91").exists())


class DatabaseTests(unittest.TestCase):
    def test_cursor_uses_the_persons_schema(self):
        with mock.patch("app.data.database.ConnectionPool") as pool:
            from app.data.database import Database
            db = Database("postgresql://example")
            db.tenants.ensure = mock.Mock()
            db.tenants.adopt_public_tables = mock.Mock(return_value=0)
            db.open(); db.initialize()
            with db.cursor() as cursor:
                self.assertIsNotNone(cursor)
            db.close()
        db.tenants.ensure.assert_called_once_with("owner")
        connection = pool.return_value.connection.return_value.__enter__.return_value
        self.assertIn("u_owner", connection.execute.call_args[0][1][0])
        pool.return_value.open.assert_called_once_with(wait=True)
        pool.return_value.close.assert_called_once()


class FakeRepo:
    def __init__(self): self.rows = {"goals": [{"id": 1, "target_amount": Decimal(1200), "current_amount": Decimal(200),
                                                "target_date": date.today() + timedelta(days=95)}]}
    def list(self, resource, start=None, end=None): return self.rows.get(resource, [])
    def create(self, resource, values): return values
    def update(self, resource, item_id, values): return {"id": item_id, **values}
    def delete(self, resource, item_id): return item_id == 1
    def analytics(self, start, end): return {"net": 0}


class FioraServiceTests(unittest.TestCase):
    def setUp(self): self.service = FioraService(FakeRepo())

    def test_payloads_are_validated(self):
        created = self.service.create("goals", {"name": "Bike", "target_amount": 1200, "target_date": "2027-01-01"})
        self.assertEqual((created["priority"], created["target_date"]), ("medium", date(2027, 1, 1)))
        self.assertEqual(self.service.update("reminders", 4, {"title": "Rent", "due_at": "2026-02-01T09:00"})["id"], 4)
        with self.assertRaises(Exception):
            self.service.create("goals", {"name": ""})
        self.assertEqual(self.service.delete("goals", 1), {"deleted": True, "id": 1})

    def test_dashboard_and_projection(self):
        board = self.service.dashboard(date(2026, 1, 1), date(2026, 1, 31))
        self.assertEqual(set(board), {"analytics", "transactions", "commitments", "goals", "reminders"})
        projection = self.service.goal_projection(1)
        self.assertEqual(projection["remaining"], 1000)
        self.assertEqual(projection["monthly_saving_required"], Decimal(1000) / projection["months_remaining"])
        with self.assertRaisesRegex(ValueError, "Goal not found"):
            self.service.goal_projection(2)


class OllamaExtractorTests(unittest.TestCase):
    def answer(self, text):
        response = mock.Mock()
        response.json.return_value = {"response": text}
        return mock.patch("app.integrations.ollama.httpx.post", return_value=response)

    def test_statement_rows_keep_only_objects(self):
        extractor = OllamaExtractor("http://ollama/", "model")
        with self.answer('{"transactions":[{"amount":5},"junk"]}') as post:
            self.assertEqual(extractor.transactions("s.pdf", "text"), [{"amount": 5}])
        self.assertEqual(post.call_args[0][0], "http://ollama/api/generate")
        with self.answer('[{"amount":5}]'):
            self.assertEqual(extractor.transactions("s.pdf", "text"), [{"amount": 5}])
        with self.answer('{"transactions":"none"}'):
            self.assertEqual(extractor.transactions("s.pdf", "text"), [])

    def test_an_email_gives_one_transaction_or_none(self):
        extractor = OllamaExtractor("http://ollama", "model")
        with self.answer('{"amount":12,"kind":"expense"}'):
            self.assertEqual(extractor.extract("Debit", "body")["amount"], 12)
        with self.answer("null"):
            self.assertIsNone(extractor.extract("Hello", "body"))


class GmailWorkerTests(unittest.TestCase):
    def test_syncs_each_person_and_survives_failures(self):
        synced = threading.Event()
        seen = []

        class Imports:
            def sync_all(self, finance):
                seen.append(tenancy.current())
                if tenancy.current() == "bad1": raise RuntimeError("Gmail down")
                synced.set()

        calls = iter([RuntimeError("database down")])
        def users():
            failure = next(calls, None)
            if failure: raise failure
            return ["bad1", "owner"]

        worker = GmailWorker(Imports(), object(), 0.01, users)
        worker.start()
        self.assertTrue(synced.wait(5))
        worker.stop()
        self.assertEqual(seen[:2], ["bad1", "owner"])


if __name__ == "__main__":
    unittest.main()
