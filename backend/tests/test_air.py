"""Air: window spells, CO₂ excursions, the air pushes, mould risk, aired today, the weekly summary.

Grouped by behaviour (#505); each section is one former test_issue<N> file, its
docstring kept as a comment.
"""
import base64
import io
import json
import time
from datetime import datetime, timedelta, timezone
from unittest import mock

from support import check, quiet_now


# ---- test_issue245_air_observe ----
# #245: window openings from the CO₂/temperature readings, CO₂ excursions while someone is
# home, and the Open-Meteo weather. The pushes themselves are in test_air.py (test_issue245_air_pushes).

def test_issue245_air_observe(env):
    import sqlite3
    import time
    from datetime import timedelta
    import server
    import config, store, air
    server.prepare()
    import alerts
    pushes = []
    alerts.send_push = lambda title, body, data=None: pushes.append(body) or True

    t0 = store.utcnow().replace(microsecond=0) - timedelta(hours=3)

    def readings(start, values, step=30):
        """(temp, humidity, co2) every [step] s from [start]; returns the time of the last one."""
        conn = sqlite3.connect(config.DB)
        for i, (t, h, c) in enumerate(values):
            ts = start + timedelta(seconds=i * step)
            conn.execute("INSERT INTO readings (device, ts, temp, humidity, co2, co2_ok) VALUES (?, ?, ?, ?, ?, ?)",
                         (config.AIR_DEVICE, ts.strftime("%Y-%m-%d %H:%M:%S"), t, h, c, None if c is None else 1))
        conn.commit()
        return start + timedelta(seconds=(len(values) - 1) * step)

    def events(kind):
        conn = sqlite3.connect(config.DB)
        return [v for (v,) in conn.execute("SELECT value FROM events WHERE type = ? ORDER BY id", (kind,))]

    def run(start, values):
        """Feed the readings one by one, checking after each, like the 60 s loop does."""
        for i in range(len(values)):
            air.check_air(readings(start + timedelta(seconds=i * 30), values[i:i + 1]))

    # This morning's 07:30 airing, simplified: steady, a fast fall, then the temperature back
    steady = [(23.9, 50, 1580)] * 20
    falling = [(23.9 - 0.15 * i, 50, 1580 - 100 * i) for i in range(1, 11)]   # -1.5 °C, -1000 ppm
    open_ = [(22.4, 52, 560)] * 6
    closing = [(22.4 + 0.1 * i, 51, 560 + 15 * i) for i in range(1, 11)]   # +1.0 °C
    run(t0, steady + falling)
    opened = events("WINDOW_OPEN")
    check("a fast fall opens a window spell, once", len(opened) == 1 and "no weather" in opened[0])
    check("...remembering the temperature from before", store.get_state("air:window", "").endswith("|23.9"))
    check("...starting where the fall started, not when it crossed the threshold",
          store.get_state("air:window", "").startswith((t0 + timedelta(seconds=19 * 30)).strftime("%Y-%m-%d %H:%M:%S")))
    run(t0 + timedelta(seconds=30 * 30), open_ + closing)
    closed = events("WINDOW_CLOSED")
    check("the temperature climbing back closes it", len(closed) == 1 and "temperature rising" in closed[0])
    check("...and only one opening was seen", len(events("WINDOW_OPEN")) == 1 and store.get_state("air:window", "x") == "")

    # Open with CO₂ still rising while the temperature keeps falling (the terrace door, 2026-10-18)
    t1 = t0 + timedelta(minutes=40)
    run(t1, [(23.0, 50, 1400)] * 20 + [(23.0 - 0.08 * i, 50, 1400 - 100 * i) for i in range(1, 11)])
    run(t1 + timedelta(minutes=15), [(22.2 - 0.02 * i, 50, 400 + 15 * i) for i in range(10)])
    check("CO₂ rising alone doesn't close a temperature-triggered spell",
          len(events("WINDOW_OPEN")) == 2 and len(events("WINDOW_CLOSED")) == 1)
    air.check_air()   # real now: the readings above are hours old
    check("no recent readings: no verdict", len(events("WINDOW_CLOSED")) == 1)

    # Stale or empty data never opens anything
    store.set_state("air:window", "")
    check("no rows: nothing", air.check_air(t0 - timedelta(days=1)) is None and len(events("WINDOW_OPEN")) == 2)

    # CO₂ excursion while someone is home (radar occupied just now)
    store.set_state("air:window", ""); store.set_state("air:window_closed", "")
    conn = sqlite3.connect(config.DB)
    conn.execute("DELETE FROM readings"); conn.commit()
    conn.execute("INSERT INTO presence_readings (device, ts, occupied) VALUES (?, datetime('now'), 1)",
                 (config.PRESENCE_DEVICE,))
    conn.commit()
    t2 = store.utcnow().replace(microsecond=0) - timedelta(minutes=30)
    run(t2, [(23.0, 50, 1250)] * 25)
    high = events("AIR_HIGH")
    check("the window scenarios above were high too, nobody home then",
          len(high) == 3 and all(h.startswith("no push yet (nobody home)") for h in high[:2]))
    check("CO₂ ≥ 1200 for 10 min, someone home: AIR_HIGH pushed once",
          high[2].startswith("sent, CO₂ 1250 ppm") and pushes == ["CO₂ 1250 ppm: open a window for 5-10 minutes."])
    oks = len(events("AIR_OK"))
    run(t2 + timedelta(seconds=25 * 30), [(23.0, 50, 1000)] * 5)
    check("1000 ppm: same excursion", len(events("AIR_HIGH")) == 3 and len(events("AIR_OK")) == oks)
    run(t2 + timedelta(seconds=30 * 30), [(23.0, 50, 850)])
    check("below 900: AIR_OK, replacing the push", len(events("AIR_OK")) == oks + 1
          and events("AIR_OK")[-1].startswith("sent, ") and pushes[-1] == "CO₂ is down to 850 ppm.")

    # The node sends CO₂ and temperature/humidity as separate messages (separate rows): the
    # verdict still compares the indoor air with outside
    conn.execute("DELETE FROM readings"); conn.commit()
    store.set_state("air:co2_high", "")
    air.WEATHER = {"at": time.time(), "temp": 24.0, "humidity": 90, "precipitation": 0}
    t3 = store.utcnow().replace(microsecond=0) - timedelta(minutes=12)
    conn = sqlite3.connect(config.DB)
    for i in range(24):
        ts = (t3 + timedelta(seconds=i * 30)).strftime("%Y-%m-%d %H:%M:%S")
        if i % 3:
            conn.execute("INSERT INTO readings (device, ts, temp, humidity) VALUES (?, ?, 23.0, 50)",
                         (config.AIR_DEVICE, ts))
        else:
            conn.execute("INSERT INTO readings (device, ts, co2, co2_ok) VALUES (?, ?, 1300, 1)",
                         (config.AIR_DEVICE, ts))
    conn.commit()
    air.check_air(t3 + timedelta(seconds=23 * 30))
    check("CO₂ and temperature in separate rows: humidity still compared",
          "the outside air is humid" in events("AIR_HIGH")[-1])
    air.WEATHER = None

    # Weather: parsing, the verdicts, and the "no coordinates = no fetch" default
    body = json.dumps({"current": {"temperature_2m": 9.8, "relative_humidity_2m": 80, "precipitation": 0.0}})
    with mock.patch("urllib.request.urlopen", return_value=io.BytesIO(body.encode())) as get:
        w = air.fetch_weather()
        check("Open-Meteo current values", (w["temp"], w["humidity"], w["precipitation"]) == (9.8, 80.0, 0.0)
              and "api.open-meteo.com" in get.call_args.args[0].full_url)
        air.update_weather()
        check("no WEATHER_LAT/LON: no fetch", get.call_count == 1 and air.weather() is None)
    air.WEATHER = dict(w)
    check("weather in the text", air.outside_text(air.weather()) == "outside 9.8 °C 80 %")
    check("cold outside air is drier: just air", air.air_advice(23.0, 50) == "open a window for 5-10 minutes")
    air.WEATHER["precipitation"] = 0.4
    check("raining: tilt", air.air_advice(23.0, 50) == "it's raining, tilt a window for a while")
    air.WEATHER.update(temp=24.0, humidity=90, precipitation=0)
    check("muggy outside: keep it short", air.air_advice(23.0, 50) == "the outside air is humid, keep it short")
    air.WEATHER["at"] = time.time() - config.WEATHER_MAX_AGE - 1
    check("stale weather counts as none", air.weather() is None)
    check("absolute humidity", abs(air.absolute_humidity(22, 50) - 9.7) < 0.1
          and abs(air.absolute_humidity(5, 90) - 6.1) < 0.1)


# ---- test_issue245_air_pushes ----
# #245 step 2: the air pushes. "Time to air out" while CO₂ stays high and someone is home
# (postponed by quiet hours and while nobody is home, again every 3 h, "Air is fresh again"
# after it), "Close the window?" once per spell and "Window still open?" when the geofence arms.

def test_issue245_air_pushes(env):
    import sqlite3
    import server
    import config, store, alerts, air, api
    server.prepare()

    pushes = []
    ok = [True]
    alerts.send_push = lambda title, body, data=None: pushes.append((title, body, data)) or ok[0]
    conn = sqlite3.connect(config.DB)

    def feed(start, end, co2=None, temp=None):
        """A reading every 30 s from [start] to [end] (CO₂ and temperature rows, like the node)."""
        ts = start
        while ts <= end:
            stamp = ts.strftime("%Y-%m-%d %H:%M:%S")
            if co2 is not None:
                conn.execute("INSERT INTO readings (device, ts, co2, co2_ok) VALUES (?, ?, ?, 1)",
                             (config.AIR_DEVICE, stamp, co2))
            if temp is not None:
                conn.execute("INSERT INTO readings (device, ts, temp, humidity) VALUES (?, ?, ?, 50)",
                             (config.AIR_DEVICE, stamp, temp))
            ts += timedelta(seconds=30)
        conn.commit()

    def at(now, co2=None, temp=None):
        """The last 10 min of readings up to [now], then one check at [now]."""
        conn.execute("DELETE FROM readings"); conn.commit()
        feed(now - timedelta(minutes=10), now, co2, temp)
        air.check_air(now)

    def events(kind):
        return [v for (v,) in conn.execute("SELECT value FROM events WHERE type = ? ORDER BY id", (kind,))]

    def home(yes):
        conn.execute("DELETE FROM presence_readings")
        if yes:
            conn.execute("INSERT INTO presence_readings (device, ts, occupied) VALUES (?, datetime('now'), 1)",
                         (config.PRESENCE_DEVICE,))
        conn.commit()

    quiet = quiet_now

    t = store.utcnow().replace(microsecond=0) - timedelta(hours=10)
    home(True)

    # Quiet hours postpone the push until they end
    quiet(True)
    at(t, co2=1300)
    check("quiet hours: no push, logged why", pushes == []
          and events("AIR_HIGH") == ["no push yet (quiet hours), CO₂ 1300 ppm for 10 min, no weather"])
    at(t + timedelta(minutes=1), co2=1300)
    check("...still nothing while they last, and logged once", pushes == [] and len(events("AIR_HIGH")) == 1)
    quiet(False)
    at(t + timedelta(minutes=2), co2=1300)
    check("after quiet hours: Time to air out",
          pushes == [("Time to air out", "CO₂ 1300 ppm: open a window for 5-10 minutes.",
                      {"event": "AIR", "device": "co2"})]
          and events("AIR_HIGH")[-1].startswith("sent, CO₂ 1300 ppm"))
    at(t + timedelta(minutes=3), co2=1300)
    check("...once", len(pushes) == 1)

    # Reminder every AIR_REMINDER_HOURS while it stays high
    at(t + timedelta(hours=2, minutes=59), co2=1300)
    check("not before 3 h", len(pushes) == 1)
    at(t + timedelta(hours=3, minutes=2), co2=1350)
    check("after 3 h: reminder", len(pushes) == 2 and pushes[-1][1].startswith("CO₂ still 1350 ppm after 3 h"))
    at(t + timedelta(hours=4), co2=1100)
    check("between 900 and 1200: same excursion, no push", len(pushes) == 2 and events("AIR_OK") == [])

    # The switch off: muted, logged once per reminder period
    store.set_state("notify:air", "0")
    at(t + timedelta(hours=6, minutes=3), co2=1300)
    at(t + timedelta(hours=6, minutes=4), co2=1300)
    check("switched off: no push, muted once", len(pushes) == 2
          and sum(e.startswith("muted (off)") for e in events("AIR_HIGH")) == 1)
    store.set_state("notify:air", "1")

    # Fresh again: replaces the push on the phone, and the excursion is over
    at(t + timedelta(hours=6, minutes=30), co2=850)
    check("below 900: Air is fresh again", pushes[-1] == ("Air is fresh again", "CO₂ is down to 850 ppm.",
                                                          {"event": "AIR", "device": "co2"})
          and store.get_state("air:co2_high", "x") == "" and store.get_state("air:co2_push", "x") == "")

    # A failed send is retried after AIR_RETRY_MINUTES, not every minute
    t2 = t + timedelta(hours=7)
    ok[0] = False
    at(t2, co2=1300)
    at(t2 + timedelta(minutes=1), co2=1300)
    check("failed: logged once", len(pushes) == 4 and events("AIR_HIGH")[-1].startswith("failed, "))
    ok[0] = True
    at(t2 + timedelta(minutes=config.AIR_RETRY_MINUTES + 1), co2=1300)
    check("...retried after 15 min", len(pushes) == 5 and events("AIR_HIGH")[-1].startswith("sent, "))
    at(t2 + timedelta(minutes=30), co2=800)
    check("...and replaced when fresh", pushes[-1][0] == "Air is fresh again")

    # Nobody home: no push, until someone is back and it's still high
    home(False)
    t3 = t + timedelta(hours=8)
    at(t3, co2=1300)
    check("nobody home: no push", len(pushes) == 6 and events("AIR_HIGH")[-1].startswith("no push yet (nobody home)"))
    home(True)
    at(t3 + timedelta(hours=1, minutes=10), co2=1250)
    check("home again, still high: pushed", len(pushes) == 7 and pushes[-1][1].startswith("CO₂ still 1250 ppm after 1 h"))
    at(t3 + timedelta(hours=1, minutes=20), co2=800)
    pushes.clear()

    # Weather changes the advice, not whether it pushes
    air.WEATHER = {"at": time.time(), "temp": 12.0, "humidity": 80, "precipitation": 0.6}
    at(t3 + timedelta(hours=1, minutes=40), co2=1300)
    check("raining: tilt the window", pushes[-1][1] == "CO₂ 1300 ppm: it's raining, tilt a window for a while.")
    at(t3 + timedelta(hours=1, minutes=50), co2=800)

    # "Close the window?": open 20+ min, the air fresh, much colder outside
    pushes.clear()
    t4 = t + timedelta(hours=9)
    since = (t4 - timedelta(minutes=25)).strftime("%Y-%m-%d %H:%M:%S")
    store.set_state("air:window", f"{since}|23.0")
    air.WEATHER = {"at": time.time(), "temp": 18.0, "humidity": 60, "precipitation": 0}
    at(t4, co2=500, temp=21.0)
    check("mild outside: no nudge", pushes == [] and store.get_state("air:window") != "")
    air.WEATHER["temp"] = 6.0
    quiet(True)
    at(t4 + timedelta(minutes=1), co2=500, temp=21.0)
    check("quiet hours: postponed", pushes == [])
    quiet(False)
    at(t4 + timedelta(minutes=2), co2=500, temp=21.0)
    check("cold outside, CO₂ low, 25+ min: Close the window?", len(pushes) == 1
          and pushes[0][0] == "Close the window?" and pushes[0][2] == {"event": "AIR", "device": "window"}
          and events("WINDOW_CLOSE")[-1].startswith("sent, open 27 min"))
    at(t4 + timedelta(minutes=3), co2=500, temp=21.0)
    check("...once per spell", len(pushes) == 1)

    # "Window still open?" when the phone's geofence arms occupancy during a spell
    c = api.app.test_client()
    auth = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
    store.set_state("air:window", f"{(store.utcnow() - timedelta(minutes=12)):%Y-%m-%d %H:%M:%S}|23.0")
    c.post("/api/occupancy_arm", json={"armed": True, "source": "manual"}, headers=auth)
    c.post("/api/occupancy_arm", json={"armed": False, "source": "location"}, headers=auth)
    check("manual arm or disarm: no window push", len(pushes) == 1)
    r = c.post("/api/occupancy_arm", json={"armed": True, "source": "location"}, headers=auth)
    check("leaving with a window open: Window still open?", r.status_code == 200 and len(pushes) == 2
          and pushes[-1] == ("Window still open?", "You left home and a window has been open for 12 min.",
                             {"event": "AIR", "device": "window"}))
    store.set_state("air:window", "")
    c.post("/api/occupancy_arm", json={"armed": True, "source": "location"}, headers=auth)
    check("...no spell, no push", len(pushes) == 2)

    # The switch in the notification settings
    r = c.get("/api/notification_settings", headers=auth)
    check("air switch in the settings, on by default", r.get_json()["air"] is True)
    air.WEATHER = None


# ---- test_issue396_window_left_once ----
# #396: "Window still open?" pushes once per window spell, not on every location arm (GPS
# jitter at the geofence edge, or a retried arm). A failed send is tried again on the next leave.

def test_issue396_window_left_once(env):
    import server
    import alerts, api, store
    server.prepare()

    pushes = []
    ok = [True]
    alerts.send_push = lambda title, body, data=None: pushes.append(title) or ok[0]
    c = api.app.test_client()
    auth = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}

    def leave():
        r = c.post("/api/occupancy_arm", json={"armed": True, "source": "location"}, headers=auth)
        assert r.status_code == 200

    def spell(minutes_ago):
        store.set_state("air:window", f"{(store.utcnow() - timedelta(minutes=minutes_ago)):%Y-%m-%d %H:%M:%S}|23.0")

    spell(12)
    leave()
    check("first leave: pushed", pushes == ["Window still open?"])
    leave()
    leave()
    check("jitter / retried arm in the same spell: no more pushes", len(pushes) == 1)

    # A new spell pushes again
    spell(3)
    leave()
    check("a new spell: pushed again", len(pushes) == 2)

    # A failed send isn't remembered, so the next leave tries again
    spell(5)
    ok[0] = False
    leave()
    check("failed: tried", len(pushes) == 3)
    ok[0] = True
    leave()
    check("...and tried again on the next leave", len(pushes) == 4)
    leave()
    check("...then once", len(pushes) == 4)


# ---- test_issue177_mould_risk ----
# #177: /api/air mould_risk: each of the last 3 complete hours above 60 %RH.

def test_issue177_mould_risk(env):
    import base64, sqlite3
    import server, config, api
    server.prepare()
    c = api.app.test_client(); A = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
    risk = lambda: c.get("/api/air", headers=A).get_json()["mould_risk"]

    def hours(*values):
        """One reading in the middle of each of the last len(values) complete hours, oldest first."""
        con = sqlite3.connect(config.DB)
        con.execute("DELETE FROM readings")
        for i, v in enumerate(values):
            ago = len(values) - i   # hours back from the start of the current hour
            con.execute("""INSERT INTO readings (device, ts, humidity, pressure)
                           VALUES ('home_ping_esp32', datetime(strftime('%Y-%m-%d %H:30:00','now'), ?), ?, 1010)""",
                        (f"-{ago} hours", v))
        con.commit(); con.close()

    check("no data: false", risk() is False)
    hours(65, 70, 62)
    check("3 humid hours: true", risk() is True)
    hours(65, 59, 70)
    check("one hour at 59 %: false", risk() is False)
    hours(70, 70)
    check("only 2 hours of data: false", risk() is False)
    hours(60.0, 61, 61)
    check("exactly 60 % is not above: false", risk() is False)
    hours(80, 65, 70, 62)   # the 4th hour back doesn't matter
    check("older hours ignored: true", risk() is True)
    con = sqlite3.connect(config.DB)
    con.execute("INSERT INTO readings (device, ts, humidity) VALUES ('x', datetime('now'), 30)"); con.commit(); con.close()
    check("the current (incomplete) hour doesn't count", risk() is True)


# ---- test_issue426_aired_today ----
# #426: /api/air's aired_today: the window spells that ended since local midnight, with the
# minutes their WINDOW_CLOSED logged, plus one still open counted up to now.

def test_issue426_aired_today(env):
    import server
    import api, store
    from store import db
    server.prepare()

    auth = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
    client = api.app.test_client()
    aired = lambda: client.get("/api/air", headers=auth).get_json()["aired_today"]

    def closed(value, when="datetime('now')"):
        with db() as conn:
            conn.execute(f"INSERT INTO events (device, ts, type, value) VALUES ('home_ping_esp32', {when}, 'WINDOW_CLOSED', ?)",
                         (value,))

    check("nothing yet", aired() == {"count": 0, "minutes": 0})
    # Yesterday's (an hour before local midnight) doesn't count
    closed("after 30 min (temperature rising), inside 21.0 °C", "datetime('now', 'localtime', 'start of day', '-1 hours', 'utc')")
    check("yesterday's: not counted", aired() == {"count": 0, "minutes": 0})
    closed("after 13 min (temperature rising), inside 21.6 °C, CO₂ 480 ppm")
    closed("after 9 min (CO₂ rising), inside 22.0 °C")
    check(f"two today ({aired()})", aired() == {"count": 2, "minutes": 22})
    closed("garbled")
    check("one without a duration still counts", aired() == {"count": 3, "minutes": 22})
    # One still open, 12 min in
    store.set_state("air:window", f"{(store.utcnow() - timedelta(minutes=12)):%Y-%m-%d %H:%M:%S}|23.0")
    check(f"plus the open one ({aired()})", aired() == {"count": 4, "minutes": 34})


# ---- test_issue427_weekly_summary ----
# #427: the weekly summary push on Sunday evening: night CO₂ against the week before, times
# aired, fridge door pushes, restarts and server warnings; once per week, switch "weekly".

def test_issue427_weekly_summary(env):
    import server
    import alerts, api, store, weekly
    from store import db, get_state, set_state
    server.prepare()

    m = alerts.messaging
    m.Message = lambda **kw: kw
    pushed = []
    m.send.side_effect = lambda msg: pushed.append((msg["data"]["title"], msg["data"]["body"], msg["data"]["event"])) or "id"
    auth = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
    client = api.app.test_client()

    # --- hourly: night CO₂ 900 this week, 1000 the week before; days 2000 (not night)
    now = store.utcnow()
    week_ago = now - timedelta(days=7)
    top = now.replace(minute=0, second=0, microsecond=0)
    rows = []
    for h in range(1, 14 * 24):
        hour = top - timedelta(hours=h)
        if abs(hour - week_ago) <= timedelta(hours=1):
            continue   # away from the edge of the window
        local = hour.replace(tzinfo=timezone.utc).astimezone().hour
        night = local >= 22 or local < 7
        co2 = (900 if hour > week_ago else 1000) if night else 2000
        rows.append((hour.strftime("%Y-%m-%d %H:%M:%S"), co2))

    def event(device, type_, value="sent", days=1):
        with db() as conn:
            conn.execute("INSERT INTO events (device, ts, type, value) VALUES (?, datetime('now', ?), ?, ?)",
                         (device, f"-{days} days", type_, value))

    with db() as conn:
        conn.executemany("INSERT INTO hourly (hour, co2_avg) VALUES (?, ?)", rows)
    for _ in range(3):
        event("home_ping_esp32", "WINDOW_OPEN", "CO₂ -94 ppm")
    event("home_ping_esp32", "WINDOW_OPEN", days=8)                 # last week's
    event("fridge_temp_esp32", "FRIDGE_DOOR_OPEN")
    event("fridge_temp_esp32", "FRIDGE_DOOR_OPEN", "muted (off), temp=7.8", days=3)
    event("fridge_temp_esp32", "RESTART", days=2)
    event("fridge_temp_esp32", "RESTART", days=3)
    event("home_ping_esp32", "RESTART")
    event("backup", "WATCHDOG_BACKUP")
    event("backup", "WATCHDOG_BACKUP_OK")
    event("disk", "WATCHDOG_DISK", days=10)                           # before this week

    s = weekly.summary()
    check(f"summary ({s})", s == {"night_co2": 900, "night_co2_before": 1000, "aired": 3, "fridge_door": 2,
                                   "restarts": {"fridge_temp_esp32": 2, "home_ping_esp32": 1},
                                   "warnings": ["backup"]})
    body = weekly.text(s)
    check(f"text ({body})", body == "Night CO₂ 900 ppm (−100 on last week) · aired 3× · fridge door 2× · "
                                    "3 restarts (Fridge 2, Main node 1) · server warning: backup")
    quiet = {"night_co2": None, "night_co2_before": None, "aired": 0, "fridge_door": 0, "restarts": {}, "warnings": []}
    check(f"a quiet week ({weekly.text(quiet)})",
          weekly.text(quiet) == "Not aired · fridge door fine · no restarts · server all fine")
    check("no week before: no comparison",
          weekly.text({**quiet, "night_co2": 850}).startswith("Night CO₂ 850 ppm · "))
    check("two warnings", weekly.text({**quiet, "warnings": ["backup", "disk"]}).endswith("server warnings: backup, disk"))
    check("the same as last week",
          weekly.text({**quiet, "night_co2": 850, "night_co2_before": 850}).startswith("Night CO₂ 850 ppm (same as last week) · "))

    # --- when: Sunday from 19:00 local, once per ISO week
    sunday = datetime(2026, 11, 15, 19, 5)
    check("Saturday: no", weekly.check_weekly(sunday - timedelta(days=1)) is None)
    check("Sunday 18:59: no", weekly.check_weekly(sunday.replace(hour=18, minute=59)) is None and pushed == [])
    check("Sunday 19:05: sent", weekly.check_weekly(sunday) == "sent")
    check(f"pushed once, event WEEKLY ({pushed})", pushed == [("Your week at home", body, "WEEKLY")])
    check("again at 19:10: no", weekly.check_weekly(sunday + timedelta(minutes=5)) is None and len(pushed) == 1)
    check("Monday: no", weekly.check_weekly(sunday + timedelta(hours=6)) is None and len(pushed) == 1)
    check("next Sunday: sent", weekly.check_weekly(sunday + timedelta(days=7)) == "sent" and len(pushed) == 2)
    with db() as conn:
        logged = [r[0] for r in conn.execute("SELECT value FROM events WHERE type = 'WEEKLY_SUMMARY'")]
    check(f"logged ({logged})", logged == [f"sent, {body}"] * 2)

    # --- quiet hours postpone it; a failed send is tried again
    pushed.clear()
    set_state("weekly_sent", "")
    quiet_now()
    check("quiet hours: held", weekly.check_weekly(sunday) is None and pushed == [] and get_state("weekly_sent") == "")
    quiet_now(on=False)
    m.send.side_effect = RuntimeError("FCM down")
    check("failed: not marked", weekly.check_weekly(sunday) is False and get_state("weekly_sent") == "")
    m.send.side_effect = lambda msg: pushed.append(msg["data"]["title"]) or "id"
    check("then sent", weekly.check_weekly(sunday + timedelta(minutes=5)) == "sent" and pushed == ["Your week at home"])

    # --- the switch
    check("on by default", client.get("/api/notification_settings", headers=auth).get_json()["weekly"] is True)
    r = client.post("/api/notification_settings", json={"weekly": False}, headers=auth)
    check("switch in the settings", r.status_code == 200 and r.get_json()["weekly"] is False)
    pushed.clear()
    set_state("weekly_sent", "")
    check("switched off: muted, no push", weekly.check_weekly(sunday) == "muted" and pushed == []
          and get_state("weekly_sent") == "2026-W46")
