"""Durable storage layer built on the standard library ``sqlite3``.

WAL mode + short write transactions keep the API responsive while the paper desk
writes continuously. Nothing here needs a third-party driver.
"""

from __future__ import annotations
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id          TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,
    status      TEXT NOT NULL,
    symbol      TEXT,
    timeframe   TEXT,
    params_json TEXT,
    summary_json TEXT,
    error       TEXT,
    started_at  INTEGER,
    finished_at INTEGER
);
CREATE TABLE IF NOT EXISTS backtests (
    id          TEXT PRIMARY KEY,
    symbol      TEXT,
    timeframe   TEXT,
    metrics_json TEXT,
    result_json TEXT,
    created_at  INTEGER
);
CREATE TABLE IF NOT EXISTS optimizations (
    id          TEXT PRIMARY KEY,
    symbol      TEXT,
    timeframe   TEXT,
    status      TEXT,
    best_json   TEXT,
    result_json TEXT,
    created_at  INTEGER
);
CREATE TABLE IF NOT EXISTS paper_snapshots (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    state_json TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS settings_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    patch_json TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    action     TEXT NOT NULL,
    detail     TEXT,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS engine_state (
    key        TEXT PRIMARY KEY,
    value      TEXT,
    updated_at INTEGER
);
CREATE TABLE IF NOT EXISTS live_heartbeats (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_json TEXT NOT NULL,
    created_at    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_kind ON runs(kind, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_backtests_created ON backtests(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_optimizations_created ON optimizations(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_live_heartbeats_created ON live_heartbeats(created_at DESC);
"""


class Storage:
    """Thread-safe SQLite wrapper used by the API and the CLI."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.path), check_same_thread=False, timeout=30.0
        )
        self._conn.row_factory = sqlite3.Row
        self._configure()
        self.init_schema()

    def _configure(self) -> None:
        with self._lock:
            cursor = self._conn
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.commit()

    def init_schema(self) -> None:
        """Create the tables if they do not exist yet."""
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    def close(self) -> None:
        """Close the underlying connection."""
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass

    def _execute(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            cursor = self._conn.execute(sql, params)
            self._conn.commit()
            return cursor

    def _query(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------ runs
    def start_run(
        self,
        run_id: str,
        kind: str,
        symbol: str = "",
        timeframe: str = "",
        params: dict[str, Any] | None = None,
        started_at: int = 0,
    ) -> None:
        self._execute(
            "INSERT OR REPLACE INTO runs(id, kind, status, symbol, timeframe, params_json,"
            " summary_json, error, started_at, finished_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                run_id,
                kind,
                "running",
                symbol,
                timeframe,
                json.dumps(params or {}, ensure_ascii=False),
                None,
                None,
                started_at,
                None,
            ),
        )

    def finish_run(
        self,
        run_id: str,
        status: str = "done",
        summary: dict[str, Any] | None = None,
        error: str | None = None,
        finished_at: int = 0,
    ) -> None:
        self._execute(
            "UPDATE runs SET status=?, summary_json=?, error=?, finished_at=? WHERE id=?",
            (
                status,
                json.dumps(summary or {}, ensure_ascii=False),
                error,
                finished_at,
                run_id,
            ),
        )

    def list_runs(self, kind: str = "", limit: int = 50) -> list[dict[str, Any]]:
        if kind:
            return self._query(
                "SELECT * FROM runs WHERE kind=? ORDER BY started_at DESC LIMIT ?",
                (kind, int(limit)),
            )
        return self._query(
            "SELECT * FROM runs ORDER BY started_at DESC LIMIT ?", (int(limit),)
        )

    # ------------------------------------------------------------- backtests
    def save_backtest(self, payload: dict[str, Any], created_at: int = 0) -> str:
        run_id = str(payload.get("id", ""))
        self._execute(
            "INSERT OR REPLACE INTO backtests(id, symbol, timeframe, metrics_json, result_json,"
            " created_at) VALUES(?,?,?,?,?,?)",
            (
                run_id,
                str(payload.get("symbol", "")),
                str(payload.get("timeframe", "")),
                json.dumps(payload.get("metrics", {}), ensure_ascii=False),
                json.dumps(payload, ensure_ascii=False),
                created_at,
            ),
        )
        return run_id

    def get_backtest(self, run_id: str) -> dict[str, Any] | None:
        rows = self._query("SELECT result_json FROM backtests WHERE id=?", (run_id,))
        if not rows:
            return None
        return json.loads(rows[0]["result_json"])

    def list_backtests(self, limit: int = 30) -> list[dict[str, Any]]:
        rows = self._query(
            "SELECT id, symbol, timeframe, metrics_json, created_at FROM backtests"
            " ORDER BY created_at DESC LIMIT ?",
            (int(limit),),
        )
        for row in rows:
            row["metrics"] = json.loads(row.pop("metrics_json") or "{}")
        return rows

    # ---------------------------------------------------------- optimizations
    def save_optimization(self, payload: dict[str, Any], created_at: int = 0) -> str:
        run_id = str(payload.get("id", ""))
        self._execute(
            "INSERT OR REPLACE INTO optimizations(id, symbol, timeframe, status, best_json,"
            " result_json, created_at) VALUES(?,?,?,?,?,?,?)",
            (
                run_id,
                str(payload.get("symbol", "")),
                str(payload.get("timeframe", "")),
                str(payload.get("status", "done")),
                json.dumps(payload.get("best"), ensure_ascii=False),
                json.dumps(payload, ensure_ascii=False),
                created_at,
            ),
        )
        return run_id

    def get_optimization(self, run_id: str) -> dict[str, Any] | None:
        rows = self._query("SELECT result_json FROM optimizations WHERE id=?", (run_id,))
        if not rows:
            return None
        return json.loads(rows[0]["result_json"])

    def list_optimizations(self, limit: int = 30) -> list[dict[str, Any]]:
        return self._query(
            "SELECT id, symbol, timeframe, status, best_json, created_at FROM optimizations"
            " ORDER BY created_at DESC LIMIT ?",
            (int(limit),),
        )

    # ---------------------------------------------------------- paper & misc
    def save_paper_state(self, state: dict[str, Any], created_at: int = 0) -> None:
        self._execute(
            "INSERT INTO paper_snapshots(state_json, created_at) VALUES(?,?)",
            (json.dumps(state, ensure_ascii=False), created_at),
        )

    def load_paper_state(self) -> dict[str, Any] | None:
        rows = self._query(
            "SELECT state_json FROM paper_snapshots ORDER BY id DESC LIMIT 1"
        )
        if not rows:
            return None
        return json.loads(rows[0]["state_json"])

    def log_settings(self, patch: dict[str, Any], created_at: int = 0) -> None:
        self._execute(
            "INSERT INTO settings_log(patch_json, created_at) VALUES(?,?)",
            (json.dumps(patch, ensure_ascii=False), created_at),
        )

    def audit(self, action: str, detail: str = "", created_at: int = 0) -> None:
        self._execute(
            "INSERT INTO audit_log(action, detail, created_at) VALUES(?,?,?)",
            (action, detail, created_at),
        )

    def set_state(self, key: str, value: str, updated_at: int = 0) -> None:
        self._execute(
            "INSERT OR REPLACE INTO engine_state(key, value, updated_at) VALUES(?,?,?)",
            (key, value, updated_at),
        )

    def get_state(self, key: str, default: str = "") -> str:
        rows = self._query("SELECT value FROM engine_state WHERE key=?", (key,))
        return rows[0]["value"] if rows else default

    # ------------------------------------------------------- live heartbeats
    def save_live_heartbeat(self, snapshot: dict[str, Any], created_at: int = 0) -> None:
        """Persist one live equity/heartbeat snapshot (secret-free payload)."""
        self._execute(
            "INSERT INTO live_heartbeats(snapshot_json, created_at) VALUES(?,?)",
            (json.dumps(snapshot, ensure_ascii=False), created_at),
        )

    def list_live_heartbeats(self, limit: int = 50) -> list[dict[str, Any]]:
        """Most recent live heartbeat snapshots, newest first."""
        rows = self._query(
            "SELECT id, snapshot_json, created_at FROM live_heartbeats "
            "ORDER BY id DESC LIMIT ?",
            (max(1, int(limit)),),
        )
        result: list[dict[str, Any]] = []
        for row in rows:
            try:
                snapshot = json.loads(row["snapshot_json"])
            except (TypeError, ValueError):
                snapshot = {}
            result.append(
                {"id": row["id"], "created_at": row["created_at"], "snapshot": snapshot}
            )
        return result

    def latest_live_heartbeat(self) -> dict[str, Any] | None:
        """The newest live heartbeat snapshot (``None`` when none was recorded)."""
        rows = self.list_live_heartbeats(limit=1)
        return rows[0] if rows else None



