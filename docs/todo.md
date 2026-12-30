# TODO & Planning

Pending tasks, security items, ideas, and completed history.

---

## Pending

### Wi-Fi reliability (added 2026-12-27) — apply only while on site

**Why:** on 2026-12-27 the Pi was off Wi-Fi 06:01-10:12. It tried to move from the
router's 2.4 GHz signal to 5 GHz, the move failed, and nearly every retry ended in
"Association request to the driver failed" until a router reboot. Email and ntfy
alerts failed to send meanwhile. Root cause is inferred, not proven.

**Do these in person:** a bad network change can cut off all remote access.

- [ ] **Run Ethernet to the Pi** if practical (`eth0` is unused)
- [ ] **Lock Wi-Fi to 2.4 GHz**
  - `sudo nmcli connection modify OnBlackberryHill 802-11-wireless.band bg`
- [ ] **Turn off Wi-Fi power saving**
  - `sudo nmcli connection modify OnBlackberryHill 802-11-wireless.powersave 2`
- [ ] Apply the two settings with `sudo nmcli connection up OnBlackberryHill` (drops the
  connection briefly) or a reboot; check with `iw dev wlan0 link` and `iw dev wlan0 get power_save`
  - Undo: set `802-11-wireless.band ""` and `802-11-wireless.powersave 0`, then reconnect
- [ ] **Wi-Fi watchdog:** if the router is unreachable for 5 minutes, restart Wi-Fi, then
  reload the `brcmfmac` driver if that fails. Rate-limit it and test on site.

### USB SSD install (added 2026-12-30) — on site

USB 3 devices and cables can interfere with 2.4 GHz Wi-Fi, mostly during transfers,
and 2.4 GHz is the band the section above locks to.

- [ ] **Baseline before plugging in the SSD:** `iw dev wlan0 link`,
  `ping -c 300 -i 0.2 <router IP>` (signal, packet loss, ping time),
  `vcgencmd get_throttled`, `vcgencmd measure_temp`
- [ ] **Plug the SSD into a USB 2 port** (black), copy a large file to it and repeat
  the same checks while the copy runs
- [ ] **Only if USB 3 speed is needed:** move it to a blue port and repeat. Use a short,
  well-shielded cable and keep the SSD away from the Pi
- [ ] **Check power and heat:** under-voltage or temperature flags in `get_throttled`
- [ ] If booting from the SSD, try that at home on a spare Pi first if one is available

### Security (High Priority)

- [x] **`pumphouse/certs/privkey.pem`** — excluded from git; `certs/` added to `.gitignore`; deploy hook manages cert updates
- [x] **Remove `nohup.out` from git tracking** — added to `.gitignore`, removed from git index
- [ ] **Upgrade dashboard auth from Basic to Digest (or session-based)**
  - Current: HTTP Basic Auth (`requires_auth` decorator in `monitor/web.py`)
  - Basic over TLS is acceptable (credentials encrypted in transit), but Digest
    would hash credentials client-side before sending, removing dependence on TLS
  - Options: Flask-HTTPAuth Digest (low effort), or session cookie login (better UX, logout support)
  - README security section should be updated once changed
- [ ] **Move email addresses to secrets.conf** — personal Gmail addresses are in `monitor/config.py`
- [ ] **Move Ambient Weather dashboard URL to secrets.conf** — unique dashboard ID in `monitor/config.py`
- [ ] **Scrub git history** after moving secrets — use `git filter-repo` or BFG to remove sensitive data from past commits (without this, secrets remain accessible in git history even after removal)

### High Priority

- [ ] **Rotate Cloudflare KV API token** — token was briefly visible in chat (not in git)
  - Dashboard → My Profile → API Tokens → KV token → Roll
  - Update `~/.config/pumphouse/secrets.conf` → `sudo systemctl restart pumphouse-web`

- [ ] **Cloudflare Cache Rule for HTML pages** (Step 8 of [docs/cloudflare.md](cloudflare.md))
  - Dashboard → onblackberryhill.com → Caching → Cache Rules → Create rule
  - Match: URI path matches `/timelapse/20*`
  - Setting: Cache everything; Edge TTL: Respect origin

- [ ] **Firewall hardening after Cloudflare tunnel is verified** (deferred — 10 hrs from Pi)
  - `sudo ufw allow from 192.168.1.0/24 to any port 6443`
  - `sudo ufw deny 6443` then `sudo ufw enable`
  - Optionally remove router port-forward for 6443
  - **Verify tunnel works end-to-end before doing this**

- [ ] **Email confirmation for remote control actions**
  - Send follow-up email when user clicks Override ON/OFF, Bypass ON/OFF, or Purge buttons
  - Subject: e.g., "✓ Override Turned ON — 1320 gal"

- [ ] **Install Node.js + wrangler on Pi** for CLI worker deploys (optional)
  - See [docs/cloudflare.md](cloudflare.md) — CLI deploy section

### Medium Priority

- [ ] Every 6 hours, determine if float is really calling (turn overflow off temporarily)
- [ ] Automate vacation mode (Ecobee — blocked by web scraping limitations)
- [ ] Log estimated GPH per pump cycle
- [ ] Estimate chlorine use (Dosatron click counting)
- [ ] Matplotlib chart: don't go all the way to zero on Y-axis
- [ ] Stagnation region should restart if water drops >20 gallons (house use)
- [ ] Change color of dots again on fast-fill
- [ ] Put sensor state changes on graph (override on/off, occupied, bypass)
- [ ] Camera link in iOS should open the Amcrest app
- [ ] Investigate gpiozero as alternative to RPi.GPIO (less contention, fewer false readings)
- [x] Roll and compress logs — `rotate_snapshots.py` archives snapshots.csv + events.csv monthly
- [ ] Backup private config (secrets.conf, etc.) to a private GitHub repo
- [ ] Put availability calendar on web dashboard (or more months of reservations)
- [ ] Log all data to a Google Sheet

### Low Priority

- [ ] **Rate-limit the timelapse rating endpoint** — `/timelapse/<date>/rate` is a POST that bypasses Cloudflare caching and hits the Pi directly on every request; a flood of rating POSTs could overwhelm the Pi. Options: Cloudflare rate-limiting rule on that path, or a simple in-process token bucket in Flask.
- [ ] _Add your ideas here_

---

## Completed

### 2026-03-15 — Version current
- [x] Tank level history Chart.js graph restored to dashboard bottom with selectable time ranges
- [x] `?owner` mode: unlocks control buttons, defaults to 120h/income, embeds secret tokens
- [x] Dashboard control buttons: Override ON/OFF, Bypass ON/OFF, Purge (red when active)
- [x] Pressure-LOW ntfy watch toggle button on dashboard (ntfy only, no email)
- [x] Manual override-off flag (`override_manual_off`) prevents auto-on fighting user intent
- [x] Fixed well recovery duplicate alerts — 12-hour mute after alert fires, persisted to state file
- [x] Mobile load fix — flask-compress gzip (474KB → ~10KB), reduced DASHBOARD_MAX_EVENTS 500→200
- [x] Wind forecast widget on dashboard (Open-Meteo, tonight/tomorrow speed/gust/direction)
- [x] National Weather Service link in dashboard header
- [x] Sunset snapshot on dashboard links to `/timelapse?today`
- [x] Timelapse KV fallback: self-heals local ratings.json from Cloudflare KV on cache miss
- [x] Moved snapshots.csv + events.csv to `~/.local/share/pumphouse/` (XDG data dir)
- [x] Monthly CSV rotation with gzip: `rotate_snapshots.py` keeps 60 days live, cron on 1st at 3am
- [x] `/water?hours=N` and `/water?days=N` — pass timespan through to embedded e-paper image

### 2026-02-15 — Version current
- [x] Make a widget for iPhone and desktop (Scriptable iPhone widget + e-paper display)

### 2025-12-26
- [x] GPH tracking integrated into dashboard and email

### 2025-12-21 — Version 2.10.x
- [x] One email per day (morning status)
- [x] Email notification on new reservations
- [x] Remove Repeat and Booking columns from reservations table unless authenticated
- [x] Occupancy tracking and reservation display
- [x] Visual stagnation detection on chart with color-coded dots
- [x] Consolidated stagnation logic to single 6-hour definition
- [x] Log event when backflush detected
- [x] Clarify what "Tank Filling" alert means
- [x] Change email From address
- [x] Shorten email subject lines (gallons first for mobile)

### 2025-12-20 — Version 2.10.0
- [x] Turn on override below a threshold (OVERRIDE_ON_THRESHOLD)
- [x] Fixed duplicate "Well Recovery Detected" alerts
  - Persistent notification state (notification_state.json)
  - State survives service restarts
- [x] Persistent relay state across service restarts (relay_state.json)
- [x] Safety shutoff when tank level cannot be read
  - Override auto-off if internet/PT sensor unavailable
  - Urgent notification on safety shutoff

### 2025-12-14 — Version 2.8.0
- [x] Remote control via email with secret URL tokens
- [x] Camera link in emails
- [x] Vertical table headers to save width
- [x] Auto-sizing first column in tables
- [x] Recent events in emails with filtering
- [x] Configurable max events (500 for ~7 days)
- [x] Gallons in all email subject lines
- [x] Tank threshold alerts show > or < prominently
- [x] Email header matches subject instead of generic alert
- [x] Human-friendly timestamps (Day HH:MM format)

### Security — Completed
- [x] Remove Wyze camera module (was CRITICAL — credentials were non-functional)
- [x] Move DDNS hostname to secrets.conf (PUMPHOUSE_HOST / PUMPHOUSE_PORT)
- [x] Move ntfy.sh topic name to secrets.conf
- [x] Move tank monitoring URL to secrets.conf

---

## Implementation Plans (Historical)

### Automatic Override Shutoff (implemented v2.5.0)

Added `ENABLE_OVERRIDE_SHUTOFF` and `OVERRIDE_SHUTOFF_THRESHOLD` to `monitor/config.py`.
Checks on every tank poll (60 s); uses `gpio` command to avoid Python GPIO conflicts.
Config reloaded on each check — threshold changes take effect without restart.
