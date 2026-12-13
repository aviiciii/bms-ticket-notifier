"""Check BookMyShow for a specific movie, cinema, and date."""

import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import parse_qs, urlparse

import requests
from curl_cffi import requests as cffi_requests
from curl_cffi.requests.exceptions import RequestException as CurlRequestException


BMS_URL = os.getenv(
    "BMS_URL",
    "https://in.bookmyshow.com/movies/chennai/avengers-doomsday/"
    "buytickets/ET00526287/20261217?etCodes=*&language=english"
    "&refEventCode=ET00526287",
)
TARGET_DATE = os.getenv("BMS_DATE", "20261217")
TARGET_VENUE_CODE = os.getenv("BMS_THEATRE_CODE", "RAKK").strip().upper()
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

STATE_FILE = "bms_alert_state.json"
API_URL = (
    "https://in.bookmyshow.com/api/movies-data/v5/"
    "showtimes-by-event/primary-dynamic"
)

AVAIL_STATUS_MAP = {
    "0": ("SOLD OUT", "🔴"),
    "1": ("ALMOST FULL", "🟡"),
    "2": ("FILLING FAST", "🟠"),
    "3": ("AVAILABLE", "🟢"),
}
BOOKABLE_STATUSES = {"1", "2", "3"}
REGION_MAP = {
    "chennai": ("CHEN", "chennai", "13.056", "80.206", "tf3"),
    "mumbai": ("MUMBAI", "mumbai", "19.076", "72.878", "te7"),
    "delhi-ncr": ("NCR", "delhi-ncr", "28.613", "77.209", "ttn"),
    "delhi": ("NCR", "delhi-ncr", "28.613", "77.209", "ttn"),
    "bengaluru": ("BANG", "bengaluru", "12.972", "77.594", "tdr"),
    "bangalore": ("BANG", "bengaluru", "12.972", "77.594", "tdr"),
    "hyderabad": ("HYD", "hyderabad", "17.385", "78.487", "tep"),
    "kolkata": ("KOLK", "kolkata", "22.573", "88.364", "tun"),
    "pune": ("PUNE", "pune", "18.520", "73.856", "te2"),
    "kochi": ("KOCH", "kochi", "9.932", "76.267", "t9z"),
}


@dataclass
class Category:
    name: str
    price: str | None
    status: str


@dataclass
class Show:
    venue_code: str
    venue_name: str
    date_code: str
    time: str
    categories: list[Category] = field(default_factory=list)


def parse_bms_url(url):
    parts = urlparse(url).path.strip("/").split("/")
    event_code = next(
        (part for part in parts if re.fullmatch(r"ET\d{8,}", part)), None
    )
    region_slug = None
    if "movies" in parts:
        region_index = parts.index("movies") + 1
        if region_index < len(parts):
            region_slug = parts[region_index]
    return event_code, region_slug


def resolve_region(slug):
    key = (slug or "").lower().strip()
    if key not in REGION_MAP:
        raise ValueError(f"Unsupported BookMyShow region: {slug!r}")
    return REGION_MAP[key]


def fetch_bms(event_code, date_code, region_code, region_slug,
              latitude, longitude, geohash):
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/145.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en-US,en;q=0.9",
        "Referer": (
            f"https://in.bookmyshow.com/movies/{region_slug}/"
            f"buytickets/{event_code}/"
        ),
        "sec-ch-ua": '"Chromium";v="145", "Not:A-Brand";v="99"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"macOS"',
        "x-app-code": "WEB",
        "x-platform": "WEB",
        "x-platform-code": "WEB",
        "x-region-code": region_code,
        "x-region-slug": region_slug,
        "x-geohash": geohash,
        "x-latitude": latitude,
        "x-longitude": longitude,
        "x-location-selection": "manual",
    }
    params = {
        "etCodes": event_code,
        "appCode": "WEB",
        "language": parse_qs(urlparse(BMS_URL).query).get("language", [""])[0],
        "refEventCode": event_code,
        "dateCode": date_code,
        "isDesktop": "true",
        "regionCode": region_code,
        "xLocationShared": "false",
        "memberId": "",
        "lsId": "",
        "subCode": "",
        "lat": latitude,
        "lon": longitude,
    }
    try:
        response = cffi_requests.get(
            API_URL, headers=headers, params=params,
            impersonate="chrome", timeout=20,
        )
    except CurlRequestException as exc:
        raise RuntimeError("BookMyShow request failed") from exc

    if response.status_code != 200:
        raise RuntimeError(
            f"BookMyShow API returned HTTP {response.status_code}"
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise RuntimeError("BookMyShow API returned invalid JSON") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        raise RuntimeError("BookMyShow API response has an unexpected shape")
    return payload


def parse_shows(payload, requested_date):
    shows = []
    for widget in payload.get("data", {}).get("showtimeWidgets", []):
        if widget.get("type") != "groupList":
            continue
        for group in widget.get("data", []):
            if group.get("type") != "venueGroup":
                continue
            for card in group.get("data", []):
                if card.get("type") != "venue-card":
                    continue
                venue_data = card.get("additionalData", {})
                section_showtimes = [
                    showtime
                    for section in card.get("showtimesSections", [])
                    for showtime in section.get("showtimes", [])
                ]
                for showtime in section_showtimes + card.get("showtimes", []):
                    additional = showtime.get("additionalData", {})
                    date_code = str(
                        additional.get("showDateCode", "")
                        or additional.get("dateCode", "")
                    ).strip()
                    if not date_code:
                        cutoff = str(additional.get("cutOffDateTime", ""))
                        if re.match(r"^\d{8}", cutoff):
                            date_code = cutoff[:8]
                    # The request is scoped to one date; some API responses omit
                    # the date from each showtime.
                    date_code = date_code or requested_date

                    categories = []
                    for category in additional.get("categories", []):
                        categories.append(Category(
                            name=str(category.get("priceDesc", "")),
                            price=(
                                str(category["curPrice"])
                                if category.get("curPrice") is not None
                                else None
                            ),
                            status=str(category.get("availStatus", "")),
                        ))
                    if not categories and additional.get("availStatus") is not None:
                        categories.append(Category(
                            name="Tickets",
                            price=None,
                            status=str(additional["availStatus"]),
                        ))
                    shows.append(Show(
                        venue_code=str(venue_data.get("venueCode", "")),
                        venue_name=str(venue_data.get("venueName", "Unknown")),
                        date_code=date_code,
                        time=str(showtime.get("title", "")),
                        categories=categories,
                    ))
    return shows


def find_bookable_target_shows(shows, venue_code, date_code):
    target_code = venue_code.strip().upper()
    return [
        show for show in shows
        if show.venue_code.strip().upper() == target_code
        and show.date_code == date_code
        and any(category.status in BOOKABLE_STATUSES
                for category in show.categories)
    ]


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as state_file:
            state = json.load(state_file)
    except FileNotFoundError:
        return {}
    if not isinstance(state, dict):
        raise ValueError(f"{STATE_FILE} must contain a JSON object")
    return state


def save_state(state):
    directory = os.path.dirname(os.path.abspath(STATE_FILE))
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=directory, delete=False) as file:
            temporary_path = file.name
            json.dump(state, file, indent=2)
            file.write("\n")
        os.replace(temporary_path, STATE_FILE)
    finally:
        if temporary_path and os.path.exists(temporary_path):
            os.unlink(temporary_path)


def build_alert_text(shows):
    lines = [
        "BookMyShow tickets appear to be available!",
        "Movie: Avengers: Doomsday",
        "Cinema: Rakki Cinemas (RAKK), Chennai",
        "Date: 17 December 2026",
        "",
    ]
    for show in shows:
        categories = [
            f"{category.name}"
            f"{f': ₹{category.price}' if category.price is not None else ''} "
            f"({AVAIL_STATUS_MAP.get(category.status, ('UNKNOWN', ''))[0]})"
            for category in show.categories
        ]
        lines.append(f"{show.time} — {' | '.join(categories)}")
    lines.extend(["", f"Book: {BMS_URL}"])
    return "\n".join(lines)


def send_telegram_message(text):
    endpoint = (
        f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    )
    try:
        response = requests.post(
            endpoint,
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": text,
                "disable_web_page_preview": True,
            },
            timeout=20,
        )
    except requests.RequestException:
        raise RuntimeError("Telegram request failed; token is redacted") from None

    if response.status_code != 200:
        raise RuntimeError(
            f"Telegram API returned HTTP {response.status_code}; "
            "token is redacted"
        )
    try:
        result = response.json()
    except ValueError:
        raise RuntimeError("Telegram API returned invalid JSON") from None
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise RuntimeError("Telegram did not accept the notification")


def main():
    watch_id = f"ET00526287|{TARGET_VENUE_CODE}|{TARGET_DATE}"
    state = load_state()
    if state.get("alerted_watch") == watch_id:
        print("This watch has already sent its notification.")
        return

    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        raise ValueError(
            "Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in GitHub Actions."
        )
    if not re.fullmatch(r"\d{8}", TARGET_DATE):
        raise ValueError("BMS_DATE must use YYYYMMDD format.")

    event_code, region_slug = parse_bms_url(BMS_URL)
    if not event_code or not region_slug:
        raise ValueError("BMS_URL must be a BookMyShow movie URL.")
    region_code, api_region, latitude, longitude, geohash = resolve_region(
        region_slug
    )

    print(
        f"[{datetime.now().isoformat(timespec='seconds')}] Checking "
        f"{event_code} at {TARGET_VENUE_CODE} for {TARGET_DATE}"
    )
    payload = fetch_bms(
        event_code, TARGET_DATE, region_code, api_region,
        latitude, longitude, geohash,
    )
    shows = parse_shows(payload, TARGET_DATE)
    target_shows = find_bookable_target_shows(
        shows, TARGET_VENUE_CODE, TARGET_DATE
    )

    if not target_shows:
        print("No bookable showtimes found for the target cinema and date.")
        return

    message = build_alert_text(target_shows)
    send_telegram_message(message)
    save_state({"alerted_watch": watch_id})
    print(f"Telegram alert sent for {len(target_shows)} showtime(s).")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError, OSError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        sys.exit(1)
