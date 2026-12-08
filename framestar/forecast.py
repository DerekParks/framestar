"""Daily point forecasts for the homepage widgets: GFS from Open-Meteo, WeatherNext from BigQuery.

Both return {"model", "name", "run", "days": [{date, high_f, low_f, high_p90_f, low_p10_f, precip_in, snow_in}]}.
GFS is a single run, so its p10/p90 are null.
"""

from __future__ import annotations

from datetime import date, datetime

import httpx

from framestar.config import Location
from framestar.weathernext import Source as WeatherNextSource

OPEN_METEO = "https://api.open-meteo.com/v1/forecast"
GFS = "gfs_seamless"
MODELS = {"gfs": "GFS", "wnext": "WeatherNext"}


async def gfs(client: httpx.AsyncClient, location: Location, timezone: str, today: date, days: int) -> dict:
    response = await client.get(
        OPEN_METEO,
        params={
            "latitude": location.lat,
            "longitude": location.lon,
            "timezone": timezone,
            "models": GFS,
            "daily": "temperature_2m_max,temperature_2m_min,precipitation_sum,snowfall_sum",
            "temperature_unit": "fahrenheit",
            "precipitation_unit": "inch",
            "forecast_days": days + 1,
        },
    )
    response.raise_for_status()
    daily = response.json().get("daily", {})

    def col(name: str) -> list:
        return daily.get(name) or [None] * len(daily.get("time", []))

    out = []
    for day, hi, lo, precip, snow in zip(
        daily.get("time", []),
        col("temperature_2m_max"),
        col("temperature_2m_min"),
        col("precipitation_sum"),
        col("snowfall_sum"),
        strict=True,
    ):
        if day < today.isoformat() or len(out) == days:
            continue
        out.append(
            {
                "date": day,
                "high_f": None if hi is None else round(hi),
                "low_f": None if lo is None else round(lo),
                "high_p90_f": None,
                "low_p10_f": None,
                "precip_in": precip,
                "snow_in": snow,
            }
        )
    return {"model": "gfs", "name": MODELS["gfs"], "run": None, "days": out}


async def weathernext(
    source: WeatherNextSource, location: Location, timezone: str, today: date, days: int, now: datetime
) -> dict:
    result = await source.forecast(location.lat, location.lon, timezone, now)
    upcoming = [d for d in result["days"] if d["date"] >= today.isoformat()][:days]
    return {"model": "wnext", "name": MODELS["wnext"], "run": result["run"], "days": upcoming}
