import asyncio
import os
import random
import time

import aiohttp
from dotenv import load_dotenv

load_dotenv()

API_KEY = os.getenv("COC_API_KEY")
BASE_URL = "https://api.clashofclans.com/v1"

headers = {
    "Authorization": f"Bearer {API_KEY}"
}

# Requests per second across this process (worker and bot each have their own budget).
RATE_LIMIT = float(os.getenv("COC_RATE_LIMIT", "25"))
MAX_RETRIES = 2            # extra attempts for 5xx / timeouts / dropped connections
MAX_PAUSE_ON_429 = 60.0    # seconds

_TIMEOUT = aiohttp.ClientTimeout(total=20, connect=5)
_RETRY_STATUSES = {500, 502, 503, 504}

# One keep-alive session per event loop: a fresh session per request costs a TCP+TLS
# handshake every time (~0.7 s locally). Scripts that call asyncio.run() repeatedly
# get a new loop, so the session is tied to the loop that created it.
_session: aiohttp.ClientSession | None = None
_session_loop: asyncio.AbstractEventLoop | None = None


async def _get_session() -> aiohttp.ClientSession:
    global _session, _session_loop
    loop = asyncio.get_running_loop()
    if _session is None or _session.closed or _session_loop is not loop:
        _session = aiohttp.ClientSession(
            headers=headers,
            timeout=_TIMEOUT,
            connector=aiohttp.TCPConnector(limit=30, ttl_dns_cache=300, keepalive_timeout=60),
        )
        _session_loop = loop
    return _session


async def close_session():
    global _session
    if _session is not None and not _session.closed:
        await _session.close()
    _session = None


class _RateLimiter:
    """Spaces request starts evenly at `rate` per second; a 429 pauses every caller."""

    def __init__(self, rate: float):
        self.interval = 1.0 / rate if rate > 0 else 0.0
        self.next_slot = 0.0
        self.paused_until = 0.0

    async def acquire(self):
        now = time.monotonic()
        slot = max(now, self.next_slot, self.paused_until)
        self.next_slot = slot + self.interval
        if slot > now:
            await asyncio.sleep(slot - now)

    def pause(self, seconds: float):
        self.paused_until = max(self.paused_until, time.monotonic() + seconds)


_limiter = _RateLimiter(RATE_LIMIT)


def _path(url: str) -> str:
    return url[len(BASE_URL):] if url.startswith(BASE_URL) else url


async def _request(method: str, url: str, retries: int = MAX_RETRIES, **kwargs) -> tuple[int, dict | None]:
    """Returns (status, json). status 0 = network failure after all retries."""
    for attempt in range(retries + 1):
        await _limiter.acquire()
        try:
            session = await _get_session()
            async with session.request(method, url, **kwargs) as response:
                if response.status == 200:
                    return 200, await response.json()
                if response.status == 429:
                    retry_after = response.headers.get("Retry-After")
                    pause = min(float(retry_after), MAX_PAUSE_ON_429) if retry_after and retry_after.isdigit() else 30.0
                    print(f"API 429 {_path(url)} — pausing all requests {pause:.0f}s")
                    _limiter.pause(pause)
                    continue
                if response.status in _RETRY_STATUSES and attempt < retries:
                    await asyncio.sleep(1.5 * (attempt + 1) + random.random())
                    continue
                body = (await response.text())[:200]
                # 404 (unknown tag) and 403 (private war log) are routine; keep the line short.
                if response.status in (403, 404):
                    print(f"API {response.status} {_path(url)}")
                else:
                    print(f"API error {response.status} {_path(url)}: {body}")
                return response.status, None
        except (asyncio.TimeoutError, aiohttp.ClientError) as e:
            if attempt < retries:
                await asyncio.sleep(1.5 * (attempt + 1) + random.random())
                continue
            print(f"API network error {_path(url)}: {type(e).__name__} {e}")
            return 0, None
    return 429, None


async def _get(url):
    _status, data = await _request("GET", url)
    return data


async def get_battlelog(tag):
    tag = tag.replace("#", "%23")
    data = await _get(f"{BASE_URL}/players/{tag}/battlelog")
    return data["items"] if data else []

async def get_player_profile(tag: str) -> dict | None:
    tag = tag.replace("#", "%23")
    return await _get(f"{BASE_URL}/players/{tag}")


async def get_player_status(tag) -> tuple[int, tuple | None]:
    """(http_status, get_player tuple). Lets callers tell a deleted/banned tag (404)
    from a transient failure."""
    status, data = await _request("GET", f"{BASE_URL}/players/{tag.replace('#', '%23')}")
    return status, (_player_tuple(data) if data else None)


async def get_player(tag):
    tag = tag.replace("#", "%23")
    data = await _get(f"{BASE_URL}/players/{tag}")
    return _player_tuple(data) if data else None


def _player_tuple(data: dict):
    current_season = data.get("legendStatistics", {}).get("currentSeason", {})
    season_trophies = current_season.get("trophies")
    rank = current_season.get("rank")
    league_tier = data.get("leagueTier", {}).get("name", "")
    if season_trophies is None:
        season_trophies = data.get("trophies")
    return (data["tag"], data["name"], season_trophies, rank, data.get("townHallLevel"), league_tier)

async def get_top_clans(limit: int = 200) -> list[dict]:
    data = await _get(f"{BASE_URL}/locations/global/rankings/clans?limit={limit}")
    return data.get("items", []) if data else []

async def get_top_players(limit: int = 200) -> list[dict]:
    data = await _get(f"{BASE_URL}/locations/global/rankings/players?limit={limit}")
    return data.get("items", []) if data else []

async def get_clan(tag):
    tag = tag.replace("#", "%23")
    data = await _get(f"{BASE_URL}/clans/{tag}")
    return (data["tag"], data["name"]) if data else None

async def get_clan_war_league(tag: str) -> str | None:
    tag = tag.replace("#", "%23")
    data = await _get(f"{BASE_URL}/clans/{tag}")
    if not data:
        return None
    return data.get("warLeague", {}).get("name")

async def get_clan_members(tag):
    tag = tag.replace("#", "%23")
    data = await _get(f"{BASE_URL}/clans/{tag}/members")
    return data["items"] if data else []

async def get_current_war_status(clan_tag: str) -> tuple[int, dict | None]:
    """403 = the clan's war log is private."""
    return await _request("GET", f"{BASE_URL}/clans/{clan_tag.replace('#', '%23')}/currentwar")


async def get_current_war(clan_tag: str) -> dict | None:
    return (await get_current_war_status(clan_tag))[1]


async def get_cwl_group_status(clan_tag: str) -> tuple[int, dict | None]:
    """404 = the clan is not in a CWL group right now."""
    return await _request("GET", f"{BASE_URL}/clans/{clan_tag.replace('#', '%23')}/currentwar/leaguegroup")


async def get_cwl_group(clan_tag: str) -> dict | None:
    return (await get_cwl_group_status(clan_tag))[1]


async def get_cwl_war(war_tag: str) -> dict | None:
    war_tag = war_tag.replace("#", "%23")
    return await _get(f"{BASE_URL}/clanwarleagues/wars/{war_tag}")


async def verify_player_token(tag: str, token: str) -> bool:
    tag = tag.replace("#", "%23")
    # No retries: a token check should not be replayed if the first attempt's outcome is unknown.
    status, data = await _request("POST", f"{BASE_URL}/players/{tag}/verifytoken", retries=0,
                                  json={"token": token})
    return status == 200 and bool(data) and data.get("status") == "ok"
