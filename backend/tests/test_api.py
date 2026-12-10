"""The REST API: endpoints, errors, auth, health, the dashboard, server status, metrics.

Grouped by behaviour (#505); each section is one former test_issue<N> file, its
docstring kept as a comment.
"""
import base64
import json
import os
import sqlite3
import time
import types
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from support import BACKEND, check


# ---- test_issue14_endpoints ----
# #14 part 1: dead endpoints gone, used ones still answer.

def test_issue14_endpoints(env):
    import base64
    import server   # no google/requests stubs: the import must work without them
    import api
    server.prepare()   # importing does no work (#73)
    c = api.app.test_client()
    auth = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
    for p in ["/api/latest2", "/api/history", "/api/stats24h", "/api/occupancy_rolling",
              "/api/presence/latest", "/api/presence/history", "/api/widget", "/api/next-events"]:
        check(f"{p} removed (404)", c.get(p, headers=auth).status_code == 404)
    for p in ["/api/latest", "/api/latest_all", "/api/devices", "/api/stats24h_combined", "/api/restarts",
              "/api/air", "/api/hourly", "/api/occupancy_status"]:
        r = c.get(p, headers=auth)
        check(f"{p} 200", r.status_code == 200)
    check("POST occupancy_arm 200", c.post("/api/occupancy_arm", json={"armed": True}, headers=auth).status_code == 200)
    check("register_token removed (#172) -> 404", c.post("/api/register_token", json={"token": "t"}, headers=auth).status_code == 404)
    check("auth still required", c.get("/api/latest").status_code == 401)


# ---- test_issue14_errors_and_heartbeat ----
# #14 part 2: JSON 400s/errors, co2_ok in the DB, one heartbeat (120 s).

def test_issue14_errors_and_heartbeat(env):
    import json, base64, sqlite3, types
    from datetime import timedelta
    from unittest import mock
    import server
    from support import add_devices
    add_devices('co2_sensor_esp32')
    import config, store, ingest, api
    server.prepare()   # importing does no work (#73)
    c = api.app.test_client()
    A = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
    def is_json_error(r, code): return r.status_code == code and r.is_json and "error" in r.get_json()

    # 400s instead of 500s
    c.post("/api/occupancy_arm", json={"armed": True}, headers=A)
    check("occupancy_arm, no body -> JSON 400", is_json_error(c.post("/api/occupancy_arm", headers=A), 400))
    check("occupancy_arm, armed='yes' -> JSON 400", is_json_error(c.post("/api/occupancy_arm", json={"armed": "yes"}, headers=A), 400))
    check("...and the bad requests did not disarm", c.get("/api/occupancy_status", headers=A).get_json() == {"armed": True})
    check("occupancy_arm false -> 200", c.post("/api/occupancy_arm", json={"armed": False}, headers=A).get_json() == {"armed": False})
    check("unknown path -> JSON 404", is_json_error(c.get("/api/nope", headers=A), 404))
    with mock.patch.object(store.sqlite3, "connect", side_effect=RuntimeError("db gone")):
        r = c.get("/api/devices", headers=A)
    check("unexpected error -> JSON 500 without details", is_json_error(r, 500) and "db gone" not in r.get_data(as_text=True))
    check("auth failure still 401", c.get("/api/devices").status_code == 401)

    # co2_ok persisted
    def mqtt(payload):
        ingest.on_message(None, None, types.SimpleNamespace(retain=False, topic="home/esp32/co2", payload=json.dumps(payload).encode()))
    mqtt({"device": "co2_sensor_esp32", "co2": 900, "co2_ok": False, "uptime": 5})
    check("co2_ok false stored in readings", sqlite3.connect(config.DB).execute("SELECT co2_ok FROM readings ORDER BY id DESC LIMIT 1").fetchone()[0] == 0)
    check("latest_all co2_ok False (read from DB)", c.get("/api/latest_all", headers=A).get_json()["co2_sensor_esp32"]["co2_ok"] is False)
    mqtt({"device": "co2_sensor_esp32", "co2": 905, "co2_ok": True, "uptime": 65})
    check("latest_all co2_ok True", c.get("/api/latest_all", headers=A).get_json()["co2_sensor_esp32"]["co2_ok"] is True)
    check("no in-memory CO2_SENSOR_OK any more", not hasattr(server, "CO2_SENSOR_OK"))
    # old DB without the column gets it on start
    con = sqlite3.connect(config.DB); cols = [r[1] for r in con.execute("PRAGMA table_info(readings)")]; con.close()
    check("readings has co2_ok column", "co2_ok" in cols)

    # heartbeat 120 s
    check("HEARTBEAT_TIMEOUT == 120", config.HEARTBEAT_TIMEOUT == 120)
    con = sqlite3.connect(config.DB)
    for dev, age in (("fresh", 60), ("stale", 150)):
        con.execute("INSERT OR REPLACE INTO devices VALUES (?, ?)", (dev, (store.utcnow() - timedelta(seconds=age)).strftime("%Y-%m-%d %H:%M:%S")))
    con.commit(); con.close()
    online = {d["device"]: d["online"] for d in c.get("/api/devices", headers=A).get_json()}
    check("60 s ago online, 150 s ago offline", online["fresh"] is True and online["stale"] is False)


# ---- test_issue61_api_auth ----
# #61: constant-time credentials check; fail2ban filter matches API 401s only.

def test_issue61_api_auth(env):
    backend = str(BACKEND)
    import os, re, base64, configparser
    from unittest import mock
    os.environ.update(DASH_USER="user", DASH_PASS="pässwörd", MQTT_USER="m", MQTT_PASS="m")
    import server, api, api_common
    server.prepare()

    check("right login", api_common.credentials_ok("user", "pässwörd"))
    for u, p in [("user", "wrong"), ("wrong", "pässwörd"), ("", ""), (None, None), ("user", "pässwörd "), ("USER", "pässwörd")]:
        check(f"rejected: {u!r}/{p!r}", not api_common.credentials_ok(u, p))
    with mock.patch.object(api_common.hmac, "compare_digest", wraps=api_common.hmac.compare_digest) as cd:
        api_common.credentials_ok("wrong", "wrong")
    check("both values always compared (no short-circuit)", cd.call_count == 2)

    c = api.app.test_client()
    hdr = lambda u, p: {"Authorization": "Basic " + base64.b64encode(f"{u}:{p}".encode()).decode()}
    check("API: right login -> 200", c.get("/api/occupancy_status", headers=hdr("user", "pässwörd")).status_code == 200)
    check("API: wrong password -> 401", c.get("/api/occupancy_status", headers=hdr("user", "nope")).status_code == 401)
    check("API: no login -> 401", c.get("/api/occupancy_status").status_code == 401)

    # fail2ban filter: <HOST> stands for the client address
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read(os.path.join(backend, "fail2ban", "home-ping-api.conf"), encoding="utf-8")
    rx = re.compile(cfg["Definition"]["failregex"].strip().replace("<HOST>", r"(?P<host>[0-9a-fA-F.:]+)"))
    L = '{ip} - {user} [16/Oct/2026:14:02:11 +0200] "{req}" {status} 37 "-" "okhttp/4.12.0"'
    cases = [
        (L.format(ip="203.0.113.7", user="user", req="GET /api/latest HTTP/1.1", status=401), "203.0.113.7"),
        (L.format(ip="203.0.113.7", user="-", req="POST /api/occupancy_arm HTTP/2.0", status=401), "203.0.113.7"),
        (L.format(ip="2001:db8::1", user="x", req="GET /api/hourly?days=7 HTTP/1.1", status=401), "2001:db8::1"),
        (L.format(ip="203.0.113.7", user="user", req="GET /api/latest HTTP/1.1", status=200), None),
        (L.format(ip="203.0.113.7", user="-", req="GET /api/health HTTP/1.1", status=503), None),
        (L.format(ip="203.0.113.7", user="-", req="GET /index.html HTTP/1.1", status=401), None),
        (L.format(ip="203.0.113.7", user="-", req="GET /mqtt HTTP/1.1", status=401), None),
    ]
    # fail2ban removes the date it found before matching (a real line has "[]" left), so
    # test both forms; the first version of the filter needed text inside the brackets
    cases += [(re.sub(r"\[[^\]]*\]", "[]", line, count=1), host) for line, host in cases]
    cases.append(('198.51.100.23 - wrong [] "GET /api/occupancy_status HTTP/1.1" 401 23 "-" "curl/8.21.0"', "198.51.100.23"))
    for line, host in cases:
        m = rx.search(line)
        got = m.group("host") if m else None
        check(f"filter: {line.split(chr(34))[0][-12:]}{line.split(chr(34))[1]} {line.split(chr(34))[2].split()[0]} -> {host or 'no match'}", got == host)


# ---- test_issue77_health ----
# #77: /api/health

def test_issue77_health(env):
    import os, json, types, time
    from unittest import mock
    import server
    import config, state, ingest, api, schema
    server.prepare()   # importing does no work (#73)
    schema.init_db()
    c = api.app.test_client()
    def get():
        r = c.get("/api/health"); return r.status_code, r.get_json()
    def msg(retain=False):
        ingest.on_message(None, None, types.SimpleNamespace(retain=retain, topic="home/esp32/presence",
            payload=json.dumps({"device": "home_ping_esp32", "presence": False, "moving": False,
                                "stationary": False, "signal": 0, "distance": 0}).encode()))

    state.mqttc = mock.MagicMock()   # created by start()
    state.mqttc.is_connected = lambda: True
    s, b = get()
    check("just started, no message yet -> 200", s == 200 and b["ok"] and b["last_message_age_s"] is None)
    check("no auth needed, no sensor data", set(b) == {"ok", "mqtt_connected", "last_message_age_s", "db_ok"})

    state.STARTED_AT = time.time() - 400
    s, b = get()
    check("no message 400 s after start -> 503", s == 503 and not b["ok"])

    msg(retain=True)
    check("retained replay doesn't count", get()[0] == 503)
    msg()
    s, b = get()
    check("live message -> 200, age 0", s == 200 and b["last_message_age_s"] == 0)

    state.LAST_MESSAGE_AT = time.time() - 301
    s, b = get()
    check("last message 301 s ago -> 503", s == 503 and b["last_message_age_s"] == 301)
    msg()

    state.mqttc.is_connected = lambda: False
    s, b = get()
    check("MQTT disconnected -> 503", s == 503 and b["mqtt_connected"] is False)
    state.mqttc.is_connected = lambda: True

    real = config.DB
    config.DB = os.path.join("nope", "x.db")
    s, b = get()
    check("DB unreadable -> 503", s == 503 and b["db_ok"] is False)
    config.DB = real
    check("back to 200", get()[0] == 200)
    check("other endpoints still need auth", c.get("/api/latest").status_code == 401)


# ---- test_issue123_cleanups ----
# #123: request size limit, SQL averages in stats24h_combined, the parse_ts / is_online helpers.

def test_issue123_cleanups(env):
    import server, api, api_common
    from store import db, parse_ts, utcnow
    server.prepare()
    c = api.app.test_client()
    auth = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}

    # Request size limit: JSON 413 instead of reading the body
    r = c.post("/api/notification_settings", data=b"x" * (16 * 1024 + 1),
               headers={**auth, "Content-Type": "application/json"})
    check("too large -> 413", r.status_code == 413)
    check("413 is JSON", r.is_json and "error" in r.get_json())
    r = c.post("/api/occupancy_arm", json={"armed": True}, headers=auth)
    check("normal body still fine", r.status_code == 200)

    # stats24h_combined: no rows -> null, then the SQL averages (rows with both values only)
    s = c.get("/api/stats24h_combined", headers=auth).get_json()
    check("no rows -> null averages", s["avg_temp"] is None and s["avg_humidity"] is None)
    now = utcnow()
    ts = lambda h: (now - timedelta(hours=h)).strftime("%Y-%m-%d %H:%M:%S")
    with db() as conn:
        conn.executemany("INSERT INTO readings (device, ts, temp, humidity) VALUES ('home_ping_esp32', ?, ?, ?)", [
            (ts(1), 21.0, 40.0), (ts(2), 22.0, 45.0), (ts(3), 23.05, 50.0),
            (ts(4), 30.0, None),     # no humidity: not averaged
            (ts(25), 10.0, 10.0),    # older than 24 h
        ])
    s = c.get("/api/stats24h_combined", headers=auth).get_json()
    check("SQL averages, rounded", s["avg_temp"] == 22.0 and s["avg_humidity"] == 45.0)

    # Helpers
    check("parse_ts", parse_ts("2026-10-16 08:09:10") == datetime(2026, 10, 16, 8, 9, 10))
    fresh = now.strftime("%Y-%m-%d %H:%M:%S")
    stale = (now - timedelta(seconds=api_common.HEARTBEAT_TIMEOUT + 5)).strftime("%Y-%m-%d %H:%M:%S")
    check("is_online", api_common.is_online(fresh) and not api_common.is_online(stale) and not api_common.is_online(None))


# ---- test_issue128_dashboard ----
# #128: /api/dashboard = the six home-screen endpoints in one response.

def test_issue128_dashboard(env):
    import server, api, ingest
    server.prepare()
    c = api.app.test_client()
    auth = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}

    def msg(topic, **p):
        ingest.on_message(None, None, types.SimpleNamespace(retain=False, topic=topic, payload=json.dumps(p).encode()))
    msg("home/esp32/bme280", device="home_ping_esp32", temp_c=22.5, humidity=41.0, pressure=1011.0, uptime=100)
    msg("home/esp32/co2", device="home_ping_esp32", co2_ok=True, warming=False, err=1, co2=650, uptime=100)
    msg("home/esp32/presence", device="home_ping_esp32", presence=True, moving=True, stationary=False,
        signal=60, distance=150, uptime=100, radar_connected=True)
    msg("home/esp32/presence", device="hallway_presence_esp32", presence=False, moving=False, stationary=False,
        signal=0, distance=0, uptime=50, radar_connected=True)

    r = c.get("/api/dashboard", headers=auth)
    check("200 with login", r.status_code == 200)
    d = r.get_json()
    check("the six parts", set(d) == {"latest_all", "devices", "stats24h_combined", "restarts", "air", "hourly"})
    for key, path in [("latest_all", "/api/latest_all"), ("devices", "/api/devices"),
                      ("stats24h_combined", "/api/stats24h_combined"), ("restarts", "/api/restarts"),
                      ("air", "/api/air"), ("hourly", "/api/hourly")]:
        check(f"{key} equals {path}", d[key] == c.get(path, headers=auth).get_json())
    check("content: CO2 and temperature", d["air"]["co2"] == 650 and d["latest_all"]["home_ping_esp32"]["temp"] == 22.5)
    check("needs the login", c.get("/api/dashboard").status_code == 401)


# ---- test_issue170_dashboard_args_env_device ----
# #170: /api/dashboard ignores its own query string; env payloads without device are dropped.

def test_issue170(env):
    import base64, json, logging, sqlite3, types
    import server, config, ingest, api
    server.prepare()
    warnings = []
    class _Warn(logging.Handler):
        def emit(self, r): warnings.append(r.getMessage())
    logging.getLogger("ingest").addHandler(_Warn(level=logging.WARNING))

    def mqtt(topic, payload):
        ingest.on_message(None, None, types.SimpleNamespace(retain=False, topic=topic, payload=json.dumps(payload).encode()))
    db = lambda: sqlite3.connect(config.DB)

    # Env payloads without a usable device
    for bad in ({"temp_c": 21.0, "humidity": 40.0}, {"device": "", "temp_c": 21.0}, {"device": 7, "co2": 800},
                {"device": "x" * 256, "co2": 800}):
        mqtt("home/esp32/bme280", bad)
    check("no rows stored", db().execute("SELECT COUNT(*) FROM readings").fetchone()[0] == 0)
    check("no phantom device", db().execute("SELECT COUNT(*) FROM devices").fetchone()[0] == 0)
    check("each logged as a warning", sum("without a device" in w for w in warnings) == 4)
    mqtt("home/esp32/bme280", {"device": "home_ping_esp32", "temp_c": 21.0, "humidity": 40.0, "uptime": 5})
    check("a normal payload is still stored", db().execute("SELECT device FROM readings").fetchall() == [("home_ping_esp32",)])

    # /api/dashboard?days=7&device=x gives the same parts as without parameters
    c = api.app.test_client(); A = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
    plain = c.get("/api/dashboard", headers=A).get_json()
    with_args = c.get("/api/dashboard?days=7&device=nope", headers=A).get_json()
    check("hourly part unchanged by ?days=7&device=", with_args["hourly"] == plain["hourly"] and len(plain["hourly"]) == 1)
    check("whole response unchanged", {k: v for k, v in with_args.items() if k != "devices"} ==
          {k: v for k, v in plain.items() if k != "devices"})


# ---- test_issue260_server_status ----
# #260: GET /api/server_status, the watchdog's view for the app's Server card.

def test_issue260_server_status(env):
    os.environ["BACKUP_S3_BUCKET"] = "bucket"
    os.environ["CERT_CHECK"] = "www.example.com:443,example.com:8883"
    import server
    import config, state, api, server_checks, schema
    server.prepare()
    schema.init_db()
    c = api.app.test_client()
    auth = {"Authorization": "Basic dTpw"}   # u:p from the env fixture

    def get():
        r = c.get("/api/server_status", headers=auth)
        assert r.status_code == 200
        return r.get_json()

    check("needs auth", c.get("/api/server_status").status_code == 401)

    b = get()
    check("no backup folder: backup and offsite null", b["backup"] is None and b["offsite"] is None)
    check("certificates not checked yet: listed with ok null",
          [x["target"] for x in b["certs"]] == ["www.example.com:443", "example.com:8883"]
          and all(x["ok"] is None and x["expires"] is None for x in b["certs"]))
    check("disk has room", b["disk"]["ok"] is True and b["disk"]["free_mb"] > 0)
    check("backend: started as ISO UTC, MQTT not connected yet",
          b["backend"]["started"].endswith("Z") and b["backend"]["mqtt_connected"] is False
          and b["backend"]["last_message_age_s"] is None)

    backups = env / config.BACKUP_DIR
    backups.mkdir()
    b = get()
    check("empty folder: never backed up, never uploaded",
          b["backup"] == {"last": None, "size_bytes": None, "count": 0, "ok": False}
          and b["offsite"] == {"last": None, "ok": False})

    for name, hours_old in (("data-2026-10-19.db.gz", 25), ("data-2026-10-20.db.gz", 1)):
        f = backups / name
        f.write_bytes(b"x" * 100)
        t = time.time() - hours_old * 3600
        os.utime(f, (t, t))
    marker = backups / config.OFFSITE_MARKER
    marker.write_text("s3://bucket/backups/data-2026-10-20.db.gz\n")
    t = time.time() - (config.OFFSITE_MAX_AGE_HOURS + 1) * 3600
    os.utime(marker, (t, t))
    b = get()
    check("newest backup: time, size, count", b["backup"]["ok"] and b["backup"]["count"] == 2
          and b["backup"]["size_bytes"] == 100
          and b["backup"]["last"] == time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime((backups / "data-2026-10-20.db.gz").stat().st_mtime)))
    check("upload 27 h ago: offsite not ok", b["offsite"]["ok"] is False
          and b["offsite"]["last"] == time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t)))

    now = time.time()
    expiry = {"www.example.com": now + 60 * 86400, "example.com": now + 5 * 86400}
    with mock.patch.object(server_checks, "cert_expiry", lambda host, port: expiry[host]):
        server_checks.check_certs(now)
    b = get()
    check("certificates: 60 days ok, 5 days not",
          [(x["ok"], x["error"]) for x in b["certs"]] == [(True, None), (False, None)]
          and b["certs"][0]["expires"] == time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(expiry["www.example.com"])))

    def unreachable(host, port):
        raise OSError("timed out")
    with mock.patch.object(server_checks, "cert_expiry", unreachable):
        server_checks.check_certs(now + config.CERT_CHECK_INTERVAL)
    b = get()
    check("unreachable: error, not ok", all(x["error"] == "unreachable" and x["ok"] is False for x in b["certs"]))

    state.mqttc = mock.MagicMock()
    state.mqttc.is_connected = lambda: True
    state.LAST_MESSAGE_AT = time.time() - 3
    b = get()
    check("backend: MQTT connected, last message 3 s ago",
          b["backend"]["mqtt_connected"] is True and b["backend"]["last_message_age_s"] == 3)

    server_checks.DISK_MIN_FREE_MB = server_checks.disk_free_mb() + 1000
    check("low disk: not ok", get()["disk"]["ok"] is False)


# ---- test_metrics ----
# GET /api/metrics: Prometheus text with node health from the presence messages, the newest
# sensor values and the backend's state, behind its own bearer token (404 without one).

def test_metrics(env):
    os.environ["METRICS_TOKEN"] = "t0ken"
    import server
    from support import add_devices
    add_devices('od"d\\node')
    import config, ingest, metrics, state, api
    server.prepare()
    c = api.app.test_client()

    def get(token="t0ken"):
        return c.get("/api/metrics", headers={"Authorization": f"Bearer {token}"} if token else {})

    check("no token: 401", get(None).status_code == 401)
    check("wrong token: 401", get("nope").status_code == 401)
    check("Basic login doesn't open it", c.get("/api/metrics", headers={"Authorization": "Basic dTpw"}).status_code == 401)

    def msg(payload):
        ingest.on_message(None, None, SimpleNamespace(topic="home/esp32/presence", retain=False,
                                                      payload=json.dumps(payload).encode()))

    msg({"device": "home_ping_esp32", "presence": True, "moving": True, "radar_connected": True, "rssi": -58,
         "uptime": 3600, "reset_reason": 1, "heap_free": 148220, "heap_min": 121884, "heap_block": 110580})
    msg({"device": 'od"d\\node', "presence": False, "rssi": -70, "uptime": 60})   # older firmware: no heap fields
    conn = sqlite3.connect(config.DB)
    conn.execute("INSERT INTO readings (device, ts, temp, humidity, pressure) VALUES "
                 "('home_ping_esp32', datetime('now', '-60 seconds'), 22.5, 45.0, 1006.4)")
    conn.execute("INSERT INTO readings (device, ts, temp) VALUES ('home_ping_esp32', datetime('now', '-2 hours'), 30.0)")
    conn.execute("INSERT INTO readings (device, ts, co2, co2_ok) VALUES ('home_ping_esp32', datetime('now', '-30 seconds'), 950, 1)")
    conn.execute("INSERT INTO readings (device, ts, co2, co2_ok) VALUES ('home_ping_esp32', datetime('now'), 5000, 0)")
    conn.commit()

    r = get()
    body = r.get_data(as_text=True)
    lines = body.splitlines()
    check("200, Prometheus text format", r.status_code == 200 and r.content_type.startswith("text/plain; version=0.0.4"))
    for line in ('homeping_node_heap_free_bytes{device="home_ping_esp32"} 148220',
                 'homeping_node_heap_min_free_bytes{device="home_ping_esp32"} 121884',
                 'homeping_node_heap_max_block_bytes{device="home_ping_esp32"} 110580',
                 'homeping_node_uptime_seconds{device="home_ping_esp32"} 3600',
                 'homeping_node_wifi_rssi_dbm{device="home_ping_esp32"} -58',
                 'homeping_node_reset_reason{device="home_ping_esp32"} 1',
                 'homeping_occupied{device="home_ping_esp32"} 1',
                 'homeping_radar_connected{device="home_ping_esp32"} 1',
                 'homeping_temperature_celsius{device="home_ping_esp32"} 22.5',
                 'homeping_pressure_hpa{device="home_ping_esp32"} 1006.4',
                 'homeping_co2_ppm{device="home_ping_esp32"} 950',
                 'homeping_mqtt_connected 0'):
        check(f"has {line}", line in lines)
    check("each family has HELP and TYPE", "# TYPE homeping_node_heap_free_bytes gauge" in lines
          and "# HELP homeping_co2_ppm CO2 (MH-Z19C), valid readings only" in lines)
    check("device label escaped", 'homeping_node_uptime_seconds{device="od\\"d\\\\node"} 60' in lines)
    check("no heap fields: no heap sample for that node",
          not any(ln.startswith("homeping_node_heap_free_bytes{device=\"od") for ln in lines))
    check("last seen age per node", any(ln.startswith('homeping_node_last_seen_age_seconds{device="home_ping_esp32"}') for ln in lines))
    check("backend uptime and MQTT message age", any(ln.startswith("homeping_backend_uptime_seconds ") for ln in lines)
          and any(ln.startswith("homeping_mqtt_last_message_age_seconds ") for ln in lines))

    # A node that went quiet drops out instead of showing its last numbers forever
    old = time.time() - config.METRICS_FRESH_SECONDS - 1
    health = state.NODE_HEALTH["home_ping_esp32"]
    for k, (v, _) in list(health.items()):
        health[k] = (v, old)
    lines = get().get_data(as_text=True).splitlines()
    check("stale node health left out", not any('heap_free_bytes{device="home_ping_esp32"}' in ln for ln in lines))

    # #296: env messages go on after the radar stopped: their fields are fresh, the radar's aren't
    metrics.note_node("home_ping_esp32", rssi=-55, uptime=99)
    lines = get().get_data(as_text=True).splitlines()
    check("env fields fresh again", 'homeping_node_wifi_rssi_dbm{device="home_ping_esp32"} -55' in lines)
    check("radar fields still stale", not any(ln.startswith('homeping_radar_connected{device="home_ping_esp32"}')
                                              or ln.startswith('homeping_occupied{device="home_ping_esp32"}') for ln in lines))


def test_metrics_off_without_token(env):
    os.environ.pop("METRICS_TOKEN", None)
    import server, api
    server.prepare()
    check("no METRICS_TOKEN: 404", api.app.test_client().get("/api/metrics").status_code == 404)
