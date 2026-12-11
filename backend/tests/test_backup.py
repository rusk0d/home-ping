"""Backups: the nightly backup, the S3 copy, the restore drill.

Grouped by behaviour (#505); each section is one former test_issue<N> file, its
docstring kept as a comment.
"""
import gzip
import json
import os
import subprocess
import sys
import time

from support import BACKEND, check


# ---- test_issue78_backup ----
# #78: backup while a writer is busy, retention, restore

def test_issue78_backup(env):
    import sys, gzip, sqlite3, subprocess, threading
    from pathlib import Path
    backend = BACKEND

    con = sqlite3.connect("data.db")
    con.execute("CREATE TABLE readings (id INTEGER PRIMARY KEY, v REAL)")
    con.executemany("INSERT INTO readings (v) VALUES (?)", [(i,) for i in range(50000)])
    con.commit(); con.close()

    stop = False
    def writer():
        w = sqlite3.connect("data.db", timeout=10)
        while not stop:
            w.execute("INSERT INTO readings (v) VALUES (1)"); w.commit()
    t = threading.Thread(target=writer); t.start()
    r = subprocess.run([sys.executable, str(backend / "backup_db.py")], capture_output=True, text=True)
    stop = True; t.join()
    print(r.stdout.strip(), r.stderr.strip())
    check("backup ran while writing", r.returncode == 0)
    files = sorted(Path("backups").glob("data-*.db.gz"))
    check("one gz backup", len(files) == 1)
    Path("restored.db").write_bytes(gzip.decompress(files[0].read_bytes()))
    rc = sqlite3.connect("restored.db")
    check("restored copy is intact", rc.execute("PRAGMA integrity_check").fetchone()[0] == "ok")
    check("restored has the rows", rc.execute("SELECT COUNT(*) FROM readings").fetchone()[0] >= 50000)
    rc.close()
    check("no temp file left", not Path("backups/data.db.tmp").exists())

    for d in range(1, 11):
        Path(f"backups/data-2026-09-{d:02d}.db.gz").write_bytes(b"x")
    r = subprocess.run([sys.executable, str(backend / "backup_db.py"), "--keep", "7"], capture_output=True, text=True)
    left = sorted(p.name for p in Path("backups").glob("data-*.db.gz"))
    check("keeps the newest 7", len(left) == 7 and files[0].name in left and "data-2026-09-05.db.gz" in left and "data-2026-09-04.db.gz" not in left)

    r = subprocess.run([sys.executable, str(backend / "backup_db.py"), "--db", "missing.db"], capture_output=True, text=True)
    check("missing DB -> non-zero exit", r.returncode != 0 and "not found" in r.stderr)

    # #355: gzip failing halfway (disk full) leaves no truncated backup that looks fresh
    import os, time
    sys.path.insert(0, str(backend))
    import backup_db
    out = Path("backups355")
    out.mkdir()
    (out / "data-2026-11-01.db.gz").write_bytes(gzip.compress(b"yesterday"))
    os.utime(out / "data-2026-11-01.db.gz", (time.time() - 86400,) * 2)
    (out / "data-2026-10-31.db.gz.tmp").write_bytes(b"left by a killed run")
    real = backup_db.shutil.copyfileobj
    def disk_full(f_in, f_out):
        f_out.write(f_in.read(4096))
        raise OSError(28, "No space left on device")
    backup_db.shutil.copyfileobj = disk_full
    try:
        backup_db.backup(Path("data.db"), out, 7)
        failed = False
    except OSError:
        failed = True
    finally:
        backup_db.shutil.copyfileobj = real
    names = sorted(p.name for p in out.iterdir())
    check(f"disk full: raised, only yesterday's backup left ({names})", failed and names == ["data-2026-11-01.db.gz"])
    target = backup_db.backup(Path("data.db"), out, 7)
    check("the next run writes a whole one", gzip.decompress(target.read_bytes())[:16] == b"SQLite format 3\x00"
          and not list(out.glob("*.tmp")))


# ---- test_issue122_offsite ----
# #122: the nightly backup is also uploaded to S3 (a fake boto3 here), and the watchdog
# pushes when no upload succeeded for too long.

FAKE_BOTO3 = '''
import json, os
class _S3:
    def put_object(self, Bucket, Key, Body):
        if os.environ.get("FAKE_S3_FAIL"):
            raise Exception("AccessDenied")
        with open("uploaded.json", "w") as f:
            json.dump({"bucket": Bucket, "key": Key, "size": len(Body.read())}, f)
def client(name, config=None):
    assert name == "s3"
    return _S3()
'''


def test_issue122_offsite(env):
    import json, sqlite3
    con = sqlite3.connect("data.db")
    con.execute("CREATE TABLE readings (v REAL)")
    con.commit(); con.close()

    fakes = env / "fakes"
    (fakes / "boto3").mkdir(parents=True)
    (fakes / "botocore").mkdir()
    (fakes / "boto3" / "__init__.py").write_text(FAKE_BOTO3)
    (fakes / "botocore" / "__init__.py").write_text("")
    (fakes / "botocore" / "config.py").write_text("def Config(**kw):\n    return kw\n")

    def run(**extra):
        e = dict(os.environ, PYTHONPATH=str(fakes), **extra)
        r = subprocess.run([sys.executable, str(BACKEND / "backup_db.py")], capture_output=True, text=True, env=e)
        print(r.stdout.strip(), r.stderr.strip())
        return r

    marker = env / "backups" / ".offsite-ok"
    r = run()
    check("no bucket: local backup only", r.returncode == 0 and not (env / "uploaded.json").exists() and not marker.exists())

    r = run(BACKUP_S3_BUCKET="bucket")
    up = json.loads((env / "uploaded.json").read_text())
    name = next((env / "backups").glob("data-*.db.gz")).name
    check("uploaded under backups/", r.returncode == 0 and up["bucket"] == "bucket" and up["key"] == "backups/" + name)
    check("the whole gz file", up["size"] == (env / "backups" / name).stat().st_size)
    check("marker names the object", marker.read_text().strip() == f"s3://bucket/backups/{name}")

    os.utime(marker, (1, 1))
    r = run(BACKUP_S3_BUCKET="bucket", FAKE_S3_FAIL="1")
    check("failed upload: exit 1 with the reason", r.returncode == 1 and "off-site upload failed: AccessDenied" in r.stderr)
    check("...marker untouched, local backup kept", marker.stat().st_mtime == 1 and (env / "backups" / name).exists())


def test_issue122_offsite_watchdog(env):
    import sqlite3
    os.environ["BACKUP_S3_BUCKET"] = "bucket"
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
    server_checks.check_watchdogs()
    check("no backup folder: no check", pushes() == [])

    backups.mkdir()
    (backups / "data-2026-10-20.db.gz").write_bytes(b"x")
    server_checks.check_watchdogs()
    check("never uploaded: 'Off-site backup failed'", pushes() == [("offsite", "Off-site backup failed")])
    con = sqlite3.connect(config.DB)
    body = [r[0] for r in con.execute("SELECT value FROM events WHERE type='WATCHDOG_OFFSITE'")]
    con.close()
    check("event says 'last: never'", any("last: never" in b for b in body))

    marker = backups / config.OFFSITE_MARKER
    marker.write_text("s3://bucket/backups/data-2026-10-20.db.gz\n")
    server_checks.check_watchdogs()
    check("upload again: 'Off-site backup OK again'", pushes() == [("offsite", "Off-site backup OK again")])

    t = time.time() - (config.OFFSITE_MAX_AGE_HOURS + 1) * 3600
    os.utime(marker, (t, t))
    server_checks.check_watchdogs()
    check("27 h old: pushes again, local backup still fine", pushes() == [("offsite", "Off-site backup failed")])

    server_checks.BACKUP_S3_BUCKET = ""
    store.set_state("watchdog:offsite", "")
    server_checks.check_watchdogs()
    check("no bucket: no check", pushes() == [])


# ---- test_issue339_restore_drill ----
# #339: the monthly restore drill restores the newest S3 backup (a fake boto3 here) into a
# temp DB and validates it; the watchdog pushes when it failed or is overdue.

# A bucket that is a folder (FAKE_S3_DIR): each file is an object, its mtime LastModified
FAKE_BOTO3_339 = '''
import os, shutil
from datetime import datetime, timezone
ROOT = os.environ["FAKE_S3_DIR"]
class _Pages:
    def paginate(self, Bucket, Prefix):
        objs = []
        for name in sorted(os.listdir(ROOT)):
            st = os.stat(os.path.join(ROOT, name))
            objs.append({"Key": Prefix + name, "Size": st.st_size,
                         "LastModified": datetime.fromtimestamp(st.st_mtime, timezone.utc)})
        return [{"Contents": objs}] if objs else [{}]
class _S3:
    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return _Pages()
    def download_file(self, bucket, key, path):
        shutil.copy(os.path.join(ROOT, key.split("/")[-1]), path)
def client(name, aws_access_key_id=None, aws_secret_access_key=None, config=None):
    assert name == "s3" and aws_access_key_id == "drill-key", "the drill's own key"
    return _S3()
'''


def _fakes(env):
    fakes = env / "fakes"
    (fakes / "boto3").mkdir(parents=True)
    (fakes / "botocore").mkdir()
    (fakes / "boto3" / "__init__.py").write_text(FAKE_BOTO3_339)
    (fakes / "botocore" / "__init__.py").write_text("")
    (fakes / "botocore" / "config.py").write_text("def Config(**kw):\n    return kw\n")
    return fakes


def test_issue339_restore_drill(env):
    import server
    import config, store, schema
    from datetime import timedelta
    from store import db, utcnow
    server.prepare()

    # A database worth restoring: readings over the last hours, rolled up like the backend does
    now = utcnow().replace(microsecond=0)
    with db() as conn:
        for minutes in range(0, 180, 5):
            conn.execute("INSERT INTO readings (device, ts, temp, humidity) VALUES ('home_ping_esp32', ?, 21, 45)",
                         ((now - timedelta(minutes=minutes)).strftime("%Y-%m-%d %H:%M:%S"),))
        conn.execute("DELETE FROM system_state WHERE key = 'hourly_until'")
    store.rollup_hourly()

    bucket = env / "bucket"
    bucket.mkdir()
    def upload(name, data, age_s=0):
        path = bucket / name
        path.write_bytes(data)
        t = time.time() - age_s
        os.utime(path, (t, t))

    fakes = _fakes(env)
    def run():
        e = dict(os.environ, PYTHONPATH=str(fakes), FAKE_S3_DIR=str(bucket), BACKUP_S3_BUCKET="b",
                 DRILL_AWS_ACCESS_KEY_ID="drill-key", DRILL_AWS_SECRET_ACCESS_KEY="s")
        r = subprocess.run([sys.executable, str(BACKEND / "backup_drill.py")], capture_output=True, text=True, env=e)
        print(r.stdout.strip(), r.stderr.strip())
        return r, json.loads((env / "backups" / config.DRILL_RESULT).read_text())

    r, res = run()
    check(f"empty bucket: failed ({res['error']})", r.returncode == 1 and not res["ok"] and "no backup found" in res["error"])

    good = gzip.compress((env / "data.db").read_bytes())
    upload("data-2026-11-01.db.gz", b"old one, never read", age_s=86400)
    upload("data-2026-11-02.db.gz", good)
    r, res = run()
    check(f"restored and validated ({res.get('error')})", r.returncode == 0 and res["ok"] and res["error"] is None)
    check("the newest object", res["object"] == "backups/data-2026-11-02.db.gz" and res["size_bytes"] == len(good))
    check(f"rows counted ({res.get('rows')})", res["rows"]["readings"] == 36 and res["rows"]["hourly"] >= 2)   # 2 or 3 complete hours, by the minute
    check("validate_db.py passed on the copy", any("All checks PASSED" in line for line in res["validate"]))
    check("run time recorded", res["ran"].endswith("Z"))

    check(f"started at the current version ({res.get('schema_version_started')})",
          res["schema_version_started"] == str(schema.SCHEMA_VERSION))

    # A backup from before #306: no schema_version, only the old #65 flag; still good (init_db
    # migrates it like any older database)
    with db() as conn:
        conn.execute("DELETE FROM system_state WHERE key = 'schema_version'")
        conn.execute("INSERT INTO system_state (key, value) VALUES ('ts_utc', '1')")
    upload("data-2026-11-02b.db.gz", gzip.compress((env / "data.db").read_bytes()))
    r, res = run()
    check(f"no schema_version: still OK ({res.get('error')})", r.returncode == 0 and res["ok"] and res["schema_version"] is None)

    # ...and one like the first real drill's (2026-11-07): from before the #290 fix and #331,
    # so the fridge is averaged into the room's hours and hourly has no fridge columns. Started
    # like the backend, migration 3 and the roll-up rebuild those hours: a good backup
    with db() as conn:
        fridge_ts = now - timedelta(minutes=90)
        conn.execute("INSERT INTO readings (device, ts, temp) VALUES (?, ?, 4.0)",
                     (config.FRIDGE_DEVICE, fridge_ts.strftime("%Y-%m-%d %H:%M:%S")))
        conn.execute("UPDATE hourly SET temp_avg = 17 WHERE hour >= ?", (fridge_ts.strftime("%Y-%m-%d %H:00:00"),))
        for col in ("fridge_avg", "fridge_min", "fridge_max"):
            conn.execute(f"ALTER TABLE hourly DROP COLUMN {col}")
    upload("data-2026-11-02c.db.gz", gzip.compress((env / "data.db").read_bytes()))
    r, res = run()
    check(f"fridge-mixed hours, no fridge columns: still OK ({res.get('error')}, {res.get('validate')})",
          r.returncode == 0 and res["ok"] and res["schema_version_started"] == str(schema.SCHEMA_VERSION))

    upload("data-2026-11-03.db.gz", b"not gzip at all")
    r, res = run()
    check(f"corrupt gz: failed ({res['error']})", r.returncode == 1 and "gunzip failed" in res["error"])

    # A copy whose hourly rows don't match its raw rows, and no migration rebuilds them:
    # validate_db.py must catch it
    with db() as conn:
        conn.execute("UPDATE hourly SET temp_avg = temp_avg + 5")
        conn.execute("INSERT OR REPLACE INTO system_state (key, value) VALUES ('schema_version', ?)",
                     (str(schema.SCHEMA_VERSION),))
    upload("data-2026-11-04.db.gz", gzip.compress((env / "data.db").read_bytes()))
    r, res = run()
    check(f"validate_db failure: failed ({res['error']})", r.returncode == 1 and "validate_db.py failed" in res["error"])

    upload("data-2026-11-05.db.gz", gzip.compress(b"SQLite format 3\x00" + b"\x00" * 200))
    r, res = run()
    check(f"not a database: failed ({res['error']})", r.returncode == 1 and not res["ok"])

    # #356: uploads stopped days ago: the newest backup still restores, but the drill fails
    for f in bucket.iterdir():
        t = time.time() - 4 * 86400
        os.utime(f, (t, t))
    upload("data-2026-11-06.db.gz", good, age_s=3 * 86400)
    r, res = run()
    check(f"3 days old: restored, but failed ({res['error']})", r.returncode == 1 and not res["ok"]
          and "3.0 days old" in res["error"] and any("All checks PASSED" in line for line in res["validate"]))
    check("its age recorded", 71 < res["backup_age_hours"] < 73)
    upload("data-2026-11-07.db.gz", good, age_s=40 * 3600)
    r, res = run()
    check(f"40 h old (a late night): OK ({res.get('error')})", r.returncode == 0 and res["ok"])


def test_issue339_drill_watchdog(env):
    os.environ.update(BACKUP_S3_BUCKET="bucket", DRILL_AWS_ACCESS_KEY_ID="drill-key")
    import server
    import config, alerts, server_checks
    server.prepare()
    m = alerts.messaging

    def pushes():
        out = [c.kwargs["data"]["title"] for c in m.Message.call_args_list
               if c.kwargs.get("data", {}).get("device") == "drill"]
        m.Message.reset_mock()
        return out

    def result(ok, days_ago=1, error=None):
        ran = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days_ago * 86400))
        (backups / config.DRILL_RESULT).write_text(json.dumps(
            {"ok": ok, "error": error, "object": "backups/data-2026-11-01.db.gz", "ran": ran}))

    backups = env / config.BACKUP_DIR
    server_checks.check_watchdogs()
    check("no backup folder: no check", pushes() == [] and server_checks.status()["drill"] is None)

    backups.mkdir()
    (backups / "data-2026-11-01.db.gz").write_bytes(b"x")
    (backups / config.OFFSITE_MARKER).write_text("s3://bucket/x\n")
    server_checks.check_watchdogs()
    check("never ran: overdue", pushes() == ["Restore drill overdue"])
    check("status: not ok", server_checks.status()["drill"] == {"last": None, "backup": None, "error": None, "ok": False})

    result(True)
    server_checks.check_watchdogs()
    check("ran fine: OK again", pushes() == ["Restore drill OK again"])
    st = server_checks.status()["drill"]
    check(f"status ok ({st})", st["ok"] is True and st["backup"] == "backups/data-2026-11-01.db.gz" and st["last"].endswith("Z"))

    result(False, error="integrity check failed: page 3")
    server_checks.check_watchdogs()
    check("failed: pushed once", pushes() == ["Restore drill failed"])
    server_checks.check_watchdogs()
    check("...not again", pushes() == [])
    result(True)
    server_checks.check_watchdogs()
    pushes()

    result(True, days_ago=config.DRILL_MAX_AGE_DAYS + 1)
    server_checks.check_watchdogs()
    check("36 days: overdue", pushes() == ["Restore drill overdue"] and server_checks.status()["drill"]["ok"] is False)

    (backups / config.DRILL_RESULT).write_text("{broken")
    check("unreadable result: a failed drill", server_checks.drill_result()["ok"] is False)

    server_checks.BACKUP_DRILL = False
    check("no drill key: no check", server_checks.status()["drill"] is None)
