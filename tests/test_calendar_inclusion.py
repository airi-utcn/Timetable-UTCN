"""Room-40 / all-calendar inclusion tests.

Verifies the publisher CSV is read completely (no rooms silently dropped:
numeric names, casing, whitespace) and that room 40 specifically survives
every transformation that previously lost it.
"""

import csv
from io import BytesIO, StringIO
import pathlib
import sys
from unittest.mock import Mock

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'tools'))
sys.path.insert(0, str(ROOT))

from room_csv import room_from_sala_name  # noqa: E402

CSV_PATH = ROOT / 'config' / 'Rooms_PUBLISHER_HTML-ICS(in).csv'


def _read_rows():
    with open(CSV_PATH, 'r', encoding='utf-8') as f:
        rdr = csv.reader(f)
        next(rdr)  # header
        return [r for r in rdr if len(r) >= 6]


def test_csv_exists_and_nonempty():
    assert CSV_PATH.exists()
    assert len(_read_rows()) > 100


def test_every_row_has_a_url():
    for row in _read_rows():
        ics = (row[5] or '').strip()
        html = (row[4] or '').strip()
        assert ics or html, f'row without URL: {row[0]}'


def test_room_40_in_csv():
    rows = _read_rows()
    target = [r for r in rows if room_from_sala_name(r[0]) == '40']
    assert target, 'room 40 missing from publisher CSV'
    ics = target[0][5].strip()
    assert ics.endswith('calendar.ics')


def test_numeric_rooms_preserved():
    rows = _read_rows()
    numeric = [room_from_sala_name(r[0]) for r in rows
               if room_from_sala_name(r[0]) and room_from_sala_name(r[0]).isdigit()]
    assert len(numeric) > 10  # plenty of purely numeric rooms must survive


def test_app_reader_includes_room_40():
    """app.read_rooms_publisher_csv must include every CSV row (195) incl. 40."""
    import app as app_module
    entries = app_module.read_rooms_publisher_csv()
    assert len(entries) == len(_read_rows())
    names = [e[1] for e in entries]
    assert any(n.strip().endswith(' 40') for n in names), \
        'room 40 missing from read_rooms_publisher_csv output'


def test_no_duplicate_urls_in_csv():
    rows = _read_rows()
    urls = [(r[5] or r[4]).strip() for r in rows]
    assert len(urls) == len(set(urls)), 'duplicate calendar URLs in CSV'


@pytest.fixture
def inventory_admin(tmp_path, monkeypatch):
    import app
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(app, '__file__', str(tmp_path / 'app.py'))
    monkeypatch.setattr(app, '_launch_full_extraction', Mock())
    with app.app.test_client() as client:
        with client.session_transaction() as session:
            session.update(admin_authenticated=True, admin_authenticated_at=app.time.time(), _admin_csrf='test-token')
        yield client


def _inventory_csv(names_by_url):
    content = StringIO()
    writer = csv.writer(content)
    writer.writerow(['Nume_Sala', 'Email_Sala', 'Cladire', 'Optiune_Delegat', 'PublishedCalendarUrl', 'PublishedICalUrl'])
    writer.writerows((name, 'room@example.org', 'Building', 'TRUE', '', url) for url, name in names_by_url.items())
    return content.getvalue().encode()


def _upload_inventory(client, names_by_url):
    return client.post('/admin/upload_rooms_publisher', headers={'X-CSRF-Token': 'test-token'},
                       data={'file': (BytesIO(_inventory_csv(names_by_url)), 'rooms.csv')})


def test_inventory_replacement_preserves_admin_calendars_and_snapshots(inventory_admin, monkeypatch):
    import app
    from tools.import_status import source_key
    from tools.storage import atomic_write_json

    url_base = 'https://outlook.office365.com/owa/calendar/'
    removed, promoted, manual, new = (f'{url_base}{name}/calendar.ics'
                                     for name in ('removed', 'promoted', 'manual', 'new'))
    assert _upload_inventory(inventory_admin, {removed: 'Room 30', promoted: 'Room 40'}).status_code == 202
    # Keep imports controlled while exercising the same Add route as the Admin UI.
    monkeypatch.setattr(app, 'extractor_state', {'running': True})
    for url, name in ((promoted, 'Renamed calendar'), (manual, 'Manual calendar')):
        result = inventory_admin.post('/admin/set_calendar_url',
                                      headers={'X-CSRF-Token': 'test-token', 'Accept': 'application/json'},
                                      data={'calendar_url': url, 'calendar_name': name, 'calendar_color': '#2255aa'})
        assert result.status_code == 200 and result.json['calendar_id']
    with app.get_db_connection() as conn:
        conn.execute('UPDATE calendars SET enabled = 0 WHERE url = ?', (promoted,))

    captures = pathlib.Path('playwright_captures')
    calendars = {cal['url']: cal for cal in app.list_calendar_urls()}
    airi = next(url for url, cal in calendars.items() if cal['name'] == 'Atrium AIRi@UTCN')
    metadata = {source_key(url): {'name': cal['name'], 'color': cal['color']}
                for url, cal in calendars.items()}
    atomic_write_json(captures / 'calendar_map.json', metadata)
    for url in calendars:
        key = source_key(url)
        atomic_write_json(captures / f'events_{key}.json', [{'source': key, 'title': 'Existing booking'}])

    assert _upload_inventory(inventory_admin, {promoted: 'CSV name', new: 'Room 42'}).status_code == 202
    remaining = {cal['url']: cal for cal in app.list_calendar_urls()}
    assert set(remaining) == {promoted, manual, airi, new}
    for url in (promoted, manual, airi):
        assert remaining[url] == calendars[url]
        assert (captures / f'events_{source_key(url)}.json').is_file()
    assert not (captures / f'events_{source_key(removed)}.json').exists()
    current_metadata = app._read_json_cached(captures / 'calendar_map.json')
    assert source_key(removed) not in current_metadata
    assert current_metadata[source_key(promoted)] == metadata[source_key(promoted)]


def test_existing_inventory_migration_and_airi_deletion(inventory_admin, tmp_path, monkeypatch):
    import app
    from tools.import_status import source_key
    from tools.storage import atomic_write_json

    room_url = 'https://outlook.office365.com/room/calendar.ics'
    legacy_manual_url = 'https://outlook.office365.com/legacy/calendar.ics'
    saved_csv = tmp_path / 'config' / CSV_PATH.name
    saved_csv.parent.mkdir()
    saved_csv.write_bytes(_inventory_csv({room_url: 'Old room'}))
    with app.get_db_connection() as conn:
        conn.execute('''CREATE TABLE calendars (id INTEGER PRIMARY KEY, url TEXT UNIQUE, name TEXT,
                        enabled INTEGER DEFAULT 1, created_at TEXT, last_fetched TEXT)''')
        conn.executemany('INSERT INTO calendars (url, name) VALUES (?, ?)',
                         [(room_url, 'Old room'), (legacy_manual_url, 'Legacy manual calendar')])

    app.init_db()
    airi = next(cal for cal in app.list_calendar_urls() if cal['name'] == 'Atrium AIRi@UTCN')
    assert inventory_admin.get('/calendars.json').json[source_key(airi['url'])]['enabled'] == 1
    assert _upload_inventory(inventory_admin, {room_url + '?new=1': 'New room'}).status_code == 202
    assert room_url not in {cal['url'] for cal in app.list_calendar_urls()}
    assert legacy_manual_url in {cal['url'] for cal in app.list_calendar_urls()}

    captures = pathlib.Path('playwright_captures')
    legacy_events = captures / 'events.json'
    manual_event = {'title': 'Legacy event without a calendar'}
    atomic_write_json(legacy_events, [manual_event, {'source': source_key(airi['url'])}])
    monkeypatch.setattr(app, 'ensure_schedule', Mock())
    assert inventory_admin.post('/admin/delete_calendar', data={'id': airi['id']},
                                headers={'X-CSRF-Token': 'test-token'}).status_code == 200
    assert app._read_json_cached(legacy_events) == [manual_event]
    monkeypatch.setattr(app, '_db_initialized', None)
    assert source_key(airi['url']) not in inventory_admin.get('/calendars.json').json
