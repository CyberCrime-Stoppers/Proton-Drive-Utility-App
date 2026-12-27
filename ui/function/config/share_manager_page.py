#!/usr/bin/env python3
"""
Share Manager Page for PDUA — wraps the Proton Drive CLI `sharing` group
=======================================================================

Backed by the official proton-drive CLI (0.8.0+):

  proton-drive sharing status <path> --json
  proton-drive sharing invite -u EMAIL [-u EMAIL...] -r ROLE [-m MSG] [-n] <path>
  proton-drive sharing remove -e EMAIL... <path> | --everyone <path>
  proton-drive sharing set-url [--role ROLE] [--password PW] [--expiration DATE] <path>
  proton-drive sharing remove-url <path>

sharing status JSON fields (developer.proton.me/drive-cli/reference/sharing-status):

  members[]              — accepted invitations: inviteeEmail, role
  protonInvitations[]    — pending Proton-user invites: inviteeEmail, role
  nonProtonInvitations[] — pending external invites: inviteeEmail, role, state
  urlAccess              — public link: url, role, expirationTime,
                           customPassword, numberOfInitializedDownloads
  editorsCanShare        — bool

All CLI calls run in a worker thread; UI updates go through GLib.idle_add.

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

CLI_TIMEOUT = 60

ROLES = ["viewer", "editor", "admin"]
LINK_ROLES = ["viewer", "editor"]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _parse_sharing(stdout: str) -> dict:
    """Return the sharing-settings object; {} when the item is not shared."""
    text = (stdout or "").strip()
    if not text or text.upper() == "N/A":
        return {}
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _last_line(text: str, fallback: str = "The CLI reported an error.") -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return lines[-1][:200] if lines else fallback


# ---------------------------------------------------------------------------
# The page
# ---------------------------------------------------------------------------

class ShareManagerPage:
    """Inspect and edit sharing for a Proton Drive item (CLI `sharing` group)."""

    def __init__(self, on_navigate=None):
        self.on_navigate = on_navigate
        self._parent_window = None
        self._cli_path = None
        self._current_path = ""
        self._busy = False

        # rows we added to each group (PreferencesGroup has internal children
        # we must not touch — only remove the rows we own)
        self._member_rows = []
        self._invite_rows = []
        self._link_rows = []

    # =====================================================
    # Build
    # =====================================================

    def build(self, parent_window=None):
        self._parent_window = parent_window

        container = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=18,
            margin_top=20, margin_bottom=20, margin_start=20, margin_end=20,
        )

        # ---- Header row ----
        header_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        title = Gtk.Label(label="🔗  Share Manager")
        title.add_css_class("title-2")
        title.set_halign(Gtk.Align.START)
        title.set_hexpand(True)

        self.btn_refresh = Gtk.Button(label="🔄  Refresh")
        self.btn_refresh.add_css_class("suggested-action")
        self.btn_refresh.connect("clicked", lambda *_: self._reload())

        header_box.append(title)
        header_box.append(self.btn_refresh)
        container.append(header_box)

        # ---- Path chooser ----
        chooser = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.path_entry = Gtk.Entry(placeholder_text="/my-files/Reports")
        self.path_entry.set_hexpand(True)
        self.path_entry.connect("activate", lambda *_: self._reload())

        self.btn_load = Gtk.Button(label="Load")
        self.btn_load.add_css_class("suggested-action")
        self.btn_load.connect("clicked", lambda *_: self._reload())

        chooser.append(self.path_entry)
        chooser.append(self.btn_load)
        container.append(chooser)

        # ---- Status line ----
        self.status_label = Gtk.Label(label="Enter a remote path to see who has access.")
        self.status_label.add_css_class("dim-label")
        self.status_label.set_halign(Gtk.Align.START)
        self.status_label.set_wrap(True)
        container.append(self.status_label)

        # ---- Members ----
        self.members_group = Adw.PreferencesGroup()
        self.members_group.set_title("Members")
        self.members_group.set_description("People who accepted an invitation")
        container.append(self.members_group)

        # ---- Pending invitations ----
        self.invites_group = Adw.PreferencesGroup()
        self.invites_group.set_title("Pending invitations")
        container.append(self.invites_group)

        # ---- Public link status (rebuilt on every load) ----
        self.link_group = Adw.PreferencesGroup()
        self.link_group.set_title("Public link")
        container.append(self.link_group)

        # ---- Invite form (static) ----
        self.invite_group = Adw.PreferencesGroup()
        self.invite_group.set_title("Invite someone")
        self.invite_group.set_description(
            "If the item is already shared with that email, their role is updated."
        )

        self.invite_email = Gtk.Entry(placeholder_text="someone@example.com")
        self.invite_email.set_valign(Gtk.Align.CENTER)
        self.invite_email.set_size_request(260, -1)
        row_email = Adw.ActionRow(title="Email address")
        row_email.add_suffix(self.invite_email)
        self.invite_group.add(row_email)

        self.invite_role = Gtk.DropDown.new_from_strings(ROLES)
        self.invite_role.set_valign(Gtk.Align.CENTER)
        row_role = Adw.ActionRow(
            title="Role",
            subtitle="viewer · editor · admin",
        )
        row_role.add_suffix(self.invite_role)
        self.invite_group.add(row_role)

        self.invite_message = Gtk.Entry(placeholder_text="Please review the reports")
        self.invite_message.set_valign(Gtk.Align.CENTER)
        self.invite_message.set_size_request(260, -1)
        row_msg = Adw.ActionRow(
            title="Message (optional)",
            subtitle="Sent as plain text in the email, not end-to-end encrypted",
        )
        row_msg.add_suffix(self.invite_message)
        self.invite_group.add(row_msg)

        self.invite_include_name = Gtk.CheckButton(
            label="Include the item name in the invitation email"
        )
        self.invite_include_name.set_valign(Gtk.Align.CENTER)
        row_name = Adw.ActionRow(title="Include item name")
        row_name.add_suffix(self.invite_include_name)
        self.invite_group.add(row_name)

        self.btn_invite = Gtk.Button(label="➕  Invite")
        self.btn_invite.add_css_class("suggested-action")
        self.btn_invite.set_valign(Gtk.Align.CENTER)
        self.btn_invite.connect("clicked", lambda *_: self._do_invite())
        row_invite = Adw.ActionRow(title="Send invitation")
        row_invite.add_suffix(self.btn_invite)
        self.invite_group.add(row_invite)

        container.append(self.invite_group)

        # ---- Link settings form (static) ----
        self.link_form_group = Adw.PreferencesGroup()
        self.link_form_group.set_title("Link settings")
        self.link_form_group.set_description(
            "Create or change the public link. Anyone with the link can open the item."
        )

        self.url_role = Gtk.DropDown.new_from_strings(LINK_ROLES)
        self.url_role.set_valign(Gtk.Align.CENTER)
        row_url_role = Adw.ActionRow(
            title="Link role", subtitle="What people with the link can do"
        )
        row_url_role.add_suffix(self.url_role)
        self.link_form_group.add(row_url_role)

        self.url_password = Gtk.Entry(placeholder_text="Optional password")
        self.url_password.set_visibility(False)
        self.url_password.set_valign(Gtk.Align.CENTER)
        self.url_password.set_size_request(220, -1)
        row_url_pw = Adw.ActionRow(
            title="Password (optional)",
            subtitle="Passed to the CLI as an argument — visible to local users in the process list",
        )
        row_url_pw.add_suffix(self.url_password)
        self.link_form_group.add(row_url_pw)

        self.url_expiration = Gtk.Entry(placeholder_text="2026-06-30")
        self.url_expiration.set_valign(Gtk.Align.CENTER)
        self.url_expiration.set_size_request(160, -1)
        row_url_exp = Adw.ActionRow(
            title="Expiration (optional)",
            subtitle="ISO 8601 date — the link stops working that day",
        )
        row_url_exp.add_suffix(self.url_expiration)
        self.link_form_group.add(row_url_exp)

        self.btn_set_url = Gtk.Button(label="🔗  Create / update link")
        self.btn_set_url.add_css_class("suggested-action")
        self.btn_set_url.set_valign(Gtk.Align.CENTER)
        self.btn_set_url.connect("clicked", lambda *_: self._do_set_url())

        self.btn_remove_url = Gtk.Button(label="Remove link")
        self.btn_remove_url.add_css_class("destructive-action")
        self.btn_remove_url.set_valign(Gtk.Align.CENTER)
        self.btn_remove_url.connect("clicked", lambda *_: self._do_remove_url())

        btn_link_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        btn_link_box.append(self.btn_set_url)
        btn_link_box.append(self.btn_remove_url)
        row_url_actions = Adw.ActionRow(title="Link actions")
        row_url_actions.add_suffix(btn_link_box)
        self.link_form_group.add(row_url_actions)

        container.append(self.link_form_group)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_child(container)

        self._clear_rows(self.members_group, self._member_rows)
        self._clear_rows(self.invites_group, self._invite_rows)
        self._clear_rows(self.link_group, self._link_rows)
        rows = Adw.ActionRow(
            title="No item loaded yet — enter a path above and press Load."
        )
        self.members_group.add(rows)
        self._member_rows.append(rows)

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

    def _run_cli(self, argv, on_done):
        """Run the CLI in a worker thread; on_done(ok, stdout, stderr) on main thread."""
        cli = self._cli()
        if not cli:
            self._set_status("⚠ proton-drive CLI not found — set its path in Options.")
            return

        self._set_busy(True)

        def worker():
            try:
                proc = subprocess.run(
                    [cli, *argv], capture_output=True, text=True, timeout=CLI_TIMEOUT
                )
                ok = proc.returncode == 0
                out, err = proc.stdout or "", proc.stderr or ""
            except subprocess.TimeoutExpired:
                ok, out, err = False, "", f"Timed out after {CLI_TIMEOUT}s."
            except Exception as exc:  # noqa: BLE001 — surfaced to the user
                ok, out, err = False, "", str(exc)
            GLib.idle_add(self._finish, on_done, ok, out, err)

        threading.Thread(target=worker, daemon=True, name="pdua-sharing").start()

    def _finish(self, on_done, ok, out, err):
        self._set_busy(False)
        on_done(ok, out, err)
        return False

    def _set_busy(self, busy):
        self._busy = busy
        for btn in (self.btn_load, self.btn_refresh, self.btn_invite,
                    self.btn_set_url, self.btn_remove_url):
            try:
                btn.set_sensitive(not busy)
            except Exception:
                pass

    def _set_status(self, text):
        self.status_label.set_text(text)

    def _window(self):
        for attr in ("_parent_window", "parent_window", "window", "app_window"):
            w = getattr(self, attr, None)
            if isinstance(w, Gtk.Window):
                return w
        root = self.get_root() if hasattr(self, "get_root") else None
        return root if isinstance(root, Gtk.Window) else None

    @staticmethod
    def _clear_rows(group, rows):
        """Remove only the rows we added — PreferencesGroup has internal children."""
        for row in rows:
            try:
                group.remove(row)
            except Exception:
                pass
        rows.clear()

    @staticmethod
    def _dropdown_value(dropdown):
        item = dropdown.get_selected_item()
        return item.get_string() if item is not None else ""

    # =====================================================
    # Load / render
    # =====================================================

    def _reload(self):
        path = (self.path_entry.get_text() or "").strip()
        if not path.startswith("/"):
            self._set_status("⚠ Enter an absolute remote path (starting with /).")
            return
        self._current_path = path
        self._set_status(f"Loading sharing status for {path}…")
        self._run_cli(["sharing", "status", path, "--json"], self._on_status)

    def _on_status(self, ok, stdout, stderr):
        if not ok:
            self._set_status("⚠ " + _last_line(stderr or stdout, "sharing status failed"))
            return
        self._render_sharing(_parse_sharing(stdout))
        self._set_status(f"Loaded sharing status for {self._current_path}")

    def _add_row(self, group, rows, row):
        group.add(row)
        rows.append(row)
        return row

    def _render_sharing(self, data):
        self._clear_rows(self.members_group, self._member_rows)
        self._clear_rows(self.invites_group, self._invite_rows)
        self._clear_rows(self.link_group, self._link_rows)

        # ---- members ----
        members = data.get("members") or []
        if members:
            for member in members:
                email = member.get("inviteeEmail") or "?"
                role = member.get("role") or "?"
                row = Adw.ActionRow(title=email, subtitle=f"Role: {role}")
                btn = Gtk.Button(label="Remove")
                btn.add_css_class("destructive-action")
                btn.set_valign(Gtk.Align.CENTER)
                btn.connect("clicked", lambda _b, e=email: self._confirm_remove_email(e))
                row.add_suffix(btn)
                self._add_row(self.members_group, self._member_rows, row)
        else:
            self._add_row(
                self.members_group, self._member_rows,
                Adw.ActionRow(title="No members — only you have access."),
            )

        # ---- pending invitations (Proton + external) ----
        pending = []
        for inv in data.get("protonInvitations") or []:
            pending.append((inv, "Proton account"))
        for inv in data.get("nonProtonInvitations") or []:
            pending.append((inv, f"No Proton account (state: {inv.get('state', '?')})"))

        if pending:
            for inv, kind in pending:
                email = inv.get("inviteeEmail") or "?"
                role = inv.get("role") or "?"
                row = Adw.ActionRow(title=email, subtitle=f"Role: {role} — {kind}")
                btn = Gtk.Button(label="Cancel invite")
                btn.add_css_class("destructive-action")
                btn.set_valign(Gtk.Align.CENTER)
                btn.connect("clicked", lambda _b, e=email: self._confirm_remove_email(e))
                row.add_suffix(btn)
                self._add_row(self.invites_group, self._invite_rows, row)
        else:
            self._add_row(
                self.invites_group, self._invite_rows,
                Adw.ActionRow(title="No pending invitations."),
            )

        # ---- public link ----
        url_access = data.get("urlAccess") or {}
        link_rows = self._link_rows
        if url_access.get("url"):
            url = url_access.get("url") or ""
            role = url_access.get("role") or "?"
            row_url = Adw.ActionRow(title="Public link", subtitle=url)
            copy_btn = Gtk.Button(label="Copy")
            copy_btn.set_valign(Gtk.Align.CENTER)
            copy_btn.connect("clicked", lambda _b, u=url: self._copy_to_clipboard(u))
            row_url.add_suffix(copy_btn)
            self._add_row(self.link_group, link_rows, row_url)

            self._add_row(self.link_group, link_rows, Adw.ActionRow(
                title=f"Link role: {role}",
                subtitle="What people with the link can do",
            ))

            expiration = url_access.get("expirationTime")
            self._add_row(self.link_group, link_rows, Adw.ActionRow(
                title="Expiration",
                subtitle=str(expiration) if expiration else "No expiration set",
            ))

            password_set = bool(url_access.get("customPassword"))
            self._add_row(self.link_group, link_rows, Adw.ActionRow(
                title="Password protected",
                subtitle="Yes" if password_set else "No password",
            ))

            downloads = url_access.get("numberOfInitializedDownloads")
            if downloads is not None:
                self._add_row(self.link_group, link_rows, Adw.ActionRow(
                    title="Downloads started",
                    subtitle=str(downloads),
                ))
        else:
            self._add_row(self.link_group, link_rows, Adw.ActionRow(
                title="No public link",
                subtitle="Use the Link settings below to create one",
            ))

        # ---- editorsCanShare ----
        if "editorsCanShare" in data:
            self._add_row(self.link_group, link_rows, Adw.ActionRow(
                title="Editors can share",
                subtitle="Yes" if data.get("editorsCanShare") else "No",
            ))

    # =====================================================
    # Actions
    # =====================================================

    def _refresh_after_mutation(self, ok, stdout, stderr):
        if not ok:
            self._set_status("⚠ " + _last_line(stderr or stdout, "action failed"))
            return
        data = _parse_sharing(stdout)
        if data:
            self._render_sharing(data)
            self._set_status("Done — sharing settings updated.")
        else:
            self._reload()

    def _do_invite(self):
        path = self._current_path
        if not path:
            self._set_status("⚠ Load a shared item first (enter its path).")
            return

        email = (self.invite_email.get_text() or "").strip()
        if not email or "@" not in email:
            self._set_status("⚠ Enter a valid email address to invite.")
            return

        role = self._dropdown_value(self.invite_role) or "viewer"
        argv = ["sharing", "invite", "--user", email, "--role", role]

        message = (self.invite_message.get_text() or "").strip()
        if message:
            argv += ["--message", message]
        if self.invite_include_name.get_active():
            argv.append("--include-node-name")

        argv.append(path)
        argv.append("--json")

        self._set_status(f"Inviting {email} as {role}…")
        self._run_cli(argv, self._invite_done)

    def _invite_done(self, ok, stdout, stderr):
        if ok:
            self.invite_email.set_text("")
            self.invite_message.set_text("")
        self._refresh_after_mutation(ok, stdout, stderr)

    def _confirm_remove_email(self, email):
        self._confirm(
            "Remove access",
            f'Remove access for {email}?\n\nThe public link is not affected.',
            "Remove",
            lambda: self._do_remove_email(email),
        )

    def _do_remove_email(self, email):
        path = self._current_path
        if not path:
            return
        self._set_status(f"Removing {email}…")
        self._run_cli(
            ["sharing", "remove", "--email", email, path, "--json"],
            self._refresh_after_mutation,
        )

    def _do_set_url(self):
        path = self._current_path
        if not path:
            self._set_status("⚠ Load a shared item first (enter its path).")
            return

        role = self._dropdown_value(self.url_role) or "viewer"
        argv = ["sharing", "set-url", "--role", role]

        password = self.url_password.get_text() or ""
        if password:
            argv += ["--password", password]

        expiration = (self.url_expiration.get_text() or "").strip()
        if expiration:
            argv += ["--expiration", expiration]

        argv.append(path)
        argv.append("--json")

        self._set_status("Creating / updating public link…")
        self._run_cli(argv, self._set_url_done)

    def _set_url_done(self, ok, stdout, stderr):
        if ok:
            self.url_password.set_text("")
            self.url_expiration.set_text("")
        self._refresh_after_mutation(ok, stdout, stderr)

    def _do_remove_url(self):
        path = self._current_path
        if not path:
            return
        self._confirm(
            "Remove public link",
            "Anyone with the link will lose access to this item.\n"
            "Members you invited keep their access.",
            "Remove link",
            self._do_remove_url_confirmed,
        )

    def _do_remove_url_confirmed(self):
        self._set_status("Removing public link…")
        self._run_cli(
            ["sharing", "remove-url", self._current_path, "--json"],
            self._refresh_after_mutation,
        )

    def _copy_to_clipboard(self, text):
        try:
            win = self._window()
            clipboard = win.get_clipboard() if win is not None else None
            if clipboard is not None:
                clipboard.set(text)
                self._set_status("Link copied to clipboard.")
                return
        except Exception:
            pass
        self._set_status("Could not copy the link.")

    # =====================================================
    # Dialogs
    # =====================================================

    def _confirm(self, heading, body, ok_label, on_ok):
        win = self._window()
        dialog = Adw.MessageDialog(
            transient_for=win,
            heading=heading, body=body,
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("ok", ok_label)
        dialog.set_response_appearance("ok", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("ok")
        dialog.set_close_response("cancel")

        def respond(dlg, resp):
            dlg.destroy()
            if resp == "ok":
                on_ok()

        dialog.connect("response", respond)
        dialog.present()
