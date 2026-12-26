from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.entitlements import Entitlements
from app.main import create_app


class EntitlementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "test.db"
        self.now = datetime(2026, 6, 30, 23, 59, 59, tzinfo=timezone.utc)
        self.store = Entitlements(self.db, clock=lambda: self.now)
        self.key = self.store.create_tenant("acme", "starter")
        self.other_key = self.store.create_tenant("other", "growth")
        self.client = TestClient(create_app(store=self.store))
        self.addCleanup(self.client.close)

    def request(self, method, path, key=None, **kwargs):
        return self.client.request(method, path, headers={"Authorization": f"Bearer {key or self.key}"}, **kwargs)

    def usage(self, key=None):
        return self.request("GET", "/v1/usage", key=key).json()["features"]

    def event(self, units=1, feature="api_requests", event_key="event-1", key=None):
        return self.request("POST", "/v1/usage/events", key=key,
                            json={"feature": feature, "units": units, "event_key": event_key})

    def test_auth_required(self):
        for path in ("/v1/usage", "/v1/features", "/v1/audit"):
            self.assertEqual(self.client.get(path).status_code, 401)
        self.assertEqual(self.event(key="invalid").status_code, 401)

    def test_keys_are_hashed_and_unique(self):
        self.assertNotEqual(self.key, self.other_key)
        with sqlite3.connect(self.db) as conn:
            stored = conn.execute("SELECT token_hash FROM tenants WHERE id='acme'").fetchone()[0]
        self.assertNotIn(self.key, stored)
        self.assertEqual(len(stored), 64)

    def test_catalog_differs_by_plan(self):
        starter = self.request("GET", "/v1/features").json()
        growth = self.request("GET", "/v1/features", key=self.other_key).json()
        self.assertFalse(starter["features"]["export_rows"]["enabled"])
        self.assertEqual(growth["features"]["export_rows"]["limit"], 5000)

    def test_check_does_not_consume(self):
        response = self.request("POST", "/v1/entitlements/check", json={"feature": "api_requests", "units": 100})
        self.assertTrue(response.json()["allowed"])
        self.assertEqual(self.usage()["api_requests"]["used"], 0)

    def test_quota_boundary(self):
        self.assertEqual(self.event(100).status_code, 200)
        rejected = self.event(event_key="next")
        self.assertEqual(rejected.status_code, 429)
        self.assertEqual(rejected.json()["remaining"], 0)
        self.assertEqual(self.usage()["api_requests"]["used"], 100)

    def test_disabled_feature(self):
        response = self.event(1, "export_rows")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["reason"], "feature_disabled")
        self.assertEqual(self.usage()["export_rows"]["used"], 0)

    def test_idempotency_and_conflict(self):
        first = self.event(10)
        second = self.event(10)
        self.assertEqual(first.status_code, 200)
        self.assertTrue(second.json()["replayed"])
        self.assertEqual({k:v for k,v in second.json().items() if k != "replayed"},
                         {k:v for k,v in first.json().items() if k != "replayed"})
        self.assertEqual(self.event(11).status_code, 409)
        self.assertEqual(self.usage()["api_requests"]["used"], 10)
        self.assertEqual(len(self.request("GET", "/v1/audit").json()["events"]), 1)

    def test_denial_remains_idempotent_after_upgrade(self):
        self.assertEqual(self.event(1, "export_rows").status_code, 403)
        self.store.set_plan("acme", "growth")
        replay = self.event(1, "export_rows")
        self.assertEqual(replay.status_code, 403)
        self.assertTrue(replay.json()["replayed"])
        self.assertEqual(self.event(1, "export_rows", "new-event").status_code, 200)

    def test_tenant_isolation(self):
        self.assertEqual(self.event(42).status_code, 200)
        self.assertEqual(self.usage(self.other_key)["api_requests"]["used"], 0)
        self.assertEqual(self.request("GET", "/v1/audit", key=self.other_key).json()["events"], [])
        self.assertEqual(self.event(3, key=self.other_key).status_code, 200)
        self.assertEqual(self.usage()["api_requests"]["used"], 42)

    def test_rejects_tenant_override_and_invalid_payloads(self):
        for invalid in ({"units": True}, {"units": 0}, {"units": -1}, {"units": 1.5}, {"units": "2"},
                        {"units": 1_000_001}, {"event_key": ""}, {"event_key": " spaces "},
                        {"feature": "unknown"}, {"tenant": "other"}):
            payload = {"feature": "api_requests", "units": 1, "event_key": "x", **invalid}
            with self.subTest(payload=payload):
                self.assertEqual(self.request("POST", "/v1/usage/events", json=payload).status_code, 422)
        self.assertEqual(self.usage()["api_requests"]["used"], 0)

    def test_downgrade_preserves_usage(self):
        self.store.set_plan("acme", "growth")
        self.assertEqual(self.event(150).status_code, 200)
        self.store.set_plan("acme", "starter")
        self.assertEqual(self.event(1, event_key="after").status_code, 429)
        metric = self.usage()["api_requests"]
        self.assertEqual((metric["used"], metric["remaining"]), (150, 0))

    def test_month_rollover_and_old_retry(self):
        self.assertEqual(self.event(100).status_code, 200)
        self.now = datetime(2026, 7, 1, tzinfo=timezone.utc)
        self.assertEqual(self.usage()["api_requests"]["used"], 0)
        self.assertTrue(self.event(100).json()["replayed"])
        self.assertEqual(self.usage()["api_requests"]["used"], 0)
        self.assertEqual(self.event(100, event_key="july").status_code, 200)

    def test_concurrent_reservations_never_overspend(self):
        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(lambda i: self.store.consume("acme", f"race-{i}", "api_requests", 7)[0], range(30)))
        self.assertEqual(results.count(200), 14)
        self.assertEqual(results.count(429), 16)
        self.assertEqual(self.usage()["api_requests"]["used"], 98)

    def test_concurrent_duplicate_is_charged_once(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.store.consume("acme", "duplicate", "api_requests", 12), range(16)))
        self.assertEqual(sum(not body["replayed"] for _, body in results), 1)
        self.assertTrue(all(status == 200 for status, _ in results))
        self.assertEqual(self.usage()["api_requests"]["used"], 12)

    def test_audit_has_denials_and_is_bounded(self):
        self.event(100)
        self.event(event_key="denial")
        response = self.request("GET", "/v1/audit?limit=1")
        self.assertEqual(response.json()["events"][0]["reason"], "quota_exceeded")
        self.assertEqual(self.request("GET", "/v1/audit?limit=101").status_code, 422)

    def test_persists_after_restart(self):
        self.event(8)
        store = Entitlements(self.db, clock=lambda: self.now)
        self.assertEqual(store.authenticate(self.key), "acme")
        self.assertEqual(store.snapshot("acme")["features"]["api_requests"]["used"], 8)

    def test_api_contract_and_dashboard(self):
        self.assertEqual(self.client.get("/health").json(), {"status": "ok"})
        self.assertIn("Tenant console", self.client.get("/").text)
        self.assertEqual(self.client.get("/static/console.js").status_code, 200)
        self.assertIn("/v1/usage/events", self.client.get("/openapi.json").json()["paths"])
        self.assertEqual(self.request("GET", "/v1/usage").headers["cache-control"], "no-store")


if __name__ == "__main__":
    unittest.main()
