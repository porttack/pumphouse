# Cron Jobs

Scheduled tasks that run on the Pumphouse Pi. These are **not** managed by
Terraform — they are installed manually via `crontab -e`. The scripts
themselves live in the project root (or `ecobee/`) and are called by path.

See [`crontab.example`](crontab.example) for the complete set of entries.

---

## Installing

```bash
# Review the entries first:
cat terraform/cron/crontab.example

# Install (replaces entire crontab — merge carefully if you have others):
crontab terraform/cron/crontab.example

# Or append to existing crontab:
(crontab -l; cat terraform/cron/crontab.example) | crontab -

# Verify:
crontab -l
```

---

## Jobs

| Schedule | Script | Purpose |
|----------|--------|---------|
| 5, 12, 16, 20, 23h | `bin/update_reservations.sh` | Scrape TrackHS reservations; notify on changes |
| Every 5 min | `system_health_monitor.sh` | Log CPU temp, throttle flags, disk, memory |
| 5:30 AM, 9 PM | `ecobee/fetch_ecobee_temp_cron.sh` | Fetch thermostat readings |
| 2 AM | `log_daily_gph.py` | Calculate and log daily well GPH |
| Every 8 min | `warm_cache.sh` | Warm dashboard image caches |
| 1st of month, 3 AM | `rotate_snapshots.py` | Archive rows >60 days old to monthly `.csv.gz` |
| Every 4 h | `build_daily.py --include-today` | Rebuild `daily.csv` |
| 4 AM | `build_pumpoff.py` | Build `pumpoff.csv` outage periods |
| 3:30 AM; Sun 4:30 AM | `bin/restic_backup.py`; `restic prune` | Nightly backup to R2; weekly prune |

## Keeping this in sync

Run `bin/check_config_drift.py` to compare the live crontab and the installed
systemd units against this repo. It exits non-zero and prints a diff if they
have diverged.
