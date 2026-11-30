import asyncio
from datetime import date

import httpx
import respx

from framestar.config import SnowResort
from framestar.snow import ENSEMBLE, FORECAST, report, summarize

RESORT = SnowResort(name="Winter Park", lat=39.8868, lon=-105.7625, elevation_m=3300)


def deterministic(days, **models_cm):
    daily = {"time": days}
    for short, model in {"ecmwf": "ecmwf_ifs025", "gfs": "gfs_seamless", "gem": "gem_seamless", "icon": "icon_seamless"}.items():
        if short in models_cm:
            daily[f"snowfall_sum_{model}"] = models_cm[short]
    return {"daily": daily}


def ensemble(hours, members_cm):
    """members_cm: one list of hourly cm per member; the first is the control run."""
    hourly = {"time": hours}
    for i, values in enumerate(members_cm):
        hourly["snowfall" if i == 0 else f"snowfall_member{i:02d}"] = values
    return {"hourly": hourly}


DAYS = ["2026-11-28", "2026-11-29", "2026-11-30"]


def test_converts_to_inches_and_takes_model_median_and_range():
    det = deterministic(DAYS, ecmwf=[0, 2.54, 25.4], gfs=[0, 5.08, 0], gem=[0, 7.62, 12.7], icon=[0, 0, 15.24])
    out = summarize(RESORT, det, {}, date(2026, 11, 29), 7)
    assert out["name"] == "Winter Park" and out["elevation_ft"] == 10827
    assert [d["date"] for d in out["days"]] == ["2026-11-29", "2026-11-30"], "days before today are dropped"
    first = out["days"][0]
    assert first["models"] == {"ecmwf": 1.0, "gfs": 2.0, "gem": 3.0, "icon": 0.0}
    assert (first["median"], first["low"], first["high"]) == (1.5, 0.0, 3.0)
    assert out["days"][1]["median"] == 5.5


def test_missing_model_is_skipped_not_counted_as_zero():
    det = deterministic(DAYS[1:], ecmwf=[7.62, None], gfs=[2.54, None])
    days = summarize(RESORT, det, {}, date(2026, 11, 29), 7)["days"]
    assert days[0]["models"]["gem"] is None
    assert days[0]["median"] == 2.0
    assert days[1]["median"] is None and days[1]["low"] is None


def test_days_limits_output():
    det = deterministic(DAYS, ecmwf=[1, 1, 1])
    assert len(summarize(RESORT, det, {}, date(2026, 11, 28), 2)["days"]) == 2


def test_ensemble_sums_members_by_local_day():
    # 10 members; day 2026-11-29 gets two hours each. Member k totals k inches (2.54k cm split over two hours).
    hours = ["2026-11-29T05:00", "2026-11-29T17:00", "2026-11-30T05:00"]
    members = [[1.27 * k, 1.27 * k, 0.0] for k in range(10)]
    det = deterministic(DAYS[1:], ecmwf=[0, 0])
    day = summarize(RESORT, det, ensemble(hours, members), date(2026, 11, 29), 7)["days"][0]
    assert day["ens_median"] == 4.5
    assert day["ens_p90"] == 8.0  # same index rule as fetch_pow.py: sorted[int(0.9 * (n - 1))]
    assert day["ens_prob_3in"] == 0.7
    assert day["ens_prob_6in"] == 0.4
    later = summarize(RESORT, det, ensemble(hours, members), date(2026, 11, 29), 7)["days"][1]
    assert later["ens_prob_3in"] == 0.0


def test_no_ensemble_day_leaves_odds_empty():
    det = deterministic(DAYS[1:], ecmwf=[1, 1])
    day = summarize(RESORT, det, ensemble(["2026-11-29T00:00"], [[0.0]]), date(2026, 11, 29), 7)["days"][1]
    assert day["ens_median"] is None and day["ens_prob_6in"] is None


@respx.mock
def test_report_requests_elevation_and_timezone_per_resort():
    det_route = respx.get(FORECAST).respond(json=deterministic(DAYS[1:], ecmwf=[2.54, 0]))
    ens_route = respx.get(ENSEMBLE).respond(json=ensemble(["2026-11-29T00:00"], [[2.54], [5.08]]))

    async def run():
        async with httpx.AsyncClient() as client:
            return await report(client, [RESORT], "America/Denver", date(2026, 11, 29), 7)

    body = asyncio.run(run())
    assert body["models"] == ["ecmwf", "gfs", "gem", "icon"]
    assert body["resorts"][0]["days"][0]["median"] == 1.0
    params = det_route.calls[0].request.url.params
    assert params["elevation"] == "3300" and params["timezone"] == "America/Denver"
    assert params["models"] == "ecmwf_ifs025,gfs_seamless,gem_seamless,icon_seamless"
    assert ens_route.calls[0].request.url.params["forecast_days"] == "15"
