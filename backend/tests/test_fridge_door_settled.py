"""The door rule and a fridge that changes level: a rise from below the cold limit (coming back
from too cold) is no door, and a watched rise ends once the fridge has settled in the normal
range. Readings from 2026-12-07: −2.8 °C for hours, then up to 1.1 °C and steady; "Fridge door
open?" was pushed and the card showed the door open with no end."""

from datetime import datetime, timedelta

from support import check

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
