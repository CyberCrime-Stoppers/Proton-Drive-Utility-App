#!/usr/bin/env python3
"""
Storage / Size Page for PDUA — wraps `proton-drive filesystem size`
==================================================================

Requires the official proton-drive CLI 0.9.0+ (the `size` command is new).

  proton-drive filesystem size <path> --json
    → {"size": 52428800, "numberOfDescendants": 128}

  size                = bytes used by all files in the folder and its
                        subfolders (active AND trashed items included)
  numberOfDescendants = number of files and folders in the folder

What this page shows:
  1. Overview       — total used in /my-files, Trash size, item counts
  2. Trash warning  — a nudge when Trash is a significant part of usage
  3. Per sync pair  — remote size of every configured SyncProfile's
                      remote_dir, so you can see which pair eats the space
  4. Custom path    — size any folder (e.g. /my-files/Videos)

All CLI calls run in worker threads; UI updates go through GLib.idle_add.

Author: Linus (CyberCrime-Stoppers / CCS)
Version: 9.4.x-Alpha
"""

from __future__ import annotations

import json
import subprocess
import threading

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Gtk, Adw, GLib

from ui.function.config_manager import ConfigManager
from ui.function.sync_profiles import SyncProfileStore

CLI_TIMEOUT = 120          # size walks the whole folder tree server-side

TRASH_WARN_BYTES = 1 * 1024 ** 3      # warn at >= 1 GiB in Trash
TRASH_WARN_SHARE = 0.25               # ...or >= 25% of /my-files usage


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def human_size(n) -> str:
    """Bytes -> '1.23 GiB'. Returns '—' for unknown values."""
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "—"
    if n < 0:
        return "—"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024
    return f"{n:.2f} TiB"


def _parse_size(stdout: str) -> dict | None:
    """Parse `filesystem size --json` → {'size': int, 'numberOfDescendants': int}."""
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        return {
            "size": int(data.get("size", 0)),
            "numberOfDescendants": int(data.get("numberOfDescendants", 0)),
        }
    except (TypeError, ValueError):
        return None


def _last_line(text: str, fallback: str = "The CLI reported an error.") -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return lines[-1][:200] if lines else fallback


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------

class StorageSizePage:
    """Usage overview built on `filesystem size` (CLI 0.9.0+)."""

    def __init__(self, on_navigate=None):
        self.on_navigate = on_navigate
        self._parent_window = None
        self._cli_path = None
        self._busy = False

        # widgets created in build()
        self.btn_refresh = None
        self.overview_group = None
        self.pairs_group = None
        self.custom_group = None
        self.path_entry = None
        self.custom_result = None
        self.status_label = None

        # rows we added to the rebuilt groups (PreferencesGroup has
        # internal children we must not touch)
        self._overview_rows = []
        self._pairs_rows = []

    # =====================================================
    # Build
    # =====================================================

    def build(self, parent_window=None):
        self._parent_window = parent_window

        container = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=18,
            margin_top=20, margin_bottom=20, margin_start=20, margin_end=20,
        )

        # ---- Header ----
        header_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        title = Gtk.Label(label="💾  Storage & Sizes")
        title.add_css_class("title-2")
        title.set_halign(Gtk.Align.START)
        title.set_hexpand(True)

        self.btn_refresh = Gtk.Button(label="🔄  Refresh")
        self.btn_refresh.add_css_class("suggested-action")
        self.btn_refresh.connect("clicked", lambda *_: self.refresh())

        header_box.append(title)
        header_box.append(self.btn_refresh)
        container.append(header_box)

        # ---- Status line ----
        self.status_label = Gtk.Label(
            label="Press Refresh to measure your Proton Drive usage."
        )
        self.status_label.add_css_class("dim-label")
        self.status_label.set_halign(Gtk.Align.START)
        self.status_label.set_wrap(True)
        container.append(self.status_label)

        # ---- Overview group ----
        self.overview_group = Adw.PreferencesGroup()
        self.overview_group.set_title("Overview")
        self.overview_group.set_description(
            "Sizes come from `proton-drive filesystem size` — trashed items are included"
        )
        placeholder = Adw.ActionRow(title="No data yet — press Refresh.")
        self.overview_group.add(placeholder)
        self._overview_rows.append(placeholder)
        container.append(self.overview_group)

        # ---- Per sync pair group ----
        self.pairs_group = Adw.PreferencesGroup()
        self.pairs_group.set_title("Sync pairs")
        self.pairs_group.set_description(
            "Remote size of each configured sync pair's Proton Drive folder"
        )
        container.append(self.pairs_group)

        # ---- Custom path group ----
        self.custom_group = Adw.PreferencesGroup()
        self.custom_group.set_title("Check any folder")
        self.custom_group.set_description(
            "Enter a remote folder path, e.g. /my-files/Videos"
        )

        path_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.path_entry = Gtk.Entry(placeholder_text="/my-files")
        self.path_entry.set_hexpand(True)
        self.path_entry.connect("activate", lambda *_: self._check_custom())

        btn_check = Gtk.Button(label="Check size")
        btn_check.connect("clicked", lambda *_: self._check_custom())

        path_box.append(self.path_entry)
        path_box.append(btn_check)

        row_custom = Adw.ActionRow(title="Folder path")
        row_custom.add_suffix(path_box)
        self.custom_group.add(row_custom)

        self.custom_result = Adw.ActionRow(
            title="Result",
            subtitle="No folder checked yet",
        )
        self.custom_group.add(self.custom_result)

        container.append(self.custom_group)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_child(container)

        # Auto-load on first build
        GLib.idle_add(lambda: (self.refresh(), False)[1])

        return scrolled

    # =====================================================
    # CLI plumbing
    # =====================================================

    def _cli(self):
        if self._cli_path is None:
            try:
                self._cli_path = ConfigManager.find_cli(None)
            except Exception:
                pass
        return self._cli_path

    def _run_size(self, path: str) -> tuple[bool, dict | None, str]:
        """Blocking: run `filesystem size <path> --json`. For worker threads."""
        cli = self._cli()
        if not cli:
            return False, None, "proton-drive CLI not found — set its path in Options."
        try:
            proc = subprocess.run(
                [cli, "filesystem", "size", path, "--json"],
                capture_output=True, text=True, timeout=CLI_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            return False, None, f"size timed out after {CLI_TIMEOUT}s."
        except Exception as exc:  # noqa: BLE001
            return False, None, str(exc)

        if proc.returncode != 0:
            return False, None, _last_line(proc.stderr or proc.stdout, "size failed")
        parsed = _parse_size(proc.stdout)
        if parsed is None:
            return False, None, "could not parse the CLI's size output"
        return True, parsed, ""

    def _set_busy(self, busy):
        self._busy = busy
        try:
            self.btn_refresh.set_sensitive(not busy)
        except Exception:
            pass

    def _set_status(self, text):
        if self.status_label is not None:
            self.status_label.set_text(text)

    @staticmethod
    def _clear_rows(group, rows):
        """Remove only the rows we added — PreferencesGroup has internal children."""
        for row in rows:
            try:
                group.remove(row)
            except Exception:
                pass
        rows.clear()

    def _add_row(self, group, rows, row):
        group.add(row)
        rows.append(row)
        return row

    # =====================================================
    # Refresh (all sections)
    # =====================================================

    def refresh(self):
        if self._busy:
            return
        if not self._cli():
            self._set_status("⚠ proton-drive CLI not found — set its path in Options.")
            return

        self._set_busy(True)
        self._set_status("Measuring sizes — this can take a while for large folders…")

        profiles = []
        try:
            profiles = SyncProfileStore().load()
        except Exception:
            profiles = []

        threading.Thread(
            target=self._refresh_worker, args=(profiles,),
            daemon=True, name="pdua-storage",
        ).start()

    def _refresh_worker(self, profiles):
        # --- overview: /my-files and /trash ---
        files_ok, files_data, files_err = self._run_size("/my-files")
        trash_ok, trash_data, trash_err = self._run_size("/trash")

        # --- per-profile remote sizes (deduplicated remote paths) ---
        pair_results = []
        seen = set()
        for profile in profiles:
            remote = (profile.remote_dir or "").strip()
            if not remote or remote in seen:
                continue
            seen.add(remote)
            ok, data, err = self._run_size(remote)
            pair_results.append((profile, ok, data, err))

        GLib.idle_add(
            self._render, files_ok, files_data, files_err,
            trash_ok, trash_data, trash_err, pair_results,
        )

    # =====================================================
    # Rendering (main thread)
    # =====================================================

    def _render(self, files_ok, files_data, files_err,
                trash_ok, trash_data, trash_err, pair_results):
        self._clear_rows(self.overview_group, self._overview_rows)
        overview = self._overview_rows

        files_size = files_data["size"] if files_ok and files_data else None
        files_count = files_data["numberOfDescendants"] if files_ok and files_data else None
        trash_size = trash_data["size"] if trash_ok and trash_data else None
        trash_count = trash_data["numberOfDescendants"] if trash_ok and trash_data else None

        # ---- /my-files ----
        if files_ok and files_data:
            row = Adw.ActionRow(
                title="/my-files — used space",
                subtitle=f"{files_count:,} items (files and folders, incl. trashed)",
            )
            badge = Gtk.Label(label=human_size(files_size))
            badge.add_css_class("title-4")
            badge.set_valign(Gtk.Align.CENTER)
            row.add_suffix(badge)
            self._add_row(self.overview_group, overview, row)
        else:
            self._add_row(self.overview_group, overview, Adw.ActionRow(
                title="/my-files — size unavailable",
                subtitle=files_err or "unknown error",
            ))

        # ---- Trash ----
        if trash_ok and trash_data:
            row = Adw.ActionRow(
                title="/trash — trashed items",
                subtitle=f"{trash_count:,} trashed items",
            )
            badge = Gtk.Label(label=human_size(trash_size))
            badge.add_css_class("title-4")
            badge.set_valign(Gtk.Align.CENTER)
            row.add_suffix(badge)
            self._add_row(self.overview_group, overview, row)

            # ---- trashed-space warning ----
            if trash_size and (
                trash_size >= TRASH_WARN_BYTES
                or (files_size and files_size > 0
                    and trash_size >= files_size * TRASH_WARN_SHARE)
            ):
                warn = Adw.ActionRow(
                    title="⚠ Trash is using a lot of space",
                    subtitle=(
                        f"{human_size(trash_size)} in Trash — empty the Trash in "
                        "Proton Drive to free it up"
                    ),
                )
                warn.add_css_class("warning")
                self._add_row(self.overview_group, overview, warn)
        else:
            self._add_row(self.overview_group, overview, Adw.ActionRow(
                title="/trash — size unavailable",
                subtitle=trash_err or "unknown error",
            ))

        # ---- per sync pair ----
        self._clear_rows(self.pairs_group, self._pairs_rows)
        pairs_rows = self._pairs_rows
        if not pair_results:
            self._add_row(self.pairs_group, pairs_rows, Adw.ActionRow(
                title="No sync pairs configured",
                subtitle="Add a pair in AutoSync Setup to see its remote size here",
            ))
        else:
            for profile, ok, data, err in pair_results:
                name = profile.name or "Unnamed Sync"
                remote = profile.remote_dir or ""
                if ok and data is not None:
                    row = Adw.ActionRow(
                        title=f"{name} — {remote}",
                        subtitle=f"{data['numberOfDescendants']:,} items",
                    )
                    badge = Gtk.Label(label=human_size(data["size"]))
                    badge.add_css_class("title-4")
                    badge.set_valign(Gtk.Align.CENTER)
                    row.add_suffix(badge)
                else:
                    row = Adw.ActionRow(
                        title=f"{name} — {remote}",
                        subtitle=f"size unavailable: {err}",
                    )
                self._add_row(self.pairs_group, pairs_rows, row)

        self._set_busy(False)
        if files_ok:
            self._set_status("Sizes updated.")
        else:
            self._set_status("⚠ Some sizes could not be measured — see the rows below.")
        return False

    # =====================================================
    # Custom path check
    # =====================================================

    def _check_custom(self):
        path = (self.path_entry.get_text() or "").strip()
        if not path.startswith("/"):
            self.custom_result.set_title("⚠ Invalid path")
            self.custom_result.set_subtitle("Enter an absolute remote path (starting with /).")
            return
        if self._busy:
            return

        self.custom_result.set_title("Measuring…")
        self.custom_result.set_subtitle(path)

        def worker():
            ok, data, err = self._run_size(path)
            GLib.idle_add(self._custom_done, path, ok, data, err)

        threading.Thread(target=worker, daemon=True,
                         name="pdua-storage-custom").start()

    def _custom_done(self, path, ok, data, err):
        if ok and data is not None:
            self.custom_result.set_title(
                f"{path} — {human_size(data['size'])}"
            )
            self.custom_result.set_subtitle(
                f"{data['numberOfDescendants']:,} items (files and folders, incl. trashed)"
            )
        else:
            self.custom_result.set_title(f"{path} — size unavailable")
            self.custom_result.set_subtitle(err or "unknown error")
        return False
