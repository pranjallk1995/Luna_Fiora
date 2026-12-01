"""The HTTP API and the MCP tools, each over a fake service, Gmail import and Drive import."""

import unittest
from datetime import date
from decimal import Decimal

from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from app.transport.http_routes import FioraHTTPRoutes
from app.transport.mcp_tools import FioraMCPTools

TOKEN = "t" * 32
AUTH = {"authorization": f"Bearer {TOKEN}"}
GOAL = {"name": "Bike", "target_amount": 1200, "target_date": "2027-06-01"}


class FakeServer:
    """Collects routes and tools as FastMCP would."""
    def __init__(self): self.routes = []; self.tools = {}
    def custom_route(self, path, methods):
        def add(endpoint): self.routes.append(Route(path, endpoint, methods=methods)); return endpoint
        return add
    def tool(self):
        def add(function): self.tools[function.__name__] = function; return function
        return add


class FakeService:
    def __init__(self): self.calls = []
    def __getattr__(self, name):
        def call(*args): self.calls.append((name, *args)); return {"called": name, "amount": Decimal("2.50"), "on": date(2026, 1, 2)}
        return call


class FakeOAuth:
    def __init__(self, user="owner"): self.user = user
    def authorization_url(self): return "https://accounts.example/auth"
    def user_of(self, state):
        if state == "bad": raise ValueError("The sign-in link has expired")
        return self.user


class FakeImports:
    def __init__(self): self.oauth = FakeOAuth(); self.state = {"configured": True, "connected": False, "sign_in_expired": False}
    def sync_all(self, service): return {"added": 1}
    def status(self): return dict(self.state)
    def disconnect(self): return {"connected": False}
    def connect(self, url, state): return "me@example.com"


class FakeDrive(FakeImports):
    def __init__(self): super().__init__(); self.imported = []
    def folders(self, parent): return [{"folder_id": "f1", "parent": parent}]
    def import_folder(self, folder, recursive, password): self.imported.append((folder, recursive, password)); return {"job_id": "j1"}
    def jobs(self, limit): return [{"job_id": "j1", "limit": limit}]
    def job(self, job_id): return {"job_id": job_id}


class HTTPRoutesTests(unittest.TestCase):
    def setUp(self):
        self.server, self.service, self.imports, self.drive = FakeServer(), FakeService(), FakeImports(), FakeDrive()
        FioraHTTPRoutes(self.server, self.service, self.imports, self.drive, TOKEN)
        self.client = TestClient(Starlette(routes=self.server.routes))

    def get(self, path, **kw): return self.client.get(path, headers=AUTH, **kw)

    def test_health_is_public_and_the_rest_needs_the_token(self):
        self.assertEqual(self.client.get("/health").json()["status"], "ok")
        self.assertEqual(self.client.get("/api/goals").status_code, 401)

    def test_dates_default_to_this_month_and_values_become_json(self):
        body = self.get("/api/dashboard").json()
        self.assertEqual(body, {"called": "dashboard", "amount": 2.5, "on": "2026-01-02"})
        name, start, end = self.service.calls[-1]
        self.assertEqual((start.day, end), (1, date.today()))
        self.get("/api/analytics", params={"start": "2026-01-01", "end": "2026-01-31"})
        self.assertEqual(self.service.calls[-1], ("analytics", date(2026, 1, 1), date(2026, 1, 31)))

    def test_resources_list_create_update_and_delete(self):
        self.get("/api/transactions", params={"start": "2026-02-01", "end": "2026-02-28"})
        self.assertEqual(self.service.calls[-1], ("list", "transactions", date(2026, 2, 1), date(2026, 2, 28)))
        self.get("/api/goals")
        self.assertEqual(self.service.calls[-1], ("list", "goals"))
        self.client.post("/api/goals", json=GOAL, headers=AUTH)
        self.assertEqual(self.service.calls[-1], ("create", "goals", GOAL))
        self.client.put("/api/reminders/4", json={"title": "Rent"}, headers=AUTH)
        self.assertEqual(self.service.calls[-1], ("update", "reminders", 4, {"title": "Rent"}))
        self.client.delete("/api/commitments/9", headers=AUTH)
        self.assertEqual(self.service.calls[-1], ("delete", "commitments", 9))
        self.get("/api/goals/3/projection")
        self.assertEqual(self.service.calls[-1], ("goal_projection", 3))

    def test_errors_become_400_and_invalid_input_422(self):
        from pydantic import BaseModel
        class Model(BaseModel): amount: int
        def invalid(*args): Model.model_validate({"amount": "x"})
        def failing(*args): raise ValueError("Goal not found")
        self.service.goal_projection = failing
        response = self.get("/api/goals/3/projection")
        self.assertEqual((response.status_code, response.json()["error"]), (400, "Goal not found"))
        self.service.create = invalid
        response = self.client.post("/api/goals", json={}, headers=AUTH)
        self.assertEqual((response.status_code, response.json()["error"]), (422, "Invalid request"))
        self.assertEqual(self.get("/api/dashboard", params={"start": "never"}).status_code, 400)

    def test_gmail_routes(self):
        self.assertEqual(self.client.post("/api/gmail/sync", headers=AUTH).json(), {"added": 1})
        self.assertFalse(self.get("/api/gmail/status").json()["connected"])
        self.assertEqual(self.client.post("/api/gmail/disconnect", headers=AUTH).json(), {"connected": False})
        self.assertEqual(self.get("/api/gmail/authorization-url").json()["url"], "https://accounts.example/auth")

    def test_drive_routes(self):
        self.assertTrue(self.get("/api/drive/status").json()["configured"])
        self.assertIn("url", self.get("/api/drive/authorization-url").json())
        self.assertEqual(self.client.post("/api/drive/disconnect", headers=AUTH).json(), {"connected": False})
        self.assertEqual(self.get("/api/drive/folders", params={"parent": "p1"}).json()["folders"][0]["parent"], "p1")
        self.assertIsNone(self.get("/api/drive/folders").json()["folders"][0]["parent"])
        self.client.post("/api/imports/drive-folder", json={"folder": "Statements", "recursive": False}, headers=AUTH)
        self.assertEqual(self.drive.imported[-1], ("Statements", False, None))
        self.assertEqual(self.get("/api/imports", params={"limit": 3}).json()["jobs"][0]["limit"], 3)
        self.assertEqual(self.get("/api/imports/j7").json(), {"job_id": "j7"})

    def test_callbacks_say_what_happened_and_escape_what_they_echo(self):
        for path, name in (("/api/gmail/callback", "Gmail"), ("/api/drive/callback", "Google Drive")):
            ok = self.client.get(path, params={"state": "s", "code": "c"})
            self.assertEqual(ok.status_code, 200)
            self.assertIn(f"{name} connected", ok.text)
            denied = self.client.get(path, params={"error": "<b>denied</b>"})
            self.assertEqual(denied.status_code, 400)
            self.assertIn("&lt;b&gt;denied", denied.text)
            expired = self.client.get(path, params={"state": "bad"})
            self.assertEqual(expired.status_code, 400)
            self.assertIn("has expired", expired.text)


class MCPToolsTests(unittest.TestCase):
    def setUp(self):
        self.server, self.service, self.imports, self.drive = FakeServer(), FakeService(), FakeImports(), FakeDrive()
        FioraMCPTools(self.server, self.service, self.imports, self.drive)
        self.tools = self.server.tools

    def test_transactions(self):
        self.tools["list_transactions"]()
        self.assertEqual(self.service.calls[-1], ("list", "transactions", None, None))
        self.tools["list_transactions"]("2026-01-01", "2026-01-31")
        self.assertEqual(self.service.calls[-1], ("list", "transactions", date(2026, 1, 1), date(2026, 1, 31)))
        self.tools["add_transaction"]("2026-01-05", "expense", 12.5, "Cafe")
        self.assertEqual(self.service.calls[-1][2]["merchant"], "Cafe")
        self.tools["update_transaction"](4, "2026-01-05", "expense", 13, "Cafe")
        name, resource, item_id, payload = self.service.calls[-1]
        self.assertEqual((name, item_id, "transaction_id" in payload), ("update", 4, False))
        self.tools["delete_transaction"](4)
        self.assertEqual(self.service.calls[-1], ("delete", "transactions", 4))

    def test_commitments_goals_and_reminders(self):
        steps = [
            ("list_commitments", (), ("list", "commitments")),
            ("create_commitment", ("emi", "Car", 300, 5, "2026-01-01"), "create"),
            ("update_commitment", (2, "emi", "Car", 300, 5, "2026-01-01"), "update"),
            ("delete_commitment", (2,), ("delete", "commitments", 2)),
            ("list_goals", (), ("list", "goals")),
            ("create_goal", ("Bike", 1200, "2027-01-01"), "create"),
            ("update_goal", (3, "Bike", 1200, "2027-01-01"), "update"),
            ("delete_goal", (3,), ("delete", "goals", 3)),
            ("estimate_goal_savings", (3,), ("goal_projection", 3)),
            ("list_reminders", (), ("list", "reminders")),
            ("create_reminder", ("Rent", "2026-02-01T09:00"), "create"),
            ("update_reminder", (5, "Rent", "2026-02-01T09:00"), "update"),
            ("delete_reminder", (5,), ("delete", "reminders", 5)),
            ("financial_analytics", ("2026-01-01", "2026-01-31"), ("analytics", date(2026, 1, 1), date(2026, 1, 31))),
        ]
        for tool, args, expected in steps:
            self.tools[tool](*args)
            call = self.service.calls[-1]
            self.assertEqual(call if isinstance(expected, tuple) else call[0], expected, tool)
            if call[0] == "update":
                self.assertFalse(any(key.endswith("_id") and key != "entity_id" for key in call[3]), tool)

    def test_status_offers_a_sign_in_link_only_when_one_is_needed(self):
        for tool, source in (("gmail_status", self.imports), ("google_drive_status", self.drive)):
            self.assertIn("authorization_url", self.tools[tool]())
            source.state["connected"] = True
            self.assertNotIn("authorization_url", self.tools[tool]())
            source.state["sign_in_expired"] = True
            self.assertIn("authorization_url", self.tools[tool]())

    def test_gmail_sync_and_drive_imports(self):
        self.assertEqual(self.tools["sync_gmail_transactions"](), {"added": 1})
        self.assertEqual(self.tools["list_drive_folders"]("p")["folders"][0]["parent"], "p")
        self.assertEqual(self.tools["import_drive_folder"]("Statements", True, "pw"), {"job_id": "j1"})
        self.assertEqual(self.drive.imported[-1], ("Statements", True, "pw"))
        self.assertEqual(self.tools["get_drive_import_job"]("j2"), {"job_id": "j2"})
        self.assertEqual(self.tools["list_drive_import_jobs"](4)["jobs"][0]["limit"], 4)


if __name__ == "__main__":
    unittest.main()
