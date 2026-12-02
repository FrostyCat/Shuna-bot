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

REFRESH_PLAYERS_INTERVAL = 4 * 3600
REFRESH_CLANS_INTERVAL = 12 * 3600
REFRESH_WARS_INTERVAL = 30 * 60
SYNC_TOP_CLANS_INTERVAL = 168 * 3600

# Legend day resets at 05:00 UTC. The sweep refreshes only Legend I + own players
# (~11k, minutes) so it finishes before the reset; ranks are snapshotted right after it,
# or at SNAPSHOT_DEADLINE at the latest so the snapshot is always pre-reset.
PRE_RESET_SWEEP_TIME = dt_time(hour=4, minute=30, tzinfo=UTC)
SNAPSHOT_DEADLINE = dt_time(hour=4, minute=58, tzinfo=UTC)

# Cleared while the pre-reset sweep runs; the full refresh waits for it instead of
# running the same players twice in parallel.
_sweep_idle = asyncio.Event()


async def _run_periodic(name: str, interval_seconds: float, coro_fn, *, initial_delay: float = 0):
    if initial_delay:
        await asyncio.sleep(initial_delay)
    while True:
        try:
            await coro_fn()
        except Exception as e:
            print(f"[{name}] unhandled error: {e}")
        await asyncio.sleep(interval_seconds)


async def _run_daily_at(name: str, target_time: dt_time, coro_fn):
    while True:
        now = datetime.now(target_time.tzinfo)
        target = now.replace(hour=target_time.hour, minute=target_time.minute, second=0, microsecond=0)
        if target <= now:
            target = target + timedelta(days=1)
        await asyncio.sleep((target - now).total_seconds())
        try:
            await coro_fn()
        except Exception as e:
            print(f"[{name}] unhandled error: {e}")


async def _refresh_players_full():
    # Waits for the sweep before starting, and pauses between players if a sweep starts
    # mid-run, so the sweep gets the whole request budget before the reset.
    await refresh_all_players(concurrency=10, run_while=_sweep_idle)


async def _sweep_and_snapshot():
    print("[pre_reset_sweep] starting")
    _sweep_idle.clear()
    sweep = asyncio.create_task(refresh_all_players(concurrency=10, priority_only=True))
    sweep.add_done_callback(lambda _t: _sweep_idle.set())

    now = datetime.now(UTC)
    deadline = now.replace(hour=SNAPSHOT_DEADLINE.hour, minute=SNAPSHOT_DEADLINE.minute,
                           second=0, microsecond=0)
    timeout = max(0.0, (deadline - now).total_seconds())
    done, _ = await asyncio.wait({sweep}, timeout=timeout)
    if not done:
        print("[pre_reset_sweep] not finished by the snapshot deadline; snapshotting now")
    await snapshot_ranks()
    try:
        await sweep
    except Exception as e:
        print(f"[pre_reset_sweep] error: {e}")
    print("[pre_reset_sweep] done")


async def main():
    init_db()
    _sweep_idle.set()
    print("[worker] Starting background data-fetch worker")
    try:
        await asyncio.gather(
            _run_periodic("refresh_players", REFRESH_PLAYERS_INTERVAL, _refresh_players_full, initial_delay=10),
            _run_periodic("refresh_clans", REFRESH_CLANS_INTERVAL, refresh_all_clans, initial_delay=30),
            _run_periodic("refresh_wars", REFRESH_WARS_INTERVAL, refresh_all_wars, initial_delay=60),
            _run_periodic("sync_top_clans", SYNC_TOP_CLANS_INTERVAL, sync_top_clans),
            _run_daily_at("pre_reset_sweep", PRE_RESET_SWEEP_TIME, _sweep_and_snapshot),
        )
    finally:
        await close_session()


if __name__ == "__main__":
    asyncio.run(main())
