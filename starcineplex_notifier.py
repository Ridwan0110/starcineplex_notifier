"""Star Cineplex ticket availability checker and Discord webhook notifier.

Uses Star Cineplex's underlying public catalog and inventory APIs
(api.kichole.com) without browser automation (no Selenium/Playwright).
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

__version__ = "0.3.0"

API_BASE_URL = "https://api.kichole.com"
SITE_BASE_URL = "https://starcineplex.com"
DHAKA_TZ = timezone(timedelta(hours=6))

BOOKABLE_SHOW_STATUSES = frozenset({"selling", "published", "scheduled"})
ONLINE_SALES_CHANNELS = frozenset({"", "both", "online"})
SLUG_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

DEFAULT_CONFIG_PATH = Path("config.json")
DEFAULT_STATE_PATH = Path("notified_state.json")

logger = logging.getLogger("starcineplex_notifier")


class StarCineplexError(RuntimeError):
    """Raised when the Star Cineplex API cannot be queried reliably."""


@dataclass(frozen=True)
class ShowInfo:
    """Normalized details for a single Star Cineplex showtime."""

    show_id: str
    date: str
    time: str
    status: str
    format: str
    venue_id: str
    venue_name: str
    available_seats: int
    total_seats: int
    sales_channel: str
    cutoff_minutes: int
    is_bookable_now: bool
    hall_id: str = ""
    hall_name: str = ""
    hall_tier: str = ""
    seat_url: str = ""


@dataclass(frozen=True)
class ShowFilters:
    """Optional filters restricting which showtimes count as available."""

    dates: tuple[str, ...] = ()
    halls: tuple[str, ...] = ()
    tiers: tuple[str, ...] = ()
    venues: tuple[str, ...] = ()
    formats: tuple[str, ...] = ()
    min_seats: int = 1

    @property
    def is_active(self) -> bool:
        return bool(
            self.dates
            or self.halls
            or self.tiers
            or self.venues
            or self.formats
            or self.min_seats > 1
        )

    def describe(self) -> str:
        parts: list[str] = []
        if self.dates:
            parts.append(f"dates={','.join(self.dates)}")
        if self.halls:
            parts.append(f"halls={','.join(self.halls)}")
        if self.tiers:
            parts.append(f"tiers={','.join(self.tiers)}")
        if self.venues:
            parts.append(f"venues={','.join(self.venues)}")
        if self.formats:
            parts.append(f"formats={','.join(self.formats)}")
        if self.min_seats > 1:
            parts.append(f"min_seats>={self.min_seats}")
        return ", ".join(parts)


@dataclass
class MovieAvailability:
    """Aggregated ticket availability assessment for a Star Cineplex movie."""

    slug: str
    movie_id: str
    title_en: str
    title_bn: str
    url: str
    poster_url: str | None
    release_date: str | None
    local_release_date: str | None
    formats: list[str]
    is_now_showing: bool
    is_upcoming: bool
    in_on_sale_listing: bool
    is_approved: bool
    is_archived: bool
    total_shows_count: int
    active_shows_count: int
    today_or_future_shows_count: int
    future_bookable_shows_count: int
    available_seats_total: int
    available_dates: list[str] = field(default_factory=list)
    shows_by_branch: dict[str, list[ShowInfo]] = field(default_factory=dict)
    is_available: bool = False
    reason: str = ""


def parse_movie_slug(url_or_slug: str) -> str:
    """Extract and validate a movie slug from a Star Cineplex URL or raw slug."""
    raw = url_or_slug.strip()
    if not raw:
        raise ValueError("Movie URL or slug cannot be empty.")

    if "://" in raw or raw.startswith("starcineplex.com"):
        if "://" not in raw:
            raw = f"https://{raw}"
        parsed = urlparse(raw)
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2 and parts[0] == "movies":
            slug = parts[1]
        elif parts:
            slug = parts[-1]
        else:
            raise ValueError(f"Could not extract movie slug from URL: {url_or_slug}")
    else:
        slug = raw.strip("/")

    slug = slug.lower()
    if not SLUG_PATTERN.match(slug):
        raise ValueError(f"Invalid movie slug '{slug}' from '{url_or_slug}'.")
    return slug


def _build_session(timeout: float = 20.0) -> requests.Session:
    """Create an HTTP session with retry/backoff for transient network errors."""
    session = requests.Session()
    retry = Retry(
        total=3,
        connect=3,
        read=3,
        status=3,
        backoff_factor=0.8,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET", "POST"),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update(
        {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json",
            "Origin": SITE_BASE_URL,
            "Referer": f"{SITE_BASE_URL}/",
        }
    )
    session.request = _wrap_timeout(session.request, timeout)  # type: ignore[method-assign]
    return session


def _wrap_timeout(request_fn: Any, default_timeout: float) -> Any:
    def wrapped(method: str, url: str, **kwargs: Any) -> requests.Response:
        kwargs.setdefault("timeout", default_timeout)
        return request_fn(method, url, **kwargs)

    return wrapped


class StarCineplexClient:
    """Lightweight HTTP client for Star Cineplex catalog and inventory APIs."""

    def __init__(
        self,
        api_base_url: str = API_BASE_URL,
        session: requests.Session | None = None,
        timeout: float = 20.0,
    ) -> None:
        self.api_base_url = api_base_url.rstrip("/")
        self.session = session or _build_session(timeout=timeout)
        self._venues_cache: dict[str, str] | None = None
        self._halls_cache: dict[str, dict[str, Any]] | None = None
        self._listing_ids_cache: set[str] | None = None

    def _get_json(self, path: str, allow_404: bool = False) -> Any:
        url = f"{self.api_base_url}{path}"
        try:
            resp = self.session.get(url)
        except requests.RequestException as exc:
            raise StarCineplexError(f"Network error requesting {url}: {exc}") from exc

        if allow_404 and resp.status_code == 404:
            return None
        if resp.status_code >= 400:
            raise StarCineplexError(
                f"HTTP {resp.status_code} from {url}: {resp.text[:300]}"
            )
        try:
            return resp.json()
        except ValueError as exc:
            raise StarCineplexError(f"Invalid JSON from {url}: {exc}") from exc

    def get_movie(self, slug: str) -> dict[str, Any] | None:
        """Fetch detailed catalog metadata for a single movie slug."""
        return self._get_json(f"/catalog/api/movies/{slug}", allow_404=True)

    def get_on_sale_movie_ids(self, refresh: bool = False) -> set[str]:
        """Fetch movie UUIDs currently listed as on-sale in inventory."""
        if self._listing_ids_cache is not None and not refresh:
            return self._listing_ids_cache
        data = self._get_json("/inventory/api/shows/listing-movie-ids") or {}
        ids = set(data.get("onSaleMovieIds") or [])
        self._listing_ids_cache = ids
        return ids

    def get_shows(self, movie_id: str) -> list[dict[str, Any]]:
        """Fetch all showtime records for a movie UUID."""
        data = self._get_json(f"/inventory/api/shows?movieId={movie_id}")
        return data if isinstance(data, list) else []

    def get_venues_map(self, refresh: bool = False) -> dict[str, str]:
        """Fetch Star Cineplex branch names keyed by venue UUID."""
        if self._venues_cache is not None and not refresh:
            return self._venues_cache
        try:
            venues = self._get_json("/catalog/api/venues")
        except StarCineplexError as exc:
            logger.warning("Could not fetch venue names (%s); using IDs.", exc)
            return {}

        mapping: dict[str, str] = {}
        if isinstance(venues, list):
            for venue in venues:
                vid = venue.get("id")
                name_obj = venue.get("name")
                if isinstance(name_obj, dict):
                    name = name_obj.get("en") or name_obj.get("bn") or vid
                else:
                    name = str(name_obj or vid)
                if vid:
                    mapping[vid] = name
        self._venues_cache = mapping
        return mapping

    def get_halls_map(self, refresh: bool = False) -> dict[str, dict[str, Any]]:
        """Fetch hall names, tiers, venues, and capacities keyed by hall UUID."""
        if self._halls_cache is not None and not refresh:
            return self._halls_cache
        try:
            halls = self._get_json("/catalog/api/halls")
        except StarCineplexError as exc:
            logger.warning("Could not fetch hall metadata (%s); hall filtering limited.", exc)
            return {}

        mapping: dict[str, dict[str, Any]] = {}
        if isinstance(halls, list):
            for hall in halls:
                hid = hall.get("id")
                if not hid:
                    continue
                name = _extract_localized(hall.get("name"), hid)
                tier = str(hall.get("tier") or "")
                venue_name = _extract_localized(hall.get("venueName"), "")
                capacity = int(hall.get("capacity") or 0)
                mapping[hid] = {
                    "name": name,
                    "tier": tier,
                    "venue_name": venue_name,
                    "capacity": capacity,
                }
        self._halls_cache = mapping
        return mapping

    def get_catalog_movies(self, listing: str | None = None) -> list[dict[str, Any]]:
        """Fetch catalog movie summaries (optionally filtered by 'on-sale' or 'coming-soon')."""
        path = "/catalog/api/movies"
        if listing:
            path = f"{path}?listing={listing}"
        try:
            data = self._get_json(path)
            return data if isinstance(data, list) else []
        except StarCineplexError as exc:
            logger.warning("Could not fetch movie catalog list (%s).", exc)
            return []

    def clear_cycle_caches(self) -> None:
        """Reset per-poll caches between monitoring iterations."""
        self._venues_cache = None
        self._halls_cache = None
        self._listing_ids_cache = None


def _extract_localized(value: Any, fallback: str = "") -> str:
    if isinstance(value, dict):
        return str(value.get("en") or value.get("bn") or fallback)
    if value is None:
        return fallback
    return str(value)


def _parse_show_datetime(date_str: str, time_str: str) -> datetime | None:
    if not date_str:
        return None
    clean_time = (time_str or "00:00").strip()
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(f"{date_str} {clean_time}", fmt).replace(
                tzinfo=DHAKA_TZ
            )
        except ValueError:
            continue
    return None


def _matches_any(value: str, patterns: tuple[str, ...]) -> bool:
    if not patterns:
        return True
    lowered = value.lower()
    return any(p.lower() in lowered for p in patterns)


def _is_bookable_show(
    show: dict[str, Any],
    today_bd: str,
    now_bd: datetime,
    venues_map: dict[str, str],
    halls_map: dict[str, dict[str, Any]],
    filters: ShowFilters | None = None,
) -> tuple[bool, ShowInfo | None]:
    """Check whether a raw show record is online-sellable and matches optional filters."""
    active_filters = filters or ShowFilters()

    status = str(show.get("status") or "").strip()
    if status.lower() not in BOOKABLE_SHOW_STATUSES:
        return False, None

    channel = str(
        show.get("effectiveSalesChannel") or show.get("salesChannel") or ""
    ).strip()
    if channel.lower() not in ONLINE_SALES_CHANNELS:
        return False, None

    available_seats = int(show.get("availableSeats") or 0)
    if available_seats <= 0 or available_seats < max(1, active_filters.min_seats):
        return False, None

    date_str = str(show.get("date") or "").strip()
    if not date_str or date_str < today_bd:
        return False, None
    if active_filters.dates and date_str not in active_filters.dates:
        return False, None

    time_str = str(show.get("time") or "").strip()
    cutoff = int(
        show.get("effectiveOnlineSalesCutoffMinutes")
        or show.get("onlineSalesCutoffMinutes")
        or 0
    )
    show_dt = _parse_show_datetime(date_str, time_str)
    is_bookable_now = bool(
        show_dt is not None and (show_dt - timedelta(minutes=cutoff)) > now_bd
    )

    venue_id = str(show.get("venueId") or "")
    venue_name = venues_map.get(venue_id, venue_id or "Unknown Branch")
    if not _matches_any(venue_name, active_filters.venues):
        return False, None

    hall_id = str(show.get("hallId") or "")
    hall_meta = halls_map.get(hall_id, {})
    hall_name = hall_meta.get("name") or hall_id
    hall_tier = hall_meta.get("tier") or ""
    if not _matches_any(hall_name, active_filters.halls):
        return False, None
    if not _matches_any(hall_tier, active_filters.tiers):
        return False, None

    show_format = str(show.get("format") or "2D")
    if active_filters.formats and not any(
        f.lower() == show_format.lower() for f in active_filters.formats
    ):
        return False, None

    show_id = str(show.get("id") or "")
    info = ShowInfo(
        show_id=show_id,
        date=date_str,
        time=time_str,
        status=status,
        format=show_format,
        venue_id=venue_id,
        venue_name=venue_name,
        available_seats=available_seats,
        total_seats=int(show.get("totalSeats") or 0),
        sales_channel=channel or "Both",
        cutoff_minutes=cutoff,
        is_bookable_now=is_bookable_now,
        hall_id=hall_id,
        hall_name=hall_name,
        hall_tier=hall_tier,
        seat_url=f"{SITE_BASE_URL}/shows/{show_id}/seats" if show_id else "",
    )
    return True, info


def evaluate_movie_availability(
    client: StarCineplexClient,
    url_or_slug: str,
    *,
    strict_future: bool = False,
    filters: ShowFilters | None = None,
    now: datetime | None = None,
) -> MovieAvailability:
    """Evaluate whether a Star Cineplex movie is currently open for ticket purchase.

    Signals verified against Star Cineplex's frontend and backend:
    1. Movie exists, is approved, and is not manually archived.
    2. Catalog detail reports ``isNowShowing=True`` (and not ``isUpcoming=True``).
    3. Movie ID appears in ``/inventory/api/shows/listing-movie-ids`` ``onSaleMovieIds``.
    4. Inventory has >= 1 show on or after today (BD time) with status in
       ``{Selling, Published, Scheduled}``, online-enabled sales channel, and
       ``availableSeats > 0`` matching any configured ``ShowFilters``.
    """
    active_filters = filters or ShowFilters()
    slug = parse_movie_slug(url_or_slug)
    movie_url = f"{SITE_BASE_URL}/movies/{slug}"
    now_bd = (now or datetime.now(DHAKA_TZ)).astimezone(DHAKA_TZ)
    today_bd = now_bd.strftime("%Y-%m-%d")

    movie = client.get_movie(slug)
    if not movie:
        return MovieAvailability(
            slug=slug,
            movie_id="",
            title_en=slug,
            title_bn="",
            url=movie_url,
            poster_url=None,
            release_date=None,
            local_release_date=None,
            formats=[],
            is_now_showing=False,
            is_upcoming=False,
            in_on_sale_listing=False,
            is_approved=False,
            is_archived=False,
            total_shows_count=0,
            active_shows_count=0,
            today_or_future_shows_count=0,
            future_bookable_shows_count=0,
            available_seats_total=0,
            is_available=False,
            reason="Movie slug not found in Star Cineplex catalog (404).",
        )

    movie_id = str(movie.get("id") or "")
    title_obj = movie.get("title") or {}
    title_en = _extract_localized(title_obj, slug)
    title_bn = str(title_obj.get("bn") or "") if isinstance(title_obj, dict) else ""

    is_now_showing = bool(movie.get("isNowShowing"))
    is_upcoming = bool(movie.get("isUpcoming"))
    is_archived = movie.get("manuallyArchivedAtUtc") is not None
    approval_status = str(movie.get("approvalStatus") or "Approved")
    is_approved = approval_status == "Approved"

    on_sale_ids = client.get_on_sale_movie_ids()
    in_on_sale_listing = movie_id in on_sale_ids

    shows_raw = client.get_shows(movie_id) if movie_id else []
    venues_map = client.get_venues_map()
    halls_map = client.get_halls_map()

    active_shows_count = 0
    today_or_future_shows: list[ShowInfo] = []
    for raw_show in shows_raw:
        status = str(raw_show.get("status") or "").strip().lower()
        if status in BOOKABLE_SHOW_STATUSES:
            active_shows_count += 1
        ok, info = _is_bookable_show(
            raw_show, today_bd, now_bd, venues_map, halls_map, active_filters
        )
        if ok and info is not None:
            today_or_future_shows.append(info)

    future_bookable = [s for s in today_or_future_shows if s.is_bookable_now]
    relevant_shows = future_bookable if strict_future else today_or_future_shows

    shows_by_branch: dict[str, list[ShowInfo]] = {}
    for s in sorted(relevant_shows, key=lambda x: (x.date, x.time, x.venue_name, x.hall_name)):
        shows_by_branch.setdefault(s.venue_name, []).append(s)

    available_dates = sorted({s.date for s in relevant_shows})
    available_seats_total = sum(s.available_seats for s in relevant_shows)

    # Determine availability and clear human-readable reason.
    if is_archived:
        is_available = False
        reason = "Movie is archived."
    elif not is_approved:
        is_available = False
        reason = f"Movie approvalStatus is '{approval_status}'."
    elif is_upcoming and not is_now_showing:
        is_available = False
        reason = "Listed as Coming Soon (isUpcoming=True, isNowShowing=False)."
    elif not is_now_showing and not in_on_sale_listing:
        is_available = False
        reason = "Not marked Now Showing and not in inventory onSaleMovieIds."
    elif not relevant_shows:
        is_available = False
        if strict_future and today_or_future_shows:
            reason = "Only today's past/cutoff-closed shows remain; no future bookable shows."
        elif active_filters.is_active:
            reason = f"On sale, but 0 show(s) match filters ({active_filters.describe()})."
        else:
            reason = "No active online-bookable shows with available seats for today or later."
    else:
        is_available = True
        show_count = len(relevant_shows)
        branch_count = len(shows_by_branch)
        filter_note = f" [filtered: {active_filters.describe()}]" if active_filters.is_active else ""
        reason = (
            f"On sale with {show_count} show(s) across {branch_count} branch(es) "
            f"({available_seats_total} seats){filter_note}."
        )

    return MovieAvailability(
        slug=slug,
        movie_id=movie_id,
        title_en=title_en,
        title_bn=title_bn,
        url=movie_url,
        poster_url=movie.get("posterUrl"),
        release_date=movie.get("releaseDate"),
        local_release_date=movie.get("localReleaseDate"),
        formats=list(movie.get("formats") or []),
        is_now_showing=is_now_showing,
        is_upcoming=is_upcoming,
        in_on_sale_listing=in_on_sale_listing,
        is_approved=is_approved,
        is_archived=is_archived,
        total_shows_count=len(shows_raw),
        active_shows_count=active_shows_count,
        today_or_future_shows_count=len(today_or_future_shows),
        future_bookable_shows_count=len(future_bookable),
        available_seats_total=available_seats_total,
        available_dates=available_dates,
        shows_by_branch=shows_by_branch,
        is_available=is_available,
        reason=reason,
    )


def _format_alert_tag(trigger_kind: str, dates: list[str]) -> str:
    """Format a leading single-word-tag bracket prefix such as '[NEW 20-12]' or '[RESTOCK 20-12]'."""
    kind = (trigger_kind or "NEW").strip().upper()
    formatted_dates: list[str] = []
    for raw in dates:
        parts = raw.strip().split("-")
        if len(parts) == 3:
            dd_mm = f"{parts[2]}-{parts[1]}"
        else:
            dd_mm = raw.strip()
        if dd_mm and dd_mm not in formatted_dates:
            formatted_dates.append(dd_mm)
    if formatted_dates:
        return f"[{kind} {','.join(formatted_dates[:3])}]"
    return f"[{kind}]"


def build_discord_payload(
    availability: MovieAvailability,
    *,
    new_shows: list[ShowInfo] | None = None,
    mention: str | None = None,
    trigger_kind: str = "NEW",
) -> dict[str, Any]:
    """Format a rich Discord Webhook embed payload with direct seat-map links."""
    shows_to_display = (
        list(new_shows)
        if new_shows is not None
        else [s for shows in availability.shows_by_branch.values() for s in shows]
    )
    shows_to_display.sort(key=lambda x: (x.date, x.time, x.venue_name, x.hall_name))

    grouped: dict[tuple[str, str], list[ShowInfo]] = {}
    for s in shows_to_display:
        grouped.setdefault((s.venue_name, s.date), []).append(s)

    branch_lines: list[str] = []
    for (branch, date_str), shows in list(grouped.items())[:5]:
        branch_lines.append(f"**{branch}** ({date_str})")
        for s in shows[:4]:
            hall_part = f" · {s.hall_name}" if s.hall_name else ""
            if s.hall_tier and s.hall_tier.lower() not in s.hall_name.lower():
                hall_part += f" [{s.hall_tier}]"
            seats_part = (
                f"{s.available_seats}/{s.total_seats}"
                if s.total_seats
                else str(s.available_seats)
            )
            label = f"{s.time} ({s.format}{hall_part} · {seats_part} seats)"
            if s.seat_url:
                branch_lines.append(f"• [{label}]({s.seat_url})")
            else:
                branch_lines.append(f"• {label}")
        if len(shows) > 4:
            branch_lines.append(f"• *+{len(shows) - 4} more show(s)*")
    if len(grouped) > 5:
        branch_lines.append(
            f"*...and {len(grouped) - 5} more branch/date group(s)*"
        )

    display_dates = sorted({s.date for s in shows_to_display}) or availability.available_dates
    dates_text = ", ".join(display_dates[:5]) if display_dates else "Check website"
    if len(display_dates) > 5:
        dates_text += f" (+{len(display_dates) - 5} more)"

    formats_text = (
        ", ".join(sorted({s.format for s in shows_to_display}))
        or (", ".join(availability.formats) if availability.formats else "2D")
    )
    seats_total = (
        sum(s.available_seats for s in shows_to_display)
        if shows_to_display
        else availability.available_seats_total
    )

    title_display = availability.title_en
    if availability.title_bn and availability.title_bn != availability.title_en:
        title_display = f"{availability.title_en} ({availability.title_bn})"

    fields: list[dict[str, Any]] = [
        {"name": "Formats", "value": formats_text, "inline": True},
        {
            "name": "Matching Shows",
            "value": str(len(shows_to_display) or availability.today_or_future_shows_count),
            "inline": True,
        },
        {
            "name": "Available Seats",
            "value": f"{seats_total:,}",
            "inline": True,
        },
        {"name": "Show Dates", "value": dates_text, "inline": False},
    ]

    if branch_lines:
        schedule_value = "\n".join(branch_lines)
        if len(schedule_value) > 1000:
            # Trim line-by-line so markdown links don't break mid-URL
            trimmed: list[str] = []
            running = 0
            for line in branch_lines:
                if running + len(line) + 1 > 980:
                    trimmed.append("*...more shows on website*")
                    break
                trimmed.append(line)
                running += len(line) + 1
            schedule_value = "\n".join(trimmed)
        fields.append(
            {
                "name": "Showtimes (Click to Select Seats)",
                "value": schedule_value,
                "inline": False,
            }
        )

    fields.append(
        {
            "name": "Movie Page",
            "value": f"[View All Showtimes on Star Cineplex]({availability.url})",
            "inline": False,
        }
    )

    embed: dict[str, Any] = {
        "title": f"Tickets Available: {title_display}",
        "url": availability.url,
        "description": (
            f"**{availability.title_en}** has ticketed showtimes open on **{dates_text}**!"
        ),
        "color": 0x7F3E98,  # Star Cineplex brand purple
        "fields": fields,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "footer": {"text": "Star Cineplex Ticket Notifier"},
    }
    if availability.poster_url:
        embed["thumbnail"] = {"url": availability.poster_url}

    alert_tag = _format_alert_tag(trigger_kind, display_dates)
    mention_part = f"{mention.strip()} " if mention and mention.strip() else ""
    return {
        "username": "Star Cineplex Notifier",
        "content": (
            f"{alert_tag} {mention_part}🎟️ **{availability.title_en}** tickets are live ({dates_text})! {availability.url}"
        ),
        "embeds": [embed],
    }


def send_discord_alert(
    webhook_url: str,
    availability: MovieAvailability,
    session: requests.Session | None = None,
    *,
    new_shows: list[ShowInfo] | None = None,
    mention: str | None = None,
    trigger_kind: str = "NEW",
) -> None:
    """Send a Discord webhook notification, handling Discord rate limits."""
    if not webhook_url or not webhook_url.startswith("https://discord.com/api/webhooks/"):
        raise ValueError("Invalid Discord webhook URL.")

    http = session or requests.Session()
    payload = build_discord_payload(
        availability,
        new_shows=new_shows,
        mention=mention,
        trigger_kind=trigger_kind,
    )

    for attempt in range(3):
        resp = http.post(webhook_url, json=payload, timeout=15)
        if resp.status_code in (200, 204):
            logger.info("Sent Discord alert for '%s'.", availability.slug)
            return
        if resp.status_code == 429 and attempt < 2:
            retry_after = 1.5
            try:
                retry_after = float(resp.json().get("retry_after", retry_after))
            except ValueError:
                pass
            logger.warning("Discord rate limited; sleeping %.2fs", retry_after)
            time.sleep(retry_after)
            continue
        raise StarCineplexError(
            f"Discord webhook returned HTTP {resp.status_code}: {resp.text[:300]}"
        )


class NotificationState:
    """JSON-backed persistence to avoid duplicate Discord notifications."""

    def __init__(self, path: Path = DEFAULT_STATE_PATH) -> None:
        self.path = path
        self._data: dict[str, Any] = self._load()

    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"notified": {}}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("notified"), dict):
                return raw
        except (OSError, ValueError) as exc:
            logger.warning("Failed to load state file %s: %s", self.path, exc)
        return {"notified": {}}

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(
                json.dumps(self._data, indent=2, ensure_ascii=False), encoding="utf-8"
            )
        except OSError as exc:
            logger.error(
                "Could not persist notification state to '%s' (%s); "
                "keeping in-memory state for this process.",
                self.path,
                exc,
            )

    def was_notified(self, slug: str) -> bool:
        return slug in self._data["notified"]

    def get_notified_show_ids(self, slug: str) -> set[str]:
        entry = self._data["notified"].get(slug)
        if not isinstance(entry, dict):
            return set()
        raw_ids = entry.get("show_ids")
        if not isinstance(raw_ids, list):
            return set()
        return {str(sid) for sid in raw_ids if sid}

    def get_seen_show_ids(self, slug: str) -> set[str]:
        entry = self._data["notified"].get(slug)
        if not isinstance(entry, dict):
            return set()
        seen = entry.get("seen_show_ids")
        if isinstance(seen, list):
            return {str(sid) for sid in seen if sid}
        return self.get_notified_show_ids(slug)

    def get_notified_dates(self, slug: str) -> set[str]:
        entry = self._data["notified"].get(slug)
        if not isinstance(entry, dict):
            return set()
        raw_dates = entry.get("dates")
        if not isinstance(raw_dates, list):
            return set()
        return {str(d) for d in raw_dates if d}

    def mark_notified(
        self,
        availability: MovieAvailability,
        shows: list[ShowInfo] | None = None,
    ) -> None:
        existing = self._data["notified"].get(availability.slug)
        prev_ids = (
            set(existing.get("show_ids") or []) if isinstance(existing, dict) else set()
        )
        prev_seen = (
            set(existing.get("seen_show_ids") or prev_ids)
            if isinstance(existing, dict)
            else set()
        )
        prev_dates = (
            set(existing.get("dates") or []) if isinstance(existing, dict) else set()
        )

        added_shows = (
            shows
            if shows is not None
            else [s for branch_shows in availability.shows_by_branch.values() for s in branch_shows]
        )
        added_ids = {s.show_id for s in added_shows if s.show_id}
        merged_ids = sorted(prev_ids | added_ids)
        merged_seen = sorted(prev_seen | added_ids)
        merged_dates = sorted(
            prev_dates
            | ({s.date for s in added_shows if s.date} or set(availability.available_dates))
        )

        self._data["notified"][availability.slug] = {
            "movie_id": availability.movie_id,
            "title": availability.title_en,
            "notified_at_utc": datetime.now(timezone.utc).isoformat(),
            "dates": merged_dates,
            "show_ids": merged_ids,
            "seen_show_ids": merged_seen,
        }
        self.save()

    def prune_unavailable_shows(self, slug: str, active_show_ids: set[str]) -> None:
        """Remove sold-out/disappeared show IDs from active list while preserving seen_show_ids."""
        entry = self._data["notified"].get(slug)
        if not isinstance(entry, dict):
            return
        raw_ids = entry.get("show_ids")
        if not isinstance(raw_ids, list):
            entry["show_ids"] = []
            self.save()
            return
        if "seen_show_ids" not in entry:
            entry["seen_show_ids"] = list(raw_ids)
        kept = [sid for sid in raw_ids if sid in active_show_ids]
        if len(kept) != len(raw_ids):
            entry["show_ids"] = kept
            self.save()

    def clear_if_unavailable(self, slug: str) -> None:
        entry = self._data["notified"].get(slug)
        if not isinstance(entry, dict):
            return
        if "seen_show_ids" not in entry:
            entry["seen_show_ids"] = list(entry.get("show_ids") or [])
        if entry.get("show_ids"):
            entry["show_ids"] = []
            self.save()


def load_config(config_path: Path) -> dict[str, Any]:
    """Load and validate JSON config gracefully, returning {} if missing or invalid."""
    if not config_path.exists():
        logger.info(
            "Config file '%s' not found; using CLI arguments and environment variables.",
            config_path,
        )
        return {}

    if not config_path.is_file():
        logger.warning(
            "Config path '%s' is not a file; ignoring config.",
            config_path,
        )
        return {}

    try:
        raw_text = config_path.read_text(encoding="utf-8")
        parsed = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.warning(
            "Failed to parse config file '%s' (%s); ignoring config.",
            config_path,
            exc,
        )
        return {}

    if not isinstance(parsed, dict):
        logger.warning(
            "Config file '%s' must contain a JSON object, got %s; ignoring config.",
            config_path,
            type(parsed).__name__,
        )
        return {}

    sanitized: dict[str, Any] = {}
    for list_key in ("movies", "dates", "halls", "tiers", "venues", "formats"):
        if list_key not in parsed:
            continue
        raw_val = parsed[list_key]
        if isinstance(raw_val, list):
            cleaned = [x.strip() for x in raw_val if isinstance(x, str) and x.strip()]
            sanitized[list_key] = cleaned
            if len(cleaned) != len(raw_val):
                logger.warning(
                    "Ignored non-string or empty entries in '%s' of '%s'.",
                    list_key,
                    config_path,
                )
        else:
            logger.warning(
                "Invalid '%s' field in '%s' (expected list); ignoring it.",
                list_key,
                config_path,
            )

    for str_key in ("discord_webhook_url", "mention"):
        if str_key not in parsed:
            continue
        raw_str = parsed[str_key]
        if isinstance(raw_str, str) and raw_str.strip():
            sanitized[str_key] = raw_str.strip()
        else:
            logger.warning(
                "Invalid '%s' in '%s' (expected non-empty string); ignoring it.",
                str_key,
                config_path,
            )

    if "min_seats" in parsed:
        raw_min = parsed["min_seats"]
        if isinstance(raw_min, int) and not isinstance(raw_min, bool) and raw_min >= 1:
            sanitized["min_seats"] = raw_min
        else:
            logger.warning(
                "Invalid 'min_seats' in '%s' (expected integer >= 1); ignoring it.",
                config_path,
            )

    if "restock" in parsed:
        raw_restock = parsed["restock"]
        if isinstance(raw_restock, bool):
            sanitized["restock"] = raw_restock
        else:
            logger.warning(
                "Invalid 'restock' in '%s' (expected boolean); ignoring it.",
                config_path,
            )

    return sanitized


def _parse_csv_env(value: str | None) -> list[str]:
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def _parse_bool_env(value: str | None) -> bool | None:
    if value is None or not value.strip():
        return None
    lowered = value.strip().lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    return None


def _flatten_csv_args(values: list[str] | None) -> tuple[str, ...]:
    if not values:
        return ()
    items: list[str] = []
    for v in values:
        items.extend(part.strip() for part in v.split(",") if part.strip())
    return tuple(items)


def run_check_cycle(
    client: StarCineplexClient,
    movies: list[str],
    webhook_url: str | None,
    state: NotificationState,
    *,
    dry_run: bool = False,
    force: bool = False,
    strict_future: bool = False,
    filters: ShowFilters | None = None,
    alert_on_restock: bool = False,
    mention: str | None = None,
) -> list[MovieAvailability]:
    """Check all configured movies once and send Discord alerts for newly available shows."""
    client.clear_cycle_caches()
    results: list[MovieAvailability] = []

    for entry in movies:
        result = evaluate_movie_availability(
            client,
            entry,
            strict_future=strict_future,
            filters=filters,
        )
        results.append(result)
        status_label = "AVAILABLE" if result.is_available else "UNAVAILABLE"
        logger.info("[%s] %s (%s): %s", status_label, result.title_en, result.slug, result.reason)

        matching_shows = [
            s for branch_shows in result.shows_by_branch.values() for s in branch_shows
        ]
        matching_show_ids = {s.show_id for s in matching_shows if s.show_id}

        if result.is_available:
            if alert_on_restock:
                state.prune_unavailable_shows(result.slug, matching_show_ids)

            known_ids = state.get_notified_show_ids(result.slug)
            seen_ids = state.get_seen_show_ids(result.slug)
            new_shows = (
                matching_shows
                if force or not known_ids
                else [s for s in matching_shows if s.show_id not in known_ids]
            )

            if not new_shows:
                logger.info(
                    "Skipping alert for '%s' (all %d matching show(s) already notified).",
                    result.slug,
                    len(matching_shows),
                )
                continue

            if force and known_ids and all(s.show_id in known_ids for s in new_shows):
                trigger_kind = "FORCED"
            elif any(s.show_id not in seen_ids for s in new_shows):
                trigger_kind = "NEW"
            else:
                trigger_kind = "RESTOCK"

            alert_dates = sorted({s.date for s in new_shows if s.date}) or result.available_dates
            alert_tag = _format_alert_tag(trigger_kind, alert_dates)

            if dry_run:
                logger.info(
                    "[DRY RUN] %s Would send Discord alert for '%s' (%d show(s)).",
                    alert_tag,
                    result.slug,
                    len(new_shows),
                )
                continue
            if not webhook_url:
                raise StarCineplexError(
                    "Movie is available but no Discord webhook URL is configured."
                )
            send_discord_alert(
                webhook_url,
                result,
                session=client.session,
                new_shows=new_shows,
                mention=mention,
                trigger_kind=trigger_kind,
            )
            state.mark_notified(result, new_shows)
        elif alert_on_restock:
            state.clear_if_unavailable(result.slug)

    return results


def build_arg_parser() -> argparse.ArgumentParser:
    epilog = (
        "Examples:\n"
        "  Check once using config.json:\n"
        "    python starcineplex_notifier.py\n\n"
        "  Target Dec 20 Hall 6 (Atmos) for Avengers: Doomsday with 20s polling:\n"
        "    python starcineplex_notifier.py avengers-doomsday \\\n"
        "      --date 2026-12-20 --hall \"Hall 6\" --min-seats 2 --watch --interval 20\n\n"
        "  Target any Dolby Atmos hall on Dec 20 and ping @everyone on Discord:\n"
        "    python starcineplex_notifier.py avengers-doomsday \\\n"
        "      --date 2026-12-20 --tier Atmos --mention \"@everyone\" --watch --interval 20\n\n"
        "  Dry-run specific movies without config.json:\n"
        "    python starcineplex_notifier.py --dry-run dune-part-three avengers-doomsday\n\n"
        "Environment Variables:\n"
        "  DISCORD_WEBHOOK_URL  Discord webhook URL (used if --webhook is not set)\n"
        "  MOVIES               Comma-separated movie URLs or slugs\n"
        "  TARGET_DATES         Comma-separated dates in YYYY-MM-DD format\n"
        "  TARGET_HALLS         Comma-separated hall name substrings (e.g. 'Hall 6')\n"
        "  TARGET_TIERS         Comma-separated hall tiers (e.g. 'Atmos,VIP')\n"
        "  TARGET_VENUES        Comma-separated branch substrings (e.g. 'Bashundhara')\n"
        "  TARGET_FORMATS       Comma-separated formats (e.g. '3D,2D')\n"
        "  MIN_SEATS            Minimum available seats per matching show (default: 1)\n"
        "  ALERT_ON_RESTOCK     Set 'true' to re-alert if a sold-out show frees seats\n"
        "  DISCORD_MENTION      Optional Discord mention prefix (e.g. '@everyone')\n"
        "  STATE_FILE           Default path for notification state JSON\n"
    )
    parser = argparse.ArgumentParser(
        prog="starcineplex_notifier.py",
        description=(
            "Monitor Star Cineplex movie ticket availability via public catalog/inventory APIs "
            "and send a Discord Webhook embed with direct seat-map links when matching shows go live."
        ),
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "movies",
        nargs="*",
        metavar="MOVIE",
        help=(
            "One or more Star Cineplex movie URLs or slugs to check "
            "(e.g. 'avengers-doomsday' or 'https://starcineplex.com/movies/avengers-doomsday'). "
            "Overrides MOVIES env var and config.json."
        ),
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=DEFAULT_CONFIG_PATH,
        metavar="PATH",
        help=(
            "Path to JSON configuration file. Missing or invalid config files "
            f"are logged and skipped gracefully (default: {DEFAULT_CONFIG_PATH})."
        ),
    )
    parser.add_argument(
        "--state",
        type=Path,
        default=Path(os.environ.get("STATE_FILE") or DEFAULT_STATE_PATH),
        metavar="PATH",
        help=(
            "Path to the JSON file tracking already-notified show IDs/dates "
            f"(default: STATE_FILE env var or {DEFAULT_STATE_PATH})."
        ),
    )
    parser.add_argument(
        "--webhook",
        default=None,
        metavar="URL",
        help=(
            "Discord webhook URL for alerts. Overrides DISCORD_WEBHOOK_URL env var and config.json. "
            "Not required when --dry-run is set."
        ),
    )
    parser.add_argument(
        "--date",
        action="append",
        dest="dates",
        metavar="YYYY-MM-DD",
        help=(
            "Only alert for shows on this date (repeatable or comma-separated). "
            "Overrides TARGET_DATES env var and config.json 'dates'."
        ),
    )
    parser.add_argument(
        "--hall",
        action="append",
        dest="halls",
        metavar="NAME",
        help=(
            "Only alert for halls matching this substring (case-insensitive, e.g. 'Hall 6'). "
            "Repeatable or comma-separated. Overrides TARGET_HALLS and config.json 'halls'."
        ),
    )
    parser.add_argument(
        "--tier",
        action="append",
        dest="tiers",
        metavar="TIER",
        help=(
            "Only alert for hall tiers matching this substring (e.g. 'Atmos', 'VIP', 'Premium'). "
            "Repeatable or comma-separated. Overrides TARGET_TIERS and config.json 'tiers'."
        ),
    )
    parser.add_argument(
        "--venue",
        action="append",
        dest="venues",
        metavar="BRANCH",
        help=(
            "Only alert for branch names matching this substring (e.g. 'Bashundhara'). "
            "Repeatable or comma-separated. Overrides TARGET_VENUES and config.json 'venues'."
        ),
    )
    parser.add_argument(
        "--format",
        action="append",
        dest="formats",
        metavar="FMT",
        help=(
            "Only alert for show formats matching this value (e.g. '3D', '2D'). "
            "Repeatable or comma-separated. Overrides TARGET_FORMATS and config.json 'formats'."
        ),
    )
    parser.add_argument(
        "--min-seats",
        type=int,
        default=None,
        metavar="N",
        help=(
            "Minimum available seats required per matching show (default: MIN_SEATS env, "
            "config.json 'min_seats', or 1)."
        ),
    )
    parser.add_argument(
        "--restock",
        action="store_true",
        default=None,
        help=(
            "Re-alert if a previously notified show drops below --min-seats and later frees up seats. "
            "Overrides ALERT_ON_RESTOCK env and config.json 'restock'."
        ),
    )
    parser.add_argument(
        "--mention",
        default=None,
        metavar="TEXT",
        help=(
            "Optional text prepended to Discord alert messages for push notifications "
            "(e.g. '@everyone' or '<@USER_ID>'). Overrides DISCORD_MENTION and config.json 'mention'."
        ),
    )
    parser.add_argument(
        "--watch",
        action="store_true",
        help="Run continuously in a loop, polling every --interval seconds instead of exiting after one check.",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=300,
        metavar="SECONDS",
        help="Polling interval in seconds when --watch is enabled. Minimum enforced is 5s (default: 300).",
    )
    parser.add_argument(
        "--strict-future",
        action="store_true",
        help=(
            "Require at least one show whose online sales cutoff has not passed yet at check time "
            "(useful late at night to ignore earlier shows from the same day)."
        ),
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Send a Discord alert even if all matching shows were already recorded in the state file.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Evaluate availability and log results without posting to Discord or updating state.",
    )
    parser.add_argument(
        "--join-queue",
        action="store_true",
        help=(
            "Launch queue-join assist mode (starcineplex_queue_join.py): prioritizes matching shows, "
            "opens the top seat map in your default browser, plays a 5s alarm, and sends an OS notification."
        ),
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable verbose DEBUG-level logging.",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return parser


def _mask_webhook_url(webhook_url: str | None) -> str:
    if not webhook_url:
        return "(none)"
    parts = webhook_url.rstrip("/").split("/")
    if len(parts) >= 2 and webhook_url.startswith("https://discord.com/api/webhooks/"):
        return "/".join(parts[:-1]) + "/****"
    return "(configured)"


def format_startup_summary(
    *,
    movies: list[str],
    filters: ShowFilters,
    webhook_url: str | None,
    config_path: Path,
    state_path: Path,
    watch: bool,
    interval: int,
    strict_future: bool,
    alert_on_restock: bool,
    force: bool,
    dry_run: bool,
    mention: str | None,
    join_queue: bool = False,
) -> str:
    """Build a human-readable startup banner listing all active settings and filters."""
    mode = f"watch (every {interval}s)" if watch else "single check"
    config_status = "found" if config_path.is_file() else "not found"
    lines = [
        "=" * 64,
        f"Star Cineplex Ticket Notifier v{__version__} - Startup Settings & Filters",
        "=" * 64,
        f"Movies         : {', '.join(movies) if movies else '(none)'}",
        f"Mode           : {mode}",
        f"Join queue     : {join_queue}",
        f"Webhook        : {'(dry-run)' if dry_run else _mask_webhook_url(webhook_url)}",
        f"Config file    : {config_path} ({config_status})",
        f"State file     : {state_path}",
        f"Mention        : {mention or '(none)'}",
        f"Strict future  : {strict_future}",
        f"Alert restock  : {alert_on_restock}",
        f"Force alerts   : {force}",
        f"Dry run        : {dry_run}",
        "Filters:",
        f"  Dates        : {', '.join(filters.dates) if filters.dates else 'any (>= today)'}",
        f"  Halls        : {', '.join(filters.halls) if filters.halls else 'any'}",
        f"  Tiers        : {', '.join(filters.tiers) if filters.tiers else 'any'}",
        f"  Venues       : {', '.join(filters.venues) if filters.venues else 'any'}",
        f"  Formats      : {', '.join(filters.formats) if filters.formats else 'any'}",
        f"  Min seats    : {filters.min_seats}",
        "=" * 64,
    ]
    return "\n".join(lines)


def validate_startup_settings(
    client: StarCineplexClient,
    *,
    movies: list[str],
    filters: ShowFilters,
    webhook_url: str | None,
    dry_run: bool,
    watch: bool,
    interval: int,
    pre_errors: list[str] | None = None,
    now: datetime | None = None,
) -> list[str]:
    """Verify all settings and filters against the Star Cineplex API.

    Checks every setting and filter independently and returns ALL validation
    errors together (including available API options), never stopping at the
    first failure.
    """
    errors: list[str] = list(pre_errors or [])
    now_bd = (now or datetime.now(DHAKA_TZ)).astimezone(DHAKA_TZ)
    today_bd = now_bd.strftime("%Y-%m-%d")

    # 1. Webhook URL check
    if not dry_run:
        if not webhook_url:
            errors.append(
                "Webhook: No Discord webhook URL configured. Set --webhook, "
                "DISCORD_WEBHOOK_URL, or 'discord_webhook_url' in config.json (or pass --dry-run)."
            )
        elif not webhook_url.startswith("https://discord.com/api/webhooks/") or len(
            webhook_url.rstrip("/").split("/")
        ) < 7:
            errors.append(
                f"Webhook: Invalid Discord webhook URL '{_mask_webhook_url(webhook_url)}'. "
                "Expected format: https://discord.com/api/webhooks/<id>/<token>"
            )

    # 2. Watch interval check
    if watch and interval < 1:
        errors.append(f"Interval: --interval={interval} must be >= 1 second.")

    # 3. Fetch API catalog metadata once for validating all filters
    venues_map = client.get_venues_map()
    halls_map = client.get_halls_map()
    on_sale_catalog = client.get_catalog_movies("on-sale")
    coming_catalog = client.get_catalog_movies("coming-soon")
    catalog_movies = on_sale_catalog + coming_catalog

    available_venues = sorted({v for v in venues_map.values() if v})
    available_halls = sorted(
        {str(h.get("name") or "") for h in halls_map.values() if h.get("name")}
    )
    available_tiers = sorted(
        {str(h.get("tier") or "") for h in halls_map.values() if h.get("tier")}
    )
    available_formats_set: set[str] = {
        str(fmt)
        for m in catalog_movies
        for fmt in (m.get("formats") or [])
        if fmt
    }
    on_sale_slugs = [str(m.get("slug")) for m in on_sale_catalog if m.get("slug")]
    coming_slugs = [str(m.get("slug")) for m in coming_catalog if m.get("slug")]
    catalog_slugs_text = (
        f"On-sale: {', '.join(on_sale_slugs) or '(none)'} | "
        f"Coming soon: {', '.join(coming_slugs) or '(none)'}"
    )

    # 4. Movies validation
    resolved_movie_ids: list[str] = []
    if not movies:
        errors.append(
            "Movies: No movies configured. Pass MOVIE arguments, set MOVIES env var, "
            f"or set 'movies' in config.json. Available in API -> {catalog_slugs_text}"
        )
    else:
        for entry in movies:
            try:
                slug = parse_movie_slug(entry)
            except ValueError as exc:
                errors.append(
                    f"Movie '{entry}': {exc} Available in API -> {catalog_slugs_text}"
                )
                continue
            try:
                movie_data = client.get_movie(slug)
            except StarCineplexError as exc:
                errors.append(f"Movie '{slug}': Failed to verify against API ({exc}).")
                continue
            if not movie_data:
                errors.append(
                    f"Movie '{slug}': Not found in Star Cineplex catalog (404). "
                    f"Available in API -> {catalog_slugs_text}"
                )
                continue
            if movie_data.get("id"):
                resolved_movie_ids.append(str(movie_data["id"]))
            for fmt in movie_data.get("formats") or []:
                if fmt:
                    available_formats_set.add(str(fmt))

    available_formats = sorted(available_formats_set)

    # 5. Dates validation
    if filters.dates:
        scheduled_dates: set[str] = set()
        for mid in resolved_movie_ids:
            try:
                for sh in client.get_shows(mid):
                    st = str(sh.get("status") or "").strip().lower()
                    d = str(sh.get("date") or "").strip()
                    if d and st in BOOKABLE_SHOW_STATUSES:
                        scheduled_dates.add(d)
            except StarCineplexError:
                pass
        scheduled_note = (
            f"Currently scheduled show dates for target movie(s): {', '.join(sorted(scheduled_dates))}"
            if scheduled_dates
            else f"Today in Asia/Dhaka is {today_bd}; use YYYY-MM-DD >= {today_bd}."
        )
        for date_val in filters.dates:
            try:
                parsed_date = datetime.strptime(date_val, "%Y-%m-%d").strftime("%Y-%m-%d")
            except ValueError:
                errors.append(
                    f"Date '{date_val}': Invalid format (expected YYYY-MM-DD, e.g. {today_bd}). "
                    f"{scheduled_note}"
                )
                continue
            if parsed_date < today_bd:
                errors.append(
                    f"Date '{date_val}': Date is in the past (today is {today_bd}). "
                    f"{scheduled_note}"
                )

    # 6. Venues validation
    venue_ok = True
    for venue_pat in filters.venues:
        if available_venues and not any(
            venue_pat.lower() in av.lower() for av in available_venues
        ):
            venue_ok = False
            errors.append(
                f"Venue '{venue_pat}': Did not match any branch in API. "
                f"Available venues: {', '.join(available_venues)}"
            )

    # 7. Halls validation
    hall_ok = True
    for hall_pat in filters.halls:
        if available_halls and not any(
            hall_pat.lower() in ah.lower() for ah in available_halls
        ):
            hall_ok = False
            errors.append(
                f"Hall '{hall_pat}': Did not match any hall in API. "
                f"Available halls: {', '.join(available_halls)}"
            )

    # 8. Tiers validation
    tier_ok = True
    for tier_pat in filters.tiers:
        if available_tiers and not any(
            tier_pat.lower() in at.lower() for at in available_tiers
        ):
            tier_ok = False
            errors.append(
                f"Tier '{tier_pat}': Did not match any hall tier in API. "
                f"Available tiers: {', '.join(available_tiers)}"
            )

    # 9. Formats validation
    for fmt_pat in filters.formats:
        if available_formats and not any(
            fmt_pat.lower() == af.lower() for af in available_formats
        ):
            errors.append(
                f"Format '{fmt_pat}': Did not match any format in API. "
                f"Available formats: {', '.join(available_formats)}"
            )

    # 10. Min seats & combined venue/hall/tier feasibility
    if filters.min_seats < 1:
        errors.append(f"Min seats: --min-seats={filters.min_seats} must be >= 1.")

    if halls_map and venue_ok and hall_ok and tier_ok:
        matching_halls = [
            h
            for h in halls_map.values()
            if _matches_any(str(h.get("venue_name") or ""), filters.venues)
            and _matches_any(str(h.get("name") or ""), filters.halls)
            and _matches_any(str(h.get("tier") or ""), filters.tiers)
        ]
        if (filters.venues or filters.halls or filters.tiers) and not matching_halls:
            candidate_halls = [
                f"{h.get('venue_name')} -> {h.get('name')} [{h.get('tier')}]"
                for h in halls_map.values()
                if (not filters.venues or _matches_any(str(h.get("venue_name") or ""), filters.venues))
            ]
            errors.append(
                f"Combined filters ({filters.describe()}): 0 halls match all criteria together. "
                f"Matching options in API: {'; '.join(sorted(candidate_halls)[:15])}"
            )
        elif matching_halls and filters.min_seats >= 1:
            max_cap = max(int(h.get("capacity") or 0) for h in matching_halls)
            if max_cap > 0 and filters.min_seats > max_cap:
                cap_list = sorted(
                    {
                        f"{h.get('name')} ({h.get('venue_name')}: {h.get('capacity')} seats)"
                        for h in matching_halls
                    }
                )
                errors.append(
                    f"Min seats: --min-seats={filters.min_seats} exceeds max hall capacity "
                    f"({max_cap} seats). Matching hall capacities: {'; '.join(cap_list)}"
                )

    return errors


def main(
    argv: list[str] | None = None,
    client: StarCineplexClient | None = None,
) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    cfg = load_config(args.config)
    movies: list[str] = (
        args.movies
        or _parse_csv_env(os.environ.get("MOVIES"))
        or list(cfg.get("movies") or [])
    )
    webhook_url = (
        args.webhook
        or os.environ.get("DISCORD_WEBHOOK_URL")
        or cfg.get("discord_webhook_url")
    )

    pre_errors: list[str] = []
    min_seats: int
    if args.min_seats is not None:
        min_seats = args.min_seats
    else:
        env_min = os.environ.get("MIN_SEATS")
        if env_min and env_min.strip():
            try:
                min_seats = int(env_min.strip())
            except ValueError:
                pre_errors.append(
                    f"Min seats: MIN_SEATS='{env_min}' is not a valid integer."
                )
                min_seats = 1
        elif "min_seats" in cfg:
            min_seats = int(cfg["min_seats"])
        else:
            min_seats = 1

    filters = ShowFilters(
        dates=(
            _flatten_csv_args(args.dates)
            or tuple(_parse_csv_env(os.environ.get("TARGET_DATES")))
            or tuple(cfg.get("dates") or ())
        ),
        halls=(
            _flatten_csv_args(args.halls)
            or tuple(_parse_csv_env(os.environ.get("TARGET_HALLS")))
            or tuple(cfg.get("halls") or ())
        ),
        tiers=(
            _flatten_csv_args(args.tiers)
            or tuple(_parse_csv_env(os.environ.get("TARGET_TIERS")))
            or tuple(cfg.get("tiers") or ())
        ),
        venues=(
            _flatten_csv_args(args.venues)
            or tuple(_parse_csv_env(os.environ.get("TARGET_VENUES")))
            or tuple(cfg.get("venues") or ())
        ),
        formats=(
            _flatten_csv_args(args.formats)
            or tuple(_parse_csv_env(os.environ.get("TARGET_FORMATS")))
            or tuple(cfg.get("formats") or ())
        ),
        min_seats=min_seats,
    )

    if args.restock:
        alert_on_restock = True
    else:
        env_restock_raw = os.environ.get("ALERT_ON_RESTOCK")
        env_restock = _parse_bool_env(env_restock_raw)
        if env_restock_raw and env_restock_raw.strip() and env_restock is None:
            pre_errors.append(
                f"Restock: ALERT_ON_RESTOCK='{env_restock_raw}' is invalid (expected true/false)."
            )
        alert_on_restock = (
            env_restock if env_restock is not None else bool(cfg.get("restock", False))
        )

    mention = (
        args.mention
        or os.environ.get("DISCORD_MENTION")
        or cfg.get("mention")
    )

    interval = args.interval
    if args.watch and 1 <= interval < 5:
        logger.warning("Interval %ds is below minimum; clamping to 5s.", interval)
        interval = 5

    summary = format_startup_summary(
        movies=movies,
        filters=filters,
        webhook_url=webhook_url,
        config_path=args.config,
        state_path=args.state,
        watch=args.watch,
        interval=interval,
        strict_future=args.strict_future,
        alert_on_restock=alert_on_restock,
        force=args.force,
        dry_run=args.dry_run,
        mention=mention,
        join_queue=args.join_queue,
    )
    print(summary, flush=True)

    active_client = client or StarCineplexClient()
    validation_errors = validate_startup_settings(
        active_client,
        movies=movies,
        filters=filters,
        webhook_url=webhook_url,
        dry_run=args.dry_run or (args.join_queue and not webhook_url),
        watch=args.watch,
        interval=interval,
        pre_errors=pre_errors,
    )
    if validation_errors:
        logger.error(
            "Startup validation failed with %d error(s):", len(validation_errors)
        )
        for idx, err in enumerate(validation_errors, start=1):
            logger.error("  [%d/%d] %s", idx, len(validation_errors), err)
        return 2

    logger.info("Startup validation passed: all settings and filters verified.")

    if args.join_queue:
        from starcineplex_queue_join import run_queue_join_cycle

        cycle_fn = run_queue_join_cycle
    else:
        cycle_fn = run_check_cycle

    state = NotificationState(args.state)

    while True:
        try:
            cycle_fn(
                active_client,
                movies,
                webhook_url,
                state,
                dry_run=args.dry_run,
                force=args.force,
                strict_future=args.strict_future,
                filters=filters,
                alert_on_restock=alert_on_restock,
                mention=mention,
            )
        except (StarCineplexError, ValueError) as exc:
            logger.error("Check cycle failed: %s", exc)
            if not args.watch:
                return 1
        except KeyboardInterrupt:
            logger.info("Interrupted; exiting cleanly.")
            return 0

        if not args.watch:
            return 0

        logger.info("Sleeping %d seconds before next check...", interval)
        try:
            time.sleep(interval)
        except KeyboardInterrupt:
            logger.info("Interrupted during sleep; exiting cleanly.")
            return 0


if __name__ == "__main__":
    sys.exit(main())
