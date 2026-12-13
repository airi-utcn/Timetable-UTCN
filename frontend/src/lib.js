// Shared helpers for the UTCN Timetable frontend.
// Pure functions only — safe to import from any component or test.

const AIRI_BUILDING = 'UTCN AIRI'

export const CANONICAL_BUILDINGS = [
  'Rectorat', AIRI_BUILDING, 'HUB Cluj', 'BT Electro Cluj', 'Daicoviciu Cluj',
  'Baritiu Electro Cluj', 'Baritiu Constructii Cluj', 'Dorobantilor DECIDFR CLUJ',
  'OBSERVATOR CONSTRUCTII CLUJ', 'OBSERVATOR ELECTRO CLUJ', '21 DECEMBRIE INSTALATII CLUJ',
  'MUNCII CLUJ', 'CUNBM VICTORIEI', 'CUNBM BABES',
]

export const BUILDING_NAMES = {
  'CUNBM VICTORIEI': 'CUNBM VICTORIEI (Baia Mare)',
  'CUNBM BABES': 'CUNBM BABES (Baia Mare)',
  [AIRI_BUILDING]: 'AIRI',
}

export function buildingLabel(b) {
  const name = String(b ?? '').trim()
  if (/^(?:utcn\s+)?airi(?:\s*[-–—]\s*artificial intelligence research institute)?$/i.test(name)) {
    return BUILDING_NAMES[AIRI_BUILDING]
  }
  const label = BUILDING_NAMES[b]
  return typeof label === 'string' ? label : b
}

export function displayCalendarName(name) {
  if (!name) return ''
  const facultyMark = ['A', 'C'].join('')
  return String(name)
    .replace(new RegExp(`\\b${facultyMark}\\s+Bar\\b`, 'g'), 'Baritiu')
    .replace(new RegExp(`\\b${facultyMark}\\s+Daic\\b`, 'g'), 'Daicoviciu')
    .replace(new RegExp(`\\b${facultyMark}\\s+Dorobantilor\\b`, 'g'), 'Dorobantilor')
    .replace(new RegExp(`\\b${facultyMark}\\s+Observatorului\\b`, 'g'), 'Observatorului')
    .replace(new RegExp(`\\b${facultyMark}\\s+Observator\\b`, 'g'), 'Observator')
    .replace(new RegExp(`\\bUTCN\\s*-\\s*${facultyMark}\\b`, 'g'), 'UTCN')
    .replace(new RegExp(`\\b${facultyMark}\\s*-\\s*`, 'g'), 'UTCN - ')
    .replace(/\s{2,}/g, ' ')
    .trim()
}

export function inferBuildingFromLocation(loc) {
  if (!loc) return ''
  const l = loc.toLowerCase()

  // BT as standalone token or prefix: BT101, BT-101, B.T. 12 …
  if (/(^|[^a-z0-9])b[\W_]*t(?=[^a-z]|$)/.test(l)) return 'BT Electro Cluj'
  if (/\bac\s*bar\b/.test(l) || /acbar/.test(l) || /\bie\s*bar\b/.test(l) || /iebar/.test(l) || /\bett?ti\s*bar\b/.test(l) || /etti?bar/.test(l)) return 'Baritiu Electro Cluj'
  if (/\bconstruct/i.test(l) || (/\bcons\b/.test(l) && (/\bbar\b/.test(l) || /\bbaritiu\b/.test(l)))) return 'Baritiu Constructii Cluj'
  if (l.indexOf('baritiu') !== -1 && !l.match(/electro|construct/i) && !l.match(/bt|ac|cons/i)) return ''

  const mapping = [
    { keys: ['rectorat'], val: 'Rectorat' },
    { keys: ['hub cluj', 'hub'], val: 'HUB Cluj' },
    { keys: ['bt electro cluj', 'bt electro'], val: 'BT Electro Cluj' },
    { keys: ['daicoviciu cluj', 'daicoviciu', 'daic'], val: 'Daicoviciu Cluj' },
    { keys: ['baritiu electro cluj', 'baritiu electro'], val: 'Baritiu Electro Cluj' },
    { keys: ['baritiu constructii cluj', 'baritiu constructii'], val: 'Baritiu Constructii Cluj' },
    { keys: ['dorobantilor decidfr cluj', 'decidfr', 'doroban'], val: 'Dorobantilor DECIDFR CLUJ' },
    { keys: ['observator constructii cluj', 'observator constructii'], val: 'OBSERVATOR CONSTRUCTII CLUJ' },
    { keys: ['observator electro cluj', 'observator electro', 'observator'], val: 'OBSERVATOR ELECTRO CLUJ' },
    { keys: ['21 decembrie instalatii cluj', '21 decembrie', 'decembrie instalatii'], val: '21 DECEMBRIE INSTALATII CLUJ' },
    { keys: ['muncii cluj', 'muncii'], val: 'MUNCII CLUJ' },
    { keys: ['cunbm victoriei', 'victoriei'], val: 'CUNBM VICTORIEI' },
    { keys: ['cunbm babes', 'babes'], val: 'CUNBM BABES' },
    { keys: ['utcn airi', 'airi'], val: AIRI_BUILDING },
  ]
  for (const m of mapping) {
    for (const k of m.keys) {
      if (k && l.indexOf(k) !== -1) return m.val
    }
  }
  return ''
}

export function normalizeBuilding(raw, loc) {
  if (!raw && !loc) return ''
  const r = (raw || '').toString().trim()
  const rl = r.toLowerCase()
  const ll = (loc || '').toString().toLowerCase()

  if (rl === 'airi') return AIRI_BUILDING
  if (/(^|[^a-z0-9])b[\W_]*t(?=[^a-z]|$)/.test(ll)) return 'BT Electro Cluj'
  for (const c of CANONICAL_BUILDINGS) {
    if (r && rl.indexOf(c.toLowerCase()) !== -1) return c
  }
  if (rl.indexOf('baritiu') !== -1) {
    if (/\bac\b/.test(ll) || /\bie\b/.test(ll) || /\bett?ti\b/.test(ll) || ll.indexOf('electro') !== -1) return 'Baritiu Electro Cluj'
    if (ll.indexOf('construct') !== -1 || (ll.indexOf('cons') !== -1 && ll.indexOf('bar') !== -1)) return 'Baritiu Constructii Cluj'
    return 'Baritiu Electro Cluj'
  }
  const inferred = inferBuildingFromLocation(loc || '')
  if (CANONICAL_BUILDINGS.includes(inferred)) return inferred
  return ''
}

// ── Time / status helpers ────────────────────────────────────────────

export function formatHM(iso) {
  if (!iso || !Number.isFinite(+new Date(iso))) return '--:--'
  try {
    return new Date(iso).toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' })
  } catch (e) { return '--:--' }
}

export function localDateStr(d) {
  // YYYY-MM-DD in LOCAL time (toISOString would shift across midnight in UTC+2/3)
  const x = d instanceof Date ? d : new Date(d)
  const y = x.getFullYear()
  const m = String(x.getMonth() + 1).padStart(2, '0')
  const day = String(x.getDate()).padStart(2, '0')
  return `${y}-${m}-${day}`
}

/** Add calendar days without losing or skipping dates across DST changes. */
export function addLocalDays(value, days) {
  const result = new Date(value)
  result.setDate(result.getDate() + days)
  return result
}

/**
 * Event status relative to `now`:
 *  ongoing  – started, not ended
 *  next     – starts within 30 minutes
 *  upcoming – starts later today/future
 *  finished – already ended
 */
export function eventStatus(ev, now = new Date()) {
  if (!ev || !ev.start) return { key: 'upcoming', text: '' }
  try {
    const s = new Date(ev.start)
    const e = ev.end && Number.isFinite(+new Date(ev.end)) ? new Date(ev.end) : null
    if (!Number.isFinite(+s)) return { key: 'upcoming', text: 'Time unknown' }
    if (e && now >= e) return { key: 'finished', text: 'Finished' }
    if (now >= s) {
      if (e) {
        const left = Math.max(1, Math.round((e - now) / 60000))
        const txt = left >= 60 ? `${Math.floor(left / 60)}h ${left % 60}m left` : `${left} min left`
        return { key: 'ongoing', text: txt }
      }
      return { key: 'upcoming', text: 'End time unknown' }
    }
    const mins = Math.floor((s - now) / 60000)
    if (mins <= 30) return { key: 'next', text: mins <= 1 ? 'Starting now' : `in ${mins} min` }
    if (mins < 60) return { key: 'upcoming', text: `in ${mins} min` }
    const h = Math.floor(mins / 60)
    if (h < 24) return { key: 'upcoming', text: `in ${h}h ${mins % 60}m` }
    return { key: 'upcoming', text: '' }
  } catch (e) {
    return { key: 'upcoming', text: '' }
  }
}

/** Percentage [0..100] of an ongoing event's elapsed time, or null. */
export function progressPct(ev, now = new Date()) {
  if (!ev || !ev.start || !ev.end) return null
  try {
    const s = new Date(ev.start).getTime()
    const e = new Date(ev.end).getTime()
    const n = now.getTime()
    if (!(e > s) || n < s || n > e) return null
    return Math.round(((n - s) / (e - s)) * 100)
  } catch (err) { return null }
}

// ── Activity type ────────────────────────────────────────────────────

const TYPE_SYNONYMS = {
  exam: 'exam', examen: 'exam', colocviu: 'exam', midterm: 'exam',
  lecture: 'lecture', curs: 'lecture', course: 'lecture',
  laboratory: 'laboratory', lab: 'laboratory', laborator: 'laboratory', practice: 'laboratory',
  seminar: 'seminar',
  project: 'project', proiect: 'project',
  conference: 'conference', conferinta: 'conference',
  workshop: 'workshop',
}

export function activityType(ev) {
  if (!ev) return ''
  if (ev.activity_type && TYPE_SYNONYMS[ev.activity_type]) return TYPE_SYNONYMS[ev.activity_type]
  const t = ((ev.display_title || ev.title || '') + '').toLowerCase()
  const m = t.match(/\((exam|examen|colocviu|lecture|curs|course|laboratory|lab|laborator|seminar|project|proiect|practice|conference|conferinta|workshop)\)/)
  if (m) return TYPE_SYNONYMS[m[1]] || ''
  return ''
}

export const TYPE_LABELS = {
  exam: 'Exam', lecture: 'Lecture', laboratory: 'Laboratory',
  seminar: 'Seminar', project: 'Project',
  conference: 'Conference', workshop: 'Workshop',
}

export function typeChipClass(type) {
  return type && TYPE_LABELS[type] ? `chip chip-${type}` : 'chip chip-other'
}

export function eventAccent(ev, type) {
  if (type) return `var(--type-${type}, var(--type-other))`
  return ev.reservation ? 'var(--text-faint)' : ev.color || 'var(--accent)'
}

// ── Legacy text fallbacks (older data without structured fields) ─────

export function parseRoomFromLocation(loc) {
  if (!loc) return ''
  try {
    const sala = /Sala\s*([A-Za-z0-9\-\. ]+?)(?:\s*[;(]|$)/i.exec(loc)
    if (sala && sala[1]) return sala[1].trim()
    const nums = loc.match(/(\d+)/g)
    if (nums && nums.length) return nums[nums.length - 1]
  } catch (e) {}
  return ''
}

export function normalizeGroupCode(value) {
  return String(value || '').trim().toUpperCase().replace(/^(\d{4,6})[./-]([1-9])$/, '$1.$2')
}

export function groupCode(value) {
  return normalizeGroupCode(value).replace(/^(\d{4,6})\.[1-9]$/, '$1')
}

// Keep in sync with tools/title_parser.py. The final group number can have two digits.
export function groupYear(value) {
  return groupCode(value).match(/^(?:30[1-4]|314|2[0-4]|38)([1-4])[1-9][0-9]?$/)?.[1] || ''
}

export function matchesGroup(value, filter) {
  const query = normalizeGroupCode(filter)
  return !query || normalizeGroupCode(value) === query || groupCode(value) === query
}

export function parseGroupFromString(s) {
  if (!s) return ''
  try {
    const l = s.toString().toLowerCase()
      .replace(/\b(?:room|sala|sală)\s*[:#-]?\s*[a-z]*\d+[a-z]?\b/g, ' ')
      .replace(/\b(?:19|20)\d{2}\s*[-/]\s*(?:(?:19|20)\d{2}|\d{1,2}[-/]\d{1,2})\b/g, ' ')
    let year = null
    let grp = null
    const roman = { i: '1', ii: '2', iii: '3', iv: '4', v: '5', vi: '6' }
    let m = l.match(/\ban(?!i\b)(?:ul)?\s*[:-]?\s*([1-6]|i{1,3}|iv|vi?)\b/) ||
      l.match(/\byear\s*[:-]?\s*([1-6])\b/) || l.match(/\b([1-6])(?:st|nd|rd|th)?\s*year\b/)
    if (m) year = roman[m[1]] || m[1]
    m = l.match(/\b(?:grup[aăei]?|gr\.|group)(?=\d|[\s:-])\s*[:-]?\s*(\d{4,6}(?:[./-][1-9])?|[a-z]*\d[a-z0-9]*|[a-z]{1,3})\b(?![./-]\d)/) ||
      l.match(/\bseri[ae]\s*([a-z0-9]+)\b/)
    if (m) grp = m[1].toUpperCase()
    if (!grp) {
      m = l.match(/\b(?:year|an(?:ul)?\s*[1-6iv]+)\s*\/\s*(\d{4,6}(?:[./-][1-9])?)\b(?![./-]\d)/) ||
        l.match(/\b(\d{5,6}(?:[./-][1-9])?|\d{4}[./-][1-9])\b(?![./-]\d)/)
      if (m) grp = m[1]
    }
    year = year || groupYear(grp)
    if (year && grp) return `Year ${year} • ${grp}`
    if (year) return `Year ${year}`
    if (grp) return `Group ${grp}`
  } catch (e) {}
  return ''
}

export function groupDisplay(ev, calendars = {}) {
  if (ev.reservation) return ''
  const year = ev.year || groupYear(ev.group)
  if (year && ev.group) return `Year ${year} • ${ev.group}`
  if (ev.year) return `Year ${ev.year}`
  if (ev.group) return `Group ${ev.group}`
  if (ev.group_display) return ev.group_display
  const calName = (calendars[ev.source] && calendars[ev.source].name) || ev.calendar_name || ''
  return parseGroupFromString(ev.raw_title || ev.title) || parseGroupFromString(calName) || parseGroupFromString(ev.subject)
}

export function eventPerson(ev) {
  return (ev.reservation ? ev.organizer : ev.professor) || ''
}

export function roomDisplay(ev) {
  return ev.room || parseRoomFromLocation(ev.location) || '—'
}
