"""Start-up: importing does no work, paho v2 callbacks and logging.

Grouped by behaviour (#505); each section is one former test_issue<N> file, its
docstring kept as a comment.
"""
import paho.mqtt.client as real_paho
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode

from support import check


# ---- test_issue73_import_does_no_work ----
# #73: importing server.py does no work; start() does it all.

def test_issue73_import_does_no_work(env):
    import os, sys, threading
    from unittest import mock
    sys.modules["firebase_admin"].get_app.side_effect = ValueError("no app")
    threads_before = threading.active_count()
    import server
    import state, store, ingest, api
    paho = server.mqtt   # the module object server.py imported
    fa = sys.modules["firebase_admin"]
    check("import: no database file", not os.path.exists("data.db"))
    check("import: no MQTT client", state.mqttc is None and not paho.Client.called)
    check("import: no Firebase", not fa.initialize_app.called)
    check("import: no threads", threading.active_count() == threads_before)
    check("health before start: 503, not a crash", api.app.test_client().get("/api/health").status_code == 503)

    server.start()
    check("start: database created", os.path.exists("data.db") and store.get_state("occupancy_armed") == "0")
    check("start: MQTT connecting in paho's thread and looping",
          paho.Client.called and state.mqttc.connect_async.called and state.mqttc.loop_start.called)
    check("start: no blocking connect that would crash without a broker", not state.mqttc.connect.called)
    check("start: no node check before the first connection", state.BROKER_UP is False)
    check("start: an unreachable broker is logged", state.mqttc.on_connect_fail is ingest.on_connect_fail)
    check("start: callbacks set", state.mqttc.on_message is ingest.on_message and state.mqttc.on_connect is ingest.on_connect)
    check("start: Firebase initialised", fa.initialize_app.call_count == 1)
    check("start: 3 background threads", threading.active_count() == threads_before + 3)

    # db() closes the connection also when a query raises
    import sqlite3
    closed = []
    real_connect = sqlite3.connect
    class Conn:
        def __init__(self, *a): self.c = real_connect(*a)
        def execute(self, *a): return self.c.execute(*a)
        def commit(self): self.c.commit()
        def close(self): closed.append(1); self.c.close()
    with mock.patch.object(store.sqlite3, "connect", Conn):
        try:
            with store.db() as conn:
                conn.execute("SELECT * FROM no_such_table")
        except sqlite3.OperationalError:
            pass
    check("db(): closed after an error", closed == [1])


# ---- test_issue66_paho_v2_and_logging ----
# #66: paho callback API v2 signatures, log levels.

def test_issue66_paho_v2_and_logging(env):
    import os, json, types, logging
    from unittest import mock
    os.environ.update(DASH_USER="u", DASH_PASS="p", MQTT_USER="m", MQTT_PASS="m", LOG_LEVEL="warning")
    import server, config, ingest, state
    server.prepare()

    records = []
    class Cap(logging.Handler):
        def emit(self, r): records.append((r.levelname, r.name, r.getMessage()))
    root = logging.getLogger(); root.addHandler(Cap()); root.setLevel(logging.DEBUG)

    check("LOG_LEVEL from .env, upper-cased", config.LOG_LEVEL == "WARNING")
    server.start()
    check("client created with VERSION2", server.mqtt.Client.call_args.args == (server.mqtt.CallbackAPIVersion.VERSION2,))

    # Real paho v2 dispatch: paho calls on_connect/on_disconnect with 5 arguments
    ok = ReasonCode(PacketTypes.CONNACK, "Success")
    bad = ReasonCode(PacketTypes.CONNACK, "Not authorized")
    client = mock.MagicMock()
    state.mqttc = mock.MagicMock()
    ingest.on_connect(client, None, {}, ok, None)
    check("connect ok: subscribes", client.subscribe.call_args.args == (config.TOPIC,))
    check("connect ok: logged at INFO", ("INFO", "ingest", "MQTT connected") in records)
    client.reset_mock()
    ingest.on_connect(client, None, {}, bad, None)
    check("connect refused: no subscribe", not client.subscribe.called)
    check("connect refused: WARNING", any(l == "WARNING" and "refused" in m for l, n, m in records))
    ingest.on_disconnect(client, None, real_paho.DisconnectFlags(False), ReasonCode(PacketTypes.DISCONNECT, "Unspecified error"), None)
    check("disconnect: WARNING", any(l == "WARNING" and "disconnected" in m for l, n, m in records))

    # Real paho client with our callbacks: v2 accepts them without the deprecation warning
    import warnings
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        rc = real_paho.Client(real_paho.CallbackAPIVersion.VERSION2)
        rc.on_connect, rc.on_disconnect, rc.on_message = ingest.on_connect, ingest.on_disconnect, ingest.on_message
    check("no DeprecationWarning with v2", not [x for x in w if issubclass(x.category, DeprecationWarning)])

    # Levels: per-message lines are DEBUG, an alert is INFO
    records.clear()
    ingest.on_message(None, None, types.SimpleNamespace(retain=False, topic="home/esp32/presence",
        payload=json.dumps({"device": "d1", "presence": True, "moving": True, "signal": 50, "distance": 100}).encode()))
    check("received/presence lines are DEBUG", records and all(l == "DEBUG" for l, n, m in records if "received" in m or m.startswith("presence")))
    check("no INFO+ per message", not [r for r in records if r[0] != "DEBUG" and ("received" in r[2] or r[2].startswith("presence"))])


# ---- test_issue516_env_broker_pushes_off ----
# #516: the broker host/port come from .env; PUSHES=off runs without Firebase, pushes are
# only logged and count as sent. Without it a start still initialises Firebase (opt-in).

def test_issue516_pushes_off_and_broker_from_env(env):
    import os, sys
    os.environ.update(PUSHES="off", MQTT_HOST="broker.example", MQTT_PORT="1884")
    import server, state, alerts
    fa = sys.modules["firebase_admin"]
    server.start()
    check("PUSHES=off: no Firebase at start", not fa.initialize_app.called)
    check("broker from .env", state.mqttc.connect_async.call_args.args == ("broker.example", 1884))
    check("PUSHES=off: a push counts as sent", alerts.send_push("t", "b") is True)
    check("PUSHES=off: nothing goes to FCM", not alerts.messaging.send.called)
    check("PUSHES=off: alert() records it as sent", alerts.alert("dev", "TEST", "d", "t", "b", {}) == "sent")


def test_issue516_defaults(env):
    import sys
    import config, server, state
    fa = sys.modules["firebase_admin"]
    fa.get_app.side_effect = ValueError("no app")
    check("defaults: pushes on", config.PUSHES_OFF is False)
    server.start()
    check("defaults: Firebase initialised (a missing key still fails at start)", fa.initialize_app.call_count == 1)
    check("defaults: localhost:1883", state.mqttc.connect_async.call_args.args == ("localhost", 1883))
