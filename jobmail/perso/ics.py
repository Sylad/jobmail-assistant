"""Fichier .ics d'un rendez-vous (RFC 5545), heure locale Europe/Paris (critère 3).

Rien n'est écrit dans un agenda : le fichier est téléchargé et ouvert par l'utilisateur.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

PRODID = "-//jobmail-assistant//Tri perso//FR"
TZID = "Europe/Paris"

# Règles en vigueur depuis 1996 (passage à l'heure d'été le dernier dimanche de mars,
# retour le dernier dimanche d'octobre). RFC 5545 §3.6.5 : un TZID cité doit être décrit.
VTIMEZONE = [
    "BEGIN:VTIMEZONE",
    f"TZID:{TZID}",
    "X-LIC-LOCATION:Europe/Paris",
    "BEGIN:DAYLIGHT",
    "TZOFFSETFROM:+0100",
    "TZOFFSETTO:+0200",
    "TZNAME:CEST",
    "DTSTART:19700329T020000",
    "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU",
    "END:DAYLIGHT",
    "BEGIN:STANDARD",
    "TZOFFSETFROM:+0200",
    "TZOFFSETTO:+0100",
    "TZNAME:CET",
    "DTSTART:19701025T030000",
    "RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU",
    "END:STANDARD",
    "END:VTIMEZONE",
]

DEFAULT_DURATION = timedelta(hours=1)


def escape_text(value: str) -> str:
    """TEXT selon RFC 5545 §3.3.11."""
    return (
        value.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
        .replace("\r", "\\n")
    )


def fold(line: str) -> str:
    """Plie une ligne à 75 octets au plus (RFC 5545 §3.1), sans couper un caractère UTF-8."""
    out: list[str] = []
    current = ""
    size = 0
    limit = 75
    for ch in line:
        n = len(ch.encode("utf-8"))
        if size + n > limit:
            out.append(current)
            current = " "
            size = 1
            limit = 75
        current += ch
        size += n
    out.append(current)
    return "\r\n".join(out)


@dataclass(slots=True)
class IcsEvent:
    uid: str
    summary: str
    day: str  # AAAA-MM-JJ
    time: str = ""  # HH:MM, heure de Paris
    location: str = ""


def build_ics(event: IcsEvent, now: datetime | None = None) -> str:
    """Un VCALENDAR d'un seul VEVENT. Sans heure : événement sur la journée (VALUE=DATE)."""
    uid, summary, day, time, location = event.uid, event.summary, event.day, event.time, event.location
    start_day = date.fromisoformat(day)
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        f"PRODID:{PRODID}",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
    ]
    if time:
        hh, mm = (int(x) for x in time.split(":"))
        start = datetime(start_day.year, start_day.month, start_day.day, hh, mm)
        end = start + DEFAULT_DURATION
        lines += VTIMEZONE
        when = [
            f"DTSTART;TZID={TZID}:{start.strftime('%Y%m%dT%H%M%S')}",
            f"DTEND;TZID={TZID}:{end.strftime('%Y%m%dT%H%M%S')}",
        ]
    else:
        when = [
            f"DTSTART;VALUE=DATE:{start_day.strftime('%Y%m%d')}",
            f"DTEND;VALUE=DATE:{(start_day + timedelta(days=1)).strftime('%Y%m%d')}",
        ]
    lines += ["BEGIN:VEVENT", f"UID:{uid}", f"DTSTAMP:{stamp}", *when, f"SUMMARY:{escape_text(summary)}"]
    if location:
        lines.append(f"LOCATION:{escape_text(location)}")
    lines += ["END:VEVENT", "END:VCALENDAR"]
    return "\r\n".join(fold(line) for line in lines) + "\r\n"
