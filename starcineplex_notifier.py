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

    def clear_cycle_caches(self) -> None:
        """Reset per-poll caches between monitoring iterations."""
        self._venues_cache = None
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


def _is_bookable_show(
    show: dict[str, Any],
    today_bd: str,
    now_bd: datetime,
    venues_map: dict[str, str],
) -> tuple[bool, ShowInfo | None]:
    """Check whether a raw show record represents a valid online-sellable show."""
    status = str(show.get("status") or "").strip()
    if status.lower() not in BOOKABLE_SHOW_STATUSES:
        return False, None

    channel = str(
        show.get("effectiveSalesChannel") or show.get("salesChannel") or ""
    ).strip()
    if channel.lower() not in ONLINE_SALES_CHANNELS:
        return False, None

    available_seats = int(show.get("availableSeats") or 0)
    if available_seats <= 0:
        return False, None

    date_str = str(show.get("date") or "").strip()
    if not date_str or date_str < today_bd:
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
    info = ShowInfo(
        show_id=str(show.get("id") or ""),
        date=date_str,
        time=time_str,
        status=status,
        format=str(show.get("format") or "2D"),
        venue_id=venue_id,
        venue_name=venue_name,
        available_seats=available_seats,
        total_seats=int(show.get("totalSeats") or 0),
        sales_channel=channel or "Both",
        cutoff_minutes=cutoff,
        is_bookable_now=is_bookable_now,
    )
    return True, info


def evaluate_movie_availability(
    client: StarCineplexClient,
    url_or_slug: str,
    *,
    strict_future: bool = False,
    now: datetime | None = None,
) -> MovieAvailability:
    """Evaluate whether a Star Cineplex movie is currently open for ticket purchase.

    Signals verified against Star Cineplex's frontend and backend:
    1. Movie exists, is approved, and is not manually archived.
    2. Catalog detail reports ``isNowShowing=True`` (and not ``isUpcoming=True``).
    3. Movie ID appears in ``/inventory/api/shows/listing-movie-ids`` ``onSaleMovieIds``.
    4. Inventory has >= 1 show on or after today (BD time) with status in
       ``{Selling, Published, Scheduled}``, online-enabled sales channel, and
       ``availableSeats > 0`` (avoiding false positives from old ``Cancelled``
       shows on upcoming titles).
    """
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

    active_shows_count = 0
    today_or_future_shows: list[ShowInfo] = []
    for raw_show in shows_raw:
        status = str(raw_show.get("status") or "").strip().lower()
        if status in BOOKABLE_SHOW_STATUSES:
            active_shows_count += 1
        ok, info = _is_bookable_show(raw_show, today_bd, now_bd, venues_map)
        if ok and info is not None:
            today_or_future_shows.append(info)

    future_bookable = [s for s in today_or_future_shows if s.is_bookable_now]
    relevant_shows = future_bookable if strict_future else today_or_future_shows

    shows_by_branch: dict[str, list[ShowInfo]] = {}
    for s in sorted(today_or_future_shows, key=lambda x: (x.date, x.time, x.venue_name)):
        shows_by_branch.setdefault(s.venue_name, []).append(s)

    available_dates = sorted({s.date for s in today_or_future_shows})
    available_seats_total = sum(s.available_seats for s in today_or_future_shows)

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
        else:
            reason = "No active online-bookable shows with available seats for today or later."
    else:
        is_available = True
        show_count = len(relevant_shows)
        branch_count = len(shows_by_branch)
        reason = (
            f"On sale with {show_count} show(s) across {branch_count} branch(es) "
            f"({available_seats_total} seats)."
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


def build_discord_payload(availability: MovieAvailability) -> dict[str, Any]:
    """Format a rich Discord Webhook embed payload for an available movie."""
    branch_lines: list[str] = []
    for branch, shows in list(availability.shows_by_branch.items())[:6]:
        times = ", ".join(f"{s.time} ({s.format})" for s in shows[:4])
        extra = f" +{len(shows) - 4} more" if len(shows) > 4 else ""
        branch_lines.append(f"**{branch}**: {times}{extra}")
    if len(availability.shows_by_branch) > 6:
        branch_lines.append(
            f"*...and {len(availability.shows_by_branch) - 6} more branch(es)*"
        )

    dates_text = (
        ", ".join(availability.available_dates[:5])
        if availability.available_dates
        else "Check website"
    )
    if len(availability.available_dates) > 5:
        dates_text += f" (+{len(availability.available_dates) - 5} more)"

    formats_text = ", ".join(availability.formats) if availability.formats else "2D"
    title_display = availability.title_en
    if availability.title_bn and availability.title_bn != availability.title_en:
        title_display = f"{availability.title_en} ({availability.title_bn})"

    fields: list[dict[str, Any]] = [
        {"name": "Formats", "value": formats_text, "inline": True},
        {
            "name": "Active Shows",
            "value": str(availability.today_or_future_shows_count),
            "inline": True,
        },
        {
            "name": "Available Seats",
            "value": f"{availability.available_seats_total:,}",
            "inline": True,
        },
        {"name": "Show Dates", "value": dates_text, "inline": False},
    ]

    if branch_lines:
        schedule_value = "\n".join(branch_lines)
        if len(schedule_value) > 1000:
            schedule_value = schedule_value[:997] + "..."
        fields.append(
            {"name": "Branches & Showtimes", "value": schedule_value, "inline": False}
        )

    fields.append(
        {
            "name": "Purchase Link",
            "value": f"[Buy Tickets on Star Cineplex]({availability.url})",
            "inline": False,
        }
    )

    embed: dict[str, Any] = {
        "title": f"Tickets Available: {title_display}",
        "url": availability.url,
        "description": (
            f"**{availability.title_en}** is now open for ticket purchase at Star Cineplex!"
        ),
        "color": 0x7F3E98,  # Star Cineplex brand purple
        "fields": fields,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "footer": {"text": "Star Cineplex Ticket Notifier"},
    }
    if availability.poster_url:
        embed["thumbnail"] = {"url": availability.poster_url}

    return {
        "username": "Star Cineplex Notifier",
        "content": f"🎟️ **{availability.title_en}** tickets are now live! {availability.url}",
        "embeds": [embed],
    }


def send_discord_alert(
    webhook_url: str,
    availability: MovieAvailability,
    session: requests.Session | None = None,
) -> None:
    """Send a Discord webhook notification, handling Discord rate limits."""
    if not webhook_url or not webhook_url.startswith("https://discord.com/api/webhooks/"):
        raise ValueError("Invalid Discord webhook URL.")

    http = session or requests.Session()
    payload = build_discord_payload(availability)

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

    def mark_notified(self, availability: MovieAvailability) -> None:
        self._data["notified"][availability.slug] = {
            "movie_id": availability.movie_id,
            "title": availability.title_en,
            "notified_at_utc": datetime.now(timezone.utc).isoformat(),
        }
        self.save()

    def clear_if_unavailable(self, slug: str) -> None:
        if slug in self._data["notified"]:
            del self._data["notified"][slug]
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
    if "movies" in parsed:
        raw_movies = parsed["movies"]
        if isinstance(raw_movies, list):
            sanitized["movies"] = [
                m.strip() for m in raw_movies if isinstance(m, str) and m.strip()
            ]
            if len(sanitized["movies"]) != len(raw_movies):
                logger.warning(
                    "Ignored non-string or empty movie entries in '%s'.", config_path
                )
        else:
            logger.warning(
                "Invalid 'movies' field in '%s' (expected list); ignoring it.",
                config_path,
            )

    if "discord_webhook_url" in parsed:
        raw_webhook = parsed["discord_webhook_url"]
        if isinstance(raw_webhook, str) and raw_webhook.strip():
            sanitized["discord_webhook_url"] = raw_webhook.strip()
        else:
            logger.warning(
                "Invalid 'discord_webhook_url' in '%s' (expected non-empty string); ignoring it.",
                config_path,
            )

    return sanitized


def _parse_movies_env(value: str | None) -> list[str]:
    if not value:
        return []
    return [item.strip() for item in value.split(",") if item.strip()]


def run_check_cycle(
    client: StarCineplexClient,
    movies: list[str],
    webhook_url: str | None,
    state: NotificationState,
    *,
    dry_run: bool = False,
    force: bool = False,
    strict_future: bool = False,
) -> list[MovieAvailability]:
    """Check all configured movies once and send Discord alerts for newly available ones."""
    client.clear_cycle_caches()
    results: list[MovieAvailability] = []

    for entry in movies:
        result = evaluate_movie_availability(
            client, entry, strict_future=strict_future
        )
        results.append(result)
        status_label = "AVAILABLE" if result.is_available else "UNAVAILABLE"
        logger.info("[%s] %s (%s): %s", status_label, result.title_en, result.slug, result.reason)

        if result.is_available:
            if not force and state.was_notified(result.slug):
                logger.info("Skipping alert for '%s' (already notified).", result.slug)
                continue
            if dry_run:
                logger.info("[DRY RUN] Would send Discord alert for '%s'.", result.slug)
                continue
            if not webhook_url:
                raise StarCineplexError(
                    "Movie is available but no Discord webhook URL is configured."
                )
            send_discord_alert(webhook_url, result, session=client.session)
            state.mark_notified(result)
        else:
            # Reset state if a movie later drops off sale so future re-releases notify again.
            state.clear_if_unavailable(result.slug)

    return results


def build_arg_parser() -> argparse.ArgumentParser:
    epilog = (
        "Examples:\n"
        "  Check once using config.json:\n"
        "    python starcineplex_notifier.py\n\n"
        "  Dry-run specific movies without sending Discord alerts (works without config.json):\n"
        "    python starcineplex_notifier.py --dry-run dune-part-three avengers-doomsday\n\n"
        "  Watch continuously every 5 minutes using environment variables:\n"
        "    MOVIES=avengers-doomsday DISCORD_WEBHOOK_URL=https://discord.com/api/webhooks/... \\\n"
        "      python starcineplex_notifier.py --watch --interval 300\n\n"
        "Environment Variables:\n"
        "  DISCORD_WEBHOOK_URL  Discord webhook URL (used if --webhook is not set)\n"
        "  MOVIES               Comma-separated movie URLs or slugs (used if positional movies are not set)\n"
        "  STATE_FILE           Default path for notification state JSON (used if --state is not set)\n"
    )
    parser = argparse.ArgumentParser(
        prog="starcineplex_notifier.py",
        description=(
            "Monitor Star Cineplex movie ticket availability via public catalog/inventory APIs "
            "and send a Discord Webhook embed when tickets go on sale."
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
            "Path to JSON configuration file containing 'movies' and 'discord_webhook_url'. "
            "Missing or invalid config files are logged and skipped gracefully "
            f"(default: {DEFAULT_CONFIG_PATH})."
        ),
    )
    parser.add_argument(
        "--state",
        type=Path,
        default=Path(os.environ.get("STATE_FILE") or DEFAULT_STATE_PATH),
        metavar="PATH",
        help=(
            "Path to the JSON file tracking already-notified movies to prevent duplicate alerts "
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
        "--watch",
        action="store_true",
        help="Run continuously in a loop, polling every --interval seconds instead of exiting after one check.",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=300,
        metavar="SECONDS",
        help="Polling interval in seconds when --watch is enabled. Minimum enforced is 10s (default: 300).",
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
        help="Send a Discord alert even if the movie slug is already recorded in the state file.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Evaluate availability and log results without posting to Discord or updating state.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable verbose DEBUG-level logging.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    cfg = load_config(args.config)
    movies: list[str] = (
        args.movies
        or _parse_movies_env(os.environ.get("MOVIES"))
        or list(cfg.get("movies") or [])
    )
    if not movies:
        logger.error(
            "No movies configured. Pass movie URLs/slugs on the CLI, set MOVIES env var, "
            "or provide a valid 'movies' list in '%s'.",
            args.config,
        )
        return 2

    webhook_url = (
        args.webhook
        or os.environ.get("DISCORD_WEBHOOK_URL")
        or cfg.get("discord_webhook_url")
    )
    if not args.dry_run and not webhook_url:
        logger.error(
            "No Discord webhook URL configured. Set --webhook, DISCORD_WEBHOOK_URL env var, "
            "or 'discord_webhook_url' in '%s' (or use --dry-run).",
            args.config,
        )
        return 2

    interval = args.interval
    if args.watch and interval < 10:
        logger.warning("Interval %ds is below minimum; clamping to 10s.", interval)
        interval = 10

    client = StarCineplexClient()
    state = NotificationState(args.state)

    while True:
        try:
            run_check_cycle(
                client,
                movies,
                webhook_url,
                state,
                dry_run=args.dry_run,
                force=args.force,
                strict_future=args.strict_future,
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
