#!/usr/bin/env python3
"""
AutoSync Setup Page for PDUA — LocalSync Utility
=================================================
GUI for creating and managing SyncProfiles ("sync pairs").

Sections:
  1. Scheduler        — enable/disable the cron schedule, base interval
  2. Sync Pairs       — list of profiles with status, Add / Edit / Remove
  3. Profile Editor   — dialog to configure ONE profile:
                          local dir picker, remote dir entry,
                          direction (two-way / export / import),
                          deletion policy, interval, auto-start,
                          exclusions, hidden files, size cap
  4. Run Now          — manual trigger of all enabled profiles

Follows the same conventions as SyncCenterPage: Adw widgets,
FileBrowserWindow folder picking, GLib.idle_add for thread-safe updates.
"""

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
import os
import threading
from gi.repository import Gtk, Adw, GLib

from ui.function.config_manager import ConfigManager
from ui.function.sync_profiles import (
    SyncProfile, SyncProfileStore,
    DIRECTION_BIDIRECTIONAL, DIRECTION_UPLOAD_ONLY, DIRECTION_DOWNLOAD_ONLY,
    DELETE_MIRROR, DELETE_SAFE, DELETE_KEEP_BOTH,
)
from ui.function.cron_manager import CronManager
from ui.function.systemd_manager import SystemdManager
from ui.function.sync_engine import SyncEngine
from ui.function.pup.file_browser import FileBrowserWindow

INTERVAL_CHOICES = [
    ("Manual only (no schedule)", 0),
    ("Every 5 minutes", 5),
    ("Every 15 minutes", 15),
    ("Every 30 minutes", 30),
    ("Every hour", 60),
    ("Every 6 hours", 360),
    ("Every day", 1440),
]


class SyncSettingsPage:
    """AutoSync Setup page — profiles + scheduler + run-now."""

    def __init__(self, on_navigate=None):
        self.on_navigate = on_navigate
        self.config_manager = ConfigManager()
        self.store = SyncProfileStore()
        self.profiles = self.store.load()
        self.cron = CronManager()
        self.systemd = SystemdManager()
        self._parent_window = None
        self._busy = False

    # =====================================================
    # Build
    # =====================================================

    def build(self, parent_window=None):
        self._parent_window = parent_window
        container = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=18,
            margin_top=20, margin_bottom=20, margin_start=20, margin_end=20,
        )

        container.append(self._build_scheduler_group())
        container.append(self._build_live_sync_group())
        container.append(self._build_profiles_group())
        container.append(self._build_run_group())

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_child(container)
        return scrolled

    # ---------- Live sync (inotify watcher) group ----------

    def _build_live_sync_group(self):
        group = Adw.PreferencesGroup()
        group.set_title("Live Sync (Proton Drive folder for Linux)")
        group.set_description(
            "Watches your local folders with inotify and uploads changes "
            "within seconds — no cron tick needed"
        )

        self.switch_live = Gtk.Switch()
        installed, _ = self.systemd.status()
        self.switch_live.set_active(installed)
        self.switch_live.connect("state-set", self._on_live_toggled)

        row_live = Adw.ActionRow(
            title="Live Sync Daemon",
            subtitle=("Installs a systemd --user service that runs "
                      "localsync-daemon.py in the background")
        )
        row_live.add_suffix(self.switch_live)
        group.add(row_live)

        self.live_status = Gtk.Label()
        self.live_status.add_css_class("dim-label")
        self.live_status.set_halign(Gtk.Align.START)
        self.live_status.set_wrap(True)
        self._refresh_live_status()
        row_status = Adw.ActionRow(title="Daemon status")
        row_status.add_suffix(self.live_status)
        group.add(row_status)

        return group

    def _refresh_live_status(self):
        installed, _ = self.systemd.status()
        if not installed:
            self.live_status.set_text("not installed")
            return
        if self.systemd.is_active():
            self.live_status.set_text("installed — running")
        else:
            self.live_status.set_text("installed — stopped")

    def _on_live_toggled(self, widget, state):
        if state:
            ok, msg = self.systemd.install()
            self._toast("✓ Live sync enabled — " + msg if ok
                        else "✗ Live sync failed: " + msg)
        else:
            ok, msg = self.systemd.remove()
            self._toast("◼ Live sync disabled" if ok
                        else "✗ Could not remove live sync: " + msg)
        self._refresh_live_status()
        return False

    # ---------- Scheduler group ----------

    def _build_scheduler_group(self):
        group = Adw.PreferencesGroup()
        group.set_title("Scheduler (cron)")
        group.set_description(
            "Keeps syncs running in the background even when the app is closed"
        )

        # Enable switch
        self.switch_enabled = Gtk.Switch()
        installed, _ = self.cron.status()
        self.switch_enabled.set_active(installed)
        self.switch_enabled.connect("state-set", self._on_scheduler_toggled)
        row_enable = Adw.ActionRow(title="Automatic Sync", subtitle=(
            "Installs a tagged crontab entry — your other cron jobs are untouched"
        ))
        row_enable.add_suffix(self.switch_enabled)
        group.add(row_enable)

        # Interval dropdown
        self.dropdown_interval = Gtk.DropDown()
        model = Gtk.StringList.new([label for label, _ in INTERVAL_CHOICES])
        self.dropdown_interval.set_model(model)
        current = self.cron.effective_base_interval() or 30
        index = next((i for i, (_, mins) in enumerate(INTERVAL_CHOICES)
                      if mins == current), 2)
        self.dropdown_interval.set_selected(index)
        self.dropdown_interval.connect("notify::selected-item",
                                       self._on_interval_changed)
        row_interval = Adw.ActionRow(
            title="Check Interval",
            subtitle="How often the scheduler wakes up to sync changed profiles",
        )
        row_interval.add_suffix(self.dropdown_interval)
        group.add(row_interval)

        return group

    # ---------- Profiles group ----------

    def _build_profiles_group(self):
        group = Adw.PreferencesGroup()
        group.set_title("Sync Pairs")
        group.set_description(
            "Each pair syncs one local directory with one Proton Drive directory"
        )

        # Container for profile rows (rebuilt on refresh)
        self.profiles_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        group.add(self.profiles_box)

        btn_add = Gtk.Button(label="➕  Add Sync Pair")
        btn_add.add_css_class("suggested-action")
        btn_add.connect("clicked", self._on_add_clicked)
        group.add(self._action_row("Add a new sync pair", btn_add))

        self._refresh_profile_rows()
        return group

    # ---------- Run-now group ----------

    def _build_run_group(self):
        group = Adw.PreferencesGroup()
        group.set_title("Manual Run")

        self.progress_bar = Gtk.ProgressBar()
        self.progress_bar.set_show_text(True)
        self.progress_bar.set_text("Ready")
        row_progress = Adw.ActionRow(title="Progress")
        row_progress.add_suffix(self.progress_bar)
        group.add(row_progress)

        self.btn_run = Gtk.Button(label="🔄  Sync All Now")
        self.btn_run.add_css_class("suggested-action")
        self.btn_run.connect("clicked", self._on_run_clicked)
        self.btn_stop = Gtk.Button(label="✕  Stop")
        self.btn_stop.add_css_class("destructive-action")
        self.btn_stop.set_sensitive(False)
        self.btn_stop.connect("clicked", self._on_stop_clicked)

        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        btn_box.append(self.btn_run)
        btn_box.append(self.btn_stop)
        group.add(self._action_row("Run every enabled sync pair once", btn_box))

        return group

    @staticmethod
    def _action_row(subtitle, widget):
        row = Adw.ActionRow(title="")
        row.set_subtitle(subtitle)
        row.add_suffix(widget)
        return row

    # =====================================================
    # Profile rows
    # =====================================================

    def _refresh_profile_rows(self):
        while self.profiles_box.get_first_child():
            self.profiles_box.remove(self.profiles_box.get_first_child())

        if not self.profiles:
            empty = Gtk.Label(label="No sync pairs yet — click ➕ Add Sync Pair")
            empty.add_css_class("dim-label")
            self.profiles_box.append(empty)
            return

        for profile in self.profiles:
            self.profiles_box.append(self._make_profile_row(profile))

    def _make_profile_row(self, profile):
        arrow = {
            DIRECTION_UPLOAD_ONLY: "⬆",
            DIRECTION_DOWNLOAD_ONLY: "⬇",
        }.get(profile.direction, "⇄")
        status_icon = {
            "ok": "✅", "error": "❌", "never": "⏳",
        }.get(profile.last_sync_status, "⏸")
        paused = " ⏸" if not profile.enabled else ""

        row = Adw.ActionRow(
            title=f"{status_icon} {arrow} {profile.name}{paused}",
            subtitle=(f"{profile.local_dir or '?'}  ⇄  {profile.remote_dir or '?'}"
                      f"  ·  last run: {profile.last_sync_time or 'never'}"),
        )

        btn_edit = Gtk.Button(label="Edit")
        btn_edit.set_valign(Gtk.Align.CENTER)
        btn_edit.connect("clicked", lambda w, p=profile: self._open_editor(p))
        row.add_suffix(btn_edit)

        btn_del = Gtk.Button(label="🗑")
        btn_del.set_valign(Gtk.Align.CENTER)
        btn_del.add_css_class("destructive-action")
        btn_del.connect("clicked", lambda w, p=profile: self._remove_profile(p))
        row.add_suffix(btn_del)

        return row

    # =====================================================
    # Profile editor dialog
    # =====================================================

    def _open_editor(self, profile=None):
        editor = ProfileEditorDialog(self._parent_window, profile,
                                     on_saved=self._on_profile_saved)
        editor.present()

    def _on_add_clicked(self, widget):
        self._open_editor(None)

    def _on_profile_saved(self):
        self.profiles = self.store.load()
        self._refresh_profile_rows()
        self._toast("✓ Sync pair saved")

    def _remove_profile(self, profile):
        self.profiles = [p for p in self.profiles if p.id != profile.id]
        self.store.save(self.profiles)
        self._refresh_profile_rows()
        self._toast(f"🗑 Removed '{profile.name}'")

    # =====================================================
    # Scheduler wiring
    # =====================================================

    def _on_scheduler_toggled(self, widget, state):
        if state:
            interval = INTERVAL_CHOICES[self.dropdown_interval.get_selected()][1]
            ok, msg = self.cron.install(interval if interval else 15)
            self._toast("✓ Scheduler enabled — " + msg if ok
                        else "✗ Scheduler failed: " + msg)
        else:
            ok, msg = self.cron.remove()
            self._toast("◼ Scheduler disabled" if ok
                        else "✗ Could not remove schedule: " + msg)

    def _on_interval_changed(self, widget, param):
        if self.switch_enabled.get_active():
            interval = INTERVAL_CHOICES[self.dropdown_interval.get_selected()][1]
            ok, msg = self.cron.install(max(interval, 1))
            self._toast("✓ Schedule updated — " + msg if ok
                        else "✗ Schedule failed: " + msg)

    # =====================================================
    # Manual run
    # =====================================================

    def _on_run_clicked(self, widget):
        if self._busy:
            return
        cli = ConfigManager.find_cli(None)
        if not cli:
            self._toast("⚠ proton-drive CLI not found")
            return
        self.profiles = self.store.load()
        if not any(p.enabled for p in self.profiles):
            self._toast("⚠ No enabled sync pairs to run")
            return

        self._busy = True
        self._cancel_event = threading.Event()
        self.btn_run.set_sensitive(False)
        self.btn_stop.set_sensitive(True)
        self.progress_bar.set_fraction(0.0)

        engine = SyncEngine(cli_path=cli)
        threading.Thread(
            target=self._run_worker, args=(engine,),
            daemon=True,
        ).start()

    def _run_worker(self, engine):
        results = engine.sync_all(
            self.profiles,
            cancel_event=self._cancel_event,
            progress_callback=lambda frac, name: GLib.idle_add(
                self._progress_update, frac, name),
        )
        GLib.idle_add(self._run_done, results)

    def _on_stop_clicked(self, widget):
        self._cancel_event.set()
        self.progress_bar.set_text("Stopping…")

    def _progress_update(self, fraction, name):
        self.progress_bar.set_text(f"Syncing {name}…")
        return False

    def _run_done(self, results):
        self._busy = False
        self.btn_run.set_sensitive(True)
        self.btn_stop.set_sensitive(False)

        failed = sum(1 for r in results if r.failures)
        done = len(results) - failed
        if failed:
            self.progress_bar.set_text(f"Done — {done} ok, {failed} failed")
            self._toast(f"✗ Sync finished with {failed} failure(s)")
        else:
            self.progress_bar.set_fraction(1.0)
            self.progress_bar.set_text(f"Complete — {done} pair(s) synced")
            self._toast("✓ Sync complete")

        # Refresh status chips on profile rows
        self.profiles = self.store.load()
        for result in results:
            profile = self.store.get(result.profile_id)
            if profile:
                profile.last_sync_time = result.finished
                profile.last_sync_status = "ok" if result.ok else "error"
        self.store.save(self.profiles)
        self._refresh_profile_rows()
        return False

    # =====================================================
    # Helpers
    # =====================================================

    def _toast(self, message):
        if self._parent_window and hasattr(self._parent_window, "add_toast"):
            self._parent_window.add_toast(Adw.Toast(title=message, timeout=4))


# =========================================================
# Profile editor dialog
# =========================================================

class ProfileEditorDialog(Adw.Window):

    def __init__(self, parent, profile, on_saved=None):
        super().__init__()
        self.profile = profile or SyncProfile(name="New Sync Pair")
        self.is_new = profile is None
        self.on_saved = on_saved
        self.set_transient_for(parent)
        self.set_modal(True)
        self.set_title("Edit Sync Pair" if not self.is_new else "New Sync Pair")
        self.set_default_size(560, 640)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                          margin_top=16, margin_bottom=16,
                          margin_start=16, margin_end=16)

        # ---- Name ----
        self.entry_name = Gtk.Entry()
        self.entry_name.set_text(self.profile.name)
        content.append(self._labeled("Profile name", self.entry_name))

        # ---- Local directory ----
        self.entry_local = Gtk.Entry()
        self.entry_local.set_text(self.profile.local_dir or "")
        self.entry_local.set_hexpand(True)
        local_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        local_box.append(self.entry_local)
        btn_browse_local = Gtk.Button(label="Browse…")
        btn_browse_local.connect("clicked", lambda w: self._pick("local"))
        local_box.append(btn_browse_local)
        content.append(self._labeled("Local directory (sync FROM)",
                                     local_box))

        # ---- Remote directory ----
        self.entry_remote = Gtk.Entry()
        self.entry_remote.set_text(self.profile.remote_dir or "")
        self.entry_remote.set_placeholder_text("/my-files/Documents")
        content.append(self._labeled("Proton Drive directory (sync TO)",
                                     self.entry_remote))

        # ---- Direction ----
        self.dropdown_direction = Gtk.DropDown()
        self.dropdown_direction.set_model(Gtk.StringList.new([
            "⇄  Two-way (upload then download)",
            "⬆  Export only (local → Drive)",
            "⬇  Import only (Drive → local)",
        ]))
        dir_index = {
            DIRECTION_BIDIRECTIONAL: 0,
            DIRECTION_UPLOAD_ONLY: 1,
            DIRECTION_DOWNLOAD_ONLY: 2,
        }.get(self.profile.direction, 0)
        self.dropdown_direction.set_selected(dir_index)
        content.append(self._labeled("Sync direction", self.dropdown_direction))

        # ---- Delete policy ----
        self.dropdown_delete = Gtk.DropDown()
        self.dropdown_delete.set_model(Gtk.StringList.new([
            "🛡  Safe — deleted files go to a local trash folder first",
            "🔁  Mirror — deletions propagate (like the Windows app)",
            "📦  Keep both — never delete anything",
        ]))
        del_index = {
            DELETE_SAFE: 0, DELETE_MIRROR: 1, DELETE_KEEP_BOTH: 2,
        }.get(self.profile.delete_policy, 0)
        self.dropdown_delete.set_selected(del_index)
        content.append(self._labeled("Deletion policy", self.dropdown_delete))

        # ---- Schedule interval ----
        self.dropdown_interval = Gtk.DropDown()
        self.dropdown_interval.set_model(Gtk.StringList.new(
            [label for label, _ in INTERVAL_CHOICES]))
        prof_index = next((i for i, (_, mins) in enumerate(INTERVAL_CHOICES)
                           if mins == self.profile.interval_minutes), 0)
        self.dropdown_interval.set_selected(prof_index)
        content.append(self._labeled("Sync schedule (this pair)",
                                     self.dropdown_interval))

        # ---- Exclusions ----
        self.entry_exclude = Gtk.Entry()
        self.entry_exclude.set_text(", ".join(self.profile.exclude_patterns))
        self.entry_exclude.set_placeholder_text(
            "*.tmp, ~/.cache/*, Thumbs.db")
        content.append(self._labeled(
            "Exclude patterns (comma-separated wildcards)", self.entry_exclude))

        # ---- Switches row ----
        switches = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=24)

        self.switch_enabled = Gtk.Switch()
        self.switch_enabled.set_active(self.profile.enabled)
        switches.append(self._labeled("Enabled", self.switch_enabled))

        self.switch_auto_start = Gtk.Switch()
        self.switch_auto_start.set_active(self.profile.auto_sync_on_start)
        switches.append(self._labeled("Sync on app start",
                                      self.switch_auto_start))

        self.switch_hidden = Gtk.Switch()
        self.switch_hidden.set_active(self.profile.include_hidden)
        switches.append(self._labeled("Include hidden files",
                                      self.switch_hidden))

        self.switch_live = Gtk.Switch()
        self.switch_live.set_active(self.profile.live_sync)
        switches.append(self._labeled("Live sync (watch for changes)",
                                      self.switch_live))
        content.append(switches)

        # ---- Save / Cancel ----
        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        btn_box.set_halign(Gtk.Align.END)
        btn_cancel = Gtk.Button(label="Cancel")
        btn_cancel.connect("clicked", lambda w: self.close())
        btn_save = Gtk.Button(label="💾  Save Sync Pair")
        btn_save.add_css_class("suggested-action")
        btn_save.connect("clicked", self._on_save)
        btn_box.append(btn_cancel)
        btn_box.append(btn_save)
        content.append(btn_box)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_child(content)
        self.set_content(scrolled)

    def _labeled(self, title, widget):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        label = Gtk.Label(label=title)
        label.set_halign(Gtk.Align.START)
        label.add_css_class("caption")
        label.add_css_class("dim-label")
        box.append(label)
        box.append(widget)
        return box

    def _pick(self, which):
        entry = self.entry_local if which == "local" else None
        if entry is None:
            return
        browser = FileBrowserWindow(self.get_transient_for(),
                                    start_path=entry.get_text() or None)
        browser.connect("file-selected", lambda w, p: entry.set_text(p))
        browser.present()

    def _on_save(self, widget):
        self.profile.name = self.entry_name.get_text().strip() or "Sync Pair"
        self.profile.local_dir = os.path.expanduser(
            self.entry_local.get_text().strip())
        self.profile.remote_dir = self.entry_remote.get_text().strip()
        self.profile.direction = [
            DIRECTION_BIDIRECTIONAL, DIRECTION_UPLOAD_ONLY,
            DIRECTION_DOWNLOAD_ONLY][self.dropdown_direction.get_selected()]
        self.profile.delete_policy = [
            DELETE_SAFE, DELETE_MIRROR, DELETE_KEEP_BOTH][
            self.dropdown_delete.get_selected()]
        self.profile.interval_minutes = INTERVAL_CHOICES[
            self.dropdown_interval.get_selected()][1]
        self.profile.exclude_patterns = [
            s.strip() for s in self.entry_exclude.get_text().split(",")
            if s.strip()]
        self.profile.enabled = self.switch_enabled.get_active()
        self.profile.auto_sync_on_start = self.switch_auto_start.get_active()
        self.profile.include_hidden = self.switch_hidden.get_active()
        self.profile.live_sync = self.switch_live.get_active()

        from ui.function.sync_profiles import SyncProfileStore
        store = SyncProfileStore()
        profiles = store.load()
        if self.is_new:
            profiles.append(self.profile)
        else:
            profiles = [p if p.id != self.profile.id else self.profile
                        for p in profiles]
        store.save(profiles)

        self.close()
        if self.on_saved:
            self.on_saved()
