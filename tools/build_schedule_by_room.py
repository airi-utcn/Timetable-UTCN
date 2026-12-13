#!/usr/bin/env python3
"""Build a timetable grouped by room from captured events JSON.

Reads `playwright_captures/events.json` by default (or a provided source file),
filters by a date range (--from / --to or --days), extracts subject and room
using the rule: "subject is the first token, room is the token after the first space";
falls back to parsing the `location` field when necessary.

Outputs:
  - pretty-printed timetable grouped by room to stdout
  - saves JSON to `playwright_captures/schedule_by_room.json`
  - saves CSV to `playwright_captures/schedule_by_room.csv`

Usage examples:
  # next 7 days (default)
  python3 tools/build_schedule_by_room.py

  # explicit range
  python3 tools/build_schedule_by_room.py --from 2025-12-01 --to 2025-12-07

  # use a different source file
  python3 tools/build_schedule_by_room.py --source /path/to/events.json
"""

from __future__ import annotations

import argparse
import csv
import json
import io
try:
    from tools.storage import atomic_write_json, atomic_write_bytes, update_json, file_lock
except ImportError:
    from storage import atomic_write_json, atomic_write_bytes, update_json, file_lock
import os
from collections import defaultdict
from datetime import date, datetime, timedelta
import pathlib
import re
from dateutil import parser as dtparser
import sys

if __package__:
    from .event_parser import resolve_group
    from .subject_parser import get_parser, parse_title, get_mappings
    from .title_parser import calendar_title_fields, parse_calendar_title
    from .room_csv import room_from_sala_name
else:  # Running python tools/build_schedule_by_room.py directly
    from event_parser import resolve_group
    from subject_parser import get_parser, parse_title, get_mappings
    from title_parser import calendar_title_fields, parse_calendar_title
    from room_csv import room_from_sala_name

# Ensure stdout/stderr use UTF-8 where the platform default may be cp1252 (Windows).
try:
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')
except Exception:
    pass


def load_subject_mappings():
    """Încarcă mapping-urile salvate de extract_published_events.py."""
    mappings_file = pathlib.Path('playwright_captures/subject_mappings.json')
    if mappings_file.exists():
        try:
            with open(mappings_file, 'r', encoding='utf-8') as f:
                mappings = json.load(f)
            parser = get_parser()
            for abbrev, name in mappings.items():
                parser.add_mapping(abbrev, name)
            return mappings
        except Exception:
            pass
    return {}


def load_calendar_map() -> dict:
    """Load calendar_map.json: source hash -> {name, room, building, color}."""
    p = pathlib.Path('playwright_captures') / 'calendar_map.json'
    if p.exists():
        try:
            with open(p, 'r', encoding='utf-8') as f:
                return json.load(f) or {}
        except Exception as e:
            print(f'Warning: failed to read calendar_map.json: {e}')
    return {}


def resolve_room(source: str | None, location: str | None,
                 calendar_map: dict) -> tuple[str | None, str | None]:
    """Resolve (room, building) for an event.

    Priority (per spec — the room must come from the room calendar the event
    was fetched from, never from free text in the title):
      1. calendar_map[source].room (populated from the publisher CSV)
      2. room derived from calendar_map[source].name ("UTCN - Baritiu - Sala 40")
      3. room parsed from the event's location field
    """
    meta = calendar_map.get(source or '') or {}
    building = meta.get('building') or None

    room = (meta.get('room') or '').strip() or None
    if not room:
        room = room_from_sala_name(meta.get('name') or '')
    if not room and location:
        room = room_from_location(location)
    return room, building


def guess_subject_and_room(title: str, location: str | None):
    """Extract (subject, room, display_title, professor) from title text.

    Room from the title is a legacy fallback only — bare numbers in titles
    are usually groups/years, so only structured tokens (letters+digits,
    e.g. "BT5.03") are accepted here.
    """
    if not title and not location:
        return (None, None, None, None)

    # Folosește parserul inteligent
    parsed = parse_title(title)

    subject = parsed.subject_name or None
    display_title = parsed.display_title or title
    professor = parsed.professor

    room = None
    if location:
        room = room_from_location(location)

    return (subject, room, display_title, professor)


def normalize_room(tok: str) -> str | None:
    """Normalize room token from various formats.

    Examples:
      bt-503 -> BT5.03
      BT5.03 -> BT5.03
      26B -> 26B
      p03 -> P03
    """
    if not tok:
        return None
    t = tok.strip()
    # normalize separators and lowercase for pattern checks
    t = t.replace('/', ' ').replace(',', ' ').strip()
    tl = t.lower()
    # handle common prefixes like 'sala 103', 'room 103'
    m = re.match(r'(?i)^(?:sala|room|rm|s)\s*[:\-\.]?\s*(\d+[A-Za-z]?)(?:\.(\d+))?$', t)
    if m:
        base = m.group(1)
        frac = m.group(2)
        if frac:
            return base.upper() + '.' + frac
        return base.upper()
    # common prefix handling: bt-503 -> BT5.03
    m = re.match(r'(?i)bt[-_]?([0-9]{3})$', tl)
    if m:
        digits = m.group(1)
        return f'BT{int(digits[:-2])}.{digits[-2:]}'
    # p03 or p3 -> P03
    m = re.match(r'(?i)^p0?([0-9]+)$', tl)
    if m:
        return f'P{int(m.group(1)):02d}'
    # tokens like BT5.03 or BT5.3 or A12
    m = re.match(r'^[A-Za-z]+[0-9]+(\.[0-9]+)?$', t)
    if m:
        return t.upper()
    # bare numbers with optional letter
    m = re.match(r'^[0-9]+[A-Za-z]?$|^[A-Za-z]?[0-9]+$', t)
    if m:
        return t.upper()
    # try to extract numeric part from longer tokens, e.g., 'utcn_room_ac_bar_26b'
    m = re.search(r'([0-9]{1,3}[A-Za-z]?)(?:\.[0-9]{1,2})?$', t)
    if m:
        return m.group(1).upper()
    return None


def room_from_location(location: str) -> str | None:
    # take substring before @ and look for room-like tokens anywhere
    loc = location.split('@', 1)[0]
    # split on common separators
    segs = re.split(r'[,_\-\s]+', loc)
    # search segments for a normalized room
    for s in reversed(segs):
        if not s:
            continue
        nr = normalize_room(s)
        if nr:
            return nr
    # try searching the whole string for a room-like pattern
    m = re.search(r'([A-Za-z]{0,3}[0-9]{1,3}(?:\.[0-9]{1,2})?[A-Za-z]?)', loc)
    if m:
        nr = normalize_room(m.group(1))
        if nr:
            return nr
    # fallback: return trimmed loc
    return loc.strip() or None


def extract_professor(title: str, raw: dict | None):
    """Try to extract professor name from title or raw JSON.

    Returns a short string like 'A. Groza' or full name if available.
    """
    if not title and not raw:
        return None

    # Helper to test if a segment looks like a person name
    def looks_like_name(s: str) -> bool:
        s = s.strip()
        # Reject if more than 3 words (likely a subject name, not a person)
        word_count = len(s.split())
        if word_count > 3:
            return False
        # Reject common subject keywords
        lower = s.lower()
        subject_keywords = ['programming', 'systems', 'engineering', 'intelligence', 
                           'processing', 'structures', 'computer', 'software', 
                           'design', 'analysis', 'networks', 'databases', 'security',
                           'algorithms', 'operating', 'functional', 'artificial',
                           'graphics', 'parallel', 'distributed', 'machine', 'learning']
        for kw in subject_keywords:
            if kw in lower:
                return False
        # common forms: 'A. Groza', 'A Groza', 'Adrian Groza', 'A. D. Popescu'
        if re.match(r'^[A-Z]\.[A-Za-z\-]+$', s):
            return True
        if re.match(r'^[A-Z]\.[A-Z]\.[A-Za-z\-]+$', s):
            return True
        # Two words where first is a proper first name (not a subject keyword)
        if re.match(r'^[A-Z][a-z\-]+\s+[A-Z][a-z\-]+$', s) and word_count == 2:
            return True
        if re.match(r'^[A-Z]\.?\s?[A-Za-z\-]+$', s):
            return True
        return False

    # First, prefer explicit attendees/organizer from raw JSON (most reliable)
    try:
        if isinstance(raw, dict):
            # RequiredAttendees or Attendees lists
            for key in ('RequiredAttendees', 'Attendees', 'AttendeesList', 'RequiredAttendee', 'Attendee'):
                val = raw.get(key)
                if isinstance(val, list) and val:
                    for a in val:
                        if isinstance(a, dict):
                            name = a.get('Name') or a.get('DisplayName') or a.get('Email') or a.get('EmailAddress')
                            if name and looks_like_name(name):
                                return name
                        elif isinstance(a, str):
                            if looks_like_name(a):
                                return a
            # Organizer may be present
            org = raw.get('Organizer') or raw.get('OrganizerName') or raw.get('OrganizerEmail')
            if isinstance(org, dict):
                name = org.get('Name') or org.get('DisplayName')
                if name and looks_like_name(name):
                    return name
            if isinstance(org, str) and looks_like_name(org):
                return org
    except Exception:
        pass

    # Next, look for explicit 'prof' markers in title (Romanian forms: 'Prof.', 'prof', 'Profesor')
    try:
        m = re.search(r'(?i)(?:prof(?:esor)?\.?\s+([A-Z][A-Za-z\-]+(?:\s+[A-Z][A-Za-z\-]+)?))', title or '')
        if m:
            return m.group(1).strip()
    except Exception:
        pass

    # also try splitting on ' - ' and take middle/right segment heuristics
    # common pattern: "Subject - Prof - Room" or "Subject - Prof"
    segs = [s.strip() for s in title.split(' - ') if s.strip()]
    if len(segs) >= 2:
        # middle segment is often the professor (e.g. 'Economic law - R. Cordos - 40')
        if looks_like_name(segs[1]):
            return segs[1]
        # try last segment if middle is room-like but contains a name plus room
        if len(segs) >= 3 and looks_like_name(segs[-2]):
            return segs[-2]

    # catch patterns like '- R. Cordos -' anywhere
    m = re.search(r"-\s*([^\-\n]{2,60}?)\s*-", title or "")
    if m:
        cand = m.group(1).strip()
        if looks_like_name(cand):
            return cand

    # Inspect raw JSON fields common in Outlook items
    try:
        if isinstance(raw, dict):
            # Organizer may be a dict with Name
            org = raw.get('Organizer') or raw.get('OrganizerEmail') or None
            if isinstance(org, dict):
                name = org.get('Name') or org.get('DisplayName')
                if name and looks_like_name(name):
                    return name
            # RequiredAttendees or Attendees lists
            for key in ('RequiredAttendees', 'Attendees', 'AttendeesList'):
                val = raw.get(key)
                if isinstance(val, list):
                    for a in val:
                        if isinstance(a, dict):
                            name = a.get('Name') or a.get('DisplayName') or a.get('EmailAddress')
                            if name and looks_like_name(name):
                                return name
            # some raw representations store organizer as a string like 'R. Cordos'
            if isinstance(org, str) and looks_like_name(org):
                return org
            # other keys: 'OrganizerName', 'DisplayName'
            for k in ('OrganizerName', 'DisplayName'):
                v = raw.get(k)
                if isinstance(v, str) and looks_like_name(v):
                    return v
    except Exception:
        pass

    # final regex heuristics in the whole title (e.g., "A. Groza")
    m = re.search(r"([A-Z]\.[A-Z]?\.?\s?[A-Z][a-z\-]+)", title or "")
    if m:
        return m.group(1).strip()

    # if the title ends with two capitalized words, treat them as a person (e.g. '... - R. Slavescu' or '... Functional programming R. Slavescu')
    try:
        toks = [t for t in re.split(r"\s+", (title or '').strip()) if t]
        if len(toks) >= 2:
            cand = toks[-2] + ' ' + toks[-1]
            if looks_like_name(cand):
                return cand
        # also check last single token of form 'R.' + 'Surname' separated by double spaces or similar
        m2 = re.search(r"([A-Z]\.)\s*([A-Z][a-z\-]+)$", title or "")
        if m2:
            return (m2.group(1) + ' ' + m2.group(2)).strip()
    except Exception:
        pass

    # If nothing found, return None here and let callers default to ' - '
    return None


def load_events(path: str):
    with open(path, 'r', encoding='utf-8') as f:
        data = json.load(f)
    events = []
    for item in data:
        try:
            start = dtparser.parse(item.get('start')) if item.get('start') else None
        except Exception:
            start = None
        try:
            end = dtparser.parse(item.get('end')) if item.get('end') else None
        except Exception:
            end = None
        title = item.get('title') or item.get('Subject') or ''
        location = item.get('location') or (item.get('raw', {}) or {}).get('Location', {}) and (item.get('raw', {}) or {}).get('Location', {}).get('DisplayName')
        prof = extract_professor(title, item.get('raw'))
        events.append({
            'start': start, 
            'end': end, 
            'title': title, 
            'raw_title': item.get('raw_title'),
            'location': location, 
            'raw': item.get('raw'), 
            'organizer': item.get('organizer'),
            'year': item.get('year'),
            'group': item.get('group'),
            'year_inferred': item.get('year_inferred', False),
            'professor': prof,
            'source': item.get('source'),
            'color': item.get('color')
        })
    return events


def filter_by_date(events, from_d: date, to_d: date):
    out = []
    for ev in events:
        st = ev['start']
        if st is None:
            continue
        d = st.date()
        if d >= from_d and d <= to_d:
            out.append(ev)
    return out


def build_schedule(events, calendar_map=None):
    # group by room -> date -> list of events
    if calendar_map is None:
        calendar_map = load_calendar_map()
    schedule = defaultdict(lambda: defaultdict(list))
    parse_warning_count = 0
    for ev in events:
        title = ev.get('title') or ''
        location = ev.get('location')
        source = ev.get('source') if isinstance(ev, dict) else None

        # ── structured parse (canonical format) with legacy fallback ──
        calendar = calendar_map.get(source) or {}
        structured = parse_calendar_title(ev, calendar)
        fields = calendar_title_fields(structured)
        group_fields = {} if structured.reservation else resolve_group(
            structured.raw_title, calendar.get('name'), ev.get('year'), ev.get('group'),
            year_inferred=ev.get('year_inferred', False),
        )
        subj, room_legacy, legacy_display, legacy_professor = guess_subject_and_room(title, location)
        if structured.warnings:
            parse_warning_count += 1

        # ── room: from the source room-calendar, never from title numbers ──
        room, building = resolve_room(source, location, calendar_map)
        if not room:
            room = room_legacy or location or 'UNKNOWN'
        room = str(room).strip()

        st = ev.get('start')
        end = ev.get('end')
        day = st.date().isoformat()
        prof = fields.get('professor') or ev.get('professor') or legacy_professor
        schedule[room][day].append({
            'start': st,
            'end': end,
            'title': fields.get('display_title') or legacy_display or title,
            'raw_title': structured.raw_title,
            'subject': fields.get('subject') or subj,
            'activity_type': structured.activity_type or None,
            'year': group_fields.get('year') or None,
            'group': group_fields.get('group') or None,
            'year_inferred': group_fields.get('year_inferred', False),
            'location': location,
            'building': building,
            'professor': None if structured.reservation else prof or None,
            'reservation': structured.reservation,
            'organizer': structured.organizer,
            'source': source,
            'color': ev.get('color') if isinstance(ev, dict) else None,
            'parse_warnings': structured.warnings or None,
        })

    if parse_warning_count:
        print(f'Note: {parse_warning_count} events had title-parse warnings '
              f'(kept with warnings, not dropped)')

    # sort events in each day by start
    for room in schedule:
        for day in schedule[room]:
            schedule[room][day].sort(key=lambda x: x['start'] or datetime.min)

    return schedule


def save_outputs(schedule, out_dir: pathlib.Path):
    out_dir.mkdir(parents=True, exist_ok=True)
    jpath = out_dir / 'schedule_by_room.json'
    # convert datetimes to iso and apply optional room aliases
    aliases_path = pathlib.Path('config') / 'room_aliases.json'
    aliases = {}
    if aliases_path.exists():
        try:
            with open(aliases_path, 'r', encoding='utf-8') as af:
                aliases = json.load(af)
        except Exception:
            aliases = {}

    serial = {}
    for room, days in schedule.items():
        out_room = aliases.get(room, room)
        serial.setdefault(out_room, {})
        for day, evs in days.items():
            serial[out_room].setdefault(day, [])
            for e in evs:
                serial[out_room][day].append({
                    'start': e['start'].isoformat() if e['start'] else None,
                    'end': e['end'].isoformat() if e['end'] else None,
                    'title': e['title'],
                    'raw_title': e.get('raw_title'),
                    'subject': e['subject'],
                    'activity_type': e.get('activity_type'),
                    'year': e.get('year'),
                    'group': e.get('group'),
                    'year_inferred': e.get('year_inferred', False),
                    'location': e['location'],
                    'building': e.get('building'),
                    'professor': e.get('professor'),
                    'reservation': e.get('reservation', False),
                    'organizer': e.get('organizer') or '',
                    'source': e.get('source'),
                    'color': e.get('color'),
                    'parse_warnings': e.get('parse_warnings'),
                })
    # atomic write so readers never see a half-written schedule
    atomic_write_json(jpath, serial)

    # also CSV: room, date, start, end, subject, title, location
    cpath = out_dir / 'schedule_by_room.csv'
    buffer = io.StringIO(newline='')
    writer = csv.writer(buffer)
    writer.writerow(['room', 'date', 'start', 'end', 'subject', 'professor', 'title', 'location', 'organizer', 'activity_type'])
    def safe_cell(value):
        if isinstance(value, str) and value.lstrip().startswith(('=', '+', '-', '@')):
            return "'" + value
        return value
    for room, days in serial.items():
        for day, evs in days.items():
            for event in evs:
                writer.writerow([safe_cell(value) for value in [
                    room, day, event.get('start'), event.get('end'), event.get('subject'),
                    event.get('professor'), event.get('title'), event.get('location'), event.get('organizer'),
                    event.get('activity_type'),
                ]])
    atomic_write_bytes(cpath, buffer.getvalue().encode('utf-8'))

    return jpath, cpath


def pretty_print(schedule):
    # apply aliases for printing if available
    aliases_path = pathlib.Path('config') / 'room_aliases.json'
    aliases = {}
    if aliases_path.exists():
        try:
            with open(aliases_path, 'r', encoding='utf-8') as af:
                aliases = json.load(af)
        except Exception:
            aliases = {}

    for room in sorted(schedule.keys()):
        display = aliases.get(room, room)
        print('\nROOM:', display)
        for day in sorted(schedule[room].keys()):
            print('  ', day)
            for e in schedule[room][day]:
                s = e['start'].strftime('%H:%M') if e['start'] else ''
                eend = e['end'].strftime('%H:%M') if e['end'] else ''
                subj = e.get('subject') or ''
                prof = e.get('professor') or ''
                # show time, subject and optional professor
                if prof:
                    print(f'    {s:5}-{eend:5}  {subj}  - {prof}')
                else:
                    print(f'    {s:5}-{eend:5}  {subj}')


def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument('--source', default='playwright_captures/events.json', help='Path to extracted events JSON (or directory with events_*.json)')
    p.add_argument('--from', dest='from_date', help='Start date YYYY-MM-DD')
    p.add_argument('--to', dest='to_date', help='End date YYYY-MM-DD')
    p.add_argument('--days', type=int, default=7, help='If --from is given, default to --from + days-1 when --to not provided')
    return p.parse_args()


def load_all_events(source_path: str):
    """Per-calendar snapshots are authoritative; merged legacy output is fallback.

    Combining stale merged output with fresh feeds resurrected deleted bookings.
    Explicit files and source directories are also honored for maintenance jobs.
    """
    source = pathlib.Path(source_path)
    default = pathlib.Path('playwright_captures/events.json')
    if source.is_file() and source != default:
        return load_events(str(source))
    directory = source if source.is_dir() else source.parent
    event_files = sorted(p for p in directory.glob('events_*.json')
                         if not p.name.endswith('.tmp.json'))
    if not event_files:
        return load_events(str(source)) if source.is_file() else []
    events = []
    for path in event_files:
        try:
            events.extend(load_events(str(path)))
        except (OSError, ValueError, TypeError) as exc:
            print(f'Could not read {path.name}: {exc}')
    return events


def main():
    args = parse_args()
    src = args.source

    # Încarcă mapping-urile de subiecte salvate anterior
    loaded_mappings = load_subject_mappings()
    if loaded_mappings:
        print(f'Încărcat {len(loaded_mappings)} mapping-uri de subiecte')

    # Load events from all sources
    events = load_all_events(src)
    
    if not events:
        print('No events found in any source files')
        save_outputs({}, pathlib.Path('playwright_captures'))
        return 2
    
    print(f'Total events loaded: {len(events)}')
    
    # Învață din evenimentele curente (pentru titluri complete)
    from subject_parser import learn_from_events
    new_mappings = learn_from_events(events)
    if new_mappings:
        print(f'Învățat {len(new_mappings)} noi mapping-uri din evenimente')
    
    today = date.today()
    if args.from_date:
        from_d = dtparser.parse(args.from_date).date()
    else:
        from_d = today
    if args.to_date:
        to_d = dtparser.parse(args.to_date).date()
    else:
        to_d = from_d + timedelta(days=args.days - 1)

    events_f = filter_by_date(events, from_d, to_d)
    schedule = build_schedule(events_f)
    out_dir = pathlib.Path('playwright_captures')
    jpath, cpath = save_outputs(schedule, out_dir)
    print(f'Saved schedule JSON: {jpath} and CSV: {cpath}')
    pretty_print(schedule)


if __name__ == '__main__':
    with file_lock(pathlib.Path('playwright_captures') / '.schedule_publish.lock'):
        sys.exit(main())
