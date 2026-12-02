import asyncio
from datetime import UTC, datetime, time as dt_time, timedelta

from coc_api import close_session
from db import init_db
from helpers import (
    refresh_all_clans,
    refresh_all_players,
    refresh_all_wars,
    snapshot_ranks,
    sync_top_clans,
)

REFRESH_CLANS_INTERVAL = 6 * 3600     # also how fast a clan member's league promotion is seen
REFRESH_WARS_INTERVAL = 30 * 60
SYNC_TOP_CLANS_INTERVAL = 168 * 3600

# Priority pass = Legend I + own players (~11k, ~15 min): profile + battlelog every 3 h.
# A Legend I battlelog holds ~45 h of battles, so 3 h is far inside the safe window.
# The 04:30 pass is the pre-reset sweep (legend day resets at 05:00 UTC); ranks are
# snapshotted right after it, or at SNAPSHOT_DEADLINE at the latest.
PRE_RESET_SWEEP_TIME = dt_time(hour=4, minute=30, tzinfo=UTC)
PRIORITY_TIMES = [dt_time(hour=h, minute=30, tzinfo=UTC) for h in (1, 7, 10, 13, 16, 19, 22)]
SNAPSHOT_DEADLINE = dt_time(hour=4, minute=58, tzinfo=UTC)

# Rest pass = everyone else (~100k, profile only), once a day after the reset. Mondays it
# also re-checks tags that kept returning 404.
REST_PASS_TIME = dt_time(hour=5, minute=30, tzinfo=UTC)

# Cleared while a priority pass runs; the rest pass pauses between players meanwhile.
_priority_idle = asyncio.Event()
_priority_lock = asyncio.Lock()


def _next_at(times: list[dt_time], now: datetime) -> datetime:
    candidates = []
    for t in times:
        target = now.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        candidates.append(target)
    return min(candidates)


async def _run_periodic(name: str, interval_seconds: float, coro_fn, *, initial_delay: float = 0):
    if initial_delay:
        await asyncio.sleep(initial_delay)
    while True:
        try:
            await coro_fn()
        except Exception as e:
            print(f"[{name}] unhandled error: {e}")
        await asyncio.sleep(interval_seconds)


async def _run_at_times(name: str, times: list[dt_time], coro_fn):
    while True:
        now = datetime.now(UTC)
        await asyncio.sleep((_next_at(times, now) - now).total_seconds())
        try:
            await coro_fn()
        except Exception as e:
            print(f"[{name}] unhandled error: {e}")


async def _priority_pass():
    if _priority_lock.locked():
        print("[refresh_players:priority] previous pass still running; skipping")
        return
    async with _priority_lock:
        _priority_idle.clear()
        try:
            await refresh_all_players(concurrency=10, mode="priority")
        finally:
            _priority_idle.set()


async def _sweep_or_wait():
    # A pass that is already running covers the same players; just wait for it.
    if _priority_lock.locked():
        await _priority_idle.wait()
    else:
        await _priority_pass()


async def _pre_reset_sweep():
    now = datetime.now(UTC)
    print("[pre_reset_sweep] starting")
    sweep = asyncio.create_task(_sweep_or_wait())
    deadline = now.replace(hour=SNAPSHOT_DEADLINE.hour, minute=SNAPSHOT_DEADLINE.minute,
                           second=0, microsecond=0)
    done, _ = await asyncio.wait({sweep}, timeout=max(0.0, (deadline - now).total_seconds()))
    if not done:
        print("[pre_reset_sweep] not finished by the snapshot deadline; snapshotting now")
    for attempt in range(3):
        try:
            await snapshot_ranks()
            break
        except Exception as e:
            print(f"[pre_reset_sweep] snapshot attempt {attempt + 1} failed: {e}")
            await asyncio.sleep(5)
    await sweep
    print("[pre_reset_sweep] done")


async def _startup_priority_pass():
    # One pass right after (re)start so a deploy never leaves a 3 h gap.
    await asyncio.sleep(10)
    try:
        await _priority_pass()
    except Exception as e:
        print(f"[startup_priority] unhandled error: {e}")


async def _rest_pass():
    recheck = datetime.now(UTC).weekday() == 0
    await refresh_all_players(concurrency=10, mode="rest", run_while=_priority_idle, recheck_dead=recheck)


async def main():
    init_db()
    _priority_idle.set()
    print("[worker] Starting background data-fetch worker")
    try:
        await asyncio.gather(
            _startup_priority_pass(),
            _run_at_times("refresh_players:priority", PRIORITY_TIMES, _priority_pass),
            _run_at_times("pre_reset_sweep", [PRE_RESET_SWEEP_TIME], _pre_reset_sweep),
            _run_at_times("refresh_players:rest", [REST_PASS_TIME], _rest_pass),
            _run_periodic("refresh_clans", REFRESH_CLANS_INTERVAL, refresh_all_clans, initial_delay=30),
            _run_periodic("refresh_wars", REFRESH_WARS_INTERVAL, refresh_all_wars, initial_delay=60),
            _run_periodic("sync_top_clans", SYNC_TOP_CLANS_INTERVAL, sync_top_clans),
        )
    finally:
        await close_session()


if __name__ == "__main__":
    asyncio.run(main())
