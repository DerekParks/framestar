import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
import respx

from framestar import snow, weathernext
from framestar.config import SnowResort, WeatherNext
from framestar.weathernext import (
    ELEVATION,
    Hour,
    cell_center,
    complete_days,
    daily_inches,
    hourly_snow_cm,
    latest_run,
    relative_humidity,
    snow_probability,
)

DENVER = ZoneInfo("America/Denver")
RESORT = SnowResort(name="Winter Park", lat=39.8868, lon=-105.7625, elevation_m=3300)
CFG = WeatherNext(project="framestar-wx")
QUERY_URL = weathernext.BIGQUERY.format(project="framestar-wx")


class FakeCreds:
    token = "tok"
    valid = True

    def refresh(self, request):  # pragma: no cover - never invalid
        raise AssertionError


def test_cell_center_rounds_to_tenths():
    assert cell_center(39.8868, -105.7625) == (39.9, -105.8)
    assert cell_center(39.64, -105.87) == (39.6, -105.9)


@pytest.mark.parametrize(
    ("now", "run"),
    [
        (datetime(2026, 12, 8, 15, 0, tzinfo=UTC), datetime(2026, 12, 8, 6, tzinfo=UTC)),
        (datetime(2026, 12, 8, 14, 29, tzinfo=UTC), datetime(2026, 12, 8, 0, tzinfo=UTC)),
        (datetime(2026, 12, 8, 3, 0, tzinfo=UTC), datetime(2026, 12, 7, 18, tzinfo=UTC)),
    ],
)
def test_latest_run_waits_for_publication(now, run):
    assert latest_run(now) == run


def test_relative_humidity():
    assert relative_humidity(-5, -5) == 100.0
    assert relative_humidity(0, 0.5) == 100.0, "supersaturated dewpoints clamp"
    assert 49 < relative_humidity(10, 0) < 51


def test_snow_probability_follows_jennings_2018():
    # 50 % where 1.41 T + 0.09 RH = 10.04: at saturation, T = 0.74 °C.
    assert snow_probability(0.74, 100) == pytest.approx(0.5, abs=0.01)
    assert snow_probability(-5, 90) > 0.99
    assert snow_probability(5, 90) < 0.01
    assert snow_probability(2.5, 40) > snow_probability(2.5, 95), "dry air keeps snow falling warmer"
    assert snow_probability(1000, 100) == pytest.approx(0.0)


def hour(t: datetime, temp=-8.0, dew=-9.0, precip=1.0) -> Hour:
    return Hour(time=t, temp_c=temp, dewpoint_c=dew, precip_mm=precip)


def test_hourly_snow_uses_ratio_and_lapse():
    cold = hour(datetime(2026, 12, 9, tzinfo=UTC))
    assert hourly_snow_cm(cold, 0, 12) == pytest.approx(1.2, rel=1e-3), "1 mm at 12:1 is 1.2 cm"
    assert hourly_snow_cm(hour(cold.time, precip=0), 0, 12) == 0
    # +3 °C at saturation is rain at the cell, but 600 m up it is -0.9 °C: snow.
    marginal = hour(cold.time, temp=3.0, dew=3.0)
    assert hourly_snow_cm(marginal, 0, 12) < 0.1
    assert hourly_snow_cm(marginal, 600, 12) > 1.0


def test_daily_inches_buckets_by_local_day_ending_at_stamp():
    # Denver midnight is 07:00 UTC; the hour stamped 07:00 belongs to the day before.
    stamps = [datetime(2026, 12, 9, 6, tzinfo=UTC), datetime(2026, 12, 9, 7, tzinfo=UTC), datetime(2026, 12, 9, 8, tzinfo=UTC)]
    hours = [hour(t, precip=2.54 / 1.2) for t in stamps]  # 1 inch each at 12:1
    days = daily_inches(hours, 0, 12, DENVER)
    assert days == {"2026-12-08": 2.0, "2026-12-09": 1.0}


def test_complete_days_drops_partial_ends():
    start = datetime(2026, 12, 8, 13, tzinfo=UTC)  # a 12 UTC run's first hour, 06:00 in Denver
    hours = [hour(start + timedelta(hours=i)) for i in range(60)]  # to 00:00 UTC Dec 11, 17:00 Denver Dec 10
    days = daily_inches(hours, 0, 12, DENVER)
    assert sorted(days) == ["2026-12-08", "2026-12-09", "2026-12-10"]
    assert sorted(complete_days(days, hours, DENVER)) == ["2026-12-09"]


def bq_page(rows, **extra):
    return {
        "jobReference": {"jobId": "j1", "location": "US"},
        "jobComplete": True,
        "rows": [{"f": [{"v": v} for v in row]} for row in rows],
        **extra,
    }


def bq_rows(run: datetime, lat=39.9, lon=-105.8, hours=48, temp_k=263.15, precip_m=0.001):
    return [
        [
            str(lat), str(lon), str(int((run + timedelta(hours=h)).timestamp())),
            str(temp_k), str(temp_k - 1), str(precip_m), str(temp_k - 3), str(temp_k + 3),
        ]
        for h in range(1, hours + 1)
    ]


def run_daily(source, now):
    return asyncio.run(source.daily_snow([RESORT], "America/Denver", now))


@respx.mock
def test_source_queries_constant_init_on_clustered_column_and_lapses_from_cell_height():
    run = datetime(2026, 12, 8, 6, tzinfo=UTC)
    query = respx.post(QUERY_URL).respond(json=bq_page(bq_rows(run)))
    elev = respx.get(ELEVATION).respond(json={"elevation": [2900.0] * 25})

    async def go():
        async with httpx.AsyncClient() as client:
            source = weathernext.Source(client, CFG, FakeCreds())
            first = await source.daily_snow([RESORT], "America/Denver", datetime(2026, 12, 8, 16, tzinfo=UTC))
            again = await source.daily_snow([RESORT], "America/Denver", datetime(2026, 12, 8, 17, tzinfo=UTC))
            return first, again

    (days,), (again,) = asyncio.run(go())
    assert query.call_count == 1, "one query per model run"
    assert elev.call_count == 1
    body = json.loads(query.calls[0].request.content)
    assert "t.init_time = @init" in body["query"] and "ST_DWITHIN(t.geography" in body["query"]
    assert body["queryParameters"][0]["parameterValue"]["value"] == "2026-12-08T06:00:00+00:00"
    assert query.calls[0].request.headers["Authorization"] == "Bearer tok"
    lat = respx.calls[1].request.url.params["latitude"].split(",")
    assert len(lat) == 25
    # Run hours 07 UTC Dec 8 .. 06 UTC Dec 10: only Dec 8 (Denver) is whole. 24 h x 1 mm x 12:1 = 28.8 cm.
    assert days == {"2026-12-08": pytest.approx(11.3, abs=0.1)}
    assert again == days


@respx.mock
def test_source_falls_back_to_previous_run_when_latest_is_late():
    late, previous = datetime(2026, 12, 8, 6, tzinfo=UTC), datetime(2026, 12, 8, 0, tzinfo=UTC)

    def answer(request):
        init = json.loads(request.content)["queryParameters"][0]["parameterValue"]["value"]
        return httpx.Response(200, json=bq_page(bq_rows(previous) if init.startswith("2026-12-08T00") else []))

    query = respx.post(QUERY_URL).mock(side_effect=answer)
    respx.get(ELEVATION).respond(json={"elevation": [3300.0] * 25})

    async def go():
        async with httpx.AsyncClient() as client:
            return await weathernext.Source(client, CFG, FakeCreds()).daily_snow(
                [RESORT], "America/Denver", datetime(2026, 12, 8, 15, tzinfo=UTC)
            )

    asyncio.run(go())
    inits = [json.loads(c.request.content)["queryParameters"][0]["parameterValue"]["value"] for c in query.calls]
    assert inits == [late.isoformat(), previous.isoformat()]


@respx.mock
def test_source_follows_pages_and_incomplete_jobs():
    run = datetime(2026, 12, 8, 6, tzinfo=UTC)
    rows = bq_rows(run)
    respx.post(QUERY_URL).respond(json={"jobReference": {"jobId": "j1", "location": "US"}, "jobComplete": False})
    pages = respx.get(f"{QUERY_URL}/j1").mock(
        side_effect=[
            httpx.Response(200, json=bq_page(rows[:20], pageToken="p2")),
            httpx.Response(200, json=bq_page(rows[20:])),
        ]
    )
    respx.get(ELEVATION).respond(json={"elevation": [2900.0] * 25})

    async def go():
        async with httpx.AsyncClient() as client:
            source = weathernext.Source(client, CFG, FakeCreds())
            return await source._fetch_run(run, [(39.9, -105.8)])

    weathernext_sleep = weathernext.asyncio.sleep
    weathernext.asyncio.sleep = lambda s: weathernext_sleep(0)
    try:
        hours = asyncio.run(go())
    finally:
        weathernext.asyncio.sleep = weathernext_sleep
    assert len(hours[(39.9, -105.8)]) == 48
    assert pages.calls[1].request.url.params["pageToken"] == "p2"


class StubSource:
    def __init__(self, result):
        self.result = result

    async def daily_snow(self, resorts, timezone, now):
        if isinstance(self.result, Exception):
            raise self.result
        return [self.result for _ in resorts]


DAYS = ["2026-11-29", "2026-11-30"]


def open_meteo_routes():
    daily = {"time": DAYS}
    for model in snow.MODELS.values():
        daily[f"snowfall_sum_{model}"] = [2.54, 0]
    respx.get(snow.FORECAST).respond(json={"daily": daily})
    respx.get(snow.ENSEMBLE).respond(json={"hourly": {"time": []}})


def run_report(source):
    async def go():
        async with httpx.AsyncClient() as client:
            return await snow.report(client, [RESORT], "America/Denver", date(2026, 11, 29), 7, source)

    return asyncio.run(go())


@respx.mock
def test_report_adds_weathernext_as_fifth_model():
    open_meteo_routes()
    body = run_report(StubSource({"2026-11-29": 6.0}))
    assert body["models"] == ["ecmwf", "gfs", "gem", "icon", "wnext"]
    first, second = body["resorts"][0]["days"]
    assert first["models"]["wnext"] == 6.0
    assert (first["median"], first["high"]) == (1.0, 6.0)
    assert second["models"]["wnext"] is None and second["median"] == 0.0


@respx.mock
def test_report_survives_weathernext_failure():
    open_meteo_routes()
    body = run_report(StubSource(RuntimeError("bigquery down")))
    assert body["models"][-1] == "wnext"
    assert body["resorts"][0]["days"][0]["models"]["wnext"] is None
    assert body["resorts"][0]["days"][0]["median"] == 1.0


def test_parse_key_accepts_json_or_base64():
    import base64

    key = {"type": "service_account", "private_key": "-----BEGIN\nabc\n-----END\n"}
    text = json.dumps(key)
    assert weathernext.parse_key(text) == key
    assert weathernext.parse_key(base64.b64encode(text.encode()).decode()) == key
