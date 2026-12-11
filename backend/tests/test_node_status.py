"""Nodes: the registry, online/offline and "Home offline" pushes, a silent sensor on a live node.

Grouped by behaviour (#505); each section is one former test_issue<N> file, its
docstring kept as a comment.
"""
import base64
import sqlite3
import time
import types

from support import check, quiet_now


# ---- test_issue13_node_status ----
# #13: status topic, node offline / back online pushes, persisted across restarts.

def test_issue13_node_status(env):
    import json, sqlite3, types, time
    errors = []
    import logging
    class _Errors(logging.Handler):   # MQTT handler errors are logged since #66
        def emit(self, r): errors.append(r.getMessage())
    logging.getLogger("ingest").addHandler(_Errors(level=logging.ERROR))
    import server
    from support import add_devices
    add_devices('co2_sensor_esp32')
    import config, state, store, alerts, nodes, ingest
    server.prepare()   # importing does no work (#73)
    m = alerts.messaging
    def status_pushes():
        return [c.kwargs["data"]["status"] for c in m.Message.call_args_list if c.kwargs.get("data", {}).get("event") == "NODE_STATUS"]
    def mqtt(topic, payload, retain=False):
        raw = payload if isinstance(payload, str) else json.dumps(payload)
        ingest.on_message(None, None, types.SimpleNamespace(retain=retain, topic=topic, payload=raw.encode()))
    db = lambda: sqlite3.connect(config.DB)
    def set_seen(dev, ago_s):
        con = db(); con.execute("INSERT OR REPLACE INTO devices VALUES (?, datetime('now',?))", (dev, f"-{ago_s} seconds")); con.commit(); con.close()
    def restart():
        nonlocal server, m
        server.prepare(); m = alerts.messaging; m.Message.reset_mock(); m.send.reset_mock()
    def past_grace(): state.STARTED_AT = time.time() - config.NODE_OFFLINE_ALERT_SECONDS - 1

    # status topic
    mqtt("home/esp32/co2_sensor_esp32/status", "online")
    check("status 'online': no MQTT error (not parsed as JSON)", not errors)
    check("status 'online': logged as STATUS event", db().execute("SELECT value FROM events WHERE type='STATUS'").fetchall() == [("online",)])
    check("status 'online': counts as a sign of life", db().execute("SELECT COUNT(*) FROM devices WHERE device='co2_sensor_esp32'").fetchone()[0] == 1)
    check("status: no readings row", db().execute("SELECT COUNT(*) FROM readings").fetchone()[0] == 0)
    set_seen("co2_sensor_esp32", 600)
    mqtt("home/esp32/co2_sensor_esp32/status", "offline")
    check("status 'offline' (last will): last_seen not refreshed", db().execute(
        "SELECT last_seen < datetime('now','-500 seconds') FROM devices WHERE device='co2_sensor_esp32'").fetchone()[0] == 1)
    mqtt("home/esp32/co2_sensor_esp32/status", "offline", retain=True)
    check("retained status replay skipped", db().execute("SELECT COUNT(*) FROM events WHERE type='STATUS'").fetchone()[0] == 2)

    # offline detection
    set_seen("home_ping_esp32", 400)       # > 300 s
    set_seen("hallway_presence_esp32", 60) # fine
    nodes.check_nodes()
    check("startup grace: no push right after a restart", status_pushes() == [])
    past_grace(); nodes.check_nodes()
    pushed = status_pushes()
    check("offline push for the 2 silent nodes only", sorted(pushed) == ["offline", "offline"] and "hallway_presence_esp32" not in state.NODE_OFFLINE)
    check("offline flag persisted", store.get_state("node_offline:home_ping_esp32") == "sent")
    nodes.check_nodes()
    check("no repeat while still offline", len(status_pushes()) == 2)
    restart(); past_grace()
    check("after restart: offline flags loaded", {"home_ping_esp32", "co2_sensor_esp32"} <= state.NODE_OFFLINE.keys())
    nodes.check_nodes()
    check("after restart: no repeat push", len(status_pushes()) == 0)   # new mock after reload

    # back online
    mqtt("home/esp32/bme280", {"device": "home_ping_esp32", "temp_c": 22.0, "humidity": 45.0, "uptime": 5})
    check("data again -> 'online' push", status_pushes() == ["online"])
    check("flag cleared", "home_ping_esp32" not in state.NODE_OFFLINE and store.get_state("node_offline:home_ping_esp32") in ("", "0"))
    data = [c.kwargs["data"] for c in m.Message.call_args_list][-1]
    check("online push uses the same event/device as offline (same app slot)", data["event"] == "NODE_STATUS" and data["device"] == "home_ping_esp32")
    check("events logged", {r[0] for r in db().execute("SELECT type FROM events WHERE type LIKE 'NODE_%'")} == {"NODE_OFFLINE", "NODE_ONLINE"})

    # failed offline push is retried after 60 s, not lost
    set_seen("eink_test", 400)
    m.send.side_effect = Exception("FCM down"); nodes.check_nodes(); m.send.side_effect = None
    check("failed offline push: flag not set", "eink_test" not in state.NODE_OFFLINE)
    nodes.check_nodes()
    check("...not retried immediately", "eink_test" not in state.NODE_OFFLINE)
    alerts.set_cooldown("NODE_eink_test", time.time() - config.NOTIFICATION_COOLDOWN - 1)
    nodes.check_nodes()
    check("...retried after the retry window", "eink_test" in state.NODE_OFFLINE)
    check("no MQTT errors overall", not errors)


# ---- test_home_offline ----
# #476: one "Home offline" push when every node is silent; no node check while the backend
# has lost the broker.

def test_home_offline(env):
    import server
    import config, state, store, alerts, nodes, ingest
    server.prepare()
    m = alerts.messaging
    limit = config.NODE_OFFLINE_ALERT_SECONDS
    a, b, c = list(config.DEVICES)[:3]

    def pushes():
        return [(x.kwargs["data"]["device"], x.kwargs["data"]["status"]) for x in m.Message.call_args_list
                if x.kwargs.get("data", {}).get("event") == "NODE_STATUS"]

    def seen(**ago):
        con = sqlite3.connect(config.DB)
        for dev, s in ago.items():
            con.execute("INSERT OR REPLACE INTO devices VALUES (?, datetime('now',?))", (dev, f"-{s} seconds"))
        con.commit(); con.close()

    def message(dev):
        ingest.on_message(None, None, types.SimpleNamespace(
            retain=False, topic=f"home/esp32/{dev}/status", payload=b"online"))

    def past_wait():
        state.STARTED_AT = time.time() - limit - 1
        state.NODES_RESUMED_AT = 0.0

    def cooldown_over(dev):   # a second outage within 15 min waits for the cooldown, like a node's
        alerts.set_cooldown(f"NODE_{dev}", time.time() - config.NOTIFICATION_COOLDOWN - 1)

    past_wait()

    # One node over the limit while the others have been silent for a while too: wait for them
    seen(**{a: limit + 10, b: limit - 20, c: limit - 60})
    nodes.check_nodes()
    check("a node over the limit waits while every other node is silent too", pushes() == [])

    # All over the limit: one push, not three
    seen(**{a: limit + 100, b: limit + 70, c: limit + 30})
    nodes.check_nodes(); nodes.check_nodes()
    check("every node silent: one 'Home offline' push", pushes() == [("home", "offline")])
    check("...no node marked offline on its own", not state.NODE_OFFLINE)
    check("...persisted", store.get_state("home_offline") == "sent")

    # A restart during the outage: no second push
    server.prepare(); m = alerts.messaging; m.Message.reset_mock(); past_wait()
    check("after a restart: still a home outage", state.HOME_OFFLINE)
    nodes.check_nodes()
    check("after a restart: no repeat", pushes() == [])

    # The first message ends it; the nodes not back yet get time
    message(b)
    check("first message: one 'Home back online'", pushes() == [("home", "online")])
    check("...state cleared", not state.HOME_OFFLINE and store.get_state("home_offline") == "")
    nodes.check_nodes()
    check("the other nodes get the limit's time to come back", pushes() == [("home", "online")])
    past_wait(); message(c)
    nodes.check_nodes()
    check("a node still silent after that is pushed on its own", pushes()[1:] == [(a, "offline")])
    message(a)
    check("...and back", pushes()[2:] == [(a, "online")])
    events = {r[0] for r in sqlite3.connect(config.DB).execute("SELECT type FROM events WHERE device = 'home'")}
    check("events logged", events == {"HOME_OFFLINE", "HOME_ONLINE"})

    # The backend loses the broker: nothing is checked, and the nodes get time after it's back
    m.Message.reset_mock()
    seen(**{a: limit + 100, b: limit + 100, c: limit + 100})
    ok = types.SimpleNamespace(is_failure=False)
    ingest.on_disconnect(None, None, None, ok, None)
    nodes.check_nodes()
    check("broker connection down: no push", pushes() == [] and not state.HOME_OFFLINE)
    client = types.SimpleNamespace(subscribe=lambda t: None, publish=lambda *x, **k: None)
    state.mqttc = client
    ingest.on_connect(client, None, None, ok, None)
    nodes.check_nodes()
    check("just reconnected: no push yet", pushes() == [])
    past_wait(); cooldown_over("home"); nodes.check_nodes()
    check("still silent the limit's time after the reconnect: pushed", pushes() == [("home", "offline")])

    # Quiet hours postpone it; back before they end: no push at all, but the wait still starts
    from support import quiet_now
    message(a); m.Message.reset_mock(); past_wait()
    quiet_now()
    seen(**{a: limit + 5, b: limit + 5, c: limit + 5})
    nodes.check_nodes()
    check("quiet hours: postponed", pushes() == [] and state.HOME_OFFLINE)
    message(a)
    nodes.check_nodes()
    check("back within quiet hours: no push, and no per-node push straight after", pushes() == [])
    quiet_now(False)

    # A single known node is never "the home"
    con = sqlite3.connect(config.DB); con.execute("DELETE FROM devices WHERE device != ?", (a,)); con.commit(); con.close()
    seen(**{a: limit + 5}); past_wait(); cooldown_over(a); nodes.check_nodes()
    check("one node only: its own push", pushes() == [(a, "offline")])


# ---- test_issue224_sensor_silent ----
# #224: push when a sensor on a live node goes silent (BME280, MH-Z19C), and when it's back.

def test_issue224_sensor_silent(env):
    import sqlite3
    import server
    import config, state, store, alerts, nodes
    server.prepare()
    m = alerts.messaging

    def pushes():
        out = [(c.kwargs["data"]["device"], c.kwargs["data"]["status"]) for c in m.Message.call_args_list
               if c.kwargs.get("data", {}).get("event") == "SENSOR_STATUS"]
        m.Message.reset_mock()
        return out

    def sql(q, *args):
        conn = sqlite3.connect(config.DB)
        conn.execute(q, args)
        conn.commit()

    def ago(s):
        return f"-{s} seconds"

    def presence(device, s):   # a radar row s seconds ago, plus the heartbeat
        sql("INSERT INTO presence_readings (device, ts, occupied) VALUES (?, datetime('now', ?), 0)", device, ago(s))
        sql("INSERT INTO devices (device, last_seen) VALUES (?, datetime('now', ?)) "
            "ON CONFLICT(device) DO UPDATE SET last_seen = MAX(last_seen, excluded.last_seen)", device, ago(s))

    def env_row(device, s):
        sql("INSERT INTO readings (device, ts, temp, humidity) VALUES (?, datetime('now', ?), 21, 50)", device, ago(s))

    def co2_row(device, s, ok=True):
        sql("INSERT INTO readings (device, ts, co2, co2_ok) VALUES (?, datetime('now', ?), ?, ?)",
            device, ago(s), 600 if ok else None, 1 if ok else 0)

    main, hall = "home_ping_esp32", "hallway_presence_esp32"
    silent = config.SENSOR_SILENT_SECONDS

    # Both sensors healthy, the radar node has neither: nothing
    for s in range(0, 3600, 60):
        presence(main, s); presence(hall, s); env_row(main, s); co2_row(main, s)
    nodes.check_sensors()
    check("healthy: no push", pushes() == [])
    check("radar-only node: no sensor states",
          store.get_state(f"sensor_silent:{hall}:env", None) is None and store.get_state(f"sensor_silent:{hall}:co2", None) is None)

    # BME280 dead for 20 min (no env rows), CO2 dead too (co2_ok false), radar keeps going
    sql("DELETE FROM readings WHERE ts >= datetime('now', ?)", ago(20 * 60))
    for s in range(0, 20 * 60, 60):
        co2_row(main, s, ok=False)
    nodes.check_sensors()
    check("both silent: one push each", sorted(pushes()) == [(f"{main}:co2", "silent"), (f"{main}:env", "silent")])
    nodes.check_sensors()
    check("once per excursion", pushes() == [])

    # Values back
    env_row(main, 0); co2_row(main, 0)
    nodes.check_sensors()
    check("back: one push each", sorted(pushes()) == [(f"{main}:co2", "ok"), (f"{main}:env", "ok")])
    check("state cleared", store.get_state(f"sensor_silent:{main}:env") in ("", "0"))

    # Node offline: its sensors don't alert on top of NODE_STATUS
    sql("DELETE FROM readings"); sql("DELETE FROM presence_readings"); sql("DELETE FROM devices")
    for s in range(silent + 600, silent + 3600, 60):
        presence(main, s); env_row(main, s); co2_row(main, s)
    nodes.check_sensors()
    check("node offline: no sensor push", pushes() == [])

    # Node just came back after an outage longer than the window (radar first, env not yet)
    presence(main, 10)
    nodes.check_sensors()
    check("back from an outage, sensors not yet reported: no push", pushes() == [])

    # Main node in NODE_OFFLINE (pushed, not yet back) is skipped too
    sql("DELETE FROM readings"); sql("DELETE FROM presence_readings"); sql("DELETE FROM devices")
    for s in range(0, 3600, 60):
        presence(main, s)
        if s > silent + 60:
            env_row(main, s)
    state.NODE_OFFLINE[main] = True
    nodes.check_sensors()
    check("NODE_OFFLINE device: skipped", pushes() == [])
    state.NODE_OFFLINE.pop(main)

    # Quiet hours postpone the push; the switch off mutes it (no "back" push later)
    quiet_now()
    nodes.check_sensors()
    check("quiet hours: postponed", pushes() == [] and store.get_state(f"sensor_silent:{main}:env", "0") in ("", "0"))
    store.set_state("quiet_hours", "0")
    store.set_state("notify:nodes", "0")
    nodes.check_sensors()
    check("switch off: muted, no push", pushes() == [] and store.get_state(f"sensor_silent:{main}:env") == "muted")
    store.set_state("notify:nodes", "1")
    env_row(main, 0)
    nodes.check_sensors()
    check("back after a muted warning: no push", pushes() == [] and store.get_state(f"sensor_silent:{main}:env") in ("", "0"))


def test_issue395_fridge_sensor_error(env):
    """#395: a dead DS18B20 publishes without temp_c (sensor_error): the fridge node stays
    online, and the silent-sensor push names its own sensor."""
    import json
    import sqlite3
    import types
    import server
    import config, alerts, ingest, nodes
    server.prepare()
    m = alerts.messaging
    fridge = config.FRIDGE_DEVICE

    def sql(q, *args):
        conn = sqlite3.connect(config.DB)
        conn.execute(q, args)
        conn.commit()

    # Readings for an hour, the last 20 min of them without a temperature (sensor_error)
    for s in range(0, 3600, 60):
        temp = None if s < 20 * 60 else 3.5
        sql("INSERT INTO readings (device, ts, temp, alert) VALUES (?, datetime('now', ?), ?, '')",
            fridge, f"-{s} seconds", temp)
    sql("INSERT INTO devices (device, last_seen) VALUES (?, datetime('now'))", fridge)

    # Through ingest, an error message is a reading like any other: stored, the node seen
    ingest.on_message(None, None, types.SimpleNamespace(retain=False, topic="home/esp32/fridge_temp", payload=json.dumps(
        {"device": fridge, "sensor_error": True, "alert": "", "rssi": -50, "uptime": 4000}).encode()))
    conn = sqlite3.connect(config.DB)
    row = conn.execute("SELECT temp, alert, uptime FROM readings WHERE device = ? ORDER BY id DESC LIMIT 1", (fridge,)).fetchone()
    check(f"stored without a temperature ({row})", row == (None, "", 4000))

    nodes.check_sensors()
    bodies = [c.kwargs["data"]["body"] for c in m.Message.call_args_list
              if c.kwargs.get("data", {}).get("event") == "SENSOR_STATUS"]
    check(f"silent push names the DS18B20 ({bodies})", bodies == [f"{fridge}: no DS18B20 readings for 15 min"])
    check("the main node's is still the BME280", nodes.sensor_name("home_ping_esp32", "env") == "BME280"
          and nodes.sensor_name("home_ping_esp32", "co2") == "CO₂ sensor")


# ---- test_issue306_device_registry ----
# #306 (R4): config.DEVICES names the nodes and their role; /api/devices serves it and
# /api/latest_all marks the room devices.

def test_issue306_device_registry(env):
    import server, api, config, fridge
    from store import db
    server.prepare()

    check("derived from the registry",
          config.PRESENCE_DEVICE == "home_ping_esp32" and config.AIR_DEVICE == "home_ping_esp32"
          and config.NON_ROOM_DEVICES == ("fridge_temp_esp32",) and fridge.DEVICE == "fridge_temp_esp32")
    check("unknown device: room, named by its ID",
          config.device_info("outdoor_x") == {"name": "outdoor_x", "role": "room"})

    with db() as conn:
        for d in ("home_ping_esp32", "fridge_temp_esp32", "outdoor_x"):
            conn.execute("INSERT INTO devices (device, last_seen) VALUES (?, datetime('now'))", (d,))
            conn.execute("INSERT INTO readings (device, ts, temp) VALUES (?, datetime('now'), 20)", (d,))
    auth = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
    client = api.app.test_client()
    devs = {d["device"]: d for d in client.get("/api/devices", headers=auth).get_json()}
    check("/api/devices: name and role", devs["fridge_temp_esp32"]["name"] == "Fridge"
          and devs["fridge_temp_esp32"]["role"] == "fridge" and devs["home_ping_esp32"]["role"] == "room"
          and devs["outdoor_x"]["name"] == "outdoor_x" and devs["home_ping_esp32"]["online"] is True)
    latest = client.get("/api/latest_all", headers=auth).get_json()
    check("/api/latest_all: room flag", latest["home_ping_esp32"]["room"] is True
          and latest["fridge_temp_esp32"]["room"] is False and latest["outdoor_x"]["room"] is True)
    check("combined has none", "room" not in latest["combined"])


# ---- test_issue359_known_devices ----
# #359: /api/devices marks the nodes in the registry (config.DEVICES) as known; a retired one
# still listed (until DEVICES_RETENTION_DAYS) isn't.

def test_issue359_known_devices(env):
    import server
    import api
    from nodes import touch_device
    server.prepare()
    for dev in ("home_ping_esp32", "fridge_temp_esp32", "co2_sensor_esp32"):
        touch_device(dev)
    auth = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
    out = {d["device"]: d for d in api.app.test_client().get("/api/devices", headers=auth).get_json()}
    check(f"registry nodes known ({out})", out["home_ping_esp32"]["known"] is True and out["fridge_temp_esp32"]["known"] is True)
    check("a retired node isn't", out["co2_sensor_esp32"]["known"] is False and out["co2_sensor_esp32"]["role"] == "room")
