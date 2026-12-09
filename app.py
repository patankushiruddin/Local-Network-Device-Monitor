"""Flask web interface for the local network device monitor."""

from __future__ import annotations

import ipaddress
import math
import os
import re
import secrets
from pathlib import Path

from flask import Flask, jsonify, render_template, request
from flask_wtf.csrf import CSRFError, CSRFProtect, generate_csrf

from database import Database
from monitoring import MonitorService

csrf = CSRFProtect()
DEVICE_TYPES = (
    "Router", "Switch", "Access point", "Workstation", "Server", "Storage",
    "Camera", "Printer", "IoT controller", "Other",
)
MAC_PATTERN = re.compile(r"^(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$")


def validate_device(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("Device details must be sent as a JSON object.")
    name = str(payload.get("name", "")).strip()
    ip_text = str(payload.get("ip", "")).strip()
    device_type = str(payload.get("device_type", payload.get("type", "Other"))).strip()
    vendor = str(payload.get("vendor", "")).strip()
    mac = str(payload.get("mac", "")).strip()
    if not name or len(name) > 80:
        raise ValueError("Name is required and must be 80 characters or fewer.")
    try:
        ip = str(ipaddress.IPv4Address(ip_text))
    except ipaddress.AddressValueError as exc:
        raise ValueError("Enter a valid IPv4 address.") from exc
    if len(vendor) > 80:
        raise ValueError("Vendor must be 80 characters or fewer.")
    if len(mac) > 17 or (mac and not MAC_PATTERN.fullmatch(mac)):
        raise ValueError("Enter a MAC address in format 00:11:22:33:44:55, or leave it blank.")
    if device_type not in DEVICE_TYPES:
        raise ValueError("Choose a supported device type.")
    latitude = _coordinate(payload.get("latitude"), -90, 90, "Latitude")
    longitude = _coordinate(payload.get("longitude"), -180, 180, "Longitude")
    if (latitude is None) != (longitude is None):
        raise ValueError("Enter both latitude and longitude, or leave both blank.")
    return {
        "name": name, "ip": ip, "device_type": device_type,
        "vendor": vendor, "mac": mac, "latitude": latitude, "longitude": longitude,
    }


def _coordinate(raw, minimum: float, maximum: float, label: str) -> float | None:
    if raw is None or str(raw).strip() == "":
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be a number.") from exc
    if not math.isfinite(value) or not minimum <= value <= maximum:
        raise ValueError(f"{label} must be between {minimum:g} and {maximum:g}.")
    return value


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(__name__, instance_relative_config=True)
    app.config.update(
        SECRET_KEY=os.environ.get("DEVICE_MONITOR_SECRET") or secrets.token_hex(32),
        DATABASE=os.environ.get("DEVICE_MONITOR_DB") or str(Path(app.instance_path) / "monitor.sqlite3"),
    )
    if test_config:
        app.config.update(test_config)
    Path(app.instance_path).mkdir(parents=True, exist_ok=True)
    database = Database(app.config["DATABASE"])
    database.initialize()
    monitor = MonitorService(database, interval=30)
    app.extensions["monitor_database"] = database
    app.extensions["monitor_service"] = monitor
    csrf.init_app(app)

    @app.errorhandler(CSRFError)
    def csrf_error(error):
        if request.path.startswith("/api/"):
            return jsonify(error="Security token expired or missing. Reload the page and try again."), 400
        return error.description, 400

    @app.errorhandler(413)
    def request_too_large(_error):
        return jsonify(error="Request is too large."), 413

    @app.get("/")
    def index():
        return render_template("index.html", csrf_token=generate_csrf())

    @app.get("/api/state")
    def state():
        devices = database.list_devices()
        history = database.list_history(30)
        statuses = [device["status"] for device in devices]
        online = statuses.count("online")
        offline = statuses.count("offline")
        unknown = statuses.count("unknown")
        latencies = [d["latency_ms"] for d in devices if d["latency_ms"] is not None]
        return jsonify(
            devices=devices,
            history=history,
            summary={
                "total": len(devices), "online": online, "offline": offline,
                "unknown": unknown,
                "average_latency": round(sum(latencies) / len(latencies), 1) if latencies else None,
            },
            monitor={
                "interval": monitor.interval, "last_run": monitor.last_run,
                "last_error": monitor.last_error,
            },
        )

    @app.post("/api/devices")
    def create_device():
        try:
            values = validate_device(request.get_json(silent=True) or {})
            device_id = database.create_device(values)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except Exception as exc:
            if "UNIQUE constraint failed" in str(exc):
                return jsonify(error="That IPv4 address is already in the inventory."), 409
            app.logger.exception("Unable to create device")
            return jsonify(error="Unable to save device. Please try again."), 500
        return jsonify(device=database.get_device(device_id)), 201

    @app.route("/api/devices/<int:device_id>", methods=["PUT", "PATCH"])
    def update_device(device_id: int):
        try:
            values = validate_device(request.get_json(silent=True) or {})
            updated = database.update_device(device_id, values)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        except Exception as exc:
            if "UNIQUE constraint failed" in str(exc):
                return jsonify(error="That IPv4 address is already in the inventory."), 409
            app.logger.exception("Unable to update device")
            return jsonify(error="Unable to update device. Please try again."), 500
        if not updated:
            return jsonify(error="Device not found."), 404
        return jsonify(device=database.get_device(device_id))

    @app.delete("/api/devices/<int:device_id>")
    def delete_device(device_id: int):
        if not database.delete_device(device_id):
            return jsonify(error="Device not found."), 404
        return jsonify(ok=True)

    @app.post("/api/refresh")
    def refresh():
        try:
            return jsonify(monitor.check_all())
        except Exception:
            app.logger.exception("Monitoring check failed")
            return jsonify(error="The monitoring check could not be completed."), 500

    return app


app = create_app()


if __name__ == "__main__":
    service = app.extensions["monitor_service"]
    service.start()
    try:
        app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "5000")), debug=False)
    finally:
        service.stop()
