"""Daily snowfall forecasts per resort from Open-Meteo: four deterministic models plus the ECMWF ensemble.

Mirrors fetch_pow.py behind the snow dashboard, so the frame and the dashboard agree. WeatherNext, when
configured, joins the deterministic models as a fifth (see weathernext.py).
"""

from __future__ import annotations

import asyncio
import logging
import statistics
from datetime import date, datetime

import httpx

from framestar.config import SnowResort
from framestar.weathernext import Source as WeatherNextSource

log = logging.getLogger(__name__)

FORECAST = "https://api.open-meteo.com/v1/forecast"
ENSEMBLE = "https://ensemble-api.open-meteo.com/v1/ensemble"
MODELS = {"ecmwf": "ecmwf_ifs025", "gfs": "gfs_seamless", "gem": "gem_seamless", "icon": "icon_seamless"}
ENSEMBLE_MODEL = "ecmwf_ifs025"
CM_PER_IN = 2.54
FT_PER_M = 3.28084
WEATHERNEXT = "wnext"
MAX_DAYS = 15  # the ensemble API stops at 15 days


def _inches(cm: float | None) -> float | None:
    return None if cm is None else round(cm / CM_PER_IN, 1)


def _ensemble_days(hourly: dict) -> dict[str, list[float]]:
    """Each member's snowfall summed to local calendar days, in inches."""
    members = [k for k in hourly if k.startswith("snowfall")]
    days: dict[str, list[float]] = {}
    for i, stamp in enumerate(hourly.get("time", [])):
        totals = days.setdefault(stamp[:10], [0.0] * len(members))
        for j, key in enumerate(members):
            totals[j] += hourly[key][i] or 0.0
    return {d: [cm / CM_PER_IN for cm in totals] for d, totals in days.items()}


def summarize(
    resort: SnowResort,
    deterministic: dict,
    ensemble: dict,
    today: date,
    days: int,
    extra: dict[str, dict[str, float]] | None = None,
) -> dict:
    """One resort's next `days` days: each model, their median and range, and ensemble odds.

    `extra` adds models from elsewhere: short name to {local date: inches}. A date it lacks counts as missing.
    """
    daily = deterministic.get("daily", {})
    ens = _ensemble_days(ensemble.get("hourly", {}))
    out = []
    for i, day in enumerate(daily.get("time", [])):
        if day < today.isoformat():
            continue
        if len(out) == days:
            break
        models = {short: _inches((daily.get(f"snowfall_sum_{m}") or [None] * (i + 1))[i]) for short, m in MODELS.items()}
        models |= {short: by_day.get(day) for short, by_day in (extra or {}).items()}
        values = [v for v in models.values() if v is not None]
        entry = {
            "date": day,
            "models": models,
            "median": round(statistics.median(values), 1) if values else None,
            "low": min(values) if values else None,
            "high": max(values) if values else None,
            "ens_median": None,
            "ens_p90": None,
            "ens_prob_3in": None,
            "ens_prob_6in": None,
        }
        members = sorted(ens.get(day, []))
        if members:
            entry |= {
                "ens_median": round(statistics.median(members), 1),
                "ens_p90": round(members[int(0.9 * (len(members) - 1))], 1),
                "ens_prob_3in": round(sum(v >= 3 for v in members) / len(members), 2),
                "ens_prob_6in": round(sum(v >= 6 for v in members) / len(members), 2),
            }
        out.append(entry)
    return {"name": resort.name, "elevation_ft": round(resort.elevation_m * FT_PER_M), "days": out}


async def _fetch(client: httpx.AsyncClient, resort: SnowResort, timezone: str) -> tuple[dict, dict]:
    base = {"latitude": resort.lat, "longitude": resort.lon, "elevation": resort.elevation_m, "timezone": timezone}
    det_req = client.get(
        FORECAST, params={**base, "daily": "snowfall_sum", "models": ",".join(MODELS.values()), "forecast_days": 16}
    )
    ens_req = client.get(
        ENSEMBLE, params={**base, "hourly": "snowfall", "models": ENSEMBLE_MODEL, "forecast_days": MAX_DAYS}
    )
    det, ens = await asyncio.gather(det_req, ens_req)
    det.raise_for_status()
    ens.raise_for_status()
    return det.json(), ens.json()


async def report(
    client: httpx.AsyncClient,
    resorts: list[SnowResort],
    timezone: str,
    today: date,
    days: int,
    weathernext: WeatherNextSource | None = None,
    now: datetime | None = None,
) -> dict:
    fetched = asyncio.gather(*(_fetch(client, r, timezone) for r in resorts))
    if weathernext is None:
        return {
            "models": list(MODELS),
            "resorts": [summarize(r, det, ens, today, days) for r, (det, ens) in zip(resorts, await fetched, strict=True)],
        }
    wn, open_meteo = await asyncio.gather(
        weathernext.daily_snow(resorts, timezone, now or datetime.now().astimezone()), fetched, return_exceptions=True
    )
    if isinstance(open_meteo, BaseException):
        raise open_meteo
    if isinstance(wn, BaseException):
        # The slide still works on Open-Meteo alone.
        log.warning("WeatherNext unavailable: %r", wn)
        wn = [{} for _ in resorts]
    return {
        "models": [*MODELS, WEATHERNEXT],
        "resorts": [
            summarize(r, det, ens, today, days, extra={WEATHERNEXT: by_day})
            for r, (det, ens), by_day in zip(resorts, open_meteo, wn, strict=True)
        ],
    }
