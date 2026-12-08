# framestar

A WeatherStar 4000 style kiosk for a hacked Android photo frame. It cycles through these slides:

- **calendar**: the next N days of chosen iCal feeds, with its own title, scrolling if it overflows
- **ws4kp**: a [WeatherStar 4000+](https://github.com/netbymatt/ws4kp) run for a location, labelled with the city
- **tempest**: current conditions and a 5-day forecast from a WeatherFlow Tempest station
- **photos**: a random handful from an Immich share link, composed on the server over a blurred fill
- **radar**: an animated hour of NEXRAD composite radar, rendered on the server into a single JPEG per frame,
  optionally followed by `future_hours` of HRRR forecast reflectivity (labelled FCST)
- **cams**: still frames from webcams (direct images, YouTube live, camstreamer embeds)
- **mountain**: NRCS SNOTEL temperature, snow depth and new snow for a list of sites
- **snow**: next-week snowfall per resort from Open-Meteo (ECMWF, GFS, GEM, ICON median plus ECMWF ensemble odds),
  optionally with Google DeepMind's WeatherNext 3 as a fifth model

From `quiet_hours` start to end the screen goes dark; otherwise Android's auto-brightness handles dimming,
with the curve raised during device setup (`screen_auto_brightness_adj` below).
The kiosk sets an alarm for the end of quiet hours, so the frame wakes even after Android has suspended.

A crawl along the bottom shows the Tempest reading and upcoming events.

```
frame (Android WebView) ──http──▶ framestar :8000 ──▶ Google iCal, Tempest, Immich, IEM radar, Esri basemap
                         └─http──▶ ws4kp     :8080 ──▶ api.weather.gov and friends (proxied + cached)
```

Everything the frame loads is plain HTTP on the LAN. The PF1007L has no ISRG Root X1 certificate, so
any Let's Encrypt site fails in its WebView. The server makes all the HTTPS calls instead.

## Run it

```sh
cp config.example.yaml config.yaml   # fill in calendars, tempest token, immich link
docker compose up -d --build
open http://localhost:8000/
```

`FRAMESTAR_PORT` and `WS4KP_PORT` change the host ports. If you change the ws4kp port, change
`ws4kp_url` in `config.yaml` to match.

Debug params: `?start=3` starts at slide 3, and `?hold` stays on the first slide shown.

### Getting the secrets

| Thing | Where |
| --- | --- |
| Google Calendar | Calendar settings → *Integrate calendar* → **Secret address in iCal format**. You don't need to make the calendar public. |
| Tempest | <https://tempestwx.com/settings/tokens> → create a token. The station ID is in your station's URL. |
| Immich | Album → Share → *Create link*. Paste the whole `/share/<key>` or `/s/<slug>` URL, plus `password:` if the link has one. |
| WeatherNext | See below. |

### WeatherNext on the snow slide

WeatherNext 3 is an experimental 64-member ensemble from Google DeepMind: 0.1°, hourly, 15 days, new 15-day
runs at 00/06/12/18 UTC that reach BigQuery about 8 h later. Access needs an approved
[data request](https://developers.google.com/weathernext/guides/access-forecast) for your Google account.
Real-time data is under the GDM Real-Time Weather Forecasting Experimental Data Terms of Use.

Setup used for production (personal account, project `framestar-wx`):

1. Subscribe a project to the listing (Analytics Hub exchange `weathernext_19397e1bcb7`, listing
   `weathernext_3_1a067c1e929` in `gcp-public-data-weathernext`, location `us`). That links the dataset
   `framestar-wx.weathernext_3`.
2. A service account in that project with `roles/bigquery.jobUser` and `roles/bigquery.dataViewer` can query
   the linked tables; it doesn't need its own allowlisting. Mount its key and set `weathernext.credentials`.

There is no snowfall field. `framestar/weathernext.py` turns the ensemble-mean 2 m temperature, dewpoint and
hourly precipitation into snow: temperature lapsed at 6.5 K/km from the grid cell's mean terrain height to the
resort's `elevation_m`, rain/snow split by the Jennings et al. (2018) temperature + humidity logistic model, and
a fixed `snow_ratio` (default 12:1, the US climatology). Days the run only partly covers are left blank.

One query reads all resorts for a run, about 25 MB, so hourly refreshes sit far inside BigQuery's free terabyte.
Filter on the clustered `geography` column and a constant `init_time`: a subquery for the init time, or a
filter on `geography_polygon`, makes BigQuery scan hundreds of GB. If BigQuery fails, the slide drops back to
the four Open-Meteo models.

### Dashboard widgets

Small pages for a dashboard's iframe tiles (the homelab's gethomepage), transparent and sized to their frame:

| Page | Shows |
| --- | --- |
| `/widget/radar.html?map=front_range&future=6` | The last hour of radar from `radar_maps`, then 6 h of HRRR forecast, looped |
| `/widget/forecast.html?model=gfs` | 7-day high, low and precipitation from GFS (Open-Meteo) |
| `/widget/forecast.html?model=wnext` | The same from WeatherNext, with the ensemble's 10–90% temperature range |

`&location=<key>` picks a `locations` entry (default: the first) and `&days=` the length. The data is
`/api/forecast/{gfs,wnext}`. A page served over HTTPS can only frame these over HTTPS.

## The frame (Aimor = Allwinner PF1007L)

Background is in Wes Bos's [PF1007L notes](https://github.com/wesbos/photo-frame-dashboard/blob/main/docs/pf1007l-start-here.md).
The AiMOR home app [runs root shell commands sent by its vendor server](https://github.com/wesbos/photo-frame-dashboard/blob/main/docs/aimor-remote-root-shell.md),
so it gets disabled, not merely replaced. This unit (firmware `...PF1007L-321-OS-AIMOR.0.20260410`)
ships with root ADB over USB, so no boot patching is needed.

```sh
adb shell pm disable com.efercro.os.aimor     # vendor launcher + remote root shell
adb shell pm disable com.yhk.qeota            # vendor OTA updater
adb shell pm disable com.DeviceTest           # system-uid app that can re-enable any package
device/webview-swap.sh device/downloads/webview.apk   # stock WebView 44 -> 106 (--rollback undoes)
JAVA_HOME=<jdk17> FRAMESTAR_URL=http://10.0.0.117:8000/ kiosk/build.sh
adb install -r kiosk/build/framestar-kiosk.apk
adb shell pm grant icu.snafu.framestar android.permission.WRITE_SECURE_SETTINGS   # lets it force NTP
```

WebView 106 is the LineageOS prebuilt pinned by SHA-256 in `device/webview-swap.sh`:
`https://raw.githubusercontent.com/LineageOS/android_external_chromium-webview_prebuilt_arm/4b0ae494a7dd/webview.apk`.
Android 6 does not extract a system app's native libraries, so the script installs them beside the APK.

`kiosk/` is a home-screen WebView app, so it starts on boot. It persists the last URL it was sent:

```sh
adb shell am start -a android.intent.action.VIEW -d http://10.0.0.117:8000/ -n icu.snafu.framestar/.KioskActivity
```

Holding three fingers still for three seconds opens Android Settings. `--ez debug true` on that
`am start` enables WebView remote debugging until the next launch. During quiet hours the kiosk
drops its keep-awake flag so Android's screen timeout turns the panel off; the frame ships with
that timeout set to never, so set one: `adb shell settings put system screen_off_timeout 60000`.
The stock auto-brightness curve puts a dark room at 11/255, which reads as blank on this panel; lift it to
about 87/255 with `adb shell settings put system screen_auto_brightness_adj 1.0`. `kiosk/build.sh` needs build-tools 34,
platform 34 and a JDK 17 `javac`: build-tools 34's `d8` crashes on JDK 21 class files.

For testing against a desktop over USB, `adb reverse tcp:8000 tcp:8000 && adb reverse tcp:8080 tcp:8080`
and point the kiosk at `http://127.0.0.1:8000/`.

framestar formats its own times in the configured `timezone`, but ws4kp uses the device clock:
`adb shell setprop persist.sys.timezone America/Denver`.

The front end is plain ES2020 and CSS with no build step. It avoids what WebView 106 lacks:
`:has()`, CSS nesting, `color-mix()`, `oklch()` and 4/8-digit hex colours.

## The frame (Skylight Calendar, Rockchip D156)

This unit is a Rockchip RK356x (`ro.product.model=D156`) on Android 12, skylightOS build `20250311`. It is a
`user` build (`ro.debuggable=0`), so `adb root` does not work, but nothing here needs root. Little of the
PF1007L section above applies: no WebView swap (it ships WebView 95), and the SSID map doesn't work.

ADB is off out of the box and USB comes up as MTP only. Turn it on from the frame with a USB keyboard on the
OTG port: Win+N for the shade, Settings, tap *Build number* 7 times, then *Developer options*. Wireless
debugging needs a one-time `adb pair <ip>:<port> <code>` and turns itself off whenever Wi-Fi drops; USB
debugging is the more reliable way in.

```sh
ADB_SERIAL=<name from adb devices> FRAMESTAR_URL=http://192.168.1.6:8070/ device/skylight-setup.sh --dry-run
ADB_SERIAL=... FRAMESTAR_URL=... device/skylight-setup.sh      # snapshot, disable Skylight, install kiosk
ADB_SERIAL=... device/skylight-setup.sh --restore              # put Skylight back
```

The script disables `com.skylight` and `skylight.watchdog` (leaving `skylight.keyboard`), installs the
kiosk as home, sets the timezone (it ships on GMT) and a 1-minute screen timeout (it ships on "never",
which would leave the panel lit through quiet hours), and sends the server URL as a VIEW intent.

- The kiosk's SSID map is dead here: Android 8.1+ hides the SSID from apps without location permission,
  so it reads `<unknown ssid>` and uses the last VIEW URL.
- The quiet-hours wake alarm works on Android 12: tested, the panel came back on and the kiosk refocused.

## Deployment

Production runs on `aquabats` (ports 8000/8080), on the same LAN as the frame, as the `framestar`
stack in the playbooks repo. Every push to `main` publishes `ghcr.io/derekparks/framestar`; the stack
pulls it and holds a `config.yaml` whose secrets are `${VAR}` references. framestar expands `${VAR}`
in any config string from its environment, and refuses to start if one is unset.

The kiosk picks its server by Wi-Fi network name, checked at launch and on every network change.
Build the map in with `FRAMESTAR_SSID_URLS="BoomerSooner=http://192.168.1.6:8070/;irish=http://10.0.0.117:8000/"`
or replace it on the device without a rebuild:

```sh
adb shell am start -n icu.snafu.framestar/.KioskActivity --es ssid_urls 'irish=http://10.0.0.117:8000/'
```

On an unmapped network it keeps its fallback URL (`FRAMESTAR_URL`, or the last VIEW intent).
To repoint it by hand from anywhere through the jump host:

```sh
device/repoint-frame.sh                      # defaults: JUMP=aquabats SUBNET=10.0.0 URL=http://10.0.0.117:8000/
device/repoint-frame.sh --tunnel             # hold adb -s localhost:15555 open for any command
```

It scans the subnet for ADB, tunnels to each answer over SSH, confirms `ro.es_frame.product=PF1007L`,
and sends the URL. The frame's ADB takes one network connection at a time, so the script drops any
existing ones first.

## Gotchas

- ws4kp remembers enabled screens in localStorage. framestar pins every screen in each link
  (`WS4KP_DISPLAYS` in `app.py`), so turn screens off with `ws4kp_defaults` or a slide's `params`.
- A ws4kp city slot is about 2 minutes; the long-scrolling hourly screen alone would fill it.
- The kiosk renders in software: the frame's Mali-400 fails some WebView 106 GPU shaders.
- YAML reads an unquoted `22:00` as the number 1320, so quote clock times.
- Calendar text is stripped of emoji; Star4000 has none and the fallback blanked the slide.
- Never `stop adbd` from `adb shell` on the frame; use `adb tcpip 5555`. `adb shell setprop persist.adb.tcp.port 5555`
  keeps network ADB on across reboots (set Dec 2026). Its IP changes every boot because its Wi-Fi MAC
  changes too, so a DHCP reservation can't pin it. Network ADB has no key check (`ro.adb.secure=0`).
- The frame has no RTC battery and boots at 1970. Android tries NTP three times, a minute apart, then waits a
  day, so the kiosk toggles automatic time until the clock is set. That needs the `pm grant` above.

## Develop

```sh
uv sync
uv run pytest
FRAMESTAR_CONFIG=config.yaml uv run framestar --port 8000
```

Fonts and weather icons in `framestar/static/` come from ws4kp (MIT, see `LICENSE-ws4kp`).
