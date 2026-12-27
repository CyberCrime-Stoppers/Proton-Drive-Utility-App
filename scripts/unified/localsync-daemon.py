#!/usr/bin/env python3
"""
localsync-daemon.py — PDUA live-sync watcher (systemd user service)
====================================================================
Gives Linux the thing the Windows Proton Drive folder has: pick a local
directory, leave it alone, and every change lands in Proton Drive within
seconds. Unlike the cron wrapper (which wakes up on a */N minute tick),
this process watches the local directories with inotify and fires a sync
as soon as the tree goes quiet.

How it works
------------
  1. Loads ~/.config/pdua/sync_profiles.json
  2. Selects profiles where  enabled  and  live_sync  are both true
  3. For each, it adds recursive inotify watches on the local directory
     (new sub-directories get watched as they appear)
  4. On any write/create/delete/move event, the profile's pending timer is
     reset (debounce, default 5 s of quiet)
  5. When the timer expires the profile is synced through SyncEngine
     (the same engine the GUI and the cron wrapper use)
  6. Every POLL_SECONDS the profile list is re-read, so flipping the
     "Live sync" switch in the GUI takes effect without a restart

Pure stdlib: inotify is reached through ctypes/libc, no pip packages.

Run manually:   python3 scripts/unified/localsync-daemon.py
Installed as:   pdua-localsync.service  (systemd --user)

Exit codes: 0 = clean stop (SIGTERM), 1 = fatal setup error.
"""

import argparse
import ctypes
import ctypes.util
import os
import select
import signal
import struct
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent.parent
sys.path.insert(0, str(REPO_ROOT))

LOG_PATH = Path.home() / ".config" / "pdua" / "localsync-daemon.log"

# ---------------------------------------------------------------------------
# inotify constants (linux/inotify.h)
# ---------------------------------------------------------------------------

IN_MODIFY        = 0x00000002
IN_ATTRIB        = 0x00000004
IN_CLOSE_WRITE   = 0x00000008
IN_MOVED_FROM    = 0x00000040
IN_MOVED_TO      = 0x00000080
IN_CREATE        = 0x00000100
IN_DELETE        = 0x00000200
IN_DELETE_SELF   = 0x00000400
IN_MOVE_SELF     = 0x00000800
IN_Q_OVERFLOW    = 0x00004000
IN_IGNORED       = 0x00008000
IN_ISDIR         = 0x40000000

WATCH_MASK = (IN_CREATE | IN_CLOSE_WRITE | IN_DELETE | IN_MOVED_TO |
              IN_MOVED_FROM | IN_ATTRIB | IN_MODIFY)

IN_NONBLOCK = 0o4000
IN_CLOEXEC = 0o2000000

_EVENT_HEADER = struct.Struct("iIII")   # wd, mask, cookie, len

_HEADER_SIZE = _EVENT_HEADER.size


def log(message):
    """Append to the daemon log with a timestamp (falls back to stdout)."""
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%S')}  {message}"
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG_PATH, "a") as f:
            f.write(line + "\n")
    except OSError:
        print(line, flush=True)


# ---------------------------------------------------------------------------
# inotify wrapper
# ---------------------------------------------------------------------------

class Inotify:
    """Minimal recursive inotify watcher built on libc via ctypes."""

    def __init__(self):
        libc_name = ctypes.util.find_library("c") or "libc.so.6"
        self._libc = ctypes.CDLL(libc_name, use_errno=True)
        self._fd = self._libc.inotify_init1(IN_NONBLOCK | IN_CLOEXEC)
        if self._fd < 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err))

        # wd -> absolute directory path
        self._wd_to_path = {}
        # absolute directory path -> wd
        self._path_to_wd = {}

    # -- watch management --------------------------------------------------

    def add_tree(self, root):
        """Add watches for root and every directory beneath it."""
        added = 0
        for dirpath, dirnames, _files in os.walk(root):
            # Skip hidden dirs (parity with the engine's default filter)
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            if self.add_dir(dirpath):
                added += 1
        return added

    def add_dir(self, path):
        if path in self._path_to_wd:
            return False
        wd = self._libc.inotify_add_watch(
            self._fd, path.encode("utf-8", "surrogateescape"), WATCH_MASK
        )
        if wd < 0:
            # Directory may have vanished or be unreadable — not fatal.
            return False
        self._wd_to_path[wd] = path
        self._path_to_wd[path] = wd
        return True

    def remove_dir(self, path):
        wd = self._path_to_wd.pop(path, None)
        if wd is None:
            return
        self._wd_to_path.pop(wd, None)
        try:
            self._libc.inotify_rm_watch(self._fd, wd)
        except Exception:
            pass

    def forget(self, wd):
        path = self._wd_to_path.pop(wd, None)
        if path:
            self._path_to_wd.pop(path, None)
        return path

    def path_of(self, wd):
        return self._wd_to_path.get(wd)

    # -- event reading -----------------------------------------------------

    def fileno(self):
        return self._fd

    def read_events(self):
        """Read all queued events -> list of (wd, mask, name). Non-blocking."""
        events = []
        while True:
            try:
                buf = os.read(self._fd, 65536)
            except BlockingIOError:
                break
            except OSError:
                break
            if not buf:
                break
            offset = 0
            while offset + _HEADER_SIZE <= len(buf):
                wd, mask, _cookie, length = _EVENT_HEADER.unpack_from(buf, offset)
                offset += _HEADER_SIZE
                name_bytes = buf[offset:offset + length].split(b"\0", 1)[0]
                offset += length
                name = name_bytes.decode("utf-8", "surrogateescape")
                events.append((wd, mask, name))
        return events

    def close(self):
        try:
            os.close(self._fd)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# One watched profile
# ---------------------------------------------------------------------------

class WatchedProfile:
    """Owns the inotify watches for one SyncProfile plus its debounce timer."""

    def __init__(self, profile, debounce_seconds):
        self.profile = profile
        self.debounce_seconds = debounce_seconds
        self.local_root = os.path.expanduser(profile.local_dir)
        self.due_at = None            # monotonic timestamp, None = idle
        self.wds = {}                 # wd -> path (for removal on drop)

    def start(self, watcher):
        count = watcher.add_tree(self.local_root)
        if count == 0:
            log(f"[watch] no watchable directories at {self.local_root}")
        # Remember which directories we own so stop() can release them.
        for path, wd in list(watcher._path_to_wd.items()):
            if path == self.local_root or path.startswith(self.local_root + "/"):
                self.wds[wd] = path
        return count

    def stop(self, watcher):
        for path in list(self.wds.values()):
            watcher.remove_dir(path)
        self.wds.clear()

    def touch(self):
        """Mark the profile dirty; debounce timer restarts."""
        self.due_at = time.monotonic() + self.debounce_seconds

    @property
    def ready(self):
        return self.due_at is not None and time.monotonic() >= self.due_at


# ---------------------------------------------------------------------------
# Daemon
# ---------------------------------------------------------------------------

class LiveSyncDaemon:

    DEBOUNCE_SECONDS = 5
    POLL_SECONDS = 15          # how often to re-read the profile list
    TICK_SECONDS = 1

    def __init__(self):
        self._stop = threading.Event()
        self._watcher = Inotify()
        # profile id -> WatchedProfile
        self._watched = {}
        # (wd, path) -> profile id   (a profile can watch the same tree)
        self._wd_owner = {}

    # -- lifecycle ---------------------------------------------------------

    def stop(self, *_args):
        self._stop.set()

    def run(self):
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)

        from ui.function.sync_profiles import SyncProfileStore
        from ui.function.sync_engine import SyncEngine

        store = SyncProfileStore()
        engine = SyncEngine(log_callback=lambda m: log(m.strip()))

        log("[daemon] started")
        last_poll = 0.0

        while not self._stop.is_set():
            now = time.monotonic()

            # --- re-read profiles now and then --------------------------
            if now - last_poll >= self.POLL_SECONDS:
                self._reconcile(store.load())
                last_poll = now

            # --- wait for inotify events (or 1 s timeout) --------------
            try:
                readable, _, _ = select.select(
                    [self._watcher.fileno()], [], [], self.TICK_SECONDS
                )
            except (OSError, ValueError):
                readable = []

            if readable:
                self._consume_events()

            # --- fire due profiles -------------------------------------
            for profile_id, wp in list(self._watched.items()):
                if wp.ready:
                    wp.due_at = None
                    self._sync_one(engine, wp)

        # --- shutdown ---------------------------------------------------
        for wp in self._watched.values():
            wp.stop(self._watcher)
        self._watched.clear()
        self._watcher.close()
        log("[daemon] stopped")
        return 0

    # -- profile bookkeeping ----------------------------------------------

    def _reconcile(self, profiles):
        """Add/remove watches to match the profile list."""
        wanted = {
            p.id: p for p in profiles
            if p.enabled and getattr(p, "live_sync", False)
        }

        # drop profiles that are gone / disabled / no longer live
        for profile_id in list(self._watched):
            if profile_id not in wanted:
                self._watched[profile_id].stop(self._watcher)
                self._wd_owner = {
                    k: v for k, v in self._wd_owner.items()
                    if v != profile_id
                }
                del self._watched[profile_id]
                log(f"[daemon] stopped watching profile {profile_id}")

        # add new ones
        for profile_id, profile in wanted.items():
            if profile_id in self._watched:
                continue
            wp = WatchedProfile(profile, self.DEBOUNCE_SECONDS)
            if not os.path.isdir(wp.local_root):
                log(f"[daemon] local dir missing: {wp.local_root}")
                continue
            count = wp.start(self._watcher)
            self._watched[profile_id] = wp
            for wd, path in list(self._watcher._path_to_wd.items()):
                if path == wp.local_root or path.startswith(wp.local_root + "/"):
                    self._wd_owner.setdefault((wd, path), profile_id)
            log(f"[daemon] watching '{profile.name}' "
                f"({wp.local_root}) — {count} dirs")

    # -- event handling ---------------------------------------------------

    def _consume_events(self):
        for wd, mask, name in self._watcher.read_events():
            base = self._watcher.path_of(wd)
            if base is None:
                continue
            full = os.path.join(base, name) if name else base

            # newly created directory: begin watching it
            if mask & IN_ISDIR and mask & (IN_CREATE | IN_MOVED_TO):
                self._watcher.add_dir(full)
                self._watch_subtree(full)

            # directory removed: drop its watch bookkeeping
            if mask & (IN_IGNORED | IN_DELETE_SELF) or (
                    mask & IN_DELETE and mask & IN_ISDIR):
                self._watcher.forget(wd)

            # which profile(s) own this path?
            for profile_id, wp in self._watched.items():
                if full == wp.local_root or full.startswith(wp.local_root + "/"):
                    wp.touch()

    def _watch_subtree(self, top):
        """After a new directory appears, wait a moment then add its children."""
        time.sleep(0.15)
        for dirpath, dirnames, _files in os.walk(top):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            self._watcher.add_dir(dirpath)

    # -- the sync itself --------------------------------------------------

    def _sync_one(self, engine, wp):
        profile = wp.profile
        log(f"[daemon] syncing '{profile.name}' "
            f"({profile.direction}) -> {profile.remote_dir}")
        try:
            result = engine.sync_profile(profile)
        except Exception as exc:            # never let one failure kill the daemon
            log(f"[daemon] sync error for '{profile.name}': {exc}")
            return
        log(f"[daemon]   uploaded={result.files_uploaded} "
            f"downloaded={result.files_downloaded} "
            f"skipped={result.files_skipped}")
        for failure in list(result.failures)[:5]:
            log(f"[daemon]   ! {failure}")


def main():
    parser = argparse.ArgumentParser(description="PDUA live-sync daemon")
    parser.add_argument("--debounce", type=int, default=5,
                        help="seconds of quiet before syncing (default 5)")
    args = parser.parse_args()

    daemon = LiveSyncDaemon()
    daemon.DEBOUNCE_SECONDS = max(1, args.debounce)
    try:
        return daemon.run()
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
