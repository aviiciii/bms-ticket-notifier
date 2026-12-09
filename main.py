"""
BMS Ticket Checker — CI/Headless mode for GitHub Actions.
Runs once, checks all configured watches, emails on changes.
State is persisted via a JSON artifact.

Configure via environment variables or edit the CONFIG below.
"""

import os
import re
import sys
import json
import time
from html import escape
from datetime import datetime
from dataclasses import dataclass, field
from urllib.parse import urlparse
import requests


def _load_dotenv(path=".env"):
    """Load KEY=VALUE lines from .env for local runs. Real env vars win."""
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                os.environ.setdefault(
                    key.strip(), val.strip().strip('"').strip("'"))
    except FileNotFoundError:
        pass


_load_dotenv()

# ──────────────────────────────────────────────────────────────────────
# CONFIGURATION — edit these or set via env vars
# ──────────────────────────────────────────────────────────────────────
CONFIG = {
    "url": os.getenv(
        "BMS_URL",
        "https://in.bookmyshow.com/movies/chennai/dhurandhar-the-revenge/buytickets/ET00478890"
    ),
    "dates": os.getenv("BMS_DATES", ""),          # comma-separated YYYYMMDD, empty = from URL
    "theatre": os.getenv("BMS_THEATRE", ""),       # substring filter, empty = all
    "time_period": os.getenv("BMS_TIME", ""),      # e.g. "evening,night", empty/"all" = all
    "screen_filter": os.getenv("BMS_SCREEN_FILTER", "on"),  # "off" disables SCREEN_RULES
}

# Only shows at these venue + screen combinations are kept when the screen
# filter is on. Regexes are matched case-insensitively against venue_name and
# screen_attr. (?!\d) stops "Screen 1" matching "Screen 10" / "Screen 6" -> "60".
SCREEN_RULES = [
    {"label": "ALLU Cinemas",
     "venue": r"\ballu\b",
     "screens": [r"\bdolby\s*cinema\b", r"\bscreen\s*[-:#]?\s*0*1(?!\d)"]},
    # BMS gives no screen number/PCX label for Prasads (only "" or
    # "Infinity Vision 2D"), so every Prasads screen is accepted.
    {"label": "Prasads Multiplex",
     "venue": r"\bprasads?\b",
     "any_screen": True,
     "screens": [r"\bpcx\b", r"\bscreen\s*[-:#]?\s*0*6(?!\d)"]},
]

RESEND_API_KEY = os.getenv("RESEND_API_KEY", "")
RESEND_TO_EMAIL = os.getenv("RESEND_TO_EMAIL", "")
RESEND_FROM_EMAIL = os.getenv("RESEND_FROM_EMAIL", "aviiciii@resend.dev")

NTFY_TOPIC = os.getenv("NTFY_TOPIC", "")
NTFY_SERVER = os.getenv("NTFY_SERVER", "https://ntfy.sh")
NTFY_TOKEN = os.getenv("NTFY_TOKEN", "")   # optional, for protected topics

FETCH_RETRY_DELAYS = (2, 5)   # seconds between retries of a failed fetch

STATE_FILE = "bms_state.json"

# ──────────────────────────────────────────────────────────────────────
# CONSTANTS
# ──────────────────────────────────────────────────────────────────────
AVAIL_STATUS_MAP = {
    "0": ("SOLD OUT",    "🔴"),
    "1": ("ALMOST FULL", "🟡"),
    "2": ("FILLING FAST","🟠"),
    "3": ("AVAILABLE",   "🟢"),
}

DATE_STYLE_MAP = {
    "date-selected": "BOOKABLE",
    "date-disabled": "NOT_OPEN",
    "date-default":  "AVAILABLE",
}

TIME_PERIODS = {
    "morning":   (600, 1200),
    "afternoon": (1200, 1600),
    "evening":   (1600, 1900),
    "night":     (1900, 2400),
}

REGION_MAP = {
    "chennai":    ("CHEN",   "chennai",    "13.056", "80.206", "tf3"),
    "mumbai":     ("MUMBAI", "mumbai",     "19.076", "72.878", "te7"),
    "delhi-ncr":  ("NCR",    "delhi-ncr",  "28.613", "77.209", "ttn"),
    "delhi":      ("NCR",    "delhi-ncr",  "28.613", "77.209", "ttn"),
    "bengaluru":  ("BANG",   "bengaluru",  "12.972", "77.594", "tdr"),
    "bangalore":  ("BANG",   "bengaluru",  "12.972", "77.594", "tdr"),
    "hyderabad":  ("HYD",    "hyderabad",  "17.385", "78.487", "tep"),
    "kolkata":    ("KOLK",   "kolkata",    "22.573", "88.364", "tun"),
    "pune":       ("PUNE",   "pune",       "18.520", "73.856", "te2"),
    "kochi":      ("KOCH",   "kochi",      "9.932",  "76.267", "t9z"),
}


# ─────────────────────────────────────���────────────────────────────────
# DATA
# ──────────────────────────────────────────────────────────────────────
@dataclass
class CatInfo:
    name: str
    price: str
    status: str

@dataclass
class ShowInfo:
    venue_code: str
    venue_name: str
    session_id: str
    date_code: str
    time: str
    time_code: str
    screen_attr: str
    categories: list[CatInfo] = field(default_factory=list)

@dataclass
class DateInfo:
    date_code: str
    status: str


# ──────────────────────────────────────────────────────────────────────
# URL PARSER + REGION RESOLVER
# ──────────────────────────────────────────────────────────────────────
def parse_bms_url(url):
    path = urlparse(url).path.strip("/")
    parts = path.split("/")
    result = {"event_code": None, "date_code": None, "region_slug": None}
    for p in parts:
        if re.match(r"^ET\d{8,}$", p):
            result["event_code"] = p
        elif re.match(r"^\d{8}$", p):
            result["date_code"] = p
    if "movies" in parts:
        idx = parts.index("movies")
        if idx + 1 < len(parts):
            result["region_slug"] = parts[idx + 1]
    return result


def resolve_region(slug):
    key = (slug or "").lower().strip()
    if key in REGION_MAP:
        return REGION_MAP[key]
    return (key.upper()[:6], key, "0", "0", "")


# ──────────────────────────────────────────────────────────────────────
# BMS API
# ──────────────────────────────────────────────────────────────────────
API_URL = (
    "https://in.bookmyshow.com/api/movies-data/v4/"
    "showtimes-by-event/primary-dynamic"
)


def fetch_bms(event_code, date_code, region_code, region_slug,
              lat, lon, geohash):
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/145.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": (
            f"https://in.bookmyshow.com/movies/"
            f"{region_slug}/buytickets/{event_code}/"
        ),
        "sec-ch-ua": '"Chromium";v="145", "Not:A-Brand";v="99"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"macOS"',
        "x-app-code": "WEB",
        "x-region-code": region_code,
        "x-region-slug": region_slug,
        "x-geohash": geohash,
        "x-latitude": lat,
        "x-longitude": lon,
        "x-location-selection": "manual",
        "x-lsid": "",
    }
    params = {
        "eventCode": event_code,
        "dateCode": date_code or "",
        "isDesktop": "true",
        "regionCode": region_code,
        "xLocationShared": "false",
        "memberId": "", "lsId": "", "subCode": "",
        "lat": lat, "lon": lon,
    }
    delays = FETCH_RETRY_DELAYS
    for attempt in range(1, len(delays) + 2):
        retryable = False
        try:
            resp = requests.get(API_URL, headers=headers,
                                params=params, timeout=15)
            if resp.status_code == 200:
                return resp.json()
            print(f"  HTTP {resp.status_code} (attempt {attempt})")
            retryable = resp.status_code == 429 or resp.status_code >= 500
        except (requests.RequestException, ValueError) as e:
            print(f"  Request failed (attempt {attempt}): {e}")
            retryable = True
        if not retryable or attempt > len(delays):
            break
        time.sleep(delays[attempt - 1])
    return None


# ──────────────────────────────────────────────────────────────────────
# PARSERS
# ──────────────────────────────────────────────────────────────────────
def parse_movie_info(data):
    info = {"name": "Unknown Movie", "language": ""}
    for w in data.get("data", {}).get("topStickyWidgets", []):
        if w.get("type") == "horizontal-text-list":
            for item in w.get("data", []):
                for row in item.get("leftText", {}).get("data", []):
                    for c in row.get("components", []):
                        if "•" in c.get("text", ""):
                            info["language"] = c["text"].strip()
    bs = data.get("data", {}).get("bottomSheetData", {})
    for w in bs.get("format-selector", {}).get("widgets", []):
        if w.get("type") == "vertical-text-list":
            for d in w.get("data", []):
                if d.get("styleId") == "bottomsheet-subtitle":
                    info["name"] = d.get("text", info["name"])
    return info


def parse_dates(data):
    dates = []
    for w in data.get("data", {}).get("topStickyWidgets", []):
        if w.get("type") != "horizontal-block-list":
            continue
        for item in w.get("data", []):
            texts = item.get("data", [])
            if len(texts) >= 3:
                style = item.get("styleId", "")
                dates.append(DateInfo(
                    date_code=item.get("id", ""),
                    status=DATE_STYLE_MAP.get(style, "UNKNOWN"),
                ))
    return dates


def parse_shows(data):
    shows = []
    for w in data.get("data", {}).get("showtimeWidgets", []):
        if w.get("type") != "groupList":
            continue
        for g in w.get("data", []):
            if g.get("type") != "venueGroup":
                continue
            for card in g.get("data", []):
                if card.get("type") != "venue-card":
                    continue
                addl = card.get("additionalData", {})
                vname = addl.get("venueName", "Unknown")
                vcode = addl.get("venueCode", "")

                for st in card.get("showtimes", []):
                    sa = st.get("additionalData", {})
                    date_code = str(
                        sa.get("showDateCode", "")
                        or sa.get("dateCode", "")
                    ).strip()
                    if not date_code and re.match(
                            r"^\d{8}", sa.get("cutOffDateTime", "")):
                        date_code = sa["cutOffDateTime"][:8]

                    show = ShowInfo(
                        venue_code=vcode,
                        venue_name=vname,
                        session_id=sa.get("sessionId", ""),
                        date_code=date_code,
                        time=st.get("title", ""),
                        time_code=sa.get("showTimeCode", ""),
                        screen_attr=(st.get("screenAttr", "")
                                     or sa.get("attributes", "")),
                    )
                    for cat in sa.get("categories", []):
                        ca = str(cat.get("availStatus", ""))
                        lbl, _ = AVAIL_STATUS_MAP.get(ca, ("UNKNOWN", ""))
                        show.categories.append(CatInfo(
                            name=cat.get("priceDesc", ""),
                            price=cat.get("curPrice", "0"),
                            status=ca,
                        ))
                    shows.append(show)
    return shows


# ──────────────────────────────────────────────────────────────────────
# FILTERING
# ──────────────────────────────────────────────────────────────────────
def target_venue_rule(venue_name):
    """Return the SCREEN_RULES entry whose venue regex matches, else None."""
    name = venue_name or ""
    for rule in SCREEN_RULES:
        if re.search(rule["venue"], name, re.IGNORECASE):
            return rule
    return None


def match_screen_rule(show):
    """Return the rule label if venue AND screen are verified, else None."""
    rule = target_venue_rule(show.venue_name)
    if not rule:
        return None
    if rule.get("any_screen"):
        return rule["label"]  # venue verified; all its screens allowed
    screen = (show.screen_attr or "").strip()
    if not screen:
        return None  # screen cannot be verified -> never include
    if any(re.search(p, screen, re.IGNORECASE) for p in rule["screens"]):
        return rule["label"]
    return None


def filter_shows(shows, theatre_filter, time_periods, date_codes,
                 screen_filter=False):
    result = []
    kws = [k.strip().lower() for k in theatre_filter.split(",")
           if k.strip()] if theatre_filter else []
    periods = [p.strip().lower() for p in time_periods.split(",")
               if p.strip()] if time_periods else []
    if "all" in periods:
        periods = []
    dates_set = set(d.strip() for d in date_codes.split(",")
                    if d.strip()) if date_codes else set()

    for s in shows:
        # Theatre filter
        if kws:
            name_lower = s.venue_name.lower()
            if not any(k in name_lower for k in kws):
                continue

        # Date filter
        if dates_set and s.date_code and s.date_code not in dates_set:
            continue

        # Screen filter (venue + verified screen)
        if screen_filter and not match_screen_rule(s):
            continue

        # Time period filter
        if periods:
            try:
                tc = int(s.time_code)
            except (TypeError, ValueError):
                tc = None
            if tc is None:
                # Missing/unexpected time code: keep rather than drop
                result.append(s)
                continue
            matched = False
            for p in periods:
                if p in TIME_PERIODS:
                    lo, hi = TIME_PERIODS[p]
                    if lo <= tc < hi:
                        matched = True
                        break
            if not matched:
                continue

        result.append(s)
    return result


# ──────────────────────────────────────────────────────────────────────
# STATE (for change detection between runs)
# ──────────────────────────────────────────────────────────────────────
def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=2)


def build_state(shows, dates):
    """Build a comparable state dict."""
    show_state = {}
    for s in shows:
        for c in s.categories:
            key = f"{s.venue_code}|{s.session_id}|{s.date_code}|{c.name}"
            show_state[key] = {
                "venue": s.venue_name,
                "screen": s.screen_attr,
                "time": s.time,
                "date": s.date_code,
                "cat": c.name,
                "price": c.price,
                "status": c.status,
            }

    date_state = {
        d.date_code: d.status for d in dates
    }

    return {"shows": show_state, "dates": date_state}


def _status_change_label(old_status, new_status):
    """(icon, LABEL) for an availability change that isn't sold-out→back."""
    try:
        o, n = int(old_status), int(new_status)
    except (TypeError, ValueError):
        return ("🔄", "STATUS CHANGED")
    if n > o:
        return ("🟢", "MORE SEATS")
    if n == 0:
        return ("🔴", "SOLD OUT")
    if n == 1:
        return ("🟡", "ALMOST FULL")
    return ("⚡", "FAST FILLING")


def detect_events(old_state, new_state):
    """Structured change events (used for push); text kept for email."""
    events = []

    # New dates opening
    old_dates = old_state.get("dates", {})
    new_dates = new_state.get("dates", {})
    for dc, status in new_dates.items():
        old_status = old_dates.get(dc)
        if (old_status == "NOT_OPEN"
                and status in ("BOOKABLE", "AVAILABLE")):
            events.append({"kind": "date", "date": dc, "icon": "📅",
                           "label": "NEW DATE OPENED",
                           "text": f"📅 NEW DATE OPENED: {dc}"})

    old_shows = old_state.get("shows", {})
    new_shows = new_state.get("shows", {})

    def _ev(kind, key, s, icon, label, text, old_status=None):
        parts = key.split("|")
        return {
            "kind": kind, "icon": icon, "label": label, "text": text,
            "venue_code": parts[0] if parts else "",
            "session_id": parts[1] if len(parts) > 1 else "",
            "venue": s.get("venue", ""), "screen": s.get("screen", ""),
            "time": s.get("time", ""), "date": s.get("date", ""),
            "cat": s.get("cat", ""), "price": s.get("price", ""),
            "status": s.get("status", ""), "old_status": old_status,
        }

    # New showtimes
    for key in set(new_shows) - set(old_shows):
        s = new_shows[key]
        scr = f" ({s['screen']})" if s.get("screen") else ""
        lbl, _ = AVAIL_STATUS_MAP.get(s["status"], ("UNKNOWN", ""))
        events.append(_ev(
            "new", key, s, "🆕", "NEW SHOW",
            f"🆕 NEW: {s['venue']}{scr} {s['time']} [{s['date']}] "
            f"— {s['cat']} ₹{s['price']} — {lbl}"))

    for key, new_s in new_shows.items():
        old_s = old_shows.get(key)
        if not old_s or old_s.get("status") == new_s["status"]:
            continue
        scr = f" ({new_s['screen']})" if new_s.get("screen") else ""
        lbl, ico = AVAIL_STATUS_MAP.get(new_s["status"], ("UNKNOWN", "⚪"))
        if old_s["status"] == "0" and new_s["status"] != "0":
            # Sold out → available
            events.append(_ev(
                "back", key, new_s, "🔥", "TICKETS BACK",
                f"{ico} BACK: {new_s['venue']}{scr} {new_s['time']} "
                f"[{new_s['date']}] — {new_s['cat']} → {lbl}",
                old_s["status"]))
        else:
            # Any other availability change
            sico, slbl = _status_change_label(old_s["status"],
                                              new_s["status"])
            old_lbl = _cat_status_label(old_s["status"])
            events.append(_ev(
                "status", key, new_s, sico, slbl,
                f"{sico} {slbl}: {new_s['venue']}{scr} {new_s['time']} "
                f"[{new_s['date']}] — {new_s['cat']} {old_lbl} → {lbl}",
                old_s["status"]))

    return events


def detect_changes(old_state, new_state):
    return [e["text"] for e in detect_events(old_state, new_state)]


# ──────────────────────────────────────────────────────────────────────
# PUSH NOTIFICATION (ntfy)
# ──────────────────────────────────────────────────────────────────────
PUSH_LIMIT = 15
PUSH_PRIORITY = {"back": 5, "date": 5, "new": 4, "status": 3}
PUSH_TAGS = {"back": ["fire", "seat"], "date": ["date"],
             "new": ["new"], "status": ["zap"]}


def _push_style(e):
    """(priority, tags) for an event; 'MORE SEATS' is treated like BACK."""
    if e["kind"] == "status" and e.get("label") == "MORE SEATS":
        return 5, ["fire", "seat"]
    return PUSH_PRIORITY.get(e["kind"], 3), PUSH_TAGS.get(e["kind"], [])


def _fmt_push_date(date_code):
    try:
        d = datetime.strptime(date_code, "%Y%m%d").strftime("%a, %d %b")
        return f"{d} [{date_code}]"
    except (TypeError, ValueError):
        return date_code or "-"


def seat_layout_url(e):
    """Direct BMS seat-layout page for one show, or None if data missing."""
    p = parse_bms_url(CONFIG["url"])
    city = resolve_region(p["region_slug"])[1] if p["region_slug"] else ""
    parts = [city, p["event_code"], e.get("venue_code"),
             e.get("session_id"), e.get("date")]
    if not all(parts):
        return None
    return ("https://in.bookmyshow.com/movies/{}/seat-layout/"
            "{}/{}/{}/{}".format(*parts))


def _post_ntfy(payload):
    try:
        headers = {}
        if NTFY_TOKEN.strip():
            headers["Authorization"] = f"Bearer {NTFY_TOKEN.strip()}"
        resp = requests.post(NTFY_SERVER.rstrip("/"), json=payload,
                             headers=headers, timeout=15)
        if resp.status_code != 200:
            print(f"  ❌ ntfy {resp.status_code}: {resp.text[:200]}")
            return False
        return True
    except requests.RequestException as e:
        print(f"  ❌ ntfy failed: {e}")
        return False


def send_push(events, movie_info):
    topic = NTFY_TOPIC.strip()
    if not topic:
        print("  ⚠️  Skipping push — NTFY_TOPIC not set.")
        return 0
    movie_url = CONFIG["url"]

    # One notification per show per event type; categories combined
    groups = {}
    for e in events:
        k = (e["kind"], e.get("venue_code"), e.get("session_id"),
             e.get("date"), e.get("label"))
        groups.setdefault(k, []).append(e)

    sent = 0
    items = list(groups.values())
    for evs in items[:PUSH_LIMIT]:
        e = evs[0]
        if e["kind"] == "date":
            title = f"📅 NEW DATE OPENED: {movie_info.get('name', '')}"
            message = (f"📅 Date: {_fmt_push_date(e['date'])}\n"
                       f"👉 Tap to open BookMyShow & book immediately!")
            click = movie_url
        else:
            lines = [
                f"📍 Theatre: {e['venue']}",
                f"🖥️ Screen: {e['screen'] or 'Not specified'}",
                f"⏰ Show Time: {e['time']}",
                f"📅 Date: {_fmt_push_date(e['date'])}",
            ]
            for c in evs:
                st = _cat_status_label(c["status"])
                if c.get("old_status") is not None:
                    st = f"{_cat_status_label(c['old_status'])} → {st}"
                lines.append(f"🎟️ {c['cat']}: ₹{c['price']} — {st}")
            lines.append("👉 Tap to open SEAT LAYOUT & book immediately!")
            title = f"{e['icon']} {e['label']}: {e['venue']}"
            message = "\n".join(lines)
            click = seat_layout_url(e) or movie_url
        priority, tags = _push_style(e)
        if _post_ntfy({
            "topic": topic, "title": title, "message": message,
            "click": click, "priority": priority, "tags": tags,
            "actions": [{"action": "view", "label": "Open Browser",
                         "url": movie_url}],
        }):
            sent += 1

    extra = len(items) - PUSH_LIMIT
    if extra > 0 and _post_ntfy({
        "topic": topic, "title": f"➕ {extra} more change(s)",
        "message": "Too many changes for individual alerts — see the email.",
        "click": movie_url, "priority": 3,
    }):
        sent += 1
    print(f"  📱 {sent} push notification(s) sent")
    return sent


# ──────────────────────────────────────────────────────────────────────
# EMAIL NOTIFICATION (Resend)
# ──────────────────────────────────────────────────────────────────────
def _cat_status_label(status):
    return AVAIL_STATUS_MAP.get(status, ("UNKNOWN", ""))[0]


def _fmt_date(date_code):
    try:
        return datetime.strptime(date_code, "%Y%m%d").strftime("%d %b %Y")
    except (TypeError, ValueError):
        return date_code or "-"


def send_email(subject, changes, shows, movie_info):
    api_key = RESEND_API_KEY.strip()
    to = RESEND_TO_EMAIL.strip()
    frm = RESEND_FROM_EMAIL.strip() or "onboarding@resend.dev"

    if not api_key or not to:
        print("  ⚠️  Skipping email — RESEND_API_KEY or RESEND_TO_EMAIL not set.")
        return

    now_str = datetime.now().strftime("%d %b %Y, %I:%M %p")
    movie_name = movie_info.get("name", "Movie")

    # Build changes HTML
    changes_html = ""
    if changes:
        rows = "".join(
            f'<li style="padding:3px 0;font-size:14px;">{escape(c)}</li>'
            for c in changes
        )
        changes_html = f"""
        <h3 style="margin:0 0 8px 0;font-size:15px;font-weight:bold;color:#333;">
            Changes Detected
        </h3>
        <ul style="margin:0 0 20px 0;padding-left:20px;line-height:1.6;color:#333;">
            {rows}
        </ul>"""

    # Build shows section grouped by venue
    venue_groups = {}
    for s in shows:
        venue_groups.setdefault(s.venue_name, []).append(s)

    shows_html = ""
    for vname, vshows in venue_groups.items():
        td = ('<td style="padding:5px 8px;border-bottom:1px solid #ddd;'
              'font-size:13px;vertical-align:top;">')
        th = ('<th style="padding:5px 8px;text-align:left;'
              'border-bottom:1px solid #ddd;font-weight:bold;">')
        show_rows = ""
        for s in vshows:
            for c in (s.categories or [CatInfo("-", "-", "")]):
                cells = [
                    _fmt_date(s.date_code), s.time, s.screen_attr or "-",
                    c.name, f"Rs.{c.price}", _cat_status_label(c.status),
                ]
                show_rows += ("<tr>" + "".join(
                    f"{td}{escape(str(v))}</td>" for v in cells) + "</tr>")

        headers = "".join(
            f"{th}{h}</th>" for h in
            ("Date", "Time", "Screen", "Category", "Price", "Status"))
        shows_html += f"""
        <p style="margin:14px 0 4px 0;font-size:14px;font-weight:bold;color:#333;">
            {escape(vname)}
        </p>
        <table style="width:100%;border-collapse:collapse;font-size:13px;">
            <tr style="background:#f5f5f5;">{headers}</tr>
            {show_rows}
        </table>"""

    html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"></head>
<body style="margin:0;padding:24px;font-family:Arial,Helvetica,sans-serif;
             font-size:14px;color:#333;background:#fff;">
    <h2 style="margin:0 0 4px 0;font-size:18px;color:#111;">
        BMS Alert: {escape(movie_name)}
    </h2>
    <p style="margin:0 0 20px 0;font-size:13px;color:#666;">
        {escape(now_str)}
    </p>
    <hr style="border:none;border-top:1px solid #ddd;margin:0 0 20px 0;">
    {changes_html}
    <h3 style="margin:0 0 8px 0;font-size:15px;font-weight:bold;color:#333;">
        Current Showtimes
    </h3>
    {shows_html}
    <p style="margin:24px 0 0 0;font-size:12px;color:#999;">
        This is an automated alert from BMS Ticket Notifier.
    </p>
</body>
</html>"""

    # Build plain-text version with full show details
    plain_lines = [subject, "", f"Checked at: {now_str}", ""]
    if changes:
        plain_lines.append("Changes Detected:")
        plain_lines.extend(f"  - {c}" for c in changes)
        plain_lines.append("")
    plain_lines.append("Current Showtimes:")
    for vname, vshows in venue_groups.items():
        plain_lines.append(f"\n{vname}")
        for s in vshows:
            cats = " | ".join(
                f"{c.name} Rs.{c.price} ({_cat_status_label(c.status)})"
                for c in s.categories
            )
            plain_lines.append(
                f"  {_fmt_date(s.date_code)} {s.time} "
                f"[Screen: {s.screen_attr or '-'}] - {cats}"
            )
    plain_lines.extend(["", "This is an automated alert from BMS Ticket Notifier."])
    plain = "\n".join(plain_lines)

    try:
        resp = requests.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "from": frm, "to": [to],
                "subject": subject,
                "text": plain, "html": html,
            },
            timeout=15,
        )
        if resp.status_code in (200, 201):
            print(f"  ✅ Email sent to {to}")
        else:
            print(f"  ❌ Resend {resp.status_code}: {resp.text}")
            sys.exit(1)
    except requests.RequestException as e:
        print(f"  ❌ Email failed: {e}")
        sys.exit(1)


# ──────────────────────────────────────────────────────────────────────
# MAIN
# ──────────────────────────────────────────────────────────────────────
def main():
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{now_str}] BMS Ticket Checker — CI mode")

    # Parse config
    parsed = parse_bms_url(CONFIG["url"])
    event_code = parsed["event_code"]
    region_slug = parsed["region_slug"]
    url_date = parsed.get("date_code", "")

    if not event_code or not region_slug:
        print("  ❌ Invalid BMS_URL. Could not extract event/region.")
        sys.exit(1)

    region_code, region_slug_r, lat, lon, geohash = resolve_region(
        region_slug
    )

    # Determine dates to check
    raw_dates = CONFIG["dates"].strip()
    if raw_dates:
        date_list = [d.strip() for d in raw_dates.split(",") if d.strip()]
    elif url_date:
        date_list = [url_date]
    else:
        date_list = [""]

    print(f"  Event: {event_code}  Region: {region_code}  "
          f"Dates: {date_list}")

    # Fetch data for each date
    all_shows = []
    all_dates = []
    movie_info = {"name": "Unknown", "language": ""}
    failed_dates = []

    for dc in date_list:
        data = fetch_bms(event_code, dc, region_code,
                         region_slug_r, lat, lon, geohash)
        if not data:
            print(f"  ⚠️  No data for date {dc or '(default)'}")
            failed_dates.append(dc)
            continue

        if movie_info["name"] == "Unknown":
            movie_info = parse_movie_info(data)

        all_dates.extend(parse_dates(data))
        all_shows.extend(parse_shows(data))

    if not all_shows:
        print("  ❌ No showtimes found.")
        sys.exit(0)

    print(f"  🎬 {movie_info['name']}  {movie_info['language']}")

    # Debug: actual venue / screen_attr values returned by BookMyShow
    screen_on = CONFIG["screen_filter"].strip().lower() not in (
        "off", "0", "false", "no")
    pairs = {}
    for s in all_shows:
        k = (s.venue_name, s.screen_attr)
        pairs[k] = pairs.get(k, 0) + 1
    print(f"\n  🔍 Venue / screen_attr returned by BMS ({len(pairs)} combos):")
    for (vname, sattr), n in sorted(pairs.items(),
                                    key=lambda kv: (kv[0][0], str(kv[0][1]))):
        tag = " ← target venue" if target_venue_rule(vname) else ""
        print(f"     {vname!r} | screen_attr={sattr!r} | {n} show(s){tag}")
    print(f"  Screen filter: {'ON' if screen_on else 'OFF'}\n")

    # Apply filters
    filtered = filter_shows(
        all_shows,
        CONFIG["theatre"],
        CONFIG["time_period"],
        CONFIG["dates"],
        screen_filter=screen_on,
    )
    print(f"  📊 {len(filtered)} showtime(s) after filters")

    if screen_on:
        for rule in SCREEN_RULES:
            present = any(re.search(rule["venue"], s.venue_name or "",
                                    re.IGNORECASE) for s in all_shows)
            kept = any(match_screen_rule(s) == rule["label"]
                       for s in filtered)
            if present and not kept:
                print(f"  ⚠️  {rule['label']} is listed but no show matched "
                      f"its screen rules — check screen_attr values above.")

    # Build state & detect changes
    new_state = build_state(filtered, all_dates)
    old_state = load_state()

    # A date that failed to fetch keeps its previous state, so its shows
    # don't disappear now and come back as false "NEW" alerts next run.
    for dc in failed_dates:
        if not dc:
            continue
        kept = 0
        for key, val in old_state.get("shows", {}).items():
            if val.get("date") == dc and key not in new_state["shows"]:
                new_state["shows"][key] = val
                kept += 1
        print(f"  ⚠️  kept previous state for {dc} ({kept} entries)")

    events = detect_events(old_state, new_state) if old_state else []
    changes = [e["text"] for e in events]

    save_state(new_state)

    pushed = 0
    if changes:
        print(f"\n  ⚡ {len(changes)} change(s) detected:")
        for c in changes:
            print(f"     {c}")
        pushed = send_push(events, movie_info)  # before email (may exit)
        send_email(
            f"BMS Alert: {movie_info['name']} - {len(changes)} change(s)",
            changes, filtered, movie_info,
        )
    else:
        print("  ✅ No changes since last check.")

    # Print current status
    print(f"\n  Current status ({len(filtered)} shows):")
    for s in filtered:
        cats = ", ".join(
            f"{c.name}=₹{c.price}({AVAIL_STATUS_MAP.get(c.status, ('?',''))[0]})"
            for c in s.categories
        )
        fmt = f"|{s.screen_attr}" if s.screen_attr else ""
        print(f"    {s.venue_name} — {s.time}{fmt} [{s.date_code}] — {cats}")

    counts = {}
    for e in events:
        counts[e["kind"]] = counts.get(e["kind"], 0) + 1
    print(f"\n  Summary: dates ok={len(date_list) - len(failed_dates)} "
          f"failed={len(failed_dates)} | shows={len(filtered)} | events: "
          f"new={counts.get('new', 0)} back={counts.get('back', 0)} "
          f"status={counts.get('status', 0)} date={counts.get('date', 0)} "
          f"| push sent={pushed}")
    print("\n  Done.")


if __name__ == "__main__":
    main()