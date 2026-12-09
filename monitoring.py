"""Explicit, single-target ping monitoring shared by both interfaces."""

from __future__ import annotations

import platform
import subprocess
import threading
import time
from datetime import datetime, timezone

from database import Database


PING_TIMEOUT_SECONDS = 2.0
PING_WAIT_MILLISECONDS = 1000


def ping_target(ip: str) -> tuple[str, float | None, str | None]:
    """Ping exactly one configured IPv4 address; never discovers other hosts."""
    system = platform.system().lower()
    if system == "windows":
        command = ["ping", "-n", "1", "-w", str(PING_WAIT_MILLISECONDS), ip]
    elif system == "darwin":
        command = ["ping", "-n", "-c", "1", "-W", str(PING_WAIT_MILLISECONDS), ip]
    else:
        command = ["ping", "-n", "-c", "1", "-W", "1", ip]
    started = time.monotonic()
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=PING_TIMEOUT_SECONDS,
            check=False,
        )
    except FileNotFoundError:
        return "unknown", None, "The operating system ping command is unavailable."
    except subprocess.TimeoutExpired:
        return "offline", None, "Timed ping expired without a response."
    except OSError as exc:
        return "unknown", None, f"Ping could not run: {exc}"
    if result.returncode == 0:
        return "online", round((time.monotonic() - started) * 1000, 1), None
    return "offline", None, None


class MonitorService:
    def __init__(self, database: Database, interval: int = 30):
        self.database = database
        self.interval = interval
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_run: str | None = None
        self.last_error: str | None = None

    def check_all(self) -> dict:
        if not self._lock.acquire(blocking=False):
            return {"checked": 0, "busy": True, "last_run": self.last_run}
        checked = 0
        try:
            self.last_error = None
            for device in self.database.list_devices():
                status, latency, error = ping_target(device["ip"])
                if status == "unknown" and error:
                    self.last_error = error
                self.database.record_check(device["id"], status, latency, error)
                checked += 1
            self.last_run = datetime.now(timezone.utc).isoformat(timespec="seconds")
            return {"checked": checked, "busy": False, "last_run": self.last_run}
        except Exception as exc:
            self.last_error = str(exc)
            raise
        finally:
            self._lock.release()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()

        def run() -> None:
            while not self._stop.is_set():
                try:
                    self.check_all()
                except Exception as exc:
                    self.last_error = str(exc)
                self._stop.wait(self.interval)

        self._thread = threading.Thread(target=run, name="device-monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3)
