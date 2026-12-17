"""Unit tests for Star Cineplex availability evaluation and Discord alerting."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from starcineplex_notifier import (
    DHAKA_TZ,
    NotificationState,
    StarCineplexClient,
    build_discord_payload,
    evaluate_movie_availability,
    load_config,
    main,
    parse_movie_slug,
    run_check_cycle,
)


class FakeClient(StarCineplexClient):
    """In-memory stub of StarCineplexClient for deterministic tests."""

    def __init__(
        self,
        movies: dict[str, dict[str, Any]],
        shows: dict[str, list[dict[str, Any]]],
        on_sale_ids: set[str],
        venues: dict[str, str] | None = None,
    ) -> None:
        self._movies = movies
        self._shows = shows
        self._on_sale_ids = on_sale_ids
        self._venues = venues or {"v1": "Bashundhara City, Dhaka"}
        self.session = None
        self._venues_cache = None
        self._listing_ids_cache = None

    def get_movie(self, slug: str) -> dict[str, Any] | None:
        return self._movies.get(slug)

    def get_on_sale_movie_ids(self, refresh: bool = False) -> set[str]:
        return self._on_sale_ids

    def get_shows(self, movie_id: str) -> list[dict[str, Any]]:
        return self._shows.get(movie_id, [])

    def get_venues_map(self, refresh: bool = False) -> dict[str, str]:
        return self._venues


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
) -> dict[str, Any]:
    return {
        "id": show_id,
        "date": date,
        "time": time,
        "status": status,
        "format": "2D",
        "venueId": "v1",
        "availableSeats": seats,
        "totalSeats": 100,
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
    payload = build_discord_payload(res)
    assert "Dune: Part Three" in payload["content"]
    embed = payload["embeds"][0]
    assert embed["url"] == "https://starcineplex.com/movies/dune-part-three"
    assert embed["thumbnail"]["url"] == "https://cdn.kichole.com/dune-part-three.png"
    assert any(f["name"] == "Branches & Showtimes" for f in embed["fields"])


def test_state_prevents_duplicate_notifications(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []
    monkeypatch.setattr(
        "starcineplex_notifier.send_discord_alert",
        lambda url, avail, session=None: sent.append(avail.slug),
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
    exit_code = main(["--config", str(tmp_path / "missing.json")])
    assert exit_code == 2


def test_state_permission_error_does_not_crash_or_spam(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[str] = []
    monkeypatch.setattr(
        "starcineplex_notifier.send_discord_alert",
        lambda url, avail, session=None: sent.append(avail.slug),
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

