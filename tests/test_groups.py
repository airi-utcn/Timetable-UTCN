import pytest

import app
from tools.event_parser import parse_group_from_string
from tools.storage import atomic_write_json
from tools.title_parser import infer_group_year, parse_structured


@pytest.mark.parametrize('title, group, year', [
    ('30223', '30223', '2'),
    ('Algorithms (lab) 302210 R. Pop', '302210', '2'),
    ('AI (laboratory) 30432.1', '30432.1', '3'),
    ('Grupă 30241-2', '30241-2', '4'),
    ('Gr. 30311/2', '30311/2', '1'),
    ('DASF - Lab 2031/1', '2031/1', '3'),
    ('Group 23411', '23411', '4'),
    ('Programare (laborator) anul III grupa 30229', '30229', '3'),
    ('Algorithms (laboratory) 1st year/30223', '30223', '1'),
    ('Group 99999', '99999', ''),
    ('Room 479', '', ''),
    ('Întâlnire 40 de ani TCM - 1987', '', ''),
    ('LABORATOR (conturi blocate 2026 IUL-DEC)', '', ''),
    ('Booking 3022301', '', ''),
])
def test_group_metadata(title, group, year):
    parsed = parse_structured(title)
    assert (parsed.group, parsed.study_year) == (group, year)
    metadata = parse_group_from_string(title)
    assert (metadata['group'], metadata['year']) == (group, year)


def test_group_year_requires_complete_code():
    assert infer_group_year('3022') == ''
    assert infer_group_year('30201') == ''
    assert infer_group_year('30223.2') == '2'
    assert infer_group_year('302310') == '3'


def test_group_filter_handles_older_schedules_and_manual_events(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / 'schedule.json'
    day = '2026-10-26'
    entries = [
        {'title': 'First', 'group': '30221'},
        {'title': 'Tenth', 'group': '302210'},
        {'title': 'Subgroup', 'group': '30221.2'},
        {'title': 'Calendar', 'source': 'group-calendar'},
        {'title': 'Raw', 'raw_title': 'Lab 30221', 'year': '3'},
        {'title': 'Year only', 'year': '2'},
    ]
    for entry in entries:
        entry.setdefault('raw_title', entry['title'])
        entry['start'] = day + 'T09:00:00'
    atomic_write_json(path, {'40': {day: entries}})
    atomic_write_json(tmp_path / 'playwright_captures/calendar_map.json',
                      {'group-calendar': {'name': 'Group 30221'}})
    monkeypatch.setattr(app, 'ensure_schedule', lambda *args: (path, None))
    app.init_db()
    app.add_manual_event_db({'title': 'Lab 30221', 'start': day + 'T12:00:00', 'location': '99'})
    response = app.app.test_client().get(f'/events.json?from={day}&to={day}&group=30221')
    assert response.status_code == 200
    assert {e['title']: e['year'] for e in response.get_json()} == {
        'First': '2', 'Subgroup': '2', 'Calendar': '2', 'Raw': '3', 'Lab 30221': '2',
    }


def test_entire_supported_number_space():
    # Cover every allowed prefix, study year, group number and subgroup suffix.
    prefixes = ('301', '302', '303', '304', '314', '20', '21', '22', '23', '24', '38')
    suffixes = [''] + [sep + str(i) for sep in './-' for i in range(1, 10)]
    for prefix in prefixes:
        for year in '1234':
            for number in range(1, 100):
                code = f'{prefix}{year}{number}'
                for suffix in suffixes:
                    assert infer_group_year(code + suffix) == year, code + suffix
                parsed = parse_structured(f'Maths (lab) grupa {code}.1 A. Pop')
                assert (parsed.group, parsed.study_year, parsed.professor_name) == (code + '.1', year, 'A. Pop')


@pytest.mark.parametrize('code', [
    None, '', ' ', '0', 'A', '302', '3022', '30220', '302200', '30201', '30251',
    '3022111', '30223A', 'A30223', '30223.', '30223.0', '30223/10', '30223-2-1',
    '30223 30224', '99999', '1987', '3022.3', '30223.1x',
])
def test_unrecognized_or_incomplete_numbers(code):
    assert infer_group_year(code) == ''


@pytest.mark.parametrize('title, expected', [
    ('Maths (lab) 2nd year/group 30223', ('30223', '2')),
    ('Maths (lab) anul II / grupa 30223', ('30223', '2')),
    ('Maths (lab) 99999', ('99999', '')),
    ('Maths (lab) 3rd year/30223.1 A. Pop [Online]', ('30223.1', '3')),
    ('Anul IV – GRUPĂ: 30223', ('30223', '4')),
    ('Group A', ('A', '')),
    ('Group project', ('', '')),
    ('Room 2A', ('', '')),
    ('Sala 30223', ('', '')),
    ('Lab (lecture) 3rd year 2026-10-21', ('', '3')),
    ('Lab (lecture) 2026/2027', ('', '')),
    ('Lab (lecture) 2026/2027 grupa 2021', ('2021', '2')),
    ('Lab 2031/1', ('2031/1', '3')),
    ('Lab 2031-2', ('2031-2', '3')),
    ('Lab 2021.1', ('2021.1', '2')),
    ('Open Day (workshop) – 2026 – Ana Pop', ('', '')),
    ('Open Day (lecture) – 2026 – Ana Pop', ('', '')),
    ('Open Day (workshop) 2026', ('', '')),
    ('Databases (lab) – II/2026 – Ana Pop', ('2026', '2')),
    ('Academic year 2026/2027', ('', '')),
    ('Year 3 A. Pop', ('', '3')),
])
def test_import_and_legacy_events_agree(title, expected):
    from tools.event_parser import parse_event

    structured = parse_structured(title)
    legacy = parse_event({'title': title})
    assert (structured.group, structured.study_year) == expected
    assert (legacy['group'], legacy['year']) == expected
    assert legacy['group'] == parse_group_from_string(title)['group']


def test_cached_data_and_new_imports_agree():
    day = '2026-11-16'
    entries = [
        {'title': 'Course', 'raw_title': 'Course', 'calendar_name': 'Group 30223'},
        {'title': 'Course', 'raw_title': 'Course', 'group': 30223},
        {'title': 'Course', 'raw_title': 'Course', 'group': '30223', 'year': 3},
        {'title': 'Course', 'raw_title': 'Course', 'year': '3', 'source': 'cal'},
        {'title': 'Meeting', 'raw_title': 'Reunion - 1987', 'group': '1987'},
        {'title': 'Lab', 'raw_title': 'Lab 2021/1', 'group': '2021'},
    ]
    events = app._build_normalized_schedule_events(
        {'40': {day: entries}}, {'cal': {'name': 'Grupa 30223'}})[day]
    assert [(e['group'], e['year']) for e in events] == [
        ('30223', '2'), ('30223', '2'), ('30223', '3'), ('30223', '3'), ('', ''), ('2021/1', '2')
    ]


def test_api_combines_exact_group_with_other_filters(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    day = '2026-11-16'
    path = tmp_path / 'schedule.json'
    def event(group, source='active', professor='A. Pop'):
        return {'title': 'Databases', 'raw_title': 'Databases', 'subject': 'Databases',
                'group': group, 'source': source, 'professor': professor, 'start': day + 'T09:00:00'}

    atomic_write_json(path, {
        '40': {day: [event('30223'), event('30223/1'), event('30223-2'), event('30223.3'),
                     event('30223', source='disabled'), event('30223', professor='B. Pop'),
                     event('30223A'), event('302230'), event('2'), event('3011a')],
               '2026-11-17': [event('30223')]},
        '41': {day: [event('30223')]},
    })
    monkeypatch.setattr(app, 'ensure_schedule', lambda *args: (path, None))
    monkeypatch.setattr(app, '_disabled_sources', lambda: {'disabled'})
    app.init_db()
    app.add_extracurricular_db({'title': 'Workshop – Grupa 30223', 'date': day,
                                'time': '14:00', 'location': '40', 'organizer': 'A. Pop'})
    client = app.app.test_client()
    def query(group, **params):
        response = client.get('/events.json', query_string={
            'from': day, 'to': day, 'group': group, **params})
        assert response.status_code == 200
        return response.get_json()

    filtered = query(' 30223 ', professor='A. P', room='40', subject='BASE')
    assert [e['group'] for e in filtered] == ['30223', '30223/1', '30223-2', '30223.3']
    assert len(query('30223')) == 7
    assert [e['group'] for e in query('30223.1')] == ['30223/1']
    assert [e['group'] for e in query('30223/2')] == ['30223-2']
    assert [e['group'] for e in query('30223-3')] == ['30223.3']
    assert query('30223', subject='workshop')[0]['extracurricular']
    assert [e['group'] for e in query('3011A')] == ['3011a']
    assert [e['group'] for e in query('2')] == ['2']
    assert not query('3022')
    assert not query('99999')
    assert len(query('')) == 11


def test_live_board_uses_same_group_year_as_schedule(tmp_path, monkeypatch):
    from datetime import date

    monkeypatch.chdir(tmp_path)
    day = date.today().isoformat()
    path = tmp_path / 'playwright_captures/schedule_by_room.json'
    entries = [
        {'title': 'Algorithms', 'raw_title': 'Algorithms (lab) 30223.1'},
        {'title': 'Networks', 'raw_title': 'Networks (lab) 3rd year/30229'},
        {'title': 'Maths', 'source': 'cal'},
        {'title': 'Meeting', 'raw_title': 'Meeting', 'group': '99999'},
    ]
    for hour, entry in enumerate(entries, start=10):
        entry.update(start=f'{day}T{hour}:00:00', end=f'{day}T{hour + 1}:00:00')
    atomic_write_json(path, {'40': {day: entries}})
    atomic_write_json(path.parent / 'calendar_map.json', {'cal': {'name': 'Group 302210'}})
    monkeypatch.setattr(app, 'ensure_schedule', lambda *args: (path, None))
    client = app.app.test_client()
    schedule = client.get('/events.json').get_json()
    live = client.get('/departures.json').get_json()['events']
    for events in [schedule, live]:
        assert [(e['group'], e['year']) for e in events] == [
            ('30223.1', '2'), ('30229', '3'), ('302210', '2'), ('99999', '')
        ]


@pytest.mark.parametrize('middle, group, year', [
    ('III/30223.2', '30223.2', '3'),
    ('anul III / grupa 30223-1', '30223-1', '3'),
    ('II/2031/2', '2031/2', '2'),
    ('302210', '302210', '2'),
])
def test_formatted_group_titles_agree_across_import_and_legacy_events(middle, group, year):
    from datetime import datetime
    from tools.build_schedule_by_room import build_schedule

    title = f'Baze de date (laborator) – {middle} – Ana Șerban-Mureșan'
    raw = {'title': title, 'source': 'cal', 'start': datetime(2026, 12, 14, 8)}
    calendars = {'cal': {'name': 'UTCN Sala 40', 'room': '40'}}
    imported = build_schedule([raw], calendars)
    for schedule in [imported, {'40': {'2026-12-14': [raw]}}]:
        event, = app._build_normalized_schedule_events(schedule, calendars)['2026-12-14']
        assert event['raw_title'] == title
        assert event['display_title'] == 'Baze de date'
        assert event['activity_type'] == 'laboratory'
        assert event['professor'] == 'Ana Șerban-Mureșan'
        assert (event['group'], event['year']) == (group, year)


def test_published_year_and_subgroup_survive_import_and_old_snapshots(tmp_path, monkeypatch):
    from datetime import date
    from tools.build_schedule_by_room import build_schedule, load_events, save_outputs

    monkeypatch.chdir(tmp_path)
    day = date.today().isoformat()
    path = tmp_path / 'playwright_captures'
    calendar = {'cal': {'name': 'Anul III – Grupa 30229', 'room': '40'}}
    names = ['Imported', 'Explicit title', 'Explicit metadata', 'Old snapshot', 'Calendar year']
    middles = ['30229/1', 'IV/30229.2', '30229-2', '30229.1', '2026']
    entries = [
        {'title': f'{name} (lab) – {middle} – Ana Pop',
         'source': 'cal' if name != 'Calendar year' else None,
         'start': f'{day}T{hour:02d}:00:00', 'end': f'{day}T{hour + 1:02d}:00:00'}
        for hour, (name, middle) in enumerate(zip(names, middles), start=8)
    ]
    entries[2]['year'] = '1'
    atomic_write_json(path / 'input.json', entries)
    imported = build_schedule(load_events(path / 'input.json'), calendar)
    snapshot, _ = save_outputs(imported, path)
    cached = app._read_json_cached(str(snapshot))
    old, = [e for days in cached.values() for e in days[day] if e['title'] == 'Old snapshot']
    old.update(group='30229', year='2', year_inferred=True)
    atomic_write_json(snapshot, cached)
    atomic_write_json(path / 'calendar_map.json', calendar)
    monkeypatch.setattr(app, 'ensure_schedule', lambda *args: (snapshot, None))
    client = app.app.test_client()

    expected = {
        'Imported': ('30229/1', '3'), 'Explicit title': ('30229.2', '4'),
        'Explicit metadata': ('30229-2', '1'), 'Old snapshot': ('30229.1', '3'), 'Calendar year': ('', ''),
    }
    for events in [client.get('/events.json').get_json(), client.get('/departures.json').get_json()['events']]:
        assert {e['title']: (e['group'], e['year']) for e in events} == expected
    for separator in '.-/':
        response = client.get('/events.json', query_string={'group': f'30229{separator}1'})
        assert {event['title'] for event in response.get_json()} == {'Imported', 'Old snapshot'}
    assert len(client.get('/events.json?group=30229').get_json()) == 4


def test_group_calendar_excludes_reservations_and_filters_by_activity(tmp_path, monkeypatch):
    from datetime import date

    monkeypatch.chdir(tmp_path)
    day = date.today().isoformat()
    path = tmp_path / 'playwright_captures/schedule_by_room.json'
    entries = [
        {'title': 'Rezervare sală – Ana Pop', 'source': 'cal', 'start': day + 'T09:00:00'},
        {'title': 'Databases (lab) – II/30223.1 – A. Pop', 'source': 'cal', 'start': day + 'T10:00:00'},
        {'title': 'Databases (lecture) – II – A. Pop', 'source': 'cal', 'start': day + 'T12:00:00'},
    ]
    atomic_write_json(path, {'40': {day: entries}})
    atomic_write_json(path.parent / 'calendar_map.json', {'cal': {'name': 'Group 30223', 'room': '40'}})
    monkeypatch.setattr(app, 'ensure_schedule', lambda *args: (path, None))
    app.init_db()
    app.add_manual_event_db({'title': 'Algebra (seminar) – 30223 – A. Pop',
                             'start': day + 'T14:00:00', 'location': '40'})
    client = app.app.test_client()
    for events in [client.get('/events.json').get_json(), client.get('/departures.json').get_json()['events']]:
        reservation, = [e for e in events if e.get('reservation')]
        assert reservation['organizer'] == 'Ana Pop'
        assert reservation['title'] == 'Room reserved'
        assert not any(reservation[key] for key in ('group', 'year', 'group_display', 'professor'))
        classes = [e for e in events if not e.get('reservation')]
        assert len(classes) == 3
        assert {(e['group'], e['year']) for e in classes} == {('30223', '2'), ('30223.1', '2')}

    results = client.get('/events.json?group=30223').get_json()
    assert {e['activity_type'] for e in results} == {'laboratory', 'lecture', 'seminar'}
    lab, = client.get('/events.json?group=30223&subject=laboratory').get_json()
    assert lab['title'] == 'Databases'
