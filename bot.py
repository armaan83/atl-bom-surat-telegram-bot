#!/usr/bin/env python3
"""
Atlanta (ATL) -> Mumbai (BOM) flight deals + Surat/Gujarat/India news
for Telegram. Designed to run twice daily from GitHub Actions.

Flight data, in priority order:
  1. SerpApi Google Flights  (only if SERPAPI_API_KEY secret is set)
  2. fast-flights            (free Google Flights scraper, no key needed)
  3. Fallback                (clickable Google Flights links for the same
                              date windows if live scraping is blocked)

News data (no key needed):
  - Google News RSS searches for Surat / Gujarat / India
  - Direct RSS feeds: Times of India, Indian Express, DeshGujarat

Usage:
  python bot.py --dry-run                  # print message, send nothing
  python bot.py --mode flights --dry-run   # round-trip only
  python bot.py --mode oneway --dry-run    # one-way ATL->BOM only
  python bot.py --mode news --dry-run
  python bot.py --mode test                # short Telegram ping only
  python bot.py                            # send flights + news (needs env)

Environment:
  TELEGRAM_BOT_TOKEN   (required unless --dry-run)
  TELEGRAM_CHAT_ID     (required unless --dry-run)
  SERPAPI_API_KEY      (optional upgrade for flight prices)
  FLIGHT_SOURCE        (optional: "skyscanner" = price via SerpApi's Skyscanner
                        engine instead of Google Flights; needs SERPAPI_API_KEY)
  ONE_WAY_ALERT_PRICE_USD  (optional, default 550: 🚨 highlight at/under this one-way price)
  SEEN_FILE            (default .state/seen.json, news de-duplication cache)
"""

import argparse
import hashlib
import html
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo

    ATLANTA_TZ = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover - tzdata missing
    ATLANTA_TZ = timezone(timedelta(hours=-4))

try:
    from zoneinfo import ZoneInfo

    INDIA_TZ = ZoneInfo("Asia/Kolkata")
except Exception:  # pragma: no cover - tzdata missing
    INDIA_TZ = timezone(timedelta(hours=5, minutes=30))

USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"
ORIGIN, DESTINATION = "ATL", "BOM"
ORIGIN_CITY, DESTINATION_CITY = "Atlanta", "Mumbai"
DEFAULT_WINDOW_OFFSETS = [45, 75, 105, 135, 165]  # days from today, "cheapest anytime" sampling
TRIP_DAYS = int(os.environ.get("TRIP_DAYS", "14"))
MAX_DEALS = 3
NEWS_WINDOW_DAYS = os.environ.get("NEWS_WINDOW_DAYS", "2")  # Google News `when:Xd`
SEEN_TTL_DAYS = 3
TELEGRAM_LIMIT = 3900  # Telegram caps a message at 4096 chars; stay safely under


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def log(*args):
    print(*args, file=sys.stderr, flush=True)


def http_get_bytes(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def slug_key(text):
    norm = re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()
    return hashlib.sha1(norm.encode("utf-8", "ignore")).hexdigest()


def clean_title(title, limit=150):
    title = re.sub(r"\s+", " ", title or "").strip()
    if len(title) > limit:
        title = title[: limit - 1].rsplit(" ", 1)[0] + "…"
    return title


def parse_pubdate(text):
    if not text:
        return None
    try:
        from email.utils import parsedate_to_datetime

        dt = parsedate_to_datetime(text)
        if dt is not None and dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def fmt_india_time(dt):
    if dt is None:
        return ""
    try:
        return dt.astimezone(INDIA_TZ).strftime("%b %d, %I:%M %p IST")
    except Exception:
        return ""


def get_attr(obj, name, default=None):
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


# --------------------------------------------------------------------------- #
# News
# --------------------------------------------------------------------------- #
RSS_FEEDS = {
    "Times of India": "https://timesofindia.indiatimes.com/rssfeeds/-2128936835.cms",
    "Indian Express": "https://indianexpress.com/feed/",
    "DeshGujarat": "https://deshgujarat.com/feed",
}


def parse_rss(data):
    """Parse RSS <item> entries with the stdlib only. Returns list of dicts."""
    items = []
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        log(f"[news] RSS parse failed: {e}")
        return items
    for el in root.findall(".//item"):
        link_el = el.find("link")
        link = (link_el.text or "").strip() if link_el is not None else ""
        if not link:
            guid = el.find("guid")
            link = (guid.text or "").strip() if guid is not None else ""
        items.append(
            {
                "title": clean_title(el.findtext("title") or ""),
                "link": link,
                "published": parse_pubdate(el.findtext("pubDate")),
            }
        )
    return [i for i in items if i["title"] and i["link"]]


def fetch_google_news(query):
    q = f"{query} when:{NEWS_WINDOW_DAYS}d"
    url = (
        "https://news.google.com/rss/search?"
        + urllib.parse.urlencode(
            {"q": q, "hl": "en-IN", "gl": "IN", "ceid": "IN:en"}
        )
    )
    return parse_rss(http_get_bytes(url, timeout=25))


def fetch_rss_feed(url):
    return parse_rss(http_get_bytes(url, timeout=25))


def dedupe_news(items, limit):
    """De-duplicate by normalized title, newest first."""
    seen, out = set(), []
    for it in sorted(items, key=lambda x: x.get("published") or datetime.min.replace(tzinfo=timezone.utc), reverse=True):
        key = slug_key(it["title"])
        if key in seen:
            continue
        seen.add(key)
        out.append(it)
        if len(out) >= limit:
            break
    return out


def fetch_news_sections():
    """Return dict of section name -> items. Any single source may fail."""
    surat, gujarat, india = [], [], []
    for label, query, bucket in (
        ("Surat (Google News)", "Surat Gujarat", surat),
        ("Gujarat (Google News)", "Gujarat", gujarat),
        ("India (Google News)", "India news", india),
    ):
        try:
            bucket.extend(fetch_google_news(query))
        except Exception as e:
            log(f"[news] {label} failed: {type(e).__name__}: {e}")
    for name, url in RSS_FEEDS.items():
        try:
            items = fetch_rss_feed(url)
            if name == "DeshGujarat":
                gujarat.extend(items)
            else:
                india.extend(items)
        except Exception as e:
            log(f"[news] RSS {name} failed: {type(e).__name__}: {e}")

    return {
        "surat": dedupe_news(surat, 6),
        "gujarat": dedupe_news(gujarat, 5),
        "india": dedupe_news(india, 5),
    }


def format_news_section(emoji, heading, items):
    lines = [f"{emoji} <b>{html.escape(heading)}</b>"]
    if not items:
        lines.append("<i>No new headlines fetched right now — sources may be busy. Will retry next update.</i>")
        return "\n".join(lines)
    for it in items:
        title = html.escape(it["title"])
        link = html.escape(it["link"], quote=True)
        when = fmt_india_time(it.get("published"))
        meta = f"\n     <i>{html.escape(when)}</i>" if when else ""
        lines.append(f"• <a href=\"{link}\">{title}</a>{meta}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Seen-headline cache (so the evening update does not repeat the morning one)
# Stored under .state/seen.json; GitHub Actions caches this folder between runs.
# --------------------------------------------------------------------------- #
def load_seen(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        cutoff = datetime.now(timezone.utc) - timedelta(days=SEEN_TTL_DAYS)
        pruned = {}
        for k, ts in data.items():
            try:
                if datetime.fromisoformat(ts) >= cutoff:
                    pruned[k] = ts
            except Exception:
                pruned[k] = ts
        return pruned
    except Exception:
        return {}


def save_seen(path, seen):
    try:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(seen, f)
    except Exception as e:
        log(f"[news] could not save seen cache: {e}")


def filter_unseen(sections, seen):
    """Drop headlines already sent in a recent update. Mark nothing yet."""
    filtered, fresh = {}, []
    for name, items in sections.items():
        keep = []
        for it in items:
            key = slug_key(it["title"])
            if key not in seen and key not in {slug_key(x["title"]) for x in fresh}:
                keep.append(it)
                fresh.append(it)
        filtered[name] = keep
    return filtered, fresh


def mark_seen(seen, items):
    now = datetime.now(timezone.utc).isoformat()
    for it in items:
        seen[slug_key(it["title"])] = now
    return seen


# --------------------------------------------------------------------------- #
# Flights
# --------------------------------------------------------------------------- #
def candidate_windows(today=None):
    today = today or date.today()
    raw = os.environ.get("FLIGHT_WINDOW_OFFSETS", "")
    try:
        offsets = [int(x) for x in raw.split(",") if x.strip()] or DEFAULT_WINDOW_OFFSETS
    except ValueError:
        offsets = DEFAULT_WINDOW_OFFSETS
    return [(today + timedelta(days=o), today + timedelta(days=o + TRIP_DAYS)) for o in offsets]


def plain_google_flights_url(out_date, return_date):
    q = f"Flights from {ORIGIN} to {DESTINATION} on {out_date.isoformat()} to {return_date.isoformat()}"
    return "https://www.google.com/travel/flights?" + urllib.parse.urlencode({"q": q})


def plain_google_flights_oneway_url(out_date):
    q = f"One-way flights from {ORIGIN} to {DESTINATION} on {out_date.isoformat()}"
    return "https://www.google.com/travel/flights?" + urllib.parse.urlencode({"q": q})


def skyscanner_search_url(out_date, return_date=None):
    """Human-facing Skyscanner search URL (format per SerpApi's Skyscanner docs:
    /transport/flights/<from>/<to>/<YYMMDD>[/<YYMMDD>]/ ?adultsv2=1&cabinclass=economy[&rtn=1])."""
    dates = out_date.strftime("%y%m%d")
    rtn = ""
    if return_date is not None:
        dates += return_date.strftime("/%y%m%d")
        rtn = "&rtn=1"
    return (
        f"https://www.skyscanner.com/transport/flights/"
        f"{ORIGIN.lower()}/{DESTINATION.lower()}/{dates}/?adultsv2=1&cabinclass=economy{rtn}"
    )


def candidate_departure_dates(today=None):
    """Departure dates sampled for one-way searches (same offsets as round-trip)."""
    return [out_date for out_date, _ in candidate_windows(today)]


def oneway_alert_threshold():
    """One-way fare at/below this USD price gets a 🚨 DEAL ALERT highlight."""
    try:
        value = int(os.environ.get("ONE_WAY_ALERT_PRICE_USD", "550"))
    except ValueError:
        value = 550
    return value if value > 0 else 550


def route_str(deal):
    codes = deal.get("route") or []
    if codes:
        return " → ".join(codes)
    return f"{ORIGIN} → {DESTINATION}"


def fetch_serpapi_deals(api_key, oneway=False):
    """Optional, most reliable source. Uses Google Flights via SerpApi.
    oneway=True searches one-way fares (SerpApi type=2) on the sampled dates."""
    deals = []
    for out_date, return_date in candidate_windows():
        params = {
            "engine": "google_flights",
            "api_key": api_key,
            "departure_id": ORIGIN,
            "arrival_id": DESTINATION,
            "outbound_date": out_date.isoformat(),
            "type": "2" if oneway else "1",
            "currency": "USD",
            "hl": "en",
        }
        if not oneway:
            params["return_date"] = return_date.isoformat()
        url = "https://serpapi.com/search.json?" + urllib.parse.urlencode(params)
        try:
            data = json.loads(http_get_bytes(url, timeout=30))
        except Exception as e:
            log(f"[flights] SerpApi {out_date} failed: {type(e).__name__}: {e}")
            continue
        candidates = (data.get("best_flights") or []) + (data.get("other_flights") or [])
        best = None
        for cand in candidates:
            price = cand.get("price")
            if not price:
                continue
            legs = cand.get("flights") or []
            airlines = sorted({leg.get("airline") for leg in legs if leg.get("airline")})
            codes = []
            for leg in legs:
                for side in ("departure_airport", "arrival_airport"):
                    code = ((leg.get(side) or {}).get("id") or "").strip()
                    if code and (not codes or codes[-1] != code):
                        codes.append(code)
            dep = ((legs[0].get("departure_airport") or {}).get("time") if legs else "") or ""
            deal = {
                "price": int(price),
                "airlines": airlines,
                "route": codes,
                "out_date": out_date,
                "return_date": None if oneway else return_date,
                "dep_time": dep,
                "url": (
                    plain_google_flights_oneway_url(out_date)
                    if oneway
                    else plain_google_flights_url(out_date, return_date)
                ),
                "source": "SerpApi (Google Flights)",
            }
            if best is None or deal["price"] < best["price"]:
                best = deal
        if best:
            deals.append(best)
    return deals


_SKYSCANNER_PLACE_IDS = {}


def _resolve_skyscanner_place_ids(api_key):
    """Resolve ATL/BOM Skyscanner place IDs via SerpApi's skyscanner_autocomplete
    engine (suggestions carry `id`, `code`, `type`). Cached per process.
    Returns (origin_id, destination_id) or (None, None)."""
    if _SKYSCANNER_PLACE_IDS.get("pair"):
        return _SKYSCANNER_PLACE_IDS["pair"]
    resolved = []
    for target in (ORIGIN, DESTINATION):
        params = {
            "engine": "skyscanner_autocomplete",
            "api_key": api_key,
            "q": target,
            "type": "flights",
            "gl": "us",
            "hl": "en-US",
        }
        url = "https://serpapi.com/search.json?" + urllib.parse.urlencode(params)
        try:
            data = json.loads(http_get_bytes(url, timeout=30))
        except Exception as e:
            log(f"[skyscanner] autocomplete {target} failed: {type(e).__name__}: {e}")
            return (None, None)
        suggestions = data.get("suggestions") or []
        match = None
        for s in suggestions:
            if (s.get("code") or s.get("iata_code") or "").upper() == target:
                match = s
                if s.get("type") == "airport":
                    break
        if match is None and suggestions:
            match = suggestions[0]
        if not match or not match.get("id"):
            log(f"[skyscanner] no place id resolved for {target}")
            return (None, None)
        resolved.append(str(match["id"]))
    _SKYSCANNER_PLACE_IDS["pair"] = tuple(resolved)
    return _SKYSCANNER_PLACE_IDS["pair"]


def fetch_skyscanner_deals(api_key, oneway=False):
    """Skyscanner flight prices via SerpApi's skyscanner_flights engine.

    Note: Skyscanner's official Travel API is partner-only (application +
    business approval). This route uses SerpApi with the same key as the
    Google Flights option; FLIGHT_SOURCE=skyscanner selects it.
    Response shape (per SerpApi docs): itineraries[].price / .legs[] /
    .booking_options[0].link, search_metadata.skyscanner_flights_url."""
    origin_id, destination_id = _resolve_skyscanner_place_ids(api_key)
    if not origin_id:
        return []
    deals = []
    for out_date, return_date in candidate_windows():
        params = {
            "engine": "skyscanner_flights",
            "api_key": api_key,
            "departure_id": origin_id,
            "arrival_id": destination_id,
            "outbound_date": out_date.isoformat(),
            "adults": "1",
            "travel_class": "1",
            "sort_by": "cheapest",
            "currency": "USD",
            "gl": "us",
            "hl": "en-US",
        }
        if not oneway:
            params["return_date"] = return_date.isoformat()
        url = "https://serpapi.com/search.json?" + urllib.parse.urlencode(params)
        try:
            data = json.loads(http_get_bytes(url, timeout=40))
        except Exception as e:
            log(f"[skyscanner] search {out_date} failed: {type(e).__name__}: {e}")
            continue
        itineraries = [it for it in (data.get("itineraries") or []) if it.get("price") is not None]
        if not itineraries:
            continue
        best = min(itineraries, key=lambda it: float(it["price"]))
        legs = best.get("legs") or []
        airlines, codes = set(), []
        for leg in legs:
            for a in leg.get("airlines") or []:
                if a.get("name"):
                    airlines.add(a["name"])
            segments = leg.get("flights") or []
            points = segments or [leg]
            for seg in points:
                dep = (seg.get("departure_airport") or {}).get("id", "")
                arr = (seg.get("arrival_airport") or {}).get("id", "")
                for code in (dep, arr):
                    if code and (not codes or codes[-1] != code):
                        codes.append(code)
                if seg.get("airline"):
                    airlines.add(seg["airline"])
        booking_link = ""
        options = best.get("booking_options") or []
        if options:
            booking_link = options[0].get("link") or ""
        if not booking_link:
            booking_link = ((data.get("search_metadata") or {}).get("skyscanner_flights_url") or "")
        if not booking_link:
            booking_link = skyscanner_search_url(out_date, None if oneway else return_date)
        dep_time = ""
        if legs:
            dep_time = (legs[0].get("departure_airport") or {}).get("time") or ""
        deals.append(
            {
                "price": int(round(float(best["price"]))),
                "airlines": sorted(airlines),
                "route": codes,
                "out_date": out_date,
                "return_date": None if oneway else return_date,
                "dep_time": dep_time,
                "url": booking_link,
                "source": "Skyscanner (via SerpApi)",
            }
        )
        log(f"[skyscanner] {'one-way' if oneway else 'round-trip'} {out_date}: cheapest ${deals[-1]['price']}")
    return deals


def _legs_route(flight_obj):
    codes = []
    for leg in get_attr(flight_obj, "flights", []) or []:
        for side in ("from_airport", "to_airport"):
            ap = get_attr(leg, side)
            code = get_attr(ap, "code") if ap is not None else None
            if code and (not codes or codes[-1] != code):
                codes.append(code)
    return codes


def fetch_fast_flights_deals(oneway=False):
    """Free no-key Google Flights scrape via the fast-flights library (v3 and v2 APIs).
    oneway=True searches a single ATL→BOM leg on each sampled departure date."""
    deals = []
    try:
        import fast_flights  # type: ignore
    except Exception as e:
        log(f"[flights] fast_flights import failed: {e}")
        return deals

    for out_date, return_date in candidate_windows():
        try:
            if hasattr(fast_flights, "create_query") and hasattr(fast_flights, "FlightQuery"):
                flight_queries = [
                    fast_flights.FlightQuery(date=out_date, from_airport=ORIGIN, to_airport=DESTINATION)
                ]
                if not oneway:
                    flight_queries.append(
                        fast_flights.FlightQuery(date=return_date, from_airport=DESTINATION, to_airport=ORIGIN)
                    )
                q = fast_flights.create_query(
                    flights=flight_queries,
                    trip="one-way" if oneway else "round-trip",
                    seat="economy",
                    passengers=fast_flights.Passengers(adults=1),
                    currency="USD",
                )
                url = q.url()
                result = fast_flights.get_flights(q)
            else:  # fast-flights v2 API
                flight_data = [
                    fast_flights.FlightData(date=out_date, from_airport=ORIGIN, to_airport=DESTINATION)
                ]
                if not oneway:
                    flight_data.append(
                        fast_flights.FlightData(date=return_date, from_airport=DESTINATION, to_airport=ORIGIN)
                    )
                result = fast_flights.get_flights(
                    flight_data=flight_data,
                    trip="one-way" if oneway else "round-trip",
                    seat="economy",
                    passengers=fast_flights.Passengers(adults=1),
                )
                url = (
                    plain_google_flights_oneway_url(out_date)
                    if oneway
                    else plain_google_flights_url(out_date, return_date)
                )
        except Exception as e:
            label = f"one-way {out_date}" if oneway else f"{out_date}..{return_date}"
            log(f"[flights] search {label} failed: {type(e).__name__}: {e}")
            continue

        flights = list(result) if result is not None else []
        priced = [f for f in flights if get_attr(f, "price") is not None]
        if not priced:
            log(f"[flights] no priced flights returned for {out_date}")
            continue
        best = min(priced, key=lambda f: get_attr(f, "price"))
        airlines = get_attr(best, "airlines", []) or []
        if isinstance(airlines, str):
            airlines = [airlines]
        deals.append(
            {
                "price": int(get_attr(best, "price")),
                "airlines": [str(a) for a in airlines],
                "route": _legs_route(best),
                "out_date": out_date,
                "return_date": None if oneway else return_date,
                "dep_time": "",
                "url": url,
                "source": "Google Flights (live scrape)",
            }
        )
        kind = "one-way" if oneway else f"{out_date}..{return_date}"
        log(f"[flights] {kind} {out_date}: cheapest ${deals[-1]['price']}")
    return deals


def _top3(deals):
    """Cheapest MAX_DEALS deals, de-duplicated by price/airline/departure date."""
    deals.sort(key=lambda d: d["price"])
    seen, top = set(), []
    for d in deals:
        key = (d["price"], tuple(d["airlines"]), d["out_date"].isoformat())
        if key in seen:
            continue
        seen.add(key)
        top.append(d)
        if len(top) >= MAX_DEALS:
            break
    return top


def get_top_deals():
    """Round-trip: returns (top_deals, fallback_windows). Fallback windows are
    used only if no live prices could be fetched at all."""
    windows = candidate_windows()
    api_key = os.environ.get("SERPAPI_API_KEY", "").strip()
    deals = []
    if api_key:
        if os.environ.get("FLIGHT_SOURCE", "").strip().lower() == "skyscanner":
            deals = fetch_skyscanner_deals(api_key)
            if deals:
                log(f"[flights] Skyscanner returned {len(deals)} window(s)")
        if not deals:
            deals = fetch_serpapi_deals(api_key)
            if deals:
                log(f"[flights] SerpApi returned {len(deals)} window(s)")
    if not deals:
        deals = fetch_fast_flights_deals()
        if deals:
            log(f"[flights] live scrape returned {len(deals)} window(s)")
    if not deals:
        return [], windows
    return _top3(deals), windows


def get_top_oneway_deals():
    """One-way ATL→BOM: returns (top_deals, fallback_dates).
    Fallback dates are used only if no live prices could be fetched at all."""
    dates = candidate_departure_dates()
    api_key = os.environ.get("SERPAPI_API_KEY", "").strip()
    deals = []
    if api_key:
        if os.environ.get("FLIGHT_SOURCE", "").strip().lower() == "skyscanner":
            deals = fetch_skyscanner_deals(api_key, oneway=True)
            if deals:
                log(f"[oneway] Skyscanner returned {len(deals)} date(s)")
        if not deals:
            deals = fetch_serpapi_deals(api_key, oneway=True)
            if deals:
                log(f"[oneway] SerpApi returned {len(deals)} date(s)")
    if not deals:
        deals = fetch_fast_flights_deals(oneway=True)
        if deals:
            log(f"[oneway] live scrape returned {len(deals)} date(s)")
    if not deals:
        return [], dates
    return _top3(deals), dates


def format_flights_section(deals, fallback_windows):
    lines = [f"✈️ <b>Flight deals: {ORIGIN} ({ORIGIN_CITY}) → {DESTINATION} ({DESTINATION_CITY})</b>"]
    lines.append("<i>Round-trip, economy · cheapest windows sampled across the next ~6 months</i>")
    if not deals:
        lines.append(
            "⚠️ Live prices could not be fetched this run (free scraping is sometimes blocked). "
            "Tap a window below to see the current cheapest fares:"
        )
        for out_date, return_date in fallback_windows[:MAX_DEALS]:
            url = html.escape(plain_google_flights_url(out_date, return_date), quote=True)
            lines.append(
                f"• <a href=\"{url}\">Check {out_date.strftime('%b %d, %Y')} → {return_date.strftime('%b %d, %Y')}</a> on Google Flights"
            )
        if fallback_windows:
            first_out, first_ret = fallback_windows[0]
            sky = html.escape(skyscanner_search_url(first_out, first_ret), quote=True)
            lines.append(f"🔍 <a href=\"{sky}\">Compare the same dates on Skyscanner</a>")
        return "\n".join(lines)

    source = deals[0].get("source", "Google Flights")
    lines.append(f"<i>Cheapest {len(deals)} found · via {html.escape(source)} · confirm fare at the link (prices change fast)</i>")
    for i, d in enumerate(deals, 1):
        trip_len = (d["return_date"] - d["out_date"]).days
        airline_str = ", ".join(d["airlines"]) if d["airlines"] else "See link for airline"
        dep = f" · departs {html.escape(d['dep_time'])}" if d.get("dep_time") else ""
        site = "Skyscanner" if "Skyscanner" in d.get("source", "") else "Google Flights"
        url = html.escape(d["url"], quote=True)
        lines.append(
            f"{i}. 💰 <b>${d['price']}</b> round-trip — {html.escape(airline_str)}\n"
            f"     📅 {d['out_date'].strftime('%a, %b %d, %Y')} → {d['return_date'].strftime('%a, %b %d, %Y')} ({trip_len} days){dep}\n"
            f"     ✈️ {html.escape(route_str(d))}\n"
            f"     🔗 <a href=\"{url}\">Check this fare on {site}</a>"
        )
    sky = html.escape(skyscanner_search_url(deals[0]["out_date"], deals[0]["return_date"]), quote=True)
    lines.append(f"🔍 <a href=\"{sky}\">Compare the cheapest dates on Skyscanner</a>")
    return "\n".join(lines)


def format_oneway_section(deals, fallback_dates):
    lines = [f"🎫 <b>One-way: {ORIGIN} ({ORIGIN_CITY}) → {DESTINATION} ({DESTINATION_CITY})</b>"]
    lines.append("<i>One-way, economy · cheapest fares sampled across the next ~6 months</i>")
    if not deals:
        lines.append(
            "⚠️ Live one-way prices could not be fetched this run (free scraping is sometimes blocked). "
            "Tap a date below to see the current cheapest one-way fares:"
        )
        for dep_date in fallback_dates[:MAX_DEALS]:
            url = html.escape(plain_google_flights_oneway_url(dep_date), quote=True)
            lines.append(
                f"• <a href=\"{url}\">Check one-way on {dep_date.strftime('%a, %b %d, %Y')}</a> on Google Flights"
            )
        if fallback_dates:
            sky = html.escape(skyscanner_search_url(fallback_dates[0]), quote=True)
            lines.append(f"🔍 <a href=\"{sky}\">Compare one-way on Skyscanner</a>")
        return "\n".join(lines)

    threshold = oneway_alert_threshold()
    source = deals[0].get("source", "Google Flights")
    if deals[0]["price"] <= threshold:
        lines.append(
            f"🚨 <b>ONE-WAY DEAL ALERT:</b> ${deals[0]['price']} — at/under the ${threshold} alert threshold!"
        )
    lines.append(f"<i>Cheapest {len(deals)} found · via {html.escape(source)} · confirm fare at the link (prices change fast)</i>")
    for i, d in enumerate(deals, 1):
        airline_str = ", ".join(d["airlines"]) if d["airlines"] else "See link for airline"
        dep = f" · departs {html.escape(d['dep_time'])}" if d.get("dep_time") else ""
        flag = " 🚨" if d["price"] <= threshold else ""
        site = "Skyscanner" if "Skyscanner" in d.get("source", "") else "Google Flights"
        url = html.escape(d["url"], quote=True)
        lines.append(
            f"{i}. 💰 <b>${d['price']}</b> one-way — {html.escape(airline_str)}{flag}\n"
            f"     📅 {d['out_date'].strftime('%a, %b %d, %Y')}{dep}\n"
            f"     ✈️ {html.escape(route_str(d))}\n"
            f"     🔗 <a href=\"{url}\">Check this fare on {site}</a>"
        )
    sky = html.escape(skyscanner_search_url(deals[0]["out_date"]), quote=True)
    lines.append(f"🔍 <a href=\"{sky}\">Compare one-way on Skyscanner</a>")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# Telegram
# --------------------------------------------------------------------------- #
def build_telegram_payload(token, chat_id, text):
    return {
        "method_url": f"https://api.telegram.org/bot{token}/sendMessage",
        "payload": {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
    }


def send_telegram(token, chat_id, text):
    req_data = build_telegram_payload(token, chat_id, text)
    body = json.dumps(req_data["payload"]).encode("utf-8")
    req = urllib.request.Request(
        req_data["method_url"],
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8", "ignore"))
    except urllib.error.HTTPError as e:
        # Telegram puts the human-readable reason in the body
        # (e.g. "Bad Request: chat not found", "Forbidden: bot can't initiate...").
        # Surface only that description — never the URL, which contains the token.
        detail = ""
        try:
            body = json.loads(e.read().decode("utf-8", "ignore"))
            detail = body.get("description") or body.get("error") or ""
        except Exception:
            pass
        raise RuntimeError(f"Telegram HTTP {e.code}: {detail or e.reason}") from None
    if not data.get("ok"):
        raise RuntimeError(f"Telegram API error: {data.get('description', data)}")
    return data


def chunk_sections(sections, limit=TELEGRAM_LIMIT):
    """Join sections into <=limit messages.

    Oversized sections are split at LINE boundaries only — never mid-line.
    Every line this bot emits is tag-balanced on its own (one headline link,
    one flight line), so each resulting message stays valid Telegram HTML.
    Slicing by raw characters could cut through an <a href="..."> tag and
    Telegram would reject the whole message."""
    messages, current = [], ""
    for section in sections:
        if len(section) <= limit:
            candidate = f"{current}\n\n{section}" if current else section
            if len(candidate) > limit:
                messages.append(current)
                current = section
            else:
                current = candidate
            continue
        # Oversized section: flush pending text, then pack its lines.
        if current:
            messages.append(current)
            current = ""
        chunk = ""
        for line in section.split("\n"):
            if len(line) > limit:  # pathological single line: hard-split as last resort
                if chunk:
                    messages.append(chunk)
                    chunk = ""
                for i in range(0, len(line), limit):
                    messages.append(line[i : i + limit])
                continue
            candidate = f"{chunk}\n{line}" if chunk else line
            if len(candidate) > limit:
                messages.append(chunk)
                chunk = line
            else:
                chunk = candidate
        current = chunk  # next section may still join if it fits
    if current:
        messages.append(current)
    return messages or ["No update content."]


# --------------------------------------------------------------------------- #
# Assembly
# --------------------------------------------------------------------------- #
def header_section():
    now = datetime.now(ATLANTA_TZ)
    if 5 <= now.hour < 12:
        greeting = "Morning"
    elif 12 <= now.hour < 17:
        greeting = "Afternoon"
    else:
        greeting = "Evening"
    stamp = now.strftime("%a, %b %d, %Y · %I:%M %p Atlanta time")
    return (
        f"✈️🗞️ <b>{greeting} update</b> — {html.escape(stamp)}\n"
        f"<i>ATL → Mumbai flights (round-trip &amp; one-way) · Surat / Gujarat / India news</i>"
    )


def footer_section(include_prices=True):
    now = datetime.now(ATLANTA_TZ)
    if include_prices:
        return (
            f"<i>Prices checked {now.strftime('%I:%M %p ET')}. Fares change — always confirm at the link before booking. "
            f"Sent 10 AM &amp; 10 PM Atlanta time.</i>"
        )
    return "<i>Sent 10 AM &amp; 10 PM Atlanta time.</i>"


def build_messages(mode, mark_seen_enabled=True):
    """Returns (messages, fresh_news_items_to_mark_seen)."""
    if mode == "test":
        return (["✅ <b>Telegram bot connected.</b>\nYour twice-daily ATL→Mumbai deals + Surat news bot is working."], [])

    sections = [header_section()]
    fresh = []

    if mode in ("all", "flights"):
        deals, fallback_windows = get_top_deals()
        sections.append(format_flights_section(deals, fallback_windows))

    if mode in ("all", "oneway"):
        oneway_deals, fallback_dates = get_top_oneway_deals()
        sections.append(format_oneway_section(oneway_deals, fallback_dates))

    if mode in ("all", "news"):
        seen_path = os.environ.get("SEEN_FILE", ".state/seen.json")
        seen = load_seen(seen_path) if mark_seen_enabled else {}
        raw_sections = fetch_news_sections()
        if mark_seen_enabled:
            sections_news, fresh = filter_unseen(raw_sections, seen)
        else:
            sections_news, fresh = raw_sections, []
        sections.append(format_news_section("🔴", "From Surat", sections_news.get("surat", [])))
        sections.append(format_news_section("🌴", "Gujarat", sections_news.get("gujarat", [])))
        sections.append(format_news_section("🇮🇳", "India", sections_news.get("india", [])))

    sections.append(footer_section(include_prices=mode in ("all", "flights", "oneway")))
    return chunk_sections(sections), fresh


def parse_chat_ids():
    """Recipients from TELEGRAM_CHAT_ID and/or TELEGRAM_CHAT_IDS.

    Each variable may hold one id or several separated by commas, semicolons
    or whitespace (e.g. "111222333, 444555666, -1001234567890" for a group).
    Duplicates are removed, order preserved. Chat ids are never logged."""
    ids = []
    for key in ("TELEGRAM_CHAT_ID", "TELEGRAM_CHAT_IDS"):
        raw = os.environ.get(key, "")
        for part in re.split(r"[\s,;]+", raw.strip()):
            if not part:
                continue
            if not re.fullmatch(r"-?\d+", part):
                log(f"[telegram] ignoring invalid chat id entry in {key}")
                continue
            if part not in ids:
                ids.append(part)
    return ids


def read_last_send(path):
    """UTC datetime of the last full update, or None.

    Fails open: any missing/corrupt file means "no recent send", so a broken
    state file can only ever cause a duplicate, never a missed update.
    """
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return datetime.fromisoformat(json.load(fh)["sent_at"])
    except Exception:
        return None


def write_last_send(path):
    """Record that a full update was just delivered (best effort)."""
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"sent_at": datetime.now(timezone.utc).isoformat()}, fh)
    except Exception as e:
        log(f"[guard] could not write {path} ({type(e).__name__}: {e}); "
            f"the next run may re-send the update")


def main(argv=None):
    parser = argparse.ArgumentParser(description="ATL->BOM deals + Surat news Telegram bot")
    parser.add_argument("--mode", choices=["all", "flights", "oneway", "news", "test"], default="all")
    parser.add_argument("--dry-run", action="store_true", help="Print message(s) instead of sending")
    parser.add_argument("--no-mark-seen", action="store_true", help="Do not update the news de-duplication cache")
    parser.add_argument("--force", action="store_true",
                        help="Send even if a full update went out within MIN_SEND_GAP_MINUTES")
    args = parser.parse_args(argv)

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    recipients = parse_chat_ids()
    if not args.dry_run and (not token or not recipients):
        log(
            "ERROR: TELEGRAM_BOT_TOKEN and at least one chat id are not set.\n"
            "Set TELEGRAM_CHAT_ID to one id, or several comma-separated ids\n"
            "(or use TELEGRAM_CHAT_IDS) for multiple Telegram accounts.\n"
            "For local dry-run use:  python bot.py --dry-run\n"
            "On GitHub Actions add them under Settings > Secrets and variables > Actions. See README.md."
        )
        return 2

    mark_seen_enabled = not (args.dry_run or args.no_mark_seen)

    # Duplicate-send guard. More than one trigger can target the same slot —
    # GitHub's own `schedule` cron (which fires late, sometimes hours, on a
    # free plan) plus the external scheduler that calls workflow_dispatch.
    # If a full update already went out recently, skip rather than send the
    # same content twice. `test` pings and --dry-run are never blocked.
    if not args.dry_run and not args.force and args.mode != "test":
        gap_min = int(os.environ.get("MIN_SEND_GAP_MINUTES", "360"))
        last = read_last_send(os.environ.get("LAST_SEND_FILE", ".state/last_send.json"))
        if last is not None:
            ago = datetime.now(timezone.utc) - last
            if ago < timedelta(minutes=gap_min):
                log(
                    f"[guard] a full update already went out "
                    f"{int(ago.total_seconds() // 60)} min ago (gap {gap_min} min) — "
                    f"skipping so you do not get a duplicate. Use --force to send anyway."
                )
                return 0

    messages, fresh = build_messages(args.mode, mark_seen_enabled=mark_seen_enabled)

    if args.dry_run:
        for i, m in enumerate(messages, 1):
            print(f"\n===== MESSAGE {i}/{len(messages)} ({len(m)} chars) =====\n")
            print(m)
        log(f"[dry-run] {len(messages)} message(s), {len(fresh)} fresh headline(s) (not marked seen)")
        return 0

    successes, failures = 0, []
    for idx, chat_id in enumerate(recipients, 1):
        try:
            for m in messages:
                send_telegram(token, chat_id, m)
            successes += 1
            log(f"[telegram] sent {len(messages)} message(s) to recipient #{idx}")
        except Exception as e:
            # One recipient blocking the bot (or a wrong id) must not stop
            # delivery to everyone else. Ids are never logged, only positions.
            failures.append(idx)
            log(f"[telegram] recipient #{idx} failed: {type(e).__name__}: {e}")

    if successes and args.mode != "test":
        # Remember the send so a second trigger firing for the same slot is
        # suppressed by the guard above (test pings are not full updates).
        write_last_send(os.environ.get("LAST_SEND_FILE", ".state/last_send.json"))

    if fresh and successes:
        seen_path = os.environ.get("SEEN_FILE", ".state/seen.json")
        save_seen(seen_path, mark_seen(load_seen(seen_path), fresh))
        log(f"[news] marked {len(fresh)} headline(s) as seen")

    if failures:
        log(f"[telegram] WARNING: {len(failures)} of {len(recipients)} recipient(s) failed "
            f"(positions {failures}). Common cause: that account has not tapped Start on the bot, "
            f"or has blocked it. Remove/fix its chat id in the secrets.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
