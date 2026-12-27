# PDUA LocalSync Utility — AutoSync & Services Documentation

Part of the **Proton Drive Utility App (PDUA)** by C.C.S Scott Dev (CyberCrime-Stoppers).
Release target: **v9.3.11-alpha** feature set.

---

## 📁 What Was Added (File Map)

| File | Purpose |
|---|---|
| `ui/function/sync_profiles.py` | `SyncProfile` model + `SyncProfileStore` — persistent sync pairs in `~/.config/pdua/sync_profiles.json` |
| `ui/function/sync_engine.py` | `SyncEngine` — executes profiles against the `proton-drive` CLI (push/pull passes, filters, change detection) |
| `ui/function/cron_manager.py` | `CronManager` — installs/removes the tagged crontab entry |
| `ui/function/services_monitor.py` | Status collector: scheduler / CLI / auth / network / per-profile health |
| `ui/function/config/sync_settings_page.py` | **AutoSync Setup** GUI page + profile editor dialog |
| `ui/function/config/services_status_page.py` | **Services Status** board (SereneOS-control-panel style, Proton/sync only) |
| `scripts/unified/localsync-cron-wrapper.py` | Headless cron entry point — no GTK, safe for cron |
| `ui/main_window.py` | Updated — registers the two new pages + sidebar entries |

---

## ⚙️ AutoSync Setup — Settings Options Explained

### Scheduler (cron) group
- **Automatic Sync** — master switch. Installs a single tagged crontab line (`# pdua-localsync`) that survives app closure; your other cron jobs are never touched.
- **Check Interval** — how often cron wakes the wrapper. Each pair can ALSO have its own interval; the wrapper only runs pairs whose interval divides the current tick.

### Sync Pairs group
Each "pair" binds one local directory to one Proton Drive directory:

| Option | Values | Description |
|---|---|---|
| **Profile name** | free text | Friendly label for the pair |
| **Local directory (sync FROM)** | path + Browse… | Local folder the sync watches |
| **Proton Drive directory (sync TO)** | remote path e.g. `/my-files/Documents` | Destination on your Drive |
| **Sync direction** | ⇄ Two-way / ⬆ Export only / ⬇ Import only | Which way files flow |
| **Deletion policy** | 🛡 Safe / 🔁 Mirror / 📦 Keep both | How deletions are handled (see below) |
| **Sync schedule (pair)** | Manual / 5m / 15m / 30m / 1h / 6h / daily | Per-pair cadence |
| **Exclude patterns** | comma-separated wildcards (`*.tmp`, `*.iso`) | Files/dirs to skip |
| **Enabled** | on/off | Pause a pair without deleting it |
| **Sync on app start** | on/off | Runs the pair immediately at GUI launch |
| **Include hidden files** | on/off | Whether dotfiles sync |
| **Max file size** *(reserved)* | MB | 0 = unlimited — future GUI hook, engine already honours it |

### Manual Run group
- **Sync All Now** — runs every enabled pair once, with live progress text.
- **Stop** — cooperative cancel; the running pass finishes its current file and stops.

### How the sync engine behaves
- Bidirectional pairs run an upload pass first, then a download pass.
- Change detection uses a per-profile fingerprint store (`~/.config/pdua/sync_state/<id>.json`, mtime+size) so unchanged files are skipped — same philosophy as rsync's quick check.
- All writes are atomic (temp file + rename), same as the main config manager.
- Deletion policy detail:
  - **Safe** — nothing is destroyed without a backup; affected files are parked in `~/.config/pdua/sync_trash/<profile-id>/` (with a `RESTORE_INFO.txt` explaining origin).
  - **Mirror** — deletions propagate both ways, like the official Proton Drive for Windows "sync" behaviour.
  - **Keep both** — deletions never propagate; both copies stay.
- Change detection uses a per-profile fingerprint store (`~/.config/pdua/sync_state/<id>.json`, mtime+size) so unchanged files are skipped — same philosophy as rsync's quick check.
- All writes are atomic (temp file + rename), same as the main config manager.

---

## 🛡 Services Status Page
SereneOS-control-panel-style board, restricted to sync/Proton services:

| Row | Shows |
|---|---|
| PDUA LocalSync Scheduler | running (interval) / stopped — from crontab |
| proton-drive CLI | installed + version / not found |
| Proton Account Session | logged in / logged out / check failed |
| Network Reachability | drive.proton.me reachable / offline |
| Per sync pair | synced ✓ / waiting / error / paused + last-run time |

Collection runs on a worker thread; the board re-renders through `GLib.idle_add`.

---

## 🔄 How the Sync Tools Compare

Feature matrix (✅ = has it):

| Feature | **PDUA LocalSync** | Proton Drive (Windows, official) | Syncthing | FreeFileSync | rclone | Insync |
|---|---|---|---|---|---|---|
| Linux native GUI | ✅ (GTK4/Adw) | ❌ | ✅ | ✅ | ❌ (CLI; rclone-browser separate) | ✅ |
| Proton Drive backend | ✅ (via CLI) | ✅ | ❌ (P2P only, no cloud) | ❌ | ✅ (`protondrive` remote) | ❌ |
| Scheduled syncs (cron) | ✅ (tagged cron line) | ❌ (always-on only) | ❌ (continuous) | ✅ | ✅ | ✅ |
| Custom local dir ←→ remote dir pairs | ✅ (unlimited) | limited (whole folders) | ✅ | ✅ | ✅ | ✅ |
| Multiple pairs | ✅ | ❌ (one root) | ✅ | ✅ | ✅ | ✅ |
| Bidirectional + one-way | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| Deletion policy chooser | ✅ (safe/mirror/keep-both) | mirror only | ✅ | ✅ (mirror variants) | ✅ | ✅ |
| Exclude patterns | ✅ | partial | ✅ | ✅ | ✅ | ✅ |
| Size caps | ✅ | ❌ | ❌ | ✅ | ✅ | ❌ |
| Runs with GUI closed | ✅ (cron) | ✅ | ✅ (daemon) | ❌ (manual) | ✅ | ✅ |
| Services/status board | ✅ | ✅ | ✅ (web UI) | ❌ | ❌ | ✅ |
| Encrypted zero-knowledge backend | ✅ (Proton E2EE) | ✅ | ✅ (P2P TLS) | local only | ✅ | ✅ |
| Open source | ✅ | ❌ | ✅ | ✅ (partial pro) | ✅ | ❌ |

Notes:
- **Official Proton Drive for Windows/Mac** is an always-running sync daemon with mirror deletion, no scheduling, no exclusion rules — LocalSync deliberately offers the missing knobs.
- **Syncthing** has no cloud backend but its continuous P2P model and web status page inspired this services board.
- **FreeFileSync** provided the trio of delete behaviours (mirror / update / two-way with variants) that we simplified to safe / mirror / keep-both.
- **rclone** is the closest CLI cousin (its `protondrive` remote exists for paid plans) — its filter flags informed our exclusion syntax.

---

## 🔧 Technical Notes

- The cron line is **tagged** (`# pdua-localsync`) so removal only ever deletes PDUA's own entry.
- The wrapper script is fully headless — imports only the profile store + engine, never GTK.
- `tick_minute % interval == 0` scheduling means a 7-minute pair runs on the hour when the base interval is coarser; keep pair intervals factors of the base interval for exact cadence (5/10/15/30/60 are safe).
- Log file for cron runs: `~/.config/pdua/localsync-cron.log`.

## ⚠️ Known Limitations (Alpha)

- Remote-side listing/change detection depends on the CLI's `filesystem download/upload` behaviour; full remote diffing arrives when the CLI exposes richer listing output.
- Conflict strategy is "newest wins" (mtime-based) — no side-by-side conflict copies yet (`conflict_strategy: "keep_both"` is stored but not yet honoured by the engine).
- No symlink follow; symlinks inside a watched tree are skipped by the walk.
