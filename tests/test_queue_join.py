"""Offline unit tests for starcineplex_queue_join priority ranking and assist actions."""

from __future__ import annotations

from datetime import datetime
import io
from pathlib import Path
import wave
from typing import Any

import pytest

import starcineplex_notifier as notifier
import starcineplex_queue_join as qj


class QueueFakeClient(notifier.StarCineplexClient):
    """In-memory stub supporting movie, show, hall, venue, and queue probes."""

    def __init__(
        self,
        movies: dict[str, dict[str, Any]],
        shows: dict[str, list[dict[str, Any]]],
        on_sale_ids: set[str],
        queues: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self._movies = movies
        self._shows = shows
        self._on_sale_ids = on_sale_ids
        self._queues = queues or {}
        self._venues = {"v1": "Bashundhara City Shopping Mall, Panthapath"}
        self._halls = {
            "h1": {
                "name": "Hall 1",
                "tier": "Premium",
                "venue_name": "Bashundhara City Shopping Mall, Panthapath",
                "capacity": 248,
            },
            "h6": {
                "name": "Hall 6 (Atmos)",
                "tier": "Atmos",
                "venue_name": "Bashundhara City Shopping Mall, Panthapath",
                "capacity": 231,
            },
        }
        self.session = None
        self._venues_cache = None
        self._halls_cache = None
        self._listing_ids_cache = None

    def get_movie(self, slug: str) -> dict[str, Any] | None:
        return self._movies.get(slug)

    def get_on_sale_movie_ids(self, refresh: bool = False) -> set[str]:
        return self._on_sale_ids

    def get_shows(self, movie_id: str) -> list[dict[str, Any]]:
        return self._shows.get(movie_id, [])

    def get_venues_map(self, refresh: bool = False) -> dict[str, str]:
        return self._venues

    def get_halls_map(self, refresh: bool = False) -> dict[str, dict[str, Any]]:
        return self._halls

    def get_catalog_movies(self, listing: str | None = None) -> list[dict[str, Any]]:
        return list(self._movies.values())

    def _get_json(self, path: str, allow_404: bool = False) -> Any:
        if path.startswith("/inventory/api/queue/") and path.endswith("/active"):
            sid = path.split("/")[4]
            return self._queues.get(sid, {"isActive": False, "protected": False})
        return None


def _make_show(
    show_id: str,
    *,
    date: str = "2099-12-20",
    time: str = "14:05",
    hall_id: str = "h6",
    hall_name: str = "Hall 6 (Atmos)",
    hall_tier: str = "Atmos",
    available_seats: int = 180,
    total_seats: int = 231,
    fmt: str = "3D",
    is_bookable_now: bool = True,
    venue_name: str = "Bashundhara City Shopping Mall, Panthapath",
) -> notifier.ShowInfo:
    return notifier.ShowInfo(
        show_id=show_id,
        date=date,
        time=time,
        status="Selling",
        format=fmt,
        venue_id="v1",
        venue_name=venue_name,
        available_seats=available_seats,
        total_seats=total_seats,
        sales_channel="Both",
        cutoff_minutes=60,
        is_bookable_now=is_bookable_now,
        hall_id=hall_id,
        hall_name=hall_name,
        hall_tier=hall_tier,
        seat_url=f"https://starcineplex.com/shows/{show_id}/seats",
    )


def test_prioritize_shows_prefers_open_queue_atmos_and_seat_abundance() -> None:
    now = datetime(2099, 12, 19, 12, 0, tzinfo=notifier.DHAKA_TZ)
    client = QueueFakeClient(
        movies={},
        shows={},
        on_sale_ids=set(),
        queues={
            "s-prime-open": {"isActive": False},
            "s-low-seats": {"isActive": False},
            "s-queued": {"isActive": True, "opensAt": None},
            "s-premium": {"isActive": False},
        },
    )
    shows = [
        _make_show("s-low-seats", time="20:00", available_seats=2),
        _make_show("s-queued", time="14:05", available_seats=220),
        _make_show(
            "s-premium",
            time="14:05",
            hall_id="h1",
            hall_name="Hall 1",
            hall_tier="Premium",
            available_seats=220,
            total_seats=248,
        ),
        _make_show("s-prime-open", time="14:05", available_seats=190),
    ]

    ranked = qj.prioritize_shows(client, shows, notifier.ShowFilters(), now=now)
    assert [r.show.show_id for r in ranked] == [
        "s-prime-open",
        "s-queued",
        "s-premium",
        "s-low-seats",
    ]
    report = qj.format_priority_report(ranked)
    assert "#1" in report and "s-prime-open" in report and "QUEUE:OPEN" in report


def test_prioritize_shows_respects_user_filter_order() -> None:
    now = datetime(2099, 12, 19, 12, 0, tzinfo=notifier.DHAKA_TZ)
    client = QueueFakeClient(movies={}, shows={}, on_sale_ids=set())
    shows = [
        _make_show("s-dec21", date="2099-12-21", time="14:05", available_seats=180),
        _make_show("s-dec20", date="2099-12-20", time="14:05", available_seats=180),
    ]
    filters = notifier.ShowFilters(dates=("2099-12-20", "2099-12-21"))
    ranked = qj.prioritize_shows(client, shows, filters, probe_queue=False, now=now)
    assert ranked[0].show.show_id == "s-dec20"


def test_build_alarm_wav_duration_is_5_seconds() -> None:
    wav_bytes = qj._build_alarm_wav(5.0)
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        duration = wf.getnframes() / wf.getframerate()
    assert 4.9 <= duration <= 5.1


def test_join_queue_flag_dispatches_and_triggers_browser_alarm_os_and_discord(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = QueueFakeClient(
        movies={
            "avengers-doomsday": {
                "id": "m2",
                "slug": "avengers-doomsday",
                "title": {"en": "Avengers: Doomsday", "bn": "Avengers: Doomsday"},
                "posterUrl": "https://cdn.kichole.com/avengers.png",
                "releaseDate": "2099-12-18",
                "localReleaseDate": "2099-12-18",
                "formats": ["2D", "3D"],
                "isNowShowing": True,
                "isUpcoming": False,
                "manuallyArchivedAtUtc": None,
                "approvalStatus": "Approved",
            }
        },
        shows={
            "m2": [
                {
                    "id": "s-2seats",
                    "date": "2099-12-20",
                    "time": "20:00",
                    "status": "Selling",
                    "format": "3D",
                    "venueId": "v1",
                    "hallId": "h6",
                    "availableSeats": 2,
                    "totalSeats": 231,
                    "effectiveSalesChannel": "Both",
                    "effectiveOnlineSalesCutoffMinutes": 60,
                },
                {
                    "id": "s-best",
                    "date": "2099-12-20",
                    "time": "14:05",
                    "status": "Selling",
                    "format": "3D",
                    "venueId": "v1",
                    "hallId": "h6",
                    "availableSeats": 200,
                    "totalSeats": 231,
                    "effectiveSalesChannel": "Both",
                    "effectiveOnlineSalesCutoffMinutes": 60,
                },
            ]
        },
        on_sale_ids={"m2"},
    )

    opened_urls: list[str] = []
    alarms_played: list[float] = []
    os_notifs: list[tuple[str, str]] = []
    discord_alerts: list[tuple[str, list[str]]] = []

    monkeypatch.setattr(qj, "open_seat_map_in_browser", lambda url: opened_urls.append(url) or True)
    monkeypatch.setattr(qj, "play_alarm", lambda duration_seconds=5.0: alarms_played.append(duration_seconds) or None)
    monkeypatch.setattr(qj, "send_os_notification", lambda title, msg: os_notifs.append((title, msg)) or True)
    monkeypatch.setattr(
        notifier,
        "send_discord_alert",
        lambda url, avail, session=None, new_shows=None, mention=None, trigger_kind="NEW": discord_alerts.append(
            (trigger_kind, [s.show_id for s in (new_shows or [])])
        ),
    )

    state_file = tmp_path / "state.json"
    exit_code = notifier.main(
        [
            "--config",
            str(tmp_path / "missing.json"),
            "--state",
            str(state_file),
            "--join-queue",
            "avengers-doomsday",
            "--date",
            "2099-12-20",
            "--hall",
            "Hall 6",
            "--webhook",
            "https://discord.com/api/webhooks/123456/token",
        ],
        client=client,
    )

    assert exit_code == 0
    assert opened_urls == ["https://starcineplex.com/shows/s-best/seats"]
    assert alarms_played == [5.0]
    assert len(os_notifs) == 1 and "[NEW 20-12]" in os_notifs[0][0]
    assert discord_alerts == [("NEW", ["s-best", "s-2seats"])]


def test_venue_preference_strictly_beats_seat_abundance_and_queue() -> None:
    now = datetime(2099, 12, 19, 12, 0, tzinfo=notifier.DHAKA_TZ)
    client = QueueFakeClient(
        movies={},
        shows={},
        on_sale_ids=set(),
        queues={
            "s-bashundhara": {"isActive": True, "opensAt": None},
            "s-mirpur": {"isActive": False},
        },
    )
    shows = [
        _make_show(
            "s-mirpur",
            venue_name="Sony Square, Mirpur",
            available_seats=250,
            total_seats=260,
        ),
        _make_show(
            "s-bashundhara",
            venue_name="Bashundhara City Shopping Mall, Panthapath",
            available_seats=5,
            total_seats=231,
        ),
    ]
    filters = notifier.ShowFilters(venues=("Bashundhara", "Mirpur"))
    ranked = qj.prioritize_shows(client, shows, filters, now=now)
    assert [r.show.show_id for r in ranked] == ["s-bashundhara", "s-mirpur"]


def test_dynamic_fallback_and_tiebreak_notices_print_to_terminal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    client = QueueFakeClient(
        movies={
            "avengers-doomsday": {
                "id": "m2",
                "slug": "avengers-doomsday",
                "title": {"en": "Avengers: Doomsday", "bn": "Avengers: Doomsday"},
                "formats": ["3D"],
                "isNowShowing": True,
                "isUpcoming": False,
                "manuallyArchivedAtUtc": None,
                "approvalStatus": "Approved",
            }
        },
        shows={
            "m2": [
                {
                    "id": "s-mirpur-1",
                    "date": "2099-12-20",
                    "time": "14:05",
                    "status": "Selling",
                    "format": "3D",
                    "venueId": "v2",
                    "hallId": "h1",
                    "availableSeats": 200,
                    "totalSeats": 408,
                    "effectiveSalesChannel": "Both",
                    "effectiveOnlineSalesCutoffMinutes": 60,
                },
                {
                    "id": "s-mirpur-2",
                    "date": "2099-12-20",
                    "time": "10:40",
                    "status": "Selling",
                    "format": "3D",
                    "venueId": "v2",
                    "hallId": "h1",
                    "availableSeats": 50,
                    "totalSeats": 408,
                    "effectiveSalesChannel": "Both",
                    "effectiveOnlineSalesCutoffMinutes": 60,
                },
            ]
        },
        on_sale_ids={"m2"},
    )
    client._venues = {
        "v1": "Bashundhara City Shopping Mall, Panthapath",
        "v2": "Sony Square, Mirpur",
    }
    client._halls["h1"] = {
        "name": "Hall 1",
        "tier": "Premium",
        "venue_name": "Sony Square, Mirpur",
        "capacity": 408,
    }

    filters = notifier.ShowFilters(venues=("Bashundhara", "Mirpur"))
    state = notifier.NotificationState(tmp_path / "state.json")
    qj.run_queue_join_cycle(
        client,
        ["avengers-doomsday"],
        None,
        state,
        dry_run=True,
        filters=filters,
    )
    out = capsys.readouterr().out
    assert "[PRIORITY FALLBACK]" in out
    assert "Bashundhara" in out and "Mirpur" in out
    assert "[DYNAMIC SELECTION]" in out
