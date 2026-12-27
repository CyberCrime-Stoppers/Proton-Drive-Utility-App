#!/usr/bin/env python3
"""
Services Status Page for PDUA — "Show Features" board
======================================================
Styled like the services view of SereneOS Control Panel, but scoped to
SYNC & PROTON-related services only:

  • PDUA LocalSync Scheduler (cron)
  • proton-drive CLI binary
  • Proton Account Session (login state)
  • Network reachability to Proton servers
  • One row per configured Sync Profile

Data comes from ui/function/services_monitor.collect(), gathered on a
background thread so the UI never blocks, rendered via GLib.idle_add.
"""

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
import threading
from gi.repository import Gtk, Adw, GLib

from ui.function import services_monitor

STATUS_STYLE = {
    "ok":    ("✅", "success"),
    "warn":  ("⚠️", "warning"),
    "error": ("❌", "error"),
    "off":   ("⏸", "dim-label"),
}


class ServicesStatusPage:
    """Read-only status board — refresh button re-collects everything."""

    def __init__(self, on_navigate=None):
        self.on_navigate = on_navigate
        self._parent_window = None
        self._first_build = True

    def build(self, parent_window=None):
        self._parent_window = parent_window

        container = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=18,
            margin_top=20, margin_bottom=20, margin_start=20, margin_end=20,
        )

        # ---- Header row: title + refresh button ----
        header_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        title = Gtk.Label(label="🛡  Services — Sync & Proton")
        title.set_halign(Gtk.Align.START)
        title.add_css_class("title-2")
        title.set_hexpand(True)

        self.btn_refresh = Gtk.Button(label="🔄  Refresh")
        self.btn_refresh.add_css_class("suggested-action")
        self.btn_refresh.connect("clicked", lambda w: self.refresh())

        header_box.append(title)
        header_box.append(self.btn_refresh)
        container.append(header_box)

        # ---- Rows container ----
        self.rows_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.loading_label = Gtk.Label(label="Checking services…")
        self.loading_label.add_css_class("dim-label")
        self.rows_box.append(self.loading_label)
        container.append(self.rows_box)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_child(container)

        # Collect status on first build
        if self._first_build:
            self._first_build = False
            self.refresh()

        return scrolled

    # =====================================================
    # Data collection (threaded)
    # =====================================================

    def refresh(self):
        self.btn_refresh.set_sensitive(False)
        self.loading_label.set_text("Checking services…")
        threading.Thread(target=self._collect_worker, daemon=True).start()

    def _collect_worker(self):
        try:
            rows = services_monitor.collect()
        except Exception as exc:
            rows = [{
                "key": "collector", "name": "Status Collector",
                "state": "error", "detail": str(exc)[:200],
                "status": "error",
            }]
        GLib.idle_add(self._render, rows)

    # =====================================================
    # Rendering (main thread)
    # =====================================================

    def _render(self, rows):
        while self.rows_box.get_first_child():
            self.rows_box.remove(self.rows_box.get_first_child())

        for item in rows:
            self.rows_box.append(self._make_row(item))

        self.loading_label.set_text("")
        self.btn_refresh.set_sensitive(True)
        return False

    @staticmethod
    def _make_row(item):
        icon, css = STATUS_STYLE.get(item.get("status", "off"),
                                     ("❔", "dim-label"))

        row = Adw.ActionRow(
            title=f"{icon}  {item.get('name', '?')}",
            subtitle=item.get("detail", ""),
        )

        # State pill
        badge = Gtk.Label(label=item.get("state", "?"))
        badge.add_css_class("caption")
        badge.add_css_class("pill")
        badge.add_css_class(css)
        badge.set_valign(Gtk.Align.CENTER)
        row.add_prefix(badge)

        return row
