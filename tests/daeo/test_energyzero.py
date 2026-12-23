"""EnergyZero provider tests."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest

from daeo.providers.base import ProviderError
from daeo.providers.energyzero import EnergyZeroProvider

TZ = ZoneInfo("Europe/Amsterdam")
START = datetime(2026, 11, 15, 12, 0, tzinfo=TZ)
END = datetime(2026, 11, 15, 12, 45, tzinfo=TZ)


def _entry(start: str, end: str, value: str) -> dict:
    return {"start": start, "end": end, "price": {"value": value}}


def _payload(series_key: str = "all_in_with_vat") -> dict:
    payload = {
        "interval": "RESPONSE_INTERVAL_QUARTER",
        "range": {
            "start": "2026-11-14T23:00:00Z",
            "end": "2026-11-15T23:00:00Z",
        },
        series_key: [
            _entry(
                "2026-11-15T10:45:00Z",
                "2026-11-15T11:00:00Z",
                "9.99",
            ),
            _entry(
                "2026-11-15T11:00:00Z",
                "2026-11-15T11:15:00Z",
                "0.31",
            ),
            _entry(
                "2026-11-15T11:15:00Z",
                "2026-11-15T11:30:00Z",
                "0.32",
            ),
            _entry(
                "2026-11-15T11:30:00Z",
                "2026-11-15T11:45:00Z",
                "0.33",
            ),
        ],
    }
    if series_key == "all_in_with_vat":
        payload["base"] = [
            _entry("2026-11-15T11:00:00Z", "2026-11-15T11:15:00Z", "0.04"),
            _entry("2026-11-15T11:15:00Z", "2026-11-15T11:30:00Z", "-0.02"),
            _entry("2026-11-15T11:30:00Z", "2026-11-15T11:45:00Z", "0.03"),
        ]
    return payload


def _provider(payload: dict, status_code: int = 200, check=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if check is not None:
            check(request)
        return httpx.Response(status_code, json=payload)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    return EnergyZeroProvider(client=client)


def test_fetch_prices_parses_all_in_values() -> None:
    def check(request: httpx.Request) -> None:
        assert request.url.params["date"] == "15-11-2026"
        assert request.url.params["interval"] == "INTERVAL_QUARTER"
        assert request.url.params["energyType"] == "ENERGY_TYPE_ELECTRICITY"

    provider = _provider(_payload(), check=check)
    prices = provider.fetch_prices(START, END, 15, export_price_eur_kwh=0.05)

    assert [point.import_eur_kwh for point in prices] == [0.31, 0.32, 0.33]
    assert [point.export_eur_kwh for point in prices] == [0.05, 0.05, 0.05]
    assert prices[0].start == START
    assert prices[0].start.utcoffset().total_seconds() == 3600
    assert prices[1].start == START.replace(minute=15)


def test_fallback_to_all_in_without_vat() -> None:
    provider = _provider(_payload("all_in"))
    prices = provider.fetch_prices(START, END, 15)
    assert [point.import_eur_kwh for point in prices] == [0.31, 0.32, 0.33]


def test_http_error_is_reported() -> None:
    provider = _provider(
        {"code": 5, "message": "prices do not span the whole requested date"},
        status_code=404,
    )
    with pytest.raises(ProviderError, match="HTTP 404"):
        provider.fetch_prices(START, END, 15)


def test_missing_series_is_reported() -> None:
    provider = _provider({"interval": "RESPONSE_INTERVAL_QUARTER"})
    with pytest.raises(ProviderError, match="did not return a price series"):
        provider.fetch_prices(START, END, 15)


def test_gap_is_reported() -> None:
    payload = _payload()
    payload["all_in_with_vat"] = [
        payload["all_in_with_vat"][0],
        payload["all_in_with_vat"][1],
        payload["all_in_with_vat"][3],
    ]
    provider = _provider(payload)
    with pytest.raises(ProviderError, match="gap"):
        provider.fetch_prices(START, END, 15)


def test_unsupported_interval_is_reported() -> None:
    provider = _provider(_payload())
    with pytest.raises(ProviderError, match="15-minute or hourly"):
        provider.fetch_prices(START, END, 30)


def test_naive_datetime_is_reported() -> None:
    provider = _provider(_payload())
    with pytest.raises(ProviderError, match="timezone-aware"):
        provider.fetch_prices(
            START.replace(tzinfo=None),
            END.replace(tzinfo=None),
            15,
        )


def test_fetch_uses_base_market_series_for_export() -> None:
    provider = _provider(_payload())
    prices = provider.fetch_prices(START, END, 15)
    assert [point.import_eur_kwh for point in prices] == [0.31, 0.32, 0.33]
    assert [point.export_eur_kwh for point in prices] == [0.04, -0.02, 0.03]


def test_fixed_export_override_wins_over_market_series() -> None:
    provider = _provider(_payload())
    prices = provider.fetch_prices(START, END, 15, export_price_eur_kwh=0.01)
    assert [point.export_eur_kwh for point in prices] == [0.01, 0.01, 0.01]


def _local_day_payload(day: int, price: float, month: int = 11) -> dict:
    """A full CET calendar day of hourly entries, as the public endpoint serves it."""
    start_local = datetime(2026, month, day, 0, 0, tzinfo=TZ)
    entries = []
    for hour in range(24):
        slot = start_local + timedelta(hours=hour)
        entries.append(
            {
                "start": slot.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "end": (slot + timedelta(hours=1)).astimezone(UTC).strftime(
                    "%Y-%m-%dT%H:%M:%SZ"
                ),
                "price": {"value": f"{price + hour / 100:.2f}"},
            }
        )
    return {"interval": "RESPONSE_INTERVAL_HOUR", "all_in_with_vat": entries}


def test_window_crossing_midnight_requests_every_day() -> None:
    """The endpoint serves one date per call, so a rolling 24h window needs two."""
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        date = request.url.params["date"]
        requested.append(date)
        day = int(date.split("-")[0])
        return httpx.Response(200, json=_local_day_payload(day, 0.20 if day == 15 else 0.30))

    provider = EnergyZeroProvider(client=httpx.Client(transport=httpx.MockTransport(handler)))
    start = datetime(2026, 11, 15, 20, 0, tzinfo=TZ)
    prices = provider.fetch_prices(start, start + timedelta(hours=24), 60)

    assert requested == ["15-11-2026", "16-11-2026"]
    assert len(prices) == 24
    assert prices[0].start == start
    assert prices[0].import_eur_kwh == pytest.approx(0.40)  # 0.20 + 20th hour
    assert prices[4].start == datetime(2026, 11, 16, 0, 0, tzinfo=TZ)
    assert prices[4].import_eur_kwh == pytest.approx(0.30)
    assert prices[-1].start == datetime(2026, 11, 16, 19, 0, tzinfo=TZ)


def test_unpublished_later_day_returns_the_published_hours() -> None:
    """Overnight the next day is not published yet: serve today's hours, don't fail."""
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        date = request.url.params["date"]
        requested.append(date)
        if date == "23-12-2026":
            return httpx.Response(200, json=_local_day_payload(23, 0.30, month=12))
        return httpx.Response(
            404, json={"code": 5, "message": "no prices found for the given date"}
        )

    provider = EnergyZeroProvider(client=httpx.Client(transport=httpx.MockTransport(handler)))
    start = datetime(2026, 12, 23, 2, 0, tzinfo=TZ)
    prices = provider.fetch_prices(start, start + timedelta(hours=24), 60)

    assert requested == ["23-12-2026", "24-12-2026"]
    assert prices[0].start == start
    assert prices[-1].start == datetime(2026, 12, 23, 23, 0, tzinfo=TZ)
    assert len(prices) == 22


def test_first_day_missing_still_fails() -> None:
    """A missing day for the window's own first date is a real provider failure."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404, json={"code": 5, "message": "no prices found for the given date"}
        )

    provider = EnergyZeroProvider(client=httpx.Client(transport=httpx.MockTransport(handler)))
    start = datetime(2026, 12, 23, 2, 0, tzinfo=TZ)
    with pytest.raises(ProviderError, match="HTTP 404"):
        provider.fetch_prices(start, start + timedelta(hours=24), 60)

