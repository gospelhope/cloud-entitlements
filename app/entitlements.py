"""Plan catalog and transactional entitlement decisions."""
from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

# Quotas are units per UTC calendar month; None means the feature is disabled.
PLANS: dict[str, dict[str, int | None]] = {
    "starter": {"api_requests": 100, "export_rows": None},
    "growth": {"api_requests": 1000, "export_rows": 5000},
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS tenants (
    id TEXT PRIMARY KEY,
    plan TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS usage (
    tenant_id TEXT NOT NULL REFERENCES tenants(id),
    period TEXT NOT NULL,
    feature TEXT NOT NULL,
    units INTEGER NOT NULL CHECK(units >= 0),
    PRIMARY KEY (tenant_id, period, feature)
);
CREATE TABLE IF NOT EXISTS events (
    tenant_id TEXT NOT NULL REFERENCES tenants(id),
    event_key TEXT NOT NULL,
    feature TEXT NOT NULL,
    units INTEGER NOT NULL CHECK(units > 0),
    recorded_at TEXT NOT NULL,
    status INTEGER NOT NULL,
    decision TEXT NOT NULL,
    PRIMARY KEY (tenant_id, event_key)
);
CREATE INDEX IF NOT EXISTS events_by_time ON events(tenant_id, recorded_at DESC);
"""


class Conflict(Exception):
    """A tenant reused an event key with a different request."""


class UnknownTenant(Exception):
    pass


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class Entitlements:
    def __init__(self, database: str | Path, clock: Callable[[], datetime] = utc_now):
        self.database = str(database)
        self.clock = clock
        conn = sqlite3.connect(self.database, timeout=10)
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)
        finally:
            conn.close()

    @contextmanager
    def connection(self, *, write: bool = False):
        conn = sqlite3.connect(self.database, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            # Readers also use a snapshot, so tier and counters agree.
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def create_tenant(self, tenant: str, plan: str) -> str:
        if plan not in PLANS:
            raise ValueError("unknown plan")
        token = secrets.token_urlsafe(32)
        with self.connection(write=True) as conn:
            conn.execute("INSERT INTO tenants VALUES (?, ?, ?)", (tenant, plan, token_hash(token)))
        return token

    def set_plan(self, tenant: str, plan: str) -> None:
        if plan not in PLANS:
            raise ValueError("unknown plan")
        with self.connection(write=True) as conn:
            if not conn.execute("UPDATE tenants SET plan = ? WHERE id = ?", (plan, tenant)).rowcount:
                raise UnknownTenant(tenant)

    def authenticate(self, token: str) -> str | None:
        with self.connection() as conn:
            row = conn.execute("SELECT id FROM tenants WHERE token_hash = ?", (token_hash(token),)).fetchone()
            return row["id"] if row else None

    @staticmethod
    def _plan(conn: sqlite3.Connection, tenant: str) -> str:
        row = conn.execute("SELECT plan FROM tenants WHERE id = ?", (tenant,)).fetchone()
        if row is None:
            raise UnknownTenant(tenant)
        return row["plan"]

    def _time(self) -> datetime:
        return self.clock().astimezone(timezone.utc)

    @staticmethod
    def _used(conn: sqlite3.Connection, tenant: str, period: str, feature: str) -> int:
        row = conn.execute(
            "SELECT units FROM usage WHERE tenant_id = ? AND period = ? AND feature = ?",
            (tenant, period, feature),
        ).fetchone()
        return row["units"] if row else 0

    @classmethod
    def _decision(cls, conn, tenant: str, plan: str, period: str, feature: str, units: int) -> dict:
        limit = PLANS[plan][feature]
        used = cls._used(conn, tenant, period, feature)
        remaining = max(0, limit - used) if limit is not None else 0
        reason = "feature_disabled" if limit is None else (
            "quota_exceeded" if units > remaining else "allowed"
        )
        return {
            "feature": feature, "plan": plan, "period": period, "requested_units": units,
            "enabled": limit is not None, "allowed": reason == "allowed", "reason": reason,
            "limit": limit, "used": used, "remaining": remaining,
        }

    def snapshot(self, tenant: str) -> dict:
        with self.connection() as conn:
            period = self._time().strftime("%Y-%m")
            plan = self._plan(conn, tenant)
            features = {}
            for feature, limit in PLANS[plan].items():
                used = self._used(conn, tenant, period, feature)
                features[feature] = {
                    "enabled": limit is not None, "limit": limit, "used": used,
                    "remaining": max(0, limit - used) if limit is not None else 0,
                }
            return {"tenant": tenant, "plan": plan, "period": period, "features": features}

    def check(self, tenant: str, feature: str, units: int) -> dict:
        with self.connection() as conn:
            return self._decision(conn, tenant, self._plan(conn, tenant),
                                  self._time().strftime("%Y-%m"), feature, units)

    def consume(self, tenant: str, key: str, feature: str, units: int) -> tuple[int, dict]:
        """Reserve units and store the outcome atomically, including quota denials."""
        with self.connection(write=True) as conn:
            prior = conn.execute(
                "SELECT * FROM events WHERE tenant_id = ? AND event_key = ?", (tenant, key)
            ).fetchone()
            if prior:
                if (prior["feature"], prior["units"]) != (feature, units):
                    raise Conflict("event key already used for a different payload")
                return prior["status"], {**json.loads(prior["decision"]), "replayed": True}

            now = self._time()
            period = now.strftime("%Y-%m")
            decision = self._decision(conn, tenant, self._plan(conn, tenant), period, feature, units)
            status = {"allowed": 200, "feature_disabled": 403, "quota_exceeded": 429}[decision["reason"]]
            if status == 200:
                conn.execute(
                    """INSERT INTO usage VALUES (?, ?, ?, ?)
                       ON CONFLICT(tenant_id, period, feature) DO UPDATE SET units = units + excluded.units""",
                    (tenant, period, feature, units),
                )
                decision["used"] += units
                decision["remaining"] -= units
            decision.update({"event_key": key, "recorded_at": now.isoformat()})
            conn.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (tenant, key, feature, units, now.isoformat(), status, json.dumps(decision)))
            return status, {**decision, "replayed": False}

    def audit(self, tenant: str, limit: int = 25) -> list[dict]:
        with self.connection() as conn:
            rows = conn.execute(
                """SELECT status, decision FROM events WHERE tenant_id = ?
                   ORDER BY recorded_at DESC, rowid DESC LIMIT ?""", (tenant, limit)
            ).fetchall()
            return [{"status": row["status"], **json.loads(row["decision"])} for row in rows]
