"""The server watchdog: backup age, disk, certificates, each 5-minute step on its own.

Grouped by behaviour (#505); each section is one former test_issue<N> file, its
docstring kept as a comment.
"""
import base64
import json
import time
import types

from support import check, quiet_now


# ---- test_issue176_watchdog ----
# #176: watchdog pushes for an overdue backup and low disk space.

def test_issue176_watchdog(env):
    import os, sqlite3, time
    import server
    import config, store, alerts, server_checks
    server.prepare()
    m = alerts.messaging

    def pushes():
        out = [(c.kwargs["data"]["device"], c.kwargs["data"]["title"]) for c in m.Message.call_args_list
               if c.kwargs.get("data", {}).get("event") == "WATCHDOG"]
        m.Message.reset_mock()
        return out

    backups = env / config.BACKUP_DIR
    def backup_file(name, hours_old):
        f = backups / name
        f.write_bytes(b"x")
        t = time.time() - hours_old * 3600
        os.utime(f, (t, t))

    # No backup folder (dev, tests): no backup check; the disk has room
    server_checks.check_watchdogs()
    check("no folder: no push", pushes() == [])

    # Folder without backups: overdue, but postponed during quiet hours
    backups.mkdir()
    quiet_now()
    server_checks.check_watchdogs()
    check("quiet hours: postponed, not dropped", pushes() == [] and store.get_state("watchdog:backup") in ("", "0"))
    store.set_state("quiet_hours", "0")
    server_checks.check_watchdogs()
    check("after quiet hours: 'Backup failed' push", pushes() == [("backup", "Backup failed")])
    check("pushed flag stored", store.get_state("watchdog:backup") == "sent")
    server_checks.check_watchdogs()
    check("once per excursion: no repeat", pushes() == [])

    # A fresh backup ends it, with a push in the same notification slot
    backup_file("data-2026-10-17.db.gz", 1)
    server_checks.check_watchdogs()
    check("fresh backup: 'Backup OK again'", pushes() == [("backup", "Backup OK again")])
    check("flag cleared", store.get_state("watchdog:backup") in ("", "0"))

    # Too old again, but the "nodes" switch is off: no push, and no "OK" push later
    backup_file("data-2026-10-17.db.gz", config.BACKUP_MAX_AGE_HOURS + 1)
    store.set_state("notify:nodes", "0")
    server_checks.check_watchdogs()
    check("switch off: no push, muted flag", pushes() == [] and store.get_state("watchdog:backup") == "muted")
    store.set_state("notify:nodes", "1")
    backup_file("data-2026-10-18.db.gz", 0)
    server_checks.check_watchdogs()
    check("muted excursion ends without an 'OK' push", pushes() == [] and store.get_state("watchdog:backup") in ("", "0"))

    # A failed send is retried at the next check
    os.remove(backups / "data-2026-10-17.db.gz"); os.remove(backups / "data-2026-10-18.db.gz")
    m.send.side_effect = Exception("FCM down")
    server_checks.check_watchdogs()
    m.send.side_effect = None
    check("failed send: flag not set", store.get_state("watchdog:backup") in ("", "0"))
    m.Message.reset_mock()
    server_checks.check_watchdogs()
    check("...retried next time", pushes() == [("backup", "Backup failed")])
    con = sqlite3.connect(config.DB)
    body = [r[0] for r in con.execute("SELECT value FROM events WHERE type='WATCHDOG_BACKUP'")]
    con.close()
    check("event logged with 'last: never'", any("last: never" in b for b in body))

    # Disk: below the minimum, then back above min + hysteresis
    free = server_checks.disk_free_mb()
    server_checks.DISK_MIN_FREE_MB = free + 1000
    server_checks.check_watchdogs()
    check("low disk: 'Disk almost full'", pushes() == [("disk", "Disk almost full")])
    server_checks.DISK_MIN_FREE_MB = free - config.DISK_FREE_HYSTERESIS_MB / 2
    server_checks.check_watchdogs()
    check("hysteresis: not 'OK' just above the minimum", pushes() == [])
    server_checks.DISK_MIN_FREE_MB = free - config.DISK_FREE_HYSTERESIS_MB - 100
    server_checks.check_watchdogs()
    check("disk OK again", pushes() == [("disk", "Disk space OK again")])


# ---- test_issue206_cert_watchdog ----
# #206: watchdog push before a TLS certificate expires.

def test_issue206_cert_watchdog(env):
    import shutil, socket, ssl, subprocess, threading, time
    import pytest
    import server
    import store, alerts, server_checks
    server.prepare()
    m = alerts.messaging

    def pushes():
        out = [(c.kwargs["data"]["device"], c.kwargs["data"]["title"]) for c in m.Message.call_args_list
               if c.kwargs.get("data", {}).get("event") == "WATCHDOG"]
        m.Message.reset_mock()
        return out

    calls = []
    expiry = {"value": None}
    def fake_expiry(host, port, timeout=10):
        calls.append((host, port))
        if isinstance(expiry["value"], Exception):
            raise expiry["value"]
        return expiry["value"]
    real_expiry = server_checks.cert_expiry
    server_checks.cert_expiry = fake_expiry

    def run(days=None):
        if days is not None:
            expiry["value"] = time.time() + days * 86400
        server_checks._certs_checked = 0   # skip the hourly limit
        server_checks.check_certs()

    # No CERT_CHECK (dev, tests): nothing is checked
    run(60)
    check("no targets: no check", calls == [] and pushes() == [])

    server_checks.CERT_CHECK = ["web.test:443"]
    run(60)
    check("valid for 60 days: checked, no push", calls == [("web.test", 443)] and pushes() == [])
    server_checks.check_certs()
    check("hourly: no second check within the hour", len(calls) == 1)

    run(10)
    check("10 days left: 'Certificate expires soon'", pushes() == [("cert_web.test_443", "Certificate expires soon")])
    run(9)
    check("once per excursion", pushes() == [])
    run(89)
    check("renewed: 'Certificate renewed'", pushes() == [("cert_web.test_443", "Certificate renewed")])
    check("flag cleared", store.get_state("watchdog:cert_web.test_443") in ("", "0"))

    expiry["value"] = "certificate has expired"
    run()
    check("fails verification: 'Certificate problem'", pushes() == [("cert_web.test_443", "Certificate problem")])
    expiry["value"] = ConnectionRefusedError("down")
    run()
    check("unreachable: no push, state kept", pushes() == [] and store.get_state("watchdog:cert_web.test_443") == "sent")
    run(89)
    check("...and 'renewed' once it's fine", pushes() == [("cert_web.test_443", "Certificate renewed")])

    # Quiet hours postpone it, like the other watchdogs
    quiet_now()
    run(5)
    check("quiet hours: postponed", pushes() == [] and store.get_state("watchdog:cert_web.test_443") in ("", "0"))
    store.set_state("quiet_hours", "0")
    run(5)
    check("after quiet hours: pushed", pushes() == [("cert_web.test_443", "Certificate expires soon")])

    # The real check against a local TLS server with a self-signed certificate: untrusted,
    # so it returns the reason instead of a date; a closed port raises OSError
    server_checks.cert_expiry = real_expiry
    if not shutil.which("openssl"):
        pytest.skip("openssl not installed")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "k.pem",
                    "-out", "c.pem", "-days", "1", "-subj", "/CN=localhost"], check=True, capture_output=True)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain("c.pem", "k.pem")
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    def serve():
        conn, _ = listener.accept()
        try:
            ctx.wrap_socket(conn, server_side=True).close()
        except (ssl.SSLError, OSError):
            pass   # the client aborts the handshake on the untrusted certificate
    t = threading.Thread(target=serve); t.start()
    reason = server_checks.cert_expiry("localhost", port, timeout=5)
    t.join(); listener.close()
    check("self-signed: reason string", isinstance(reason, str) and "self" in reason.lower())
    try:
        server_checks.cert_expiry("127.0.0.1", port, timeout=2)
        check("closed port raises OSError", False)
    except OSError:
        check("closed port raises OSError", True)


# ---- test_issue397_cert_per_target ----
# #397: the certificate watchdog keeps one alert per target, so two hosts on the same port
# don't end each other's alert.

def test_issue397_cert_per_target(env):
    import server
    import alerts, server_checks
    server.prepare()
    m = alerts.messaging

    def pushes():
        out = [(c.kwargs["data"]["device"], c.kwargs["data"]["title"]) for c in m.Message.call_args_list
               if c.kwargs.get("data", {}).get("event") == "WATCHDOG"]
        m.Message.reset_mock()
        return out

    days = {"a.test": 60, "b.test": 60}
    server_checks.cert_expiry = lambda host, port, timeout=10: time.time() + days[host] * 86400
    server_checks.CERT_CHECK = ["a.test:443", "b.test:443"]

    def run():
        server_checks._certs_checked = 0   # skip the hourly limit
        server_checks.check_certs()

    run()
    check("both fine: no push", pushes() == [])
    days["a.test"] = 10
    run()
    check("a expires soon: its own alert", pushes() == [("cert_a.test_443", "Certificate expires soon")])
    run()
    run()
    check("b being fine doesn't end a's alert", pushes() == [])
    days["a.test"] = 89
    run()
    check("a renewed: its own all-clear", pushes() == [("cert_a.test_443", "Certificate renewed")])


# ---- test_issue303_robustness ----
# #303: each 5-minute step on its own (a failing one doesn't skip the fridge check), the
# presence device checked like the env one, ?days=² is a 400, non-room devices left out of
# the air and 24 h stats, state.reset() clears the push back-off.

def test_issue303_robustness(env):
    import server, api, ingest, server_checks, state
    from store import db, utcnow
    server.prepare()

    def q(sql, *args):
        with db() as conn:
            return conn.execute(sql, args).fetchall()

    # --- the summaries loop: fridge and baseline are their own steps, a raising one skips nothing
    names = [n for n, _ in ingest.SUMMARY_STEPS]
    check("fridge first, baseline after the rollup",
          names[0] == "fridge alert check" and names.index("baseline check") > names.index("hourly rollup"))
    ran = []
    def boom():
        raise OSError("disk gone")
    saved = ingest.SUMMARY_STEPS
    ingest.SUMMARY_STEPS = (("a", boom), ("b", lambda: ran.append("b")), ("c", boom), ("d", lambda: ran.append("d")))
    ingest.run_summary_steps()
    ingest.SUMMARY_STEPS = saved
    check("steps after a raising one still run", ran == ["b", "d"])

    # --- check_watchdogs: a failing disk check doesn't skip the certificates
    certs = []
    server_checks.disk_free_mb = boom
    server_checks.check_certs = lambda now: certs.append(now)
    server_checks.check_watchdogs()
    check("certificates checked after the disk check raised", certs == [None])

    # --- the presence device is checked like the env one
    mqtt = lambda p: ingest.on_message(None, None, types.SimpleNamespace(
        retain=False, topic="home/esp32/presence", payload=json.dumps(p).encode()))
    mqtt({"device": 42, "presence": True})
    mqtt({"device": "x" * 300, "presence": True})
    check("bad presence device IDs dropped", q("SELECT COUNT(*) FROM presence_readings") == [(0,)])
    mqtt({"presence": True, "moving": True})
    check("no device: the radar's default", q("SELECT DISTINCT device FROM presence_readings") == [(ingest.PRESENCE_DEVICE,)])

    # --- ?days= with a Unicode digit
    auth = {"Authorization": "Basic " + base64.b64encode(b"u:p").decode()}
    client = api.app.test_client()
    for path in ("/api/hourly", "/api/daily"):
        r = client.get(path + "?days=²", headers=auth)
        check(f"{path}?days=² is a 400", r.status_code == 400)

    # --- a non-room device doesn't leak into /api/air or the 24 h stats
    now = utcnow().strftime("%Y-%m-%d %H:%M:%S")
    with db() as conn:
        conn.execute("INSERT INTO readings (ts, device, temp, humidity, co2, pressure) VALUES (?, ?, ?, ?, ?, ?)",
                     (now, "home_ping_esp32", 21.0, 45.0, 600, 1010.0))
        conn.execute("INSERT INTO readings (ts, device, temp, humidity, co2, pressure) VALUES (?, ?, ?, ?, ?, ?)",
                     (now, "fridge_temp_esp32", 4.0, 90.0, 5000, 900.0))
    air = client.get("/api/air", headers=auth).get_json()
    check(f"/api/air is the room ({air['co2']}, {air['pressure']})", air["co2"] == 600 and air["pressure"] == 1010.0)
    stats = client.get("/api/stats24h_combined", headers=auth).get_json()
    check(f"24 h stats are the room ({stats['avg_temp']})", stats["avg_temp"] == 21.0)
    hourly = client.get("/api/hourly?days=1", headers=auth).get_json()
    check(f"/api/hourly CO2 is the room ({hourly[0]['avg_co2']})", hourly[0]["avg_co2"] == 600)

    # --- state.reset() clears the push back-off
    state.PUSH_FAILURES["x"] = 3
    state.reset()
    check("PUSH_FAILURES cleared", state.PUSH_FAILURES == {})
