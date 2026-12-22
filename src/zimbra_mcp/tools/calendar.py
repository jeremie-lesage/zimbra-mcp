"""MCP tools for Zimbra calendar management."""

from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mcp.server.fastmcp import FastMCP

from zimbra_mcp.client import ZimbraClient
from zimbra_mcp.errors import ZimbraNotFoundError, ZimbraOperationError
from zimbra_mcp.tools.folder_tree import _folder_target_id, _root_folders, _subfolders


def register_calendar_tools(mcp: FastMCP, client: ZimbraClient) -> None:
    """Register calendar management tools.

    Args:
        mcp: FastMCP instance
        client: Zimbra client
    """

    @mcp.tool()
    def list_calendars() -> dict[str, Any]:
        """List the calendars, shared ones and external subscriptions included.

        Returns:
            Calendars with their ID (usable as calendar_id in get_calendar_events and
            create_event), path, event count and whether events can be created in them
            (writable); shared ones carry "owner"
        """
        keys = ("id", "path", "total_count", "writable", "subscribed", "shared", "owner")
        calendars = [
            {key: calendar[key] for key in keys if key in calendar}
            for calendar in _list_calendars(client)
        ]
        return {"calendars": calendars, "total": len(calendars)}

    @mcp.tool()
    def get_calendar_events(
        start_date: str | None = None,
        end_date: str | None = None,
        days: int = 7,
        calendar_id: str | None = None,
    ) -> dict[str, Any]:
        """Retrieve calendar events over a period.

        Args:
            start_date: Start date in YYYY-MM-DD format (default: today)
            end_date: End date in YYYY-MM-DD format (optional)
            days: Number of days from start_date if end_date is not specified (default: 7)
            calendar_id: Calendar ID (obtained via list_calendars), or "all" for every calendar,
                shared ones included (default: your main calendar)

        Returns:
            List of events with their details, plus their calendar when calendar_id is given
        """
        if start_date:
            start_dt = datetime.strptime(start_date, "%Y-%m-%d")
        else:
            start_dt = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)

        if end_date:
            end_dt = datetime.strptime(end_date, "%Y-%m-%d")
            end_dt = end_dt.replace(hour=23, minute=59, second=59)
        else:
            end_dt = start_dt + timedelta(days=days)

        start_ms = int(start_dt.timestamp() * 1000)
        end_ms = int(end_dt.timestamp() * 1000)

        unavailable = []
        if calendar_id is None:
            events = _parse_events(client.search_calendar(start_ms, end_ms), client.config.user)
        else:
            calendars = _list_calendars(client)
            if calendar_id != "all":
                calendar = _find_calendar(calendars, calendar_id)
                if calendar is None:
                    return {"success": False, "error": f"Calendar not found: {calendar_id}"}
                calendars = [calendar]

            events = []
            for calendar in calendars:
                try:
                    result = client.search_calendar(start_ms, end_ms, folder_id=calendar["id"])
                except (ZimbraNotFoundError, ZimbraOperationError) as exc:
                    if calendar_id != "all":
                        raise
                    unavailable.append({"id": calendar["id"], "path": calendar["path"], "error": str(exc)})
                    continue
                for event in _parse_events(result, client.config.user, calendar.get("owner")):
                    events.append({**event, "calendar": calendar["path"], "calendar_id": calendar["id"]})

        events.sort(key=lambda e: e.get("start_ms", 0))

        response = {
            "events": events,
            "period": {
                "start": start_dt.strftime("%Y-%m-%d"),
                "end": end_dt.strftime("%Y-%m-%d"),
            },
            "count": len(events),
        }
        if unavailable:
            response["unavailable_calendars"] = unavailable
        return response

    @mcp.tool()
    def get_event_details(event_id: str) -> dict[str, Any]:
        """Retrieve full details of an event.

        Args:
            event_id: Event ID (obtained via get_calendar_events)

        Returns:
            Full event details including description and attendees
        """
        result = client.get_appointment(event_id)

        appt = result.get("appt", {})
        if isinstance(appt, list):
            appt = appt[0] if appt else {}

        inv = appt.get("inv", [{}])
        if isinstance(inv, list):
            inv = inv[0] if inv else {}

        comp = inv.get("comp", [{}])
        if isinstance(comp, list):
            comp = comp[0] if comp else {}

        attendees = []
        at_list = comp.get("at", [])
        if not isinstance(at_list, list):
            at_list = [at_list] if at_list else []
        for at in at_list:
            attendees.append({
                "email": at.get("a"),
                "name": at.get("d"),
                "role": at.get("role"),
                "status": at.get("ptst"),
            })

        start_info = comp.get("s", [{}])
        if isinstance(start_info, list):
            start_info = start_info[0] if start_info else {}

        end_info = comp.get("e", [{}])
        if isinstance(end_info, list):
            end_info = end_info[0] if end_info else {}

        owner = _event_owner(client, event_id)
        return {
            "id": appt.get("id"),
            "uid": comp.get("uid"),
            "name": comp.get("name", "(no title)"),
            "location": comp.get("loc", ""),
            "description": _text(comp.get("desc")),
            "start": start_info.get("d"),
            "end": end_info.get("d"),
            "timezone": start_info.get("tz"),
            "all_day": _is_true(comp.get("allDay")),
            "status": comp.get("status"),
            "class": comp.get("class", "PUB"),
            "organizer": _organizer(comp, client.config.user if owner is None else owner),
            "is_organizer": _is_organizer(comp, client.config.user, owner),
            "attendees": attendees,
            "recurrence": comp.get("recur"),
            "alarm": _extract_alarm(comp.get("alarm", [])),
        }

    @mcp.tool()
    def create_event(
        subject: str,
        start_datetime: str,
        end_datetime: str,
        location: str | None = None,
        description: str | None = None,
        attendees: list[str] | None = None,
        all_day: bool = False,
        private: bool = False,
        send_invitations: bool = False,
        recurrence: str | None = None,
        calendar_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a calendar event, optionally recurring.

        Args:
            subject: Event title
            start_datetime: Start date/time in "YYYY-MM-DD HH:MM" or "YYYY-MM-DD" format for all-day events
            end_datetime: End date/time in "YYYY-MM-DD HH:MM" or "YYYY-MM-DD" format for all-day events
            location: Event location (optional)
            description: Event description (optional)
            attendees: List of attendee emails, you being the organizer (optional)
            all_day: All-day event (default: False)
            private: Private event, its details hidden from people who share the calendar (default: False)
            send_invitations: Email the invitation to the attendees; requires ZIMBRA_ENABLE_SEND (default: False)
            recurrence: iCalendar RRULE making the event a series starting at start_datetime, e.g.
                "FREQ=WEEKLY;BYDAY=MO,TH", "FREQ=MONTHLY;BYDAY=1WE" (first Wednesday of each month),
                "FREQ=MONTHLY;BYDAY=-1FR;COUNT=6", "FREQ=YEARLY;UNTIL=20301231" (optional)
            calendar_id: ID of a writable calendar (obtained via list_calendars); attendees are
                not supported in a calendar shared by someone else (default: your main calendar)

        Returns:
            Information about the created event
        """
        if send_invitations and not client.config.enable_send:
            return {
                "success": False,
                "error": "Sending invitations is disabled (set ZIMBRA_ENABLE_SEND=true to enable it)",
            }

        recur = None
        if recurrence:
            try:
                recur = _parse_rrule(recurrence)
            except ValueError as exc:
                return {"success": False, "error": f"Invalid recurrence: {exc}"}

        calendar = None
        if calendar_id:
            calendar = _find_calendar(_list_calendars(client), calendar_id)
            if calendar is None:
                return {"success": False, "error": f"Calendar not found: {calendar_id}"}
            if not calendar["writable"]:
                return {"success": False, "error": f"Calendar is read-only: {calendar['path']}"}
            if attendees and calendar.get("shared"):
                return {"success": False, "error": "Attendees are not supported in a shared calendar"}

        start_dt = _parse_input_datetime(start_datetime, all_day)
        end_dt = _parse_input_datetime(end_datetime, all_day)

        start_ms = int(start_dt.timestamp() * 1000)
        end_ms = int(end_dt.timestamp() * 1000)

        result = client.create_appointment(
            subject=subject,
            start_time=start_ms,
            end_time=end_ms,
            location=location,
            description=description,
            attendees=attendees,
            all_day=all_day,
            private=private,
            send_invitations=send_invitations,
            recur=recur,
            folder_id=calendar["target_id"] if calendar else None,
        )

        invitations_sent = bool(attendees) and send_invitations
        response = {
            "success": True,
            "event_id": result.get("calItemId") or result.get("apptId"),
            "invite_id": result.get("invId"),
            "subject": subject,
            "start": start_datetime,
            "end": end_datetime,
            "location": location,
            "attendees": attendees,
            "all_day": all_day,
            "private": private,
        }
        if calendar:
            response["calendar"] = calendar["path"]
            response["calendar_id"] = calendar["id"]
        if recur:
            response["recurrence"] = recurrence
        if attendees:
            response["invitations_sent"] = invitations_sent
        if attendees and not invitations_sent:
            response["warning"] = "Attendees were recorded but not invited (send_invitations=True to email them)"
        return response

    @mcp.tool()
    def update_event(
        event_id: str,
        subject: str | None = None,
        start_datetime: str | None = None,
        end_datetime: str | None = None,
        location: str | None = None,
        description: str | None = None,
        private: bool | None = None,
    ) -> dict[str, Any]:
        """Modify an event you organize. Only the given fields change.

        A recurring event is modified as a whole series. Attendees are not notified.

        Args:
            event_id: Event ID (obtained via get_calendar_events)
            subject: New title (optional)
            start_datetime: New start in "YYYY-MM-DD HH:MM" or "YYYY-MM-DD" format for all-day events.
                Without end_datetime, the end moves to keep the duration (optional)
            end_datetime: New end, same format (optional)
            location: New location (optional)
            description: New description, replacing the current one (optional)
            private: True to make the event private, False to make it public (optional)

        Returns:
            The modified event
        """
        changes = (subject, start_datetime, end_datetime, location, description, private)
        if all(value is None for value in changes):
            return {"success": False, "error": "Nothing to update"}
        if _is_shared_event(event_id):
            return {"success": False, "error": _SHARED_EVENT_ERROR}

        appt = _first(client.get_appointment(event_id).get("appt"))
        inv = _series_invite(appt)
        if inv is None:
            return {"success": False, "error": f"Event {event_id} not found"}

        comp = _first(inv.get("comp"))
        if not _is_true(comp.get("isOrg")):
            return {"success": False, "error": "Only events you organize can be modified"}

        all_day = _is_true(comp.get("allDay"))
        old_start, old_end = _first(comp.get("s")), _first(comp.get("e"))
        zone = None
        if (start_datetime or end_datetime) and _has_utc_time(old_start, old_end):
            zone = _zone(client.get_timezone())
        try:
            start, end = _reschedule(old_start, old_end, start_datetime, end_datetime, all_day, zone)
        except ValueError as e:
            return {"success": False, "error": str(e)}

        new_comp = {key: comp[key] for key in _WRITABLE_COMP_KEYS if key in comp}
        new_comp["s"] = start
        new_comp["e"] = end
        if subject is not None:
            new_comp["name"] = subject
        if location is not None:
            new_comp["loc"] = location
        if private is not None:
            new_comp["class"] = "PRI" if private else "PUB"

        text, html = _text(comp.get("desc")), _text(comp.get("descHtml")) or None
        if description is not None:
            text, html = description, None

        new_inv: dict[str, Any] = {"comp": new_comp}
        if inv.get("tz"):
            new_inv["tz"] = inv["tz"]

        client.modify_appointment(f"{appt['id']}-{inv['id']}", new_inv, text, html)

        result = {
            "success": True,
            "event_id": appt["id"],
            "subject": new_comp.get("name", ""),
            "start": start["d"],
            "end": end["d"],
            "location": new_comp.get("loc", ""),
            "private": new_comp.get("class") == "PRI",
        }
        if comp.get("at"):
            result["warning"] = "Attendees were not notified of the change"
        return result

    @mcp.tool()
    def delete_event(event_id: str) -> dict[str, Any]:
        """Move an event to the Trash. A recurring event is deleted with all its occurrences.

        Neither the organizer nor the attendees are notified.

        Args:
            event_id: Event ID (obtained via get_calendar_events)

        Returns:
            Operation result
        """
        if _is_shared_event(event_id):
            return {"success": False, "error": _SHARED_EVENT_ERROR}

        client.trash_appointment(event_id)
        return {"success": True, "event_id": event_id, "moved_to": "Trash"}

    @mcp.tool()
    def get_free_busy(
        email: str,
        start_date: str | None = None,
        end_date: str | None = None,
        days: int = 7,
    ) -> dict[str, Any]:
        """Retrieve user availability.

        Args:
            email: User email address
            start_date: Start date in YYYY-MM-DD format (default: today)
            end_date: End date in YYYY-MM-DD format (optional)
            days: Number of days if end_date is not specified (default: 7)

        Returns:
            User's busy and free slots
        """
        if start_date:
            start_dt = datetime.strptime(start_date, "%Y-%m-%d")
        else:
            start_dt = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)

        if end_date:
            end_dt = datetime.strptime(end_date, "%Y-%m-%d")
            end_dt = end_dt.replace(hour=23, minute=59, second=59)
        else:
            end_dt = start_dt + timedelta(days=days)

        start_ms = int(start_dt.timestamp() * 1000)
        end_ms = int(end_dt.timestamp() * 1000)

        result = client.get_free_busy(email, start_ms, end_ms)

        users = result.get("usr", [])
        if not isinstance(users, list):
            users = [users] if users else []

        busy_slots = []
        free_slots = []

        for user in users:
            if user.get("id") == email:
                # Busy slots
                busy = user.get("b", [])
                if not isinstance(busy, list):
                    busy = [busy] if busy else []
                for slot in busy:
                    busy_slots.append({
                        "start": _ms_to_datetime(slot.get("s")),
                        "end": _ms_to_datetime(slot.get("e")),
                        "type": "busy",
                    })

                # Tentative slots
                tentative = user.get("t", [])
                if not isinstance(tentative, list):
                    tentative = [tentative] if tentative else []
                for slot in tentative:
                    busy_slots.append({
                        "start": _ms_to_datetime(slot.get("s")),
                        "end": _ms_to_datetime(slot.get("e")),
                        "type": "tentative",
                    })

                # Free slots
                free = user.get("f", [])
                if not isinstance(free, list):
                    free = [free] if free else []
                for slot in free:
                    free_slots.append({
                        "start": _ms_to_datetime(slot.get("s")),
                        "end": _ms_to_datetime(slot.get("e")),
                    })

        return {
            "email": email,
            "period": {
                "start": start_dt.strftime("%Y-%m-%d"),
                "end": end_dt.strftime("%Y-%m-%d"),
            },
            "busy_slots": sorted(busy_slots, key=lambda s: s.get("start", "")),
            "free_slots": sorted(free_slots, key=lambda s: s.get("start", "")),
        }


_WRITABLE_COMP_KEYS = (
    "name", "loc", "allDay", "alarm", "recur", "at", "or", "class",
    "status", "fb", "fba", "transp", "priority", "url",
)


_SHARED_EVENT_ERROR = "Events of a shared calendar cannot be modified or deleted"


def _list_calendars(client: ZimbraClient) -> list[dict[str, Any]]:
    """Return every calendar of the account, except those in the Trash."""
    calendars: list[dict[str, Any]] = []
    for root in _root_folders(client.get_folder("/", traverse_mountpoints=True)):
        for child in _subfolders(root):
            _collect_calendars(child, calendars)
    return calendars


def _collect_calendars(
    folder: dict[str, Any],
    calendars: list[dict[str, Any]],
    parent_path: str = "",
    owner: str | None = None,
    perm: str = "",
) -> None:
    """Append the calendars of a folder tree, shared ones included."""
    folder_id = str(folder.get("id"))
    if folder_id.rpartition(":")[2] == "3":
        return

    name = folder.get("name", "")
    path = f"{parent_path}/{name}" if parent_path else name
    if "owner" in folder or "zid" in folder:
        owner = folder.get("owner") or owner or ""
    perm = folder.get("perm", perm)

    if folder.get("view") == "appointment":
        subscribed = bool(folder.get("url"))
        calendar = {
            "id": folder_id,
            "target_id": _folder_target_id(folder),
            "path": path,
            "total_count": folder.get("n", 0),
            "writable": not subscribed and (owner is None or "i" in perm),
        }
        if subscribed:
            calendar["subscribed"] = True
        if owner is not None:
            calendar["shared"] = True
            calendar["owner"] = owner
        if calendar["target_id"] not in {known["target_id"] for known in calendars}:
            calendars.append(calendar)

    for child in _subfolders(folder):
        _collect_calendars(child, calendars, path, owner, perm)


def _find_calendar(calendars: list[dict[str, Any]], calendar_id: str) -> dict[str, Any] | None:
    """Find a calendar by its ID, or by its ID in the mailbox of its owner."""
    for calendar in calendars:
        if calendar_id in (calendar["id"], calendar["target_id"]):
            return calendar
    return None


def _is_shared_event(event_id: str) -> bool:
    """Tell whether an event ID ("<owner zimbraId>:<id>") belongs to another mailbox."""
    return ":" in event_id


def _event_owner(client: ZimbraClient, event_id: str) -> str | None:
    """Return the owner of the mailbox holding a shared event, None for the account's own events."""
    if not _is_shared_event(event_id):
        return None
    mailbox = event_id.partition(":")[0]
    for calendar in _list_calendars(client):
        if calendar["target_id"].startswith(f"{mailbox}:"):
            return calendar.get("owner", "")
    return ""


def _parse_events(result: dict[str, Any], user: str, owner: str | None = None) -> list[dict[str, Any]]:
    """Return one event per instance of the appointments found in a calendar."""
    appointments = result.get("appt", [])
    if not isinstance(appointments, list):
        appointments = [appointments] if appointments else []

    events = []
    for appt in appointments:
        instances = appt.get("inst", [])
        if not isinstance(instances, list):
            instances = [instances] if instances else []

        for inst in instances:
            events.append({
                "id": appt.get("id"),
                "uid": appt.get("uid"),
                "name": appt.get("name", "(no title)"),
                "location": appt.get("loc", ""),
                "start": _ms_to_datetime(inst.get("s")),
                "start_ms": inst.get("s"),
                "duration_minutes": (inst.get("dur") or appt.get("dur") or 0) // 60000,
                "all_day": _is_true(appt.get("allDay")),
                "is_recurring": _is_true(appt.get("recur")),
                "organizer": _organizer(appt, user if owner is None else owner)["email"],
                "is_organizer": _is_organizer(appt, user, owner),
                "status": appt.get("status"),
                "fragment": appt.get("fr", ""),
            })
    return events


def _is_organizer(element: dict[str, Any], user: str, owner: str | None) -> bool:
    """Tell whether the account organizes an event, "isOrg" being relative to the calendar's owner."""
    if owner is None:
        return _is_true(element.get("isOrg"))
    return (_organizer(element, owner)["email"] or "").lower() == user.lower()


def _first(value: Any) -> dict[str, Any]:
    """Return a Zimbra element given alone or as the first item of a list."""
    if isinstance(value, list):
        return value[0] if value else {}
    return value or {}


def _organizer(element: dict[str, Any], user: str) -> dict[str, str | None]:
    """Return the organizer of an event, the account itself when it organizes an event without one."""
    organizer = _first(element.get("or"))
    if organizer.get("a"):
        return {"email": organizer["a"], "name": organizer.get("d")}
    if _is_true(element.get("isOrg")):
        return {"email": user or None, "name": None}
    return {"email": None, "name": None}


def _series_invite(appt: dict[str, Any]) -> dict[str, Any] | None:
    """Return the invite of an event that is not an exception of a recurring series."""
    invites = appt.get("inv") or []
    if not isinstance(invites, list):
        invites = [invites]
    for inv in invites:
        if not _is_true(_first(inv.get("comp")).get("ex")):
            return inv
    return None


_RRULE_FREQ = {
    "SECONDLY": "SEC", "MINUTELY": "MIN", "HOURLY": "HOU", "DAILY": "DAI",
    "WEEKLY": "WEE", "MONTHLY": "MON", "YEARLY": "YEA",
}
_RRULE_DAYS = ("SU", "MO", "TU", "WE", "TH", "FR", "SA")
_RRULE_LISTS = {
    "BYSECOND": ("bysecond", "seclist"),
    "BYMINUTE": ("byminute", "minlist"),
    "BYHOUR": ("byhour", "hrlist"),
    "BYMONTHDAY": ("bymonthday", "modaylist"),
    "BYYEARDAY": ("byyearday", "yrdaylist"),
    "BYWEEKNO": ("byweekno", "wklist"),
    "BYMONTH": ("bymonth", "molist"),
    "BYSETPOS": ("bysetpos", "poslist"),
}


def _parse_rrule(value: str) -> dict[str, Any]:
    """Convert an iCalendar RRULE ("FREQ=MONTHLY;BYDAY=1WE") into a Zimbra "recur" element.

    Raises:
        ValueError: if the rule is malformed or uses an unsupported part
    """
    parts: dict[str, str] = {}
    for item in value.strip().removeprefix("RRULE:").split(";"):
        if not item:
            continue
        key, sep, val = item.partition("=")
        if not sep or not val:
            raise ValueError(f"Malformed recurrence part: {item!r}")
        parts[key.strip().upper()] = val.strip().upper()

    freq = _RRULE_FREQ.get(parts.pop("FREQ", ""))
    if freq is None:
        raise ValueError("Recurrence needs FREQ=DAILY, WEEKLY, MONTHLY or YEARLY")
    rule: dict[str, Any] = {"freq": freq}

    if "COUNT" in parts and "UNTIL" in parts:
        raise ValueError("Recurrence cannot have both COUNT and UNTIL")
    if "INTERVAL" in parts:
        rule["interval"] = {"ival": _positive_int(parts.pop("INTERVAL"), "INTERVAL")}
    if "COUNT" in parts:
        rule["count"] = {"num": _positive_int(parts.pop("COUNT"), "COUNT")}
    if "UNTIL" in parts:
        until = parts.pop("UNTIL")
        _parse_zimbra_date(until)
        rule["until"] = {"d": until}
    if "BYDAY" in parts:
        rule["byday"] = {"wkday": [_rrule_weekday(day) for day in parts.pop("BYDAY").split(",")]}
    if "WKST" in parts:
        rule["wkst"] = {"day": _rrule_weekday(parts.pop("WKST"))["day"]}
    for key, (element, attr) in _RRULE_LISTS.items():
        if key not in parts:
            continue
        numbers = parts.pop(key).split(",")
        for number in numbers:
            int(number)
        rule[element] = {attr: ",".join(numbers)}

    if parts:
        raise ValueError(f"Unsupported recurrence part: {', '.join(parts)}")
    return {"add": {"rule": rule}}


def _positive_int(value: str, name: str) -> int:
    number = int(value)
    if number < 1:
        raise ValueError(f"{name} must be a positive number")
    return number


def _rrule_weekday(value: str) -> dict[str, Any]:
    day = value[-2:]
    if day not in _RRULE_DAYS:
        raise ValueError(f"Invalid recurrence day: {value!r}")
    if len(value) == 2:
        return {"day": day}
    return {"day": day, "ordwk": int(value[:-2])}


def _parse_input_datetime(value: str, all_day: bool) -> datetime:
    """Parse a "YYYY-MM-DD HH:MM" (or "YYYY-MM-DDTHH:MM") date, or "YYYY-MM-DD" for all-day events."""
    if all_day:
        return datetime.strptime(value[:10], "%Y-%m-%d")
    try:
        return datetime.strptime(value, "%Y-%m-%d %H:%M")
    except ValueError:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M")


def _parse_zimbra_date(value: str) -> datetime:
    """Parse a Zimbra "YYYYMMDD'T'HHMMSS" or "YYYYMMDD" date, ignoring a UTC suffix."""
    value = value.rstrip("Z")
    if len(value) == 8:
        return datetime.strptime(value, "%Y%m%d")
    return datetime.strptime(value, "%Y%m%dT%H%M%S")


def _has_utc_time(*elements: dict[str, Any]) -> bool:
    """Tell whether one of the date elements is in UTC ("...Z")."""
    return any(str(element.get("d", "")).endswith("Z") for element in elements)


def _zone(name: str | None) -> ZoneInfo | None:
    """Return the time zone named by an IANA ID, or None when it is unknown."""
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        return None


def _wall_time(value: str, zone: ZoneInfo | None) -> datetime:
    """Parse a Zimbra date, converting a UTC one to the wall time of the given zone."""
    parsed = _parse_zimbra_date(value)
    if not value.endswith("Z") or zone is None:
        return parsed
    return parsed.replace(tzinfo=timezone.utc).astimezone(zone).replace(tzinfo=None)


def _reschedule(
    start: dict[str, Any],
    end: dict[str, Any],
    start_input: str | None,
    end_input: str | None,
    all_day: bool,
    zone: ZoneInfo | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return the new start and end elements, keeping the time zone and, without a new end, the duration.

    Raises:
        ValueError: A date cannot be parsed, or the event would end before it starts
    """
    end = end or start
    fmt = "%Y%m%d" if all_day else "%Y%m%dT%H%M%S"

    def element(original: dict[str, Any], when: datetime | None) -> dict[str, Any]:
        if when is None:
            return {key: original[key] for key in ("d", "tz") if key in original}
        new = {"d": when.strftime(fmt)}
        if "tz" in original:
            new["tz"] = original["tz"]
        return new

    if start_input is None and end_input is None:
        return element(start, None), element(end, None)

    old_start = _wall_time(start["d"], zone)
    old_end = _wall_time(end["d"], zone)
    new_start = _parse_input_datetime(start_input, all_day) if start_input else old_start
    if end_input:
        new_end = _parse_input_datetime(end_input, all_day)
    elif start_input:
        new_end = new_start + (old_end - old_start)
    else:
        new_end = old_end
    if new_end < new_start:
        raise ValueError("The event would end before it starts")
    return element(start, new_start if start_input else None), element(end, new_end)


def _text(value: Any) -> str:
    """Return the text of a Zimbra element given as a string, a dict or a list of dicts."""
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, dict):
        value = value.get("_content")
    return value or ""


def _is_true(value: Any) -> bool:
    """Read a Zimbra boolean attribute, returned as a bool or as "1"/"0"."""
    return value is True or value in ("1", "true", "TRUE")


def _ms_to_datetime(ms: int | None) -> str | None:
    """Convert a timestamp in milliseconds to ISO datetime."""
    if ms is None:
        return None
    return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")


_TRIGGER_UNIT_MINUTES = {"w": 7 * 24 * 60, "d": 24 * 60, "h": 60, "m": 1}


def _trigger_minutes(rel: dict[str, Any]) -> int:
    """Return the length of a relative alarm trigger in minutes, whatever its units."""
    seconds = abs(int(rel.get("s", 0)))
    return sum(abs(int(rel.get(unit, 0))) * size for unit, size in _TRIGGER_UNIT_MINUTES.items()) + seconds // 60


def _extract_alarm(alarms: list | dict) -> dict | None:
    """Extract alarm information."""
    if not alarms:
        return None
    if not isinstance(alarms, list):
        alarms = [alarms]
    if not alarms:
        return None

    alarm = alarms[0]
    rel = _first(_first(alarm.get("trigger")).get("rel"))

    return {
        "action": alarm.get("action"),
        "minutes_before": _trigger_minutes(rel) if rel else None,
    }
