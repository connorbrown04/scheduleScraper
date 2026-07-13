"""
Starbucks Schedule → Google Calendar Sync
==========================================
Logs into the JDA/WFM portal, scrapes all available weeks of your schedule,
then upserts those shifts into Google Calendar (create new, update changed,
skip identical).

Optionally lists available shifts offered by other partners at stores you
care about (configured in settings.json).

Usage:
    python sync_schedule.py                  # headless sync
    python sync_schedule.py --headed         # visible browser (debug)
    python sync_schedule.py --shifts-only    # only print available shifts, no calendar sync
"""

import argparse
import json
import os
import re
import sys
import requests
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
import pickle

# ── Config ────────────────────────────────────────────────────────────────────

load_dotenv()

EMPLOYEE_ID = os.getenv("STARBUCKS_EMPLOYEE_ID", "")
PORTAL_URL  = (
    "https://starbucks-wfmr.jdadelivers.com/retail/portal"
    "?siteId=69586"
    "#Partner-Self-Service-MeZVjkkVQXSIxAIfoPKGvA/wfmess-myschedule////"
)
CALENDAR_ID = os.getenv("GOOGLE_CALENDAR_ID", "primary")

SETTINGS_FILE = "settings.json"
TOKEN_FILE    = "token.pickle"
CREDS_FILE    = "credentials.json"

SCOPES  = ["https://www.googleapis.com/auth/calendar"]
DAY_ABBR = {"Mon": 0, "Tue": 1, "Wed": 2, "Thu": 3, "Fri": 4, "Sat": 5, "Sun": 6}


def fmt_time(dt: datetime) -> str:
    """Format a time without a leading zero, cross-platform (Win uses %#I, Unix uses %-I)."""
    try:
        return dt.strftime("%-I:%M %p")
    except ValueError:
        return dt.strftime("%#I:%M %p")


def fmt_day(d: date) -> str:
    """Format 'Weekday, Month Day' without a leading zero on the day, cross-platform."""
    try:
        return d.strftime("%A, %B %-d")
    except ValueError:
        return d.strftime("%A, %B %#d")


def load_settings() -> dict:
    if not os.path.exists(SETTINGS_FILE):
        print(f"ERROR: {SETTINGS_FILE} not found.")
        sys.exit(1)
    with open(SETTINGS_FILE) as f:
        return json.load(f)


# ── Google Calendar auth ──────────────────────────────────────────────────────

def get_google_service(allow_interactive: bool = True):
    creds = None
    if os.path.exists(TOKEN_FILE):
        with open(TOKEN_FILE, "rb") as f:
            creds = pickle.load(f)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except Exception as e:
                # Refresh token itself is dead (revoked, 6mo+ inactivity,
                # security event, or — if the OAuth consent screen is still
                # in "Testing" mode in Google Cloud Console — simply 7 days
                # old). No amount of retrying fixes this; only a fresh
                # interactive consent will.
                print(f"Stored token could not be refreshed ({e.__class__.__name__}: {e}).")
                os.remove(TOKEN_FILE)
                creds = None
        else:
            # Invalid creds with no usable refresh_token (e.g. an old token
            # saved without offline access, or scopes changed). Don't try to
            # limp along on it — force a clean re-auth.
            creds = None

    if creds is None:
        if not allow_interactive:
            print("=" * 60)
            print("ERROR: Google Calendar auth needs to be redone, but this")
            print("run is unattended (--no-interactive) so I can't open a")
            print("browser for you to approve it.")
            print()
            print("Run this once manually to fix it:")
            print("    python sync_schedule.py --reauth")
            print()
            print("If this keeps happening every ~7 days, your OAuth consent")
            print("screen in Google Cloud Console is probably still in")
            print("'Testing' mode — publish it to Production so refresh")
            print("tokens stop expiring on a timer. See README.")
            print("=" * 60)
            sys.exit(2)

        if not os.path.exists(CREDS_FILE):
            print(f"ERROR: {CREDS_FILE} not found.")
            print("Download it from Google Cloud Console → APIs & Services → Credentials.")
            sys.exit(1)
        flow = InstalledAppFlow.from_client_secrets_file(CREDS_FILE, SCOPES)
        creds = flow.run_local_server(port=0)

    with open(TOKEN_FILE, "wb") as f:
        pickle.dump(creds, f)

    return build("calendar", "v3", credentials=creds)


# ── Date / time helpers ───────────────────────────────────────────────────────

def parse_week_date(value: str) -> date | None:
    """Parse the hidden date field value e.g. '06/29/2026' → date(2026,6,29)."""
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(value.strip(), fmt).date()
        except ValueError:
            continue
    return None


def parse_full_date(text: str) -> date | None:
    """
    Parse a date string like 'Tue 06/30/2026' or 'Tue 06/30/26' from the
    available-shifts table, which helpfully includes the full year.
    """
    m = re.search(r"(\d{1,2})[/\-](\d{1,2})[/\-](\d{2,4})", text)
    if not m:
        return None
    month, day, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if year < 100:
        year += 2000
    return date(year, month, day)


def parse_time(text: str, ref_date: date, local_tz: ZoneInfo) -> datetime | None:
    """Parse '06:15 am' → tz-aware datetime on ref_date."""
    text = text.strip().upper().replace(" ", "")
    try:
        t = datetime.strptime(text, "%I:%M%p").time()
        return datetime.combine(ref_date, t, tzinfo=local_tz)
    except ValueError:
        return None


def shift_date_for_day(week_anchor: date, day_abbr: str, day_num: int) -> date:
    """
    Map a column header (e.g. day_abbr='Mon', day_num=6) to a calendar date,
    given the anchor date shown in the portal's date field.
    """
    monday = week_anchor - timedelta(days=week_anchor.weekday())
    weekday_offset = DAY_ABBR.get(day_abbr)

    if weekday_offset is not None:
        candidate = monday + timedelta(days=weekday_offset)
        if candidate.day == day_num:
            return candidate
        # Month-boundary correction
        for delta in [-7, 7]:
            alt = candidate + timedelta(days=delta)
            if alt.day == day_num:
                return alt
        return candidate

    # Fallback: scan the week for a matching day number
    for delta in range(7):
        candidate = monday + timedelta(days=delta)
        if candidate.day == day_num:
            return candidate
    return monday


# ── Playwright helpers ────────────────────────────────────────────────────────

def get_schedule_frame(page):
    """Return the schedule iframe Frame, or None."""
    for frame in page.frames:
        if frame is page.main_frame:
            continue
        if "wfmess" in (frame.name or "") or "myschedule" in (frame.url or ""):
            return frame
    non_main = [f for f in page.frames if f is not page.main_frame]
    return non_main[0] if non_main else None


def login_and_navigate(page, ntfy_URL = None):
    """Handle login + 2FA and wait for the schedule iframe to appear."""
    print("Navigating to portal…")
    page.goto(PORTAL_URL, wait_until="networkidle", timeout=60_000)

    # ── Employee ID ───────────────────────────────────────────────────────────
    print("Logging in…")
    employee_id_sel = "#ContentPlaceHolder1_MFALoginControl1_UserIDView_txtUserid"
    try:
        page.wait_for_selector(employee_id_sel, timeout=20_000)
    except PWTimeout:
        print("ERROR: Login page did not appear. Run with --headed to debug.")
        return False

    page.fill(employee_id_sel, EMPLOYEE_ID)
    page.click("#ContentPlaceHolder1_MFALoginControl1_UserIDView_btnSubmit")
    page.wait_for_load_state("networkidle", timeout=30_000)

    # ── 2FA: symbol/letter challenge ──────────────────────────────────────────
    symbol_sel = "#ContentPlaceHolder1_MFALoginControl1_AcceptDenyWaitingView_lblSymbol"
    try:
        page.wait_for_selector(symbol_sel, timeout=10_000)
        symbol = page.inner_text(symbol_sel).strip()
        if ntfy_URL:
            send_notification(f"-> {symbol} <-", ntfy_URL, title="Starbucks 2FA Symbol", priority="urgent")
        print("\n" + "=" * 50)
        print(f"2FA: The symbol on screen is:  {symbol}")
        print("Open the push notification on your phone and enter this symbol.")
        print("Waiting up to 90 seconds…")
        page.wait_for_selector(symbol_sel, state="hidden", timeout=90_000)
        page.wait_for_load_state("networkidle", timeout=15_000)
        print("2FA complete — continuing.")
    except PWTimeout:
        pass  # No 2FA triggered, or already past it

    # ── Wait for schedule iframe ──────────────────────────────────────────────
    print("Waiting for schedule to load…")
    try:
        page.wait_for_selector("iframe#rpIFrame-1024", timeout=25_000)
    except PWTimeout:
        print("WARNING: Could not find schedule iframe by ID — trying fallback.")
    page.wait_for_timeout(3_000)
    return True

def send_notification(message, ntfy_URL, title=None, priority=None):
    headers = {}
    if title:
        headers["Title"] = title
    if priority:
        headers["Priority"] = priority # e.g. "urgent", "high", "default", "low"

    response = requests.post(ntfy_URL, data=message.encode("utf-8"), headers=headers)
    response.raise_for_status()
    print(f"Sent: {message} (status {response.status_code})")

# ── My schedule scraper ───────────────────────────────────────────────────────

def scrape_schedule_and_available_shifts(
    page, local_tz: ZoneInfo, store_ids: list[str], collect_available: bool
) -> tuple[list[dict], list[dict]]:
    """
    Single pass through the available weeks. On each week, scrapes BOTH:
      - "My Schedule" shift blocks
      - the "Available Shifts" tab (if collect_available is True)
    before clicking Next. This avoids needing a separate rewind/reset pass
    for available shifts, and keeps both scrapers reading the exact same
    week at the exact same time.

    Stopping condition: stop after MAX_CONSECUTIVE_EMPTY weeks in a row
    where MY schedule had zero shifts. (My-schedule emptiness is what
    reliably signals "ran past the posted weeks" — available-shifts can
    legitimately be empty at your stores even on weeks that ARE posted,
    so it is not used to decide when to stop.)
    """
    shifts:    list[dict] = []
    available: list[dict] = []
    seen_available_keys: set = set()
    filter_ids = [str(s).strip() for s in store_ids]

    week_num              = 0
    MAX_WEEKS             = 8
    consecutive_empty     = 0
    MAX_CONSECUTIVE_EMPTY = 2   # stop after this many empty my-schedule weeks in a row

    while week_num < MAX_WEEKS:
        frame = get_schedule_frame(page)
        if frame is None:
            print("ERROR: Lost the schedule iframe.")
            break

        page.wait_for_timeout(2_500)

        # ── Read anchor date from the hidden date field ───────────────────────
        week_anchor: date | None = None
        try:
            date_input = frame.query_selector("input#rwfmdatefield-1027-inputEl")
            if date_input:
                raw = date_input.get_attribute("value") or ""
                week_anchor = parse_week_date(raw)
        except Exception:
            pass

        if week_anchor is None:
            today  = date.today()
            monday = today - timedelta(days=today.weekday())
            week_anchor = monday + timedelta(weeks=week_num)
            print(f"  Week {week_num}: could not read date field, using {week_anchor} (estimate)")
        else:
            print(f"  Week {week_num}: date field reports {week_anchor} (may be stale — headers are source of truth)")

        # ── Build column-index → date map directly from header day numbers ─────
        col_dates: dict[int, date] = {}
        try:
            headers = frame.query_selector_all("span.calendar-header")
            header_day_nums = []
            for hdr in headers:
                day_num_el = hdr.query_selector("span.right")
                if day_num_el:
                    try:
                        header_day_nums.append(int(day_num_el.inner_text().strip()))
                    except ValueError:
                        header_day_nums.append(None)
                else:
                    header_day_nums.append(None)

            if header_day_nums and header_day_nums[0] is not None:
                first_day_num = header_day_nums[0]
                monday_date = None
                for month_delta in (0, -1, 1):
                    y, m = week_anchor.year, week_anchor.month + month_delta
                    while m < 1:
                        m += 12
                        y -= 1
                    while m > 12:
                        m -= 12
                        y += 1
                    try:
                        candidate = date(y, m, first_day_num)
                    except ValueError:
                        continue
                    if monday_date is None or abs((candidate - week_anchor).days) < abs((monday_date - week_anchor).days):
                        monday_date = candidate

                if monday_date is not None:
                    for idx, day_num in enumerate(header_day_nums):
                        if day_num is None:
                            continue
                        col_dates[idx] = monday_date + timedelta(days=idx)
                    print(f"    Header-derived week: Monday {monday_date}")
        except Exception as e:
            print(f"    WARNING: Could not parse column headers: {e}")

        # ── Scrape "My Schedule" shift blocks ──────────────────────────────────
        found_this_week = 0
        try:
            shift_divs = frame.query_selector_all("div.shiftdisplay")
            for shift_div in shift_divs:
                shift_date_val: date | None = None
                try:
                    col_index = shift_div.evaluate(
                        """(el) => {
                            let node = el;
                            while (node && node !== document.body) {
                                const cls = node.className || '';
                                const m = cls.match(/gridColumn(\\d+)/);
                                if (m) return parseInt(m[1], 10);
                                node = node.parentElement;
                            }
                            return -1;
                        }"""
                    )
                    if col_index >= 0 and col_index in col_dates:
                        shift_date_val = col_dates[col_index]
                except Exception:
                    pass

                if shift_date_val is None:
                    shift_date_val = week_anchor

                job_segments = shift_div.query_selector_all("div.jobdisplay")
                for seg in job_segments:
                    time_el = seg.query_selector("div.Job-time-ellipsis")
                    if not time_el:
                        continue
                    time_text = time_el.inner_text().strip()

                    job_label = ""
                    try:
                        job_el = seg.query_selector("div.ellipsis")
                        if job_el:
                            job_label = job_el.inner_text().strip()
                    except Exception:
                        pass

                    time_text_up = time_text.upper().replace("–", "-").replace("—", "-")
                    m = re.match(
                        r"(\d{1,2}:\d{2}\s*(?:AM|PM))\s*-\s*(\d{1,2}:\d{2}\s*(?:AM|PM))",
                        time_text_up,
                    )
                    if not m:
                        print(f"    WARNING: Could not parse time '{time_text}' — skipping.")
                        continue

                    start_dt = parse_time(m.group(1), shift_date_val, local_tz)
                    end_dt   = parse_time(m.group(2), shift_date_val, local_tz)
                    if not start_dt or not end_dt:
                        continue
                    if end_dt <= start_dt:
                        end_dt += timedelta(days=1)

                    summary = "Starbucks"
                    if job_label and job_label.lower() not in ("starbucks", ""):
                        summary = f"Starbucks — {job_label}"

                    shifts.append({
                        "date":     shift_date_val,
                        "start_dt": start_dt,
                        "end_dt":   end_dt,
                        "summary":  summary,
                    })
                    found_this_week += 1
                    print(f"    + {shift_date_val} {time_text}"
                          + (f" [{job_label}]" if job_label else ""))

        except Exception as e:
            print(f"    ERROR scraping shifts: {e}")

        print(f"    → {found_this_week} shift(s) found this week.")

        # ── Scrape "Available Shifts" tab for the SAME week ────────────────────
        if collect_available:
            try:
                rows = frame.query_selector_all("#gridview-1078-body tr")
                if not rows:
                    print(f"    → 0 available shift listing(s) this week.")
                else:
                    found_available = 0
                    for row in rows:
                        cells = row.query_selector_all("td")
                        if len(cells) < 5:
                            continue

                        def cell_text(idx):
                            inner = cells[idx].query_selector("div.x-grid-cell-inner")
                            raw   = inner.inner_text() if inner else cells[idx].inner_text()
                            return raw.strip()

                        date_str  = cell_text(0)   # "Tue 06/30/2026"
                        start_str = cell_text(1)   # "06:15 am"
                        end_str   = cell_text(2)   # "02:15 pm"
                        job_str   = cell_text(3)   # "Coverage"
                        site_str  = cell_text(4)   # "61921 - Kingston, Market St"

                        if filter_ids:
                            site_id = site_str.split("-")[0].strip()
                            if site_id not in filter_ids:
                                continue

                        avail_date = parse_full_date(date_str)
                        if not avail_date:
                            continue

                        avail_start = parse_time(start_str, avail_date, local_tz)
                        avail_end   = parse_time(end_str,   avail_date, local_tz)
                        if not avail_start or not avail_end:
                            continue
                        if avail_end <= avail_start:
                            avail_end += timedelta(days=1)

                        key = (avail_date, avail_start, site_str)
                        if key in seen_available_keys:
                            continue
                        seen_available_keys.add(key)

                        available.append({
                            "date":     avail_date,
                            "start_dt": avail_start,
                            "end_dt":   avail_end,
                            "job":      job_str,
                            "store":    site_str,
                        })
                        found_available += 1

                    print(f"    → {found_available} available shift(s) at selected stores this week.")
            except Exception as e:
                print(f"    ERROR scraping available shifts: {e}")

        # ── Stop condition: based on MY SCHEDULE emptiness only ────────────────
        if found_this_week == 0:
            consecutive_empty += 1
            print(f"    (consecutive empty weeks: {consecutive_empty}/{MAX_CONSECUTIVE_EMPTY})")
            if consecutive_empty >= MAX_CONSECUTIVE_EMPTY:
                print(f"  Stopping after {consecutive_empty} consecutive empty weeks.")
                break
        else:
            consecutive_empty = 0

        # ── Click Next Week (#button-1029) ────────────────────────────────────
        next_clicked = False
        for sel in ["a#button-1029", "#button-1029"]:
            try:
                btn = frame.query_selector(sel) or page.query_selector(sel)
                if btn and btn.is_visible():
                    btn.click()
                    page.wait_for_timeout(2_000)
                    next_clicked = True
                    break
            except Exception:
                continue

        if not next_clicked:
            print("  Could not find 'Next Week' button — stopping.")
            break

        week_num += 1

    print(f"\nTotal shifts scraped: {len(shifts)}")
    if collect_available:
        print(f"Total available shift listings collected: {len(available)}")
    return shifts, available


def print_available_shifts(available: list[dict]):
    if not available:
        print("  No available shifts found at your selected stores.")
        return

    # Group by date for readability
    by_date: dict[date, list] = {}
    for s in available:
        by_date.setdefault(s["date"], []).append(s)

    print(f"\n{'='*56}")
    print(f"  AVAILABLE SHIFTS ({len(available)} total)")
    print(f"{'='*56}")
    for d in sorted(by_date):
        print(f"\n  {fmt_day(d)}")
        for s in sorted(by_date[d], key=lambda x: x["start_dt"]):
            start = fmt_time(s["start_dt"])
            end   = fmt_time(s["end_dt"])
            print(f"    {start:>8} – {end:<8}  {s['job']:<14}  {s['store']}")
    print()


# ── Google Calendar upsert ────────────────────────────────────────────────────

def to_rfc3339(dt: datetime) -> str:
    return dt.isoformat()


SEGMENT_KEY_PREFIX = "starbucks-sync-key:"


def segment_key(shift: dict) -> str:
    """
    A stable identifier for a shift *segment* that doesn't depend on its
    time (since the time is exactly what we need to detect changes to).
    Built from the date + job label, e.g. "2026-07-14:Training". If two
    segments share the same date AND job label (e.g. two "Coverage" blocks
    same day), sync_to_calendar pre-computes a "#2", "#3"... suffix override
    to disambiguate them by order of appearance.
    """
    if "_segment_key_override" in shift:
        return shift["_segment_key_override"]
    job = shift.get("summary", "Starbucks").replace("Starbucks — ", "").replace("Starbucks", "").strip()
    job = job or "Shift"
    return f"{shift['date'].isoformat()}:{job}"


def find_existing_event(service, shift: dict, local_tz: ZoneInfo, used_event_ids: set) -> dict | None:
    """
    Find a previously-synced Starbucks event for this shift segment, matched
    via a stable key embedded in the event description (date + job label),
    NOT by start time — since start time is exactly what can change between
    syncs and must not be used to decide identity. used_event_ids prevents
    two different segments in this same run from claiming the same event.
    """
    start_of_day = datetime.combine(shift["date"], datetime.min.time(), tzinfo=local_tz)
    end_of_day   = datetime.combine(shift["date"], datetime.max.time(), tzinfo=local_tz)

    result = service.events().list(
        calendarId=CALENDAR_ID,
        timeMin=to_rfc3339(start_of_day),
        timeMax=to_rfc3339(end_of_day),
        q="Starbucks",
        singleEvents=True,
    ).execute()

    target_key = SEGMENT_KEY_PREFIX + segment_key(shift)

    for ev in result.get("items", []):
        if ev["id"] in used_event_ids:
            continue
        if not ev.get("summary", "").lower().startswith("starbucks"):
            continue
        description = ev.get("description", "")
        if target_key in description:
            return ev

    return None


def build_event_body(shift: dict, local_tz: ZoneInfo) -> dict:
    key = SEGMENT_KEY_PREFIX + segment_key(shift)
    return {
        "summary":     shift["summary"],
        "start":       {"dateTime": to_rfc3339(shift["start_dt"]), "timeZone": str(local_tz)},
        "end":         {"dateTime": to_rfc3339(shift["end_dt"]),   "timeZone": str(local_tz)},
        "description": f"Added by starbucks-schedule-sync\n{key}",
    }


def sync_to_calendar(service, shifts: list[dict], local_tz: ZoneInfo):
    created = updated = skipped = 0
    used_event_ids: set = set()

    # Disambiguate segments that share the same (date, job label) — e.g. two
    # "Coverage" blocks on the same day — by appending an order suffix to
    # their segment key. Segments are processed in scrape order, which
    # matches DOM order (left-to-right within the day's shiftdisplay).
    seen_keys_count: dict[str, int] = {}
    for shift in shifts:
        base_key = segment_key(shift)
        n = seen_keys_count.get(base_key, 0)
        seen_keys_count[base_key] = n + 1
        if n > 0:
            shift["_segment_key_override"] = f"{base_key}#{n + 1}"

    for shift in shifts:
        existing = find_existing_event(service, shift, local_tz, used_event_ids)
        body     = build_event_body(shift, local_tz)

        if existing is None:
            created_ev = service.events().insert(calendarId=CALENDAR_ID, body=body).execute()
            used_event_ids.add(created_ev["id"])
            print(f"  CREATED  {shift['date']}  "
                  f"{fmt_time(shift['start_dt'])} – "
                  f"{fmt_time(shift['end_dt'])}  [{shift['summary']}]")
            created += 1
        else:
            used_event_ids.add(existing["id"])
            ex_start = existing["start"].get("dateTime", "")
            ex_end   = existing["end"].get("dateTime",   "")
            if ex_start == to_rfc3339(shift["start_dt"]) and ex_end == to_rfc3339(shift["end_dt"]):
                print(f"  SKIPPED  {shift['date']}  (no change)")
                skipped += 1
            else:
                service.events().update(
                    calendarId=CALENDAR_ID,
                    eventId=existing["id"],
                    body=body,
                ).execute()
                print(f"  UPDATED  {shift['date']}  "
                      f"{fmt_time(shift['start_dt'])} – "
                      f"{fmt_time(shift['end_dt'])}")
                updated += 1

    print(f"\nDone — {created} created, {updated} updated, {skipped} skipped.")


# ── Entry point ───────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Sync Starbucks schedule to Google Calendar")
    parser.add_argument("--headed",      action="store_true", help="Show browser window (debug mode)")
    parser.add_argument("--shifts-only", action="store_true", help="Only print available shifts, skip calendar sync")
    parser.add_argument("--reauth",      action="store_true", help="Force a fresh interactive Google login (run this manually, not from cron)")
    parser.add_argument("--no-interactive", action="store_true", help="Never open a browser for Google auth; fail fast instead (use this in cron/Task Scheduler)")
    args = parser.parse_args()

    if not EMPLOYEE_ID:
        print("ERROR: Set STARBUCKS_EMPLOYEE_ID in your .env file.")
        sys.exit(1)

    if args.reauth and os.path.exists(TOKEN_FILE):
        os.remove(TOKEN_FILE)

    settings  = load_settings()
    local_tz  = ZoneInfo(settings.get("timezone", "America/New_York"))
    avail_cfg = settings.get("available_shifts", {})
    show_avail = avail_cfg.get("enabled", False)
    store_ids  = avail_cfg.get("store_ids", [])
    ntfy_URL = settings.get("ntfy_URL", None)

    print("=== Starbucks Schedule Sync ===\n")

    # Check/refresh Google auth FIRST, before touching Playwright at all.
    # No point spending 2FA-approval time on the portal if calendar auth is
    # about to fail with no way to recover unattended.
    service = None
    if not args.shifts_only:
        service = get_google_service(allow_interactive=not args.no_interactive)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not args.headed)
        ctx     = browser.new_context()
        page    = ctx.new_page()

        if not login_and_navigate(page, ntfy_URL):
            browser.close()
            sys.exit(1)

        print("\nScraping schedule" + (" + available shifts…" if show_avail else "…"))
        my_shifts, available = scrape_schedule_and_available_shifts(
            page, local_tz, store_ids, collect_available=show_avail
        )

        browser.close()

    if show_avail:
        print_available_shifts(available)

    if not args.shifts_only:
        if not my_shifts:
            print("No shifts found. Check credentials or run with --headed to debug.")
            sys.exit(0)
        print("\nSyncing to Google Calendar…")
        sync_to_calendar(service, my_shifts, local_tz)


if __name__ == "__main__":
    main()