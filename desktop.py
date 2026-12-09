"""Tkinter desktop interface sharing the web application's SQLite database."""

from __future__ import annotations

import threading
import tkinter as tk
from tkinter import messagebox, ttk

from app import DEVICE_TYPES, validate_device
from database import Database
from monitoring import MonitorService


class MonitorWindow:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("Local Monitor — Device Inventory")
        self.root.geometry("1020x620")
        self.database = Database()
        self.database.initialize()
        self.monitor = MonitorService(self.database, interval=30)
        self.monitor.start()
        self.device_snapshot = None
        self.history_snapshot = None

        toolbar = ttk.Frame(root, padding=12)
        toolbar.pack(fill="x")
        ttk.Label(toolbar, text="LOCAL DEVICE MONITOR", font=("Segoe UI", 13, "bold")).pack(side="left")
        ttk.Button(toolbar, text="Add device", command=self.add_device).pack(side="right", padx=(8, 0))
        ttk.Button(toolbar, text="Check configured devices now", command=self.refresh_async).pack(side="right")

        columns = ("status", "name", "ip", "type", "vendor", "latency", "last_checked")
        notebook = ttk.Notebook(root)
        notebook.pack(fill="both", expand=True, padx=12, pady=(0, 4))
        devices_tab = ttk.Frame(notebook)
        history_tab = ttk.Frame(notebook)
        notebook.add(devices_tab, text="Inventory")
        notebook.add(history_tab, text="Monitoring history")

        self.table = ttk.Treeview(devices_tab, columns=columns, show="headings", selectmode="browse")
        headings = {
            "status": "Status", "name": "Name", "ip": "IPv4 address", "type": "Type",
            "vendor": "Vendor", "latency": "Latency", "last_checked": "Last checked",
        }
        widths = {"status": 110, "name": 190, "ip": 145, "type": 130, "vendor": 120, "latency": 100, "last_checked": 160}
        for column, heading in headings.items():
            self.table.heading(column, text=heading)
            self.table.column(column, width=widths[column], anchor="w")
        self.table.pack(fill="both", expand=True)
        self.table.bind("<Double-1>", lambda _event: self.edit_device())

        controls = ttk.Frame(devices_tab, padding=8)
        controls.pack(fill="x")
        ttk.Button(controls, text="Edit selected", command=self.edit_device).pack(side="left")
        ttk.Button(controls, text="Delete selected", command=self.delete_device).pack(side="left", padx=8)
        self.status = ttk.Label(controls, text="Automatic checks every 30 seconds. Only configured addresses are pinged.")
        self.status.pack(side="left", padx=14)
        history_columns = ("checked", "device", "ip", "event", "message")
        self.history = ttk.Treeview(history_tab, columns=history_columns, show="headings")
        for column, heading, width in (
            ("checked", "Time (UTC)", 180), ("device", "Device", 160), ("ip", "IPv4", 120),
            ("event", "Event", 125), ("message", "Details", 390),
        ):
            self.history.heading(column, text=heading)
            self.history.column(column, width=width, anchor="w")
        self.history.pack(fill="both", expand=True, padx=8, pady=8)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.load_devices()
        self.root.after(3000, self.refresh_view)

    def load_devices(self):
        rows = self.database.list_devices()
        snapshot = tuple(
            (d["id"], d["status"], d["name"], d["ip"], d["device_type"], d["vendor"], d["latency_ms"], d["last_checked"])
            for d in rows
        )
        if snapshot != self.device_snapshot:
            self.table.delete(*self.table.get_children())
            for device in rows:
                self.table.insert(
                    "", "end", iid=str(device["id"]),
                    values=(
                    device["status"].title(), device["name"], device["ip"], device["device_type"],
                    device["vendor"] or "—",
                    f'{device["latency_ms"]} ms' if device["latency_ms"] is not None else "—",
                    device["last_checked"] or "Never",
                    ),
                )
            self.device_snapshot = snapshot
        history = self.database.list_history(100)
        history_snapshot = tuple((e["id"], e["message"]) for e in history)
        if history_snapshot != self.history_snapshot:
            self.history.delete(*self.history.get_children())
            for entry in history:
                self.history.insert(
                    "", "end",
                    values=(entry["created_at"], entry["device_name"], entry["ip"], entry["event_type"], entry["message"]),
                )
            self.history_snapshot = history_snapshot

    def refresh_view(self):
        self.load_devices()
        self.root.after(3000, self.refresh_view)

    def refresh_async(self):
        self.status.config(text="Checking configured targets…")

        def run():
            try:
                result = self.monitor.check_all()
                message = f'Check complete: {result["checked"]} configured device(s).'
            except Exception as exc:
                message = f"Check failed: {exc}"
            self.root.after(0, lambda: (self.status.config(text=message), self.load_devices()))

        threading.Thread(target=run, daemon=True).start()

    def _form(self, device=None):
        values = {}
        labels = (
            ("name", "Device name"), ("ip", "IPv4 address"), ("device_type", "Type"),
            ("vendor", "Vendor"), ("mac", "MAC address"),
            ("latitude", "Latitude (optional)"), ("longitude", "Longitude (optional)"),
        )
        dialog = tk.Toplevel(self.root)
        dialog.title("Edit device" if device else "Add device")
        dialog.transient(self.root)
        dialog.grab_set()
        inputs = {}
        for row, (key, label) in enumerate(labels):
            ttk.Label(dialog, text=label).grid(row=row, column=0, sticky="w", padx=12, pady=6)
            if key == "device_type":
                widget = ttk.Combobox(dialog, values=DEVICE_TYPES, state="readonly")
                widget.set((device or {}).get(key, "Other"))
            else:
                widget = ttk.Entry(dialog, width=34)
                widget.insert(0, str((device or {}).get(key) or ""))
            widget.grid(row=row, column=1, padx=12, pady=6)
            inputs[key] = widget

        def save():
            payload = {key: widget.get() for key, widget in inputs.items()}
            try:
                values.update(validate_device(payload))
                if device:
                    self.database.update_device(device["id"], values)
                else:
                    self.database.create_device(values)
            except Exception as exc:
                messagebox.showerror("Could not save device", str(exc), parent=dialog)
                return
            dialog.destroy()
            self.load_devices()

        buttons = ttk.Frame(dialog)
        buttons.grid(row=len(labels), column=0, columnspan=2, sticky="e", padx=12, pady=12)
        ttk.Button(buttons, text="Cancel", command=dialog.destroy).pack(side="right", padx=(8, 0))
        ttk.Button(buttons, text="Save", command=save).pack(side="right")

    def add_device(self):
        self._form()

    def _selected_device(self):
        selected = self.table.selection()
        return self.database.get_device(int(selected[0])) if selected else None

    def edit_device(self):
        device = self._selected_device()
        if device:
            self._form(device)
        else:
            messagebox.showinfo("Select a device", "Choose a device to edit.")

    def delete_device(self):
        device = self._selected_device()
        if not device:
            messagebox.showinfo("Select a device", "Choose a device to remove.")
        elif messagebox.askyesno("Remove device", f'Remove {device["name"]} ({device["ip"]})?'):
            self.database.delete_device(device["id"])
            self.load_devices()

    def close(self):
        self.monitor.stop()
        self.root.destroy()


def main():
    root = tk.Tk()
    MonitorWindow(root)
    root.mainloop()


if __name__ == "__main__":
    main()
