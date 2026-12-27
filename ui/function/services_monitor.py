#!/usr/bin/env python3
"""
Services Monitor for PDUA — LocalSync Utility
==============================================
The "Status Board" backend — like the services view in sereneos-control-panel,
but only showing sync & Proton-related items:

  • PDUA LocalSync scheduler   (crontab entry installed?)
  • proton-drive CLI          (binary found? version?)
  • Proton session / login    (auth status via CLI)
  • Per-profile health        (last sync time + status for every profile)
  • Network reachability      (drive.proton.me reachable?)

The GUI page (services_status_page.py) calls collect() from a background
thread and renders the results on the main loop via GLib.idle_add.
"""

import os
import subprocess
import urllib.request
from datetime import datetime
from pathlib import Path

from ui.function.config_manager import ConfigManager
from ui.function.cron_manager import CronManager
from ui.function.sync_profiles import SyncProfileStore, PROFILES_FILE


def collect():
    """
    Gather all status rows. Safe to run in a worker thread.
    Returns a list of dicts:
      {key, name, state, detail, status}  status in: ok | warn | error | off
    """
    rows = []

    rows.append(_check_scheduler())
    rows.append(_check_cli())
    rows.append(_check_auth())
    rows.append(_check_network())

    # Per-profile rows (only if any profiles exist)
    profiles = SyncProfileStore().load()
    if profiles:
        for profile in profiles:
            rows.append(_profile_row(profile))
    else:
        rows.append({
            "key": "profiles_none",
            "name": "Sync Profiles",
            "state": "none configured",
            "detail": "Add a sync pair in AutoSync Setup to begin",
            "status": "off",
        })

    return rows


# -------------------------------------------------------------------
# Individual checks
# -------------------------------------------------------------------

def _check_scheduler():
    installed, line = CronManager().status()
    if installed:
        interval = CronManager().effective_base_interval()
        label = f"every {interval} min" if interval else "installed"
        return {
            "key": "scheduler",
            "name": "PDUA LocalSync Scheduler",
            "state": "running",
            "detail": f"crontab entry active — {label}",
            "status": "ok",
        }
    return {
        "key": "scheduler",
        "name": "PDUA LocalSync Scheduler",
        "state": "stopped",
        "detail": "no crontab entry — scheduled syncs are NOT running",
        "status": "off",
    }


def _check_cli():
    cli = ConfigManager.find_cli(None)
    if not cli:
        return {
            "key": "cli",
            "name": "proton-drive CLI",
            "state": "not found",
            "detail": "install the CLI or set its path in Sync Center → Advanced",
            "status": "error",
        }
    version = _cli_version(cli)
    return {
        "key": "cli",
        "name": "proton-drive CLI",
        "state": "installed",
        "detail": f"{cli}{(' — ' + version) if version else ''}",
        "status": "ok",
    }


def _check_auth():
    cli = ConfigManager.find_cli(None)
    if not cli:
        return {
            "key": "auth",
            "name": "Proton Account Session",
            "state": "unknown",
            "detail": "cannot check — CLI missing",
            "status": "warn",
        }
    try:
        proc = subprocess.run(
            [cli, "auth", "status"],
            capture_output=True, text=True, timeout=10,
        )
        if proc.returncode == 0:
            return {
                "key": "auth",
                "name": "Proton Account Session",
                "state": "logged in",
                "detail": (proc.stdout or "").strip().splitlines()[0][:100]
                           if (proc.stdout or "").strip() else "session valid",
                "status": "ok",
            }
        return {
            "key": "auth",
            "name": "Proton Account Session",
            "state": "logged out",
            "detail": "use menu → Login to reconnect your Proton account",
            "status": "warn",
        }
    except (subprocess.SubprocessError, OSError):
        return {
            "key": "auth",
            "name": "Proton Account Session",
            "state": "check failed",
            "detail": "CLI did not respond in time",
            "status": "warn",
        }


def _check_network():
    probes = [
        ("drive.proton.me", "https://drive.proton.me"),
        ("account.proton.me", "https://account.proton.me"),
    ]
    for host, url in probes:
        if _http_reachable(url):
            return {
                "key": "network",
                "name": "Network Reachability",
                "state": "online",
                "detail": f"{host} reachable",
                "status": "ok",
            }
    return {
        "key": "network",
        "name": "Network Reachability",
        "state": "offline",
        "detail": "cannot reach Proton servers — check connection/VPN",
        "status": "error",
    }


def _profile_row(profile):
    name = profile.name or "Unnamed Sync"
    if not profile.enabled:
        state, detail = "paused", "disabled in AutoSync Setup"
        status = "off"
    elif profile.last_sync_status == "ok":
        state = "synced"
        detail = f"last run {profile.last_sync_time or 'recently'}"
        status = "ok"
    elif profile.last_sync_status == "never":
        state = "waiting"
        detail = "has never run yet"
        status = "warn"
    else:
        state = "error"
        detail = f"last run {profile.last_sync_time or '?'} ended with errors"
        status = "error"
    return {
        "key": f"profile-{profile.id}",
        "name": f"Sync Profile: {name}",
        "state": state,
        "detail": f"{profile.local_dir}  ↔  {profile.remote_dir} — {detail}",
        "status": status,
    }


# -------------------------------------------------------------------
# Small utilities
# -------------------------------------------------------------------

def _cli_version(cli):
    try:
        proc = subprocess.run(
            [cli, "--version"], capture_output=True, text=True, timeout=10
        )
        return (proc.stdout or proc.stderr or "").strip()[:60]
    except (subprocess.SubprocessError, OSError):
        return ""


def _http_reachable(url, timeout=6):
    try:
        req = urllib.request.Request(url, method="HEAD")
        urllib.request.urlopen(req, timeout=timeout)
        return True
    except OSError:
        # urlopen raises URLError/HTTPError — both subclass OSError
        return False
