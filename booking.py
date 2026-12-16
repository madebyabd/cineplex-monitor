import asyncio
import os
import random
import re
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import httpx
from dotenv import load_dotenv

try:
    from patchright.async_api import async_playwright

    USING_PATCHRIGHT = True
except ImportError:
    from playwright.async_api import async_playwright

    USING_PATCHRIGHT = False

load_dotenv()

# --- ENV CONFIG ---
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
CHAT_ID_ABD = os.getenv("CHAT_ID_ABD", "").strip()
TARGET_URL = (sys.argv[1] if len(sys.argv) > 1 else os.getenv("TARGET_URL", "")).strip()
KC_SESSION = os.getenv("KC_SESSION", "").strip()
KC_VID = os.getenv("KC_VID", "").strip()
HEADLESS = os.getenv("BOOKING_HEADLESS", "false").lower() in ("true", "1", "yes")

RAW_PROFILES = (
    os.getenv("BOOKING_PROFILES") or os.getenv("BOOKING_PROFILE") or "abdullah,friend"
)
PROFILE_QUEUE = [p.strip().lower() for p in RAW_PROFILES.split(",") if p.strip()]

LOCAL_TZ = timezone(timedelta(hours=6))
PROFILE_DIR = os.path.abspath("./bot_profile")
KEEP_OPEN_SECONDS = 600
MAX_PRESCAN_SHOWS = 40

# Exact middle-section column ranges per hall (between left & right stairs)
HALL_COL_RANGES: list[tuple[str, str, tuple[int, int]]] = [
    ("sony square", "hall 1", (10, 23)),
    ("bashundhara", "hall 6", (4, 15)),
    ("sks tower", "hall 2", (5, 14)),
    ("shimanto shambhar", "hall 2", (7, 16)),
]

# --- BOOKING PROFILES ---
PROFILES = {
    "abdullah": {
        "label": "ABDULLAH (1 SEAT)",
        "phone": os.getenv("PHONE_NUMBER", "").strip(),
        "dates": ["20 Dec", "19 Dec", "18 Dec"],
        "halls": [
            ("SKS Tower", "Hall 2"),
            ("Bashundhara", "Hall 6"),
            ("Shimanto Shambhar", "Hall 2"),
        ],
        "time_by_date": {"18 Dec": "first_or_last"},
        "default_time": "first",
        "seat_count": 1,
        "preferred_seats": [
            "M9",
            "M10",
            "N9",
            "N10",
            "L9",
            "L10",
            "K9",
            "K10",
            "M8",
            "M11",
            "N8",
            "N11",
            "L8",
            "L11",
            "K8",
            "K11",
        ],
        "preferred_rows": ["M", "N", "L", "K", "J", "H"],
        "col_range": (5, 14),  # Default fallback if hall isn't in HALL_COL_RANGES
    },
    "friend": {
        "label": "FRIEND (4 SEATS)",
        "phone": os.getenv("FRIEND_PHONE_NUMBER", "").strip(),
        "dates": ["18 Dec", "19 Dec", "20 Dec"],
        "halls": [
            ("Bashundhara", "Hall 6"),
            ("Sony Square", "Hall 1"),
            ("SKS Tower", "Hall 2"),
            ("Shimanto Shambhar", "Hall 2"),
        ],
        "time_by_date": {},
        "default_time": "any",
        "seat_count": 4,
        "preferred_seats": [],
        "preferred_rows": ["E", "F", "G", "H", "J"],
        "col_range": (5, 14),  # Overridden per hall via HALL_COL_RANGES
    },
}


def get_hall_col_range(
    hall_label: str, default_range: tuple[int, int]
) -> tuple[int, int]:
    """Return the exact middle-section column range for known halls to avoid stair gaps."""
    hl = (hall_label or "").lower()
    for branch_kw, hall_kw, col_range in HALL_COL_RANGES:
        if branch_kw in hl and re.search(
            rf"\b{re.escape(hall_kw)}\b", hl, re.IGNORECASE
        ):
            return col_range
    return default_range


def parse_seat_id(sid: str) -> tuple[str, int] | None:
    """Parse 'E07' -> ('E', 7) and 'M9' -> ('M', 9)."""
    m = re.fullmatch(r"([A-Za-z]+)(\d+)", sid.strip())
    return (m.group(1).upper(), int(m.group(2))) if m else None


def build_cookies() -> list[dict]:
    if not KC_SESSION:
        raise ValueError("Missing KC_SESSION in .env!")
    cookies = [
        {
            "name": "__Host-kc_session",
            "value": KC_SESSION,
            "url": "https://starcineplex.com",
            "secure": True,
            "httpOnly": True,
            "sameSite": "Lax",
        },
        {
            "name": "kc_hint",
            "value": "1",
            "url": "https://starcineplex.com",
            "secure": True,
        },
    ]
    if KC_VID:
        cookies.append(
            {
                "name": "kc_vid",
                "value": KC_VID,
                "url": "https://starcineplex.com",
                "secure": True,
            }
        )
    return cookies


def detect_browser() -> tuple[str | None, str | None]:
    local_app = os.environ.get("LOCALAPPDATA", "")
    for path in (
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.join(local_app, r"Google\Chrome\Application\chrome.exe"),
    ):
        if path and os.path.isfile(path):
            return "chrome", None

    for path in (
        r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
        r"C:\Program Files (x86)\BraveSoftware\Brave-Browser\Application\brave.exe",
        os.path.join(local_app, r"BraveSoftware\Brave-Browser\Application\brave.exe"),
    ):
        if path and os.path.isfile(path):
            return None, path

    return None, None


async def dm_text(text: str) -> None:
    if not BOT_TOKEN or not CHAT_ID_ABD:
        return
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            await client.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                data={
                    "chat_id": CHAT_ID_ABD,
                    "text": text,
                    "disable_web_page_preview": True,
                },
            )
    except Exception as e:
        print(f"[TG] Text DM failed: {e}")


async def dm_photo(photo_bytes: bytes, caption: str, filename: str) -> bool:
    if not BOT_TOKEN or not CHAT_ID_ABD:
        print("[TG] Skipping QR DM (BOT_TOKEN or CHAT_ID_ABD not set).")
        return False
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto",
                data={"chat_id": CHAT_ID_ABD, "caption": caption},
                files={"photo": (filename, photo_bytes, "image/png")},
            )
            resp.raise_for_status()
        print(f"[TG] ✅ Sent {filename} to inbox ({CHAT_ID_ABD})!")
        return True
    except Exception as e:
        print(f"[TG] ❌ Photo DM failed: {e}")
        return False


def parse_minutes(label: str) -> int:
    m12 = re.search(r"(\d{1,2}):(\d{2})\s*([AP]M)", label, re.IGNORECASE)
    if m12:
        h, mins, ampm = int(m12.group(1)), int(m12.group(2)), m12.group(3).upper()
        if ampm == "PM" and h != 12:
            h += 12
        elif ampm == "AM" and h == 12:
            h = 0
        return h * 60 + mins
    m24 = re.search(r"(\d{1,2}):(\d{2})", label)
    return int(m24.group(1)) * 60 + int(m24.group(2)) if m24 else 0


def format_time_12h(time_24: str) -> str:
    try:
        return datetime.strptime(time_24[:5], "%H:%M").strftime("%I:%M %p").lstrip("0")
    except Exception:
        return time_24


def format_date_pretty(iso_date: str) -> str:
    try:
        return datetime.strptime(iso_date[:10], "%Y-%m-%d").strftime("%a %d %b")
    except Exception:
        return iso_date


def iso_matches_pref(iso_date: str, pref_label: str) -> bool:
    try:
        dt = datetime.strptime(pref_label.strip(), "%d %b")
        return iso_date[5:10] == f"{dt.month:02d}-{dt.day:02d}"
    except Exception:
        return pref_label.lower() in iso_date.lower()


def evaluate_seats(
    avail_ids: list[str], cfg: dict, hall_label: str = ""
) -> tuple[list[str] | None, int]:
    """
    Pick exact seat IDs (preserving leading zeros like E07) without ever crossing stair gaps.
      tier 1 = STRICT priority inside hall's middle section
      tier 2 = preferred_rows, side sections (left/right searched separately, never bridging stairs)
      tier 3 = other rows inside hall's middle section
      tier 4 = other rows, side sections
    """
    count = cfg["seat_count"]
    pref_rows = [r.upper() for r in cfg["preferred_rows"]]
    col_min, col_max = get_hall_col_range(hall_label, cfg["col_range"])
    target_center = (col_min + col_max) / 2.0

    # Map row -> {col_int: exact_raw_seat_id} (e.g. 'E' -> {7: 'E07', 8: 'E08'})
    row_map: dict[str, dict[int, str]] = {}
    for raw_sid in avail_ids:
        parsed = parse_seat_id(raw_sid)
        if parsed:
            r, c = parsed
            row_map.setdefault(r, {})[c] = raw_sid.strip()

    def find_contiguous(
        rows: list[str], sections: list[tuple[int, int]]
    ) -> list[str] | None:
        for row in rows:
            col_lookup = row_map.get(row)
            if not col_lookup:
                continue
            candidates = []
            for s_min, s_max in sections:
                if s_max < s_min:
                    continue
                cols = sorted(c for c in col_lookup if s_min <= c <= s_max)
                col_set = set(cols)
                for c in cols:
                    block_cols = list(range(c, c + count))
                    if all(bc in col_set for bc in block_cols):
                        block_mid = c + (count - 1) / 2.0
                        candidates.append(
                            (
                                abs(block_mid - target_center),
                                [col_lookup[bc] for bc in block_cols],
                            )
                        )
            if candidates:
                candidates.sort(key=lambda x: x[0])
                return candidates[0][1]
        return None

    middle_only = [(col_min, col_max)]
    side_sections = [(1, col_min - 1), (col_max + 1, 50)]

    # Tier 1: Strict priority
    if count == 1 and cfg["preferred_seats"]:
        for pref_sid in cfg["preferred_seats"]:
            parsed = parse_seat_id(pref_sid)
            if parsed:
                r, c = parsed
                if col_min <= c <= col_max and c in row_map.get(r, {}):
                    return [row_map[r][c]], 1

    block = find_contiguous(pref_rows, middle_only)
    if block:
        return block, 1

    # Tier 2: Preferred rows in side sections (never bridging across stairs)
    block = find_contiguous(pref_rows, side_sections)
    if block:
        return block, 2

    # Tier 3: Other rows inside middle section
    other_rows = [r for r in sorted(row_map.keys()) if r not in pref_rows]
    block = find_contiguous(other_rows, middle_only)
    if block:
        return block, 3

    # Tier 4: Other rows in side sections
    block = find_contiguous(other_rows, side_sections)
    if block:
        return block, 4

    return None, 99


async def prescan_best_showtime(catalog: dict, cfg: dict) -> dict | None:
    shows = catalog.get("shows") or []
    headers = catalog.get("headers") or {}
    if not shows or not headers or not catalog.get("halls"):
        return None

    now = datetime.now(LOCAL_TZ)
    today_str = now.strftime("%Y-%m-%d")
    now_mins = now.hour * 60 + now.minute

    enriched = []
    for s in shows:
        sid = s.get("id")
        s_date = (s.get("date") or "")[:10]
        s_time = s.get("time") or ""
        if not sid or not s_date:
            continue
        s_mins = parse_minutes(s_time)
        if s_date < today_str or (s_date == today_str and s_mins < now_mins - 5):
            continue

        hall_obj = catalog["halls"].get(s.get("hallId"), {})
        hall_name = (hall_obj.get("name") or {}).get("en") or ""
        venue_name = (hall_obj.get("venueName") or {}).get("en") or catalog[
            "venues"
        ].get(s.get("venueId"), "")
        enriched.append(
            {
                "id": sid,
                "date": s_date,
                "time": s_time,
                "mins": s_mins,
                "venue": venue_name,
                "hall": hall_name,
            }
        )

    if not enriched:
        return None

    all_dates = sorted({s["date"] for s in enriched})
    ordered_dates = []
    for pref in cfg["dates"]:
        for d in all_dates:
            if iso_matches_pref(d, pref) and d not in ordered_dates:
                ordered_dates.append(d)
    fallback_dates = [d for d in all_dates if d not in ordered_dates]

    candidates = []
    seen_ids = set()

    def add_candidates(date_list: list[str], use_pref_halls: bool) -> None:
        for d in date_list:
            time_rule = cfg["default_time"]
            for k_date, rule in cfg["time_by_date"].items():
                if iso_matches_pref(d, k_date):
                    time_rule = rule
                    break

            targets = cfg["halls"] if use_pref_halls else [(None, None)]
            for want_branch, want_hall in targets:
                matched = []
                for s in enriched:
                    if s["date"] != d or s["id"] in seen_ids:
                        continue
                    if want_branch and want_branch.lower() not in s["venue"].lower():
                        continue
                    if want_hall and not re.search(
                        rf"\b{re.escape(want_hall)}\b", s["hall"], re.IGNORECASE
                    ):
                        continue
                    matched.append(s)

                matched.sort(key=lambda x: x["mins"], reverse=(time_rule == "last"))
                if time_rule == "first_or_last" and len(matched) > 2:
                    matched = [matched[0], matched[-1]]
                for s in matched:
                    seen_ids.add(s["id"])
                    candidates.append((s, time_rule))

    add_candidates(ordered_dates, use_pref_halls=True)
    add_candidates(fallback_dates, use_pref_halls=True)
    if not candidates:
        add_candidates(ordered_dates + fallback_dates, use_pref_halls=False)

    if not candidates:
        return None

    print(
        f"  [Pre-Scan] Checking up to {min(len(candidates), MAX_PRESCAN_SHOWS)} showtimes via API..."
    )
    best_fallback: tuple[int, dict] | None = None

    async with httpx.AsyncClient(timeout=8.0, headers=headers) as client:
        for idx, (s, time_rule) in enumerate(candidates[:MAX_PRESCAN_SHOWS], start=1):
            avail_url = (
                f"https://api.kichole.com/inventory/api/shows/{s['id']}/availability"
            )
            try:
                resp = await client.get(avail_url)
            except Exception as e:
                print(f"  [Pre-Scan] Network error ({e}) -> falling back to DOM.")
                return None

            if resp.status_code != 200:
                print(
                    f"  [Pre-Scan] Availability HTTP {resp.status_code} -> falling back to DOM."
                )
                if idx == 1:
                    return None
                continue

            data = resp.json()
            full_hall = f"{s['hall']}, {s['venue']}".strip(", ")
            pretty_time = format_time_12h(s["time"])

            if (data.get("availableSeats") or 0) < cfg["seat_count"]:
                print(
                    f"  [Pre-Scan {idx}] {s['date']} {pretty_time} | {full_hall} -> sold out"
                )
                continue

            avail_ids = [
                str(seat.get("seatId") or seat.get("label") or "").strip()
                for seat in data.get("seats", [])
                if str(seat.get("status", "")).lower() == "available"
                and not seat.get("holdReason")
            ]
            seats_found, tier = evaluate_seats(avail_ids, cfg, full_hall)
            col_rng = get_hall_col_range(full_hall, cfg["col_range"])
            show_info = {
                "date": format_date_pretty(s["date"]),
                "branch": s["venue"],
                "hall": full_hall,
                "showtime": f"{pretty_time} - {s['hall']}",
                "seats_url": f"https://starcineplex.com/shows/{s['id']}/seats",
                "prescanned_seats": seats_found or [],
            }

            if tier == 1:
                print(
                    f"  🎯 [Pre-Scan HIT #{idx}] {show_info['date']} | {full_hall} (cols {col_rng[0]}-{col_rng[1]}) | "
                    f"{pretty_time} (rule={time_rule}) -> {', '.join(seats_found)}"
                )
                return show_info

            print(
                f"  [Pre-Scan {idx}] {show_info['date']} {pretty_time} | {full_hall} (cols {col_rng[0]}-{col_rng[1]}) -> "
                f"no priority seats (best tier={tier}: {seats_found})"
            )
            if seats_found and (best_fallback is None or tier < best_fallback[0]):
                best_fallback = (tier, show_info)

    if best_fallback:
        tier, info = best_fallback
        print(
            f"  [Pre-Scan Fallback] Using best tier {tier}: "
            f"{info['date']} | {info['hall']} | {info['showtime']} ({', '.join(info['prescanned_seats'])})"
        )
        return info

    return None


async def select_showtime_dom(page, cfg: dict) -> dict:
    showtimes = page.locator("section#showtimes")
    await showtimes.wait_for(state="visible", timeout=20000)

    date_buttons = showtimes.locator("div.pick-group button")
    await date_buttons.first.wait_for(state="visible", timeout=15000)

    page_dates = [
        (i, " ".join((await date_buttons.nth(i).inner_text()).split()))
        for i in range(await date_buttons.count())
    ]

    ordered_dates, seen_idx = [], set()
    for want in cfg["dates"]:
        for idx, lbl in page_dates:
            if want.lower() in lbl.lower() and idx not in seen_idx:
                ordered_dates.append((idx, lbl))
                seen_idx.add(idx)
    fallback_dates = [(idx, lbl) for idx, lbl in page_dates if idx not in seen_idx]

    async def try_find(
        dates_to_check: list[tuple[int, str]], use_preferred_halls: bool
    ):
        for btn_idx, date_label in dates_to_check:
            btn = date_buttons.nth(btn_idx)
            if await btn.get_attribute("aria-selected") != "true":
                await btn.click()
                await asyncio.sleep(1.3)

            live = showtimes.locator("div[aria-live='polite']")
            if await live.count() == 0:
                continue
            if "no shows at star cineplex" in (await live.first.inner_text()).lower():
                continue

            time_rule = cfg["default_time"]
            for k_date, rule in cfg["time_by_date"].items():
                if k_date.lower() in date_label.lower():
                    time_rule = rule
                    break

            all_halls = live.locator("ul li div[aria-label]")
            hall_count = await all_halls.count()
            targets = cfg["halls"] if use_preferred_halls else [(None, None)]
            for want_branch, want_hall in targets:
                for h_idx in range(hall_count):
                    h_div = all_halls.nth(h_idx)
                    h_label = (await h_div.get_attribute("aria-label")) or ""
                    if want_branch and want_branch.lower() not in h_label.lower():
                        continue
                    if want_hall and not re.search(
                        rf"\b{re.escape(want_hall)}\b", h_label, re.IGNORECASE
                    ):
                        continue

                    btns = h_div.locator("button[aria-label]")
                    btn_count = await btns.count()
                    if btn_count == 0:
                        continue

                    shows = [
                        (
                            parse_minutes(
                                (await btns.nth(b).get_attribute("aria-label")) or ""
                            ),
                            (await btns.nth(b).get_attribute("aria-label")) or "",
                            btns.nth(b),
                        )
                        for b in range(btn_count)
                    ]
                    shows.sort(key=lambda x: x[0], reverse=(time_rule == "last"))

                    _, chosen_time, chosen_btn = shows[0]
                    branch_name = (
                        h_label.split(",", 1)[1].strip() if "," in h_label else h_label
                    )
                    old_url = page.url
                    await chosen_btn.click()
                    await page.wait_for_url(
                        lambda u: u != old_url,
                        wait_until="domcontentloaded",
                        timeout=20000,
                    )
                    return {
                        "date": date_label,
                        "branch": branch_name,
                        "hall": h_label,
                        "showtime": chosen_time,
                        "seats_url": page.url,
                    }
        return None

    match = (
        await try_find(ordered_dates, True)
        or (await try_find(fallback_dates, True) if fallback_dates else None)
        or await try_find(ordered_dates + fallback_dates, False)
    )
    if not match:
        raise RuntimeError("No bookable showtimes found on any date or hall.")
    return match


async def click_turnstile_checkbox(page, attempt: int = 1) -> bool:
    notice = page.get_by_text("This show needs a quick security check", exact=False)
    try:
        await notice.wait_for(state="visible", timeout=5000)
    except Exception:
        return False

    await notice.scroll_into_view_if_needed()
    await asyncio.sleep(0.4)

    retry_btn = page.get_by_role("button", name="Try the check again")
    if await retry_btn.is_visible():
        await retry_btn.click()
        await asyncio.sleep(3.5)
        await notice.scroll_into_view_if_needed()
        await asyncio.sleep(0.3)

    widget_box = notice.locator("xpath=following-sibling::div[1]")
    box = await widget_box.bounding_box() if await widget_box.count() > 0 else None
    if not box or box["height"] < 40:
        cf_iframe = page.locator("iframe[src*='challenges.cloudflare.com']").first
        if await cf_iframe.count() > 0:
            await cf_iframe.scroll_into_view_if_needed()
            box = await cf_iframe.bounding_box()

    if not box or box["y"] < 0 or box["width"] < 50 or box["height"] < 40:
        return False

    tx = box["x"] + random.uniform(25, 31)
    ty = box["y"] + (box["height"] / 2) + random.uniform(-3, 3)
    print(
        f"  [Turnstile] Clicking checkbox at ({tx:.0f}, {ty:.0f}) [attempt {attempt}]..."
    )
    await page.mouse.move(
        tx + random.uniform(60, 140), ty + random.uniform(-40, 40), steps=10
    )
    await asyncio.sleep(random.uniform(0.2, 0.35))
    await page.mouse.move(tx, ty, steps=12)
    await asyncio.sleep(random.uniform(0.1, 0.2))
    await page.mouse.click(tx, ty)
    return True


async def dismiss_install_popup(page) -> None:
    banner = page.locator("div[role='region'][aria-label='Install Star Cineplex']")
    if await banner.count() > 0 and await banner.first.is_visible():
        close_btn = banner.locator("button").filter(has_not_text="INSTALL").first
        if await close_btn.count() > 0:
            await close_btn.click()
        else:
            await banner.evaluate("el => el.remove()")
        await asyncio.sleep(0.3)


async def get_summary_seat_count(continue_btn) -> int:
    lbl = (await continue_btn.get_attribute("aria-label")) or ""
    m = re.search(r"with\s+(\d+)\s+seat", lbl, re.IGNORECASE)
    return int(m.group(1)) if m else 0


async def select_and_verify_all_seats(
    page, seat_map, chosen_seats: list[str], seat_locked: asyncio.Event
) -> object:
    """
    Click every seat in chosen_seats, confirm server hold, audit for any bounced or
    sniped seat, and refuse to proceed unless ALL intended seats are confirmed held.
    """
    continue_btn = page.locator(
        "div[aria-label='Booking summary'] button[aria-label^='Proceed to checkout']"
    ).first
    await continue_btn.wait_for(state="visible", timeout=15000)

    expected = len(chosen_seats)

    async def audit_seats() -> tuple[int, list[str], list[str]]:
        count = await get_summary_seat_count(continue_btn)
        unselected, sold = [], []
        for sid in chosen_seats:
            s_btn = seat_map.locator(f"button[data-seat-id='{sid}']").first
            st = ((await s_btn.get_attribute("data-seat-state")) or "").lower()
            status = ((await s_btn.get_attribute("data-status")) or "").lower()
            if st == "sold" or status == "booked":
                sold.append(sid)
            elif st == "available":
                unselected.append(sid)
        return count, unselected, sold

    # 1. Click each seat one by one and confirm it leaves 'available' state
    for sid in chosen_seats:
        s_btn = seat_map.locator(f"button[data-seat-id='{sid}']").first
        for try_click in range(1, 3):
            await s_btn.scroll_into_view_if_needed()
            await s_btn.click()
            await asyncio.sleep(0.7)
            state = ((await s_btn.get_attribute("data-seat-state")) or "").lower()
            status = ((await s_btn.get_attribute("data-status")) or "").lower()
            if state == "sold" or status == "booked":
                raise RuntimeError(f"Seat {sid} was sniped (sold/booked) mid-selection.")
            if state != "available":
                break
            print(
                f"  [Seats] {sid} still 'available' after click {try_click} — retrying..."
            )

    # 2. Ensure Turnstile + server lock-seats fired
    try:
        await asyncio.wait_for(seat_locked.wait(), timeout=8.0)
    except asyncio.TimeoutError:
        print("  [Turnstile] No lock yet — retrying checkbox once...")
        await click_turnstile_checkbox(page, attempt=2)
        await asyncio.wait_for(seat_locked.wait(), timeout=12.0)

    await asyncio.sleep(1.5)

    # 3. Strict audit loop (catches bounced or sniped seats)
    for audit_round in range(1, 4):
        actual_count, unselected, sold = await audit_seats()
        if sold:
            raise RuntimeError(
                f"Seat(s) {', '.join(sold)} became sold/booked during hold. Aborting partial booking."
            )

        if actual_count == expected and not unselected and await continue_btn.is_enabled():
            lbl = (await continue_btn.get_attribute("aria-label")) or ""
            print(f"  [Seats] ✅ Verified ALL {expected}/{expected} seats locked: '{lbl}'")
            return continue_btn

        if unselected:
            print(
                f"  [Seats] Audit {audit_round}/3: {actual_count}/{expected} selected; "
                f"re-clicking missed seat(s): {', '.join(unselected)}"
            )
            seat_locked.clear()
            for sid in unselected:
                s_btn = seat_map.locator(f"button[data-seat-id='{sid}']").first
                await s_btn.scroll_into_view_if_needed()
                await s_btn.click()
                await asyncio.sleep(0.8)
            try:
                await asyncio.wait_for(seat_locked.wait(), timeout=6.0)
            except asyncio.TimeoutError:
                pass
            await asyncio.sleep(1.2)
        else:
            await asyncio.sleep(1.0)

    # 4. Authoritative final check before allowing checkout
    final_count, final_unselected, final_sold = await audit_seats()
    final_lbl = (await continue_btn.get_attribute("aria-label")) or ""
    if (
        final_sold
        or final_unselected
        or final_count != expected
        or not await continue_btn.is_enabled()
    ):
        raise RuntimeError(
            f"Final seat verification failed — locked={final_count}/{expected}, "
            f"unselected={final_unselected}, sold={final_sold}, button='{final_lbl}'. "
            "Aborting to prevent partial/wrong booking."
        )

    print(f"  [Seats] ✅ Verified ALL {expected}/{expected} seats locked: '{final_lbl}'")
    return continue_btn


async def complete_checkout_and_capture_qr(
    page, phone_number: str, qr_path: str
) -> tuple[bytes, str, str]:
    bangla_qr = (
        page.get_by_role("radiogroup", name="Payment method")
        .get_by_role("radio", name="Bangla QR")
        .first
    )
    await bangla_qr.wait_for(state="visible", timeout=15000)
    await bangla_qr.scroll_into_view_if_needed()
    if await bangla_qr.get_attribute("aria-checked") != "true":
        await bangla_qr.click()

    terms_cb = page.locator("#tenant-terms-accept")
    await terms_cb.wait_for(state="visible", timeout=10000)
    if not await terms_cb.is_checked():
        await terms_cb.check()

    phone_input = page.locator("#tenant-checkout-phone")
    await phone_input.wait_for(state="visible", timeout=10000)
    print(f"  [Checkout] Entering phone: {phone_number}")
    await phone_input.fill(phone_number)
    await asyncio.sleep(0.3)
    if await phone_input.get_attribute("aria-invalid") == "true":
        raise ValueError(f"Checkout rejected phone number: {phone_number}")

    pay_btn = page.locator("button[type='button'][aria-label^='Pay ']").first
    await pay_btn.wait_for(state="visible", timeout=10000)
    for _ in range(20):
        if await pay_btn.is_enabled():
            break
        await asyncio.sleep(0.5)
    else:
        raise TimeoutError("Pay button remained disabled.")

    pay_label = (await pay_btn.get_attribute("aria-label")) or (
        await pay_btn.inner_text()
    )
    amount_str = pay_label.replace("Pay", "").strip()

    await dismiss_install_popup(page)
    await pay_btn.scroll_into_view_if_needed()
    print(f"  [Checkout] Clicking '{pay_label.strip()}'...")
    await pay_btn.click()

    await page.wait_for_url(
        lambda u: "/payment/return" in u, wait_until="domcontentloaded", timeout=30000
    )
    payment_url = page.url

    qr_svg = page.locator("svg[data-testid='qr-code-svg']").first
    await qr_svg.wait_for(state="visible", timeout=25000)
    qr_wrapper = page.locator("div[aria-label='Bangla QR code for this payment']").first
    target_el = (
        qr_wrapper
        if (await qr_wrapper.count() > 0 and await qr_wrapper.is_visible())
        else qr_svg
    )
    await target_el.scroll_into_view_if_needed()
    await asyncio.sleep(0.8)
    qr_bytes = await target_el.screenshot(path=qr_path)
    return qr_bytes, amount_str, payment_url


async def book_single_profile(
    context,
    url: str,
    profile_key: str,
    cfg: dict,
    movie_name: str,
    idx: int,
    total: int,
    catalog: dict,
) -> None:
    tag = f"[{idx}/{total}] {cfg['label']}"
    print(f"\n🎟️ Starting {tag} | Phone: {cfg['phone']}")

    page = (
        context.pages[0] if (idx == 1 and context.pages) else await context.new_page()
    )
    await page.bring_to_front()

    seat_locked = asyncio.Event()
    shows_ready = asyncio.Event()
    if catalog["shows"]:
        shows_ready.set()
    show_info: dict = {}

    async def on_response(resp) -> None:
        r_url = resp.url
        if "lock-seats" in r_url:
            if resp.status == 200:
                seat_locked.set()
            else:
                try:
                    err = (await resp.text())[:200]
                except Exception:
                    err = ""
                print(f"  [NET {resp.status}] lock-seats rejected: {err}")
            return

        if resp.status != 200 or "api.kichole.com" not in r_url:
            return

        try:
            if "/catalog/api/venues" in r_url and not catalog["venues"]:
                for v in await resp.json():
                    catalog["venues"][v["id"]] = (v.get("name") or {}).get("en") or ""
            elif "/catalog/api/halls" in r_url and not catalog["halls"]:
                for h in await resp.json():
                    catalog["halls"][h["id"]] = h
            elif "/inventory/api/shows?" in r_url:
                data = await resp.json()
                if isinstance(data, list) and data:
                    catalog["shows"] = data
                    raw_hdrs = await resp.request.all_headers()
                    skip = {"host", "content-length", "connection", "accept-encoding"}
                    catalog["headers"] = {
                        k: v
                        for k, v in raw_hdrs.items()
                        if not k.startswith(":") and k.lower() not in skip
                    }
                    shows_ready.set()
        except Exception:
            pass

    page.on("response", lambda r: asyncio.create_task(on_response(r)))

    try:
        if not catalog["shows"]:
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            try:
                await asyncio.wait_for(shows_ready.wait(), timeout=8.0)
                await asyncio.sleep(0.5)
            except asyncio.TimeoutError:
                pass

        show_info = await prescan_best_showtime(catalog, cfg) or {}
        if show_info.get("seats_url"):
            await page.goto(
                show_info["seats_url"], wait_until="domcontentloaded", timeout=45000
            )
        else:
            if page.url == "about:blank" or "/movies/" not in page.url:
                await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            show_info = await select_showtime_dom(page, cfg)

        print("  [Turnstile] Waiting 5s to settle...")
        await asyncio.sleep(5)
        await click_turnstile_checkbox(page, attempt=1)
        await asyncio.sleep(4)

        # Read live DOM seats using exact data-seat-id (preserves E07 / M09 leading zeros)
        seat_map = page.locator("section#seat-map")
        await seat_map.wait_for(state="visible", timeout=20000)
        avail_locs = seat_map.locator(
            "button[data-seat-state='available'][data-status='available']"
        )
        avail_ids = [
            (await avail_locs.nth(i).get_attribute("data-seat-id") or "").strip()
            for i in range(await avail_locs.count())
        ]
        chosen_seats, tier = evaluate_seats(avail_ids, cfg, show_info.get("hall", ""))
        if not chosen_seats:
            raise RuntimeError(
                f"Could not find {cfg['seat_count']} contiguous seat(s) on seat map."
            )
        print(f"  [Seats] Targeting (tier {tier}): {', '.join(chosen_seats)}")

        seat_locked.clear()
        continue_btn = await select_and_verify_all_seats(
            page, seat_map, chosen_seats, seat_locked
        )

        await dismiss_install_popup(page)
        seats_url = page.url
        await continue_btn.click()
        await page.wait_for_url(
            lambda u: u != seats_url, wait_until="domcontentloaded", timeout=20000
        )

        if "/login" in page.url:
            raise RuntimeError("Redirected to /login — KC_SESSION cookie expired.")
        if "/checkout" not in page.url:
            raise RuntimeError(f"Unexpected redirect: {page.url}")

        qr_filename = f"bangla_qr_{profile_key}.png"
        qr_path = os.path.abspath(f"./{qr_filename}")
        qr_bytes, amount_str, payment_url = await complete_checkout_and_capture_qr(
            page, cfg["phone"], qr_path
        )

        caption = (
            f"🎟️ {tag} — SCAN BANGLA QR TO PAY\n\n"
            f"🎬 Movie: {movie_name}\n"
            f"📅 Date: {show_info['date']}\n"
            f"🕒 Showtime: {show_info['showtime']}\n"
            f"📍 Branch: {show_info['branch']}\n"
            f"🏛️ Hall: {show_info['hall']}\n"
            f"💺 Seat(s): {', '.join(chosen_seats)}\n"
            f"💳 Amount: {amount_str}\n"
            f"📱 E-Ticket Phone: {cfg['phone']}\n\n"
            f"⏳ Pay within ~10 min before hold expires.\n"
            f"🔗 {payment_url}"
        )
        sent = await dm_photo(qr_bytes, caption, qr_filename)
        if sent:
            print(f"✅ Completed {tag} (QR sent to Telegram)!")
        else:
            print(f"⚠️ {tag}: QR saved locally ({qr_path}), but Telegram photo DM failed!")
            await dm_text(f"⚠️ QR photo upload failed — scan on laptop or use link:\n\n{caption}")

    except Exception as e:
        print(f"❌ {tag} stopped: {e}")
        fallback_url = show_info.get("seats_url") or url
        await dm_text(
            f"⚠️ {tag} NEEDS MANUAL TAP ({movie_name})\n"
            f"Reason: {e}\n"
            f"📅 {show_info.get('date', 'N/A')} | {show_info.get('showtime', 'N/A')}\n"
            f"📍 {show_info.get('branch', 'N/A')}\n"
            f"📱 Phone to use: {cfg['phone']}\n\n"
            f"👉 Direct Seat Map: {fallback_url}"
        )


async def run_auto_booking(target_url: str | None = None) -> None:
    url = (target_url or TARGET_URL).strip()
    if not url:
        raise ValueError("Missing TARGET_URL.")

    for p_key in PROFILE_QUEUE:
        if p_key not in PROFILES:
            raise ValueError(f"Unknown profile '{p_key}'. Valid: {list(PROFILES)}")
        if not PROFILES[p_key]["phone"]:
            raise ValueError(f"Missing phone number in .env for profile '{p_key}'.")

    movie_name = (
        (urlparse(url).path.strip("/").split("/")[-1] or "movie")
        .replace("-", " ")
        .title()
    )
    cookies = build_cookies()
    channel, exe_path = detect_browser()

    async with async_playwright() as p:
        launch_kwargs = {
            "user_data_dir": PROFILE_DIR,
            "headless": HEADLESS,
            "no_viewport": True,
            "locale": "en-US",
            "args": ["--start-maximized", "--disable-notifications"],
        }
        if channel:
            launch_kwargs["channel"] = channel
        elif exe_path:
            launch_kwargs["executable_path"] = exe_path
        if not USING_PATCHRIGHT:
            launch_kwargs["args"].append(
                "--disable-blink-features=AutomationControlled"
            )

        context = await p.chromium.launch_persistent_context(**launch_kwargs)
        await context.add_cookies(cookies)

        catalog = {"venues": {}, "halls": {}, "shows": [], "headers": {}}

        try:
            total = len(PROFILE_QUEUE)
            for idx, profile_key in enumerate(PROFILE_QUEUE, start=1):
                await book_single_profile(
                    context,
                    url,
                    profile_key,
                    PROFILES[profile_key],
                    movie_name,
                    idx,
                    total,
                    catalog,
                )

            if not HEADLESS:
                print(
                    f"\n[Done] 🖥️ Keeping Brave open for {KEEP_OPEN_SECONDS // 60}m "
                    "(both QR tabs open — close Brave or press Ctrl+C when paid)."
                )
                for _ in range(KEEP_OPEN_SECONDS):
                    if not context.pages or all(pg.is_closed() for pg in context.pages):
                        break
                    await asyncio.sleep(1)
        finally:
            try:
                await context.close()
            except Exception:
                pass


if __name__ == "__main__":
    asyncio.run(run_auto_booking())
