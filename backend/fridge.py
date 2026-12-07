"""Fridge temperature monitor alerts (#290, #294, #300) and the door left open (#336).

The node decides the alert state (contracts/mqtt.md, home/esp32/fridge_temp); this pushes
when it changes. system_state:
- fridge_alert_state: the state last handled ("" = normal).
- fridge_alert_shown: "sent" / "muted" for that state's push, "" when there was none. A muted
  one (quiet hours, switch off) is pushed once that's over if the state still holds, and a
  "back to normal" only follows a sent one.
Both are saved only after the push went out, so a failed one is retried (#251 backoff).
- fridge_alert_urgent: "1" while the notification on the phone is a "too warm" one (URGENT).

Too warm (URGENT, #351) comes through quiet hours, and so does the "back to normal" that
replaces it; only the "fridge" switch mutes them. Too cold and warming up wait for the end of
quiet hours as above.

The node keeps its condition timers in RAM: after a reboot it reports "" (or a milder state)
until they've run again, up to 2 h. A step down while the node is younger than that and the
temperature is still outside the normal range is a reboot, not a recovery, and is held.
A step down between two alert states (cooling from warm_critical to warm_low) isn't pushed:
the more severe notification stays.
"""

import json
import logging
import math
import time
from datetime import timedelta

import alerts
import state
from config import (
    FRIDGE_DEVICE, FRIDGE_LIMITS_DEFAULT, FRIDGE_VALID, FRIDGE_DOOR_CLOSED_C, FRIDGE_DOOR_FALL_C, FRIDGE_DOOR_OPEN_MINUTES,
    FRIDGE_DOOR_PEAK_C, FRIDGE_DOOR_RISE_C, FRIDGE_DOOR_SETTLED_MINUTES,
    FRIDGE_DOOR_RISE_MINUTES, NOTIFICATION_COOLDOWN,
)
from store import db, get_state, log_event, parse_ts, set_state, utcnow

log = logging.getLogger(__name__)

DEVICE = FRIDGE_DEVICE
EVENT = "FRIDGE_ALERT"   # alert and recovery share it: one notification slot on the phone

URGENT = ("warm_critical", "warm_critical_duration")
SEVERITY = {"": 0, "cold": 1, "warm_low": 1, "warm_critical": 2, "warm_critical_duration": 2}


# ---- The node's limits (#417) ----
# The node decides the alert from its own limits and publishes them; everything here that names
# a limit (the push texts, the reboot hold's normal range, its longest timer) reads them, so a
# limit change is a flash only.

def valid_limits(value):
    """The limits dict if [value] is a complete, sane set, else None. Extra keys are ignored."""
    if not isinstance(value, dict):
        return None
    out = {}
    for key in FRIDGE_LIMITS_DEFAULT:
        v = value.get(key)
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            return None
        out[key] = v
    lo, hi = FRIDGE_VALID
    if not (lo <= out["cold"] < out["warm"] <= out["hot"] <= hi and 0 <= out["hysteresis"] <= 5
            and 1 <= out["minutes"] <= out["long_minutes"] <= 24 * 60):
        return None
    return out


def limits():
    """The newest limits the node published, or FRIDGE_LIMITS_DEFAULT before it has."""
    try:
        saved = valid_limits(json.loads(get_state("fridge_limits", "") or "null"))
    except ValueError:
        saved = None
    return saved or dict(FRIDGE_LIMITS_DEFAULT)


def note_limits(value):
    """Keep the limits from a fridge reading when they're valid and new; a bad set is logged and
    the previous one stays."""
    new = valid_limits(value)
    if new is None:
        log.warning("%s: bad limits %.120r, ignored", DEVICE, value)
        return
    text = json.dumps(new, sort_keys=True)
    if text != get_state("fridge_limits", ""):
        log.info("%s: alert limits %s", DEVICE, text)
        set_state("fridge_limits", text)


def _n(v):
    """7.0 -> "7", -0.5 -> "-0.5": a limit in a push text."""
    return f"{v:g}"


def message(alert, lim):
    """(title, body) of the push for [alert] under the limits [lim]."""
    m, hours = _n(lim["minutes"]), _n(lim["long_minutes"] / 60)
    return {
        "cold": ("Fridge too cold", f"Below {_n(lim['cold'])} °C for {m}+ minutes"),
        "warm_low": ("Fridge warming up", f"Above {_n(lim['warm'])} °C for {m}+ minutes"),
        "warm_critical": ("Fridge too warm", f"Above {_n(lim['hot'])} °C for {m}+ minutes"),
        "warm_critical_duration": ("Fridge too warm (sustained)",
                                   f"Above {_n(lim['warm'])} °C for {hours}+ hours"),
    }.get(alert, ("Fridge alert", f"Alert: {alert}"))


def normal_range(lim):
    """Where no condition can hold: past both limits by the hysteresis (the reboot hold, #300)."""
    return lim["cold"] + lim["hysteresis"], lim["warm"] - lim["hysteresis"]


def _push(current, last, urgent):
    """Push the alert for [current] ("" = back to normal, after [last]); [urgent]: through
    quiet hours."""
    if current:
        title, body = message(current, limits())
        detail = f"alert={current} (was: {last or 'normal'})"
    else:
        title, body = "Fridge back to normal", "Temperature is within normal range"
        detail = f"back to normal (was: {last})"
    return alerts.alert(DEVICE, "FRIDGE_ALERT" if current else "FRIDGE_ALERT_RECOVERY", detail,
                        title=title, body=body,
                        data={"event": EVENT, "device": DEVICE, "alert": current},
                        cooldown_key=f"fridge:{current or 'normal'}", kind="fridge",
                        ignore_quiet=urgent)


def _save(current, shown, urgent=None):
    """[urgent]: whether a "too warm" notification is on the phone now; None leaves it."""
    set_state("fridge_alert_state", current)
    set_state("fridge_alert_shown", shown)
    if urgent is not None:
        set_state("fridge_alert_urgent", "1" if urgent else "")


def check_fridge_alerts(now=None):
    """Push when the newest fridge reading's alert state differs from the one handled."""
    now = time.time() if now is None else now
    with db() as conn:
        row = conn.execute(
            "SELECT alert, temp, uptime FROM readings WHERE device = ? ORDER BY id DESC LIMIT 1",
            (DEVICE,)).fetchone()
    if not row:
        return
    current, temp, uptime = (row[0] or ""), row[1], row[2]
    last = get_state("fridge_alert_state", "") or ""
    shown = get_state("fridge_alert_shown", "") or ""

    if current == last:
        # A muted alert that still holds: push it once it isn't muted any more
        urgent = current in URGENT
        if current and shown == "muted" and alerts.alert_muted("fridge", urgent) is None:
            if _push(current, last, urgent) == "sent":
                _save(current, "sent", urgent)
        return

    milder = SEVERITY.get(current, 1) < SEVERITY.get(last, 1)
    # The node's longest timer and the range where no condition can hold, from its limits
    lim = limits()
    lo, hi = normal_range(lim)
    if milder and uptime is not None and uptime < lim["long_minutes"] * 60 and not (
            temp is not None and lo <= temp <= hi):
        return   # rebooted node, timers not run yet: hold the last state

    if now - state.LAST_NOTIFICATION.get(f"fridge:{current or 'normal'}", 0) <= NOTIFICATION_COOLDOWN:
        return   # not saved: checked again on the next run

    if not current:
        if shown == "sent" and not _push("", last, get_state("fridge_alert_urgent", "") == "1"):
            return
        _save("", "", False)
    elif milder and shown:
        _save(current, shown)   # cooling down between alerts: keep the more severe notification
    else:
        if current in HELD and _held(current):
            return   # loading the fridge (#419): not saved, so pushed once it's over if still on
        result = _push(current, last, current in URGENT)
        if result:
            _save(current, result, result == "sent" and current in URGENT)


# ---------- loading the fridge (#419) ----------
# The app's "Loading the fridge" button: with the door open while it's loaded, the probe's air
# warms fast and the door push, then "too warm" 30 min later, were near certain. For the chosen
# time the start of a warm alert or a door push is held, not saved, so whatever is still on
# when it ends is pushed then. Cold, recoveries and node or sensor problems aren't held.
# system_state: fridge_loading_until = its end (UTC), "" when none; fridge_loading_held = what
# was last logged as held, so each is logged once.

HELD = ("warm_low", "warm_critical", "warm_critical_duration")
_TS = "%Y-%m-%d %H:%M:%S"


def loading_until(now=None):
    """The end of the hold ("YYYY-MM-DD HH:MM:SS", UTC) while one is on, else None."""
    until = get_state("fridge_loading_until", "") or ""
    return until if until and parse_ts(until) > (now or utcnow()) else None


def set_loading(minutes):
    """Start a hold of [minutes] from now, or end it (0). Returns its end, or None."""
    until = (utcnow() + timedelta(minutes=minutes)).strftime(_TS) if minutes else None
    set_state("fridge_loading_until", until or "")
    set_state("fridge_loading_held", "")
    log_event(DEVICE, "FRIDGE_LOADING", f"until {until} UTC ({minutes} min)" if until else "ended")
    return until


def _held(what):
    """True while a hold is on: [what] (an alert state, or "door") isn't pushed yet."""
    if loading_until() is None:
        return False
    if get_state("fridge_loading_held", "") != what:
        set_state("fridge_loading_held", what)
        log_event(DEVICE, "FRIDGE_LOADING", f"held {what}")
    return True


# ---------- door left open (#336) ----------
# On every fridge reading (ingest), not in the 5-minute loop: the push should come about
# FRIDGE_DOOR_OPEN_MINUTES after the door opened, not up to 5 min later. The node decides the
# temperature alerts above; this one is the backend's, from the readings.
# system_state: fridge_door_rise = "<start ts>|<base °C>" while a fast rise is being watched;
# fridge_door = the Excursion state of its push ("sent" / "muted", "" when none).

# Through quiet hours (#393): a door left open at night is worth waking up for, like a fridge
# too warm (#351), and in the morning it's too late; only the "fridge" switch mutes it
DOOR = alerts.Excursion("fridge_door", "fridge", DEVICE, {"event": "FRIDGE_DOOR", "device": DEVICE},
                        ignore_quiet=True)


def door_step(rise, recent, lim=None):
    """One reading through the door rule; also used by tools/fridge_door_replay.py.

    [rise]: (start datetime, base °C, peak °C) of the fast rise being watched, or None.
    [recent]: the fridge's (datetime, °C) readings of the last FRIDGE_DOOR_RISE_MINUTES or more,
    oldest first, the newest last. Returns (rise, event): event "open" while the door looks
    left open, FRIDGE_DOOR_OPEN_MINUTES in and still near its peak (#420; every such reading,
    the push itself is once), "closed" when a watched rise is over: back near the base, or
    cooling down from its peak (#411), or settled: FRIDGE_DOOR_SETTLED_MINUTES in and no warmer
    than the warm limit.
    [lim]: the node's limits (limits()); None = FRIDGE_LIMITS_DEFAULT. A rise from below the cold
    limit is the fridge coming back from too cold, not a door.
    """
    lim = lim or FRIDGE_LIMITS_DEFAULT
    ts, temp = recent[-1]
    if rise is None:
        window = [r for r in recent if r[0] >= ts - timedelta(minutes=FRIDGE_DOOR_RISE_MINUTES)]
        # The newest of the lowest readings: the last one before the door opened, so the
        # minutes count from the opening, not from a steady stretch before it
        start, base = min(window, key=lambda r: (r[1], -r[0].timestamp()))
        if temp - base < FRIDGE_DOOR_RISE_C or base < lim["cold"]:
            return None, None
        rise = (start, base, temp)
    start, base, peak = rise
    if temp <= base + FRIDGE_DOOR_CLOSED_C or temp <= peak - FRIDGE_DOOR_FALL_C:
        return None, "closed"
    if ts - start >= timedelta(minutes=FRIDGE_DOOR_SETTLED_MINUTES) and temp <= lim["warm"]:
        return None, "closed"
    peak = max(peak, temp)
    # Open only while still near the peak (#420): a reading already falling from it is a shut
    # door cooling down, not "not cooling down". Rounded: the node sends 0.1 °C steps.
    near_peak = round(peak - temp, 2) <= FRIDGE_DOOR_PEAK_C
    late = ts - start >= timedelta(minutes=FRIDGE_DOOR_OPEN_MINUTES)
    return (start, base, peak), "open" if late and near_peak else None


def door_state():
    """{"door_open", "door_open_since"} for /api/latest_all (#361): open from the push (sent or
    muted, so also in quiet hours) until the rise is over; since = the start of the rise."""
    if DOOR.current()[0] is None:
        return {"door_open": False, "door_open_since": None}
    start = (get_state("fridge_door_rise", "") or "").partition("|")[0]
    return {"door_open": True, "door_open_since": start.replace(" ", "T") + "Z" if start else None}


def check_door(now=None):
    """The door rule on the newest fridge reading; pushes "Fridge door open?" once per rise and
    "Fridge door closed" after a sent one."""
    since = (now or utcnow()) - timedelta(minutes=FRIDGE_DOOR_RISE_MINUTES + 1)
    with db() as conn:
        rows = conn.execute(
            "SELECT ts, temp FROM readings WHERE device = ? AND temp IS NOT NULL AND ts >= ? ORDER BY ts",
            (DEVICE, since.strftime("%Y-%m-%d %H:%M:%S"))).fetchall()
    if not rows:
        return None
    recent = [(parse_ts(ts), temp) for ts, temp in rows]
    saved = get_state("fridge_door_rise", "") or ""
    # "start|base|peak"; before #411 "start|base", whose peak starts from the base
    start, base, *peak = saved.split("|") if saved else ("", "")
    rise = (parse_ts(start), float(base), float(peak[0]) if peak else float(base)) if saved else None

    watched = rise
    rise, event = door_step(rise, recent, limits())
    new = f"{rise[0].strftime('%Y-%m-%d %H:%M:%S')}|{rise[1]}|{rise[2]}" if rise else ""
    if new != saved:
        set_state("fridge_door_rise", new)
    ts, temp = recent[-1]
    if event == "open" and not _held("door"):   # loading the fridge (#419): pushed after, if still open
        minutes = round((ts - rise[0]).total_seconds() / 60)
        DOOR.start("FRIDGE_DOOR_OPEN", f"temp={temp} (was {rise[1]} {minutes} min ago)",
                   "Fridge door open?", f"Up from {rise[1]:.1f} to {temp:.1f} °C in {minutes} min and not cooling down")
    elif event == "closed":
        # Back near where it started, closed by the fall from the peak (#411) while still warm
        # ("Back to 12.8 °C" read as if it were fine again, #421), or settled at a new level
        if temp <= watched[1] + FRIDGE_DOOR_CLOSED_C:
            how, body = "", f"Back to {temp:.1f} °C"
        elif temp <= watched[2] - FRIDGE_DOOR_FALL_C:
            how, body = " (cooling)", f"Cooling down again, {temp:.1f} °C now"
        else:
            how, body = " (settled)", f"Steady at {temp:.1f} °C"
        DOOR.end("FRIDGE_DOOR_CLOSED", f"temp={temp}{how}", "Fridge door closed", body)
    return event
