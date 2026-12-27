#!/usr/bin/env python3
"""
Sync Profiles for PDUA — LocalSync Utility
==========================================
A SyncProfile is one "Local directory <-> Proton Drive remote directory" pair
plus all of its behaviour settings (direction, deletion policy, schedule,
filters, conflict strategy).

Profiles are persisted to ~/.config/pdua/sync_profiles.json so they survive
app restarts and are shared by:
  - the GUI (ui/function/config/sync_settings_page.py)
  - the cron wrapper (scripts/unified/localsync-cron-wrapper.sh)
  - the sync engine (ui/function/sync_engine.py)
"""

import json
import os
import tempfile
import uuid
from pathlib import Path

APP_NAME = "pdua"
CONFIG_DIR = Path.home() / ".config" / APP_NAME
PROFILES_FILE = CONFIG_DIR / "sync_profiles.json"

# Sync directions
DIRECTION_BIDIRECTIONAL = "bidirectional"
DIRECTION_UPLOAD_ONLY = "upload"      # local -> remote ("Export")
DIRECTION_DOWNLOAD_ONLY = "download"  # remote -> local ("Import")

# Deletion policies (mirroring the official Proton Drive for Windows behaviour)
DELETE_MIRROR = "mirror"        # deletions propagate both ways (true mirror)
DELETE_SAFE = "safe"            # deletions propagate, but files are moved to a
                                # local trash folder first, never destroyed
DELETE_KEEP_BOTH = "keep_both"  # never propagate deletions

DIRECTIONS = (DIRECTION_BIDIRECTIONAL, DIRECTION_UPLOAD_ONLY, DIRECTION_DOWNLOAD_ONLY)
DELETE_POLICIES = (DELETE_MIRROR, DELETE_SAFE, DELETE_KEEP_BOTH)


class SyncProfile:
    """One configured sync pair."""

    def __init__(self, **kwargs):
        self.id = kwargs.get("id") or uuid.uuid4().hex[:8]
        self.name = kwargs.get("name") or "New Sync"
        self.local_dir = kwargs.get("local_dir", "")
        self.remote_dir = kwargs.get("remote_dir", "")

        # Behaviour
        self.direction = kwargs.get("direction", DIRECTION_BIDIRECTIONAL)
        self.delete_policy = kwargs.get("delete_policy", DELETE_SAFE)

        # Schedule
        self.enabled = kwargs.get("enabled", True)
        self.auto_sync_on_start = kwargs.get("auto_sync_on_start", False)
        self.interval_minutes = kwargs.get("interval_minutes", 0)  # 0 = manual only

        # Live sync — "Proton Drive folder" behaviour: watch the local
        # directory with inotify and push changes within seconds (the
        # localsync-daemon.py systemd user service does the watching).
        self.live_sync = kwargs.get("live_sync", False)

        # Filters
        self.exclude_patterns = kwargs.get("exclude_patterns", [])
        self.include_hidden = kwargs.get("include_hidden", False)
        self.max_file_size_mb = kwargs.get("max_file_size_mb", 0)  # 0 = unlimited

        # Conflict handling
        self.conflict_strategy = kwargs.get(
            "conflict_strategy", "newest_wins"
        )  # or "keep_both"

        # Bookkeeping
        self.last_sync_time = kwargs.get("last_sync_time", "")
        self.last_sync_status = kwargs.get("last_sync_status", "never")

    # ------------- serialisation -------------

    def to_dict(self):
        return {
            "id": self.id,
            "name": self.name,
            "local_dir": self.local_dir,
            "remote_dir": self.remote_dir,
            "direction": self.direction,
            "delete_policy": self.delete_policy,
            "enabled": self.enabled,
            "auto_sync_on_start": self.auto_sync_on_start,
            "interval_minutes": self.interval_minutes,
            "live_sync": bool(self.live_sync),
            "exclude_patterns": list(self.exclude_patterns),
            "include_hidden": bool(self.include_hidden),
            "max_file_size_mb": self.max_file_size_mb,
            "conflict_strategy": self.conflict_strategy,
            "last_sync_time": self.last_sync_time,
            "last_sync_status": self.last_sync_status,
        }

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            return None
        try:
            return cls(**data)
        except TypeError:
            # Unknown keys from a newer version — filter them out
            known = set(cls.__init__.__code__.co_varnames)
            return cls(**{k: v for k, v in data.items() if k in known})


class SyncProfileStore:
    """Loads/saves the list of profiles atomically (same pattern as ConfigManager)."""

    def __init__(self):
        self._profiles = None

    def load(self):
        if self._profiles is not None:
            return self._profiles
        profiles = []
        try:
            if PROFILES_FILE.exists():
                with open(PROFILES_FILE, "r") as f:
                    raw = json.load(f)
                for item in raw:
                    profile = SyncProfile.from_dict(item)
                    if profile:
                        profiles.append(profile)
        except (json.JSONDecodeError, IOError) as e:
            print(f"[SyncProfiles] Error loading {PROFILES_FILE}: {e}")
        self._profiles = profiles
        return profiles

    def save(self, profiles):
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        # Atomic write — write to a temp file, then rename
        fd, tmp_path = tempfile.mkstemp(
            dir=str(CONFIG_DIR), prefix=".sync_profiles_", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w") as f:
                json.dump([p.to_dict() for p in profiles], f, indent=2)
            os.replace(tmp_path, PROFILES_FILE)
            self._profiles = list(profiles)
            return True
        except (IOError, OSError) as e:
            print(f"[SyncProfiles] Error saving: {e}")
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            return False

    def get(self, profile_id):
        for profile in self.load():
            if profile.id == profile_id:
                return profile
        return None
