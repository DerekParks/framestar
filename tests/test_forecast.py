import asyncio
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from framestar import forecast
from framestar.app import create_app
from framestar.config import Location
from framestar.weathernext import Hour, daily_forecast

DENVER = Location(name="Denver", lat=39.7392, lon=-104.9903)


def gfs_body():
    return {
        "daily": {
            "time": ["2026-12-07", "2026-12-08", "2026-12-09"],
            "temperature_2m_max": [30.4, 36.2, None],
            "temperature_2m_min": [10.0, 16.6, 23.0],
            "precipitation_sum": [0.0, 0.12, 0.0],
            "snowfall_sum": [0.0, 1.4, 0.0],
        }
    }


@respx.mock
def test_gfs_asks_for_fahrenheit_inches_and_drops_past_days():
    route = respx.get(forecast.OPEN_METEO).respond(json=gfs_body())

    async def go():
        async with httpx.AsyncClient() as client:
            return await forecast.gfs(client, DENVER, "America/Denver", date(2026, 12, 8), 7)

    body = asyncio.run(go())
    params = route.calls[0].request.url.params
    assert params["models"] == "gfs_seamless" and params["temperature_unit"] == "fahrenheit"
    assert params["precipitation_unit"] == "inch"
    assert [d["date"] for d in body["days"]] == ["2026-12-08", "2026-12-09"]
    assert body["days"][0] == {
        "date": "2026-12-08", "high_f": 36, "low_f": 17, "high_p90_f": None, "low_p10_f": None,
        "precip_in": 0.12, "snow_in": 1.4,
    }
    assert body["days"][1]["high_f"] is None


def test_weathernext_daily_forecast_lapses_and_keeps_spread():
    tz = ZoneInfo("America/Denver")
    start = datetime(2026, 12, 8, 7, tzinfo=UTC)  # Denver midnight
    hours = [
        Hour(start + timedelta(hours=i + 1), temp_c=float(i % 24) - 10, dewpoint_c=-20, precip_mm=0.0,
             temp_p10_c=float(i % 24) - 13, temp_p90_c=float(i % 24) - 7)
        for i in range(48)
    ]
    days = daily_forecast(hours, lapse_m=-1000, snow_ratio=12, tz=tz)  # point 1 km below the cell: +6.5 °C
    assert [d["date"] for d in days] == ["2026-12-08", "2026-12-09"]
    first = days[0]
    assert (first["low_f"], first["high_f"]) == (round((-10 + 6.5) * 9 / 5 + 32), round((13 + 6.5) * 9 / 5 + 32))
    assert first["low_p10_f"] < first["low_f"] < first["high_f"] < first["high_p90_f"]
    assert first["precip_in"] == 0 and first["snow_in"] == 0


@pytest.fixture
def client(example_config):
    with TestClient(create_app(example_config, httpx.AsyncClient())) as c:
        yield c


def test_forecast_endpoint_validates(client):
    assert client.get("/api/forecast/ecmwf").status_code == 404
    assert client.get("/api/forecast/gfs?location=nowhere").status_code == 404
    assert client.get("/api/forecast/gfs?days=11").status_code == 422


@respx.mock
def test_forecast_endpoint_defaults_to_first_location(client):
    route = respx.get(forecast.OPEN_METEO).respond(json=gfs_body())
    body = client.get("/api/forecast/gfs").json()
    assert body["location"] == "Denver" and body["model"] == "gfs"
    assert route.calls[0].request.url.params["latitude"] == "39.7392"


def test_widget_pages_served(client):
    for page in ("radar.html", "forecast.html", "widget.css"):
        assert client.get(f"/widget/{page}").status_code == 200
