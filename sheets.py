import asyncio
import os
from datetime import UTC, datetime

import gspread
from dotenv import load_dotenv
from google.oauth2.service_account import Credentials

load_dotenv()

_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
_CREDENTIALS_PATH = os.getenv("GOOGLE_CREDENTIALS_PATH", "google-credentials.json")
_SPREADSHEET_ID = os.getenv("SUB_SPREADSHEET_ID", "")

_HEADERS = ["Discord ID", "Discord Name", "Group", "Date Added", "Added By", "Status", "Tag"]

_client = None


def _get_client():
    global _client
    if _client is None:
        creds = Credentials.from_service_account_file(_CREDENTIALS_PATH, scopes=_SCOPES)
        _client = gspread.authorize(creds)
    return _client


def _get_worksheet():
    if not _SPREADSHEET_ID:
        raise RuntimeError("SUB_SPREADSHEET_ID is not set in .env")
    sheet = _get_client().open_by_key(_SPREADSHEET_ID)
    ws = sheet.sheet1
    if ws.row_values(1) != _HEADERS:
        ws.update(values=[_HEADERS], range_name="A1")
    return ws


def _add_subscriber_sync(discord_id: str, discord_name: str, group: str, added_by: str):
    ws = _get_worksheet()
    now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M")
    ws.append_row([discord_id, discord_name, group, now, added_by, "Active", ""])


def _find_row_by_discord_id(ws, discord_id: str) -> int | None:
    ids = ws.col_values(1)
    for i, value in enumerate(ids[1:], start=2):
        if value == discord_id:
            return i
    return None


def _remove_subscriber_sync(discord_id: str) -> bool:
    ws = _get_worksheet()
    row = _find_row_by_discord_id(ws, discord_id)
    if row is None:
        return False
    ws.update_cell(row, 6, "Removed")
    return True


def _list_subscribers_sync(group: str | None = None) -> list[dict]:
    ws = _get_worksheet()
    records = ws.get_all_records()
    if group:
        records = [r for r in records if r.get("Group") == group and r.get("Status") == "Active"]
    else:
        records = [r for r in records if r.get("Status") == "Active"]
    return records


async def add_subscriber(discord_id: str, discord_name: str, group: str, added_by: str):
    await asyncio.to_thread(_add_subscriber_sync, discord_id, discord_name, group, added_by)


async def remove_subscriber(discord_id: str) -> bool:
    return await asyncio.to_thread(_remove_subscriber_sync, discord_id)


async def list_subscribers(group: str | None = None) -> list[dict]:
    return await asyncio.to_thread(_list_subscribers_sync, group)
