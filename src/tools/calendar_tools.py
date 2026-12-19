"""Calendar tools, backed by the Mac's own calendar store.

The agent never talks to Google directly. Accounts added in System Settings → Internet
Accounts (Google, iCloud, Exchange) are synced by macOS into a local store, and the
native helper native/agentcal reads and writes that store with EventKit. A change is saved
locally at once and macOS uploads it whenever the Mac is online, so edits made without
Wi-Fi are kept and sync later, and conflicts are resolved by macOS.

CalendarStore runs the helper (and builds it the first time, or after main.swift changes).
CalendarTools wraps it in three token-lean tools for the model: one line per event and
short handles (e1, e2, …) instead of EventKit's long identifiers.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

from tools.tool_reporter import create_report

HELPER_DIR = Path(__file__).resolve().parents[2] / "native" / "agentcal"
# Built outside the repo: see native/agentcal/build.sh.
HELPER = Path.home() / "Library" / "Application Support" / "MacMiniAgent" / "AgentCalendar.app" / "Contents" / "MacOS" / "agentcal"
# The user's choice of calendar for new events. macOS's own default can't be changed through
# EventKit, so the app keeps its own and passes it on every create.
PREFS = Path.home() / "Library" / "Application Support" / "MacMiniAgent" / "calendar.json"
ACCOUNTS_URL = "x-apple.systempreferences:com.apple.Internet-Accounts-Settings.extension"
MAX_DAYS = 31
NOTE_CHARS = 80
SYNC_NOTE = "Saved on this Mac; macOS syncs it with the server when online."
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


class CalendarError(Exception):
    def __init__(self, message: str, access: str | None = None):
        super().__init__(message)
        self.access = access


class CalendarStore:
    """Runs native/agentcal. One instance can be shared; calls are independent."""

    _build_lock: asyncio.Lock | None = None

    @staticmethod
    def available() -> bool:
        return sys.platform == "darwin" and (HELPER.exists() or shutil.which("swiftc") is not None)

    async def ensure_built(self):
        source = HELPER_DIR / "main.swift"
        if HELPER.exists() and HELPER.stat().st_mtime >= source.stat().st_mtime:
            return
        if CalendarStore._build_lock is None:
            CalendarStore._build_lock = asyncio.Lock()
        async with CalendarStore._build_lock:
            if HELPER.exists() and HELPER.stat().st_mtime >= source.stat().st_mtime:
                return
            proc = await asyncio.create_subprocess_exec(
                "/bin/zsh", str(HELPER_DIR / "build.sh"),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            out, _ = await proc.communicate()
            if proc.returncode != 0:
                raise CalendarError("Could not build the calendar helper: " + out.decode(errors="replace")[-400:])

    @staticmethod
    def _prefs() -> dict:
        try:
            return json.loads(PREFS.read_text())
        except (OSError, ValueError):
            return {}

    def default_calendar(self) -> str:
        return self._prefs().get("default", "")

    def set_default_calendar(self, calendar_id: str):
        prefs = {**self._prefs(), "default": calendar_id}
        PREFS.parent.mkdir(parents=True, exist_ok=True)
        tmp = PREFS.with_suffix(".tmp")
        tmp.write_text(json.dumps(prefs))
        tmp.replace(PREFS)

    @staticmethod
    async def open_accounts_settings():
        """Opens System Settings → Internet Accounts, where Google is added. Apps can't add
        accounts to macOS themselves; this is as close as it gets."""
        proc = await asyncio.create_subprocess_exec("/usr/bin/open", ACCOUNTS_URL)
        if await proc.wait() != 0:
            raise CalendarError("Couldn't open System Settings.")

    async def call(self, command: str, args: dict | None = None, timeout: float = 20) -> dict:
        args = dict(args or {})
        if command == "create" and not args.get("calendar") and self.default_calendar():
            args["calendar"] = self.default_calendar()
        data = await self._call(command, args, timeout)
        if command == "calendars":
            chosen = self.default_calendar()
            if any(c["id"] == chosen and c["writable"] for c in data["calendars"]):
                data["default"] = chosen
        return data

    async def _call(self, command: str, args: dict, timeout: float) -> dict:
        await self.ensure_built()
        proc = await asyncio.create_subprocess_exec(
            str(HELPER), command,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(json.dumps(args).encode()), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            raise CalendarError("The calendar didn't answer in time.")
        try:
            data = json.loads(out.decode() or "{}")
        except json.JSONDecodeError:
            raise CalendarError((err or out).decode(errors="replace")[:300] or "The calendar helper failed.")
        if "error" in data:
            raise CalendarError(data["error"], data.get("access"))
        return data


# ---------- formatting ----------

def _parse(value: str) -> datetime | date:
    return date.fromisoformat(value) if len(value) == 10 else datetime.fromisoformat(value)


def _time(dt: datetime) -> str:
    return dt.strftime("%H:%M")


def _day(d: date) -> str:
    return d.strftime("%a %b ") + str(d.day)


def _when(e: dict) -> str:
    """'Fri Dec 19 15:00–16:00', 'Fri Dec 19 all day', or a multi-day range."""
    s, t = _parse(e["start"]), _parse(e["end"])
    if e.get("allDay"):
        return f"{_day(s)} all day" if s == t else f"{_day(s)} – {_day(t)} all day"
    if s.date() == t.date():
        return f"{_day(s)} {_time(s)}–{_time(t)}"
    return f"{_day(s)} {_time(s)} – {_day(t)} {_time(t)}"


def _resolve_day(text: str) -> date:
    """today | tomorrow | yesterday | a weekday (the next one, today included) | 2026-12-19."""
    t, today = text.strip().lower(), date.today()
    if t in ("", "today", "now"):
        return today
    if t == "tomorrow":
        return today + timedelta(days=1)
    if t == "yesterday":
        return today - timedelta(days=1)
    if t in WEEKDAYS:
        return today + timedelta(days=(WEEKDAYS.index(t) - today.weekday()) % 7)
    try:
        return date.fromisoformat(t[:10])
    except ValueError:
        raise CalendarError(f"{text!r} is not a day. Use today, tomorrow, a weekday or 2026-12-19.")


def _resolve_time(text: str) -> str:
    """Lets the model write 'tomorrow 15:00' or 'friday 9:30'; passes ISO text through."""
    text = (text or "").strip()
    if not text:
        return ""
    word, _, rest = text.partition(" ")
    if word.lower() in ("today", "tomorrow", "yesterday", *WEEKDAYS):
        day = _resolve_day(word).isoformat()
        rest = rest.strip()
        if rest and len(rest.split(":")[0]) == 1:
            rest = "0" + rest
        return f"{day}T{rest}" if rest else day
    return text


class CalendarTools:
    def __init__(self, store: CalendarStore):
        self.store = store
        self._handles: dict[str, tuple[str, str]] = {}   # "e3" -> (event id, occurrence)
        self._by_key: dict[tuple[str, str], str] = {}
        self._calendars: dict[str, str] = {}              # calendar id -> title

    def _handle(self, e: dict) -> str:
        key = (e["id"], e.get("occurrence", ""))
        if key not in self._by_key:
            h = f"e{len(self._handles) + 1}"
            self._handles[h], self._by_key[key] = key, h
        return self._by_key[key]

    def _target(self, handle: str) -> dict:
        key = self._handles.get(handle.strip())
        if not key:
            raise CalendarError(f"Unknown event id {handle!r}. Ids like e3 come from list_events; list again.")
        return {"id": key[0], "occurrence": key[1]}

    async def _calendar_names(self) -> dict[str, str]:
        if not self._calendars:
            data = await self.store.call("calendars")
            self._calendars = {c["id"]: c["title"] for c in data["calendars"]}
        return self._calendars

    async def _line(self, e: dict) -> str:
        cals = await self._calendar_names()
        title = " ".join((e.get("title") or "").split()) or "(no title)"
        parts = [f"{self._handle(e)} {_when(e)} {title}"]
        if e.get("location"):
            parts.append(", ".join(x.strip() for x in e["location"].splitlines() if x.strip()))
        parts.append(cals.get(e.get("calendar"), "?") + (" ↻" if e.get("recurring") else "") + ("" if e.get("editable", True) else " (read-only)"))
        line = " · ".join(parts)
        extra = []
        if e.get("attendees"):
            names = e["attendees"]
            extra.append("with " + ", ".join(names[:4]) + (f" +{len(names) - 4}" if len(names) > 4 else ""))
        if e.get("notes"):
            note = " ".join(e["notes"].split())
            extra.append(note[:NOTE_CHARS] + ("…" if len(note) > NOTE_CHARS else ""))
        return line + "".join(f"\n    {x}" for x in extra)

    async def _run(self, name: str, coro) -> dict:
        try:
            return create_report(tool_call=name, success=True, error=None, output=await coro)
        except (CalendarError, ValueError) as e:
            return create_report(tool_call=name, success=False, error=str(e), output=None)

    # ---------- tools ----------

    async def list_events(self, start: str = "today", days: int = 1, query: str = "") -> dict:
        """
        List calendar events with ids (e3) for update_event/delete_event.

        Args:
            start (str): today, tomorrow, a weekday or 2026-12-19.
            days (int): Number of days, max 31.
            query (str): Text filter.
        """
        async def go():
            first = _resolve_day(start)
            n = max(1, min(int(days or 1), MAX_DAYS))
            data = await self.store.call("events", {
                "from": first.isoformat(), "to": (first + timedelta(days=n)).isoformat(), "query": query.strip()})
            events = data["events"]
            span = _day(first) if n == 1 else f"{_day(first)} – {_day(first + timedelta(days=n - 1))}"
            head = f"{span} (now {_day(date.today())} {datetime.now():%H:%M})"
            if not events:
                return f"No events {('matching ' + repr(query) + ' ') if query.strip() else ''}on {span}. Now: {head.split('(now ')[1][:-1]}."
            lines = [await self._line(e) for e in events]
            return f"{len(events)} event(s), {head}:\n" + "\n".join(lines)
        return await self._run("list_events", go())

    async def save_event(self, title: str = "", start: str = "", end: str = "", location: str = "", notes: str = "", calendar: str = "", id: str = "") -> dict:
        """
        Add an event, or change one if id is given (empty fields stay). A date without a time makes it all-day.

        Args:
            title (str): Title.
            start (str): 2026-12-19T15:00 or "tomorrow 15:00".
            end (str): Default 1 hour later.
            location (str): Place.
            notes (str): Notes.
            calendar (str): Calendar name.
            id (str): Event id to change, like e3.
        """
        async def go():
            fields = {"title": title, "location": location, "notes": notes, "calendar": calendar}
            args = {k: v for k, v in fields.items() if v.strip()}
            for k, v in (("start", start), ("end", end)):
                if v.strip():
                    args[k] = _resolve_time(v)
            if not id.strip():
                if not title.strip() or "start" not in args:
                    raise CalendarError("A new event needs a title and a start.")
                e = (await self.store.call("create", args))["event"]
                return f"Added {await self._line(e)}\n{SYNC_NOTE}"
            if not args:
                raise CalendarError("Nothing to change: give at least one field.")
            e = (await self.store.call("update", {**self._target(id), **args}))["event"]
            key = (e["id"], e.get("occurrence", ""))
            self._handles[id.strip()] = key        # the occurrence moves with the new start
            self._by_key[key] = id.strip()
            return f"Updated {await self._line(e)}\n{SYNC_NOTE}"
        return await self._run("save_event", go())

    async def delete_event(self, id: str) -> dict:
        """
        Delete an event, only when the user asks.

        Args:
            id (str): Event id, like e3.
        """
        async def go():
            e = (await self.store.call("delete", self._target(id)))["deleted"]
            return f"Deleted {_when(e)} {e.get('title') or '(no title)'}.\n{SYNC_NOTE}"
        return await self._run("delete_event", go())
