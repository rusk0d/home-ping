"""The fridge door rule: open/closed pushes and what the API says.

Grouped by behaviour (#505); each section is one former test_issue<N> file, its
docstring kept as a comment.
"""
import base64
import json
import types
from datetime import datetime, timedelta

from support import check


# ---- test_issue336_fridge_door ----
# #336: the fridge door left open: a fast rise that hasn't cooled back after 10 min pushes
# once, a door shut quickly pushes nothing, "closed" follows a sent push, muted is respected.

def test_issue336_fridge_door(env):
    import server
    import alerts, config, fridge, ingest, store
    from store import db, utcnow
    server.prepare()

    m = alerts.messaging
    m.Message = lambda **kw: kw
    pushes = []
    m.send.side_effect = lambda msg: pushes.append(msg["data"]["title"]) or "id"
    t0 = utcnow().replace(microsecond=0) - timedelta(hours=3)
    clock = {"t": t0}

    def reading(temp, minutes=1):
        """One fridge reading [minutes] after the last one, then the door check at that time."""
        clock["t"] += timedelta(minutes=minutes)
        ts = clock["t"]
        with db() as conn:
            conn.execute("INSERT INTO readings (device, ts, temp) VALUES (?, ?, ?)",
                         (config.FRIDGE_DEVICE, ts.strftime("%Y-%m-%d %H:%M:%S"), temp))
        return fridge.check_door(now=ts)

    # --- ingest checks the door on every fridge reading (and only then)
    calls = []
    saved = ingest.check_door
    ingest.check_door = lambda: calls.append(1)
    mqtt = lambda topic, p: ingest.on_message(None, None, types.SimpleNamespace(
        retain=False, topic=topic, payload=json.dumps(p).encode()))
    mqtt("home/esp32/fridge_temp", {"device": config.FRIDGE_DEVICE, "temp_c": 3.0, "alert": ""})
    mqtt("home/esp32/env", {"device": "home_ping_esp32", "temp": 21.0, "humidity": 45})
    ingest.check_door = saved
    check(f"checked on the fridge reading only ({len(calls)})", calls == [1])
    with db() as conn:
        conn.execute("DELETE FROM readings")

    # --- the rule on its own
    T = lambda mins: t0 + timedelta(minutes=mins)
    check("slow warming: no rise", fridge.door_step(None, [(T(0), 3.0), (T(5), 4.5)]) == (None, None))
    rise, ev = fridge.door_step(None, [(T(0), 3.0), (T(2), 5.5)])
    check("fast rise watched", rise == (T(0), 3.0, 5.5) and ev is None)
    check("still up after 10 min: open", fridge.door_step(rise, [(T(10), 6.0)]) == ((T(0), 3.0, 6.0), "open"))
    check("cooled back: closed", fridge.door_step(rise, [(T(6), 3.9)]) == (None, "closed"))
    rise, _ = fridge.door_step(None, [(T(0), 3.0), (T(1), 3.0), (T(2), 3.0), (T(3), 5.5)])
    check(f"counted from the last low reading ({rise})", rise == (T(2), 3.0, 5.5))

    # --- through ingest: steady, then a door shut after 3 min
    for _ in range(6):
        reading(3.0)
    reading(5.5); reading(6.0); reading(4.5); reading(3.5)
    check(f"quick open: no push ({pushes})", pushes == [] and store.get_state("fridge_door_rise") == "")

    # --- left open: one push at ~10 min, then "closed" once it cools back
    for _ in range(6):
        reading(3.0)
    for temp in (5.5, 6.5, 7.0, 7.2, 7.4, 7.5, 7.6, 7.6, 7.7, 7.8, 7.8, 7.9):
        reading(temp)
    check(f"open pushed once ({pushes})", pushes == ["Fridge door open?"])
    reading(6.0); reading(4.5); reading(3.8)
    check(f"closed pushed ({pushes})", pushes == ["Fridge door open?", "Fridge door closed"])
    with db() as conn:
        types_ = [r[0] for r in conn.execute("SELECT type FROM events WHERE type LIKE 'FRIDGE_DOOR%' ORDER BY id")]
    check(f"events ({types_})", types_ == ["FRIDGE_DOOR_OPEN", "FRIDGE_DOOR_CLOSED"])

    # --- muted (switch off): no push either way
    store.set_state("notify:fridge", "0")
    for _ in range(6):
        reading(3.0)
    for temp in [5.5] + [7.0] * 11:
        reading(temp)
    check("muted: saved as muted", store.get_state("fridge_door") == "muted" and len(pushes) == 2)
    reading(3.5)
    check("muted: no closed push", len(pushes) == 2 and store.get_state("fridge_door") == "")


def test_issue393_door_through_quiet_hours(env):
    """#393: quiet hours don't mute the door push (open or closed); the fridge switch still does."""
    import server
    import alerts, config, fridge, store
    from store import db, utcnow
    server.prepare()

    m = alerts.messaging
    m.Message = lambda **kw: kw
    pushes = []
    m.send.side_effect = lambda msg: pushes.append(msg["data"]["title"]) or "id"
    alerts.in_quiet_hours = lambda now=None: store.get_state("quiet_hours", "0") == "1"   # always inside
    store.set_state("quiet_hours", "1")
    clock = {"t": utcnow().replace(microsecond=0) - timedelta(hours=1)}

    def reading(temp):
        clock["t"] += timedelta(minutes=1)
        with db() as conn:
            conn.execute("INSERT INTO readings (device, ts, temp) VALUES (?, ?, ?)",
                         (config.FRIDGE_DEVICE, clock["t"].strftime("%Y-%m-%d %H:%M:%S"), temp))
        fridge.check_door(now=clock["t"])

    def open_and_close():
        for _ in range(6):
            reading(3.0)
        for temp in [5.5] + [7.0] * 11:
            reading(temp)
        opened = list(pushes)
        reading(3.5)
        return opened

    check("quiet hours: other alerts muted", alerts.alert_muted("fridge") == "quiet hours")
    opened = open_and_close()
    check(f"quiet hours: open pushed ({opened})", opened == ["Fridge door open?"])
    check(f"...and closed ({pushes})", pushes == ["Fridge door open?", "Fridge door closed"])
    check("state sent, then over", store.get_state("fridge_door") == "")

    store.set_state("notify:fridge", "0")
    del pushes[:]
    open_and_close()
    check(f"switch off: nothing pushed ({pushes})", pushes == [])
    with db() as conn:
        last = conn.execute("SELECT value FROM events WHERE type = 'FRIDGE_DOOR_OPEN' ORDER BY id DESC LIMIT 1").fetchone()[0]
    check(f"...logged as muted (off) ({last})", last.startswith("muted (off)"))


# ---- test_issue361_door_api ----
# #361: /api/latest_all's fridge entry says whether the door looks open (the #336 door push's
# excursion), and since when; other devices don't have the fields.

def test_issue361_door_api(env):
    import server
    import api, fridge
    from store import db, set_state, utcnow
    server.prepare()
    auth = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
    latest = lambda: api.app.test_client().get("/api/latest_all", headers=auth).get_json()

    # A real door opening through check_door(): 3.5 °C, then 6.5 °C for 10+ min
    start = utcnow().replace(microsecond=0) - timedelta(minutes=14)
    with db() as conn:
        conn.execute("INSERT INTO readings (device, ts, temp) VALUES ('home_ping_esp32', datetime('now'), 21)")
    def reading(minutes, temp):
        ts = start + timedelta(minutes=minutes)
        with db() as conn:
            conn.execute("INSERT INTO readings (device, ts, temp, alert) VALUES ('fridge_temp_esp32', ?, ?, '')",
                         (ts.strftime("%Y-%m-%d %H:%M:%S"), temp))
        return fridge.check_door(now=ts)

    reading(0, 3.5)
    out = latest()
    check(f"closed ({out['fridge_temp_esp32']})", out["fridge_temp_esp32"]["door_open"] is False
          and out["fridge_temp_esp32"]["door_open_since"] is None)
    check("only the fridge has the fields", "door_open" not in out["home_ping_esp32"])

    for minute in range(1, 6):
        reading(minute, 6.5)
    check("rising, not 10 min yet: still closed", latest()["fridge_temp_esp32"]["door_open"] is False)
    for minute in range(6, 12):
        event = reading(minute, 6.5)
    door = latest()["fridge_temp_esp32"]
    since = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    check(f"open after 10 min ({event}, {door})", event == "open" and door["door_open"] is True
          and door["door_open_since"] == since)

    reading(12, 3.9)
    check("back near where it started: closed", latest()["fridge_temp_esp32"]["door_open"] is False)

    # Muted (quiet hours / switch) counts too
    set_state("fridge_door", "muted")
    set_state("fridge_door_rise", "2026-11-08 10:00:00|3.5")
    door = latest()["fridge_temp_esp32"]
    check("a muted push still shows open", door["door_open"] is True and door["door_open_since"] == "2026-11-08T10:00:00Z")


# ---- test_issue411_door_closed_when_cooling ----
# #411: the door counts as closed once the fridge cools FRIDGE_DOOR_FALL_C below its peak since
# the rise, not only once it's back near where it started: warm food keeps a shut fridge warm for
# hours. The readings follow the real 2026-11-08 17:22 UTC loading.

def test_issue411_door_closed_when_cooling(env):
    import server
    import alerts, fridge, store
    from config import FRIDGE_DEVICE
    from store import db
    server.prepare()

    pushes = []
    alerts.send_push = lambda title, body, data=None: pushes.append(title) or True
    t = [store.utcnow() - timedelta(hours=1)]

    def reading(temp):
        t[0] += timedelta(minutes=1)
        with db() as conn:
            conn.execute("INSERT INTO readings (device, ts, temp, uptime) VALUES (?, ?, ?, 3600)",
                         (FRIDGE_DEVICE, t[0].strftime("%Y-%m-%d %H:%M:%S"), temp))
        fridge.check_door(now=t[0])

    # The rule on its own: the peak follows the reading, a 0.5 °C fall from it closes
    T0 = datetime(2026, 11, 8, 17, 22)
    T = lambda mins: T0 + timedelta(minutes=mins)
    rise = (T(0), 1.3, 7.9)
    check("at the peak: still open", fridge.door_step(rise, [(T(20), 7.9)]) == (rise, "open"))
    check("0.2 below the peak: still open", fridge.door_step(rise, [(T(21), 7.7)]) == (rise, "open"))
    check("0.5 below the peak: closed", fridge.door_step(rise, [(T(22), 7.4)]) == (None, "closed"))

    # Through check_door: food loaded, 15 min at the peak, then cooling but far above the start
    for _ in range(6):
        reading(1.3)
    for temp in (4.0, 6.5, 7.2, 7.7, 7.8, 7.9, 7.9, 7.9, 7.9, 7.9, 7.9, 7.8, 7.9):
        reading(temp)
    check(f"open pushed ({pushes})", pushes == ["Fridge door open?"])
    check("peak kept in the state", store.get_state("fridge_door_rise").endswith("|1.3|7.9"))
    reading(7.6)
    check("a small dip: still open", pushes == ["Fridge door open?"] and fridge.door_state()["door_open"])
    reading(7.3)
    check(f"cooling 0.6 °C below the peak: closed ({pushes})",
          pushes == ["Fridge door open?", "Fridge door closed"] and not fridge.door_state()["door_open"]
          and store.get_state("fridge_door_rise") == "")
    reading(6.1)
    reading(6.0)
    check("cooling on: no new rise", store.get_state("fridge_door_rise") == "" and len(pushes) == 2)

    # A rise saved before #411 ("start|base") still reads; its peak starts from the base
    store.set_state("fridge_door_rise", f"{(t[0] - timedelta(minutes=30)):%Y-%m-%d %H:%M:%S}|1.3")
    reading(6.0)
    check("old format: read, peak from here", store.get_state("fridge_door_rise").endswith("|1.3|6.0"))
    reading(5.4)
    check("...and closed once it falls from there", store.get_state("fridge_door_rise") == "")


# ---- test_issue420_door_open_near_peak ----
# #420: "Fridge door open?" only while the reading is still near the rise's peak. On 11-11 it
# was pushed at 6.4 °C, already about 0.4 °C below the peak and cooling, and "closed" followed a
# minute later.

def test_issue420_door_open_near_peak(env):
    import server
    import alerts, fridge, store
    from config import FRIDGE_DEVICE
    from store import db
    server.prepare()

    # --- the rule on its own
    T0 = datetime(2026, 11, 11, 18, 20)
    T = lambda mins: T0 + timedelta(minutes=mins)
    rise = (T(0), 2.1, 6.8)
    check("10 min, at the peak: open", fridge.door_step(rise, [(T(10), 6.8)]) == (rise, "open"))
    check("10 min, 0.2 below: open", fridge.door_step(rise, [(T(10), 6.6)]) == (rise, "open"))
    check("10 min, 0.4 below and cooling: not yet, still watched",
          fridge.door_step(rise, [(T(10), 6.4)]) == (rise, None))
    check("a new peak counts as near", fridge.door_step(rise, [(T(11), 7.0)]) == ((T(0), 2.1, 7.0), "open"))

    # --- through check_door: the 11-11 shape gets no push at all
    pushes = []
    alerts.send_push = lambda title, body, data=None: pushes.append(title) or True
    t = [store.utcnow() - timedelta(hours=1)]

    def reading(temp):
        t[0] += timedelta(minutes=1)
        with db() as conn:
            conn.execute("INSERT INTO readings (device, ts, temp, uptime) VALUES (?, ?, ?, 3600)",
                         (FRIDGE_DEVICE, t[0].strftime("%Y-%m-%d %H:%M:%S"), temp))
        fridge.check_door(now=t[0])

    for _ in range(6):
        reading(2.1)
    for temp in (4.5, 5.6, 6.2, 6.6, 6.8, 6.8, 6.7, 6.6, 6.5, 6.4):   # peak at 5 min, cooling from 8
        reading(temp)
    check(f"cooling at 10 min: no push ({pushes})", pushes == [] and store.get_state("fridge_door_rise") != "")
    reading(6.3)
    check(f"...and the rise closes without one ({pushes})", pushes == [] and store.get_state("fridge_door_rise") == "")

    # --- a door really left open: it dips, then comes back near the peak, and pushes then
    for _ in range(6):
        reading(2.0)
    for temp in (4.4, 5.5, 6.1, 6.5, 6.7, 6.8, 6.8, 6.7, 6.6, 6.5, 6.6, 6.7):
        reading(temp)
    check(f"back near the peak after 10 min: pushed ({pushes})", pushes == ["Fridge door open?"])


# ---- test_issue421_door_closed_text ----
# #421: "Fridge door closed" says "Cooling down again, 12.8 °C now" when the rise ended by
# cooling from its peak (#411) while still warm, and "Back to 3.6 °C" when it's back near where it
# started.

def test_issue421_door_closed_text(env):
    import server
    import alerts, fridge, store
    from config import FRIDGE_DEVICE
    from store import db
    server.prepare()

    pushes = []
    alerts.send_push = lambda title, body, data=None: pushes.append((title, body)) or True
    t = [store.utcnow() - timedelta(hours=2)]

    def reading(temp):
        t[0] += timedelta(minutes=1)
        with db() as conn:
            conn.execute("INSERT INTO readings (device, ts, temp, uptime) VALUES (?, ?, ?, 3600)",
                         (FRIDGE_DEVICE, t[0].strftime("%Y-%m-%d %H:%M:%S"), temp))
        fridge.check_door(now=t[0])

    def loading(*temps):
        for _ in range(6):
            reading(1.8)
        for temp in temps:
            reading(temp)

    # The 11-12 loading: open at the peak, then cooling while still far above the start
    loading(6.2, 9.6, 11.1, 11.9, 12.4, 12.8, 13.0, 13.2, 13.2, 13.3, 13.3, 13.0)
    check("open pushed", [p[0] for p in pushes] == ["Fridge door open?"])
    reading(12.8)
    check(f"closed by cooling: says so ({pushes[-1]})",
          pushes[-1] == ("Fridge door closed", "Cooling down again, 12.8 °C now"))
    with db() as conn:
        detail = conn.execute("SELECT value FROM events WHERE type = 'FRIDGE_DOOR_CLOSED' ORDER BY id DESC").fetchone()[0]
    check(f"logged as cooling ({detail})", detail.endswith("temp=12.8 (cooling)"))

    # A door shut while the fridge drops straight back: "Back to"
    pushes.clear()
    loading(4.5, 5.5, 6.0, 6.3, 6.5, 6.6, 6.7, 6.8, 6.9, 7.0, 7.0)
    check("open pushed again", [p[0] for p in pushes] == ["Fridge door open?"])
    reading(2.6)
    check(f"back near the start: Back to ({pushes[-1]})", pushes[-1] == ("Fridge door closed", "Back to 2.6 °C"))


# ---- test_fridge_door_settled ----
# The door rule and a fridge that changes level: a rise from below the cold limit (coming back
# from too cold) is no door, and a watched rise ends once the fridge has settled in the normal
# range. Readings from 2026-12-07: −2.8 °C for hours, then up to 1.1 °C and steady; "Fridge door
# open?" was pushed and the card showed the door open with no end.

# 3-minute readings of that afternoon, from the last one at −2.8 °C
DEC7 = [-2.8, -1.2, -0.4, -0.2, 0.1, 0.4, 0.6, 0.7, 0.8, 0.9, 1.0, 1.1, 1.1, 1.1, 1.1]


def test_fridge_door_settled(env):
    import server
    import alerts, config, fridge, store
    from config import FRIDGE_DEVICE
    from store import db
    server.prepare()
    lim = dict(config.FRIDGE_LIMITS_DEFAULT, cold=-1.0)   # what the node publishes
    T0 = datetime(2026, 12, 7, 16, 43)
    T = lambda mins: T0 + timedelta(minutes=mins)

    # --- the rule on its own
    recent = [(T(0), -2.8), (T(2), -1.2), (T(4), -0.4)]
    check("a rise from below the cold limit: not watched", fridge.door_step(None, recent, lim) == (None, None))
    check("...watched from the normal range",
          fridge.door_step(None, [(T(0), 2.0), (T(2), 3.6), (T(4), 4.4)], lim)[0] == (T(0), 2.0, 4.4))
    rise = (T(0), 2.0, 5.0)
    check("59 min, at the peak inside the normal range: still watched",
          fridge.door_step(rise, [(T(59), 5.0)], lim) == (rise, "open"))
    check("60 min, no warmer than the warm limit: settled, closed",
          fridge.door_step(rise, [(T(60), 5.0)], lim) == (None, "closed"))
    hot = (T(0), 2.0, 12.0)
    check("60 min above the warm limit: still open (a door left open)",
          fridge.door_step(hot, [(T(60), 12.0)], lim) == (hot, "open"))

    # --- through check_door, with the node's limits saved: the 12-07 shape pushes nothing
    store.set_state("fridge_limits", '{"cold": -1, "hot": 8, "hysteresis": 0.5, "long_minutes": 120, '
                                     '"minutes": 30, "warm": 7}')
    pushes = []
    alerts.send_push = lambda title, body, data=None: pushes.append((title, body)) or True
    t = [store.utcnow() - timedelta(hours=3)]

    def reading(temp, step=3):
        t[0] += timedelta(minutes=step)
        with db() as conn:
            conn.execute("INSERT INTO readings (device, ts, temp, uptime) VALUES (?, ?, ?, 3600)",
                         (FRIDGE_DEVICE, t[0].strftime("%Y-%m-%d %H:%M:%S"), temp))
        fridge.check_door(now=t[0])

    for temp in DEC7:
        reading(temp)
    check("(the shape itself would start a rise without the cold-limit rule)",
          fridge.door_step(None, [(T(0), -2.8), (T(3), -1.2), (T(5), -0.4)], dict(lim, cold=-5))[0] is not None)
    check(f"12-07: no door push ({pushes})", pushes == [])
    check("...and nothing watched", store.get_state("fridge_door_rise", "") == "")

    # --- a rise already being watched when this is deployed (the state of 12-07) ends by itself
    t[0] = store.utcnow() - timedelta(hours=2)
    start = t[0] - timedelta(minutes=6)
    store.set_state("fridge_door_rise", f"{start.strftime('%Y-%m-%d %H:%M:%S')}|-2.8|1.1")
    store.set_state("fridge_door", "sent")
    for _ in range(18):
        reading(1.1)   # an hour of 1.1 °C
    check(f"settled after an hour: 'closed' pushed once ({pushes})",
          pushes == [("Fridge door closed", "Steady at 1.1 °C")])
    check("...state cleared", store.get_state("fridge_door_rise", "") == "" and fridge.door_state()["door_open"] is False)
