"""Daily snowfall estimated from Google DeepMind's WeatherNext 3 ensemble mean, read from BigQuery.

WeatherNext has no snowfall field, so each forecast hour becomes snow like this:

1. The 2 m temperature is lapsed from the grid cell's mean terrain height to the resort's elevation
   at the standard-atmosphere 6.5 K/km, holding relative humidity fixed. WeatherNext's 0.1° temperature
   matches ECMWF's at the cell's mean height, not at the summit.
2. The share of precipitation falling as snow is the bivariate logistic model of Jennings et al. (2018,
   Nat. Commun. 9:1148), fit to 17.8 million Northern Hemisphere observations, as given in
   Jennings & Molotch (2019, HESS 23:3765) Eq. 1: p = 1 / (1 + exp(-10.04 + 1.41 T + 0.09 RH)),
   T in °C and RH in %.
3. Liquid becomes snow at a fixed snow-to-liquid ratio, by default the US climatological 12:1
   (Baxter et al. 2005). The better ratio schemes (Kuchera, Cobb-Waldstreicher) need temperatures
   aloft, which the BigQuery tables don't carry.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import statistics
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo

import httpx

from framestar.config import SnowResort, WeatherNext

log = logging.getLogger(__name__)

BIGQUERY = "https://bigquery.googleapis.com/bigquery/v2/projects/{project}/queries"
ELEVATION = "https://api.open-meteo.com/v1/elevation"
SCOPE = "https://www.googleapis.com/auth/bigquery.readonly"
CELL_DEG = 0.1
LAPSE_K_PER_M = 0.0065
CM_PER_IN = 2.54
# 6-hourly runs reach BigQuery about 8 h 10 min after their init time; hourly runs only go 48 h out.
PUBLISH_DELAY = timedelta(hours=8, minutes=30)
RUN_HOURS = 6


@dataclass(frozen=True)
class Hour:
    time: datetime
    temp_c: float
    dewpoint_c: float
    precip_mm: float
    temp_p10_c: float | None = None
    temp_p90_c: float | None = None


def cell_center(lat: float, lon: float) -> tuple[float, float]:
    """The 0.1° WeatherNext cell centre holding a point: centres sit on whole tenths."""
    return round(lat, 1), round(lon, 1)


def latest_run(now: datetime) -> datetime:
    """The newest 15-day (6-hourly) run that should be in BigQuery by `now`."""
    ready = now.astimezone(UTC) - PUBLISH_DELAY
    return ready.replace(hour=ready.hour - ready.hour % RUN_HOURS, minute=0, second=0, microsecond=0)


def relative_humidity(temp_c: float, dewpoint_c: float) -> float:
    """RH in % from the Magnus formula over water (Alduchov & Eskridge 1996 coefficients)."""

    def es(t: float) -> float:
        return math.exp(17.625 * t / (243.04 + t))

    return min(100.0, 100.0 * es(dewpoint_c) / es(temp_c))


def snow_probability(temp_c: float, rh: float) -> float:
    """Jennings et al. (2018) bivariate logistic probability that precipitation falls as snow."""
    z = -10.04 + 1.41 * temp_c + 0.09 * rh
    return 1.0 / (1.0 + math.exp(min(z, 700.0)))


def hourly_snow_cm(hour: Hour, lapse_m: float, snow_ratio: float) -> float:
    """Snow from one forecast hour, with the temperature moved `lapse_m` metres up (negative for down)."""
    if hour.precip_mm <= 0:
        return 0.0
    rh = relative_humidity(hour.temp_c, hour.dewpoint_c)
    temp = hour.temp_c - LAPSE_K_PER_M * lapse_m
    return hour.precip_mm * snow_probability(temp, rh) * snow_ratio / 10.0


def daily_inches(hours: list[Hour], lapse_m: float, snow_ratio: float, tz: ZoneInfo) -> dict[str, float]:
    """Hourly snow summed into local calendar days. An hour's accumulation ends at its time stamp."""
    days: dict[str, float] = defaultdict(float)
    for hour in hours:
        local_day = (hour.time - timedelta(minutes=1)).astimezone(tz).date().isoformat()
        days[local_day] += hourly_snow_cm(hour, lapse_m, snow_ratio)
    return {d: round(cm / CM_PER_IN, 1) for d, cm in days.items()}


def complete_days(days: dict[str, float], hours: list[Hour], tz: ZoneInfo) -> dict[str, float]:
    """Only local days the run covers end to end: a run starts partway through one and stops partway through another."""
    if not hours:
        return {}
    first = min(h.time for h in hours) - timedelta(hours=1)
    last = max(h.time for h in hours)

    def covered(day: str) -> bool:
        start = datetime.combine(date.fromisoformat(day), datetime.min.time(), tz)
        end = datetime.combine(date.fromisoformat(day) + timedelta(days=1), datetime.min.time(), tz)
        return first <= start and end <= last

    return {d: v for d, v in days.items() if covered(d)}


class Credentials(Protocol):
    token: str | None
    valid: bool

    def refresh(self, request: object) -> None: ...


def parse_key(text: str) -> dict:
    """A service-account key given inline: JSON, or base64 of it (survives a one-line .env value)."""
    text = text.strip()
    if not text.startswith("{"):
        text = base64.b64decode(text).decode()
    return json.loads(text)


def load_credentials(cfg: WeatherNext) -> Credentials:
    """The inline key, else the key file, else Application Default Credentials."""
    import google.auth
    from google.oauth2 import service_account

    if cfg.credentials_json:
        return service_account.Credentials.from_service_account_info(parse_key(cfg.credentials_json), scopes=[SCOPE])
    if cfg.credentials:
        return service_account.Credentials.from_service_account_file(cfg.credentials, scopes=[SCOPE])
    creds, _ = google.auth.default(scopes=[SCOPE])
    return creds


def c_to_f(c: float) -> float:
    return c * 9 / 5 + 32


def daily_forecast(hours: list[Hour], lapse_m: float, snow_ratio: float, tz: ZoneInfo) -> list[dict]:
    """Local days the run covers whole: high and low of the ensemble mean, the p90 high and p10 low,
    precipitation and estimated snow. Temperatures in °F, depths in inches."""
    by_day: dict[str, list[Hour]] = defaultdict(list)
    for hour in hours:
        by_day[(hour.time - timedelta(minutes=1)).astimezone(tz).date().isoformat()].append(hour)
    whole = complete_days({d: 0.0 for d in by_day}, hours, tz)
    shift = LAPSE_K_PER_M * lapse_m
    out = []
    for day in sorted(whole):
        day_hours = by_day[day]
        temps = [h.temp_c - shift for h in day_hours]
        p90 = [h.temp_p90_c - shift for h in day_hours if h.temp_p90_c is not None]
        p10 = [h.temp_p10_c - shift for h in day_hours if h.temp_p10_c is not None]
        out.append(
            {
                "date": day,
                "high_f": round(c_to_f(max(temps))),
                "low_f": round(c_to_f(min(temps))),
                "high_p90_f": round(c_to_f(max(p90))) if p90 else None,
                "low_p10_f": round(c_to_f(min(p10))) if p10 else None,
                "precip_in": round(sum(h.precip_mm for h in day_hours) / 25.4, 2),
                "snow_in": round(sum(hourly_snow_cm(h, lapse_m, snow_ratio) for h in day_hours) / CM_PER_IN, 1),
            }
        )
    return out


class Source:
    """Reads WeatherNext 3 hourly statistics for a set of grid cells, once per model run."""

    def __init__(self, client: httpx.AsyncClient, cfg: WeatherNext, credentials: Credentials | None = None):
        self._client = client
        self._cfg = cfg
        self._creds = credentials
        self._lock = asyncio.Lock()
        self._run: datetime | None = None
        self._hours: dict[tuple[float, float], list[Hour]] = {}
        self._elevations: dict[tuple[float, float], float] = {}
        self._points: dict[tuple[float, float], float] = {}

    async def _token(self) -> str:
        if self._creds is None:
            self._creds = await asyncio.to_thread(load_credentials, self._cfg)
        if not self._creds.valid:
            from google.auth.transport.requests import Request

            await asyncio.to_thread(self._creds.refresh, Request())
        assert self._creds.token
        return self._creds.token

    async def _query(self, sql: str, params: list[dict]) -> list[list[str | None]]:
        url = BIGQUERY.format(project=self._cfg.project)
        headers = {"Authorization": f"Bearer {await self._token()}"}
        body = {
            "query": sql,
            "useLegacySql": False,
            "parameterMode": "NAMED",
            "queryParameters": params,
            "location": "US",
            "timeoutMs": 60000,
        }
        response = await self._client.post(url, json=body, headers=headers, timeout=90)
        response.raise_for_status()
        page = response.json()
        job = page["jobReference"]
        rows = []
        while True:
            if not page.get("jobComplete", False):
                await asyncio.sleep(1)
            else:
                rows += [[cell["v"] for cell in row["f"]] for row in page.get("rows", [])]
                if not page.get("pageToken"):
                    return rows
            params_ = {"location": job["location"], "timeoutMs": 60000}
            if page.get("pageToken"):
                params_["pageToken"] = page["pageToken"]
            response = await self._client.get(f"{url}/{job['jobId']}", params=params_, headers=headers, timeout=90)
            response.raise_for_status()
            page = response.json()

    async def _fetch_run(self, run: datetime, cells: list[tuple[float, float]]) -> dict[tuple[float, float], list[Hour]]:
        # init_time must be a constant for BigQuery to prune partitions, and the filter must be on the
        # clustered `geography` column: either mistake turns a 25 MB read into hundreds of GB.
        near = " OR ".join(
            f"ST_DWITHIN(t.geography, ST_GEOGPOINT(@lon{i}, @lat{i}), 1000)" for i in range(len(cells))
        )
        sql = f"""
            SELECT ST_Y(t.geography), ST_X(t.geography), UNIX_SECONDS(f.time),
                   f.temperature_2m_mean, f.dewpoint_temperature_2m_mean, f.total_precipitation_1hr_mean,
                   f.temperature_2m_p10, f.temperature_2m_p90
            FROM `{self._cfg.project}.{self._cfg.table}` AS t, t.forecast AS f
            WHERE t.init_time = @init AND ({near})
        """
        params = [{"name": "init", "parameterType": {"type": "TIMESTAMP"}, "parameterValue": {"value": run.isoformat()}}]
        for i, (lat, lon) in enumerate(cells):
            params += [
                {"name": f"lat{i}", "parameterType": {"type": "FLOAT64"}, "parameterValue": {"value": str(lat)}},
                {"name": f"lon{i}", "parameterType": {"type": "FLOAT64"}, "parameterValue": {"value": str(lon)}},
            ]
        by_cell: dict[tuple[float, float], list[Hour]] = defaultdict(list)
        for lat, lon, ts, temp, dew, precip, p10, p90 in await self._query(sql, params):
            if None in (lat, lon, ts, temp, dew, precip):
                continue
            by_cell[cell_center(float(lat), float(lon))].append(
                Hour(
                    time=datetime.fromtimestamp(int(ts), UTC),
                    temp_c=float(temp) - 273.15,
                    dewpoint_c=float(dew) - 273.15,
                    precip_mm=max(0.0, float(precip) * 1000.0),
                    temp_p10_c=None if p10 is None else float(p10) - 273.15,
                    temp_p90_c=None if p90 is None else float(p90) - 273.15,
                )
            )
        return {cell: sorted(hours, key=lambda h: h.time) for cell, hours in by_cell.items()}

    async def _elevations_of(self, points: list[tuple[float, float]]) -> list[float]:
        """Terrain heights from Open-Meteo's 90 m Copernicus DEM (up to 100 points a call)."""
        response = await self._client.get(
            ELEVATION,
            params={
                "latitude": ",".join(f"{p[0]:.4f}" for p in points),
                "longitude": ",".join(f"{p[1]:.4f}" for p in points),
            },
        )
        response.raise_for_status()
        return [float(e) for e in response.json()["elevation"]]

    async def _cell_elevation(self, cell: tuple[float, float]) -> float:
        """Mean terrain height of a cell from a 5x5 sample of the DEM."""
        if cell not in self._elevations:
            lat0, lon0 = cell
            offsets = [CELL_DEG * ((i + 0.5) / 5 - 0.5) for i in range(5)]
            heights = await self._elevations_of([(lat0 + a, lon0 + b) for a in offsets for b in offsets])
            self._elevations[cell] = statistics.fmean(heights)
        return self._elevations[cell]

    async def _point_elevation(self, lat: float, lon: float) -> float:
        key = (lat, lon)
        if key not in self._points:
            (self._points[key],) = await self._elevations_of([key])
        return self._points[key]

    async def _hours_for(self, cells: list[tuple[float, float]], now: datetime) -> dict[tuple[float, float], list[Hour]]:
        """Hours for each cell from the newest run, querying only cells this run hasn't read yet."""
        async with self._lock:
            run = latest_run(now)
            # A late run isn't there yet; the one before it is.
            for candidate in (run, run - timedelta(hours=RUN_HOURS)):
                if self._run == candidate:
                    missing = [c for c in cells if c not in self._hours]
                    if missing:
                        self._hours |= await self._fetch_run(candidate, missing)
                    return self._hours
                # A new run: read every cell asked for so far, so callers don't take turns evicting each other.
                wanted = sorted(set(cells) | set(self._hours))
                hours = await self._fetch_run(candidate, wanted)
                if hours:
                    self._run, self._hours = candidate, hours
                    log.info("WeatherNext run %s: %d cells", candidate.isoformat(), len(hours))
                    return hours
            raise LookupError(f"no WeatherNext run at {run.isoformat()} or the one before")

    async def daily_snow(
        self, resorts: list[SnowResort], timezone: str, now: datetime
    ) -> list[dict[str, float]]:
        """For each resort, local date to estimated snowfall in inches."""
        tz = ZoneInfo(timezone)
        cells = [cell_center(r.lat, r.lon) for r in resorts]
        hours = await self._hours_for(sorted(set(cells)), now)
        elevations = await asyncio.gather(*(self._cell_elevation(c) for c in cells))
        out = []
        for resort, cell, cell_elev in zip(resorts, cells, elevations, strict=True):
            cell_hours = hours.get(cell, [])
            days = daily_inches(cell_hours, resort.elevation_m - cell_elev, self._cfg.snow_ratio, tz)
            out.append(complete_days(days, cell_hours, tz))
        return out

    async def forecast(self, lat: float, lon: float, timezone: str, now: datetime) -> dict:
        """Daily forecast for a point, adjusted from the cell's mean terrain height to the point's."""
        tz = ZoneInfo(timezone)
        cell = cell_center(lat, lon)
        hours = (await self._hours_for([cell], now)).get(cell, [])
        cell_elev, point_elev = await asyncio.gather(self._cell_elevation(cell), self._point_elevation(lat, lon))
        assert self._run is not None
        return {
            "run": self._run.isoformat(),
            "days": daily_forecast(hours, point_elev - cell_elev, self._cfg.snow_ratio, tz),
        }
