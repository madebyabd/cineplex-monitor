# 🎟️ Cineplex Monitor

An automated **Star Cineplex Bangladesh** ticket availability monitor and multi-profile auto-booking assistant built with Python, Playwright/Patchright, and BeautifulSoup. It watches a target movie page for ticket drops, sends zero-spam Telegram alerts (plus an optional phone-alarm webhook), tracks outage/recovery state, and automatically launches an interactive checkout flow to lock your preferred seats and DM you the **Bangla QR** payment code.

---

## ✨ Features

* **Real-Browser DOM Monitoring (`movie_monitor.py`)**
  * Uses headless Chromium via Playwright with `image`, `media`, `font`, and `stylesheet` requests blocked at the `BrowserContext` level to save bandwidth while keeping JavaScript and API hydration intact.
  * Distinguishes **hard booking triggers** (clickable showtime buttons, live branch containers, `"No shows at Star Cineplex..."`, live `#showtimes` CTA link, `"Now Showing"` badge) from **soft status updates** (`👀 [STATUS UPDATE]` notifications when page copy changes without showtimes yet).
  * Detects Cloudflare/WAF challenges (`403`, `429`, `503`, or challenge page titles) before and after JS execution, rotating the `BrowserContext` after cooldown.
* **Adaptive Cadence & Proxy Support**
  * Polls every `25–35s` in normal mode and automatically switches to cautious mode (`35–55s` intervals with `60–90s` breaks every `40–60` checks) after hitting a rate limit.
  * Supports comma-separated proxy pools via `PROXY_SERVER` (picks one per run) with optional `PROXY_USERNAME` / `PROXY_PASSWORD`.
* **Zero-Spam Stateful Alerts (`state.json`)**
  * **Ticket Live:** Fires 10 rapid Telegram alerts + optional `ALARM_WEBHOOK_URL` GET webhook (e.g., MacroDroid / IFTTT).
  * **Outage & Recovery:** Classifies errors (proxy, timeout, HTTP, network, browser), alerts once on `up → down`, suppresses duplicates while down, and sends a `✅ [SITE BACK ONLINE]` message with downtime duration on recovery.
  * **Daily Summary:** Sends a single `📋 [DAILY UPDATE]` per day at or after `DAILY_SUMMARY_HOUR` (UTC+6, default `23`).
* **Sequential Auto-Booking & Bangla QR Capture (`booking.py`)**
  * Automatically spawned as a subprocess when tickets go live (`AUTO_BOOKING=true`), or runnable standalone.
  * Pre-scans showtime availability via intercepted API responses (`api.kichole.com`) in your exact **Date → Hall → Showtime** priority order, falling back to DOM selection if needed.
  * Supports sequential multi-profile booking (e.g., 1 seat for yourself, then 4 contiguous seats for friends) in the same browser session.
  * Evaluates seats across priority tiers while respecting per-hall middle-section column ranges (`HALL_COL_RANGES`) so group bookings never bridge across stair gaps, and preserves zero-padded seat IDs (e.g., `E07`).
  * Runs a strict seat-lock audit (`lock-seats` + live DOM & summary-count verification) to prevent partial bookings, handles Cloudflare Turnstile prompts, selects **Bangla QR**, screenshots the QR code (`bangla_qr_<profile>.png`), DMs it to Telegram (`CHAT_ID_ABD`) with a direct payment link, and keeps the browser open for 10 minutes for manual payment.

---

## 📁 Project Structure

| File | Purpose |
| :--- | :--- |
| `movie_monitor.py` | Main monitor loop, DOM parser, state manager, Telegram & alarm notifier, and auto-booking launcher. |
| `booking.py` | Automated multi-profile showtime pre-scanner, seat selector, checkout handler, and Bangla QR Telegram sender. |
| `requirements.txt` | Python dependencies (`beautifulsoup4`, `httpx`, `playwright`, `python-dotenv`). |
| `.github/workflows/monitor.yml` | GitHub Actions workflow (`workflow_dispatch`, `RUN_ONCE=true`, `state.json` caching). |
| `.gitignore` | Excludes `.env`, `state.json`, `bot_profile/`, `bangla_qr*.png`, `venv/`, and debug files. |

---

## 🛠️ Setup (Local)

### 1. Create a Virtual Environment & Install Dependencies

```bash
python -m venv venv

# Windows (PowerShell)
.\venv\Scripts\Activate.ps1

# Linux / macOS
source venv/bin/activate

pip install -r requirements.txt
playwright install chromium
```

> **Optional (`booking.py`):** `booking.py` automatically uses `patchright` if installed (`pip install patchright`), falling back to `playwright` otherwise. On Windows, it also auto-detects local Google Chrome or Brave installations before falling back to Playwright's Chromium.

### 2. Configure `.env`

Create a `.env` file in the repository root (gitignored):

```dotenv
# Required for movie_monitor.py
BOT_TOKEN=123456789:your_telegram_bot_token
CHAT_ID=-1001234567890
TARGET_URL=https://starcineplex.com/movies/your-movie-slug

# Monitor options
RUN_ONCE=false
AUTO_BOOKING=true
STATE_FILE=state.json
DAILY_SUMMARY_HOUR=23
ALARM_WEBHOOK_URL=

# Optional proxy (supports comma-separated pool for per-run rotation)
PROXY_SERVER=
PROXY_USERNAME=
PROXY_PASSWORD=

# Required / optional for booking.py
KC_SESSION=your___Host-kc_session_cookie_value
KC_VID=your_kc_vid_cookie_value
CHAT_ID_ABD=123456789
BOOKING_PROFILES=abdullah,friend
BOOKING_HEADLESS=false
PHONE_NUMBER=01XXXXXXXXX
FRIEND_PHONE_NUMBER=01XXXXXXXXX
```

### 3. How to Get Star Cineplex Cookies

1. Log in to [starcineplex.com](https://starcineplex.com) in Chrome or Brave.
2. Open **DevTools** (`F12`) → **Application** → **Cookies** → `https://starcineplex.com`.
3. Copy the values of `__Host-kc_session` (into `KC_SESSION`) and `kc_vid` (into `KC_VID`).

### 4. Customize Profiles & Halls

Before running `booking.py`, review `PROFILES` and `HALL_COL_RANGES` in `booking.py` to match your preferred dates, branches/halls, time rules (`first`, `last`, `first_or_last`, `any`), seat counts, and preferred rows/seats.

---

## 🚀 Running Locally

### Continuous Monitor
```bash
python movie_monitor.py
```

### Single Check Mode
Set `RUN_ONCE=true` in `.env` (or your shell) to run one check with a random `5–120s` startup jitter and exit:
```powershell
$env:RUN_ONCE="true"; python movie_monitor.py
```

### Standalone Auto-Booking
Test or run `booking.py` directly against any currently showing movie URL (CLI argument overrides `.env`):
```bash
python booking.py https://starcineplex.com/movies/your-movie-slug
```

### Resetting the Browser Profile
To give `booking.py` a clean browser workspace before a major ticket drop, delete `./bot_profile`:
```powershell
# Windows (PowerShell)
Remove-Item -Recurse -Force .\bot_profile
```
```bash
# Linux / macOS
rm -rf ./bot_profile
```

---

## ⚙️ GitHub Actions (`monitor.yml`)

The workflow in `.github/workflows/monitor.yml` runs single checks (`RUN_ONCE="true"`) on `ubuntu-latest` via manual `workflow_dispatch`, using:
* A `concurrency` lock (`cineplex-monitor-state`, `cancel-in-progress: false`) so runs do not overwrite each other's state.
* `actions/cache/restore@v4` + SHA-256 hash comparison + `actions/cache/save@v4` to persist `state.json` across runs only when state actually changes.

Add the following repository secrets in **Settings → Secrets and variables → Actions**:
* `BOT_TOKEN`
* `CHAT_ID`
* `TARGET_URL`
* `PROXY_SERVER` *(optional)*
* `PROXY_USERNAME` *(optional)*
* `PROXY_PASSWORD` *(optional)*

---

## ⚠️ Notes & Security

* **Manual Payment Only:** `booking.py` stops after generating and sending the Bangla QR code—it never automates payment. You have ~10 minutes to scan and pay before Star Cineplex releases the seat hold.
* **Keep Secrets Private:** Never commit `.env`, `state.json`, `bot_profile/`, or `bangla_qr*.png` (if your `.gitignore` only lists `bangla_qr.png`, update it to `bangla_qr*.png`).
* **Cookie Expiry:** `KC_SESSION` (`__Host-kc_session`) expires periodically; if `booking.py` redirects to `/login`, refresh `KC_SESSION` in `.env`.
* **Keep Your IP Clean:** Avoid running repeated back-to-back booking tests right before a major drop so Cloudflare Turnstile doesn't throttle your IP.