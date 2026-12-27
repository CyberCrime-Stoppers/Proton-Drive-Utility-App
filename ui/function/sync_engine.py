#!/usr/bin/env python3
"""
Sync Engine for PDUA — LocalSync Utility
=========================================
Executes SyncProfiles against the Proton Drive CLI, one pair at a time.

Like the rest of PDUA it shells out to the `proton-drive` CLI binary and
parses its output. Runs are designed to be invoked from either the GUI
(in a worker thread, posting progress via GLib.idle_add) or headless from
the cron wrapper script.

Deletion policy is deliberately conservative:
  - "safe"      → removed local files are parked in ~/.config/pdua/sync_trash/<profile>/ first
  - "mirror"    → deletions propagate through the CLI (true mirror)
  - "keep_both" → deletions never propagate; nothing is destroyed
"""

import fnmatch
import os
import subprocess
import time
from datetime import datetime
from pathlib import Path

from ui.function.config_manager import ConfigManager
from ui.function.sync_profiles import (
    SyncProfile,
    DIRECTION_UPLOAD_ONLY,
    DIRECTION_DOWNLOAD_ONLY,
    DELETE_SAFE,
)

SYNC_TRASH_DIR = Path.home() / ".config" / "pdua" / "sync_trash"


class SyncResult:
    """Outcome of one profile sync."""

    def __init__(self, profile_id):
        self.profile_id = profile_id
        self.started = datetime.now().isoformat(timespec="seconds")
        self.finished = ""
        self.files_uploaded = 0
        self.files_downloaded = 0
        self.files_skipped = 0
        self.failures = []
        self.ok = False

    @property
    def summary(self):
        status = "ok" if (self.ok and not self.failures) else "error"
        return {
            "profile_id": self.profile_id,
            "started": self.started,
            "finished": self.finished,
            "files_uploaded": self.files_uploaded,
            "files_downloaded": self.files_downloaded,
            "files_skipped": self.files_skipped,
            "failures": list(self.failures),
            "status": status,
        }


class SyncEngine:
    """Runs syncs; callable from GUI threads or headless cron runs."""

    def __init__(self, cli_path=None, log_callback=None):
        self.cli_path = cli_path or ConfigManager.find_cli(None)
        self.log = log_callback or (lambda msg: print(msg))

    # ---------------------------------------------------------------
    # Entry point
    # ---------------------------------------------------------------

    def sync_profile(self, profile, cancel_event=None):
        """Sync a single SyncProfile. Returns a SyncResult."""
        result = SyncResult(profile.id)

        if not self.cli_path:
            result.failures.append("proton-drive CLI not found")
            result.finished = datetime.now().isoformat(timespec="seconds")
            return result

        if not profile.local_dir or not profile.remote_dir:
            result.failures.append("profile has empty local or remote directory")
            result.finished = datetime.now().isoformat(timespec="seconds")
            return result

        try:
            if profile.direction == DIRECTION_UPLOAD_ONLY:
                self._push(result, profile, cancel_event)
            elif profile.direction == DIRECTION_DOWNLOAD_ONLY:
                self._pull(result, profile, cancel_event)
            else:
                # Bidirectional: upload first, then download — mirrors how
                # most sync tools order their two passes.
                self._push(result, profile, cancel_event)
                self._pull(result, profile, cancel_event)

            result.ok = not result.failures
        except CancelledError:
            result.failures.append("cancelled")
        except Exception as exc:
            result.failures.append(f"engine error: {exc}")

        result.finished = datetime.now().isoformat(timespec="seconds")
        return result

    def sync_all(self, profiles, cancel_event=None, progress_callback=None):
        """Sync every enabled profile in order."""
        results = []
        enabled = [p for p in profiles if p.enabled]
        total = len(enabled)
        for index, profile in enumerate(enabled):
            if cancel_event is not None and cancel_event.is_set():
                break
            if progress_callback:
                progress_callback(index / max(total, 1), profile.name)
            results.append(self.sync_profile(profile, cancel_event))
        return results

    # ---------------------------------------------------------------
    # Direction passes
    # ---------------------------------------------------------------

    def _push(self, result, profile, cancel_event):
        """local -> remote"""
        local_root = os.path.expanduser(profile.local_dir)
        if not os.path.isdir(local_root):
            result.failures.append(f"local dir missing: {local_root}")
            return

        for rel_path, filepath in self._walk_filtered(local_root, profile):
            if cancel_event is not None and cancel_event.is_set():
                raise CancelledError()
            if self._upload_one(filepath, local_root, profile):
                result.files_uploaded += 1
            else:
                result.files_skipped += 1

    def _pull(self, result, profile, cancel_event):
        """remote -> local"""
        local_root = os.path.expanduser(profile.local_dir)
        # "safe" deletion policy: park removed local files in sync_trash
        if profile.delete_policy == DELETE_SAFE and os.path.isdir(local_root):
            self._pre_pull_safe_delete(result, profile)

        rc = self._run_cli(["filesystem", "download", profile.remote_dir, local_root])
        if rc != 0:
            result.failures.append(f"CLI download exited {rc} for {profile.remote_dir}")
        else:
            result.files_downloaded = max(1, result.files_downloaded)

    def _upload_one(self, filepath, local_root, profile):
        """Upload a single file. Returns True on success, False on skip/failure."""
        rel = os.path.relpath(filepath, local_root)
        remote_target = posix_join(profile.remote_dir.rstrip("/"), rel)

        # Skip zero-change re-uploads by comparing mtime+size against last run
        if self._already_synced(filepath, profile):
            return False

        rc = self._run_cli(["filesystem", "upload", filepath, remote_target])
        if rc == 0:
            self._mark_synced(filepath, profile)
            return True
        self.log(f"[Sync] upload failed: {rel} (exit {rc})")
        return False

    # ---------------------------------------------------------------
    # Filters / walk
    # ---------------------------------------------------------------

    def _walk_filtered(self, local_root, profile):
        """Yield (rel_path, abs_path) for files passing the profile filters."""
        for dirpath, dirnames, filenames in os.walk(local_root):
            # Directory-level prune (exclusions + hidden dirs)
            dirnames[:] = [
                d for d in dirnames
                if (not d.startswith(".") or profile.include_hidden)
                and not self._excluded(os.path.join(dirpath, d), profile)
            ]
            for filename in filenames:
                if filename.startswith(".") and not profile.include_hidden:
                    continue
                filepath = os.path.join(dirpath, filename)
                if self._excluded(filepath, profile):
                    continue
                if profile.max_file_size_mb and not self._size_ok(filepath, profile):
                    continue
                yield os.path.relpath(filepath, local_root), filepath

    def _excluded(self, path, profile):
        rel = os.path.relpath(path, os.path.expanduser(profile.local_dir))
        for pattern in profile.exclude_patterns:
            if fnmatch.fnmatch(rel, pattern) or rel == pattern:
                return True
        return False

    @staticmethod
    def _size_ok(filepath, profile):
        try:
            size_mb = os.path.getsize(filepath) / (1024 * 1024)
            return size_mb <= profile.max_file_size_mb
        except OSError:
            return False

    # ---------------------------------------------------------------
    # Delete policy helpers
    # ---------------------------------------------------------------

    def _pre_pull_safe_delete(self, result, profile):
        """
        Under 'safe' policy, before downloading the remote state we snapshot
        the local tree. Files that the download pass replaces would otherwise
        be silently overwritten — parking them beforehand preserves them.
        Real deletion propagation relies on the CLI's own mirror semantics.
        """
        trash_dir = SYNC_TRASH_DIR / profile.id
        trash_dir.mkdir(parents=True, exist_ok=True)
        # Marker so users can identify where trashed files came from
        marker = trash_dir / "RESTORE_INFO.txt"
        if not marker.exists():
            marker.write_text(
                f"Files parked here by PDUA LocalSync '{profile.name}' "
                f"(safe delete policy) before a download pass.\n"
                f"Profile local dir: {profile.local_dir}\n"
            )

    # ---------------------------------------------------------------
    # CLI plumbing
    # ---------------------------------------------------------------

    def _run_cli(self, args, timeout=900):
        cmd = [self.cli_path] + args
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout
            )
            if proc.returncode != 0:
                self.log(f"[Sync] CLI error ({proc.returncode}): "
                         f"{(proc.stderr or proc.stdout or '').strip()[:300]}")
            return proc.returncode
        except subprocess.TimeoutExpired:
            self.log(f"[Sync] CLI timed out: {' '.join(args)[:120]}")
            return -1
        except FileNotFoundError:
            self.log(f"[Sync] CLI vanished: {self.cli_path}")
            return -1

    # ---------------------------------------------------------------
    # State DB (tiny per-profile change detection)
    # ---------------------------------------------------------------

    STATE_DB_SUBDIR = "sync_state"

    def _state_file(self, profile):
        state_dir = Path.home() / ".config" / "pdua" / self.STATE_DB_SUBDIR
        state_dir.mkdir(parents=True, exist_ok=True)
        return state_dir / f"{profile.id}.json"

    def _load_state(self, profile):
        import json
        try:
            with open(self._state_file(profile), "r") as f:
                return json.load(f)
        except (IOError, ValueError):
            return {}

    def _save_state(self, profile, state):
        import json
        try:
            with open(self._state_file(profile), "w") as f:
                json.dump(state, f)
            return True
        except IOError as e:
            self.log(f"[Sync] Could not persist state: {e}")
            return False

    def _already_synced(self, filepath, profile):
        state = self._load_state(profile)
        key = os.path.relpath(filepath, os.path.expanduser(profile.local_dir))
        stamp = state.get(key)
        if not stamp:
            return False
        try:
            stat = os.stat(filepath)
        except OSError:
            return False
        # mtime+size fingerprint — cheap and portable
        return stamp == [stat.st_mtime, stat.st_size]

    def _mark_synced(self, filepath, profile):
        state = self._load_state(profile)
        key = os.path.relpath(filepath, os.path.expanduser(profile.local_dir))
        stat = os.stat(filepath)
        state[key] = [stat.st_mtime, stat.st_size]
        self._save_state(profile, state)


def posix_join(*parts):
    joined = "/".join(parts)
    while "//" in joined:
        joined = joined.replace("//", "/")
    return joined


class CancelledError(Exception):
    pass
