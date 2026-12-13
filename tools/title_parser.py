#!/usr/bin/env python3
"""Structured parser for academic event titles.

Canonical input format (with tolerated variations):

    Algoritmi (laborator) – anul II/30221 – R. Slavescu

Structure:
    subject name   – text before the parentheses
    activity type  – inside parentheses, normalized (RO + EN synonyms)
    study year     – e.g. "3rd year", "an 2", "anul III", "year 1"
    group          – optional, e.g. "/30221" or "grupa 30221"
    professor      – the remaining trailing name

The room is intentionally NOT parsed from the title: it must be resolved
from the Outlook room calendar the event came from (the `source` hash).

Guarantees:
    * parse_structured() NEVER raises — malformed input returns a result
      with warnings instead of being dropped
    * tolerates commas, extra spaces, missing group, RO/EN activity names
    * unknown activity names are preserved verbatim with a warning
"""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass, field
from typing import List, Optional

log = logging.getLogger("title_parser")

# Normalized activity types (canonical English keys)
ACTIVITY_TYPE_SYNONYMS = {
    # exam family
    'exam': 'exam', 'examen': 'exam', 'examination': 'exam',
    'colocviu': 'exam', 'colloquium': 'exam', 'partial': 'exam',
    'midterm': 'exam', 'restanta': 'exam', 'retake': 'exam',
    # lecture family
    'lecture': 'lecture', 'curs': 'lecture', 'course': 'lecture',
    # laboratory family
    'laboratory': 'laboratory', 'lab': 'laboratory', 'laborator': 'laboratory',
    'practice': 'laboratory', 'practica': 'laboratory',
    # seminar family
    'seminar': 'seminar', 'seminarii': 'seminar', 'sem': 'seminar',
    # project family
    'project': 'project', 'proiect': 'project',
    # other recognized kinds (kept as-is)
    'conference': 'conference', 'conferinta': 'conference',
    'workshop': 'workshop',
}

ROOM_RESERVED_TITLE = 'Room reserved'
_RESERVATION_RE = re.compile(
    r'(?:reserved|reserve room|reserved room|room reserv(?:ed|ation)|'
    r'rezervare sal[ăa]|sal[ăa] rezervat[ăa])(?:(?:\s*[:–—]\s*|\s+-\s+)(.+))?',
    re.IGNORECASE,
)

_ROMAN_YEARS = {'i': '1', 'ii': '2', 'iii': '3', 'iv': '4', 'v': '5', 'vi': '6'}

# trailing "[In-person]" / "[Online]" markers Outlook sometimes appends
_MODALITY_RE = re.compile(r'\[\s*([^\]]+?)\s*\]\s*$')

# "(type)" anywhere in the title — content checked against synonyms
_PAREN_RE = re.compile(r'\(\s*([^()]{1,40}?)\s*\)')

_ORDINAL_YEAR_RE = re.compile(
    r'\b([1-6])\s*(?:st|nd|rd|th)?\s*year\b', re.IGNORECASE)
_YEAR_N_RE = re.compile(r'\byear\s*[:\-]?\s*([1-6])\b', re.IGNORECASE)
_AN_RE = re.compile(r'\ban(?!i\b)(?:ul)?\s*[:\-]?\s*([1-6]|i{1,3}v?|vi?)\b', re.IGNORECASE)

_TITLE_SEPARATOR_RE = re.compile(r'\s*[–—]\s*|\s+-\s+')
# Allow short letter labels and numbered groups without treating the word
# after "group" in ordinary prose (e.g. "group project") as a code.
_GROUP_LABEL = r'(?:grup[aăei]?|gr\.|group)(?=\d|[\s:-])\s*[:\-]?\s*'
_SUBGROUP = r'(?:[./-][1-9])?'
_GROUP_VALUE = r'(\d{4,6}' + _SUBGROUP + r'|[a-z]*\d[a-z0-9]*|[a-z]{1,3})\b(?![./-]\d)'
_GROUP_RE = re.compile(r'\b' + _GROUP_LABEL + _GROUP_VALUE, re.I)
_YEAR_GROUP_RE = re.compile(
    r'\b(?:[1-6]\s*(?:st|nd|rd|th)?\s*year|an(?:ul)?\s*(?:[1-6]|i{1,3}v?|vi?))\s*/\s*'
    + '(?:' + _GROUP_LABEL + ')?' + _GROUP_VALUE, re.I)
_NON_GROUP_RE = re.compile(
    r'\b(?:room|sala|sală)\s*[:#-]?\s*[a-z]*\d+[a-z]?\b'
    r'|\b(?:19|20)\d{2}\s*[-/]\s*(?:(?:19|20)\d{2}|\d{1,2}[-/]\d{1,2})\b', re.I)
# CTI examples: 302 | 2 | 3 and 302 | 2 | 10. Other prefixes in the
# imported room calendars use a two-digit prefix (e.g. 23 | 4 | 11).
_GROUP_CODE = r'(?:30[1-4]|314|2[0-4]|38)([1-4])[1-9][0-9]?'
_BARE_GROUP_RE = re.compile(r'\b(' + _GROUP_CODE + _SUBGROUP + r')(?=\b|_)(?![./-]\d)')
_OTHER_NUMERIC_GROUP_RE = re.compile(r'\b(\d{5,6}' + _SUBGROUP + r')\b(?![./-]\d)')
_SUBGROUP_RE = re.compile(r'(\d{4,6})[./-]([1-9])')
_CALENDAR_YEAR_RE = re.compile(r'(?:19|20)\d{2}')


def normalize_group_code(group: str) -> str:
    code = str(group or '').strip().upper()
    subgroup = _SUBGROUP_RE.fullmatch(code)
    return f'{subgroup[1]}.{subgroup[2]}' if subgroup else code


def base_group_code(group: str) -> str:
    code = normalize_group_code(group)
    subgroup = _SUBGROUP_RE.fullmatch(code)
    return subgroup[1] if subgroup else code


def matches_group(group: str, query: str) -> bool:
    code = normalize_group_code(query)
    return code in (normalize_group_code(group), base_group_code(group))


def infer_group_year(group: str) -> str:
    """Only decode known formats. A subgroup suffix does not change the year."""
    match = re.fullmatch(_GROUP_CODE, base_group_code(group))
    return match.group(1) if match else ''


def extract_year_group(text: str) -> tuple[str, str]:
    """Read explicit metadata and recognizable group codes from a title or calendar."""
    text = _NON_GROUP_RE.sub(' ', text)
    activity = next((m for m in _PAREN_RE.finditer(text)
                     if m[1].strip().lower() in ACTIVITY_TYPE_SYNONYMS), None)
    if activity:
        details = _delimited_details(_MODALITY_RE.sub('', text[activity.end():]))
        if details:
            return details[:2]
    year = _ORDINAL_YEAR_RE.search(text) or _YEAR_N_RE.search(text) or _AN_RE.search(text)
    group = _YEAR_GROUP_RE.search(text) or _GROUP_RE.search(text)
    if not group:
        # A bare calendar year is ambiguous. A labelled group or a subgroup
        # suffix can identify the same four digits as a real group code.
        for candidate in _BARE_GROUP_RE.finditer(text):
            if not _CALENDAR_YEAR_RE.fullmatch(candidate[1]):
                group = candidate
                break
    if not group and activity:
        # Preserve numeric labels from other faculties following an activity.
        group = _OTHER_NUMERIC_GROUP_RE.search(text[activity.end():])
    return (_normalize_year(year[1]) if year else '', group[1] if group else '')

# professor name heuristics: "R. Slavescu", "A. D. Popescu", "Rodica Potolea"
_NAME_RES = [
    re.compile(r'^[A-ZĂÂÎȘȚ]\.\s*[A-ZĂÂÎȘȚ]\.\s*[A-ZĂÂÎȘȚ][\w\-ăâîșțĂÂÎȘȚ]+$'),
    re.compile(r'^[A-ZĂÂÎȘȚ]\.\s*[A-ZĂÂÎȘȚ][\w\-ăâîșțĂÂÎȘȚ]+$'),
    re.compile(r'^[A-ZĂÂÎȘȚ][\w\-ăâîșțéü]+\s+[A-ZĂÂÎȘȚ][\w\-ăâîșțéü]+(?:\s+[A-ZĂÂÎȘȚ][\w\-ăâîșțéü]+)?$'),
]

_NOT_NAME_WORDS = {
    'programming', 'systems', 'engineering', 'intelligence', 'processing',
    'structures', 'computer', 'software', 'design', 'analysis', 'networks',
    'databases', 'security', 'algorithms', 'operating', 'functional',
    'graphics', 'parallel', 'distributed', 'machine', 'learning',
    'laboratory', 'lecture', 'exam', 'seminar', 'project', 'year', 'sala',
    'room', 'online', 'person',
}


@dataclass
class ParsedTitle:
    """Structured result of parsing an event title (room comes from the
    source room calendar, never from here)."""
    raw_title: str = ''
    subject_name: str = ''
    activity_type: str = ''        # normalized: exam/lecture/laboratory/seminar/project/…
    study_year: str = ''           # canonical digit as string, e.g. "3"
    group: str = ''                # e.g. "30221"
    professor_name: str = ''
    modality: str = ''             # e.g. "In-person", "Online" (from [..] suffix)
    warnings: List[str] = field(default_factory=list)
    matched: bool = False          # True when the canonical pattern matched
    reservation: bool = False
    organizer: str = ''

    @property
    def parse_confidence(self) -> float:
        if not self.raw_title.strip():
            return 0.0
        score = 0.3
        if self.matched:
            score += 0.3
        if self.activity_type:
            score += 0.15
        if self.professor_name:
            score += 0.15
        if self.study_year:
            score += 0.1
        return min(score, 1.0)

    def to_dict(self) -> dict:
        return {
            'rawTitle': self.raw_title,
            'subjectName': self.subject_name,
            'activityType': self.activity_type,
            'studyYear': self.study_year,
            'group': self.group,
            'professorName': self.professor_name,
            'modality': self.modality,
            'parseWarnings': list(self.warnings),
            'parseConfidence': round(self.parse_confidence, 2),
        }


def _looks_like_person(s: str) -> bool:
    s = (s or '').strip()
    if not s or len(s.split()) > 4:
        return False
    low = s.lower()
    for w in _NOT_NAME_WORDS:
        if w in low:
            return False
    return any(rx.match(s) for rx in _NAME_RES)


def _normalize_year(token: str) -> str:
    t = (token or '').strip().lower()
    if t.isdigit():
        return t
    return _ROMAN_YEARS.get(t, '')


def _clean_subject(s: str) -> str:
    s = re.sub(r'\s+', ' ', s or '').strip(' ,;-–—/')
    return s


def _delimited_details(rest: str) -> tuple[str, str, str] | None:
    leading_separator = re.match(r'^\s*(?:[–—]\s*|-\s+)', rest)
    if not leading_separator:
        return None
    parts = _TITLE_SEPARATOR_RE.split(rest[leading_separator.end():], maxsplit=1)
    if len(parts) != 2 or not parts[1].strip():
        return None
    year_text, slash, group = parts[0].partition('/')
    year_text = year_text.strip()
    year_match = _AN_RE.fullmatch(year_text) or _ORDINAL_YEAR_RE.fullmatch(year_text) or _YEAR_N_RE.fullmatch(year_text)
    year = _normalize_year(year_match[1] if year_match else year_text)
    if year not in _ROMAN_YEARS.values():
        # A group alone can occupy the middle field. Only infer its year
        # after checking the event's published metadata.
        code = parts[0].strip()
        if _CALENDAR_YEAR_RE.fullmatch(code) or not infer_group_year(code):
            return None
        return '', code, parts[1].strip()
    elif not slash:
        return year, '', parts[1].strip()
    code = re.fullmatch(r'(?:' + _GROUP_LABEL + r')?' + _GROUP_VALUE, group.strip(), re.I)
    return (year, code[1], parts[1].strip()) if code else None


def parse_structured(title: str) -> ParsedTitle:
    """Parse an event title into structured fields. Never raises."""
    title = title if isinstance(title, str) else ''
    try:
        return _parse(title)
    except Exception as e:  # absolute last-resort guard
        log.warning("title parse crashed for %r: %s", title, e)
        return ParsedTitle(
            raw_title=title or '',
            subject_name=_clean_subject(title or ''),
            warnings=[f'parser error: {e}'],
        )


def _parse(title: str) -> ParsedTitle:
    result = ParsedTitle(raw_title=title or '')
    if not title or not title.strip():
        result.warnings.append('empty title')
        return result

    text = re.sub(r'\s+', ' ', str(title)).strip()

    # 1) modality suffix "[In-person]" / "[Online]"
    m = _MODALITY_RE.search(text)
    if m:
        result.modality = m.group(1).strip()
        text = text[:m.start()].strip()

    # 2) find "(activity type)" — first parenthetical whose content is a
    #    known synonym; everything before it is the subject name
    type_match = None
    for pm in _PAREN_RE.finditer(text):
        key = pm.group(1).strip().lower()
        if key in ACTIVITY_TYPE_SYNONYMS:
            type_match = pm
            result.activity_type = ACTIVITY_TYPE_SYNONYMS[key]
            break

    if type_match:
        result.matched = True
        result.subject_name = _clean_subject(text[:type_match.start()])
        rest = text[type_match.end():]
    else:
        # No recognizable "(type)" — check for an unknown parenthetical
        pm = _PAREN_RE.search(text)
        if pm:
            result.warnings.append(
                f'unknown activity type "({pm.group(1)})" — kept verbatim')
            result.activity_type = ''
            result.subject_name = _clean_subject(text[:pm.start()])
            rest = text[pm.end():]
        else:
            result.warnings.append('no activity type found in title')
            result.subject_name = _clean_subject(
                re.split(r'\s+-\s+', text, maxsplit=1)[0])
            rest = text[len(result.subject_name):] if text.startswith(result.subject_name) else text

    if not result.subject_name:
        result.warnings.append('empty subject name')

    details = _delimited_details(rest) if result.matched else None
    if details:
        result.study_year, result.group, result.professor_name = details
        result.study_year = result.study_year or infer_group_year(result.group)
        return result

    rest = (rest or '').strip(' ,;-–—')

    # 3–4) Group codes can also occur before the activity or in a plain title.
    year, result.group = extract_year_group(text)
    result.study_year = year or infer_group_year(result.group)

    # 5) professor: clean year/group tokens out of the trailing text
    clean = rest
    clean = _YEAR_GROUP_RE.sub(' ', clean)
    clean = _ORDINAL_YEAR_RE.sub(' ', clean)
    clean = _YEAR_N_RE.sub(' ', clean)
    clean = _AN_RE.sub(' ', clean)
    clean = _GROUP_RE.sub(' ', clean)
    if result.group:
        clean = re.sub(r'\b' + re.escape(result.group) + r'\b', ' ', clean, flags=re.I)
    clean = re.sub(r'[,/]+', ' ', clean)
    clean = re.sub(r'\s*[-–—]\s*', ' ', clean)
    clean = re.sub(r'\s+', ' ', clean).strip()

    if clean:
        if _looks_like_person(clean):
            result.professor_name = clean
        else:
            # try trailing token pairs (e.g. "… R. Slavescu")
            toks = clean.split()
            found = ''
            for i in range(len(toks) - 1, 0, -1):
                cand = toks[i - 1] + ' ' + toks[i]
                if _looks_like_person(cand):
                    found = cand
                    break
            if not found:
                for tok in reversed(toks):
                    if _looks_like_person(tok):
                        found = tok
                        break
            if found:
                result.professor_name = found
                leftover = clean.replace(found, '').strip()
                if leftover:
                    result.warnings.append(f'unparsed text: "{leftover}"')
            else:
                result.warnings.append(
                    f'could not identify professor in: "{clean}"')

    if result.warnings:
        log.info("title parse warnings for %r: %s", title, '; '.join(result.warnings))

    return result


def display_title(parsed: ParsedTitle) -> str:
    """Show the subject as the title and leave the activity type to its label."""
    return (parsed.subject_name or parsed.raw_title).strip()


def _organizer_name(event: dict) -> str:
    raw = event.get('raw') or {}
    if not isinstance(raw, dict):
        raw = {}
    if raw.get('IsPrivate') or str(raw.get('Sensitivity', '')).lower() in {'private', 'confidential'}:
        return ''
    name = event.get('organizer') or raw.get('OrganizerName') or raw.get('Organizer')
    if isinstance(name, dict):
        mailbox = name.get('Mailbox') or name
        name = (mailbox.get('Name') or mailbox.get('DisplayName')) if isinstance(mailbox, dict) else ''
    return ' '.join(name.split()) if isinstance(name, str) and '@' not in name else ''


def _name_key(name: str) -> list[str]:
    return sorted(re.findall(r'[^\W\d_]+', unicodedata.normalize('NFC', str(name)).casefold()))


def parse_calendar_title(event: dict, calendar: dict | None = None) -> ParsedTitle:
    """Classify an imported title using its room calendar and organizer metadata."""
    parsed = parse_structured(event.get('raw_title') or event.get('title') or '')
    if parsed.matched:
        return parsed

    title = ' '.join(parsed.raw_title.split())
    reservation = _RESERVATION_RE.fullmatch(title)
    calendar = calendar or {}
    organizer = _organizer_name(event)
    organizer_key = _name_key(organizer)
    if organizer_key in (_name_key(calendar.get('name') or ''), _name_key(calendar.get('room') or '')):
        organizer = ''  # A Teams panel can book from the room account itself.
    organizer_only = bool(calendar.get('room') and organizer and _name_key(title) == organizer_key)
    if reservation or organizer_only or event.get('reservation'):
        person = reservation[1] if reservation else ''
        parsed = ParsedTitle(raw_title=parsed.raw_title, subject_name=ROOM_RESERVED_TITLE,
                             reservation=True, organizer=person or organizer)
    return parsed


def calendar_title_fields(parsed: ParsedTitle) -> dict:
    """Return the fields shared by the timetable and live boards for recognized titles."""
    if not (parsed.matched or parsed.reservation):
        return {}
    return {
        'display_title': display_title(parsed),
        'subject': parsed.subject_name,
        'activity_type': parsed.activity_type,
        'year': parsed.study_year,
        'group': parsed.group,
        'professor': parsed.professor_name,
        'reservation': parsed.reservation,
        'organizer': parsed.organizer,
    }


if __name__ == '__main__':
    samples = [
        "Functional Programming (exam) 3rd year R. Slavescu",
        "Artificial Intelligence (lecture) 3rd year, A. Groza",
        "Algorithms (laboratory) 2nd year/30221 R. Potolea",
        "Baze de date (laborator) anul II grupa 30221 M. Dinsoreanu",
        "Proiect diploma (proiect) an 4 I. Salomie",
        "Some Random Meeting",
        "",
        "   (exam)   ",
    ]
    for s in samples:
        p = parse_structured(s)
        print(f"{s!r}\n  -> {p.to_dict()}\n")
