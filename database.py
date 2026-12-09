"""SQLite persistence shared by the web and desktop interfaces."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(self, path: str | os.PathLike[str] | None = None):
        configured_path = path or os.environ.get("DEVICE_MONITOR_DB")
        self.path = str(configured_path or Path(__file__).parent / "instance" / "monitor.sqlite3")
        self.uri = self.path.startswith("file:")
        self._anchor = (
            sqlite3.connect(self.path, uri=True, check_same_thread=False)
            if self.uri and "mode=memory" in self.path
            else None
        )
        if not self.uri:
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, uri=self.uri, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def close(self) -> None:
        if self._anchor is not None:
            self._anchor.close()
            self._anchor = None

    def initialize(self) -> None:
        with self.connection() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS devices (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL CHECK(length(name) BETWEEN 1 AND 80),
                    ip TEXT NOT NULL UNIQUE,
                    device_type TEXT NOT NULL DEFAULT 'Other',
                    vendor TEXT NOT NULL DEFAULT '',
                    mac TEXT NOT NULL DEFAULT '',
                    latitude REAL,
                    longitude REAL,
                    status TEXT NOT NULL DEFAULT 'unknown'
                        CHECK(status IN ('online', 'offline', 'unknown')),
                    latency_ms REAL,
                    last_checked TEXT,
                    last_seen TEXT,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    device_id INTEGER REFERENCES devices(id) ON DELETE SET NULL,
                    device_name TEXT NOT NULL,
                    ip TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    old_status TEXT,
                    new_status TEXT,
                    message TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_history_created
                    ON history(created_at DESC);
                """
            )

    def list_devices(self) -> list[dict]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM devices ORDER BY name COLLATE NOCASE, id"
            ).fetchall()
        return [dict(row) for row in rows]

    def get_device(self, device_id: int) -> dict | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM devices WHERE id = ?", (device_id,)).fetchone()
        return dict(row) if row else None

    def create_device(self, values: dict) -> int:
        now = utc_now()
        with self.connection() as conn:
            cur = conn.execute(
                """INSERT INTO devices
                   (name, ip, device_type, vendor, mac, latitude, longitude, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    values["name"], values["ip"], values["device_type"], values["vendor"],
                    values["mac"], values["latitude"], values["longitude"], now, now,
                ),
            )
            device_id = cur.lastrowid
            self._history(
                conn, device_id, values["name"], values["ip"], "device_added", None,
                "unknown", "Device added; status is unknown until checked.", now,
            )
        return int(device_id)

    def update_device(self, device_id: int, values: dict) -> bool:
        now = utc_now()
        with self.connection() as conn:
            existing = conn.execute(
                "SELECT * FROM devices WHERE id = ?", (device_id,)
            ).fetchone()
            if not existing:
                return False
            conn.execute(
                """UPDATE devices SET name = ?, ip = ?, device_type = ?, vendor = ?, mac = ?,
                   latitude = ?, longitude = ?, updated_at = ? WHERE id = ?""",
                (
                    values["name"], values["ip"], values["device_type"], values["vendor"],
                    values["mac"], values["latitude"], values["longitude"], now, device_id,
                ),
            )
            if existing["ip"] != values["ip"]:
                conn.execute(
                    """UPDATE devices SET status = 'unknown', latency_ms = NULL,
                       last_checked = NULL, last_seen = NULL, last_error = NULL WHERE id = ?""",
                    (device_id,),
                )
                self._history(
                    conn, device_id, values["name"], values["ip"], "target_changed",
                    existing["status"], "unknown",
                    "Target address changed; status reset until the new address is checked.", now,
                )
            elif any(
                existing[column] != values[column]
                for column in ("name", "device_type", "vendor", "mac", "latitude", "longitude")
            ):
                self._history(
                    conn, device_id, values["name"], values["ip"], "device_updated",
                    existing["status"], existing["status"], "Device details updated.", now,
                )
        return True

    def delete_device(self, device_id: int) -> bool:
        now = utc_now()
        with self.connection() as conn:
            device = conn.execute(
                "SELECT id, name, ip FROM devices WHERE id = ?", (device_id,)
            ).fetchone()
            if not device:
                return False
            self._history(
                conn, device_id, device["name"], device["ip"], "device_removed", None, None,
                "Device removed from inventory.", now,
            )
            conn.execute("DELETE FROM devices WHERE id = ?", (device_id,))
        return True

    def record_check(
        self,
        device_id: int,
        status: str,
        latency_ms: float | None,
        error: str | None = None,
    ) -> None:
        now = utc_now()
        with self.connection() as conn:
            device = conn.execute(
                "SELECT name, ip, status FROM devices WHERE id = ?", (device_id,)
            ).fetchone()
            if not device:
                return
            old_status = device["status"]
            conn.execute(
                """UPDATE devices SET status = ?, latency_ms = ?, last_checked = ?,
                   last_seen = CASE WHEN ? = 'online' THEN ? ELSE last_seen END,
                   last_error = ?, updated_at = ? WHERE id = ?""",
                (status, latency_ms, now, status, now, error, now, device_id),
            )
            if old_status != status:
                message = (
                    f"Ping response received in {latency_ms:.1f} ms."
                    if status == "online"
                    else "Configured target did not respond to the timed ping."
                    if status == "offline"
                    else f"Check could not be completed: {error or 'monitor error'}"
                )
                self._history(
                    conn, device_id, device["name"], device["ip"], "status_changed",
                    old_status, status, message, now,
                )
            elif error:
                self._history(
                    conn, device_id, device["name"], device["ip"], "check_error",
                    old_status, status, f"Check could not be completed: {error}", now,
                )

    def list_history(self, limit: int = 50) -> list[dict]:
        with self.connection() as conn:
            rows = conn.execute(
                """SELECT * FROM history ORDER BY id DESC LIMIT ?""",
                (max(1, min(int(limit), 200)),),
            ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _history(
        conn: sqlite3.Connection,
        device_id: int | None,
        name: str,
        ip: str,
        event_type: str,
        old_status: str | None,
        new_status: str | None,
        message: str,
        created_at: str,
    ) -> None:
        conn.execute(
            """INSERT INTO history
               (device_id, device_name, ip, event_type, old_status, new_status, message, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (device_id, name, ip, event_type, old_status, new_status, message, created_at),
        )
