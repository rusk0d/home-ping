"""Push delivery: Firebase, the worker thread, retries, notification history.

Grouped by behaviour (#505); each section is one former test_issue<N> file, its
docstring kept as a comment.
"""
import base64
import sqlite3
import threading
import time
from unittest import mock

from support import check


# ---- test_issue68_firebase_init ----
# #68/#73: Firebase is initialised once, by start()/init_firebase(), not at import; with an
# HTTP timeout (#449).

def test_issue68_firebase_init(env):
    import sys, types
    from unittest import mock
    fa = types.ModuleType("firebase_admin"); apps = []
    def get_app():
        if not apps: raise ValueError("The default Firebase app does not exist.")
        return apps[0]
    fa.get_app = get_app; fa.initialize_app = lambda cred, options=None: apps.append(options)
    fa.credentials = mock.MagicMock(); fa.messaging = mock.MagicMock()
    sys.modules.update({"firebase_admin": fa, "firebase_admin.credentials": fa.credentials, "firebase_admin.messaging": fa.messaging})
    import server
    check("import: Firebase not initialised", apps == [])
    server.init_firebase()
    check("no app yet -> initialised once", len(apps) == 1)
    check("with a short HTTP timeout, under the MQTT keep-alive (#449)", 0 < apps[0]["httpTimeout"] < 60)
    server.init_firebase()
    check("app exists -> not initialised again", len(apps) == 1)


# ---- test_issue464_push_worker ----
# Pushes go through one worker thread (#464): a slow FCM send is reported as failed after
# PUSH_WAIT instead of holding the caller, and a push still waiting behind it is dropped.

def test_issue464_push_worker(env):
    import server, alerts
    server.prepare()
    sent, release = [], threading.Event()

    def fake_send(message):
        sent.append(message.data["title"])
        if message.data["title"] == "slow":
            release.wait(5)
        return "id"
    alerts.messaging.send = fake_send
    alerts.messaging.Message = lambda data, android, topic: type("M", (), {"data": data})()

    check("a normal push is confirmed", alerts.send_push("fast", "b") is True)
    check("sent on the worker thread", sent == ["fast"])

    alerts.PUSH_WAIT = 0.2
    t0 = time.time()
    check("a slow push counts as failed", alerts.send_push("slow", "b") is False)
    check("the next one, waiting behind it, too", alerts.send_push("queued", "b") is False)
    check("the callers waited about PUSH_WAIT each, not for FCM", time.time() - t0 < 1.5)
    release.set()
    alerts.PUSH_WAIT = 3
    check("the worker goes on afterwards", alerts.send_push("after", "b") is True)
    check("the abandoned one was never sent", sent == ["fast", "slow", "after"])

    alerts.messaging.send = lambda message: (_ for _ in ()).throw(RuntimeError("fcm down"))
    check("a failing send is still False", alerts.send_push("err", "b") is False)


# ---- test_issue251_push_backoff ----
# #251: a push that keeps failing is retried after 1, 2, 5, 10 min, then every 15 min,
# not every minute; a success (or a mute) starts over.

def test_issue251_push_backoff(env):
    import server
    import config, state, alerts, nodes
    server.prepare()
    m = alerts.messaging
    key = "NODE_home_ping_esp32"

    def fail():
        m.send.side_effect = Exception("Temporary failure in name resolution")

    def succeed():
        m.send.side_effect = None

    def push():
        return alerts.alert("home_ping_esp32", "NODE_OFFLINE", "last seen x", title="t", body="b",
                            data={"event": "NODE_STATUS"}, cooldown_key=key, kind="nodes")

    def retry_in():
        return round(state.LAST_NOTIFICATION[key] + config.NOTIFICATION_COOLDOWN - time.time())

    fail()
    delays = []
    for _ in range(6):
        push()
        delays.append(retry_in())
    check(f"retries back off 1, 2, 5, 10, then 15 min (got {delays})",
          all(abs(d - want) <= 1 for d, want in zip(delays, (60, 120, 300, 600, 900, 900))))

    succeed()
    check("a success sends and starts the cooldown", push() == "sent" and abs(retry_in() - config.NOTIFICATION_COOLDOWN) <= 1)
    fail()
    push()
    check("...and the next failure starts the back-off over", abs(retry_in() - 60) <= 1)

    store_state = alerts.set_state
    store_state("notify:nodes", "0")
    push()
    store_state("notify:nodes", "1")
    push()
    check("a muted alert also starts over", abs(retry_in() - 60) <= 1)

    # The 2026-10-19 outage, replayed through the real offline check: both nodes silent for
    # an hour and every push failing. Every minute before; now 7 attempts. Since #476 every
    # node silent is one "Home offline" push, so the attempts are that one's.
    state.LAST_NOTIFICATION.clear(); state.PUSH_FAILURES.clear(); state.NODE_OFFLINE.clear()
    conn = sqlite3.connect(config.DB)
    conn.execute("DELETE FROM events")
    conn.execute("DELETE FROM devices")
    for d in ("home_ping_esp32", "hallway_presence_esp32"):
        conn.execute("INSERT INTO devices (device, last_seen) VALUES (?, datetime('now', '-10 minutes'))", (d,))
    conn.commit()
    state.STARTED_AT = 0
    t0 = time.time()
    for minute in range(60):
        with mock.patch("time.time", return_value=t0 + minute * 60 + 1):
            nodes.check_nodes()
    attempts = conn.execute("SELECT device, type, COUNT(*) FROM events WHERE type LIKE '%_OFFLINE' GROUP BY 1, 2").fetchall()
    check(f"an hour of outage: 7 attempts, not 60 (got {attempts})", attempts == [("home", "HOME_OFFLINE", 7)])


# ---- test_issue296_notification_history ----
# #296: /api/notification_history is the last 20 pushes that went out, newest first.

def test_issue296_notification_history(env):
    import server, api
    from store import log_event
    server.prepare()
    auth = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
    get = lambda: api.app.test_client().get("/api/notification_history", headers=auth).get_json()["events"]

    check("nothing yet", get() == [])

    log_event("home_ping_esp32", "HUMIDITY_HIGH_ALERT", "sent, humidity=70")
    log_event("home_ping_esp32", "TEMP_ALERT", "muted (quiet hours), temp=17")
    log_event("home_ping_esp32", "TEMP_ALERT", "failed, temp=17")
    for _ in range(30):   # many non-push events must not push the pushes out
        log_event("system", "FLAT_OCCUPANCY", "occupied")
    log_event("fridge_temp_esp32", "FRIDGE_ALERT", "sent, alert=warm_low (was: normal)")

    events = get()
    check("only sent pushes", [e["type"] for e in events] == ["FRIDGE_ALERT", "HUMIDITY_HIGH_ALERT"])
    check("detail without the status", events[1]["detail"] == "humidity=70" and events[1]["device"] == "home_ping_esp32")
    check("ISO timestamp", events[0]["ts"].endswith("Z") and "T" in events[0]["ts"])

    for i in range(25):
        log_event("home_ping_esp32", "NODE_OFFLINE", f"sent, n={i}")
    events = get()
    check("at most 20, newest first", len(events) == 20 and events[0]["detail"] == "n=24")


# ---- test_issue321_322_history_devices ----
# #321: /api/notification_history?muted=1 also lists muted alerts; #322: /api/devices has
# each node's health (RSSI, uptime, heap, reset reason), the fresh values /api/metrics has.

def test_issue321_322_history_devices(env):
    import server, api, state, store, metrics
    server.prepare()
    auth = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
    get = lambda path: api.app.test_client().get(path, headers=auth).get_json()

    # --- #321: sent by default, muted on request; failed and "no push" never
    store.log_event("dev", "HUMIDITY_HIGH_ALERT", "sent, humidity=70")
    store.log_event("dev", "TEMP_ALERT", "muted (quiet hours), temp=17")
    store.log_event("dev", "NODE_OFFLINE", "failed, last seen x")
    store.log_event("dev", "NODE_ONLINE", "no push (alert was muted), data again")
    store.log_event("server", "WATCHDOG_DISK", "muted (off), Only 100 MB free")
    plain = get("/api/notification_history")["events"]
    check("default: only sent, status sent",
          [(e["type"], e["status"], e["muted_reason"]) for e in plain] == [("HUMIDITY_HIGH_ALERT", "sent", None)])
    both = get("/api/notification_history?muted=1")["events"]
    check(f"muted=1: newest first, with the reason ({both})", [(e["type"], e["status"], e["muted_reason"], e["detail"]) for e in both] == [
        ("WATCHDOG_DISK", "muted", "off", "Only 100 MB free"),
        ("TEMP_ALERT", "muted", "quiet hours", "temp=17"),
        ("HUMIDITY_HIGH_ALERT", "sent", None, "humidity=70")])

    # --- #322: health in /api/devices, fresh values only
    with store.db() as conn:
        conn.execute("INSERT INTO devices (device, last_seen) VALUES ('home_ping_esp32', datetime('now'))")
        conn.execute("INSERT INTO devices (device, last_seen) VALUES ('fridge_temp_esp32', datetime('now'))")
    metrics.note_node("home_ping_esp32", rssi=-61, uptime=3600, heap_free=150000, heap_min=120000,
                      heap_block=100000, reset_reason=9, radar_connected=1, occupied=1)
    metrics.note_node("fridge_temp_esp32", rssi=-70, uptime=60)
    state.NODE_HEALTH["fridge_temp_esp32"]["rssi"] = (-70, time.time() - 10_000)   # stale
    devs = {d["device"]: d["health"] for d in get("/api/devices")}
    check(f"main node health ({devs['home_ping_esp32']})", devs["home_ping_esp32"] == {
        "rssi": -61, "uptime": 3600, "heap_free": 150000, "heap_min": 120000, "heap_block": 100000,
        "reset_reason": "brownout", "radar_connected": True})
    check(f"stale values left out ({devs['fridge_temp_esp32']})", devs["fridge_temp_esp32"] == {"uptime": 60})
    check("/api/metrics still has them", "homeping_node_wifi_rssi_dbm{device=\"home_ping_esp32\"} -61" in metrics.render())
