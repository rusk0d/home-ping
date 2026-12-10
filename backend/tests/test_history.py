"""History: the hourly table and rollup, /api/hourly and /api/daily, the retained 24 h topic, raw retention.

Grouped by behaviour (#505); each section is one former test_issue<N> file, its
docstring kept as a comment.
"""
import base64
import json
from datetime import timedelta, timezone

from support import check


# ---- test_issue82_history ----
# #82 history: /api/hourly?days=N, avg_co2/avg_pressure, validation.

def test_issue82_history(env):
    import os, base64, sqlite3
    from datetime import datetime, timedelta, timezone
    os.environ.update(DASH_USER="u", DASH_PASS="p", MQTT_USER="m", MQTT_PASS="m", TZ="Europe/Budapest")
    import server
    import config, ingest, api, store
    server.prepare()   # importing does no work (#73)
    con = sqlite3.connect(config.DB)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    fmt = lambda d: d.strftime("%Y-%m-%d %H:%M:%S")
    for days_ago in range(0, 8):
        t = fmt(now - timedelta(days=days_ago))
        con.execute("INSERT INTO readings (device, ts, temp, humidity) VALUES ('home_ping_esp32', ?, 20, 50)", (t,))
        con.execute("INSERT INTO readings (device, ts, co2, pressure) VALUES ('co2', ?, 800, 1010)", (t,))
        con.execute("INSERT INTO readings (device, ts, co2) VALUES ('co2', ?, 1000)", (t,))
        con.execute("INSERT INTO presence_readings (device, ts, occupied) VALUES ('home_ping_esp32', ?, 1)", (t,))
    con.commit()
    # Past days come from the hourly table since #173: roll the inserted rows up, like the
    # backend does every 5 min (prepare() already ran on the empty DB, so start over)
    con.execute("DELETE FROM system_state WHERE key = 'hourly_until'"); con.commit()
    store.rollup_hourly()
    # ...and they no longer need the raw rows: drop those before today
    con.execute("DELETE FROM readings WHERE ts < datetime('now','localtime','start of day','utc')")
    con.execute("DELETE FROM presence_readings WHERE ts < datetime('now','localtime','start of day','utc')")
    con.commit()
    c = api.app.test_client(); A = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
    get = lambda path: c.get(path, headers=A)

    h1 = get("/api/hourly").get_json()
    check("default = today only: 1 row", len(h1) == 1)
    r = h1[0]
    check("fields", set(r) == {"hour", "avg_temp", "avg_humidity", "avg_co2", "avg_pressure", "avg_occupancy",
                               "avg_fridge", "min_fridge", "max_fridge"})
    check("co2 avg across devices = 900, pressure 1010", r["avg_co2"] == 900 and r["avg_pressure"] == 1010.0)
    check("temp/hum/occ", r["avg_temp"] == 20 and r["avg_humidity"] == 50 and r["avg_occupancy"] == 100)
    h7 = get("/api/hourly?days=7").get_json()
    check("days=7: 7 rows (today + 6 days, 7-day-old row excluded)", len(h7) == 7)
    check("newest first", h7[0]["hour"] > h7[-1]["hour"])
    check("past days from the hourly table: same values", all(
        r["avg_temp"] == 20 and r["avg_humidity"] == 50 and r["avg_co2"] == 900 and r["avg_pressure"] == 1010
        and r["avg_occupancy"] == 100 for r in h7))
    check("days=1 same as default", get("/api/hourly?days=1").get_json() == h1)
    for bad in ["0", "8", "abc", "-1", "2.5"]:
        rv = get(f"/api/hourly?days={bad}")
        check(f"days={bad} -> 400 JSON error", rv.status_code == 400 and "error" in rv.get_json())
    check("hourly_occupancy() default unchanged", len(ingest.hourly_occupancy()) == 1)


# ---- test_issue129_hourly_table ----
# #129: the hourly table (rollup from the raw tables) and /api/daily.

def test_issue129_hourly_table(env):
    import server, api
    from store import db, rollup_hourly, utcnow
    server.prepare()
    c = api.app.test_client()
    auth = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}

    hour = utcnow().replace(minute=0, second=0, microsecond=0)   # current hour (incomplete)
    def ts(h_ago, minute):
        return (hour - timedelta(hours=h_ago) + timedelta(minutes=minute)).strftime("%Y-%m-%d %H:%M:%S")
    def key(h_ago):
        return (hour - timedelta(hours=h_ago)).strftime("%Y-%m-%d %H:%M:%S")
    with db() as conn:
        conn.executemany("INSERT INTO readings (device, ts, temp, humidity, pressure, co2) VALUES ('home_ping_esp32', ?, ?, ?, ?, ?)", [
            (ts(30, 10), 20.0, 40.0, 1010.0, None),
            (ts(30, 40), 22.0, 50.0, 1012.0, None),
            (ts(30, 20), None, None, None, 600),
            (ts(30, 50), None, None, None, 900),
            (ts(2, 5), 23.0, 45.0, 1011.0, 700),
            (ts(0, 1), 25.0, 45.0, 1011.0, 800),     # current hour: not rolled up yet
        ])
        conn.executemany("INSERT INTO presence_readings (device, ts, occupied) VALUES (?, ?, ?)", [
            ("home_ping_esp32", ts(30, 0), 1), ("home_ping_esp32", ts(30, 30), 0),
            ("home_ping_esp32", ts(5, 0), 1),                 # an hour with radar data only
            ("hallway_presence_esp32", ts(2, 0), 1),          # other radars don't count
        ])
        conn.execute("DELETE FROM hourly")   # prepare() already rolled up (nothing then)
        conn.execute("DELETE FROM system_state WHERE key = 'hourly_until'")

    check("first run backfills", rollup_hourly() == 3)
    with db() as conn:
        rows = {r[0]: r for r in conn.execute("SELECT * FROM hourly")}
    check("complete hours only", set(rows) == {key(30), key(5), key(2)})
    check("avg/min/max", rows[key(30)][1:13] == (21.0, 20.0, 22.0, 45.0, 40.0, 50.0, 750.0, 600, 900, 1011.0, 1010.0, 1012.0))
    check("occupancy % of the main radar", rows[key(30)][13] == 50.0 and rows[key(5)][13] == 100.0 and rows[key(2)][13] is None)
    check("radar-only hour", rows[key(5)][1] is None)

    check("nothing new: no work", rollup_hourly() == 0)
    # An hour later: the hour before the last run's stop is redone (no data), the then-complete hour added
    check("next hour", rollup_hourly(now=utcnow() + timedelta(hours=1)) == 1)
    with db() as conn:
        check("current hour now stored", conn.execute("SELECT temp_avg FROM hourly WHERE hour = ?", (key(0),)).fetchone() == (25.0,))
        conn.execute("DELETE FROM hourly WHERE hour = ?", (key(0),))   # keep the day sums below simple

    # /api/daily: grouped by local date, newest first
    local_date = lambda h_ago: (hour - timedelta(hours=h_ago)).replace(tzinfo=timezone.utc).astimezone().date().isoformat()
    d = c.get("/api/daily?days=3", headers=auth).get_json()
    by_date = {x["date"]: x for x in d}
    check("newest first", [x["date"] for x in d] == sorted(by_date, reverse=True))
    day30 = by_date[local_date(30)]
    if local_date(30) not in {local_date(5), local_date(2)}:
        check("day values", day30["avg_temp"] == 21.0 and day30["min_temp"] == 20.0 and day30["max_temp"] == 22.0
              and day30["max_co2"] == 900 and day30["avg_co2"] == 750 and day30["occupied_hours"] == 0.5 and day30["hours"] == 1)
    check("total hours", sum(x["hours"] for x in d) == 3)
    check("occupied hours summed", round(sum(x["occupied_hours"] or 0 for x in d), 2) == 1.5)
    check("days=1 is today only", all(x["date"] == local_date(0) for x in c.get("/api/daily?days=1", headers=auth).get_json()))
    for bad in ("0", "401", "x"):
        check(f"days={bad} -> 400", c.get(f"/api/daily?days={bad}", headers=auth).status_code == 400)
    check("needs the login", c.get("/api/daily").status_code == 401)


# ---- test_issue132_history_topic ----
# #132: retained home/backend/history_24h, hourly averages of the last 24 complete hours.

def test_issue132_history_topic(env):
    import server, state, ingest
    from store import db, utcnow
    server.prepare()

    hour = utcnow().replace(minute=0, second=0, microsecond=0)   # start of the current hour
    def at(h_ago, minute):
        return (hour - timedelta(hours=h_ago) + timedelta(minutes=minute)).strftime("%Y-%m-%d %H:%M:%S")
    rows = [
        (at(0, 1), 30.0, 60.0, None, None),     # current hour: not complete, left out
        (at(1, 10), 22.0, 40.0, 1010.0, None),  # an hour ago: env + CO2 rows averaged
        (at(1, 40), 23.0, 42.0, 1012.0, None),
        (at(1, 20), None, None, None, 700),
        (at(1, 50), None, None, None, 801),
        (at(3, 5), 21.0, None, None, None),     # only temperature that hour
        (at(24, 0), 19.0, 50.0, 1000.0, 500),   # exactly 24 h before the current hour: in
        (at(25, 30), 18.0, 50.0, 1000.0, 500),  # older: out
    ]
    with db() as conn:
        conn.executemany("INSERT INTO readings (device, ts, temp, humidity, pressure, co2) VALUES ('home_ping_esp32', ?, ?, ?, ?, ?)", rows)

    h = ingest.history_24h()["hours"]
    iso = lambda h_ago: (hour - timedelta(hours=h_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    check("only complete hours of the last 24, oldest first", [x["start"] for x in h] == [iso(24), iso(3), iso(1)])
    check("averages, rounded", h[2] == {"start": iso(1), "temp": 22.5, "humidity": 41.0, "pressure": 1011.0, "co2": 750})
    check("missing values are null", h[1] == {"start": iso(3), "temp": 21.0, "humidity": None, "pressure": None, "co2": None})

    sent = []
    class FakeClient:
        def publish(self, topic, payload, qos=0, retain=False):
            sent.append((topic, json.loads(payload), retain))
    state.mqttc = FakeClient()
    ingest.publish_summaries()
    topics = {t: (p, r) for t, p, r in sent}
    check("both retained summaries published", set(topics) == {"home/backend/occupancy_hourly", "home/backend/history_24h"}
          and all(r for _, r in topics.values()))
    check("history payload", topics["home/backend/history_24h"][0]["hours"] == h)

    # One failing publish doesn't stop the other
    sent.clear()
    orig = ingest.publish_hourly_occupancy
    ingest.publish_hourly_occupancy = lambda: 1 / 0
    try:
        ingest.publish_summaries()
    finally:
        ingest.publish_hourly_occupancy = orig
    check("history still published", [t for t, _, _ in sent] == ["home/backend/history_24h"])


# ---- test_issue173_raw_retention ----
# #173: raw readings are kept RAW_RETENTION_DAYS (2); the hourly table keeps the history.

def test_issue173_raw_retention(env):
    import sqlite3
    import server, config, store
    server.prepare()
    con = sqlite3.connect(config.DB)
    for table, cols in (("readings", "device, ts, temp"), ("presence_readings", "device, ts, occupied")):
        for age, v in (("-49 hours", 1), ("-47 hours", 2)):
            con.execute(f"INSERT INTO {table} ({cols}) VALUES ('home_ping_esp32', datetime('now',?), ?)", (age, v))
    con.commit()
    con.execute("DELETE FROM system_state WHERE key = 'hourly_until'"); con.commit()
    store.rollup_hourly()
    check("rollup saw both rows before the prune", con.execute("SELECT COUNT(*) FROM hourly").fetchone()[0] >= 1)

    store.log_to_db("home_ping_esp32", 21.0, 45.0, 100)
    store.log_presence("home_ping_esp32", 1, 1, 0, 0, 100, 50, -60, 100, 1)
    check("an insert doesn't prune (#304)", con.execute("SELECT COUNT(*) FROM presence_readings").fetchone()[0] == 3)
    store.prune()   # the summaries pass, after the rollup (#304)
    check("readings: > 2 days old pruned, < 2 days kept",
          sorted(r[0] for r in con.execute("SELECT temp FROM readings")) == [2, 21.0])
    check("presence_readings: same", con.execute("SELECT COUNT(*) FROM presence_readings").fetchone()[0] == 2)
    check("hourly is never pruned", con.execute("SELECT COUNT(*) FROM hourly").fetchone()[0] >= 1)
    con.close()
