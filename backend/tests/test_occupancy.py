"""Occupancy: the radar, the arm switch, the arrival alert, the flat's occupied/vacant.

Grouped by behaviour (#505); each section is one former test_issue<N> file, its
docstring kept as a comment.
"""
import sys
import time
import types

from support import BACKEND, check


# ---- test_arrival_alert ----
# Arrival alert: first reading after the quiet spell is stationary, movement follows.

def test_arrival_alert(env):
    import sqlite3, time
    from datetime import timedelta
    import server
    import config, store, alerts, ingest, schema
    server.prepare()   # importing does no work (#73)
    schema.init_db()

    pushes = []
    alerts.send_push = lambda title, body, data: pushes.append(body) or True

    def reading(device, moving=False, stationary=False, signal=0, distance=100):
        ingest.handle_presence_data({"device": device, "presence": moving or stationary,
            "moving": moving, "stationary": stationary, "signal": signal, "distance": distance,
            "rssi": -60, "uptime": 1000, "radar_connected": True})

    def age_rows(minutes):
        """Pretend every logged reading happened [minutes] earlier."""
        con = sqlite3.connect(config.DB)
        for (i, ts) in con.execute("SELECT id, ts FROM presence_readings").fetchall():
            old = store.datetime.strptime(ts, "%Y-%m-%d %H:%M:%S") - timedelta(minutes=minutes)
            con.execute("UPDATE presence_readings SET ts=? WHERE id=?", (old.strftime("%Y-%m-%d %H:%M:%S"), i))
        con.commit(); con.close()

    def leave_for(minutes):
        """Someone was home, then both radars report empty for [minutes]."""
        reading("home_ping_esp32", moving=True, signal=100)
        reading("hallway_presence_esp32")
        reading("home_ping_esp32")
        age_rows(minutes)

    store.set_state("occupancy_armed", "1")

    # 1. The real case: 70 min away, the hallway first sees a still target, then movement
    leave_for(70)
    pushes.clear()   # fresh DB: the very first reading is itself an "arrival"
    reading("hallway_presence_esp32", stationary=True, signal=100, distance=137)
    check("no push on the stationary first reading", pushes == [])
    reading("home_ping_esp32")   # other radar, empty, in between
    reading("hallway_presence_esp32", moving=True, stationary=True, signal=100, distance=159)
    check("push once movement follows", len(pushes) == 1)
    check("body has the quiet spell (70 min)", pushes and "after 70 min of quiet" in pushes[0] and "hallway" in pushes[0])
    reading("hallway_presence_esp32", moving=True, signal=100, distance=73)
    reading("home_ping_esp32", moving=True, signal=100, distance=300)
    check("only once per arrival", len(pushes) == 1)

    # 2. Moving on the first reading still alerts right away
    pushes.clear()
    leave_for(90)
    reading("home_ping_esp32", moving=True, signal=100, distance=200)
    check("moving first reading -> push", len(pushes) == 1 and "main room" in pushes[0])

    # 3. Stationary ghost after quiet, no movement within 120 s -> no push
    pushes.clear()
    leave_for(90)
    reading("home_ping_esp32", stationary=True, signal=40, distance=370)
    check("ghost: no push yet", pushes == [])
    store.set_state("arrival_started", str(time.time() - 200))   # window expired
    reading("home_ping_esp32", moving=True, signal=100, distance=200)
    check("movement after the window -> no push", pushes == [])

    # 4. Short absence -> no push
    pushes.clear()
    leave_for(config.QUIET_MINUTES_BEFORE_ALERT - 10)
    reading("hallway_presence_esp32", stationary=True, signal=100)
    reading("hallway_presence_esp32", moving=True, signal=100)
    check("quiet shorter than QUIET_MINUTES_BEFORE_ALERT -> no push", pushes == [])

    # 5. Disarmed: the arrival is consumed but nothing is pushed
    pushes.clear()
    store.set_state("occupancy_armed", "0")
    leave_for(90)
    reading("hallway_presence_esp32", stationary=True, signal=100)
    reading("hallway_presence_esp32", moving=True, signal=100)
    check("disarmed -> no push", pushes == [])
    con = sqlite3.connect(config.DB)
    ev = con.execute("SELECT value FROM events WHERE type='OCCUPANCY_ALERT'").fetchall()
    con.close()
    check("events logged for the 3 pushes", len(ev) == 3 and all(v[0].startswith("sent, after") for v in ev))


# ---- test_occupancy_arm ----
# Occupancy arm switch: POST /api/occupancy_arm and GET /api/occupancy_status.

def test_occupancy_arm(env):
    import base64
    import server
    import api
    server.prepare()   # importing does no work (#73)
    c = api.app.test_client()
    auth = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}

    check("status needs auth", c.get("/api/occupancy_status").status_code == 401)
    check("disarmed at first", c.get("/api/occupancy_status", headers=auth).get_json() == {"armed": False})
    check("arm -> armed", c.post("/api/occupancy_arm", json={"armed": True}, headers=auth).get_json() == {"armed": True})
    check("status armed", c.get("/api/occupancy_status", headers=auth).get_json() == {"armed": True})
    check("disarm -> disarmed", c.post("/api/occupancy_arm", json={"armed": False}, headers=auth).get_json() == {"armed": False})
    check("status disarmed", c.get("/api/occupancy_status", headers=auth).get_json() == {"armed": False})

    # The source is optional (the old app sends none) and goes into the event (#238)
    check("location arm -> armed", c.post("/api/occupancy_arm", json={"armed": True, "source": "location"}, headers=auth).get_json() == {"armed": True})
    check("unknown source -> 400", c.post("/api/occupancy_arm", json={"armed": True, "source": "cron"}, headers=auth).status_code == 400)
    import sqlite3, config
    rows = sqlite3.connect(config.DB).execute("SELECT value FROM events WHERE type='OCCUPANCY_ARMED' ORDER BY id").fetchall()
    check("event records the source", rows[-1] == ("1 (location)",))
    check("event without a source says manual", ("0 (manual)",) in rows or ("1 (manual)",) in rows)


# ---- test_issue227_occupancy_coverage ----
# #227: occupancy_stats takes all three values from the same radar.

def test_issue227_occupancy_coverage(env):
    import sqlite3
    import server
    import config, occupancy
    server.prepare()

    def radar(device, hours_ago_from, hours_ago_to, occupied):
        # one row every 6 min over the span, all occupied or all not
        conn = sqlite3.connect(config.DB)
        n = int((hours_ago_from - hours_ago_to) * 10) + 1
        for i in range(n):
            h = hours_ago_from - i * (hours_ago_from - hours_ago_to) / (n - 1)
            conn.execute("INSERT INTO presence_readings (device, ts, occupied) "
                         "VALUES (?, datetime('now', ?), ?)", (device, f"-{h * 3600:.0f} seconds", occupied))
        conn.commit()

    # Main radar: 20 h of data, nobody there. Hallway: only the last 2 h, occupied all along.
    radar("home_ping_esp32", 20, 0, 0)
    radar("hallway_presence_esp32", 2, 0, 1)
    s = occupancy.occupancy_stats(24)
    check("winner is the hallway radar (100 %)", s["avg_occupancy"] == 100)
    check("occupied_hours from its 2 h span", s["occupied_hours"] == 2.0)
    check("coverage_hours from the same radar, not the 20 h one", s["coverage_hours"] == 2.0)

    # Nobody anywhere: equal 0 %, the longer span answers (coverage isn't lost)
    sqlite3.connect(config.DB).execute("DELETE FROM presence_readings").connection.commit()
    radar("home_ping_esp32", 20, 0, 0)
    radar("hallway_presence_esp32", 2, 0, 0)
    s = occupancy.occupancy_stats(24)
    check("0 % on both: coverage from the longer span", s == {"avg_occupancy": 0, "occupied_hours": 0.0, "coverage_hours": 20.0})

    sqlite3.connect(config.DB).execute("DELETE FROM presence_readings").connection.commit()
    check("no data: all null", occupancy.occupancy_stats(24) == {"avg_occupancy": None, "occupied_hours": None, "coverage_hours": None})


# ---- test_issue422_flat_occupancy ----
# #422: the flat's occupied / vacant changes (FLAT_OCCUPANCY) instead of every flip of a radar's
# raw flag (OCCUPANCY_CHANGE): occupied at once, vacant after FLAT_VACANT_MINUTES without combined
# occupancy; a flicker in between logs nothing.

def test_issue422_flat_occupancy(env, capsys):
    import server
    import ingest, occupancy, state
    from config import FLAT_VACANT_MINUTES
    from store import db, get_state, set_state
    server.prepare()

    hold = FLAT_VACANT_MINUTES * 60

    def reading(device, moving):
        ingest.handle_presence_data({"device": device, "presence": moving, "moving": moving, "stationary": False,
                                     "signal": 0, "distance": 100, "rssi": -60, "uptime": 1000,
                                     "radar_connected": True})

    def events(type_="FLAT_OCCUPANCY"):
        with db() as conn:
            return [r[0] for r in conn.execute("SELECT value FROM events WHERE type = ? ORDER BY id", (type_,))]

    # --- through the presence handler: the raw flips aren't logged any more
    for moving in (True, False, True, False, True, True):
        reading("home_ping_esp32", moving)
    check(f"no OCCUPANCY_CHANGE ({events('OCCUPANCY_CHANGE')})", events("OCCUPANCY_CHANGE") == [])
    check(f"occupied once ({events()})", events() == ["occupied"] and get_state("flat_occupied") == "1")

    # --- vacant only after the hold; a flicker in between changes nothing. A fake clock for
    # occupancy's hold (the readings themselves are stored at the real now)
    clock = [time.time()]
    occupancy.time = types.SimpleNamespace(time=lambda: clock[0])

    def at(seconds, device, *moving):
        clock[0] += seconds
        for m in moving:
            reading(device, m)

    at(0, "home_ping_esp32", True)
    # The first of these still counts as occupied (2 of the last 3), so the hold starts there
    at(60, "home_ping_esp32", False, False, False)
    check("vacant 1 min: nothing yet", events() == ["occupied"])
    at(hold - 1, "home_ping_esp32", False)
    check("just before the hold: nothing", events() == ["occupied"])
    at(1, "home_ping_esp32", False)
    check(f"after the hold: vacant ({events()})", events() == ["occupied", f"vacant (no one for {FLAT_VACANT_MINUTES} min)"]
          and get_state("flat_occupied") == "0")
    at(600, "home_ping_esp32", False)
    check("vacant again: nothing", len(events()) == 2)

    at(60, "hallway_presence_esp32", True, True)
    check(f"someone back: occupied ({events()})", events()[-1] == "occupied" and len(events()) == 3)
    at(60, "hallway_presence_esp32", False, False)
    at(300, "hallway_presence_esp32", False)
    at(60, "hallway_presence_esp32", True, True)
    at(hold - 60, "hallway_presence_esp32", False, False, False)
    check(f"a 6-min gap, then {FLAT_VACANT_MINUTES - 1} min: nothing ({events()})", len(events()) == 3)

    # --- after a restart the hold starts over (the last occupied time was in memory)
    state.FLAT.clear()
    at(hold, "hallway_presence_esp32", False)
    check("restart, vacant: not at once", len(events()) == 3 and get_state("flat_occupied") == "1")
    at(hold, "hallway_presence_esp32", False)
    check(f"restart, vacant: after the hold ({events()})", events()[-1].startswith("vacant") and len(events()) == 4)

    # --- no radar in the last 2 min: unknown, nothing changes
    with db() as conn:
        conn.execute("UPDATE presence_readings SET ts = datetime(ts, '-10 minutes')")
    set_state("flat_occupied", "1")
    check("no radar data: nothing", occupancy.note_flat_occupancy() is None
          and get_state("flat_occupied") == "1")

    # --- validate_db_deep check 8: the events alternate
    tools = str(BACKEND / "tools")
    sys.path.insert(0, tools)
    try:
        import _common
        _common.DB_PATH = env / "data.db"
        import validate_db_deep
        validate_db_deep.run_deep_checks()
        out = capsys.readouterr().out
        check(f"deep check 8: alternate ({out[-300:]})", "FLAT_OCCUPANCY events alternate" in out)
        with db() as conn:
            conn.execute("INSERT INTO events (device, ts, type, value) VALUES ('system', datetime('now'), 'FLAT_OCCUPANCY', 'vacant')")
        validate_db_deep.run_deep_checks()
        out = capsys.readouterr().out
        check(f"deep check 8: vacant twice found ({out[-300:]})", "FLAT_OCCUPANCY: vacant twice" in out)
    finally:
        sys.path.remove(tools)
        for name in ("_common", "validate_db_deep"):
            sys.modules.pop(name, None)
