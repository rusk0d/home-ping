"""Settings: .env values and every constant the backend uses (#73)."""

import os
import re
from dotenv import load_dotenv

load_dotenv()

# Logging (#66): DEBUG also logs every MQTT message (topic, payload, presence line);
# INFO logs alerts, connects and state changes; WARNING/ERROR only problems.
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()

# -------------------------
# AUTH (HTTP Basic for the REST API)
# -------------------------
AUTH_USER = os.environ["DASH_USER"]
AUTH_PASS = os.environ["DASH_PASS"]

# -------------------------
# CONFIG
# -------------------------
# Files and broker
DB = "data.db"
BIND_HOST = os.environ.get("BIND_HOST", "127.0.0.1")   # API listen address (#59); nginx proxies to it
PORT = int(os.environ.get("PORT", "5000"))
FIREBASE_CRED = "firebase_service_account.json"
# PUSHES=off (#516): no Firebase at all, each push is only logged and counts as sent (cooldowns
# as usual, no retries). For a local demo or a PC without the key; opt-in, so a server that
# lost its key file still fails at start instead of silently not pushing.
PUSHES_OFF = os.environ.get("PUSHES", "on").strip().lower() == "off"
# HTTP timeout of a push (and of the token refresh before it), seconds (#449). firebase-admin's
# default is 120 s, and alerts send from the MQTT thread: one hanging request stopped all
# ingestion that long and the broker dropped the backend. Well under the 60 s MQTT keep-alive.
FIREBASE_TIMEOUT = 10
# How long a caller waits for its push (#464). Pushes are sent by one worker thread; a send that
# takes longer is reported as failed to the caller (and retried like any failed push), so a
# slow FCM holds up MQTT ingestion for at most this long per push, not FIREBASE_TIMEOUT.
PUSH_WAIT = 3
# The broker (#516): localhost on the server; another host for a demo or a PC
MQTT_HOST = os.environ.get("MQTT_HOST", "localhost")
MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883"))
MQTT_USER = os.environ["MQTT_USER"]
MQTT_PASS = os.environ["MQTT_PASS"]
TOPIC = "home/esp32/#"  # Subscribe to all topics under home/esp32/
# Hourly occupancy for the web page (outside home/esp32/# so we don't receive our own messages)
OCCUPANCY_HOURLY_TOPIC = "home/backend/occupancy_hourly"
OCCUPANCY_HOURLY_INTERVAL = 300  # seconds; also the interval of HISTORY_24H_TOPIC
HISTORY_24H_TOPIC = "home/backend/history_24h"   # web sparklines on page load (#132)

# Retention
RAW_RETENTION_DAYS = 2        # readings / presence_readings (#173): the 24 h queries need just
                              # over a day; longer history comes from the hourly table (#129)
EVENTS_RETENTION_DAYS = 30    # events older than this are deleted
DEVICES_RETENTION_DAYS = 30   # devices not seen for this long are removed from the list

# Devices
HEARTBEAT_TIMEOUT = 120  # seconds without a message before a device counts as offline
NODE_OFFLINE_ALERT_SECONDS = 300  # no data this long -> "node offline" push (longer than
                                  # HEARTBEAT_TIMEOUT so a reboot or WiFi blip doesn't alert)
NODE_CHECK_INTERVAL = 30          # seconds between offline checks
SENSOR_SILENT_SECONDS = 900       # no valid BME280 / CO2 value this long on a live node -> push (#224)
UPTIME_DROP_TOLERANCE = 120   # seconds; a restart needs uptime to drop by more (see note_uptime)
# Prometheus metrics (GET /api/metrics): a bearer token in .env METRICS_TOKEN; empty = no
# endpoint (404). Values older than METRICS_FRESH_SECONDS are left out, so a dead node's
# last numbers don't stay on the graphs.
METRICS_TOKEN = os.environ.get("METRICS_TOKEN", "")
METRICS_FRESH_SECONDS = 600
HEALTH_MAX_MESSAGE_AGE = 300   # /api/health fails when no live MQTT message came for this long (#77)

# The nodes (#306, R4). role: "room" (its readings are the flat's: room alerts, the hourly
# roll-up, history_24h, the "whichever device" readings) or "fridge" (its own alerts only,
# #290). occupancy: the radar whose rows are the occupancy history; co2: the node the air-out
# helper watches. A device not listed counts as "room" under its ID. Served by /api/devices
# and /api/latest_all ("room"), so the app needn't hard-code which node is what.
# env_sensor: the name of its temperature sensor in the silent-sensor pushes (#395); BME280
# when not given.
DEVICES = {
    "home_ping_esp32": {"name": "Main node", "role": "room", "occupancy": True, "co2": True},
    "hallway_presence_esp32": {"name": "Hallway radar", "role": "room"},
    "fridge_temp_esp32": {"name": "Fridge", "role": "fridge", "env_sensor": "DS18B20"},
}


def device_info(device):
    """{"name", "role"} for [device]; an unknown one is a room device named by its ID."""
    info = DEVICES.get(device, {})
    return {"name": info.get("name", device), "role": info.get("role", "room")}


# Presence (LD2410C radar) — the ONLY source of occupancy data.
PRESENCE_DEVICE = next(d for d, info in DEVICES.items() if info.get("occupancy"))
PRESENCE_SIGNAL_THRESHOLD = 15   # stationary readings below this energy are treated as noise
# "confidence" everywhere in the API: % of a radar's rows in the last
# CONFIDENCE_MINUTES that were occupied (0-100), or None without radar data.
CONFIDENCE_MINUTES = 15
HOURLY_MAX_DAYS = 7            # /api/hourly?days= limit (past days from the hourly table, #173)
DAILY_MAX_DAYS = 400           # /api/daily?days= limit (the hourly table is kept for good, #129)

# Alerts
TEMP_THRESHOLD = 18
HUMIDITY_HIGH_THRESHOLD = 65
HUMIDITY_LOW_THRESHOLD = 25
# Once per excursion (#117): an alerted humidity/temperature condition only ends once the
# value is back by this margin (high humidity < 63 %, low > 27 %, temperature > 18.5 °C)
HUMIDITY_HYSTERESIS = 2
# BME280 operating range: a reading outside it (e.g. 178 °C / 100 % / -121 hPa from a
# disconnected sensor) is dropped as a whole (#57)
ENV_VALID = {"temp_c": (-40, 85), "humidity": (0, 100), "pressure": (300, 1100)}
# MH-Z19C range, ppm: a CO₂ value outside it is stored as null on its own (a different chip
# from the BME280). The firmware already sends co2_ok=false there; this guards other senders.
CO2_VALID = (0, 5000)
DEVICE_ID_MAX = 255   # longer device IDs are dropped, not stored
TEMP_HYSTERESIS = 0.5
# Pressure falling fast (#237): the hourly average dropped this much over the window, a storm
# sign. Once per excursion; it ends when the change is back above threshold + hysteresis (-2.0).
# Conventional barometer rules from maritime climates: worth reviewing after a winter.
PRESSURE_DROP_THRESHOLD = -3.0  # hPa
PRESSURE_HYSTERESIS = 1.0       # hPa
PRESSURE_WINDOW_HOURS = 3

ALERT_MAX = 32   # longest accepted payload `alert` (a node's own alert state, #290, #294)

# Nodes whose temperature isn't the room's (#290): left out of room alerts, the hourly
# roll-up, history_24h and the "whichever device" readings
NON_ROOM_DEVICES = tuple(d for d, info in DEVICES.items() if info["role"] != "room")
FRIDGE_DEVICE = next(d for d, info in DEVICES.items() if info["role"] == "fridge")
# Door left open (#336, fridge.door_step): a rise of FRIDGE_DOOR_RISE_C within
# FRIDGE_DOOR_RISE_MINUTES (a compressor cycle warms far slower), still FRIDGE_DOOR_CLOSED_C
# above where it started FRIDGE_DOOR_OPEN_MINUTES later. Tune with tools/fridge_door_replay.py.
FRIDGE_DOOR_RISE_C = 2.0
FRIDGE_DOOR_RISE_MINUTES = 5
FRIDGE_DOOR_OPEN_MINUTES = 10
FRIDGE_DOOR_CLOSED_C = 1.0
# ...or once it has fallen this far below its peak since the rise (#411): a door left open
# doesn't cool down, a shut one with warm food in it does, but stays warm for hours
FRIDGE_DOOR_FALL_C = 0.5
# "Fridge door open?" only while the reading is within this of the peak (#420): one already
# cooling is a shut door, and the next reading closes the rise or pushes after all
FRIDGE_DOOR_PEAK_C = 0.2
# ...or once it has been this long since the start and the reading is no warmer than the warm
# limit: a fridge that settled at a new level, e.g. coming back from too cold, never falls from
# its peak. A door really left open is well past the warm limit within the hour.
FRIDGE_DOOR_SETTLED_MINUTES = 60
# "Loading the fridge" (#419): the app can hold the warm and door pushes for up to this long
FRIDGE_LOADING_MAX_MINUTES = 180
# A fridge temperature outside this is a sensor glitch, not the fridge (#352): the DS18B20
# reads exactly 85.0 °C after a brownout or a data-line glitch, inside ENV_VALID. Stored as null.
FRIDGE_VALID = (-30, 50)
# The fridge node's alert limits (#417): the node publishes them as `limits` with each reading
# and the newest valid set is kept (system_state fridge_limits). These are used until it has:
# °C, hysteresis °C, and how long a condition must last (minutes; long_minutes for "sustained").
FRIDGE_LIMITS_DEFAULT = {"cold": 0.0, "warm": 7.0, "hot": 8.0, "hysteresis": 0.5,
                         "minutes": 30, "long_minutes": 120}
ROOM_DEVICES_SQL = "device NOT IN (" + ", ".join(f"'{d}'" for d in NON_ROOM_DEVICES) + ")"

# Air-out helper (#245): window spells and CO₂ excursions, pushes under the "air" switch since
# step 2 (logs-only 2026-10-19..24). Thresholds from the main node's readings of 2026-10-17..19
# (a window opening fell 250-1000 ppm and 0.8-1.7 °C in 10 min; closing it brought the
# temperature back +0.3-1.5 °C within 10 min).
AIR_DEVICE = next(d for d, info in DEVICES.items() if info.get("co2"))   # the main node
AIR_CHECK_INTERVAL = 60           # seconds
WINDOW_MINUTES = 10               # the changes below are over this many minutes
WINDOW_CO2_DROP = 200             # ppm fall that means a window opened...
WINDOW_TEMP_DROP = 0.8            # ...or this °C fall
WINDOW_TEMP_FALLING = 0.3         # °C below the pre-opening value: the temperature fell, so its rise marks the close
WINDOW_CLOSE_TEMP_RISE = 0.3      # °C rise that means the window was closed again...
WINDOW_CLOSE_CO2_RISE = 50        # ...or ppm rise (10+ min in), when the temperature didn't fall (warm outside)
WINDOW_MAX_MINUTES = 180          # give up on a spell without a close
AIR_CO2_HIGH = 1200               # ppm for the whole window while someone is home -> AIR_HIGH
AIR_CO2_OK = 900                  # ...and the excursion ends below this
AIR_REMINDER_HOURS = 3            # push again while CO₂ is still above AIR_CO2_HIGH this long after the last one
AIR_RETRY_MINUTES = 15            # a failed CO₂ push is tried again after this
WINDOW_CLOSE_AFTER_MINUTES = 20   # "Close the window?" once a spell is this old...
WINDOW_CLOSE_CO2_FRESH = 600      # ...CO₂ is below this (the sensor reads ~100 ppm low)...
WINDOW_CLOSE_COLDER_OUTSIDE = 5   # ...and outside is this many °C colder than inside
# Outdoor weather from Open-Meteo (no key). WEATHER_LAT/WEATHER_LON in .env; empty = no weather.
WEATHER_LAT = os.environ.get("WEATHER_LAT", "")
WEATHER_LON = os.environ.get("WEATHER_LON", "")
WEATHER_INTERVAL = 15 * 60        # seconds between fetches (Open-Meteo's update interval)
WEATHER_MAX_AGE = 60 * 60         # older than this counts as no weather
# Mould risk hint (#177): each of the last MOULD_HOURS complete hours averaged above this
MOULD_HUMIDITY = 60   # %RH, the top of the "Comfortable" band
MOULD_HOURS = 3
NOTIFICATION_COOLDOWN = 15 * 60  # 15 minutes per alert key
# Retry a failed push after these delays (1st, 2nd, ... failure in a row of that alert key),
# then every NOTIFICATION_COOLDOWN: an outage without network used to retry every minute
# and log ~130 failed NODE_OFFLINE events an hour (#251). A success starts over.
PUSH_RETRY_SECONDS = (60, 120, 300, 600)
# The flat counts as vacant after this long without combined occupancy (#422): FLAT_OCCUPANCY
# events. The radars' raw flag flips every 10-20 s and the combined one every ~45 s; with this
# hold it's about 5 changes a day (measured on 2026-11-13/14)
FLAT_VACANT_MINUTES = 15
QUIET_MINUTES_BEFORE_ALERT = 30   # flat must be quiet this long before an arrival alerts (60 until 2026-10-17)
ARRIVAL_CONFIRM_SECONDS = 120     # movement this soon after the quiet spell ends confirms the arrival
# Server watchdog pushes (#176), checked every OCCUPANCY_HOURLY_INTERVAL
BACKUP_DIR = "backups"           # backup_db.py's folder; no folder = no backup check (dev)
BACKUP_MAX_AGE_HOURS = 26        # nightly at 03:30, plus slack for a slow or late run
# Off-site copy to S3 (#122): backup_db.py uploads when .env sets BACKUP_S3_BUCKET and touches
# backups/OFFSITE_MARKER; no bucket = no upload and no check
BACKUP_S3_BUCKET = os.environ.get("BACKUP_S3_BUCKET", "")
OFFSITE_MARKER = ".offsite-ok"
OFFSITE_MAX_AGE_HOURS = 26
# Monthly restore drill (#339): backup_drill.py restores the newest S3 backup with its own
# read-only key and writes backups/DRILL_RESULT; no drill key in .env = no drill and no check
BACKUP_DRILL = bool(BACKUP_S3_BUCKET and os.environ.get("DRILL_AWS_ACCESS_KEY_ID"))
DRILL_RESULT = ".drill.json"
DRILL_MAX_AGE_DAYS = 35          # monthly, plus slack for a late or retried run
DISK_MIN_FREE_MB = 1024          # push below this much free space on the database's disk
DISK_FREE_HYSTERESIS_MB = 256    # ...and "OK again" only above min + this
# TLS certificates to watch (#206): comma-separated host:port in .env CERT_CHECK, one host per
# port, e.g. "www.example.com:443,example.com:8883". Empty (dev, tests) = no check.
CERT_CHECK = [t.strip() for t in os.environ.get("CERT_CHECK", "").split(",") if t.strip()]
CERT_MIN_DAYS = 14               # push when a certificate expires sooner (renewal runs at 30)
CERT_CHECK_INTERVAL = 3600       # seconds between certificate checks
# Notification settings (#82)
NOTIFY_KINDS = ("humidity", "temperature", "radar", "nodes", "pressure", "air", "baseline", "fridge",
                "weekly")
QUIET_DEFAULTS = {"start": "22:00", "end": "07:00"}
HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

# Weekly summary push (#427): Sunday evening, local time; once per ISO week
WEEKLY_DAY = 6                   # datetime.weekday(): Monday 0 .. Sunday 6
WEEKLY_HOUR = 19                 # from this local hour on (until midnight: a missed Sunday is skipped)
WEEKLY_NIGHT_HOURS = (22, 7)     # night CO₂: local hours from 22:00 to 07:00
