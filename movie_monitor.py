import asyncio
import json
import os
import random
import re
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from playwright.async_api import async_playwright

load_dotenv()

# CONFIGURATION
AUTO_BOOKING = os.getenv("AUTO_BOOKING", "true").lower() in ("true", "1", "yes")
BOT_TOKEN = os.getenv("BOT_TOKEN")
CHAT_ID = os.getenv("CHAT_ID")
TARGET_URL = os.getenv("TARGET_URL")
RUN_ONCE = os.getenv("RUN_ONCE", "false").lower() in ("true", "1", "yes")
PROXY_SERVER = os.getenv("PROXY_SERVER")
PROXY_USERNAME = os.getenv("PROXY_USERNAME")
PROXY_PASSWORD = os.getenv("PROXY_PASSWORD")
STATE_FILE = os.getenv("STATE_FILE", "state.json")
DAILY_SUMMARY_HOUR = int(os.getenv("DAILY_SUMMARY_HOUR", "23"))  # 23 = 11 PM (UTC+6)
ALARM_WEBHOOK_URL = os.getenv("ALARM_WEBHOOK_URL", "").strip()

if not BOT_TOKEN or not CHAT_ID:
    raise ValueError(
        "Missing Telegram credentials! Please ensure BOT_TOKEN and CHAT_ID are set in .env or environment variables."
    )

if not TARGET_URL:
    raise ValueError(
        "Missing TARGET_URL! Please set TARGET_URL in .env or environment variables."
    )

LOCAL_TZ = timezone(timedelta(hours=6))  # Bangladesh Standard Time (UTC+6, no DST)
MOVIE_SLUG = urlparse(TARGET_URL).path.strip("/").split("/")[-1] or "movie"
MOVIE_NAME = MOVIE_SLUG.replace("-", " ").title()

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
RATE_LIMIT_STATUSES = {403, 429, 503}
BLOCKED_RESOURCE_TYPES = {"image", "media", "font", "stylesheet"}
WAF_SIGNATURES = (
    "access denied",
    "just a moment",
    "security check",
    "cloudflare",
    "attention required",
    "challenge-running",
)
DEFAULT_STATE = {
    "site_status": "up",
    "down_since": None,
    "last_error_tag": None,
    "last_summary_date": None,
}


class RateLimitedException(Exception):
    """Raised when Star Cineplex or Cloudflare issues a 403, 429, 503, or CAPTCHA/WAF challenge."""


def now_local() -> datetime:
    return datetime.now(LOCAL_TZ)


def log_time() -> str:
    return now_local().strftime("%H:%M:%S")


def load_state() -> dict:
    state = DEFAULT_STATE.copy()
    if not os.path.exists(STATE_FILE):
        return state
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            state.update(data)
    except Exception as e:
        print(
            f"[{log_time()}] Warning: Could not read {STATE_FILE} ({e}); using default state."
        )
    return state


def save_state(state: dict) -> None:
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, sort_keys=True)
            f.write("\n")
    except Exception as e:
        print(f"[{log_time()}] Warning: Could not save {STATE_FILE}: {e}")


def format_downtime(down_since_iso: str | None, now: datetime) -> str:
    if not down_since_iso:
        return "unknown duration"
    try:
        started = datetime.fromisoformat(down_since_iso)
        total_mins = int((now - started).total_seconds() // 60)
        if total_mins < 1:
            return "<1m"
        hours, mins = divmod(total_mins, 60)
        if hours:
            return f"{hours}h {mins}m"
        return f"{mins}m"
    except Exception:
        return "unknown duration"


def classify_error(e: Exception) -> tuple[str, str, str]:
    """Return (header_tag, short_cause, clean_error_line) for Telegram alerts."""
    raw = str(e).strip()
    first_line = raw.splitlines()[0][:220] if raw else type(e).__name__
    lower = raw.lower()
    err_type = type(e).__name__.lower()

    if any(
        k in lower
        for k in (
            "err_proxy",
            "err_tunnel",
            "407 proxy",
            "http 407",
            "http 402",
            "payment required",
            "proxy authentication",
        )
    ):
        return (
            "🔌 [PROXY ERROR]",
            "Proxy failed, auth rejected, or bandwidth exhausted.",
            first_line,
        )

    if "timeout" in err_type or "timeout" in lower or "err_timed_out" in lower:
        return (
            "⏳ [TIMEOUT]",
            "Page took too long to load (slow proxy or site lag).",
            first_line,
        )

    if "unexpected http" in lower:
        return (
            "🚫 [SITE DOWN / HTTP ERROR]",
            "Server returned an error page or is offline.",
            first_line,
        )

    if "net::err_" in lower or "no http response" in lower:
        return (
            "🌐 [SITE DOWN / NETWORK]",
            "Connection dropped or site unreachable.",
            first_line,
        )

    if "closed" in lower or "targetclosed" in err_type:
        return (
            "💥 [BROWSER ERROR]",
            "Chromium page/context crashed unexpectedly.",
            first_line,
        )

    return (
        "❌ [MONITOR ERROR]",
        f"Unexpected {type(e).__name__} occurred.",
        first_line,
    )


async def send_telegram(client: httpx.AsyncClient, message: str) -> bool:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    try:
        resp = await client.post(
            url,
            data={
                "chat_id": CHAT_ID,
                "text": message,
                "disable_web_page_preview": True,
            },
        )
        resp.raise_for_status()
        return True
    except Exception as e:
        print(f"[{log_time()}] Telegram error: {e}")
        return False


async def trigger_phone_alarm(client: httpx.AsyncClient, retries: int = 3) -> bool:
    if not ALARM_WEBHOOK_URL:
        return False
    for attempt in range(1, retries + 1):
        try:
            resp = await client.get(ALARM_WEBHOOK_URL, timeout=15.0)
            resp.raise_for_status()
            print(f"[{log_time()}] 🔔 Phone alarm webhook triggered.")
            return True
        except Exception as e:
            print(
                f"[{log_time()}] Phone alarm error (attempt {attempt}/{retries}): {e}"
            )
            if attempt < retries:
                await asyncio.sleep(2)
    return False


async def block_heavy_resources(route) -> None:
    if route.request.resource_type in BLOCKED_RESOURCE_TYPES:
        await route.abort()
    else:
        await route.continue_()


async def create_session(browser):
    """Create a fresh BrowserContext and Page with matching UA and resource blocking."""
    ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{browser.version} Safari/537.36"
    )
    context = await browser.new_context(user_agent=ua, locale="en-US")
    await context.add_init_script(
        "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
    )
    await context.route("**/*", block_heavy_resources)
    page = await context.new_page()
    return context, page


def _assert_not_waf(page_title: str) -> None:
    title_lower = page_title.lower()
    if any(sig in title_lower for sig in WAF_SIGNATURES):
        raise RateLimitedException(
            f"Security challenge page detected in title: '{title_lower}'"
        )


async def check_cineplex_dom(page):
    response = await page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=45000)

    if response is None:
        raise RuntimeError(
            "Navigation returned no HTTP response (possible network or proxy failure)"
        )

    # Anti-Bot / Rate-Limit checks
    if response.status in RATE_LIMIT_STATUSES:
        raise RateLimitedException(f"HTTP {response.status} returned by server")

    if response.status >= 400:
        raise RuntimeError(f"Unexpected HTTP {response.status} returned by server")

    _assert_not_waf(await page.title())

    # Give the residential proxy 4 seconds to fully execute JavaScript
    await asyncio.sleep(4)

    # Re-check title in case JS redirected to a WAF challenge
    _assert_not_waf(await page.title())

    html = await page.content()
    soup = BeautifulSoup(html, "html.parser")

    booking_triggers = []
    soft_triggers = []

    # 1. PRIMARY TARGET: #showtimes Section
    showtimes_sec = soup.find("section", id="showtimes")

    if showtimes_sec:
        # 1a. Clickable showtime buttons/links
        stubs = showtimes_sec.find_all(["button", "a"], class_=re.compile(r"stub"))
        if stubs:
            booking_triggers.append(f"Found {len(stubs)} clickable showtime buttons!")

        # 1c. Live dynamic branch container
        live_div = showtimes_sec.find("div", attrs={"aria-live": "polite"})
        if live_div:
            live_text = live_div.get_text(" ", strip=True).lower()
            if "bookings open closer to release" not in live_text:
                booking_triggers.append(
                    "Active branch container (aria-live='polite') detected!"
                )
        else:
            # 1d. Placeholder box text check (soft trigger if no booking UI appeared yet)
            placeholder_box = showtimes_sec.select_one(
                "div.border-brand-line.bg-brand-surface-2"
            )
            if placeholder_box:
                box_text = placeholder_box.get_text(" ", strip=True)
                if "no shows at star cineplex" in box_text.lower():
                    booking_triggers.append(
                        f"Showtimes status changed to: '{box_text}' (check future dates!)"
                    )
                elif (
                    box_text
                    and box_text.lower()
                    != "bookings open closer to release. check back soon."
                ):
                    soft_triggers.append(f"Showtimes status changed to: '{box_text}'")
            elif (
                "no shows at star cineplex"
                in showtimes_sec.get_text(" ", strip=True).lower()
            ):
                booking_triggers.append(
                    "Showtimes section says 'No shows at Star Cineplex...' (check future dates!)"
                )

    # 2. HERO CTA TARGET: "Bookings open closer to release" <span> -> <a href="#showtimes">
    main_el = soup.find("main", id="main-content")
    hero_sec = main_el.find("section") if main_el else None
    hero_col = hero_sec.find("div", class_="lg:col-span-5") if hero_sec else None
    cta_div = hero_col.select_one("div.mt-8.flex.flex-col.gap-3") if hero_col else None

    if cta_div:
        showtime_link = cta_div.find("a", href="#showtimes", recursive=False)
        locked_span = cta_div.find("span", recursive=False)

        if showtime_link:
            link_text = showtime_link.get_text(" ", strip=True)
            booking_triggers.append(
                f"Hero CTA button is live: '{link_text}' (href='#showtimes')"
            )
        elif not locked_span:
            soft_triggers.append(
                "Hero CTA locked <span> disappeared (monitoring for showtimes)!"
            )
        else:
            span_text = locked_span.get_text(" ", strip=True)
            if span_text and span_text.lower() != "bookings open closer to release":
                soft_triggers.append(f"Hero CTA status changed to: '{span_text}'")

    # 3. SECONDARY TARGET: Top Hero Badge ("Coming Soon" -> "Now Showing")
    eyebrows = hero_sec.find_all("span", class_="editorial-eyebrow") if hero_sec else []
    for eyebrow in eyebrows:
        eyebrow_raw = eyebrow.get_text(" ", strip=True)
        if "now showing" in eyebrow_raw.lower():
            booking_triggers.append(f"Top badge changed to: '{eyebrow_raw}'")
            break

    if booking_triggers:
        return True, "\n• ".join(booking_triggers + soft_triggers), None

    if soft_triggers:
        return False, None, "\n• ".join(soft_triggers)

    return False, None, None


async def main() -> None:
    print(f"🚀 Initializing Cineplex Monitor for: {MOVIE_NAME}...")
    state = load_state()

    if RUN_ONCE:
        print("ℹ️ Running in single-check mode (RUN_ONCE=true).")
        # Add random human variation to scramble the cron schedule
        jitter = random.randint(5, 120)
        print(f"🎲 Adding random human delay of {jitter} seconds before connecting...")
        await asyncio.sleep(jitter)

    proxy_config = None
    if PROXY_SERVER:
        proxy_pool = [p.strip() for p in PROXY_SERVER.split(",") if p.strip()]
        if proxy_pool:
            selected_proxy = random.choice(proxy_pool)
            proxy_config = {"server": selected_proxy}
            if PROXY_USERNAME:
                proxy_config["username"] = PROXY_USERNAME
            if PROXY_PASSWORD:
                proxy_config["password"] = PROXY_PASSWORD
            print(f"🌐 Using proxy: {selected_proxy} (pool size: {len(proxy_pool)})")

    async with httpx.AsyncClient(timeout=10.0) as http_client, async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            proxy=proxy_config,
            args=["--disable-blink-features=AutomationControlled"],
        )
        try:
            context, page = await create_session(browser)
            print(f"🟢 Connected. Monitoring DOM for {MOVIE_NAME}...")

            cautious_mode = False
            checks_since_break = 0
            next_break_after = random.randint(40, 60)
            consecutive_errors = 0
            last_soft_reason = None

            while True:
                try:
                    if page.is_closed():
                        context, page = await create_session(browser)

                    is_live, reason, soft_reason = await check_cineplex_dom(page)
                    consecutive_errors = 0
                    checks_since_break += 1
                    now = now_local()

                    if is_live:
                        if state["site_status"] == "down":
                            state["site_status"] = "up"
                            state["down_since"] = None
                            state["last_error_tag"] = None
                            save_state(state)

                        print(
                            f"🚨 {MOVIE_NAME.upper()} TICKETS LIVE! Detected:\n• {reason}"
                        )

                        alarm_task = asyncio.create_task(
                            trigger_phone_alarm(http_client)
                        )

                        booking_proc = None
                        if AUTO_BOOKING:
                            # Free monitor's headless Chromium RAM before Brave launches
                            try:
                                await browser.close()
                            except Exception:
                                pass
                            booking_script = os.path.join(
                                os.path.dirname(os.path.abspath(__file__)),
                                "booking.py",
                            )
                            print(
                                f"🎟️ Launching auto-booking subprocess: {booking_script}"
                            )
                            booking_proc = await asyncio.create_subprocess_exec(
                                sys.executable, booking_script, TARGET_URL
                            )

                        for i in range(1, 11):
                            await send_telegram(
                                http_client,
                                f"🚨 [ALERT {i}/10] {MOVIE_NAME.upper()} TICKETS DETECTED! 🚨\n\n"
                                f"Changes:\n• {reason}\n\n"
                                f"👉 Book Now: {TARGET_URL}",
                            )
                            await asyncio.sleep(3)

                        await alarm_task
                        if booking_proc:
                            await booking_proc.wait()
                        return

                    if soft_reason and soft_reason != last_soft_reason:
                        last_soft_reason = soft_reason
                        print(
                            f"[{log_time()}] 👀 Status change (not bookable yet): {soft_reason}"
                        )
                        await send_telegram(
                            http_client,
                            f"👀 [STATUS UPDATE] {MOVIE_NAME}\n"
                            f"Page changed, but showtimes aren't bookable yet (still monitoring):\n"
                            f"• {soft_reason}\n\n"
                            f"🔗 {TARGET_URL}",
                        )

                    state_changed = False

                    # 1. RECOVERY ALERT: Down -> Up transition
                    if state["site_status"] == "down":
                        downtime = format_downtime(state.get("down_since"), now)
                        prev_issue = state.get("last_error_tag") or "Previous outage"
                        sent = await send_telegram(
                            http_client,
                            f"✅ [SITE BACK ONLINE] {MOVIE_NAME}\n"
                            f"Status: Recovered after {downtime} (was: {prev_issue}).\n"
                            f"Tickets: Still not live yet.\n"
                            f"Time: {now.strftime('%H:%M:%S')} (UTC+6)",
                        )
                        if sent:
                            state["site_status"] = "up"
                            state["down_since"] = None
                            state["last_error_tag"] = None
                            state_changed = True

                    # 2. DAILY 11 PM SUMMARY (once per day at or after DAILY_SUMMARY_HOUR)
                    today_str = now.strftime("%Y-%m-%d")
                    if (
                        now.hour >= DAILY_SUMMARY_HOUR
                        and state.get("last_summary_date") != today_str
                    ):
                        sent = await send_telegram(
                            http_client,
                            f"📋 [DAILY UPDATE] {MOVIE_NAME}\n"
                            f"Bot ran for {today_str} — no tickets are out yet.\n"
                            f"Status: Site online & monitoring normally.\n"
                            f"Time: {now.strftime('%H:%M:%S')} (UTC+6)",
                        )
                        if sent:
                            state["last_summary_date"] = today_str
                            state_changed = True

                    if state_changed:
                        save_state(state)

                    if RUN_ONCE:
                        print(
                            f"[{log_time()}] Check finished (RUN_ONCE). No changes. Exiting."
                        )
                        return

                    # ADAPTIVE CADENCE: Turbo (25-35s, no breaks) until Cloudflare rate-limits
                    if cautious_mode and checks_since_break >= next_break_after:
                        break_sec = random.randint(60, 90)
                        print(
                            f"[{log_time()}] ☕ Cautious safety break "
                            f"({break_sec // 60}m {break_sec % 60}s after {checks_since_break} checks)..."
                        )
                        checks_since_break = 0
                        next_break_after = random.randint(40, 60)
                        await asyncio.sleep(break_sec)
                    else:
                        sleep_sec = (
                            random.randint(35, 55)
                            if cautious_mode
                            else random.randint(25, 35)
                        )
                        print(
                            f"[{log_time()}] No changes for {MOVIE_NAME}. "
                            f"Placeholder intact. Next check in {sleep_sec}s..."
                        )
                        await asyncio.sleep(sleep_sec)

                except RateLimitedException as e:
                    now = now_local()
                    cooldown_sec = random.randint(180, 300)
                    tag = "🛡️ [RATE LIMITED]"
                    print(f"[{log_time()}] {tag} {e}")

                    if state["site_status"] != "down":
                        action_note = (
                            "Further downtime alerts muted until back online."
                            if RUN_ONCE
                            else f"Entering {cooldown_sec // 60}m cooldown; further alerts muted until recovery."
                        )
                        sent = await send_telegram(
                            http_client,
                            f"{tag} {MOVIE_NAME}\n"
                            f"Cause: Star Cineplex / Cloudflare rate limit or WAF challenge.\n"
                            f"Detail: {e}\n"
                            f"Note: {action_note}\n"
                            f"Time: {now.strftime('%H:%M:%S')} (UTC+6)",
                        )
                        if sent:
                            state["site_status"] = "down"
                            state["down_since"] = now.isoformat()
                            state["last_error_tag"] = tag
                            save_state(state)
                    else:
                        print(
                            f"[{log_time()}] Still down/rate-limited; suppressing duplicate Telegram alert."
                        )

                    if RUN_ONCE:
                        print(
                            f"[{log_time()}] Exiting immediately in RUN_ONCE mode "
                            "(cooldown handled by schedule)."
                        )
                        return

                    print(
                        f"[{log_time()}] Pausing monitor for {cooldown_sec // 60} minutes "
                        "to allow IP cooldown..."
                    )
                    await asyncio.sleep(cooldown_sec)

                    # Switch to cautious mode after a rate limit
                    cautious_mode = True
                    consecutive_errors = 0
                    checks_since_break = 0
                    next_break_after = random.randint(40, 60)
                    print(
                        f"[{log_time()}] 🐢 Switched to cautious cadence "
                        "(35-55s interval + break every 40-60 checks)."
                    )

                    # Reset entire BrowserContext to clear cookies/session tokens and re-apply resource blocking
                    try:
                        await context.close()
                    except Exception as close_err:
                        print(f"[{log_time()}] Context close warning: {close_err}")

                    try:
                        context, page = await create_session(browser)
                    except Exception as reset_err:
                        print(f"[{log_time()}] Session reset failed: {reset_err}")

                except Exception as e:
                    consecutive_errors += 1
                    now = now_local()
                    tag, cause, detail = classify_error(e)
                    print(
                        f"[{log_time()}] {tag} (streak {consecutive_errors}): {detail}"
                    )

                    if state["site_status"] != "down":
                        sent = await send_telegram(
                            http_client,
                            f"{tag} {MOVIE_NAME}\n"
                            f"Cause: {cause}\n"
                            f"Detail: {detail}\n"
                            f"Note: Further downtime alerts muted until back online.\n"
                            f"Time: {now.strftime('%H:%M:%S')} (UTC+6)",
                        )
                        if sent:
                            state["site_status"] = "down"
                            state["down_since"] = now.isoformat()
                            state["last_error_tag"] = tag
                            save_state(state)
                    else:
                        print(
                            f"[{log_time()}] Still down; suppressing duplicate Telegram alert."
                        )

                    if RUN_ONCE:
                        print("Exiting due to error in RUN_ONCE mode.")
                        return

                    # Exponential backoff for network/browser glitches
                    if consecutive_errors == 1:
                        backoff_sec = 15
                    elif consecutive_errors == 2:
                        backoff_sec = 45
                    else:
                        backoff_sec = random.randint(90, 150)  # 10 to 15 minutes

                    print(f"[{log_time()}] Backing off for {backoff_sec}s...")
                    await asyncio.sleep(backoff_sec)
        finally:
            try:
                await browser.close()
            except Exception:
                pass


if __name__ == "__main__":
    asyncio.run(main())
