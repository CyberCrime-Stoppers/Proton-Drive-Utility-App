#!/usr/bin/env python3
"""
Cron Manager for PDUA — LocalSync Utility
==========================================
Installs/removes a crontab entry that keeps scheduled sync profiles running
even when the GUI is closed. One single cron line manages ALL profiles:

    */N * * * * <python3> <repo>/scripts/unified/localsync-cron-wrapper.py

Every profile's own interval_minutes is checked inside the wrapper, so
changing a schedule in the GUI only rewrites ONE cron line (and only when
the base interval actually changes).

Design notes:
  - Idempotent: install() removes any previous PDUA line first.
  - Tagged with "# pdua-localsync" so we never touch foreign cron entries.
  - Never modifies crontab lines it doesn't own.
"""

import os
import subprocess
from ui.function.sync_profiles import CONFIG_DIR

CRON_TAG = "# pdua-localsync"
LOG_FILE = CONFIG_DIR / "localsync-cron.log"


class CronManager:

    def __init__(self, cli_path=None):
        self.cli_path = cli_path

    # ---------------------------------------------------------------
    # Public API
    # ---------------------------------------------------------------

    def install(self, base_interval_minutes):
        """Write/refresh the PDUA cron line. Returns (ok, message)."""
        python_exe, wrapper_path = self._resolve_paths()
        if not wrapper_path or not os.path.isfile(wrapper_path):
            return False, "wrapper script not found"

        line = self._cron_line(python_exe, wrapper_path, base_interval_minutes)
        lines = self._read_crontab()

        # Strip any previous PDUA lines, then append the fresh one
        kept = [l for l in lines if CRON_TAG not in l]
        kept.append(line)

        ok, err = self._write_crontab(kept)
        if ok:
            msg = f"scheduled every {base_interval_minutes} min"
            return True, msg
        return False, err

    def remove(self):
        """Remove the PDUA cron line, leaving everything else untouched."""
        lines = self._read_crontab()
        kept = [l for l in lines if CRON_TAG not in l]
        if len(kept) == len(lines):
            return True, "no PDUA schedule found"
        ok, err = self._write_crontab(kept)
        return (True, "schedule removed") if ok else (False, err)

    def status(self):
        """Returns (installed: bool, line: str or '')."""
        for line in self._read_crontab():
            if CRON_TAG in line:
                return True, line
        return False, ""

    def effective_base_interval(self):
        """Parse the installed cron line and return its interval in minutes."""
        installed, line = self.status()
        if not installed:
            return None
        fields = line.split()
        if len(fields) < 6:
            return None
        minute_field = fields[0]
        # We only ever install */N forms
        if minute_field.startswith("*/"):
            try:
                return int(minute_field[2:])
            except ValueError:
                return None
        return None

    # ---------------------------------------------------------------
    # Internals
    # ---------------------------------------------------------------

    @staticmethod
    def _cron_line(python_exe, wrapper_path, interval):
        return (
            f"*/{interval} * * * * {python_exe} {wrapper_path} "
            f">> '{LOG_FILE}' 2>&1 {CRON_TAG}"
        )

    @staticmethod
    def _resolve_paths():
        python_exe = "/usr/bin/python3"
        # Walk up from this file (ui/function/) to the repo root, then into
        # scripts/unified/
        here = os.path.dirname(os.path.abspath(__file__))
        repo_root = os.path.abspath(os.path.join(here, "..", ".."))
        wrapper = os.path.join(repo_root, "scripts", "unified",
                               "localsync-cron-wrapper.py")
        return python_exe, wrapper

    @staticmethod
    def _read_crontab():
        try:
            proc = subprocess.run(
                ["crontab", "-l"], capture_output=True, text=True, timeout=10
            )
            if proc.returncode != 0:
                # "no crontab for user" — not an error for us
                return []
            return proc.stdout.splitlines()
        except (subprocess.SubprocessError, OSError) as e:
            print(f"[CronManager] crontab -l failed: {e}")
            return []

    @staticmethod
    def _write_crontab(lines):
        try:
            content = "\n".join(lines).rstrip("\n") + "\n"
            proc = subprocess.run(
                ["crontab", "-"], input=content, text=True, timeout=10
            )
            if proc.returncode != 0:
                return False, f"crontab write exited {proc.returncode}"
            return True, ""
        except (subprocess.SubprocessError, OSError) as e:
            return False, str(e)
