# Backup, Recovery, Retention & Clean Initialization

## Clean Database Initialization
Set `SOLARGUARD_DB` to a new file path and start `python -m backend.server`. SQLite schema migrations v1 → v5 run automatically and atomically (`PRAGMA user_version = 5`, `WAL`, `foreign_keys=ON`, `busy_timeout=5000`).

## Online Backup (Safe While Running)
```powershell
python -c "import sqlite3; from backend.database import backup_database; c=sqlite3.connect('solarguard.sqlite3'); print(backup_database(c, 'backups/solarguard-bak.sqlite3')); c.close()"
```
Also back up the `SOLARGUARD_EVIDENCE_DIR` directory together with the SQLite file so `evidence_items` rows and persisted image bytes remain consistent.

## Restore
1. Stop the backend (`STOP_WINDOWS.bat`).
2. Replace `solarguard.sqlite3` (and remove stale `-wal`/`-shm` sidecars) with the verified backup copy.
3. Restore matching `evidence_store/` directory.
4. Start the backend and check `GET /api/v1/health` (`schema_version: 5`).

## Retention (Dry-Run Default)
```powershell
python -c "import sqlite3; from backend.database import prune_events; c=sqlite3.connect('solarguard.sqlite3'); print(prune_events(c, max_age_days=30, origins=('simulated',), dry_run=True)); c.close()"
```
Pass `dry_run=False` only after reviewing the matched row count. Never prune `device` audit records without an explicit archival backup.
