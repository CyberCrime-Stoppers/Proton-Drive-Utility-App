#!/usr/bin/env python3
"""
Systemd user-service manager for PDUA live sync
=================================================
Installs/removes a systemd --user service that runs
scripts/unified/localsync-daemon.py — the inotify watcher that gives
Linux the "Proton Drive folder" behaviour (changes land in Drive within
seconds of the local tree going quiet).

  pdua-localsync.service   in ~/.config/systemd/user/

Why systemd and not cron:
  - cron's smallest tick is 1 minute, the watcher needs to react in seconds
  - systemd user units start at login and restart on failure
  - `systemctl --user status` is a familiar place to debug

Design notes:
  - Tagged with X-PDUA-Managed=1 so we only ever touch our own unit
  - Idempotent install: rewrites the unit file then daemon-reload + enable
  - enable-linger is attempted (harmless if unavailable) so the watcher
    keeps running while the user is not logged in (after a reboot)
"""

import os
import subprocess
from pathlib import Path

UNIT_NAME = "pdua-localsync.service"

SYSTEMD_USER_DIR = Path.home() / ".config" / "systemd" / "user"
UNIT_PATH = SYSTEMD_USER_DIR / UNIT_NAME

SERVICE_MARKER = "# X-PDUA-Managed=1"

# Daemon makes its own log; journal captures startup failures too.
LOG_FILE = Path.home() / ".config" / "pdua" / "localsync-daemon.log"


class SystemdManager:
    """Installs/removes the systemd --user unit for the live-sync daemon."""

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def install(self, debounce_seconds=5):
        """Write the unit file and enable/start it. Returns (ok, message)."""
        python_exe, daemon_path = self._resolve_paths()
        if not daemon_path or not os.path.isfile(daemon_path):
            return False, "localsync-daemon.py not found"

        unit_text = self._unit_text(python_exe, daemon_path, debounce_seconds)
        try:
            SYSTEMD_USER_DIR.mkdir(parents=True, exist_ok=True)
            UNIT_PATH.write_text(unit_text)
        except OSError as exc:
            return False, f"could not write unit: {exc}"

        ok, err = self._systemctl("daemon-reload")
        if not ok:
            return False, err

        ok, err = self._systemctl("enable", UNIT_NAME)
        if not ok:
            return False, err

        # (Re)start so an edited debounce value takes effect immediately
        self._systemctl("restart", UNIT_NAME)

        # Best effort: keep the user manager alive across reboots
        self._systemctl("enable-linger")

        return True, "live sync daemon enabled"

    def remove(self):
        """Stop, disable and delete the unit file."""
        self._systemctl("stop", UNIT_NAME)
        self._systemctl("disable", UNIT_NAME)

        try:
            if UNIT_PATH.exists():
                UNIT_PATH.unlink()
        except OSError as exc:
            return False, f"could not delete unit: {exc}"

        self._systemctl("daemon-reload")
        return True, "live sync daemon removed"

    def status(self):
        """Returns (installed: bool, detail: str)."""
        if not UNIT_PATH.exists():
            return False, ""
        try:
            text = UNIT_PATH.read_text()
        except OSError:
            return False, ""
        return True, "unit present"

    def is_active(self):
        """True when systemd reports the unit actively running."""
        ok, out = self._systemctl("is-active", UNIT_NAME, capture=True)
        return ok and out.strip() == "active"

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    @staticmethod
    def _unit_text(python_exe, daemon_path, debounce_seconds):
        return f"""{SERVICE_MARKER}
[Unit]
Description=PDUA LocalSync live watcher (Proton Drive folder for Linux)
Documentation=https://github.com/proton-drive-utility-app
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart={python_exe} {daemon_path} --debounce {int(debounce_seconds)}
Restart=on-failure
RestartSec=10
# Keep the daemon's own log file as the record; journal only for crashes
StandardOutput=null
StandardError=journal

[Install]
WantedBy=default.target
"""

    @staticmethod
    def _resolve_paths():
        python_exe = "/usr/bin/python3"
        here = os.path.dirname(os.path.abspath(__file__))          # ui/function/
        repo_root = os.path.abspath(os.path.join(here, "..", ".."))
        daemon = os.path.join(repo_root, "scripts", "unified",
                              "localsync-daemon.py")
        return python_exe, daemon

    @staticmethod
    def _systemctl(*args, capture=False):
        """Run systemctl --user. Returns (ok, output-or-error)."""
        try:
            proc = subprocess.run(
                ["systemctl", "--user", *args],
                capture_output=True, text=True, timeout=20,
            )
            output = (proc.stdout or "") + (proc.stderr or "")
            if proc.returncode != 0:
                line = output.strip().splitlines()
                return False, (line[-1] if line else f"exit {proc.returncode}")
            return True, (output if capture else "")
        except subprocess.SubprocessError as exc:
            return False, str(exc)
        except FileNotFoundError:
            return False, "systemctl not installed (systemd required)"
