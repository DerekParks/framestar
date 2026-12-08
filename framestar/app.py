from __future__ import annotations

import asyncio
import itertools
import json
import os
import random
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated
from urllib.parse import urlencode

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles

from framestar import calendar, cams, forecast, radar, snotel, snow, tempest, weathernext
from framestar.cache import TtlCache
from framestar.config import Config, Ws4kpSlide, load_config
from framestar.imaging import fill_frame
from framestar.immich import Image, ImmichShare, Photo

STATIC_DIR = Path(__file__).parent / "static"
WS4KP_DISPLAYS = {
    "hazards": "true",
    "current-weather": "true",
    "latest-observations": "true",
    "hourly": "true",
    "hourly-graph": "true",
    "travel": "false",
    "regional-forecast": "true",
    "local-forecast": "true",
    "extended-forecast": "true",
    "almanac": "true",
    "spc-outlook": "true",
    "radar": "true",
}
USER_AGENT = "framestar/0.1 (personal photo frame; https://github.com/netbymatt/ws4kp fan)"


def ws4kp_src(config: Config, slide: Ws4kpSlide, host: str) -> str:
    location = config.locations[slide.location]
    params = {
        **WS4KP_DISPLAYS,
        **config.ws4kp_defaults,
        **slide.params,
        "latLonQuery": location.name,
        "latLon": json.dumps({"lat": location.lat, "lon": location.lon}, separators=(",", ":")),
    }
    return config.ws4kp_url.format(host=host) + "?" + urlencode(params)


def create_app(config: Config, client: httpx.AsyncClient | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        owned = client is None
        app.state.client = client or httpx.AsyncClient(timeout=20, headers={"User-Agent": USER_AGENT})
        app.state.radar = radar.RadarRenderer(app.state.client)
        app.state.immich = ImmichShare(app.state.client, config.immich) if config.immich else None
        app.state.weathernext = (
            weathernext.Source(app.state.client, config.weathernext) if config.weathernext else None
        )
        yield
        if owned:
            await app.state.client.aclose()

    app = FastAPI(title="framestar", lifespan=lifespan)
    agenda_cache: TtlCache[dict] = TtlCache(300)
    tempest_cache: TtlCache[dict] = TtlCache(120)
    photo_list_cache: TtlCache[list[Photo]] = TtlCache(900)
    photo_cache: TtlCache[Image] = TtlCache(3600, max_entries=24)
    radar_time_cache: TtlCache[datetime] = TtlCache(60)
    radar_frame_cache: TtlCache[bytes] = TtlCache(3 * 3600, max_entries=_radar_frame_capacity(config))
    future_time_cache: TtlCache[datetime] = TtlCache(300)
    cam_source_cache: TtlCache[str] = TtlCache(3600)
    snotel_cache: TtlCache[dict] = TtlCache(900)
    snow_cache: TtlCache[dict] = TtlCache(3600, max_stale=6 * 3600)
    forecast_cache: TtlCache[dict] = TtlCache(1800, max_stale=6 * 3600)
    cam_image_cache: TtlCache[bytes] = TtlCache(240, max_entries=max(1, len(config.cams)), max_stale=1800)
    cam_rotation = itertools.cycle(range(len(config.cams))) if config.cams else None

    @app.get("/api/config")
    async def get_config(request: Request) -> dict:
        slides = []
        for slide in config.slides:
            entry = slide.model_dump()
            if isinstance(slide, Ws4kpSlide):
                entry["src"] = ws4kp_src(config, slide, request.url.hostname or "localhost")
                entry["name"] = config.locations[slide.location].name
            slides.append(entry)
        return {
            "title": config.title,
            "timezone": config.timezone,
            "features": {
                "tempest": config.tempest is not None,
                "calendar": bool(config.calendars),
                "mountain": bool(config.snotel),
                "snow": bool(config.snow_resorts),
            },
            "quiet_hours": (
                {"start": config.quiet_hours.start.strftime("%H:%M"), "end": config.quiet_hours.end.strftime("%H:%M")}
                if config.quiet_hours
                else None
            ),
            "slides": slides,
        }

    @app.get("/api/calendar")
    async def get_calendar(names: Annotated[list[str] | None, Query()] = None) -> dict:
        feeds = [c for c in config.calendars if not names or c.name in names]
        if not feeds:
            raise HTTPException(404, "no matching calendars")
        return await agenda_cache.get(
            tuple(f.name for f in feeds),
            lambda: calendar.agenda(app.state.client, feeds, config.tz, config.calendar_days, datetime.now(UTC)),
        )

    @app.get("/api/tempest")
    async def get_tempest() -> dict:
        if config.tempest is None:
            raise HTTPException(404, "no tempest configured")
        return await tempest_cache.get("tempest", lambda: tempest.fetch(app.state.client, config.tempest))

    @app.get("/api/photos")
    async def get_photos(count: int = 5) -> dict:
        if app.state.immich is None:
            raise HTTPException(404, "no immich share configured")
        photos = await photo_list_cache.get("photos", app.state.immich.photos)
        chosen = random.sample(photos, min(count, len(photos))) if config.immich.shuffle else photos[:count]
        return {
            "photos": [
                {"url": f"/api/photos/{p.id}", "taken_at": p.taken_at, "city": p.city} for p in chosen
            ]
        }

    @app.get("/api/photos/{asset_id}")
    async def get_photo(asset_id: uuid.UUID) -> Response:
        if app.state.immich is None:
            raise HTTPException(404, "no immich share configured")
        key = str(asset_id)
        image = await photo_cache.get(key, lambda: app.state.immich.preview(key))
        return Response(image.content, media_type=image.media_type, headers={"Cache-Control": "max-age=86400"})

    @app.get("/api/radar/{map_key}")
    async def get_radar(map_key: str) -> dict:
        if map_key not in config.radar_maps:
            raise HTTPException(404, "unknown radar map")
        latest = await radar_time_cache.get("latest", app.state.radar.latest_time)
        return {
            "name": config.radar_maps[map_key].name,
            "frames": [
                {"time": t.isoformat(), "url": f"/api/radar/{map_key}/{t.strftime(radar.STAMP_FORMAT)}.jpg"}
                for t in radar.frame_times(latest)
            ],
        }

    @app.get("/api/radar/{map_key}/future")
    async def get_radar_future(map_key: str, hours: Annotated[int, Query(ge=1, le=18)] = 6) -> dict:
        """HRRR forecast frames, hourly. Each URL names its valid time, so a new run gets new URLs."""
        if map_key not in config.radar_maps:
            raise HTTPException(404, "unknown radar map")
        # A run reaches IEM an hour or two after it starts, so its first hours are already past: ask for
        # a few extra and keep the next `hours` that are still ahead.
        minutes = radar.future_minutes(hours + 3)
        times = await asyncio.gather(
            *(future_time_cache.get(m, lambda m=m: app.state.radar.future_valid_time(m)) for m in minutes)
        )
        now = datetime.now(UTC)
        ahead = [(m, t) for m, t in zip(minutes, times, strict=True) if t > now][:hours]
        return {
            "name": config.radar_maps[map_key].name,
            "frames": [
                {
                    "time": t.isoformat(),
                    "forecast": True,
                    "url": f"/api/radar/{map_key}/future/{m}/{t.strftime(radar.STAMP_FORMAT)}.jpg",
                }
                for m, t in ahead
            ],
        }

    @app.get("/api/radar/{map_key}/future/{minute}/{stamp}.jpg")
    async def get_radar_future_frame(map_key: str, minute: int, stamp: str) -> Response:
        radar_map = config.radar_maps.get(map_key)
        if radar_map is None:
            raise HTTPException(404, "unknown radar map")
        if minute not in radar.future_minutes(18):
            raise HTTPException(400, "forecast minute must be a whole hour up to 18 h")
        markers = [config.locations[k] for k in radar_map.markers]
        # The tile layer is always the latest run; the stamp only keys the cache, so a new run re-renders.
        jpeg = await radar_frame_cache.get(
            ("future", map_key, minute, stamp), lambda: app.state.radar.render_future(map_key, radar_map, markers, minute)
        )
        return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "max-age=3600"})

    @app.get("/api/radar/{map_key}/{stamp}.jpg")
    async def get_radar_frame(map_key: str, stamp: str) -> Response:
        radar_map = config.radar_maps.get(map_key)
        if radar_map is None:
            raise HTTPException(404, "unknown radar map")
        try:
            when = radar.parse_stamp(stamp)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        if not datetime.now(UTC) - radar.FRAME_STEP * 36 <= when <= datetime.now(UTC):
            raise HTTPException(400, "radar frame outside the last three hours")
        markers = [config.locations[k] for k in radar_map.markers]
        jpeg = await radar_frame_cache.get(
            (map_key, stamp), lambda: app.state.radar.render(map_key, radar_map, markers, when)
        )
        return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "max-age=10800"})

    @app.get("/api/mountain")
    async def get_mountain() -> dict:
        if not config.snotel:
            raise HTTPException(404, "no snotel sites configured")
        return await snotel_cache.get(
            "report", lambda: snotel.report(app.state.client, config.snotel, datetime.now(UTC))
        )

    @app.get("/api/snow")
    async def get_snow(days: Annotated[int, Query(ge=1, le=snow.MAX_DAYS)] = 7) -> dict:
        if not config.snow_resorts:
            raise HTTPException(404, "no snow resorts configured")
        today = datetime.now(config.tz).date()
        return await snow_cache.get(
            (days, today),
            lambda: snow.report(
                app.state.client, config.snow_resorts, config.timezone, today, days, app.state.weathernext
            ),
        )

    @app.get("/api/forecast/{model}")
    async def get_forecast(
        model: str, location: str | None = None, days: Annotated[int, Query(ge=1, le=10)] = 7
    ) -> dict:
        """Daily point forecast for the homepage widgets; location defaults to the first configured one."""
        if model not in forecast.MODELS:
            raise HTTPException(404, "unknown model")
        key = location or next(iter(config.locations), None)
        if key not in config.locations:
            raise HTTPException(404, "unknown location")
        if model == "wnext" and app.state.weathernext is None:
            raise HTTPException(404, "weathernext is not configured")
        place = config.locations[key]
        today = datetime.now(config.tz).date()

        async def load() -> dict:
            if model == "gfs":
                body = await forecast.gfs(app.state.client, place, config.timezone, today, days)
            else:
                body = await forecast.weathernext(
                    app.state.weathernext, place, config.timezone, today, days, datetime.now(UTC)
                )
            return body | {"location": place.name}

        return await forecast_cache.get((model, key, days, today), load)

    @app.get("/api/cams")
    async def get_cams(count: int = 2) -> dict:
        if cam_rotation is None:
            raise HTTPException(404, "no cams configured")
        picks = [next(cam_rotation) for _ in range(min(count, len(config.cams)))]
        return {"cams": [{"url": f"/api/cams/{i}.jpg", "name": config.cams[i].name} for i in picks]}

    @app.get("/api/cams/{index}.jpg")
    async def get_cam(index: int) -> Response:
        if not 0 <= index < len(config.cams):
            raise HTTPException(404, "unknown cam")
        cam = config.cams[index]

        async def resolve() -> str:
            return await cam_source_cache.get(cam.url, lambda: cams.snapshot_url(app.state.client, cam.url))

        async def load() -> bytes:
            try:
                raw = await cams.fetch_snapshot(app.state.client, await resolve())
            except (httpx.HTTPError, ValueError):
                cam_source_cache.drop(cam.url)
                raw = await cams.fetch_snapshot(app.state.client, await resolve())
            return await asyncio.to_thread(fill_frame, raw)

        jpeg = await cam_image_cache.get(index, load)
        return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    app.mount("/", RevalidatingStaticFiles(directory=STATIC_DIR, html=True), name="static")
    return app


class RevalidatingStaticFiles(StaticFiles):
    """Make browsers check the ETag on every load, so the frame can't run a stale app.js after a deploy."""

    def file_response(self, *args, **kwargs) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers.setdefault("Cache-Control", "no-cache")
        return response


def _radar_frame_capacity(config: Config) -> int:
    future = radar.FUTURE_MAX_MIN // radar.FUTURE_STEP_MIN
    return max(1, len(config.radar_maps)) * (radar.FRAME_COUNT + future) * 2


def app_from_env() -> FastAPI:
    return create_app(load_config(Path(os.environ.get("FRAMESTAR_CONFIG", "config.yaml"))))
