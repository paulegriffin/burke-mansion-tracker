#!/usr/bin/env python3
"""
Burke Mansion Macon — Room Occupancy Tracker
Runs daily via GitHub Actions. Saves availability to burke_mansion_occupancy_log.csv
and nightly prices to burke_mansion_prices.csv
in the repo root, which is then committed and served to the dashboard.
"""

from __future__ import annotations

import asyncio
import csv
import html as htmllib
import os
import random
import re
import sys
import traceback
from datetime import date, timedelta
from pathlib import Path

# ---------------------------------------------------------------------------
# Room definitions
# ---------------------------------------------------------------------------
ROOMS = [
    {"name": "The Heirloom Suite",           "url": "https://www.burkemansionmacon.com/rooms/room-1"},
    {"name": "The Veranda Suite",             "url": "https://www.burkemansionmacon.com/rooms/room-2"},
    {"name": "Sweet Georgia Suite",           "url": "https://www.burkemansionmacon.com/rooms/room-3"},
    {"name": "The Front Porch Room",          "url": "https://www.burkemansionmacon.com/rooms/room-4"},
    {"name": "Cherry Blossom Carriage House", "url": "https://www.burkemansionmacon.com/rooms/room-5"},
    {"name": "Capricorn Suite",               "url": "https://www.burkemansionmacon.com/rooms/room-6"},
    {"name": "The Camellia Room",             "url": "https://www.burkemansionmacon.com/rooms/the-camellia-room"},
    {"name": "The Magnolia Manor Suite",      "url": "https://www.burkemansionmacon.com/rooms/the-magnolia-manor-suite"},
]

ROOM_RATES = {
    "The Heirloom Suite": 215,
    "The Veranda Suite": 250,
    "Sweet Georgia Suite": 275,
    "The Front Porch Room": 250,
    "Cherry Blossom Carriage House": 450,
    "Capricorn Suite": 250,
    "The Camellia Room": 275,
    "The Magnolia Manor Suite": 250,
}

TAX_RATE    = 0.16
NIGHTLY_FEE = 8.00

SCRIPT_DIR  = Path(__file__).parent.resolve()
CSV_LOG     = SCRIPT_DIR / "burke_mansion_occupancy_log.csv"
TODAY_STR   = date.today().isoformat()
CSV_HEADERS = ["snapshot_date", "room", "date", "status"]

# --- Price scraping -------------------------------------------------------
PRICE_LOG      = SCRIPT_DIR / "burke_mansion_prices.csv"
PRICE_DEBUG    = SCRIPT_DIR / "price_debug.txt"   # overwritten each run; helps verify parsing
PRICE_HEADERS  = ["snapshot_date", "room", "date", "price"]
AVAIL_MONTHS_AHEAD = 6          # availability: current month + this many months forward
PRICE_MONTHS_AHEAD = 2          # current month + this many months forward
PRICE_ROOM_TIME_LIMIT = 420     # seconds per room, safety cap
MAX_CONSECUTIVE_FAILS = 4

DELAY_MIN = 2
DELAY_MAX = 4


def parse_calendar_html(raw_html: str) -> dict[str, str]:
    content = htmllib.unescape(raw_html)
    td_re = re.compile(r'<td\b([^>]*\bdata-day="([^"]+)"[^>]*)>', re.DOTALL)
    seen: dict[str, str] = {}
    for m in td_re.finditer(content):
        attrs_block = m.group(1)
        day_str     = m.group(2)
        if 'data-outside="true"' in attrs_block: continue
        if 'data-hidden="true"'  in attrs_block: continue
        if day_str in seen: continue
        seen[day_str] = "Booked" if 'data-disabled="true"' in attrs_block else "Available"
    return seen


async def collect_future_months(page, first_html: str) -> dict[str, str]:
    """Page the booking calendar forward and merge every month shown."""
    merged = dict(parse_calendar_html(first_html))
    for _ in range(AVAIL_MONTHS_AHEAD):
        btn = page.locator('button[aria-label*="next" i], button[name="next-month"], .rdp-button_next').first
        try:
            if not await btn.count():
                break
            await btn.click(timeout=3000)
            await page.wait_for_timeout(500)
        except Exception:
            break
        for d, st in parse_calendar_html(await page.content()).items():
            merged.setdefault(d, st)
    # Drop months beyond the window and months that look "not open yet"
    # (every day disabled, 2+ months out) so they are not mistaken for bookings.
    today = date.today()
    base = today.year * 12 + today.month
    by_month: dict[str, list[str]] = {}
    for d in merged:
        by_month.setdefault(d[:7], []).append(d)
    out = {}
    for ym, days in by_month.items():
        y, m = int(ym[:4]), int(ym[5:7])
        off = y * 12 + m - base
        if off > AVAIL_MONTHS_AHEAD:
            continue
        if off >= 2 and all(merged[d] == "Booked" for d in days):
            continue
        for d in days:
            out[d] = merged[d]
    return out


async def fetch_page_html(page, url: str) -> str:
    await page.goto(url, wait_until="networkidle", timeout=60_000)
    try:
        await page.wait_for_selector('[data-day]', timeout=10_000)
    except Exception:
        await page.wait_for_load_state("domcontentloaded")
    return await page.content()


def ensure_csv_header():
    if not CSV_LOG.exists():
        with open(CSV_LOG, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(CSV_HEADERS)


def append_rows(rows: list[list]):
    with open(CSV_LOG, "a", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows(rows)


def load_prior_statuses(snapshot_date: str) -> dict[tuple[str, str], str]:
    if not CSV_LOG.exists():
        return {}
    rows = []
    with open(CSV_LOG, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if row.get("snapshot_date", "") < snapshot_date:
                rows.append(row)
    corrected: dict[tuple[str, str], str] = {}
    for row in sorted(rows, key=lambda r: (r["snapshot_date"], r["room"], r["date"])):
        key = (row["room"], row["date"])
        if row["date"] < row["snapshot_date"]:
            corrected[key] = corrected.get(key, "Available")
        else:
            corrected[key] = row["status"]
    return corrected


def correct_past_dates(room_name, date_map, prior_statuses, snapshot_date):
    corrected = {}
    for stay_date, status in date_map.items():
        if stay_date < snapshot_date:
            corrected[stay_date] = prior_statuses.get((room_name, stay_date), "Available")
        else:
            corrected[stay_date] = status
    return corrected



# ---------------------------------------------------------------------------
# Price scraping: select a 1-night range in the calendar, read the sidebar
# ---------------------------------------------------------------------------
MONEY_RE = re.compile(r"\$\s?([\d,]+(?:\.\d{1,2})?)")


def money_set(text: str) -> set[float]:
    out = set()
    for m in MONEY_RE.finditer(text):
        try:
            out.add(float(m.group(1).replace(",", "")))
        except ValueError:
            pass
    return out


def extract_nightly_price(before: str, after: str) -> float | None:
    """Find the nightly rate in page text that appeared after selecting dates."""
    # 0) the booking sidebar: "Best Available Rate  $215 / NIGHT"
    i = after.find("Best Available Rate")
    if i >= 0:
        m = MONEY_RE.search(after[i:i + 200])
        if m:
            return float(m.group(1).replace(",", ""))
    # 1) explicit "$250.00 x 1 night" style
    m = re.search(r"\$\s?([\d,]+(?:\.\d{1,2})?)\s*(?:x|×|/|per)\s*(?:1\s*)?night", after, re.I)
    if m:
        return float(m.group(1).replace(",", ""))
    # 2) "1 night ... $250"
    m = re.search(r"1\s*night[^$]{0,40}\$\s?([\d,]+(?:\.\d{1,2})?)", after, re.I)
    if m:
        return float(m.group(1).replace(",", ""))
    # 3) first money amount that was not on the page before selecting dates
    new = [v for v in money_set(after) if v not in money_set(before)]
    if new:
        # the lowest new amount is normally the pre-tax nightly subtotal
        return min(new)
    return None


def cell_sel(day_str: str) -> str:
    # only the real, visible cell (the calendar also holds hidden "outside month" duplicates)
    return f'td[data-day="{day_str}"]:not([data-hidden="true"]):not([data-outside="true"])'


async def day_button(page, day_str: str):
    return page.locator(cell_sel(day_str) + " button").first


async def visible_range(page):
    days = await page.locator('td[data-day]:not([data-hidden="true"]):not([data-outside="true"])').evaluate_all(
        "els => els.map(e => e.getAttribute('data-day'))")
    return (min(days), max(days)) if days else (None, None)


async def ensure_day_visible(page, day_str: str) -> bool:
    """Page the calendar forward/back until the given day is shown."""
    for _ in range(8):
        if await page.locator(cell_sel(day_str)).count():
            return True
        lo, hi = await visible_range(page)
        if lo is None:
            return False
        if day_str > hi:
            btn = page.locator('button[aria-label*="next" i], button[name="next-month"], .rdp-button_next').first
        else:
            btn = page.locator('button[aria-label*="previous" i], button[name="previous-month"], .rdp-button_previous').first
        if not await btn.count():
            return False
        try:
            await btn.click(timeout=3000)
        except Exception:
            return False
        await page.wait_for_timeout(500)
    return False


async def scrape_prices_for_room(page, room, avail_map, dbg):
    """avail_map: {date: status} from today's availability scrape."""
    today = date.today()
    horizon = today + timedelta(days=31 * (PRICE_MONTHS_AHEAD + 1))
    targets = []
    for d, s in sorted(avail_map.items()):
        dd = date.fromisoformat(d)
        if s != "Available" or dd <= today or dd > horizon:
            continue
        # keep only months within window
        if (dd.year * 12 + dd.month) - (today.year * 12 + today.month) > PRICE_MONTHS_AHEAD:
            continue
        nxt = (dd + timedelta(days=1)).isoformat()
        targets.append((d, nxt))

    dbg.append(f"  targets: {len(targets)} available dates in window")
    await fetch_page_html(page, room["url"])   # same loader the availability scrape uses
    try:
        await page.wait_for_selector("td[data-day]", state="attached", timeout=25_000)
    except Exception:
        body = re.sub(r"\s+", " ", await page.inner_text("body"))[:500]
        dbg.append(f"  calendar td[data-day] not found. url={page.url} frames={len(page.frames)} text: {body}")
        if room["name"] == ROOMS[0]["name"]:
            try:
                await page.screenshot(path=str(SCRIPT_DIR / "price_debug_page.png"), full_page=True)
            except Exception:
                pass
        return []
    n_cells = await page.locator("td[data-day]").count()
    dbg.append(f"  calendar cells found: {n_cells}; visible range: {await visible_range(page)}")
    if targets:
        try:
            sample = await page.locator(f'td[data-day="{targets[0][0]}"]').first.evaluate("e => e.outerHTML", timeout=3000)
            dbg.append(f"  first target cell HTML: {sample[:300]}")
        except Exception:
            dbg.append(f"  first target {targets[0][0]}: cell not in calendar")
        if room["name"] == ROOMS[0]["name"]:
            try:
                await page.screenshot(path=str(SCRIPT_DIR / "price_debug_page.png"), full_page=True)
            except Exception:
                pass

    results, fails, start = [], 0, asyncio.get_event_loop().time()
    for d, nxt in targets:
        if asyncio.get_event_loop().time() - start > PRICE_ROOM_TIME_LIMIT or fails >= MAX_CONSECUTIVE_FAILS:
            dbg.append(f"  stopped early at {d} (fails={fails})")
            break
        try:
            before = await page.inner_text("body")
            if not await ensure_day_visible(page, d):
                dbg.append(f"  {d}: day cell not visible/navigable (skipped)")
                continue
            await (await day_button(page, d)).click(timeout=4000)
            if not await ensure_day_visible(page, nxt):
                dbg.append(f"  {d}: checkout day {nxt} not selectable (skipped)")
                continue
            await (await day_button(page, nxt)).click(timeout=4000)
            await page.wait_for_timeout(1200)
            after = await page.inner_text("body")
            if not results and room["name"] == ROOMS[0]["name"] and not any("after-click" in x for x in dbg):
                dbg.append("  after-click text: " + re.sub(r"\s+", " ", after)[:900])
                try:
                    await page.screenshot(path=str(SCRIPT_DIR / "price_debug_after_click.png"), full_page=True)
                except Exception:
                    pass
            d1, d2 = date.fromisoformat(d), date.fromisoformat(nxt)
            label = f"{d1:%b} {d1.day}, {d1.year}"
            if label not in after:
                fails += 1
                dbg.append(f"  {d}: sidebar did not switch to the selected dates (no '{label}')")
                continue
            price = extract_nightly_price(before, after)
            base = ROOM_RATES.get(room["name"], 0)
            if price is None or (base and not (0.4 * base <= price <= 3 * base)):
                fails += 1
                dbg.append(f"  {d}: no usable price (got {price})")
                if len(dbg) < 40:
                    snippet = re.sub(r"\s+", " ", after)[:600]
                    dbg.append(f"    page text: {snippet}")
                continue
            fails = 0
            results.append([TODAY_STR, room["name"], d, f"{price:.2f}"])
            await asyncio.sleep(random.uniform(0.6, 1.2))
        except Exception as exc:
            fails += 1
            dbg.append(f"  {d}: error {exc}")
    return results


async def scrape_all_prices(context, availability_by_room):
    dbg = [f"Price scrape {TODAY_STR}"]
    if not PRICE_LOG.exists():
        with open(PRICE_LOG, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(PRICE_HEADERS)
    page = context.pages[0] if context.pages else await context.new_page()
    for room in ROOMS:
        name = room["name"]
        dbg.append(f"{name}:")
        try:
            rows = await scrape_prices_for_room(page, room, availability_by_room.get(name, {}), dbg)
            if rows:
                with open(PRICE_LOG, "a", newline="", encoding="utf-8") as f:
                    csv.writer(f).writerows(rows)
            dbg.append(f"  saved {len(rows)} prices")
            print(f"  prices {name}: {len(rows)}")
        except Exception as exc:
            dbg.append(f"  ROOM ERROR {exc}")
            print(f"  price error {name}: {exc}")
        await asyncio.sleep(random.uniform(DELAY_MIN, DELAY_MAX))
    PRICE_DEBUG.write_text("\n".join(dbg), encoding="utf-8")


async def main():
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        print("ERROR: playwright not installed. Run: pip install playwright && playwright install chromium")
        sys.exit(1)

    print(f"Burke Mansion Tracker — {TODAY_STR}")
    ensure_csv_header()
    prior_statuses = load_prior_statuses(TODAY_STR)
    availability_by_room: dict[str, dict[str, str]] = {}

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        context = await browser.new_context(
            user_agent=(
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1280, "height": 900},
        )
        page = await context.new_page()

        for i, room in enumerate(ROOMS):
            room_name = room["name"]
            room_url  = room["url"]
            print(f"[{i+1}/{len(ROOMS)}] {room_name}")
            try:
                html_content = await fetch_page_html(page, room_url)
                date_map = await collect_future_months(page, html_content)
                date_map = correct_past_dates(room_name, date_map, prior_statuses, TODAY_STR)
                availability_by_room[room_name] = date_map
                if not date_map:
                    print(f"  WARNING: No dates found.")
                else:
                    rows = [[TODAY_STR, room_name, d, s] for d, s in sorted(date_map.items())]
                    append_rows(rows)
                    booked = sum(1 for s in date_map.values() if s == "Booked")
                    print(f"  {len(date_map)} dates — {booked} booked")
            except Exception as exc:
                print(f"  ERROR: {exc}")
                traceback.print_exc()

            if i < len(ROOMS) - 1:
                await asyncio.sleep(random.uniform(DELAY_MIN, DELAY_MAX))

        # Prices are best-effort: a failure here never affects availability data.
        try:
            print("\nScraping prices…")
            await scrape_all_prices(context, availability_by_room)
        except Exception as exc:
            print(f"Price scrape failed (availability data is safe): {exc}")
            traceback.print_exc()

        await browser.close()

    print(f"\nDone. CSV saved to {CSV_LOG}")


if __name__ == "__main__":
    asyncio.run(main())
