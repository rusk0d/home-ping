"""MQTT ingestion: payload validation, retained messages, restarts and reset reasons, presence fields.

Grouped by behaviour (#505); each section is one former test_issue<N> file, its
docstring kept as a comment.
"""
import base64
import json
import logging
import paho.mqtt.client as real_paho
import sqlite3
import types

from support import check


# ---- test_issue05_retained_and_restart ----
# #5: retained messages skipped; cooldowns and radar-outage flags survive a restart.

def test_issue05_retained_and_restart(env):
    import json, sqlite3, types, time
    import server
    from support import add_devices
    add_devices('t_node')
    import config, state, store, alerts, ingest
    server.prepare()   # importing does no work (#73)
    m = alerts.messaging   # what server.py actually calls
    def pushes(event): return sum(1 for c in m.send.call_args_list if m.Message.call_args_list and True) and \
        sum(1 for c in m.Message.call_args_list if c.kwargs.get("data", {}).get("event") == event)
    def restart():
        nonlocal server
        server.prepare()
    def mqtt(topic, p, retain=False):
        ingest.on_message(None, None, types.SimpleNamespace(retain=retain, topic=topic, payload=json.dumps(p).encode()))
    rows = lambda t: sqlite3.connect(config.DB).execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
    env = {"device": "home_ping_esp32", "temp_c": 22.0, "humidity": 70.0, "uptime": 100}

    # 1. retained replay is ignored completely
    mqtt("home/esp32/bme280", env, retain=True)
    check("retained: no readings row", rows("readings") == 0)
    check("retained: device not touched", rows("devices") == 0)
    check("retained: no push", pushes("HUMIDITY_HIGH") == 0)

    # 2. cooldown survives a restart
    mqtt("home/esp32/bme280", env)
    check("live: row stored", rows("readings") == 1)
    check("live: humidity push sent", pushes("HUMIDITY_HIGH") == 1)
    check("cooldown persisted in system_state", sqlite3.connect(config.DB).execute(
        "SELECT COUNT(*) FROM system_state WHERE key='cooldown:HUMIDITY_home_ping_esp32'").fetchone()[0] == 1)
    restart()
    check("after restart: cooldown loaded", "HUMIDITY_home_ping_esp32" in state.LAST_NOTIFICATION)
    mqtt("home/esp32/bme280", env)
    check("after restart: no repeat push within cooldown", pushes("HUMIDITY_HIGH") == 1)
    mqtt("home/esp32/bme280", env, retain=True)
    check("after restart: retained replay still ignored", rows("readings") == 2)

    # 3. radar outage flag survives a restart
    radar = lambda ok: mqtt("home/esp32/presence", {"device": "hallway_presence_esp32", "radar_connected": ok, "presence": False,
        "stationary": False, "moving": False, "distance": 0, "signal": 0, "rssi": -70, "uptime": 50})
    for _ in range(12): radar(False)
    check("outage: one push", pushes("RADAR_DISCONNECTED") == 1)
    restart()
    check("after restart: outage flag loaded", "hallway_presence_esp32" in state.RADAR_ALERTED)
    alerts.set_cooldown("RADAR_hallway_presence_esp32", 0)   # cooldown long over
    for _ in range(15): radar(False)
    check("after restart: same outage not pushed again", pushes("RADAR_DISCONNECTED") == 1)
    radar(True)
    check("radar back: flag cleared in DB", store.get_state("radar_alerted:hallway_presence_esp32") == "0")
    restart()
    check("after restart: cleared flag stays cleared", "hallway_presence_esp32" not in state.RADAR_ALERTED)
    for _ in range(12): radar(False)
    check("new outage: pushed again", pushes("RADAR_DISCONNECTED") == 2)

    # 4. failed send: short retry survives a restart too
    m.send.side_effect = Exception("FCM down")
    mqtt("home/esp32/bme280", {"device": "t_node", "temp_c": 15.0, "uptime": 10})
    m.send.side_effect = None
    restart()
    left = state.LAST_NOTIFICATION["TEMP_t_node"] + config.NOTIFICATION_COOLDOWN - time.time()
    check(f"failed push: retry in ~60 s kept across restart (got {left:.0f} s)", 55 <= left <= 61)


# ---- test_issue58_bad_payload ----
# #58: a bad payload must not escape on_message (paho would re-raise it and end its network thread).

def test_issue58_bad_payload(env):
    import json, sqlite3
    logged = []
    import logging
    class _Log(logging.Handler):   # errors are logged since #66
        def emit(self, r): logged.append(r.getMessage())
    logging.getLogger("ingest").addHandler(_Log(level=logging.ERROR))
    logging.getLogger("ingest").propagate = False
    import server
    import config, ingest
    server.prepare()   # importing does no work (#73)

    client = real_paho.Client(real_paho.CallbackAPIVersion.VERSION2)   # same as the backend (#66)
    check("paho re-raises callback errors by default", client.suppress_exceptions is False)
    client.on_message = ingest.on_message
    def deliver(topic, payload):
        m = real_paho.MQTTMessage(topic=topic.encode()); m.payload = payload
        client._handle_on_message(m)          # paho's own dispatch path
    rows = lambda: sqlite3.connect(config.DB).execute("SELECT COUNT(*) FROM readings").fetchone()[0]

    for label, topic, payload in [
        ("invalid UTF-8 on a reading topic", "home/esp32/bme280", b"\xff\xfe"),
        ("invalid UTF-8 on a status topic", "home/esp32/x/status", b"\xffonline"),
        ("not JSON", "home/esp32/bme280", b"hello"),
        ("JSON but not an object", "home/esp32/bme280", b"[1,2,3]"),
        ("empty payload", "home/esp32/co2", b""),
    ]:
        try:
            deliver(topic, payload); check(f"{label}: handled inside the callback", True)
        except Exception as e:
            check(f"{label}: escaped to paho ({type(e).__name__})", False)
    # Each is logged as an error, by name rather than the generic "MQTT error on" (bad UTF-8
    # decodes to U+FFFD and then fails as JSON)
    check("errors are logged", sum(l.startswith("Invalid JSON on ") for l in logged) == 3)
    check("not JSON is named as such", any(l.startswith("Invalid JSON on home/esp32/bme280") for l in logged))
    check("JSON that isn't an object is named as such",
          any(l.startswith("Payload on home/esp32/bme280 is not a JSON object (list)") for l in logged))
    check("no row stored from bad payloads", rows() == 0)
    deliver("home/esp32/bme280", json.dumps({"device": "home_ping_esp32", "temp_c": 22.0, "humidity": 45.0, "uptime": 5}).encode())
    check("next valid message is still stored", rows() == 1)


# ---- test_issue226_missing_uptime ----
# #226: a payload without uptime is not read as a restart.

def test_issue226_missing_uptime(env):
    import json, sqlite3, types
    import server
    import config, ingest
    server.prepare()

    def mqtt(topic, p):
        ingest.on_message(None, None, types.SimpleNamespace(retain=False, topic=topic, payload=json.dumps(p).encode()))
    db = lambda q: sqlite3.connect(config.DB).execute(q).fetchall()
    restarts = lambda: db("SELECT COUNT(*) FROM events WHERE type = 'RESTART'")[0][0]
    presence = {"device": "hallway_presence_esp32", "presence": False, "radar_connected": True}

    mqtt("home/esp32/bme280", {"device": "home_ping_esp32", "temp_c": 21.0, "humidity": 50.0, "uptime": 5000})
    mqtt("home/esp32/presence", {**presence, "uptime": 5000})
    mqtt("home/esp32/bme280", {"device": "home_ping_esp32", "temp_c": 21.0, "humidity": 50.0})
    mqtt("home/esp32/presence", presence)
    mqtt("home/esp32/presence", {**presence, "uptime": "n/a"})
    check("missing or bad uptime: no RESTART", restarts() == 0)
    check("env row stored with NULL uptime", db("SELECT uptime FROM readings ORDER BY id DESC LIMIT 1")[0][0] is None)
    check("presence row stored with NULL uptime",
          db("SELECT uptime FROM presence_readings ORDER BY id DESC LIMIT 1")[0][0] is None)

    mqtt("home/esp32/bme280", {"device": "home_ping_esp32", "temp_c": 21.0, "humidity": 50.0, "uptime": 10})
    check("a real reboot is still a RESTART", restarts() == 1)


# ---- test_issue228_reset_reason ----
# #228: the node's reset reason is logged with RESTART and returned by /api/restarts.

def test_issue228_reset_reason(env):
    import base64, json, sqlite3, types
    import server
    import config, ingest, api
    server.prepare()

    def mqtt(topic, p):
        ingest.on_message(None, None, types.SimpleNamespace(retain=False, topic=topic, payload=json.dumps(p).encode()))
    def restart_values(device):
        return [v for (v,) in sqlite3.connect(config.DB).execute(
            "SELECT value FROM events WHERE type = 'RESTART' AND device = ? ORDER BY id", (device,))]
    main, hall = "home_ping_esp32", "hallway_presence_esp32"
    presence = {"presence": False, "radar_connected": True}

    # Brownout on the hallway node, seen first on a presence message
    mqtt("home/esp32/presence", {**presence, "device": hall, "uptime": 9000, "reset_reason": 1})
    mqtt("home/esp32/presence", {**presence, "device": hall, "uptime": 4, "reset_reason": 9})
    check("presence: reason in the RESTART event", restart_values(hall) == ["uptime 9000s -> 4s, reason brownout (9)"])

    # Main node: software restart (WiFi timeout / OTA), first seen on the env message
    env = {"device": main, "temp_c": 21.0, "humidity": 50.0}
    mqtt("home/esp32/bme280", {**env, "uptime": 5000, "reset_reason": 1})
    mqtt("home/esp32/bme280", {**env, "uptime": 20, "reset_reason": 3})
    # ...then a node still on the old firmware (no reset_reason), and an unknown code
    mqtt("home/esp32/co2", {"device": main, "co2_ok": False, "uptime": 5000})
    mqtt("home/esp32/co2", {"device": main, "co2_ok": False, "uptime": 30})
    mqtt("home/esp32/co2", {"device": main, "co2_ok": False, "uptime": 5000})
    mqtt("home/esp32/co2", {"device": main, "co2_ok": False, "uptime": 40, "reset_reason": 42})
    check("env/co2: software, none, unknown code", restart_values(main) == [
        "uptime 5000s -> 20s, reason software (3)", "uptime 5000s -> 30s",
        "uptime 5000s -> 40s, reason code (42)"])

    c = api.app.test_client()
    auth = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
    r = c.get("/api/restarts", headers=auth).get_json()
    check("API: hallway last_reason brownout", r[hall]["last_reason"] == "brownout" and r[hall]["last_24h"] == 1)
    check("API: main last_reason from the newest restart", r[main]["last_reason"] == "code" and r[main]["last_24h"] == 3)

    # Newest restart without a reason (old firmware) -> null
    mqtt("home/esp32/co2", {"device": main, "co2_ok": False, "uptime": 5000})
    mqtt("home/esp32/co2", {"device": main, "co2_ok": False, "uptime": 50})
    r = c.get("/api/restarts", headers=auth).get_json()
    check("API: no reason on the newest restart -> null", r[main]["last_reason"] is None)


# ---- test_issue358_presence_bad_field ----
# #358: a bad numeric field in a presence message is 0; the rest of the message (the row, the
# heartbeat) is kept instead of the whole message being dropped.

def test_issue358_presence_bad_field(env):
    import server
    import ingest
    from store import db
    server.prepare()

    def mqtt(raw):
        ingest.on_message(None, None, types.SimpleNamespace(retain=False, topic="home/esp32/presence", payload=raw.encode()))

    def last():
        with db() as conn:
            return conn.execute("SELECT occupied, distance, signal, rssi, uptime FROM presence_readings "
                                "WHERE device = 'hallway_presence_esp32' ORDER BY id DESC LIMIT 1").fetchone()

    def seen():
        with db() as conn:
            return conn.execute("SELECT COUNT(*) FROM devices WHERE device = 'hallway_presence_esp32'").fetchone()[0]

    base = '"device": "hallway_presence_esp32", "presence": true, "moving": true, "uptime": 100'
    mqtt('{%s, "distance": 142, "signal": 37, "rssi": -61}' % base)
    check(f"a good message ({last()})", last() == (1, 142, 37, -61, 100))

    mqtt('{%s, "distance": "far", "signal": {}, "rssi": [1]}' % base)
    check(f"bad fields: 0, the row kept ({last()})", last() == (1, 0, 0, 0, 100) and seen() == 1)

    mqtt('{%s, "distance": Infinity, "signal": NaN, "rssi": -61.6}' % base)
    check(f"Infinity / NaN: 0, a float truncated ({last()})", last() == (1, 0, 0, -61, 100))

    mqtt('{%s, "distance": "120", "uptime": "x"}' % base)
    check(f"a numeric string still counts, a bad uptime is null ({last()})", last() == (1, 120, 0, 0, None))


# ---- test_issue461_ingest_validation ----
# Ingest validation: a value that isn't a number is stored as null (#461), and a device that
# isn't in config.DEVICES is dropped, on the data topics and on the status topic (#462).

def test_issue461_ingest_validation(env):
    import server, api, ingest, alerts, store
    server.prepare()
    pushes = []
    alerts.send_push = lambda title, body, data=None: pushes.append(data["event"]) or True
    c = api.app.test_client()
    auth = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}

    def rows(sql):
        with store.db() as conn:
            return conn.execute(sql).fetchall()

    def raw(topic, payload):
        ingest.on_message(None, None, types.SimpleNamespace(retain=False, topic=topic, payload=payload.encode()))

    def msg(topic, **payload):
        raw(topic, json.dumps(payload))

    # ---- #461: strings, bools and objects are null, the row (uptime) is kept
    msg("home/esp32/bme280", device="home_ping_esp32", temp_c="21.5", humidity=True, pressure={"a": 1}, uptime=10)
    msg("home/esp32/co2", device="home_ping_esp32", co2="900", co2_ok=True, uptime=11)
    got = rows("SELECT temp, humidity, pressure, co2, uptime FROM readings ORDER BY id")
    check("non-numbers stored as null", got == [(None, None, None, None, 10), (None, None, None, None, 11)])
    check("no text in the numeric columns", rows(
        "SELECT COUNT(*) FROM readings WHERE typeof(temp)='text' OR typeof(humidity)='text' "
        "OR typeof(pressure)='text' OR typeof(co2)='text'") == [(0,)])
    check("no push from a non-number", pushes == [])
    check("/api/air still answers", c.get("/api/air", headers=auth).status_code == 200)
    msg("home/esp32/bme280", device="home_ping_esp32", temp_c=21.5, humidity=40, pressure=1010.2, uptime=12)
    check("numbers stored as before", rows(
        "SELECT temp, humidity, pressure FROM readings ORDER BY id DESC LIMIT 1") == [(21.5, 40, 1010.2)])

    # ---- #462: unknown devices
    before = rows("SELECT COUNT(*) FROM readings"), rows("SELECT COUNT(*) FROM events"), rows("SELECT COUNT(*) FROM devices")
    msg("home/esp32/bme280", device="stranger", temp_c=45.0, humidity=99.0, pressure=1010.0, uptime=5)
    msg("home/esp32/presence", device="stranger", presence=True, uptime=5)
    for i in range(20):
        raw(f"home/esp32/made_up_{i}/status", "online")
    raw("home/esp32/home_ping_esp32/status", "x" * 5000)
    after = rows("SELECT COUNT(*) FROM readings"), rows("SELECT COUNT(*) FROM events"), rows("SELECT COUNT(*) FROM devices")
    check("unknown device and bad status: nothing stored", before == after)
    check("unknown device: no push", pushes == [])
    raw("home/esp32/home_ping_esp32/status", "offline")
    check("known device's status still logged", rows(
        "SELECT value FROM events WHERE type='STATUS' ORDER BY id DESC LIMIT 1") == [("offline",)])


# ---- test_co2_range ----
# CO₂ outside the MH-Z19C range is stored as null on its own; the BME280 values in the
# same payload are kept (they come from a different chip).

def test_co2_range(env):
    import server
    import config, ingest
    server.prepare()
    warnings = []

    class _Warn(logging.Handler):
        def emit(self, r): warnings.append(r.getMessage())
    logging.getLogger("ingest").addHandler(_Warn(level=logging.WARNING))

    def mqtt(**payload):
        ingest.on_message(None, None, types.SimpleNamespace(
            retain=False, topic="home/esp32/co2", payload=json.dumps(payload).encode()))

    def last():
        return sqlite3.connect(config.DB).execute(
            "SELECT temp, humidity, co2, co2_ok FROM readings ORDER BY id DESC LIMIT 1").fetchone()

    mqtt(device="home_ping_esp32", co2=50000, co2_ok=True, temp_c=22.0, humidity=45.0)
    check("CO2 out of range: CO2 null, BME values kept", last() == (22.0, 45.0, None, 1))
    check("...with a warning, since the sender called it good", any("implausible CO2 50000" in w for w in warnings))

    warnings.clear()
    mqtt(device="home_ping_esp32", co2=-1, co2_ok=False)
    check("negative CO2 is null too", last()[2] is None)
    check("...but no warning when the sender said co2_ok=false (warm-up)", warnings == [])

    mqtt(device="home_ping_esp32", co2=5000, co2_ok=True)
    check("the range edge is kept", last()[2] == 5000)
    mqtt(device="home_ping_esp32", co2=420, co2_ok=True)
    check("a normal value is kept", last()[2] == 420)


# ---- test_node_merge_env ----
# Node merge transition (#57, #11): the BME280 moved to the CO2 board.
#
# The old main node, its sensor gone but not rebooted, sends 178 °C / 100 % / -121 hPa;
# the CO2 board sends env and CO2 in separate messages as co2_sensor_esp32.

def test_node_merge_env(env, caplog):
    import server, api, ingest, alerts, store
    from support import add_devices
    add_devices('x', 'co2_sensor_esp32', 'old_co2')
    server.prepare()
    pushes = []
    alerts.send_push = lambda title, body, data=None: pushes.append(data["event"]) or True
    c = api.app.test_client()
    auth = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
    get = lambda path: c.get(path, headers=auth).get_json()

    def one(sql):
        with store.db() as conn:
            return conn.execute(sql).fetchone()

    def msg(topic, **payload):
        ingest.on_message(None, None, types.SimpleNamespace(retain=False, topic=topic,
                          payload=json.dumps(payload).encode()))

    # Before the move: a valid reading from the old main node
    msg("home/esp32/bme280", device="home_ping_esp32", temp_c=22.0, humidity=45.0, pressure=1012.0, uptime=600000)

    # The old node's disconnected sensor
    with caplog.at_level(logging.WARNING, logger="ingest"):
        msg("home/esp32/bme280", device="home_ping_esp32", temp_c=178.37, humidity=100.0, pressure=-121.0086, uptime=633535)
    row = one("SELECT temp, humidity, pressure, uptime FROM readings WHERE device='home_ping_esp32' ORDER BY id DESC LIMIT 1")
    check("garbage reading: env values dropped, row (uptime) kept", row == (None, None, None, 633535))
    check("garbage reading: warning logged", any("implausible env reading" in r.getMessage() for r in caplog.records))
    check("garbage reading: no humidity alert", "HUMIDITY_HIGH" not in pushes)
    msg("home/esp32/bme280", device="x", temp_c=21.0, humidity=40.0, pressure=200.0, uptime=5)
    check("one value out of range drops all three",
          one("SELECT temp, humidity FROM readings WHERE device='x'") == (None, None))

    # The CO2 board: env and CO2 in separate messages
    msg("home/esp32/bme280", device="co2_sensor_esp32", temp_c=24.2, humidity=34.3, pressure=1010.3, uptime=180)
    msg("home/esp32/co2", device="co2_sensor_esp32", co2_ok=True, warming=False, err=1, co2=605, uptime=180)
    msg("home/esp32/bme280", device="co2_sensor_esp32", temp_c=24.1, humidity=34.5, pressure=1010.29, uptime=210)

    a = get("/api/latest_all")
    co2node = a["co2_sensor_esp32"]
    check("latest_all: CO2 kept although the newest row is env", co2node["co2"] == 605 and co2node["co2_ok"] is True)
    check("latest_all: env from the newest env row", co2node["temp"] == 24.1 and co2node["pressure"] == 1010.29)
    check("latest_all: own timestamps", co2node["env_ts"] and co2node["co2_ts"] and co2node["ts"] == co2node["env_ts"])
    check("latest_all: old main node keeps its last valid env", a["home_ping_esp32"]["temp"] == 22.0
          and a["home_ping_esp32"]["uptime"] == 633535)

    latest = get("/api/latest")
    check("widget: temperature from the device that has it now", latest["temp"] == 24.1 and latest["humidity"] == 34.5)
    check("widget: that device's online state", latest["online"] is True)

    air = get("/api/air")
    check("air: plausible pressure", air["pressure"] == 1010.29 and air["co2"] == 605)

    hourly = get("/api/hourly")
    check("history: temperature from any device by default", hourly and 22.0 <= hourly[0]["avg_temp"] <= 24.2)
    one = get("/api/hourly?device=home_ping_esp32")
    check("history: ?device= still filters", one and one[0]["avg_temp"] == 22.0)

    # A CO2 node that never sent env (old layout) still works
    msg("home/esp32/co2", device="old_co2", co2_ok=False, warming=True, err=1, uptime=5)
    old = get("/api/latest_all")["old_co2"]
    check("old layout: no env, CO2 flag present", old["temp"] is None and old["env_ts"] is None
          and old["co2"] is None and old["co2_ok"] is False)
