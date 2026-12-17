"""Unit tests for Star Cineplex availability evaluation and Discord alerting."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from starcineplex_notifier import (
    DHAKA_TZ,
    NotificationState,
    ShowFilters,
    StarCineplexClient,
    _format_alert_tag,
    build_discord_payload,
    evaluate_movie_availability,
    format_startup_summary,
    load_config,
    main,
    parse_movie_slug,
    run_check_cycle,
    validate_startup_settings,
)


class FakeClient(StarCineplexClient):
    """In-memory stub of StarCineplexClient for deterministic tests."""

    def __init__(
        self,
        movies: dict[str, dict[str, Any]],
        shows: dict[str, list[dict[str, Any]]],
        on_sale_ids: set[str],
        venues: dict[str, str] | None = None,
        halls: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        self._movies = movies
        self._shows = shows
        self._on_sale_ids = on_sale_ids
        self._venues = venues or {"v1": "Bashundhara City, Dhaka"}
        self._halls = halls or {
            "h1": {
                "name": "Hall 1",
                "tier": "Premium",
                "venue_name": "Bashundhara City, Dhaka",
                "capacity": 248,
            },
            "h6": {
                "name": "Hall 6 (Atmos)",
                "tier": "Atmos",
                "venue_name": "Bashundhara City, Dhaka",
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
        results: list[dict[str, Any]] = []
        for m in self._movies.values():
            if listing == "on-sale" and not m.get("isNowShowing"):
                continue
            if listing == "coming-soon" and not m.get("isUpcoming"):
                continue
            results.append(m)
        return results


def _sample_movie(
    movie_id: str,
    slug: str,
    title: str,
    *,
    is_now_showing: bool,
    is_upcoming: bool,
    archived: str | None = None,
    approval: str = "Approved",
) -> dict[str, Any]:
    return {
        "id": movie_id,
        "slug": slug,
        "title": {"en": title, "bn": title},
        "posterUrl": f"https://cdn.kichole.com/{slug}.png",
        "releaseDate": "2026-12-18",
        "localReleaseDate": "2026-12-17",
        "formats": ["2D", "3D"],
        "isNowShowing": is_now_showing,
        "isUpcoming": is_upcoming,
        "manuallyArchivedAtUtc": archived,
        "approvalStatus": approval,
    }


def _sample_show(
    show_id: str,
    date: str,
    time: str,
    *,
    status: str = "Selling",
    seats: int = 50,
    channel: str = "Both",
    cutoff: int = 30,
    hall_id: str = "h1",
    venue_id: str = "v1",
    fmt: str = "2D",
) -> dict[str, Any]:
    return {
        "id": show_id,
        "date": date,
        "time": time,
        "status": status,
        "format": fmt,
        "venueId": venue_id,
        "hallId": hall_id,
        "availableSeats": seats,
        "totalSeats": 231 if hall_id == "h6" else 100,
        "effectiveSalesChannel": channel,
        "effectiveOnlineSalesCutoffMinutes": cutoff,
    }


def test_parse_movie_slug() -> None:
    assert parse_movie_slug("https://starcineplex.com/movies/dune-part-three") == "dune-part-three"
    assert parse_movie_slug("https://starcineplex.com/movies/avengers-doomsday/") == "avengers-doomsday"
    assert parse_movie_slug("starcineplex.com/movies/onno-pata?ref=home") == "onno-pata"
    assert parse_movie_slug("japito-jibon") == "japito-jibon"
    with pytest.raises(ValueError):
        parse_movie_slug("")


def test_available_movie_detected() -> None:
    now = datetime(2026, 12, 16, 22, 0, tzinfo=DHAKA_TZ)
    client = FakeClient(
        movies={
            "dune-part-three": _sample_movie(
                "m1", "dune-part-three", "Dune: Part Three", is_now_showing=True, is_upcoming=False
            )
        },
        shows={"m1": [_sample_show("s1", "2026-12-17", "14:00", seats=116)]},
        on_sale_ids={"m1"},
    )
    res = evaluate_movie_availability(client, "https://starcineplex.com/movies/dune-part-three", now=now)
    assert res.is_available is True
    assert res.today_or_future_shows_count == 1
    assert res.future_bookable_shows_count == 1
    assert res.available_seats_total == 116
    assert "Bashundhara City, Dhaka" in res.shows_by_branch


def test_coming_soon_with_cancelled_shows_is_unavailable() -> None:
    """Mimics avengers-doomsday having historical Cancelled shows while Coming Soon."""
    now = datetime(2026, 12, 16, 22, 0, tzinfo=DHAKA_TZ)
    client = FakeClient(
        movies={
            "avengers-doomsday": _sample_movie(
                "m2", "avengers-doomsday", "Avengers: Doomsday", is_now_showing=False, is_upcoming=True
            )
        },
        shows={"m2": [_sample_show("s1", "2026-10-16", "11:45", status="Cancelled", seats=243)]},
        on_sale_ids=set(),
    )
    res = evaluate_movie_availability(client, "avengers-doomsday", now=now)
    assert res.is_available is False
    assert res.active_shows_count == 0


def test_counter_only_or_sold_out_shows_not_available() -> None:
    now = datetime(2026, 12, 16, 22, 0, tzinfo=DHAKA_TZ)
    client = FakeClient(
        movies={
            "test-film": _sample_movie(
                "m3", "test-film", "Test Film", is_now_showing=True, is_upcoming=False
            )
        },
        shows={
            "m3": [
                _sample_show("s1", "2026-12-17", "15:00", seats=0),
                _sample_show("s2", "2026-12-17", "18:00", seats=40, channel="Counter"),
            ]
        },
        on_sale_ids={"m3"},
    )
    res = evaluate_movie_availability(client, "test-film", now=now)
    assert res.is_available is False


def test_strict_future_filters_past_cutoff_shows_on_same_day() -> None:
    now = datetime(2026, 12, 16, 22, 0, tzinfo=DHAKA_TZ)
    client = FakeClient(
        movies={
            "onno-pata": _sample_movie(
                "m4", "onno-pata", "Onno Pata", is_now_showing=True, is_upcoming=False
            )
        },
        shows={"m4": [_sample_show("s1", "2026-12-16", "17:00", seats=72)]},
        on_sale_ids={"m4"},
    )
    lenient = evaluate_movie_availability(client, "onno-pata", strict_future=False, now=now)
    strict = evaluate_movie_availability(client, "onno-pata", strict_future=True, now=now)
    assert lenient.is_available is True
    assert lenient.future_bookable_shows_count == 0
    assert strict.is_available is False


def test_discord_payload_structure() -> None:
    now = datetime(2026, 12, 16, 22, 0, tzinfo=DHAKA_TZ)
    client = FakeClient(
        movies={
            "dune-part-three": _sample_movie(
                "m1", "dune-part-three", "Dune: Part Three", is_now_showing=True, is_upcoming=False
            )
        },
        shows={"m1": [_sample_show("s1", "2026-12-17", "10:50", seats=116)]},
        on_sale_ids={"m1"},
    )
    res = evaluate_movie_availability(client, "dune-part-three", now=now)
    payload = build_discord_payload(res, mention="@everyone")
    assert payload["content"].startswith("[NEW 17-12] @everyone ")
    assert "Dune: Part Three" in payload["content"]
    restock_payload = build_discord_payload(res, trigger_kind="RESTOCK")
    assert restock_payload["content"].startswith("[RESTOCK 17-12] ")
    assert _format_alert_tag("NEW", ["2026-12-19", "2026-12-20"]) == "[NEW 19-12,20-12]"
    embed = payload["embeds"][0]
    assert embed["url"] == "https://starcineplex.com/movies/dune-part-three"
    assert embed["thumbnail"]["url"] == "https://cdn.kichole.com/dune-part-three.png"
    showtimes_field = next(
        f for f in embed["fields"] if f["name"] == "Showtimes (Click to Select Seats)"
    )
    assert "https://starcineplex.com/shows/s1/seats" in showtimes_field["value"]


def test_state_prevents_duplicate_notifications(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []
    monkeypatch.setattr(
        "starcineplex_notifier.send_discord_alert",
        lambda url, avail, session=None, new_shows=None, mention=None, trigger_kind="NEW": sent.append(
            avail.slug
        ),
    )

    client = FakeClient(
        movies={
            "dune-part-three": _sample_movie(
                "m1", "dune-part-three", "Dune: Part Three", is_now_showing=True, is_upcoming=False
            )
        },
        shows={"m1": [_sample_show("s1", "2099-12-17", "10:50", seats=10)]},
        on_sale_ids={"m1"},
    )
    state = NotificationState(tmp_path / "state.json")

    run_check_cycle(client, ["dune-part-three"], "https://discord.com/api/webhooks/1/x", state)
    run_check_cycle(client, ["dune-part-three"], "https://discord.com/api/webhooks/1/x", state)
    assert sent == ["dune-part-three"]


def test_load_config_gracefully_handles_missing_and_invalid_files(tmp_path: Path) -> None:
    # Missing file
    assert load_config(tmp_path / "does-not-exist.json") == {}

    # Malformed JSON
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not valid json", encoding="utf-8")
    assert load_config(bad_json) == {}

    # Non-object JSON
    list_json = tmp_path / "list.json"
    list_json.write_text('["a", "b"]', encoding="utf-8")
    assert load_config(list_json) == {}

    # Invalid field types sanitized gracefully
    weird_fields = tmp_path / "weird.json"
    weird_fields.write_text('{"movies": "single-string", "discord_webhook_url": 123}', encoding="utf-8")
    assert load_config(weird_fields) == {}

    # Valid config with extra whitespace and mixed entries
    valid = tmp_path / "valid.json"
    valid.write_text(
        '{"movies": ["  dune-part-three ", "", 42], "discord_webhook_url": " https://discord.com/api/webhooks/1/x "}',
        encoding="utf-8",
    )
    assert load_config(valid) == {
        "movies": ["dune-part-three"],
        "discord_webhook_url": "https://discord.com/api/webhooks/1/x",
    }


def test_main_exits_cleanly_without_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MOVIES", raising=False)
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    fake = FakeClient(movies={}, shows={}, on_sale_ids=set())
    exit_code = main(["--config", str(tmp_path / "missing.json")], client=fake)
    assert exit_code == 2


def test_state_permission_error_does_not_crash_or_spam(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[str] = []
    monkeypatch.setattr(
        "starcineplex_notifier.send_discord_alert",
        lambda url, avail, session=None, new_shows=None, mention=None, trigger_kind="NEW": sent.append(
            avail.slug
        ),
    )

    client = FakeClient(
        movies={
            "dune-part-three": _sample_movie(
                "m1", "dune-part-three", "Dune: Part Three", is_now_showing=True, is_upcoming=False
            )
        },
        shows={"m1": [_sample_show("s1", "2099-12-17", "10:50", seats=10)]},
        on_sale_ids={"m1"},
    )
    state = NotificationState(tmp_path / "readonly" / "state.json")

    def deny_write(*args: Any, **kwargs: Any) -> None:
        raise PermissionError(13, "Permission denied", str(state.path))

    monkeypatch.setattr(Path, "write_text", deny_write)

    run_check_cycle(client, ["dune-part-three"], "https://discord.com/api/webhooks/1/x", state)
    run_check_cycle(client, ["dune-part-three"], "https://discord.com/api/webhooks/1/x", state)
    assert sent == ["dune-part-three"]


def test_multiphase_new_dates_and_halls_trigger_new_alerts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alerts: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(
        "starcineplex_notifier.send_discord_alert",
        lambda url, avail, session=None, new_shows=None, mention=None, trigger_kind="NEW": alerts.append(
            (trigger_kind, [s.show_id for s in (new_shows or [])])
        ),
    )

    shows_list = [_sample_show("dec18-h1", "2099-12-18", "11:00", hall_id="h1", seats=20)]
    client = FakeClient(
        movies={
            "avengers-doomsday": _sample_movie(
                "m2", "avengers-doomsday", "Avengers: Doomsday", is_now_showing=True, is_upcoming=False
            )
        },
        shows={"m2": shows_list},
        on_sale_ids={"m2"},
    )
    state = NotificationState(tmp_path / "state.json")

    # Phase 1: Dec 18 releases
    run_check_cycle(client, ["avengers-doomsday"], "https://discord.com/api/webhooks/1/x", state)
    assert alerts == [("NEW", ["dec18-h1"])]

    # Polling again with no new shows does not re-alert
    run_check_cycle(client, ["avengers-doomsday"], "https://discord.com/api/webhooks/1/x", state)
    assert len(alerts) == 1

    # Phase 2: Dec 19 + Dec 20 Hall 6 Atmos release -> triggers new alert ONLY for new show IDs
    shows_list.extend(
        [
            _sample_show("dec19-h1", "2099-12-19", "11:00", hall_id="h1", seats=40),
            _sample_show("dec20-h6", "2099-12-20", "14:05", hall_id="h6", fmt="3D", seats=210),
        ]
    )
    run_check_cycle(client, ["avengers-doomsday"], "https://discord.com/api/webhooks/1/x", state)
    assert alerts == [("NEW", ["dec18-h1"]), ("NEW", ["dec19-h1", "dec20-h6"])]

    # Forced re-alert uses FORCED tag
    run_check_cycle(
        client, ["avengers-doomsday"], "https://discord.com/api/webhooks/1/x", state, force=True
    )
    assert alerts[-1][0] == "FORCED"


def test_filters_target_date_hall_tier_and_min_seats() -> None:
    now = datetime(2026, 12, 17, 14, 0, tzinfo=DHAKA_TZ)
    client = FakeClient(
        movies={
            "avengers-doomsday": _sample_movie(
                "m2", "avengers-doomsday", "Avengers: Doomsday", is_now_showing=True, is_upcoming=False
            )
        },
        shows={
            "m2": [
                _sample_show("s-dec19", "2026-12-19", "11:10", hall_id="h6", fmt="3D", seats=2),
                _sample_show("s-dec20-h1", "2026-12-20", "11:10", hall_id="h1", fmt="3D", seats=200),
                _sample_show("s-dec20-h6-1seat", "2026-12-20", "11:10", hall_id="h6", fmt="3D", seats=1),
                _sample_show("s-dec20-h6-good", "2026-12-20", "14:05", hall_id="h6", fmt="3D", seats=190),
            ]
        },
        on_sale_ids={"m2"},
    )
    filters = ShowFilters(
        dates=("2026-12-20",),
        halls=("Hall 6",),
        tiers=("Atmos",),
        min_seats=5,
    )
    res = evaluate_movie_availability(client, "avengers-doomsday", filters=filters, now=now)
    assert res.is_available is True
    assert res.today_or_future_shows_count == 1
    matching = res.shows_by_branch["Bashundhara City, Dhaka"]
    assert [s.show_id for s in matching] == ["s-dec20-h6-good"]
    assert matching[0].hall_name == "Hall 6 (Atmos)"
    assert matching[0].hall_tier == "Atmos"
    assert matching[0].seat_url == "https://starcineplex.com/shows/s-dec20-h6-good/seats"


def test_restock_re_alerts_after_show_sells_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alerts: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "starcineplex_notifier.send_discord_alert",
        lambda url, avail, session=None, new_shows=None, mention=None, trigger_kind="NEW": alerts.append(
            (trigger_kind, ",".join(s.show_id for s in (new_shows or [])))
        ),
    )

    shows_list = [_sample_show("dec20-h6", "2099-12-20", "14:05", hall_id="h6", seats=10)]
    client = FakeClient(
        movies={
            "avengers-doomsday": _sample_movie(
                "m2", "avengers-doomsday", "Avengers: Doomsday", is_now_showing=True, is_upcoming=False
            )
        },
        shows={"m2": shows_list},
        on_sale_ids={"m2"},
    )
    state = NotificationState(tmp_path / "state.json")
    filters = ShowFilters(dates=("2099-12-20",), halls=("Hall 6",), min_seats=2)

    run_check_cycle(
        client, ["avengers-doomsday"], "https://discord.com/api/webhooks/1/x", state,
        filters=filters, alert_on_restock=True,
    )
    assert alerts == [("NEW", "dec20-h6")]

    # Sells out (0 seats) -> clears from active show_ids while keeping seen_show_ids
    shows_list[0] = _sample_show("dec20-h6", "2099-12-20", "14:05", hall_id="h6", seats=0)
    run_check_cycle(
        client, ["avengers-doomsday"], "https://discord.com/api/webhooks/1/x", state,
        filters=filters, alert_on_restock=True,
    )
    assert len(alerts) == 1

    # Seats restock -> re-alerts with RESTOCK tag!
    shows_list[0] = _sample_show("dec20-h6", "2099-12-20", "14:05", hall_id="h6", seats=4)
    run_check_cycle(
        client, ["avengers-doomsday"], "https://discord.com/api/webhooks/1/x", state,
        filters=filters, alert_on_restock=True,
    )
    assert alerts == [("NEW", "dec20-h6"), ("RESTOCK", "dec20-h6")]


def test_validate_startup_settings_collects_all_errors_and_options() -> None:
    now = datetime(2026, 12, 17, 14, 0, tzinfo=DHAKA_TZ)
    client = FakeClient(
        movies={
            "dune-part-three": _sample_movie(
                "m1", "dune-part-three", "Dune: Part Three", is_now_showing=True, is_upcoming=False
            ),
            "avengers-doomsday": _sample_movie(
                "m2", "avengers-doomsday", "Avengers: Doomsday", is_now_showing=False, is_upcoming=True
            ),
        },
        shows={"m1": [_sample_show("s1", "2026-12-18", "11:00", hall_id="h6", seats=50)]},
        on_sale_ids={"m1"},
        venues={"v1": "Bashundhara City, Dhaka", "v2": "SKS Tower, Mohakhali"},
    )
    bad_filters = ShowFilters(
        dates=("2026-12-01", "not-a-date"),
        halls=("Hall 99",),
        tiers=("IMAX",),
        venues=("Jamuna Future Park",),
        formats=("4DX",),
        min_seats=0,
    )
    errors = validate_startup_settings(
        client,
        movies=["missing-film"],
        filters=bad_filters,
        webhook_url="https://example.com/bad",
        dry_run=False,
        watch=True,
        interval=0,
        now=now,
    )
    combined = "\n".join(errors)
    # Every single setting/filter failure must be reported together
    assert len(errors) >= 8
    assert "Webhook:" in combined
    assert "Interval:" in combined
    assert "Movie 'missing-film':" in combined and "dune-part-three" in combined
    assert "Date '2026-12-01':" in combined
    assert "Date 'not-a-date':" in combined
    assert "Venue 'Jamuna Future Park':" in combined and "SKS Tower, Mohakhali" in combined
    assert "Hall 'Hall 99':" in combined and "Hall 6 (Atmos)" in combined
    assert "Tier 'IMAX':" in combined and "Atmos" in combined
    assert "Format '4DX':" in combined and "3D" in combined
    assert "Min seats:" in combined


def test_validate_startup_settings_combined_infeasible_and_capacity() -> None:
    now = datetime(2026, 12, 17, 14, 0, tzinfo=DHAKA_TZ)
    client = FakeClient(
        movies={
            "avengers-doomsday": _sample_movie(
                "m2", "avengers-doomsday", "Avengers: Doomsday", is_now_showing=True, is_upcoming=False
            )
        },
        shows={},
        on_sale_ids={"m2"},
        venues={"v1": "Bashundhara City, Dhaka", "v2": "SKS Tower, Mohakhali"},
        halls={
            "h6": {
                "name": "Hall 6 (Atmos)",
                "tier": "Atmos",
                "venue_name": "Bashundhara City, Dhaka",
                "capacity": 231,
            },
            "h2": {
                "name": "Hall 2",
                "tier": "Atmos",
                "venue_name": "SKS Tower, Mohakhali",
                "capacity": 264,
            },
        },
    )
    # SKS Tower does not have Hall 6
    infeasible = validate_startup_settings(
        client,
        movies=["avengers-doomsday"],
        filters=ShowFilters(venues=("SKS Tower",), halls=("Hall 6",)),
        webhook_url=None,
        dry_run=True,
        watch=False,
        interval=300,
        now=now,
    )
    assert len(infeasible) == 1
    assert "Combined filters" in infeasible[0]
    assert "SKS Tower, Mohakhali -> Hall 2 [Atmos]" in infeasible[0]

    # min_seats=300 exceeds Hall 6 capacity of 231
    too_many = validate_startup_settings(
        client,
        movies=["avengers-doomsday"],
        filters=ShowFilters(halls=("Hall 6",), min_seats=300),
        webhook_url=None,
        dry_run=True,
        watch=False,
        interval=300,
        now=now,
    )
    assert len(too_many) == 1
    assert "231 seats" in too_many[0]


def test_startup_summary_prints_settings_and_filters(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeClient(
        movies={
            "avengers-doomsday": _sample_movie(
                "m2", "avengers-doomsday", "Avengers: Doomsday", is_now_showing=True, is_upcoming=False
            )
        },
        shows={},
        on_sale_ids=set(),
    )
    exit_code = main(
        [
            "--config",
            str(tmp_path / "missing.json"),
            "--dry-run",
            "avengers-doomsday",
            "--date",
            "2099-12-20",
            "--hall",
            "Hall 6",
            "--min-seats",
            "2",
            "--mention",
            "@everyone",
        ],
        client=fake,
    )
    assert exit_code == 0
    captured = capsys.readouterr().out
    assert "Startup Settings & Filters" in captured
    assert "avengers-doomsday" in captured
    assert "2099-12-20" in captured
    assert "Hall 6" in captured
    assert "Min seats    : 2" in captured
    assert "@everyone" in captured

