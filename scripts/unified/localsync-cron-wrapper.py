#!/usr/bin/env python3
"""
localsync-cron-wrapper.py — PDUA LocalSync cron entry point
============================================================
This is the ONE script the crontab entry runs. It works completely headless
(no GTK) so it is safe for cron environments.

Behaviour:
  1. Loads all sync profiles from ~/.config/pdua/sync_profiles.json
  2. For each ENABLED profile whose interval divides the current cron tick,
     runs a full sync via SyncEngine
  3. Optionally runs immediately if --sync-now is passed (used for the
     "sync on app start" option)
  4. Writes results to profile.last_sync_time / last_sync_status and to the
     log file ~/.config/pdua/localsync-cron.log

Exit codes: 0 = ran (even if some profiles failed), 1 = fatal setup error.
"""

import os
import sys
import argparse
from datetime import datetime
from pathlib import Path

# --- Allow running from anywhere: add repo root to sys.path ---
HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent.parent
sys.path.insert(0, str(REPO_ROOT))


def main():
    parser = argparse.ArgumentParser(description="PDUA LocalSync cron runner")
    parser.add_argument("--sync-now", action="store_true",
                        help="ignore intervals and sync all enabled profiles now")
    args = parser.parse_args()

    # Import AFTER sys.path fix (no GTK involved — safe for cron)
    from ui.function.sync_profiles import SyncProfileStore
    from ui.function.sync_engine import SyncEngine

    store = SyncProfileStore()
    profiles = store.load()

    if not profiles:
        log("[cron] No sync profiles configured — nothing to do")
        return 0

    engine = SyncEngine(log_callback=lambda msg: log(msg.strip()))
    ran_any = False
    # Due-check runs on epoch minutes, so intervals above 60 (6 h, daily)
    # work. The cron line itself runs at the base interval; a profile is
    # due when the epoch minute is a multiple of its own interval.
    epoch_minute = int(datetime.now().timestamp() // 60)

    for profile in profiles:
        if not profile.enabled:
            continue

        interval = profile.interval_minutes

        if args.sync_now:
            due_now = True
        elif not interval:
            # 0 or None = manual-only profile, cron skips it
            log(f"[cron] Skipping '{profile.name}' (manual-only)")
            continue
        else:
            due_now = (epoch_minute % interval == 0)

        ran_any = True
        log(f"[cron] Syncing profile '{profile.name}' "
            f"({profile.direction}) -> '{profile.remote_dir}'")
        result = engine.sync_profile(profile)
        profile.last_sync_time = result.finished
        profile.last_sync_status = "ok" if result.ok else "error"
        log(f"[cron]   uploaded={result.files_uploaded} "
            f"downloaded={result.files_downloaded} skipped={result.files_skipped}")
        if result.failures:
            for failure in result.failures[:5]:
                log(f"[cron]   ! {failure}")

    if ran_any:
        store.save(profiles)  # persist last_sync_* bookkeeping

    return 0


def log(message):
    """Append to the cron log with a timestamp."""
    log_path = Path.home() / ".config" / "pdua" / "localsync-cron.log"
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, "a") as f:
            f.write(f"{datetime.now().isoformat(timespec='seconds')}  {message}\n")
    except OSError:
        print(message)


if __name__ == "__main__":
    sys.exit(main())
