"""The database: schema, migrations, indexes, retention, UTC timestamps, WAL.

Grouped by behaviour (#505); each section is one former test_issue<N> file, its
docstring kept as a comment.
"""
import sqlite3

from support import BACKEND, check


# ---- test_issue09_soil_removed ----
# #9: soil feature removed. Old DB keeps working, soil table dropped, endpoints gone.

def test_issue09_soil_removed(env):
    import json, base64, sqlite3, types
    import server
    import config, alerts, ingest, api, schema
    server.prepare()   # importing does no work (#73)
    def tables():
        con = sqlite3.connect(config.DB); t = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}; con.close(); return t
    # Simulate an old DB that still has soil_readings, then restart
    con = sqlite3.connect(config.DB)
    con.execute("CREATE TABLE IF NOT EXISTS soil_readings (id INTEGER PRIMARY KEY, device TEXT, ts TIMESTAMP, moisture INTEGER, raw_value INTEGER)")
    con.execute("INSERT INTO soil_readings (device, moisture, raw_value) VALUES ('soil_sensor_01', 40, 2000)")
    con.commit(); con.close()
    schema.init_db()
    check("soil_readings dropped on start", "soil_readings" not in tables())
    check("other tables still there", {"readings", "presence_readings", "devices", "events", "system_state"} <= tables())
    c = api.app.test_client()
    auth = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
    for path in ["/api/soil/latest", "/api/soil/history", "/api/soil/stats24h"]:
        check(f"{path} -> 404", c.get(path, headers=auth).status_code == 404)
    check("/api/latest_all still 200", c.get("/api/latest_all", headers=auth).status_code == 200)
    errors = []
    import logging
    class _Errors(logging.Handler):   # MQTT handler errors are logged since #66
        def emit(self, r): errors.append(r.getMessage())
    logging.getLogger("ingest").addHandler(_Errors(level=logging.ERROR))
    ingest.on_message(None, None, types.SimpleNamespace(retain=False, topic="home/esp32/soil", payload=json.dumps({"device": "soil_sensor_01", "moisture": 10, "raw": 3000}).encode()))
    check("stray soil message: no handler error", not errors)
    check("no soil push sent", not any("SOIL" in str(cl) for cl in alerts.messaging.send.call_args_list))


# ---- test_issue14_migration_and_nulls ----
# #14 part 3: migration from the old readings layout, object responses, nulls, one confidence.

def test_issue14_migration_and_nulls(env):
    import os, json, base64, sqlite3, types

    # Old production layout with data, created BEFORE the server starts
    con = sqlite3.connect("data.db")
    con.execute("""CREATE TABLE readings (id INTEGER PRIMARY KEY AUTOINCREMENT, device TEXT, ts TIMESTAMP,
                   temp REAL, humidity REAL, uptime INTEGER, occupied INTEGER, occupancy_confidence INTEGER,
                   dark INTEGER, co2 INTEGER, pressure REAL)""")
    con.execute("INSERT INTO readings (device, ts, temp, humidity, uptime, occupied, occupancy_confidence, dark, co2, pressure) "
                "VALUES ('home_ping_esp32', datetime('now','-1 minutes'), 22.5, 45.0, 100, 0, 0, 0, NULL, 1013.2)")
    con.execute("INSERT INTO readings (device, ts, temp, humidity, uptime, occupied, occupancy_confidence, dark, co2, pressure) "
                "VALUES ('co2_sensor_esp32', datetime('now','-1 minutes'), NULL, NULL, 50, 0, 0, 0, 950, NULL)")
    con.commit(); con.close()

    def q(sql):
        """Query data.db and close the connection (Windows can't delete an open file)."""
        con = sqlite3.connect("data.db")
        try:
            return con.execute(sql).fetchall()
        finally:
            con.close()

    import server
    import config, ingest, api, schema
    server.prepare()   # importing does no work (#73)
    assert config.DB == "data.db", config.DB

    cols = [r[1] for r in q("PRAGMA table_info(readings)")]
    check("migration dropped occupied/occupancy_confidence/dark", not {"occupied", "occupancy_confidence", "dark"} & set(cols))
    check("migration kept the other columns", cols == ["id", "device", "ts", "temp", "humidity", "uptime", "co2", "pressure", "co2_ok", "alert"])
    check("migration kept the rows", q("SELECT COUNT(*) FROM readings")[0][0] == 2)
    schema.init_db()   # second start: no-op
    check("second start leaves layout alone", [r[1] for r in q("PRAGMA table_info(readings)")] == cols)

    c = api.app.test_client()
    A = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
    get = lambda p: c.get(p, headers=A).get_json()

    # No radar data yet -> nulls
    l = get("/api/latest")
    check("/api/latest is an object", isinstance(l, dict))
    check("/api/latest keys", set(l) == {"ts", "temp", "humidity", "uptime", "online", "occupied", "confidence"})
    check("/api/latest values from migrated row", l["temp"] == 22.5 and l["humidity"] == 45.0)
    check("no radar data: occupied/confidence null", l["occupied"] is None and l["confidence"] is None)
    la = get("/api/latest_all")
    check("latest_all env entry has no always-zero fields", not {"occupied", "occupancy_confidence", "dark"} & set(la["home_ping_esp32"]))
    check("latest_all combined null without radar", la["combined"] == {"occupied": None, "confidence": None})
    st = get("/api/stats24h_combined")
    check("stats: no avg_confidence", "avg_confidence" not in st)
    check("stats: occupancy null without radar data", st["avg_occupancy"] is None and st["occupied_hours"] is None)
    check("stats: temp average from data", st["avg_temp"] == 22.5)
    check("history_combined removed", c.get("/api/history_combined", headers=A).status_code == 404)

    # Radar data arrives
    def radar(dev, occ):
        ingest.on_message(None, None, types.SimpleNamespace(retain=False, topic="home/esp32/presence", payload=json.dumps(
            {"device": dev, "radar_connected": True, "presence": occ, "stationary": occ, "moving": False,
             "distance": 100, "signal": 50 if occ else 0, "rssi": -60, "uptime": 10}).encode()))
    for occ in (True, True, True, False):
        radar("home_ping_esp32", occ)
    l = get("/api/latest")
    check("occupied 1 with 2 of last 3 occupied", l["occupied"] == 1)
    check("confidence 75 (3 of 4 rows in 15 min)", l["confidence"] == 75)
    la = get("/api/latest_all")
    check("radar entry uses 'confidence'", la["home_ping_esp32"].get("confidence") == 75 and "occupancy_confidence" not in la["home_ping_esp32"])
    check("combined confidence == latest confidence", la["combined"]["confidence"] == l["confidence"])
    h = get("/api/hourly")
    check("hourly: no avg_confidence", all("avg_confidence" not in r for r in h))
    check("hourly: occupancy for the current hour", h[0]["avg_occupancy"] == 75)
    check("air band null without co2? (co2 present here)", get("/api/air")["band"] == "fair")
    # env-only message after migration still stored
    ingest.on_message(None, None, types.SimpleNamespace(retain=False, topic="home/esp32/bme280", payload=json.dumps(
        {"device": "home_ping_esp32", "temp_c": 23.0, "humidity": 46.0, "uptime": 200}).encode()))
    check("new env message stored and served", get("/api/latest")["temp"] == 23.0)

    # Empty DB
    os.remove("data.db"); schema.init_db()
    l = get("/api/latest")
    check("empty DB: /api/latest 200 with nulls", l == {"ts": None, "temp": None, "humidity": None, "uptime": None, "online": False, "occupied": None, "confidence": None})
    check("empty DB: stats nulls", all(get("/api/stats24h_combined")[k] is None for k in ("avg_temp", "avg_humidity", "avg_occupancy")))
    check("empty DB: air band null", get("/api/air")["band"] is None)


# ---- test_issue15_unknown_device_row ----
# #15: init_db removes the old "unknown" row the phone used to get. (/api/register_token
# itself was removed in #172.)

def test_issue15_unknown_device_row(env):
    import base64, sqlite3
    import server
    import config, api, schema
    server.prepare()   # importing does no work (#73)
    db = config.DB
    # Simulate an existing DB with the old phone row, then run init_db again (= backend restart)
    con = sqlite3.connect(db)
    con.execute("INSERT OR REPLACE INTO devices VALUES ('unknown', '2026-10-15 10:00:00')")
    con.execute("INSERT OR REPLACE INTO devices VALUES ('home_ping_esp32', '2026-10-15 10:00:00')")
    con.commit(); con.close()
    schema.init_db()
    c = api.app.test_client()
    auth = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
    devices = lambda: [d["device"] for d in c.get("/api/devices", headers=auth).get_json()]
    check("restart removes the old 'unknown' device", devices() == ["home_ping_esp32"])


# ---- test_issue18_indexes_and_retention ----
# #18: indexes exist, statistics gathered, events/devices retention.

def test_issue18_indexes_and_retention(env):
    import base64, sqlite3
    import server
    import config, store, nodes, api, schema
    server.prepare()   # importing does no work (#73)
    db = lambda: sqlite3.connect(config.DB)
    idx = {r[0] for r in db().execute("SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'ix_%'")}
    check("6 indexes created", idx == {"ix_presence_device_id", "ix_presence_device_ts", "ix_readings_device_id", "ix_readings_device_ts", "ix_events_type_ts",
                                       "ix_presence_occupied_id"})
    check("ANALYZE ran (sqlite_stat1 exists)", db().execute("SELECT COUNT(*) FROM sqlite_master WHERE name='sqlite_stat1'").fetchone()[0] == 1)
    schema.init_db()
    check("second start is fine (IF NOT EXISTS)", len({r[0] for r in db().execute("SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'ix_%'")}) == 6)
    con = db()
    con.execute("INSERT INTO events (device, ts, type, value) VALUES ('x', datetime('now','-31 days'), 'RESTART', 'old')")
    con.execute("INSERT INTO events (device, ts, type, value) VALUES ('x', datetime('now','-29 days'), 'RESTART', 'keep')")
    con.execute("INSERT INTO devices VALUES ('retired_node', datetime('now','-31 days'))")
    con.execute("INSERT INTO devices VALUES ('quiet_node', datetime('now','-29 days'))")
    con.commit(); con.close()
    store.log_event("system", "FLAT_OCCUPANCY", "occupied")
    nodes.touch_device("home_ping_esp32")
    store.prune()   # once per summaries pass since #304, not on every insert
    vals = [r[0] for r in db().execute("SELECT value FROM events WHERE device='x'")]
    check("event older than 30 days deleted, 29 days kept", vals == ["keep"])
    devs = {r[0] for r in db().execute("SELECT device FROM devices")}
    check("device unseen 31 days removed, 29 days kept", "retired_node" not in devs and "quiet_node" in devs and "home_ping_esp32" in devs)
    c = api.app.test_client(); A = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
    check("/api/devices lists the remaining ones", {d["device"] for d in c.get("/api/devices", headers=A).get_json()} == devs)


# ---- test_issue65_utc_timestamps ----
# #65: UTC storage, one-time migration, ISO 8601 API timestamps, local "today".

def test_issue65_utc_timestamps(env):
    import json, base64, sqlite3, types, time, re
    from datetime import datetime, timedelta, timezone

    # Old DB with server-local timestamps (Budapest): one in summer time, one after the DST change
    con = sqlite3.connect("data.db")
    con.execute("CREATE TABLE readings (id INTEGER PRIMARY KEY AUTOINCREMENT, device TEXT, ts TIMESTAMP, temp REAL, humidity REAL, uptime INTEGER, co2 INTEGER, pressure REAL, co2_ok INTEGER)")
    con.execute("CREATE TABLE devices (device TEXT PRIMARY KEY, last_seen TIMESTAMP)")
    con.execute("CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, device TEXT, ts TIMESTAMP, type TEXT, value TEXT)")
    con.execute("INSERT INTO readings (device, ts, temp) VALUES ('a', '2026-10-15 20:00:00', 20), ('b', '2026-10-30 20:00:00', 21)")
    # The device row is dated from today (#450): server.prepare() prunes devices not seen for
    # DEVICES_RETENTION_DAYS (30), and with a fixed date the test failed once that had passed
    # (noon: never inside a DST change, where the local time doesn't exist or exists twice)
    seen = (datetime.now() - timedelta(days=10)).replace(hour=12, minute=0, second=0, microsecond=0)
    con.execute("INSERT INTO devices VALUES ('a', ?)", (seen.strftime("%Y-%m-%d %H:%M:%S"),))
    con.execute("INSERT INTO events (device, ts, type, value) VALUES ('a', '2026-10-15 20:00:00', 'RESTART', 'x')")
    con.commit(); con.close()

    import server
    import config, state, store, nodes, ingest, api, schema
    schema.init_db()   # the migration on its own: server.prepare() also prunes rows this old (#304)
    db = lambda: sqlite3.connect(config.DB)
    q = lambda sql: db().execute(sql).fetchall()

    check("migration: summer row -2 h (CEST)", q("SELECT ts FROM readings WHERE device='a'")[0][0] == "2026-10-15 18:00:00")
    check("migration: winter row -1 h (CET)", q("SELECT ts FROM readings WHERE device='b'")[0][0] == "2026-10-30 19:00:00")
    seen_utc = seen.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")   # local -> UTC, by its own date's offset
    check("migration: devices + events converted", q("SELECT last_seen FROM devices")[0][0] == seen_utc and q("SELECT ts FROM events")[0][0] == "2026-10-15 18:00:00")
    schema.init_db()
    check("second start doesn't convert again", q("SELECT ts FROM readings WHERE device='a'")[0][0] == "2026-10-15 18:00:00")
    check("schema_version set (#306)", store.get_state("schema_version", None) == str(schema.SCHEMA_VERSION))
    server.prepare()   # importing does no work (#73)

    # New rows are UTC
    mqtt = lambda topic, p: ingest.on_message(None, None, types.SimpleNamespace(retain=False, topic=topic, payload=json.dumps(p).encode()))
    mqtt("home/esp32/bme280", {"device": "home_ping_esp32", "temp_c": 22.0, "humidity": 45.0, "pressure": 1013.0, "uptime": 5})
    stored = datetime.strptime(q("SELECT ts FROM readings WHERE device='home_ping_esp32'")[0][0], "%Y-%m-%d %H:%M:%S")
    utc_now = datetime.now(timezone.utc).replace(tzinfo=None)
    check("new reading stored in UTC", abs((stored - utc_now).total_seconds()) < 5)

    # API: ISO 8601 UTC
    c = api.app.test_client(); A = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
    get = lambda path: c.get(path, headers=A).get_json()
    ISO = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
    l = get("/api/latest")
    check("/api/latest ts is ISO UTC", bool(ISO.match(l["ts"])))
    check("/api/latest ts parses to now", abs((datetime.strptime(l["ts"], "%Y-%m-%dT%H:%M:%SZ") - utc_now).total_seconds()) < 5)
    check("/api/latest online (fresh, compared in UTC)", l["online"] is True)
    check("/api/latest_all ts ISO", bool(ISO.match(get("/api/latest_all")["home_ping_esp32"]["ts"])))
    devs = {d["device"]: d for d in get("/api/devices")}
    check("/api/devices last_seen ISO, old device offline, new online", ISO.match(devs["a"]["last_seen"]) and devs["a"]["online"] is False and devs["home_ping_esp32"]["online"] is True)
    check("/api/air ts ISO", bool(ISO.match(get("/api/air")["ts"])))
    store.log_event("x", "RESTART", "uptime 100s -> 5s")
    check("/api/restarts last_restart ISO", bool(ISO.match(get("/api/restarts")["x"]["last_restart"])))

    # "today" stays local
    h = get("/api/hourly?device=home_ping_esp32")   # the migrated rows include one dated 2026-10-30
    local_hour = datetime.now().strftime("%Y-%m-%d %H:00")
    check(f"/api/hourly label is local time ({local_hour})", h and h[0]["hour"] == local_hour)
    old = db(); old.execute("INSERT INTO readings (device, ts, temp, humidity) VALUES ('home_ping_esp32', datetime('now','localtime','start of day','utc','-1 minutes'), 10, 10)"); old.commit(); old.close()
    check("/api/hourly ignores readings from before local midnight", all(r["avg_temp"] != 10 for r in get("/api/hourly?device=home_ping_esp32")))

    # Offline check uses UTC
    con = db(); con.execute("INSERT OR REPLACE INTO devices VALUES ('quiet', datetime('now','-400 seconds'))"); con.execute("INSERT OR REPLACE INTO devices VALUES ('fresh', datetime('now','-60 seconds'))"); con.commit(); con.close()
    state.STARTED_AT = time.time() - 1000
    nodes.check_nodes()
    check("offline check: 400 s quiet -> offline, 60 s -> not", "quiet" in state.NODE_OFFLINE and "fresh" not in state.NODE_OFFLINE)


# ---- test_issue174_wal ----
# #174: the database runs in WAL mode; the nightly backup still works with it.

def test_issue174_wal(env):
    import gzip, sqlite3, subprocess, sys
    from pathlib import Path
    import server, config, store
    server.prepare()

    con = sqlite3.connect(config.DB)
    check("journal_mode is WAL after init_db", con.execute("PRAGMA journal_mode").fetchone()[0] == "wal")
    con.close()
    with store.db() as conn:
        check("db(): synchronous=NORMAL", conn.execute("PRAGMA synchronous").fetchone()[0] == 1)
        conn.execute("INSERT INTO readings (device, ts, temp) VALUES ('d', '2026-10-17 00:00:00', 21.5)")

    # A reader sees committed data while another connection has an open write transaction
    w = sqlite3.connect(config.DB, isolation_level=None)
    w.execute("BEGIN IMMEDIATE")
    w.execute("INSERT INTO readings (device, ts, temp) VALUES ('d', '2026-10-17 00:01:00', 99)")
    with store.db() as conn:
        check("reader not blocked, sees only committed rows",
              conn.execute("SELECT COUNT(*), MAX(temp) FROM readings").fetchone() == (1, 21.5))

    # Backup while that write transaction is still open, and once all connections are closed
    for label in ("writer open", "all closed"):
        r = subprocess.run([sys.executable, str(BACKEND / "backup_db.py")], capture_output=True, text=True)
        check(f"backup ({label}) ran: {r.stderr.strip()}", r.returncode == 0)
        if label == "writer open":
            w.execute("COMMIT"); w.close()
    backup = sorted(Path("backups").glob("data-*.db.gz"))[-1]
    Path("restored.db").write_bytes(gzip.decompress(backup.read_bytes()))
    rc = sqlite3.connect("restored.db")
    check("restored copy is intact", rc.execute("PRAGMA integrity_check").fetchone()[0] == "ok")
    check("restored copy has both rows", rc.execute("SELECT COUNT(*) FROM readings").fetchone()[0] == 2)
    rc.close()


# ---- test_issue306_migrations ----
# #306: init_db() runs numbered migrations once each (system_state schema_version); a
# database from before that starts from what its old one-off flags show.

def test_issue306_migrations(env):
    import config, store, schema

    def q(sql, *args):
        with store.db() as conn:
            return conn.execute(sql, args).fetchall()

    # --- a new database: every migration, then the version
    schema.init_db()
    check("new: at the newest version", store.get_state("schema_version", None) == str(schema.SCHEMA_VERSION))
    check("no old flags", q("SELECT key FROM system_state WHERE key IN ('ts_utc', 'hourly_room_rebuilt')") == [])

    # --- the live database's case: from before schema_version, #65 and #290 done
    with store.db() as conn:
        conn.execute("DELETE FROM system_state WHERE key = 'schema_version'")
        conn.execute("INSERT INTO system_state VALUES ('ts_utc', '1'), ('hourly_room_rebuilt', '1')")
        conn.execute("INSERT INTO readings (device, ts, temp) VALUES ('a', '2026-11-07 10:00:00', 20)")
        conn.execute("INSERT INTO system_state VALUES ('watchdog:disk', 'm')")
    schema.init_db()
    check("UTC conversion not run again", q("SELECT ts FROM readings") == [("2026-11-07 10:00:00",)])
    check("#305 conversion run", store.get_state("watchdog:disk") == "muted")
    check("old flags removed, version set",
          q("SELECT key FROM system_state WHERE key IN ('ts_utc', 'hourly_room_rebuilt')") == []
          and store.get_state("schema_version") == str(schema.SCHEMA_VERSION))

    # --- only the ones not run yet; each one once
    ran = []
    saved = schema.MIGRATIONS
    schema.MIGRATIONS = saved + ((schema.SCHEMA_VERSION + 1, lambda c: ran.append(1)),)
    schema.init_db()
    schema.init_db()
    schema.MIGRATIONS = saved
    check("a new migration runs once", ran == [1] and store.get_state("schema_version") == str(schema.SCHEMA_VERSION + 1))

    # --- the #14 rebuild doesn't lose the readings indexes
    con = sqlite3.connect(config.DB)
    con.execute("DROP TABLE readings")
    con.execute("CREATE TABLE readings (id INTEGER PRIMARY KEY AUTOINCREMENT, device TEXT, ts TIMESTAMP, temp REAL, "
                "humidity REAL, uptime INTEGER, occupied INTEGER)")
    con.execute("UPDATE system_state SET value = '0' WHERE key = 'schema_version'")
    con.execute("DELETE FROM events")   # the UTC conversion would shift them; nothing to check there
    con.commit(); con.close()
    schema.init_db()
    cols = {r[1] for r in q("PRAGMA table_info(readings)")}
    idx = {r[1] for r in q("PRAGMA index_list(readings)")}
    check("rebuilt without the old columns", "occupied" not in cols and "alert" in cols)
    check(f"indexes there after the rebuild ({idx})", {"ix_readings_device_id", "ix_readings_device_ts"} <= idx)
