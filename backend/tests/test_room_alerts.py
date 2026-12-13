"""Room alerts: temperature, humidity and pressure pushes, excursions, the baseline, notification settings.

Grouped by behaviour (#505); each section is one former test_issue<N> file, its
docstring kept as a comment.
"""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from support import check, quiet_now


# ---- test_issue12_push_alerts ----
# #12 backend: data-only pushes, failed sends, temp/humidity independent, radar once per outage.
# Imports backend/server.py with Firebase/MQTT stubbed, against a temp DB.

def test_issue12_push_alerts(env):
    import json, sqlite3, types

    import server

    from support import add_devices

    add_devices('fail_node', 'temp_only_node', 'hum_only_node')
    import config, state, store, alerts, ingest
    server.prepare()   # importing does no work (#73)

    m = alerts.messaging
    sent = []        # (kwargs of each Message) for accepted sends


    def fake_message(**kw):
        return kw


    m.Message.side_effect = fake_message
    m.AndroidConfig.side_effect = lambda **kw: ("AndroidConfig", kw)


    def ok_send(msg):
        sent.append(msg)
        return "projects/x/messages/1"


    m.send.side_effect = ok_send


    def mqtt(topic, payload):
        ingest.on_message(None, None, types.SimpleNamespace(retain=False, topic=topic, payload=json.dumps(payload).encode()))


    def events(t):
        con = sqlite3.connect(config.DB)
        rows = con.execute("SELECT type, value FROM events WHERE type = ? ORDER BY id", (t,)).fetchall()
        con.close()
        return rows

    # 1. Data-only format
    mqtt("home/esp32/bme280", {"device": "home_ping_esp32", "temp_c": 22.0, "humidity": 70.0, "uptime": 10})
    msg = sent[-1]
    check("message has no notification block", "notification" not in msg)
    check("title/body/event in data", msg["data"].get("title") == "Humidity Alert" and msg["data"].get("event") == "HUMIDITY_HIGH" and "body" in msg["data"])
    check("all data values are strings", all(isinstance(v, str) for v in msg["data"].values()))
    check("android priority high", msg.get("android") == ("AndroidConfig", {"priority": "high"}))
    check("event logged as sent", events("HUMIDITY_HIGH_ALERT")[-1][1].startswith("sent, "))

    # 2. Temperature alone (no humidity) still alerts; humidity alone too
    n = len(sent)
    mqtt("home/esp32/bme280", {"device": "temp_only_node", "temp_c": 16.5, "uptime": 10})
    check("temp-only message sends TEMP alert", len(sent) == n + 1 and sent[-1]["data"]["event"] == "TEMP")
    mqtt("home/esp32/bme280", {"device": "hum_only_node", "humidity": 20.0, "uptime": 10})
    check("humidity-only message sends HUMIDITY_LOW", sent[-1]["data"]["event"] == "HUMIDITY_LOW")

    # 3. Cooldown 15 min, and a failed send retries after 60 s instead of 15 min
    check("NOTIFICATION_COOLDOWN is 900 s", config.NOTIFICATION_COOLDOWN == 900)
    m.send.side_effect = Exception("FCM down")
    mqtt("home/esp32/bme280", {"device": "fail_node", "temp_c": 15.0, "uptime": 10})
    check("failed send logged as failed", events("TEMP_ALERT")[-1] == ("TEMP_ALERT", "failed, temp=15.0"))
    import time
    left = state.LAST_NOTIFICATION["TEMP_fail_node"] + config.NOTIFICATION_COOLDOWN - time.time()
    check(f"retry scheduled in ~60 s (got {left:.0f} s)", 55 <= left <= 61)
    m.send.side_effect = ok_send
    state.LAST_NOTIFICATION["TEMP_fail_node"] -= 61   # 61 s later
    n = len(sent)
    mqtt("home/esp32/bme280", {"device": "fail_node", "temp_c": 15.0, "uptime": 20})
    check("retried after 60 s and sent", len(sent) == n + 1 and events("TEMP_ALERT")[-1][1].startswith("sent, "))

    # 4. Radar disconnected: once per outage
    def radar(connected):
        mqtt("home/esp32/presence", {"device": "hallway_presence_esp32", "radar_connected": connected,
                                     "presence": False, "stationary": False, "moving": False,
                                     "distance": 0, "signal": 0, "rssi": -60, "uptime": 100})

    def radar_pushes():
        return sum(1 for s in sent if s["data"].get("event") == "RADAR_DISCONNECTED")

    for _ in range(30):
        radar(False)
    check("one push after 30 disconnected messages", radar_pushes() == 1)
    state.LAST_NOTIFICATION["RADAR_hallway_presence_esp32"] = 0   # cooldown long over
    for _ in range(5):
        radar(False)
    check("no repeat while still down, even after the cooldown", radar_pushes() == 1)
    radar(True)
    for _ in range(12):
        radar(False)
    check("new outage after reconnect alerts again", radar_pushes() == 2)

    # 5. Occupancy arrival goes through alert() too
    store.set_state("occupancy_armed", "1") if hasattr(server, "set_state") else None
    con = sqlite3.connect(config.DB); con.execute("UPDATE system_state SET value='1' WHERE key='occupancy_armed'"); con.commit(); con.close()
    mqtt("home/esp32/presence", {"device": "home_ping_esp32", "radar_connected": True, "presence": True,
                                 "stationary": False, "moving": True, "distance": 150, "signal": 60, "rssi": -60, "uptime": 100})
    occ = [s for s in sent if s["data"].get("event") == "OCCUPIED"]
    check("occupancy push sent with data-only format", len(occ) == 1 and occ[0]["data"]["title"] == "Occupancy Alert" and "notification" not in occ[0])
    check("OCCUPANCY_ALERT logged as sent", events("OCCUPANCY_ALERT")[-1][1].startswith("sent, after"))


# ---- test_issue117_alert_once_per_excursion ----
# #117: humidity/temperature alerts once per excursion, with hysteresis.

def test_issue117_alert_once_per_excursion(env):
    import json, types
    import server, alerts, ingest, state, store
    from support import add_devices
    add_devices('other_node')
    server.prepare()

    pushes = []
    ok = [True]
    alerts.send_push = lambda title, body, data=None: pushes.append(data["event"]) or ok[0]
    DEV = "home_ping_esp32"
    def env(**v):
        ingest.on_message(None, None, types.SimpleNamespace(retain=False, topic="home/esp32/bme280",
            payload=json.dumps({"device": DEV, "uptime": 5, **v}).encode()))
    def cooldown_over():
        """Pretend the 15-min cooldown has passed (the flag must hold the alert back on its own)."""
        for k in list(state.LAST_NOTIFICATION):
            state.LAST_NOTIFICATION[k] -= 3600

    # --- humidity high
    env(humidity=70.0)
    check("high: first reading pushes", pushes == ["HUMIDITY_HIGH"])
    check("high: excursion flag set", store.get_state(f"env_alerted:HUMIDITY_{DEV}", "") == "sent:high")
    for h in (71.0, 75.0, 66.0):
        cooldown_over(); env(humidity=h)
    check("still high after the cooldown: no repeat", pushes == ["HUMIDITY_HIGH"])
    cooldown_over(); env(humidity=64.0); env(humidity=66.0)
    check("dip to 64 (inside the 2 % margin) and back: still no repeat", pushes == ["HUMIDITY_HIGH"])
    env(humidity=62.0)
    check("below 63: excursion over, flag cleared", store.get_state(f"env_alerted:HUMIDITY_{DEV}", "") == "")
    import time
    state.LAST_NOTIFICATION[f"HUMIDITY_{DEV}"] = time.time() - 60   # last push 1 min ago
    env(humidity=67.0)
    check("new excursion inside the cooldown: waits for the cooldown", pushes == ["HUMIDITY_HIGH"])
    cooldown_over(); env(humidity=67.0)
    check("new excursion after the cooldown: pushes again", pushes == ["HUMIDITY_HIGH", "HUMIDITY_HIGH"])

    # --- restart keeps the flag
    server.prepare()
    cooldown_over(); env(humidity=70.0)
    check("after a backend restart: still no repeat", pushes.count("HUMIDITY_HIGH") == 2)

    # --- humidity low, and a swing from high straight to low
    pushes.clear(); cooldown_over()
    env(humidity=20.0)
    check("high -> low: the low alert pushes", pushes == ["HUMIDITY_LOW"] and store.get_state(f"env_alerted:HUMIDITY_{DEV}", "") == "sent:low")
    cooldown_over(); env(humidity=26.0); env(humidity=22.0)
    check("26 (inside the margin) and back: no repeat", pushes == ["HUMIDITY_LOW"])
    env(humidity=28.0)
    check("above 27: low excursion over", store.get_state(f"env_alerted:HUMIDITY_{DEV}", "") == "")

    # --- temperature
    pushes.clear()
    env(temp_c=17.0)
    check("cold: pushes once", pushes == ["TEMP"])
    cooldown_over(); env(temp_c=16.0); cooldown_over(); env(temp_c=18.3)
    cooldown_over(); env(temp_c=17.5)
    check("stays cold / 18.3 (inside the 0.5 margin): no repeat", pushes == ["TEMP"])
    env(temp_c=18.6)
    check("above 18.5: excursion over", store.get_state(f"env_alerted:TEMP_{DEV}", "") == "")
    cooldown_over(); env(temp_c=17.9)
    check("cold again: new push", pushes == ["TEMP", "TEMP"])

    # --- a failed send sets no flag, so the 60 s retry still alerts
    pushes.clear(); env(temp_c=20.0); state.LAST_NOTIFICATION.clear()
    ok[0] = False
    env(humidity=80.0)
    check("failed send: no flag", store.get_state(f"env_alerted:HUMIDITY_{DEV}", "") == "")
    ok[0] = True
    for k in list(state.LAST_NOTIFICATION): state.LAST_NOTIFICATION[k] -= 61
    env(humidity=80.0)
    check("retry after 60 s pushes and sets the flag", pushes == ["HUMIDITY_HIGH", "HUMIDITY_HIGH"]
          and store.get_state(f"env_alerted:HUMIDITY_{DEV}", "") == "sent:high")

    # --- devices are independent
    pushes.clear()
    ingest.on_message(None, None, types.SimpleNamespace(retain=False, topic="home/esp32/bme280",
        payload=json.dumps({"device": "other_node", "humidity": 80.0, "uptime": 5}).encode()))
    check("another device has its own excursion", pushes == ["HUMIDITY_HIGH"])


# ---- test_issue305_excursion ----
# #305: one helper for once-per-excursion alerts (alerts.Excursion), and the one-time
# conversion of the old state values.

def test_issue305_excursion(env):
    import server
    import alerts, state, store, schema
    server.prepare()

    m = alerts.messaging
    m.Message = lambda **kw: kw
    pushes, fail = [], []
    def send(msg):
        if fail:
            raise RuntimeError("FCM down")
        pushes.append((msg["data"]["title"], msg["data"].get("band", "")))
        return "id"
    m.send.side_effect = send

    def events(event_type):
        with store.db() as conn:
            return [r[0] for r in conn.execute(
                "SELECT value FROM events WHERE type = ? ORDER BY id", (event_type,))]

    ex = alerts.Excursion("test:x", "nodes", "dev", {"event": "X", "device": "dev"})

    # --- once per excursion, the end replaces it
    check("start pushes", ex.start("X_ON", "d1", "On", "b") == "sent" and pushes == [("On", "")])
    check("saved as sent", store.get_state("test:x") == "sent" and ex.current() == ("sent", None))
    check("again: nothing", ex.start("X_ON", "d2", "On", "b") is None and len(pushes) == 1)
    check("end pushes", ex.end("X_OFF", "d3", "Off", "b") is True and pushes[-1] == ("Off", ""))
    check("cleared", store.get_state("test:x") == "" and ex.end("X_OFF", "d", "Off", "b") is False)

    # --- a failed start isn't saved and is tried again
    fail.append(1)
    check("failed: not saved", ex.start("X_ON", "d4", "On", "b") is None and ex.current() == (None, None))
    fail.clear()
    check("retried", ex.start("X_ON", "d5", "On", "b") == "sent")
    ex.end()
    check("end without an event: no push", len(pushes) == 3 and ex.current() == (None, None))

    # --- bands: another band is a new excursion
    check("high", ex.start("X_ON", "h", "High", "b", band="high") == "sent" and store.get_state("test:x") == "sent:high")
    check("high again: nothing", ex.start("X_ON", "h", "High", "b", band="high") is None)
    check("low: pushed", ex.start("X_ON", "l", "Low", "b", band="low") == "sent" and ex.current() == ("sent", "low"))

    # --- muted: saved, the end only logged
    ex.end()
    store.set_state("notify:nodes", "0")
    check("muted start", ex.start("X_ON", "m", "On", "b") == "muted" and store.get_state("test:x") == "muted")
    store.set_state("notify:nodes", "1")
    n = len(pushes)
    ex.end("X_OFF", "back", "Off", "b")
    check("muted end: no push, logged", len(pushes) == n and events("X_OFF")[-1] == "no push (alert was muted), back")

    # --- postponed by quiet hours: not saved, pushed after them
    quiet = alerts.Excursion("test:q", "nodes", "dev", {"event": "Q", "device": "dev"}, postpone_quiet=True)
    quiet_now()
    check("quiet hours: held back", quiet.start("Q_ON", "q", "Q", "b") is None and quiet.current() == (None, None))
    store.set_state("quiet_hours", "0")
    check("after them: pushed", quiet.start("Q_ON", "q", "Q", "b") == "sent")

    # --- cooldown key: one start per NOTIFICATION_COOLDOWN, also across excursions
    cool = alerts.Excursion("test:c", "nodes", "dev", {"event": "C", "device": "dev"}, cooldown_key="C_dev")
    check("first start", cool.start("C_ON", "c", "C", "b") == "sent")
    cool.end()
    check("within the cooldown: held", cool.start("C_ON", "c", "C", "b") is None)
    state.LAST_NOTIFICATION["C_dev"] = 0
    check("after it: pushed", cool.start("C_ON", "c", "C", "b") == "sent")

    # --- the old values are converted at startup
    old = {"watchdog:backup": "1", "watchdog:disk": "0", "sensor_silent:n:env": "m",
           "node_offline:n": "1", "node_offline:k": "m", "env_alerted:HUMIDITY_n": "high",
           "env_alerted:TEMP_n": "low", "env_alerted:PRESSURE": "falling", "baseline_alerted:temp": "sent"}
    for k, v in old.items():
        store.set_state(k, v)
    store.set_state("schema_version", "3")   # before the #305 migration (#306)
    schema.init_db()
    schema.init_db()   # twice: runs once
    got = {k: store.get_state(k) for k in old}
    check(f"converted ({got})", got == {
        "watchdog:backup": "sent", "watchdog:disk": "", "sensor_silent:n:env": "muted",
        "node_offline:n": "sent", "node_offline:k": "muted", "env_alerted:HUMIDITY_n": "sent:high",
        "env_alerted:TEMP_n": "sent:low", "env_alerted:PRESSURE": "sent:falling", "baseline_alerted:temp": "sent"})
    check("node_offline loads", store.load_alert_state()[2] == {"n": True, "k": False})


# ---- test_issue237_pressure_alert ----
# #237: push when the pressure falls fast (3 h change of the hourly averages).

def test_issue237_pressure_alert(env):
    import sqlite3
    from datetime import datetime, timedelta
    import server
    import config, state, store, alerts, ingest
    server.prepare()
    m = alerts.messaging

    def pushes():
        out = [c.kwargs["notification"].body if c.kwargs.get("notification") else c.kwargs["data"]
               for c in m.Message.call_args_list if c.kwargs.get("data", {}).get("event") == "PRESSURE"]
        m.Message.reset_mock()
        return out

    base = datetime(2026, 10, 19, 6)   # UTC

    def hours(*values):
        """hourly rows from base on, one per value (None = no pressure that hour)."""
        conn = sqlite3.connect(config.DB)
        conn.execute("DELETE FROM hourly")
        for i, v in enumerate(values):
            conn.execute("INSERT INTO hourly (hour, pressure_avg) VALUES (?, ?)",
                         ((base + timedelta(hours=i)).strftime("%Y-%m-%d %H:00:00"), v))
        conn.commit()
        # "now" is just after the last hour completed
        return base + timedelta(hours=len(values), minutes=5)

    def run(*values):
        state.LAST_NOTIFICATION.pop("PRESSURE", None)   # cooldown tested separately
        ingest.check_pressure(hours(*values))
        return pushes()

    check("no data: nothing", run() == [] and ingest.pressure_change(base) is None)
    check("fewer than 3 h of data: nothing", run(1015, 1014, 1013) == [])
    check("steady / slow fall: nothing", run(1015, 1014.5, 1014, 1013.5, 1013) == [])

    p = run(1015, 1015, 1014, 1013, 1011.5)   # newest 1011.5 vs 3 h before 1015 = -3.5
    check("-3.5 hPa in 3 h: one push", len(p) == 1)
    check("change from the newest hour vs 3 h before",
          abs(ingest.pressure_change(base + timedelta(hours=5)) - -3.5) < 1e-9)
    check("once per excursion", run(1015, 1015, 1014, 1013, 1011.5, 1010) == [])
    check("-2.5 (inside the hysteresis): still the same excursion",
          run(1015, 1014, 1013, 1012.5, 1011.5) == [] and store.get_state("env_alerted:PRESSURE") == "sent:falling")
    check("back above -2.0: excursion over", run(1012, 1012, 1012, 1012, 1011) == []
          and store.get_state("env_alerted:PRESSURE", "") == "")
    check("a second fall alerts again", len(run(1015, 1015, 1014, 1013, 1011)) == 1)

    # Gaps and stale data
    store.set_state("env_alerted:PRESSURE", "")
    check("the hour 3 h before has no pressure: nothing", run(1015, None, 1014, 1013, 1011) == [])
    ingest.check_pressure(hours(1015, 1015, 1014, 1013, 1011) + timedelta(hours=3))
    check("newest hour is old (node down): nothing", pushes() == [])

    # Muted by its own switch and by quiet hours (treated as sent: no push later in the excursion)
    store.set_state("notify:pressure", "0")
    check("switch off: no push", run(1015, 1015, 1014, 1013, 1011) == [] and store.get_state("env_alerted:PRESSURE") == "muted:falling")
    store.set_state("notify:pressure", "1")
    check("...and none once it's back on, same excursion", run(1015, 1015, 1014, 1013, 1011) == [])
    store.set_state("env_alerted:PRESSURE", "")
    quiet_now()
    check("quiet hours: muted", run(1015, 1015, 1014, 1013, 1011) == [])
    store.set_state("quiet_hours", "0")

    # Cooldown: a new excursion right after the last push waits
    store.set_state("env_alerted:PRESSURE", "")
    run(1015, 1015, 1014, 1013, 1011)
    store.set_state("env_alerted:PRESSURE", "")
    ingest.check_pressure(hours(1015, 1015, 1014, 1013, 1011))
    check("cooldown after a push", pushes() == [])

    check("the switch is a notification kind", "pressure" in config.NOTIFY_KINDS)


# ---- test_issue297_baseline ----
# #297: the baseline alert checks each new hour once, against the same hour of the day over
# 28 days; two unusual hours in a row push, back under |z| 2 pushes "Back to normal".

def test_issue297_baseline(env):
    import server
    import alerts, baseline
    from store import db, get_state, set_state, utcnow
    server.prepare()

    m = alerts.messaging
    m.Message = lambda **kw: kw
    pushes = []

    def accept(msg):
        pushes.append(msg["data"])
        return "id"
    m.send.side_effect = accept

    hour0 = utcnow().replace(minute=0, second=0, microsecond=0)
    h = lambda ago: (hour0 - timedelta(hours=ago)).strftime("%Y-%m-%d %H:%M:%S")

    def put(ago, temp, humidity=45.0, co2=600):
        with db() as conn:
            conn.execute("INSERT OR REPLACE INTO hourly (hour, temp_avg, humidity_avg, co2_avg) VALUES (?, ?, ?, ?)",
                         (h(ago), temp, humidity, co2))

    # --- too little history: nothing, however far off
    put(30, 22.0)
    put(2, 35.0)
    check("too little history: not checked", baseline.check_baseline() == {})

    # 28 days of steady history at every hour (21.5..22.5 °C)
    for day in range(1, 29):
        for hr in range(24):
            put(day * 24 + hr, 21.5 + (day % 3) * 0.5)
    with db() as conn:
        conn.execute("DELETE FROM system_state WHERE key LIKE 'baseline%'")

    put(2, 30.0)
    z = baseline.check_baseline()
    check(f"unusual hour scored (z={z})", z.get("temp", 0) > baseline.BASELINE_Z)
    check("one unusual hour: no push yet", pushes == [])
    check("humidity normal", abs(z["humidity"]) < 1)
    check("CO2 not checked (#528)", "co2" not in z)
    check("same hour again: not checked twice", baseline.check_baseline() == {}
          and get_state("baseline_count:temp") == "1")

    put(1, 30.0)
    baseline.check_baseline()
    check(f"second hour in a row: pushed ({pushes})", pushes == [{
        "title": "Unusual reading", "event": "BASELINE", "device": "temp",
        "body": "Temperature is unusually high for this time of day: 30.0 °C (usually 22.0)"}])
    check("excursion saved as sent", get_state("baseline_alerted:temp") == "sent")

    put(0, 23.0)   # back within |z| 2
    baseline.check_baseline()
    check("back to normal pushed", len(pushes) == 2 and pushes[1]["body"].startswith("Temperature is back to normal")
          and get_state("baseline_alerted:temp") == "")

    # --- a failed push is retried on the next hour
    with db() as conn:
        conn.execute("DELETE FROM system_state WHERE key LIKE 'baseline%'")
        conn.execute("DELETE FROM hourly WHERE hour >= ?", (h(2),))
    put(2, 30.0); baseline.check_baseline()
    m.send.side_effect = Exception("FCM down")
    put(1, 30.0); baseline.check_baseline()
    check("failed push: excursion not saved", get_state("baseline_alerted:temp", "") in ("", None))
    m.send.side_effect = accept
    put(0, 30.0); baseline.check_baseline()
    check("retried on the next hour", len(pushes) == 3 and get_state("baseline_alerted:temp") == "sent")

    # --- a muted excursion ends without "Back to normal"
    with db() as conn:
        conn.execute("DELETE FROM system_state WHERE key LIKE 'baseline%'")
        conn.execute("DELETE FROM hourly WHERE hour >= ?", (h(2),))
    set_state("notify:baseline", "0")
    put(2, 30.0); baseline.check_baseline()
    put(1, 30.0); baseline.check_baseline()
    check("switched off: muted", get_state("baseline_alerted:temp") == "muted" and len(pushes) == 3)
    set_state("notify:baseline", "1")
    put(0, 22.0); baseline.check_baseline()
    check("muted excursion ends quietly", len(pushes) == 3 and get_state("baseline_alerted:temp") == "")

    # --- an old newest hour (node down) isn't checked
    with db() as conn:
        conn.execute("DELETE FROM hourly WHERE hour >= ?", (h(5),))
        conn.execute("DELETE FROM system_state WHERE key = 'baseline_last_hour'")
    put(5, 40.0)
    check("stale hour skipped", baseline.check_baseline() == {})


# ---- test_issue302_baseline_local_hours ----
# #302: the baseline compares the same local hour (a DST change doesn't shift the household's
# rhythm), and "2 hours in a row" means two consecutive hours.

BUDAPEST = ZoneInfo("Europe/Budapest")   # the tests run in this zone (conftest), like the server


def test_issue302_baseline_local_hours(env):
    import server
    import alerts, baseline
    from store import db, get_state
    server.prepare()

    m = alerts.messaging
    m.Message = lambda **kw: kw
    pushes = []
    m.send.side_effect = lambda msg: pushes.append(msg["data"]) or "id"

    fixed_now = datetime(2026, 11, 7, 6, 30)   # UTC; CET since the 2026-10-25 switch
    baseline.utcnow = lambda: fixed_now
    fmt = lambda dt: dt.strftime("%Y-%m-%d %H:00:00")
    local_hour = lambda dt: dt.replace(tzinfo=timezone.utc).astimezone(BUDAPEST).hour

    def put(dt, temp):
        with db() as conn:
            conn.execute("INSERT OR REPLACE INTO hourly (hour, temp_avg) VALUES (?, ?)", (fmt(dt), temp))

    def reset():
        with db() as conn:
            conn.execute("DELETE FROM hourly")
            conn.execute("DELETE FROM system_state WHERE key LIKE 'baseline%'")

    # --- 28 days with a morning routine at 06:00 local: 30 °C then, 20 °C otherwise.
    # Before the switch 06:00 local was 04:00 UTC, after it 05:00 UTC.
    newest = datetime(2026, 11, 7, 5)          # 06:00 local
    t = newest - timedelta(days=28)
    while t < newest:
        put(t, 30.0 if local_hour(t) == 6 else 20.0)
        t += timedelta(hours=1)
    put(newest, 30.0)
    z = baseline.check_baseline()
    check(f"same local hour across the DST change: normal (z={z})", abs(z["temp"]) < 1)

    # --- two unusual hours with a gap between them aren't "in a row"
    reset()
    steady = datetime(2026, 11, 7, 3)
    for day in range(1, 29):
        for hr in range(24):
            put(steady - timedelta(days=day, hours=hr), 21.0 + (day % 3) * 0.5)
    put(steady, 30.0)                          # 03:00 UTC unusual
    baseline.check_baseline()
    put(steady + timedelta(hours=2), 30.0)     # 04:00 missing (node down), 05:00 unusual
    baseline.check_baseline()
    check("gap: counted from 1 again, no push", pushes == [] and get_state("baseline_count:temp") == "1")
    put(steady + timedelta(hours=3), 30.0)     # 06:00 unusual, right after 05:00
    fixed_now = datetime(2026, 11, 7, 7, 30)
    baseline.check_baseline()
    check("then two in a row: pushed", len(pushes) == 1 and pushes[0]["event"] == "BASELINE")
    with db() as conn:
        detail = conn.execute("SELECT value FROM events WHERE type = 'BASELINE_DEVIATION' "
                              "ORDER BY id DESC LIMIT 1").fetchone()[0]
    check(f"detail in local time ({detail})", "at 07:00," in detail)   # 06:00 UTC


# ---- test_issue82_notification_settings ----
# #82 notification settings: per-kind switches, quiet hours, API, node offline/online pairing.

def test_issue82_notification_settings(env):
    import json, base64, sqlite3, types
    from datetime import datetime, timedelta, timezone
    import server
    import config, state, store, alerts, nodes, ingest, api, schema
    server.prepare()   # importing does no work (#73)
    pushes = []
    alerts.send_push = lambda title, body, data=None: pushes.append(data.get("event")) or True
    db = lambda: sqlite3.connect(config.DB)
    last_event = lambda t: (db().execute("SELECT value FROM events WHERE type=? ORDER BY id DESC LIMIT 1", (t,)).fetchone() or [None])[0]
    c = api.app.test_client(); A = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
    get = lambda: c.get("/api/notification_settings", headers=A).get_json()
    post = lambda body: c.post("/api/notification_settings", headers=A, json=body)
    mqtt = lambda topic, p: ingest.on_message(None, None, types.SimpleNamespace(retain=False, topic=topic, payload=json.dumps(p).encode()))
    def reset():
        """A fresh excursion: no pushes, no cooldowns, no humidity/temperature excursion flags (#117)."""
        pushes.clear(); state.LAST_NOTIFICATION.clear()
        con = db(); con.execute("DELETE FROM system_state WHERE key LIKE 'env_alerted:%'"); con.commit(); con.close()

    # --- API
    d = get()
    check("defaults: all on, quiet off 22:00-07:00", d == {"humidity": True, "temperature": True, "radar": True, "nodes": True, "pressure": True, "air": True, "baseline": True, "fridge": True, "weekly": True,
                                                           "quiet_hours": {"enabled": False, "start": "22:00", "end": "07:00"}})
    r = post({"humidity": False, "quiet_hours": {"start": "23:30"}})
    check("partial POST returns full settings", r.status_code == 200 and r.get_json()["humidity"] is False and r.get_json()["quiet_hours"]["start"] == "23:30" and r.get_json()["temperature"] is True)
    check("settings change logged", "notify:humidity=0" in (last_event("NOTIFICATION_SETTINGS") or ""))
    for bad in [{"humidity": "no"}, {"quiet_hours": {"start": "24:00"}}, {"quiet_hours": {"end": "7:00"}}, {"quiet_hours": []},
                {"quiet_hours": {"enabled": 1}}]:
        r = post(bad); check(f"400 for {bad}", r.status_code == 400 and "error" in r.get_json())
    r = post({"temperature": False, "quiet_hours": {"start": "bad"}})
    check("invalid body writes nothing", get()["temperature"] is True)
    check("no auth -> 401", c.get("/api/notification_settings").status_code == 401)
    check("non-object body -> 400", c.post("/api/notification_settings", headers=A, data="[]", content_type="application/json").status_code == 400)

    # --- switches
    reset()
    mqtt("home/esp32/bme280", {"device": "home_ping_esp32", "temp_c": 15.0, "humidity": 80.0, "uptime": 5})
    check("humidity off: no humidity push, temp push sent", pushes == ["TEMP"])
    check("muted alert logged", (last_event("HUMIDITY_HIGH_ALERT") or "").startswith("muted (off)"))
    check("muted alert sets cooldown", "HUMIDITY_home_ping_esp32" in state.LAST_NOTIFICATION)
    post({"humidity": True}); pushes.clear(); state.LAST_NOTIFICATION.clear()
    mqtt("home/esp32/bme280", {"device": "home_ping_esp32", "temp_c": 15.0, "humidity": 80.0, "uptime": 6})
    check("humidity back on mid-excursion: the muted excursion stays handled (#117)", pushes == [])
    reset()
    mqtt("home/esp32/bme280", {"device": "home_ping_esp32", "temp_c": 15.0, "humidity": 80.0, "uptime": 6})
    check("humidity back on: both push", sorted(pushes) == ["HUMIDITY_HIGH", "TEMP"])

    # --- quiet hours (window crossing midnight, and same-day window)
    post({"quiet_hours": {"enabled": True, "start": "22:00", "end": "07:00"}})
    at = lambda hm: datetime(2026, 10, 15, int(hm[:2]), int(hm[3:]))
    check("22:00-07:00: 23:15 quiet, 06:59 quiet, 07:00 not, 21:59 not",
          alerts.in_quiet_hours(at("23:15")) and alerts.in_quiet_hours(at("06:59")) and not alerts.in_quiet_hours(at("07:00")) and not alerts.in_quiet_hours(at("21:59")))
    post({"quiet_hours": {"start": "13:00", "end": "15:00"}})
    check("13:00-15:00: 14:00 quiet, 15:00 and 12:00 not",
          alerts.in_quiet_hours(at("14:00")) and not alerts.in_quiet_hours(at("15:00")) and not alerts.in_quiet_hours(at("12:00")))
    post({"quiet_hours": {"enabled": False}})
    check("disabled: never quiet", not alerts.in_quiet_hours(at("14:00")))

    # Quiet now: a window around the current local time
    now = datetime.now()
    post({"quiet_hours": {"enabled": True, "start": (now - timedelta(hours=1)).strftime("%H:%M"), "end": (now + timedelta(hours=1)).strftime("%H:%M")}})
    reset()
    mqtt("home/esp32/bme280", {"device": "home_ping_esp32", "temp_c": 15.0, "humidity": 80.0, "uptime": 7})
    check("quiet hours: env alerts muted", pushes == [] and (last_event("TEMP_ALERT") or "").startswith("muted (quiet hours)"))

    # Occupancy alert ignores quiet hours
    store.set_state("occupancy_armed", "1")
    db_ = db(); db_.execute("DELETE FROM presence_readings"); db_.commit(); db_.close()
    pres = lambda dev, moving: mqtt("home/esp32/presence", {"device": dev, "radar_connected": True, "presence": moving, "stationary": False,
                                                           "moving": moving, "distance": 100, "signal": 50, "rssi": -60, "uptime": 100})
    pres("home_ping_esp32", False); pres("home_ping_esp32", True)
    check("occupancy alert still pushes during quiet hours", "OCCUPIED" in pushes)

    # Radar alert muted in quiet hours, once per outage
    reset()
    for _ in range(12):
        mqtt("home/esp32/presence", {"device": "hallway_presence_esp32", "radar_connected": False, "presence": False, "uptime": 100})
    check("radar alert muted, outage marked handled", pushes == [] and "hallway_presence_esp32" in state.RADAR_ALERTED
          and (last_event("RADAR_DISCONNECTED") or "").startswith("muted"))

    # --- nodes: quiet hours postpone the offline push (#350); the switch off mutes it
    state.STARTED_AT = 0
    old = (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S")
    def make_stale(dev):
        con = db(); con.execute("INSERT OR REPLACE INTO devices (device, last_seen) VALUES (?, ?)", (dev, old)); con.commit(); con.close()
    reset(); make_stale("nodeA"); nodes.check_nodes()
    check("quiet: offline held back, not handled yet", pushes == [] and "nodeA" not in state.NODE_OFFLINE
          and store.get_state("node_offline:nodeA", "") == "" and last_event("NODE_OFFLINE") is None)
    nodes.check_nodes()
    check("quiet: still held back on the next check", pushes == [])
    post({"quiet_hours": {"enabled": False}})
    nodes.check_nodes()
    check("quiet hours over, still offline: pushed", pushes == ["NODE_STATUS"] and store.get_state("node_offline:nodeA") == "sent")
    nodes.touch_device("nodeA")
    check("...and its back-online push", pushes == ["NODE_STATUS", "NODE_STATUS"] and "nodeA" not in state.NODE_OFFLINE)
    # Offline and back within quiet hours: nothing at all
    post({"quiet_hours": {"enabled": True}})
    reset(); state.LAST_NOTIFICATION.clear(); make_stale("nodeD"); nodes.check_nodes()
    nodes.touch_device("nodeD")
    post({"quiet_hours": {"enabled": False}})
    nodes.check_nodes()
    events = db().execute("SELECT COUNT(*) FROM events WHERE device = 'nodeD'").fetchone()[0]
    check("offline and back during quiet hours: no push, nothing logged", pushes == [] and events == 0
          and "nodeD" not in state.NODE_OFFLINE)
    # Muted by the switch: handled, survives a restart, the back-online one only logged
    post({"nodes": False}); reset(); make_stale("nodeA"); nodes.check_nodes()
    check("nodes off: offline muted, recorded as 'muted'", pushes == [] and state.NODE_OFFLINE.get("nodeA") is False and store.get_state("node_offline:nodeA") == "muted")
    check("muted state survives restart", store.load_alert_state()[2].get("nodeA") is False)
    post({"nodes": True})
    nodes.touch_device("nodeA")
    check("back online after muted offline: no push, logged", pushes == [] and "nodeA" not in state.NODE_OFFLINE
          and "muted" in (last_event("NODE_ONLINE") or ""))
    reset(); make_stale("nodeB"); nodes.check_nodes()
    check("offline push sent, recorded as 'sent'", pushes == ["NODE_STATUS"] and store.get_state("node_offline:nodeB") == "sent")
    nodes.touch_device("nodeB")
    check("back online push sent", pushes == ["NODE_STATUS", "NODE_STATUS"] and store.get_state("node_offline:nodeB") in ("", "0"))
    post({"nodes": False}); reset(); state.LAST_NOTIFICATION.clear(); make_stale("nodeC"); nodes.check_nodes()
    check("nodes off: offline muted (off)", pushes == [] and (last_event("NODE_OFFLINE") or "").startswith("muted (off)"))
    # a legacy '1' value is converted at startup (#305) and loads as pushed
    store.set_state("node_offline:legacy", "1")
    store.set_state("schema_version", "3")   # before the #305 migration
    schema.init_db()
    check("legacy node_offline '1' loads as pushed", store.load_alert_state()[2].get("legacy") is True)
