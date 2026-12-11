"""The fridge node: its own alerts and limits, glitches, quiet hours, loading, hourly columns.

Grouped by behaviour (#505); each section is one former test_issue<N> file, its
docstring kept as a comment.
"""
import base64
import json
import time
import types
from datetime import timedelta

from support import check, quiet_now


# ---- test_issue290_fridge_not_room ----
# #290: the fridge's temperature isn't the room's: no room temperature push, left out of
# the hourly roll-up and /api/latest; the one-time hourly rebuild after the fix.

def test_issue290_fridge_not_room(env):
    import server, api, ingest, alerts
    from store import db, rollup_hourly, utcnow
    from schema import init_db
    server.prepare()

    def q(sql, *args):
        with db() as conn:
            return conn.execute(sql, args).fetchall()

    pushes = []
    alerts.messaging.send = lambda m: pushes.append(m) or "id"
    alerts.messaging.Message = lambda **kw: kw
    mqtt = lambda topic, p: ingest.on_message(None, None, types.SimpleNamespace(
        retain=False, topic=topic, payload=json.dumps(p).encode()))

    # --- no room "temperature is low" push for a 3.5 °C fridge
    mqtt("home/esp32/fridge_temp", {"device": "fridge_temp_esp32", "temp_c": 3.5, "alert": "", "uptime": 60})
    check("fridge reading stored", q("SELECT temp FROM readings WHERE device='fridge_temp_esp32'") == [(3.5,)])
    check("no room temperature push for the fridge", not any(
        p.get("data", {}).get("event") == "TEMP" for p in pushes))
    mqtt("home/esp32/bme280", {"device": "home_ping_esp32", "temp_c": 15.0, "humidity": 45, "uptime": 60})
    check("the room's own low temperature still pushes", any(
        p.get("data", {}).get("event") == "TEMP" for p in pushes))

    # --- /api/latest: the room, even when the fridge is newer
    mqtt("home/esp32/fridge_temp", {"device": "fridge_temp_esp32", "temp_c": 4.0, "alert": "", "uptime": 120})
    auth = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
    latest = api.app.test_client().get("/api/latest", headers=auth).get_json()
    check("/api/latest is the room", latest["temp"] == 15.0)

    # --- hourly roll-up without the fridge, and the one-time rebuild of polluted hours
    hour = utcnow().replace(minute=0, second=0, microsecond=0)
    t = lambda h_ago, m: (hour - timedelta(hours=h_ago, minutes=-m)).strftime("%Y-%m-%d %H:%M:%S")
    with db() as conn:
        conn.execute("DELETE FROM readings")
        conn.executemany("INSERT INTO readings (device, ts, temp) VALUES (?, ?, ?)", [
            ("home_ping_esp32", t(3, 10), 22.0), ("fridge_temp_esp32", t(3, 20), 4.0),
            ("home_ping_esp32", t(2, 10), 21.0), ("fridge_temp_esp32", t(2, 20), 4.0),
        ])
        # what the old roll-up wrote: room and fridge averaged together
        conn.execute("DELETE FROM hourly")
        conn.executemany("INSERT INTO hourly (hour, temp_avg, temp_min) VALUES (?, ?, ?)",
                         [(t(3, 0), 13.0, 4.0), (t(2, 0), 12.5, 4.0)])
        conn.execute("INSERT OR REPLACE INTO system_state (key, value) VALUES ('hourly_until', ?)", (t(0, 0),))
        conn.execute("UPDATE system_state SET value = '2' WHERE key = 'schema_version'")   # before the #290 migration
        conn.execute("INSERT OR REPLACE INTO system_state (key, value) VALUES ('env_alerted:TEMP_fridge_temp_esp32', 'low')")

    init_db()
    rollup_hourly()
    rows = {r[0]: r[1:] for r in q("SELECT hour, temp_avg, temp_min FROM hourly")}
    check("the latched fridge temperature alert is cleared",
          q("SELECT 1 FROM system_state WHERE key = 'env_alerted:TEMP_fridge_temp_esp32'") == [])
    check("polluted hours rebuilt without the fridge", rows[t(3, 0)] == (22.0, 22.0) and rows[t(2, 0)] == (21.0, 21.0))

    with db() as conn:
        conn.execute("UPDATE hourly SET temp_avg = 99 WHERE hour = ?", (t(3, 0),))
    init_db()
    rollup_hourly()
    check("rebuild runs once", q("SELECT temp_avg FROM hourly WHERE hour = ?", t(3, 0)) == [(99,)])


# ---- test_issue294_fridge_alerts ----
# #294: fridge pushes once per state change, with a per-state cooldown; a failed push is
# retried instead of lost; a bad `alert` field doesn't drop the reading.

def test_issue294_fridge_alerts(env):
    import server
    import config, state, alerts, ingest, fridge
    from store import db, get_state
    server.prepare()

    m = alerts.messaging
    m.Message = lambda **kw: kw
    events = []   # the data["alert"] / data["event"] of each accepted push

    def accept(msg):
        check("one notification slot for alert and recovery (#300)", msg["data"]["event"] == "FRIDGE_ALERT")
        events.append(msg["data"]["alert"] or "normal")
        return "id"
    m.send.side_effect = accept

    def reading(alert):
        with db() as conn:
            conn.execute("INSERT INTO readings (device, ts, temp, alert) VALUES "
                         "('fridge_temp_esp32', datetime('now'), 6.0, ?)", (alert,))

    t = time.time()

    reading("")
    fridge.check_fridge_alerts(t)
    check("normal from the start: no push", events == [])

    reading("warm_low")
    fridge.check_fridge_alerts(t)
    check("alert pushed", events == ["warm_low"] and get_state("fridge_alert_state") == "warm_low")
    fridge.check_fridge_alerts(t + 300)
    check("same state: no second push", events == ["warm_low"])

    reading("warm_critical")
    fridge.check_fridge_alerts(t + 600)
    check("escalation pushes at once", events == ["warm_low", "warm_critical"])

    reading("")
    fridge.check_fridge_alerts(t + 900)
    check("recovery pushed", events[-1] == "normal" and get_state("fridge_alert_state") == "")

    reading("warm_critical")
    fridge.check_fridge_alerts(time.time())
    check("back within the cooldown: held", events[-1] == "normal"
          and get_state("fridge_alert_state") == "")
    fridge.check_fridge_alerts(time.time() + config.NOTIFICATION_COOLDOWN + 1)
    check("after the cooldown: pushed", events[-1] == "warm_critical")

    # --- a failed push is retried, not lost
    state.LAST_NOTIFICATION.clear()
    reading("")
    fridge.check_fridge_alerts(time.time())
    reading("cold")
    m.send.side_effect = Exception("FCM down")
    fridge.check_fridge_alerts(time.time())
    check("failed push: state not saved", get_state("fridge_alert_state") == "")
    m.send.side_effect = accept
    fridge.check_fridge_alerts(time.time())
    check("retry waits for the backoff", events[-1] != "cold")
    fridge.check_fridge_alerts(time.time() + config.PUSH_RETRY_SECONDS[0] + 1)
    check("retried after the backoff", events[-1] == "cold" and get_state("fridge_alert_state") == "cold")

    # --- a bad alert field: reading kept, alert null
    ingest.on_message(None, None, types.SimpleNamespace(retain=False, topic="home/esp32/fridge_temp",
        payload=json.dumps({"device": "fridge_temp_esp32", "temp_c": 4.2, "alert": {"x": 1}}).encode()))
    with db() as conn:
        row = conn.execute("SELECT temp, alert FROM readings ORDER BY id DESC LIMIT 1").fetchone()
    check("bad alert: reading stored, alert null", row == (4.2, None))


# ---- test_issue300_fridge_muted_reboot ----
# #300: a muted fridge alert is pushed once quiet hours are over and gets no "back to
# normal" of its own; a rebooted node's empty state isn't a recovery; cooling down between
# two alerts doesn't push.

def test_issue300_fridge_muted_reboot(env):
    import server
    import state, alerts, fridge
    from store import db, get_state, set_state
    server.prepare()

    m = alerts.messaging
    m.Message = lambda **kw: kw
    pushed = []
    m.send.side_effect = lambda msg: pushed.append(msg["data"]["alert"] or "normal") or "id"

    def reading(alert, temp=6.0, uptime=None):
        with db() as conn:
            conn.execute("INSERT INTO readings (device, ts, temp, alert, uptime) VALUES "
                         "('fridge_temp_esp32', datetime('now'), ?, ?, ?)", (temp, alert, uptime))

    def later():
        state.LAST_NOTIFICATION.clear()   # each step past its cooldown
        fridge.check_fridge_alerts(time.time())

    # --- muted (switch off, like quiet hours): saved, not pushed
    set_state("notify:fridge", "0")
    reading("warm_low"); later()
    check("muted: nothing pushed", pushed == [] and get_state("fridge_alert_shown") == "muted")
    later()
    check("still muted: still nothing", pushed == [])
    set_state("notify:fridge", "1")
    later()
    check("unmuted while still warm: pushed now", pushed == ["warm_low"] and get_state("fridge_alert_shown") == "sent")
    later()
    check("and only once", pushed == ["warm_low"])

    # --- a muted alert that ended before it was shown: no "back to normal"
    reading("", temp=3.0); later()
    pushed.clear()
    set_state("notify:fridge", "0")
    reading("warm_low"); later()
    reading("", temp=3.0); later()   # over while still muted
    set_state("notify:fridge", "1")
    later()
    check("muted alert ended: no push at all", pushed == [] and get_state("fridge_alert_state") == ""
          and get_state("fridge_alert_shown") == "")

    # --- reboot while warm: "" from a young node with a warm reading is held
    reading("warm_critical", temp=9.0, uptime=50000); later()
    check("critical pushed", pushed == ["warm_critical"])
    reading("", temp=9.0, uptime=60); later()
    check("rebooted node still warm: no false all-clear", pushed == ["warm_critical"]
          and get_state("fridge_alert_state") == "warm_critical")
    reading("warm_low", temp=8.2, uptime=1900); later()
    check("its timers coming back: still held", pushed == ["warm_critical"])
    reading("", temp=3.5, uptime=2500); later()
    check("young node but really cold again: recovery", pushed == ["warm_critical", "normal"])

    # --- cooling down between alerts on a node that has been up long: no push
    reading("warm_critical", temp=9.0, uptime=90000); later()
    reading("warm_low", temp=7.0, uptime=90060); later()
    check("critical -> warm_low: no 'warming up' push", pushed[-1] == "warm_critical"
          and get_state("fridge_alert_state") == "warm_low")
    reading("", temp=4.0, uptime=90120); later()
    check("then normal: recovery", pushed[-1] == "normal")

    # --- older firmware without uptime: a step down is taken as it comes
    reading("cold", temp=-1.0); later()
    reading("", temp=1.0); later()
    check("no uptime: recovery", pushed[-2:] == ["cold", "normal"])


# ---- test_issue331_fridge_hourly ----
# #331: the fridge's own columns in `hourly` (never in the room ones, #290), the one-time
# backfill of the hours already rolled up, and the fridge fields of /api/hourly and /api/daily.

def test_issue331_fridge_hourly(env):
    import server
    import api, config, store, schema
    from store import db, utcnow
    server.prepare()
    fridge, room = config.FRIDGE_DEVICE, "home_ping_esp32"

    def add(device, ts, temp):
        with db() as conn:
            conn.execute("INSERT INTO readings (device, ts, temp) VALUES (?, ?, ?)",
                         (device, ts.strftime("%Y-%m-%d %H:%M:%S"), temp))

    def hourly_row(hour):
        with db() as conn:
            r = conn.execute("SELECT temp_avg, fridge_avg, fridge_min, fridge_max FROM hourly WHERE hour = ?",
                             (hour.strftime("%Y-%m-%d %H:00:00"),)).fetchone()
        return tuple(r) if r else None

    now = utcnow().replace(minute=0, second=0, microsecond=0)
    h3, h2 = now - timedelta(hours=3), now - timedelta(hours=2)

    # --- rollup: room and fridge apart; an hour with only the fridge still gets a row
    add(room, h3 + timedelta(minutes=5), 21.0)
    add(fridge, h3 + timedelta(minutes=5), 3.0)
    add(fridge, h3 + timedelta(minutes=35), 5.0)
    add(fridge, h2 + timedelta(minutes=10), 4.0)
    with db() as conn:
        conn.execute("DELETE FROM system_state WHERE key = 'hourly_until'")
    store.rollup_hourly()
    check(f"room hour ({hourly_row(h3)})", hourly_row(h3) == (21.0, 4.0, 3.0, 5.0))
    check(f"fridge-only hour ({hourly_row(h2)})", hourly_row(h2) == (None, 4.0, 4.0, 4.0))

    # --- migration 5: fills the fridge columns of rolled-up hours, leaves the room ones
    with db() as conn:
        conn.execute("UPDATE hourly SET fridge_avg = NULL, fridge_min = NULL, fridge_max = NULL")
        conn.execute("UPDATE hourly SET temp_avg = 99 WHERE hour = ?", (h3.strftime("%Y-%m-%d %H:00:00"),))
        conn.execute("DELETE FROM hourly WHERE hour = ?", (h2.strftime("%Y-%m-%d %H:00:00"),))
    store.set_state("schema_version", "4")
    schema.init_db()
    check(f"backfilled, room kept ({hourly_row(h3)})", hourly_row(h3) == (99.0, 4.0, 3.0, 5.0))
    check(f"missing hour added ({hourly_row(h2)})", hourly_row(h2) == (None, 4.0, 4.0, 4.0))
    check("schema_version 5", store.get_state("schema_version") == "5")
    # a database that never rolled up: nothing to backfill, no error
    with db() as conn:
        conn.execute("DELETE FROM system_state WHERE key = 'hourly_until'")
    store.set_state("schema_version", "4")
    schema.init_db()
    check("no hourly_until: migration is a no-op", store.get_state("schema_version") == "5")

    # --- the endpoints
    auth = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
    client = api.app.test_client()
    # At the start of the current hour, not a minute ago: in the first minute of an hour that is
    # the previous one, which isn't "today's hour" (#424)
    add(fridge, utcnow().replace(minute=0, second=0, microsecond=0), 6.5)
    for path in ("/api/hourly?days=2", "/api/daily?days=2"):
        rows = client.get(path, headers=auth).get_json()
        check(f"{path}: fridge fields", rows and all({"avg_fridge", "min_fridge", "max_fridge"} <= set(r) for r in rows))
    hourly = client.get("/api/hourly?days=2", headers=auth).get_json()
    check("today's hour from the raw fridge readings",
          any(r["max_fridge"] == 6.5 and r["avg_temp"] is None for r in hourly))
    check("room temps never include the fridge", all(r["avg_temp"] in (None, 21.0, 99.0) for r in hourly))
    daily = client.get("/api/daily?days=2", headers=auth).get_json()
    check(f"daily min/max ({[(d['min_fridge'], d['max_fridge']) for d in daily]})",
          min(d["min_fridge"] for d in daily if d["min_fridge"] is not None) == 3.0)


# ---- test_issue351_fridge_warm_quiet ----
# #351: a fridge too warm comes through quiet hours, and so does its "back to normal"; too cold
# and warming up still wait for the end of quiet hours; the "fridge" switch mutes them all.

def test_issue351_fridge_warm_quiet(env):
    import server
    import state, alerts, fridge
    from store import db, get_state, set_state
    server.prepare()

    m = alerts.messaging
    m.Message = lambda **kw: kw
    pushed = []
    m.send.side_effect = lambda msg: pushed.append(msg["data"]["alert"] or "normal") or "id"

    def reading(alert, temp):
        with db() as conn:
            conn.execute("INSERT INTO readings (device, ts, temp, alert, uptime) VALUES "
                         "('fridge_temp_esp32', datetime('now'), ?, ?, 90000)", (temp, alert))

    def later():
        state.LAST_NOTIFICATION.clear()   # each step past its cooldown
        fridge.check_fridge_alerts(time.time())

    quiet = quiet_now

    quiet(True)
    check("quiet hours are on now", alerts.in_quiet_hours())

    # --- warming up: still waits for the end of quiet hours
    reading("warm_low", 6.0); later()
    check("warm_low in quiet hours: muted", pushed == [] and get_state("fridge_alert_shown") == "muted")

    # --- getting worse: too warm comes through
    reading("warm_critical", 9.0); later()
    check("warm_critical in quiet hours: pushed", pushed == ["warm_critical"]
          and get_state("fridge_alert_shown") == "sent" and get_state("fridge_alert_urgent") == "1")

    # --- cooling down via warm_low, then normal: the recovery replaces it, still in quiet hours
    reading("warm_low", 7.0); later()
    check("critical -> warm_low: no push, still urgent", pushed == ["warm_critical"]
          and get_state("fridge_alert_urgent") == "1")
    reading("", 3.5); later()
    check("back to normal comes through quiet hours", pushed == ["warm_critical", "normal"]
          and get_state("fridge_alert_urgent") == "")

    # --- sustained warmth too
    pushed.clear()
    reading("warm_critical_duration", 6.0); later()
    check("warm_critical_duration in quiet hours: pushed", pushed == ["warm_critical_duration"])
    reading("", 3.5); later()
    check("...and its recovery", pushed == ["warm_critical_duration", "normal"])

    # --- too cold: waits; its end isn't urgent either
    pushed.clear()
    reading("cold", -1.0); later()
    check("cold in quiet hours: muted", pushed == [] and get_state("fridge_alert_shown") == "muted")
    reading("", 1.0); later()
    check("cold over in quiet hours: nothing", pushed == [])

    # --- a sent warm_low ending in quiet hours: muted like before (not urgent)
    quiet(False)
    reading("warm_low", 6.0); later()
    check("warm_low outside quiet hours: pushed", pushed == ["warm_low"])
    quiet(True)
    reading("", 3.5); later()
    check("its recovery in quiet hours: muted", pushed == ["warm_low"] and get_state("fridge_alert_state") == "")

    # --- the switch still mutes too warm
    pushed.clear()
    set_state("notify:fridge", "0")
    reading("warm_critical", 9.0); later()
    check("switch off: warm_critical muted", pushed == [] and get_state("fridge_alert_shown") == "muted")
    set_state("notify:fridge", "1")
    later()
    check("switch on again, still in quiet hours: pushed now", pushed == ["warm_critical"]
          and get_state("fridge_alert_urgent") == "1")


# ---- test_issue352_fridge_glitch ----
# #352: the DS18B20's 85 °C power-on value (and anything else outside FRIDGE_VALID) is
# stored as null for the fridge, the rest of its reading kept; room nodes are unaffected.

def test_issue352_fridge_glitch(env):
    import server
    import ingest
    from store import db, get_state
    server.prepare()

    def mqtt(payload):
        ingest.on_message(None, None, types.SimpleNamespace(
            retain=False, topic="home/esp32/fridge_temp", payload=json.dumps(payload).encode()))

    def last(device):
        with db() as conn:
            return conn.execute("SELECT temp, alert, uptime FROM readings WHERE device = ? ORDER BY id DESC LIMIT 1",
                                (device,)).fetchone()

    fridge = {"device": "fridge_temp_esp32", "alert": "", "uptime": 100}
    mqtt({**fridge, "temp_c": 3.9})
    check("a normal reading is stored", last("fridge_temp_esp32") == (3.9, "", 100))

    mqtt({**fridge, "temp_c": 85.0, "uptime": 160})
    check("85.0 °C: temp null, the rest kept", last("fridge_temp_esp32") == (None, "", 160))
    check("...and no door rise from it", get_state("fridge_door_rise", "") == "")

    for bad in (-40.0, 51.0, "4.0"):
        mqtt({**fridge, "temp_c": bad})
        check(f"{bad!r}: temp null", last("fridge_temp_esp32")[0] is None)
    mqtt({**fridge, "temp_c": -30})
    check("the range's edge is kept", last("fridge_temp_esp32")[0] == -30)

    ingest.on_message(None, None, types.SimpleNamespace(retain=False, topic="home/esp32/bme280", payload=json.dumps(
        {"device": "home_ping_esp32", "temp_c": 60.0, "humidity": 40.0}).encode()))
    check("a room node's 60 °C isn't touched by the fridge range", last("home_ping_esp32")[0] == 60.0)


# ---- test_issue417_fridge_limits ----
# #417: the fridge node publishes its alert limits; the backend keeps the newest valid set and
# takes the push texts, the reboot hold's normal range and its longest timer from it, and serves
# it on /api/latest_all. Before the node has sent any, the defaults (config) apply.

def test_issue417_fridge_limits(env):
    import server
    import alerts, api, fridge, ingest, state
    from store import db, get_state, set_state
    server.prepare()

    m = alerts.messaging
    m.Message = lambda **kw: kw
    pushed = []
    m.send.side_effect = lambda msg: pushed.append((msg["data"]["title"], msg["data"]["body"])) or "id"
    auth = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
    client = api.app.test_client()

    def mqtt(**payload):
        payload = {"device": "fridge_temp_esp32", "uptime": 50000, "alert": "", **payload}
        ingest.on_message(None, None, types.SimpleNamespace(
            retain=False, topic="home/esp32/fridge_temp", payload=json.dumps(payload).encode()))

    def later():
        state.LAST_NOTIFICATION.clear()
        fridge.check_fridge_alerts(time.time())

    def api_limits():
        return client.get("/api/latest_all", headers=auth).get_json()["fridge_temp_esp32"]["limits"]

    new = {"cold": -1, "warm": 7, "hot": 8, "hysteresis": 0.5, "minutes": 30, "long_minutes": 120}

    # --- before the node sends any: the defaults, and the texts from them
    mqtt(temp_c=3.0)
    check("no limits yet: defaults served", api_limits() == fridge.FRIDGE_LIMITS_DEFAULT)
    check("default texts", fridge.message("cold", fridge.limits()) == ("Fridge too cold", "Below 0 °C for 30+ minutes")
          and fridge.message("warm_critical_duration", fridge.limits())[1] == "Above 7 °C for 2+ hours")

    # --- the node's limits: kept, served, and the push says them
    mqtt(temp_c=3.0, limits=new)
    check("kept", json.loads(get_state("fridge_limits")) == new)
    check(f"served ({api_limits()})", api_limits() == new)
    mqtt(temp_c=-1.5, alert="cold"); later()
    check(f"cold push from the node's limit ({pushed})", pushed == [("Fridge too cold", "Below -1 °C for 30+ minutes")])

    # --- bad sets are ignored; the last good one stays
    for bad in ({**new, "cold": 9}, {**new, "warm": True}, {k: v for k, v in new.items() if k != "hot"},
                {**new, "minutes": 0}, {**new, "long_minutes": 10}, "cold", None):
        mqtt(temp_c=3.0, limits=bad)
        check(f"bad limits ignored: {bad}", json.loads(get_state("fridge_limits")) == new)
    check("NaN ignored", fridge.valid_limits({**new, "hot": float("nan")}) is None)
    check("extra keys ignored", fridge.valid_limits({**new, "future": 1}) == new)
    set_state("fridge_limits", "{broken")
    check("a broken saved value falls back to the defaults", fridge.limits() == fridge.FRIDGE_LIMITS_DEFAULT)
    mqtt(temp_c=3.0, limits=new)
    check("...and the next good set replaces it", fridge.limits() == new)

    # --- the reboot hold reads the node's range and longest timer
    with db() as conn:
        conn.execute("DELETE FROM readings")
    set_state("fridge_alert_state", "")
    set_state("fridge_alert_shown", "")
    pushed.clear()
    longer = {**new, "warm": 6, "long_minutes": 180}
    mqtt(temp_c=7.5, alert="warm_critical_duration", limits=longer); later()
    pushed.clear()
    mqtt(temp_c=5.8, alert="", uptime=150 * 60)   # within 180 min, above 6 - 0.5
    later()
    check(f"young node outside the node's normal range: held ({pushed})",
          pushed == [] and get_state("fridge_alert_state") == "warm_critical_duration")
    mqtt(temp_c=5.4, alert="", uptime=160 * 60)   # inside it
    later()
    check(f"inside the range: back to normal ({pushed})", [t for t, _ in pushed] == ["Fridge back to normal"])
    check("a 3 h timer says hours", fridge.message("warm_critical_duration", longer)[1] == "Above 6 °C for 3+ hours")


# ---- test_issue419_fridge_loading ----
# #419: "Loading the fridge" holds the warm alert and door pushes for the chosen time; whatever
# is still on afterwards is pushed then. Cold isn't held. POST /api/fridge/loading.

def test_issue419_fridge_loading(env):
    import server
    import alerts, api, fridge, state, store
    from config import FRIDGE_DEVICE
    from store import db, get_state, set_state
    server.prepare()

    m = alerts.messaging
    m.Message = lambda **kw: kw
    pushed = []
    m.send.side_effect = lambda msg: pushed.append(msg["data"]["title"]) or "id"
    auth = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
    client = api.app.test_client()
    post = lambda body: client.post("/api/fridge/loading", json=body, headers=auth)
    t = [store.utcnow() - timedelta(hours=1)]

    def reading(temp, alert=""):
        t[0] += timedelta(minutes=1)
        with db() as conn:
            conn.execute("INSERT INTO readings (device, ts, temp, alert, uptime) VALUES (?, ?, ?, ?, 50000)",
                         (FRIDGE_DEVICE, t[0].strftime("%Y-%m-%d %H:%M:%S"), temp, alert))
        fridge.check_door(now=t[0])

    def check_alerts():
        state.LAST_NOTIFICATION.clear()
        fridge.check_fridge_alerts()

    def held_events():
        with db() as conn:
            return [r[0] for r in conn.execute("SELECT value FROM events WHERE type = 'FRIDGE_LOADING' ORDER BY id")]

    # --- the endpoint
    for bad in ({"minutes": True}, {"minutes": "60"}, {"minutes": -1}, {"minutes": 181}, {"minutes": 1.5}, {}):
        check(f"rejected: {bad}", post(bad).status_code == 400)
    check("nothing on: no hold", fridge.loading_until() is None)
    r = post({"minutes": 60})
    until = r.get_json()["loading_until"]
    check(f"60 min: on ({until})", r.status_code == 200 and until and fridge.loading_until() is not None)
    reading(2.0)
    latest = client.get("/api/latest_all", headers=auth).get_json()[FRIDGE_DEVICE]
    check("served on latest_all", latest["loading_until"] == until)

    # --- loading: a fast rise and "too warm" are held, logged once each
    for _ in range(5):
        reading(2.0)
    for temp in (6.0, 9.0, 11.0, 12.0, 12.5, 12.8, 13.0, 13.1, 13.2, 13.3, 13.3, 13.3):
        reading(temp)
    check(f"door left open while loading: held ({pushed})", pushed == [])
    reading(13.3, "warm_critical")
    check_alerts()
    check_alerts()
    check(f"too warm while loading: held, not saved ({pushed})",
          pushed == [] and get_state("fridge_alert_state", "") == "")
    check(f"each logged once ({held_events()})", held_events()[1:] == ["held door", "held warm_critical"])

    # --- cold isn't held
    set_state("fridge_alert_state", "")
    reading(-1.5, "cold")
    check_alerts()
    check(f"cold while loading: pushed ({pushed})", pushed == ["Fridge too cold"])
    reading(2.0, "")
    check_alerts()
    pushed.clear()

    # --- ended early with "too warm" still on: pushed right away, and the door after it
    reading(13.3, "warm_critical")
    check_alerts()
    check("still held", pushed == [])
    r = post({"minutes": 0})
    check(f"ended: too warm pushed now ({pushed})", r.get_json() == {"loading_until": None}
          and pushed == ["Fridge too warm"] and get_state("fridge_alert_state") == "warm_critical")
    # The cold reading ended the earlier rise; this one started at it, so the push comes 10 min in
    for _ in range(10):
        reading(13.3, "warm_critical")
    check(f"door still open after it: pushed ({pushed})", pushed == ["Fridge too warm", "Fridge door open?"])

    # --- a hold that ran out on its own is over
    set_state("fridge_loading_until", (store.utcnow() - timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M:%S"))
    check("expired: no hold", fridge.loading_until() is None
          and client.get("/api/latest_all", headers=auth).get_json()[FRIDGE_DEVICE]["loading_until"] is None)
