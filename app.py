from __future__ import annotations

import os
import tempfile
import threading
import time
from collections import defaultdict
import sqlite3
from contextlib import closing
import pathlib
import json
import sys
import subprocess
import hashlib
import functools
import csv
from datetime import datetime, date, timedelta
from typing import List, Dict, Optional
import re

# Load environment from .env if present (local/dev convenience)
try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

from flask import Flask, render_template, request, redirect, url_for, send_file, send_from_directory, jsonify, session, Response, g
import hmac
import secrets

from timetable import (
    Event,
    find_ics_url_from_html,
    fetch,
    parse_ics_from_url,
    parse_microformat_vevents,
)

app = Flask(__name__)
# Production must have stable, explicitly configured credentials across workers.
_secret = os.environ.get('FLASK_SECRET', '')
_password = os.environ.get('ADMIN_PASSWORD', '')
_weak_secrets = {'dev-secret', 'change-me-in-production', 'change-this-to-a-random-string'}
_weak_passwords = {'admin123', 'your-secure-password-here', 'change-this-password'}
_production = os.environ.get('FLASK_ENV') == 'production'
if _production and (len(_secret) < 32 or _secret in _weak_secrets):
    raise RuntimeError('Set FLASK_SECRET to a random secret of at least 32 characters.')
if _production and (len(_password) < 12 or _password in _weak_passwords):
    raise RuntimeError('Set ADMIN_PASSWORD to a unique password of at least 12 characters.')
app.config.update(
    SECRET_KEY=_secret if _secret and _secret not in _weak_secrets else secrets.token_hex(32),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=os.environ.get('SESSION_COOKIE_SECURE', '0') == '1',
    MAX_CONTENT_LENGTH=2 * 1024 * 1024,
    MAX_FORM_MEMORY_SIZE=64 * 1024,
    MAX_FORM_PARTS=100,
)

from tools.calendar_security import validate_calendar_url, UnsafeCalendarURL
from tools.storage import atomic_write_json, update_json, file_lock

# ── Performance: JSON response settings ──
# Use compact JSON separators (no spaces) to reduce response size ~15%
app.config["JSONIFY_PRETTYPRINT_REGULAR"] = False
app.json.compact = True

# ── Performance: In-memory schedule cache ──
# Avoid re-reading schedule_by_room.json from disk on every /events.json request.
# Cache is invalidated when the file's mtime changes.
_schedule_cache_lock = threading.Lock()
_schedule_cache = {
    'data': None,      # parsed JSON dict
    'mtime': 0,        # last known mtime of the file
    'path': None,      # path that was cached
}

# TTL-based JSON file cache for any frequently-read file
_file_cache_lock = threading.Lock()
_file_cache = {}  # path -> {'data': ..., 'mtime': ..., 'ts': ...}
_FILE_CACHE_TTL = 10  # seconds - re-stat the file at most every 10s

# ── Performance: In-memory cache for the SPA index.html ──
# Avoids opening frontend/dist/index.html on every single HTTP request to "/".
# The file is read once and cached until its mtime changes (checked at most
# every _INDEX_CACHE_TTL seconds).
_index_html_cache_lock = threading.Lock()
_index_html_cache = {
    'content': None,   # str: the (possibly patched) HTML content
    'mtime': 0,        # last mtime of the source file
    'ts': 0,           # wall-clock time of last stat check
}
_INDEX_CACHE_TTL = 30  # seconds between stat checks


def _read_json_cached(file_path: str, ttl: int = _FILE_CACHE_TTL):
    """Return shared read-only JSON data; one thread reloads each cache miss.

    Bound entries, detect atomic replacements and evict deleted files. Holding
    the lock during reload prevents a thundering herd of JSON parses.
    """
    file_path = str(pathlib.Path(file_path).resolve())
    now = time.monotonic()
    with _file_cache_lock:
        entry = _file_cache.get(file_path)
        if entry and now - entry['ts'] < ttl:
            return entry['data']
        try:
            stat = pathlib.Path(file_path).stat()
            fingerprint = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
        except FileNotFoundError:
            _file_cache.pop(file_path, None)
            return None
        except OSError:
            return None
        if entry and entry['mtime'] == fingerprint:
            entry['ts'] = now
            return entry['data']
        try:
            with open(file_path, encoding='utf-8') as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return None
        if len(_file_cache) >= 256 and file_path not in _file_cache:
            oldest = min(_file_cache, key=lambda key: _file_cache[key]['ts'])
            _file_cache.pop(oldest)
        _file_cache[file_path] = {'data': data, 'mtime': fingerprint, 'ts': now}
        return data


# No default password: admin access stays disabled until configured.
ADMIN_USERNAME = os.environ.get('ADMIN_USERNAME', 'admin')
ADMIN_PASSWORD = _password if _password not in _weak_passwords else ''
ADMIN_SESSION_TIMEOUT = int(os.environ.get('ADMIN_SESSION_TIMEOUT', 3600))
_FAILED_WINDOW_SECONDS = 300
_FAILED_THRESHOLD = 10


def _is_ip_blocked(ip: str) -> bool:
    init_db()
    with get_db_connection() as conn:
        row = conn.execute('SELECT attempts, window_start FROM admin_auth_failures WHERE ip = ?',
                           (ip or 'unknown',)).fetchone()
    return bool(row and time.time() - row['window_start'] < _FAILED_WINDOW_SECONDS
                and row['attempts'] >= _FAILED_THRESHOLD)


def _record_failed(ip: str) -> None:
    init_db()
    now = time.time()
    with get_db_connection() as conn:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('DELETE FROM admin_auth_failures WHERE window_start < ?',
                     (now - _FAILED_WINDOW_SECONDS,))
        conn.execute("""INSERT INTO admin_auth_failures (ip, attempts, window_start) VALUES (?, 1, ?)
                        ON CONFLICT(ip) DO UPDATE SET attempts = attempts + 1""",
                     (ip or 'unknown', now))


def _validate_credentials(username: str | None, password: str | None) -> bool:
    """Compare UTF-8 bytes so non-ASCII credentials cannot raise TypeError."""
    user_ok = hmac.compare_digest(str(username or '').encode(), ADMIN_USERNAME.encode())
    pass_ok = hmac.compare_digest(str(password or '').encode(), ADMIN_PASSWORD.encode())
    return bool(ADMIN_PASSWORD) and user_ok and pass_ok


def check_admin_auth():
    if not hasattr(g, '_admin_auth_result'):
        g._admin_auth_result = _check_admin_auth()
    return g._admin_auth_result


def _check_admin_auth():
    if not ADMIN_PASSWORD:
        return False
    if session.get('admin_authenticated'):
        try:
            age = time.time() - float(session.get('admin_authenticated_at', 0))
            if 0 <= age <= ADMIN_SESSION_TIMEOUT:
                return True
        except (TypeError, ValueError):
            pass
        session.clear()
    auth = request.authorization
    if not auth or _is_ip_blocked(request.remote_addr):
        return False
    if _validate_credentials(auth.username, auth.password):
        return True
    _record_failed(request.remote_addr)
    return False


def csrf_token():
    if '_admin_csrf' not in session:
        session['_admin_csrf'] = secrets.token_urlsafe(32)
    return session['_admin_csrf']


@app.context_processor
def security_template_context():
    return {'csrf_token': csrf_token, 'is_admin': check_admin_auth()}


def _valid_csrf():
    token = request.headers.get('X-CSRF-Token') or request.form.get('csrf_token', '')
    expected = session.get('_admin_csrf', '')
    return bool(token and expected and hmac.compare_digest(token.encode(), expected.encode()))


def require_admin(f):
    @functools.wraps(f)
    def decorated(*args, **kwargs):
        if not check_admin_auth():
            if not request.authorization and request.accept_mimetypes.accept_html and request.method == 'GET':
                return redirect(url_for('admin_login_form'))
            return Response('Admin authentication required.', 401,
                            {'WWW-Authenticate': 'Basic realm="Admin Area"'})
        if request.method not in ('GET', 'HEAD', 'OPTIONS'):
            # Explicit Basic headers without browser cookies/origin support CLI clients.
            # Browser requests, including cached Basic auth, must pass the CSRF token.
            cli_basic = (request.authorization and not session.get('admin_authenticated')
                         and not request.headers.get('Origin')
                         and not request.headers.get('Sec-Fetch-Site'))
            if request.headers.get('Sec-Fetch-Site') == 'cross-site' or (not cli_basic and not _valid_csrf()):
                return jsonify({'error': 'Invalid CSRF token.'}), 400
        return f(*args, **kwargs)
    return decorated


@app.after_request
def security_headers(response):
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['Referrer-Policy'] = 'same-origin'
    response.headers['Content-Security-Policy'] = "base-uri 'self'; object-src 'none'; frame-ancestors 'none'"
    if request.path in ('/admin', '/admin/login'):
        response.headers['Content-Security-Policy'] += "; script-src 'self'; connect-src 'self'; form-action 'self'"
    if request.path.startswith(('/admin', '/debug', '/__', '/download', '/generate')) or session:
        response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/admin/login', methods=['GET'])
def admin_login_form():
    """Return a small HTML login form with a CSRF token stored in session.

    The form POSTs to the same URL and includes username/password fields.
    """
    token = csrf_token()
    # allow passing expired=1 as query param when redirected after session expiry
    expired = bool(request.args.get('expired'))
    return render_template('admin_login.html', login_csrf_token=token, expired=expired), 200


@app.route('/admin/login', methods=['POST'])
def admin_login():
    """Process form-based admin login with CSRF protection and set session flag.

    Returns 200 + JSON on success, 400/401 on failure.
    """
    ip = request.remote_addr or request.environ.get('REMOTE_ADDR')
    # check rate-limit first
    if _is_ip_blocked(ip):
        return Response('Too many failed attempts; try later.', status=403)

    token = request.form.get('csrf_token') or request.headers.get('X-CSRF-Token')
    if not _valid_csrf():
        # record attempt but keep generic message
        _record_failed(ip)
        return Response('Invalid CSRF token or session.', status=400)

    username = request.form.get('username')
    password = request.form.get('password')
    if not _validate_credentials(username, password):
        _record_failed(ip)
        return Response('Invalid credentials.', status=401)

    # Rotate session data and CSRF token after authentication.
    session.clear()
    csrf_token()
    session['admin_authenticated'] = True
    session['admin_authenticated_at'] = time.time()
    # If this was a browser form POST, redirect to the admin dashboard.
    # If the POST had form data (normal browser form submit), redirect to dashboard.
    if request.form:
        return redirect(url_for('admin_index'))
    accepts_html = request.accept_mimetypes.accept_html
    # Heuristic: if content-type is form or the client accepts HTML, redirect.
    content_type = (request.content_type or '').lower()
    if 'application/x-www-form-urlencoded' in content_type or accepts_html:
        return redirect(url_for('admin_index'))

    # Otherwise return JSON (for API clients)
    return jsonify({'ok': True, 'message': 'Authenticated'})


@app.route('/admin/logout', methods=['POST'])
@require_admin
def admin_logout():
    session.clear()
    return jsonify({'ok': True, 'message': 'Logged out'})


@app.route('/admin')
def admin_index():
    """Render the React admin UI, but show the login form inline when not authenticated.

    Previously the `require_admin` decorator redirected browser clients to the
    login form. To keep the UX tighter we render the login form at the same
    `/admin` URL for unauthenticated browser visits, and only render the React
    admin shell when authenticated.
    """
    # If not authenticated, render the login form directly so the admin React
    # UI is only shown after a successful form login.
    if not check_admin_auth():
        # Generate CSRF token and show login page (allow expired query forwarded)
        token = csrf_token()
        expired = bool(request.args.get('expired'))
        return render_template('admin_login.html', login_csrf_token=token, expired=expired), 200

    # Authenticated path continues below
    # session remaining (for compatibility; the old UI does not rely on it but keep it)
    ts = session.get('admin_authenticated_at')
    remaining = 0
    try:
        if ts:
            remaining = max(0, int(ADMIN_SESSION_TIMEOUT - (time.time() - float(ts))))
    except Exception:
        remaining = 0

    # gather calendars and related stats (reuse logic similar to the API status endpoint)
    try:
        init_db()
        calendars = list_calendar_urls()
    except Exception:
        calendars = []

    # extracurricular events
    try:
        extracurricular = list_extracurricular_db()
    except Exception:
        extracurricular = []

    # count events and find last import time from playwright_captures
    events_count = 0
    last_import = None
    try:
        out_dir = pathlib.Path('playwright_captures')
        event_files = list(out_dir.glob('events_*.json'))
        for ef in event_files:
            try:
                data = _read_json_cached(str(ef))
                if isinstance(data, list):
                    events_count += len(data)
                mtime = ef.stat().st_mtime
                if last_import is None or mtime > last_import:
                    last_import = mtime
            except Exception:
                pass
        # fallback to main events.json
        events_file = out_dir / 'events.json'
        if events_file.exists() and not event_files:
            try:
                data = _read_json_cached(str(events_file))
                if isinstance(data, list):
                    events_count = len(data)
                last_import = events_file.stat().st_mtime
            except Exception:
                pass
    except Exception:
        pass

    extractor_running = extractor_state.get('running', False)

    # Try to prefill the Add Calendar form using a saved config (if present)
    calendar_url = ''
    calendar_name = ''
    calendar_color = None
    try:
        cfg = pathlib.Path('config') / 'calendar_config.json'
        if cfg.exists():
            cfgd = _read_json_cached(str(cfg))
            if cfgd and isinstance(cfgd, dict):
                calendar_url = cfgd.get('calendar_url', '')
                calendar_name = cfgd.get('calendar_name', '')
                calendar_color = cfgd.get('calendar_color')
    except Exception:
        pass

    # Prefer the React-based admin UI which mounts inside `admin_react.html`.
    manifest = _read_json_cached(str(pathlib.Path(__file__).parent / 'frontend/dist/.vite/manifest.json')) or {}
    admin_entry = manifest.get('src/admin-shell.js', {}).get('file')
    return render_template('admin_react.html', admin_asset='/' + admin_entry if admin_entry else None,
                           admin_css=manifest.get('src/admin-shell.js', {}).get('css', []),
                           events_count=events_count,
                           last_import=datetime.fromtimestamp(last_import) if last_import else None,
                           extractor_running=extractor_running,
                           calendars=calendars,
                           extracurricular=extracurricular,
                           calendar_url=calendar_url,
                           calendar_name=calendar_name,
                           calendar_color=calendar_color)


@app.route('/admin/session_status')
@require_admin
def admin_session_status():
    ts = session.get('admin_authenticated_at')
    remaining = 0
    try:
        if ts:
            remaining = max(0, int(ADMIN_SESSION_TIMEOUT - (time.time() - float(ts))))
    except Exception:
        remaining = 0
    return jsonify({'remaining_seconds': remaining, 'expiry_in': remaining})


@app.route('/admin/extend_session', methods=['POST'])
@require_admin
def admin_extend_session():
    """Extend the current admin session by resetting the authenticated timestamp.

    Returns JSON with the new remaining_seconds.
    """
    try:
        session['admin_authenticated_at'] = time.time()
        remaining = ADMIN_SESSION_TIMEOUT
        return jsonify({'ok': True, 'remaining_seconds': remaining})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500


def group_events(events: List[Event], from_date: date, to_date: date):
    groups = defaultdict(list)
    for e in sorted(events, key=lambda ev: ev.start):
        if e.start.date() < from_date or e.start.date() > to_date:
            continue
        groups[e.start.date()].append(e)
    return groups


@app.route("/health", methods=["GET"])
def health_check():
    """Health check endpoint for Docker/load balancers."""
    return jsonify({
        "status": "healthy",
        "service": "utcn-timetable",
        "version": "1.0.0"
    }), 200


@app.route("/debug/pipeline", methods=["GET"])
@require_admin
def debug_pipeline():
    """Diagnostic: show what the events pipeline sees (no auth required, read-only)."""
    out_dir = pathlib.Path('playwright_captures')
    diag = {'cwd': os.getcwd()}
    # 1. events_*.json files
    try:
        parts = sorted(out_dir.glob('events_*.json'))
        non_empty = 0
        total_events = 0
        for p in parts:
            try:
                data = _read_json_cached(str(p))
                if data:
                    non_empty += 1
                    total_events += len(data)
            except Exception:
                pass
        diag['events_files'] = len(parts)
        diag['events_files_non_empty'] = non_empty
        diag['total_raw_events'] = total_events
    except Exception as e:
        diag['events_files_error'] = str(e)
    # 2. events.json (merged)
    try:
        merged = out_dir / 'events.json'
        if merged.exists():
            data = _read_json_cached(str(merged))
            diag['events_json_count'] = len(data) if isinstance(data, list) else 'not-a-list'
        else:
            diag['events_json_count'] = 'MISSING'
    except Exception as e:
        diag['events_json_error'] = str(e)
    # 3. schedule_by_room.json
    try:
        sched = out_dir / 'schedule_by_room.json'
        if sched.exists():
            data = _read_json_cached(str(sched))
            rooms = len(data)
            total_sched = sum(len(evs) for days in data.values() for evs in days.values())
            diag['schedule_rooms'] = rooms
            diag['schedule_total_events'] = total_sched
            # date range
            all_dates = sorted(set(d for days in data.values() for d in days))
            diag['schedule_date_range'] = [all_dates[0], all_dates[-1]] if all_dates else []
        else:
            diag['schedule_by_room'] = 'MISSING'
    except Exception as e:
        diag['schedule_error'] = str(e)
    # 4. fingerprint state
    diag['rebuild_state'] = dict(_schedule_last_rebuild)
    diag['rebuild_state']['last_empty_check'] = _schedule_last_empty_check
    diag['rebuild_state']['empty_retry_sec'] = _EMPTY_SCHEDULE_RETRY_SEC
    # 5. import progress
    try:
        prog = out_dir / 'import_progress.json'
        if prog.exists():
            diag['import_progress'] = _read_json_cached(str(prog))
    except Exception:
        pass
    # 6. calendar_map
    try:
        cmap = out_dir / 'calendar_map.json'
        if cmap.exists():
            data = _read_json_cached(str(cmap))
            diag['calendar_map_entries'] = len(data)
        else:
            diag['calendar_map'] = 'MISSING'
    except Exception:
        pass
    # 7. try a quick ensure_schedule and report outcome
    try:
        today = date.today()
        from_d = today - timedelta(days=7)
        to_d = today + timedelta(days=60)
        jpath, _ = ensure_schedule(from_d, to_d)
        diag['ensure_schedule_result'] = str(jpath)
        diag['ensure_schedule_exists'] = jpath.exists() if hasattr(jpath, 'exists') else os.path.exists(str(jpath))
    except Exception as e:
        diag['ensure_schedule_error'] = str(e)
    return jsonify(diag)


@app.route('/log_js_error', methods=['POST'])
@require_admin
def log_js_error():
    """Receive JS error reports from the frontend for debugging.

    This endpoint is intentionally minimal and only used during development
    to capture client-side exceptions. It logs the JSON payload at ERROR
    level and returns 204 No Content.
    """
    if not app.debug:
        return '', 404
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return '', 400
    app.logger.error('JS CLIENT ERROR: %s', json.dumps({
        key: str(payload.get(key, ''))[:2000] for key in ('message', 'filename', 'lineno', 'error')
    }, ensure_ascii=True))
    return ('', 204)


@app.route("/", methods=["GET"])
def index():
    """Serve the React SPA frontend directly on root.

    Uses an in-memory cache (_index_html_cache) so the file is only opened
    when its mtime changes.  This eliminates per-request file-descriptor usage
    that previously caused 'OSError: [Errno 24] Too many open files' under
    load with multiple Gunicorn workers.
    """
    frontend_dist = pathlib.Path(__file__).parent / 'frontend' / 'dist' / 'index.html'
    if not frontend_dist.exists():
        return """
    <html>
    <head><title>Frontend Not Built</title></head>
    <body style="font-family: sans-serif; padding: 2rem; text-align: center;">
        <h1>Frontend not built</h1>
        <p>Run <code>cd frontend && npm install && npm run build</code></p>
    </body>
    </html>
    """, 200

    # ── Serve from in-memory cache ──
    now = time.time()
    with _index_html_cache_lock:
        cache = _index_html_cache
        if cache['content'] and (now - cache['ts']) < _INDEX_CACHE_TTL:
            return Response(cache['content'], mimetype='text/html')

    # Check mtime (at most once per TTL window)
    try:
        mtime = frontend_dist.stat().st_mtime
    except OSError:
        # stat failed — return cached if we have it, else fallback
        with _index_html_cache_lock:
            if cache['content']:
                cache['ts'] = now
                return Response(cache['content'], mimetype='text/html')
        return "Frontend file not accessible", 500

    with _index_html_cache_lock:
        if cache['content'] and cache['mtime'] == mtime:
            cache['ts'] = now
            return Response(cache['content'], mimetype='text/html')

    # Re-read and patch the file
    try:
        content = frontend_dist.read_text(encoding='utf-8')

        # ── Fix stale asset hashes ──
        # After a Vite rebuild the content-hash in filenames changes.
        # If index.html references assets that no longer exist on disk
        # (e.g. cached Docker layer mismatch) we rewrite the references
        # to point at whatever file IS present.
        import re as _re
        assets_dir = frontend_dist.parent / 'assets'
        if assets_dir.is_dir():
            def _fix_asset_ref(m):
                """Replace a stale /assets/xxx-HASH.ext ref with the actual file."""
                full = m.group(0)       # e.g. /assets/index-OLD.css
                fname = m.group(1)      # e.g. index-OLD.css
                fpath = assets_dir / fname
                if fpath.is_file():
                    return full  # file exists, no fix needed
                # Derive a glob pattern: keep the prefix before the first '-' and the extension
                parts = fname.rsplit('.', 1)
                if len(parts) != 2:
                    return full
                base, ext = parts
                prefix = base.split('-')[0]  # "index" or "react-vendor" etc.
                # Special case: multi-segment prefixes like "react-vendor"
                # Use everything before the last '-' segment as prefix
                segs = base.rsplit('-', 1)
                if len(segs) == 2:
                    prefix = segs[0]
                for p in sorted(assets_dir.glob(f'{prefix}-*.{ext}')):
                    return f'/assets/{p.name}'
                return full  # give up, return original
            content = _re.sub(
                r'/assets/([a-zA-Z0-9_-]+\.[a-z]+)',
                _fix_asset_ref,
                content,
            )

        if 'id="spa-fallback"' not in content:
            fallback = '''
    <!-- SPA runtime fallback: visible when JS errors or white screen -->
    <div id="spa-fallback" style="position:fixed;right:1rem;bottom:1rem;z-index:9999;display:none;">
        <a href="/departures" style="display:inline-block;padding:0.5rem 0.75rem;background:#003366;color:white;border-radius:6px;text-decoration:none;font-weight:600;box-shadow:0 2px 6px rgba(0,0,0,0.2);">Open Live (server)</a>
    </div>
    <script>
        (function () {
            const fallback = document.getElementById('spa-fallback')
            function showFallback() { if (fallback) fallback.style.display = 'block' }
            window.addEventListener('error', function (ev) { console.error('SPA error', ev); showFallback() })
            window.addEventListener('unhandledrejection', function (ev) { console.error('SPA rejection', ev); showFallback() })
            setTimeout(function () { try { const root = document.getElementById('root'); if (root && root.children.length === 0) showFallback() } catch (e) { showFallback() } }, 2500)
        })()
    </script>
'''
            content = content.replace('</body>', fallback + '\n</body>')
        with _index_html_cache_lock:
            _index_html_cache['content'] = content
            _index_html_cache['mtime'] = mtime
            _index_html_cache['ts'] = now
        return Response(content, mimetype='text/html')
    except Exception:
        # Last resort: return cached version if available
        with _index_html_cache_lock:
            if cache['content']:
                cache['ts'] = now
                return Response(cache['content'], mimetype='text/html')
        return "Error reading frontend", 500


# Legacy /app route for backwards compatibility
@app.route('/app')
def spa_index_legacy():
    """Redirect /app to root for backwards compatibility."""
    return redirect('/')


@app.route('/frontend')
@app.route('/frontend/')
def frontend_root_legacy():
    """Redirect the old frontend mount to the root SPA path."""
    suffix = ''
    if request.query_string:
        suffix = '?' + request.query_string.decode('utf-8', errors='ignore')
    return redirect('/' + suffix, code=301)


# OLD FRONTEND ROUTE - DISABLED (use /app for React SPA)
# @app.route("/fetch", methods=["POST"])
# def fetch_route(): ... (removed - old Jinja frontend)


def parse_ics_direct(text: str) -> List[Event]:
    # lightweight parse using ics.Calendar as in timetable.parse_ics_from_url
    try:
        from ics import Calendar
    except Exception:
        raise RuntimeError("Missing ics library; install requirements")

    cal = Calendar(text)
    evs: List[Event] = []
    from dateutil import parser as dtparser

    for e in cal.events:
        try:
            start = e.begin.naive
        except Exception:
            start = dtparser.parse(str(e.begin))
        try:
            end = e.end.naive if e.end else None
        except Exception:
            end = dtparser.parse(str(e.end)) if e.end else None
        evs.append(Event(start=start, end=end, title=e.name or "", location=e.location or "", description=e.description or ""))
    return evs


def render_and_find_ics(url: str):
    """Discover feed links while the browser context is still alive."""
    from playwright.sync_api import sync_playwright
    from tools.browser_context import calendar_browser
    from urllib.parse import urljoin
    validate_calendar_url(url)
    with sync_playwright() as playwright, calendar_browser(playwright) as context:
        page = context.new_page()
        page.goto(url, wait_until='networkidle', timeout=30000)
        candidates = []
        for anchor in page.query_selector_all('a[href]'):
            href = anchor.get_attribute('href') or ''
            if '.ics' in href.lower():
                candidate = urljoin(page.url, href)
                try:
                    candidates.append(validate_calendar_url(candidate))
                except UnsafeCalendarURL:
                    continue
        return list(dict.fromkeys(candidates)), []


# ── Schedule rebuild tracking ──
# Track the latest mtime of any events_*.json file so we only rebuild the
# schedule when data has actually changed. This avoids running a heavy
# subprocess on every /events.json HTTP request.
_schedule_rebuild_lock = threading.Lock()
_schedule_rebuilding = False            # True while a rebuild is in progress
_schedule_last_rebuild = {
    'events_mtime': 0.0,       # max mtime of events_*.json when last rebuilt
    'events_count': 0,         # number of events_*.json files when last rebuilt
}
# Throttle for the "no events yet" case: don't re-run build_schedule_by_room.py
# more than once every _EMPTY_SCHEDULE_RETRY_SEC seconds when there are no events.
_schedule_last_empty_check = 0.0       # wall-clock time of last rc=2 result
_EMPTY_SCHEDULE_RETRY_SEC = 30         # seconds between retries when no events

# ── Fingerprint cache ──
# Scanning 200+ events_*.json files with glob+stat on every HTTP request is the
# root cause of [Errno 24] Too many open files under Gunicorn (8 workers × 4
# threads = 32 concurrent handlers, each opening 200+ FDs just for stat calls).
# Cache the fingerprint for _FP_CACHE_TTL seconds so that at most one thread
# per worker re-scans the directory in any given window.
_fp_cache_lock = threading.Lock()
_fp_cache = {
    'result': (0.0, 0),  # (max_mtime, file_count)
    'ts': 0.0,           # wall-clock time of last scan
}
_FP_CACHE_TTL = 5  # seconds — re-scan at most every 5s


def _events_files_fingerprint() -> tuple:
    """Fingerprint every authoritative input, not just the newest file's mtime."""
    with _fp_cache_lock:
        now = time.monotonic()
        if now - _fp_cache['ts'] < _FP_CACHE_TTL:
            return _fp_cache['result']
        out_dir = pathlib.Path('playwright_captures')
        event_files = [p for p in out_dir.glob('events_*.json') if not p.name.endswith('.tmp.json')]
        inputs = event_files + [out_dir / name for name in
                                ('events.json', 'calendar_map.json', 'import_complete.txt')]
        inputs += [pathlib.Path('config') / 'room_aliases.json',
                   pathlib.Path('config') / 'building_aliases.json']
        # Rebuild snapshots created before activity types were removed from titles.
        digest = hashlib.sha256(f'3:{date.today().isoformat()}'.encode())
        for path in sorted(inputs):
            try:
                stat = path.stat()
                digest.update(f'{path}:{stat.st_mtime_ns}:{stat.st_size}:{stat.st_ino}'.encode())
            except FileNotFoundError:
                continue
        result = (digest.hexdigest(), len(event_files))
        _fp_cache.update(result=result, ts=now)
        return result


def ensure_schedule(from_date: date, to_date: date):
    """Publish at most one schedule build across workers; serve the last snapshot.

    Build fingerprints are persisted so every Gunicorn worker can reuse a build
    made by another worker. Lock failures never launch competing subprocesses.
    """
    out_dir = pathlib.Path('playwright_captures')
    out_dir.mkdir(parents=True, exist_ok=True)
    jpath = out_dir / 'schedule_by_room.json'
    cpath = out_dir / 'schedule_by_room.csv'
    state_path = out_dir / 'schedule_build_state.json'
    fingerprint, count = _events_files_fingerprint()
    now = time.time()

    def up_to_date(state):
        return (state.get('events_mtime') == fingerprint
                and state.get('events_count') == count and jpath.exists()
                and (not state.get('was_empty') or now - state.get('checked_at', 0) < _EMPTY_SCHEDULE_RETRY_SEC))

    with _schedule_rebuild_lock:
        if up_to_date(_schedule_last_rebuild):
            return jpath, cpath
    with file_lock(out_dir / '.schedule_rebuild.lock', blocking=False) as acquired:
        if not acquired:
            # Existing snapshot is safe during rebuild; no competing fallback.
            return jpath, cpath
        try:
            with state_path.open(encoding='utf-8') as handle:
                state = json.load(handle)
        except (ValueError, OSError):
            state = {}
        if up_to_date(state):
            with _schedule_rebuild_lock:
                _schedule_last_rebuild.update(state)
            return jpath, cpath
        today = date.today()
        build_from = today - timedelta(days=int(os.environ.get('EXTRACT_PAST_DAYS', '30')))
        build_to = today + timedelta(days=int(os.environ.get('EXTRACT_FUTURE_DAYS', '240')))
        result = subprocess.run(
            [sys.executable, 'tools/build_schedule_by_room.py', '--from', build_from.isoformat(), '--to', build_to.isoformat()],
            check=False, capture_output=True, text=True, timeout=120,
        )
        if result.returncode not in (0, 2):
            app.logger.error('Schedule builder failed (rc=%d)', result.returncode)
            return jpath, cpath
        if not jpath.exists():
            atomic_write_json(jpath, {})
        state = {'events_mtime': fingerprint, 'events_count': count,
                 'was_empty': result.returncode == 2, 'checked_at': now}
        atomic_write_json(state_path, state)
        with _schedule_rebuild_lock:
            _schedule_last_rebuild.update(state)
        with _file_cache_lock:
            _file_cache.pop(str(jpath.resolve()), None)
        return jpath, cpath


# Background extractor state
extractor_state = {
    'running': False,
    'last_rc': None,
    'last_started': None,
    'stdout_path': None,
    'stderr_path': None,
    'current_calendar': None,
    'progress_message': None,
    'events_extracted': 0,
    'log': [],
}


def _display_name_for(url: str, calendar_name: str | None = None) -> str:
    """Return a friendly display name for a calendar: prefer explicit calendar_name,
    then DB name, then calendar_map.json entry, then a short URL fragment.
    """
    if calendar_name:
        return calendar_name
    try:
        init_db()
        rows = list_calendar_urls()
        for r in rows:
            if r.get('url') == url:
                nm = r.get('name') or r.get('email_address') or None
                if nm:
                    return nm
    except Exception:
        pass
    # try calendar_map.json
    try:
        map_path = pathlib.Path('playwright_captures') / 'calendar_map.json'
        if map_path.exists():
            cmap = _read_json_cached(str(map_path))
            h = hashlib.sha1(url.encode('utf-8')).hexdigest()[:8]
            meta = (cmap or {}).get(h) or {}
            if meta.get('name'):
                return meta.get('name')
    except Exception:
        pass
    # fallback: use last path segment or host
    try:
        from urllib.parse import urlparse
        p = urlparse(url)
        path = (p.path or '').rstrip('/')
        if path:
            seg = path.split('/')[-1]
            if seg:
                return seg
        return p.netloc or url
    except Exception:
        return url

# Scheduler control
periodic_fetch_state = {
    'running': False,
    'last_run': None,
    'last_success': None,
}

# Lock to avoid overlapping periodic runs
_periodic_lock = threading.Lock()


# --------- Simple SQLite helpers ---------
DB_PATH = pathlib.Path('data') / 'app.db'
DB_PATH.parent.mkdir(exist_ok=True)

def get_db_connection():
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    # Keep the per-connection cache modest (threads/workers multiply this cost).
    conn.execute('PRAGMA cache_size=-4000')
    conn.execute('PRAGMA busy_timeout=10000')
    if os.environ.get('SQLITE_WAL_MODE', '1') == '1':
        conn.execute('PRAGMA synchronous=NORMAL')
    return _AutoClosingConnection(conn)


class _AutoClosingConnection:
    """Wrapper around sqlite3.Connection that closes the connection on __exit__.

    Python's sqlite3.Connection.__exit__ only commits/rollbacks but does NOT
    close the connection, causing file descriptor leaks when used with
    ``with get_db_connection() as conn:``.  This wrapper ensures close() is
    always called, which is critical under Gunicorn with many workers/threads.
    """
    __slots__ = ('_conn',)

    def __init__(self, conn):
        self._conn = conn

    # Proxy attribute access to the underlying connection
    def __getattr__(self, name):
        return getattr(self._conn, name)

    def __enter__(self):
        return self._conn

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            if exc_type is None:
                self._conn.commit()
            else:
                self._conn.rollback()
        finally:
            try:
                self._conn.close()
            except Exception:
                pass
        return False

_db_init_lock = threading.Lock()
_db_initialized = None


def _migrate_calendar_sources(conn):
    conn.execute('ALTER TABLE calendars ADD COLUMN from_publisher_csv INTEGER NOT NULL DEFAULT 0')
    # Existing rows have no recorded origin. Use the saved inventory that
    # populated this database and retain sources outside that inventory.
    publisher_urls = {url for url, _, _ in read_rooms_publisher_csv(include_disabled=True)}
    conn.executemany('UPDATE calendars SET from_publisher_csv = 1 WHERE id = ?', [
        (row['id'],) for row in conn.execute('SELECT id, url FROM calendars')
        if row['url'] in publisher_urls
    ])

    # Published Outlook links from https://airi.utcluj.ro/about/calendar.
    airi_calendar = (
        'https://outlook.office365.com/owa/calendar/'
        '03fcfa83c4ac48e1ba0031c55a958c35%40campus.utcluj.ro/'
        '4deb95cb924d4d80ae21dd1a539599a014540741905280907663/calendar'
    )
    ics_url, html_url = airi_calendar + '.ics', airi_calendar + '.html'
    # Install with the schema change so deleting it in Admin survives restarts.
    existing = conn.execute('UPDATE calendars SET from_publisher_csv = 0 WHERE url IN (?, ?)',
                            (ics_url, html_url))
    if not existing.rowcount:
        conn.execute("""INSERT INTO calendars (url, html_url, name, building, created_at)
                        VALUES (?, ?, ?, ?, ?)""",
                     (ics_url, html_url, 'Atrium AIRi@UTCN',
                      'UTCN AIRI - Artificial Intelligence Research Institute',
                      datetime.now().isoformat()))


def init_db():
    global _db_initialized
    path = pathlib.Path(DB_PATH).resolve()
    with _db_init_lock:
        stat = path.stat() if path.exists() else None
        identity = (str(path), stat.st_dev, stat.st_ino) if stat else None
        if identity is not None and identity == _db_initialized:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        with get_db_connection() as conn:
            if os.environ.get('SQLITE_WAL_MODE', '1') == '1':
                conn.execute('PRAGMA journal_mode=WAL')
            conn.execute('BEGIN IMMEDIATE')
            conn.execute("""CREATE TABLE IF NOT EXISTS calendars (
                id INTEGER PRIMARY KEY, url TEXT UNIQUE, name TEXT, color TEXT,
                enabled INTEGER DEFAULT 1, created_at TEXT, last_fetched TEXT,
                upn TEXT, building TEXT, room TEXT, email_address TEXT, html_url TEXT)""")
            columns = {row['name'] for row in conn.execute('PRAGMA table_info(calendars)')}
            for column in ('color', 'upn', 'building', 'room', 'email_address', 'html_url'):
                if column not in columns:
                    conn.execute(f'ALTER TABLE calendars ADD COLUMN {column} TEXT')
            if 'from_publisher_csv' not in columns:
                _migrate_calendar_sources(conn)
            conn.execute("""CREATE TABLE IF NOT EXISTS extracurricular_events (
                id INTEGER PRIMARY KEY, title TEXT, organizer TEXT, date TEXT,
                time TEXT, location TEXT, category TEXT, description TEXT, created_at TEXT)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS manual_events (
                id INTEGER PRIMARY KEY, start TEXT, end TEXT, title TEXT,
                location TEXT, raw TEXT, created_at TEXT)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS admin_auth_failures (
                ip TEXT PRIMARY KEY, attempts INTEGER NOT NULL, window_start REAL NOT NULL)""")
            conn.execute('CREATE INDEX IF NOT EXISTS idx_manual_start ON manual_events(start)')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_extra_date ON extracurricular_events(date, time)')
        stat = path.stat()
        _db_initialized = (str(path), stat.st_dev, stat.st_ino)


def migrate_from_files():
    """Migrate existing JSON configs into the DB if present."""
    # migrate calendar_config.json
    cfg_file = pathlib.Path('config') / 'calendar_config.json'
    if cfg_file.exists():
        try:
            with open(cfg_file, 'r', encoding='utf-8') as f:
                cfg = json.load(f)
            urls = []
            if isinstance(cfg.get('calendar_urls'), list):
                urls = cfg.get('calendar_urls')
            elif cfg.get('calendar_url'):
                urls = [cfg.get('calendar_url')]
            for u in urls:
                if u:
                    add_calendar_url(u)
            # optionally remove file
            try:
                cfg_file.unlink()
            except Exception:
                pass
        except Exception:
            pass

    # migrate extracurricular events
    extras = pathlib.Path('config') / 'extracurricular_events.json'
    if extras.exists():
        try:
            with open(extras, 'r', encoding='utf-8') as f:
                items = json.load(f)
            if isinstance(items, list):
                for it in items:
                    try:
                        ev = {
                            'title': it.get('title'),
                            'organizer': it.get('organizer'),
                            'date': it.get('date'),
                            'time': it.get('time'),
                            'location': it.get('location'),
                            'category': it.get('category'),
                            'description': it.get('description'),
                            'created_at': it.get('created_at') or datetime.now().isoformat()
                        }
                        add_extracurricular_db(ev)
                    except Exception:
                        pass
            try:
                extras.unlink()
            except Exception:
                pass
        except Exception:
            pass

def add_calendar_url(url: str, name: str = None, color: str = None):
    """Save an Admin-added calendar and return its ID."""
    with get_db_connection() as conn:
        row = conn.execute("""INSERT INTO calendars
                            (url, name, color, enabled, created_at, from_publisher_csv)
                            VALUES (?, ?, ?, 1, ?, 0)
                            ON CONFLICT(url) DO UPDATE SET enabled = 1, from_publisher_csv = 0,
                                name = COALESCE(excluded.name, calendars.name),
                                color = COALESCE(excluded.color, calendars.color)
                            RETURNING id""",
                           (url, name or None, color or None, datetime.now().isoformat())).fetchone()
        return row['id']

def _disabled_sources():
    init_db()
    with get_db_connection() as conn:
        urls = conn.execute('SELECT url FROM calendars WHERE enabled = 0').fetchall()
    return {hashlib.sha1(row['url'].encode()).hexdigest()[:8] for row in urls if row['url']}


def list_calendar_urls():
    with get_db_connection() as conn:
        cur = conn.cursor()
        # include building, room, upn and email_address so callers can access metadata
        cur.execute('SELECT id, url, name, color, enabled, created_at, last_fetched, building, room, email_address FROM calendars ORDER BY id')
        return [dict(row) for row in cur.fetchall()]

def add_extracurricular_db(ev: dict):
    with get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute('''INSERT INTO extracurricular_events (title, organizer, date, time, location, category, description, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
                    (ev.get('title'), ev.get('organizer'), ev.get('date'), ev.get('time'), ev.get('location'), ev.get('category'), ev.get('description'), ev.get('created_at')))
        conn.commit()
        return cur.lastrowid

def add_manual_event_db(ev: dict):
    with get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute('''INSERT INTO manual_events (start, end, title, location, raw, created_at)
                       VALUES (?, ?, ?, ?, ?, ?)''',
                    (ev.get('start'), ev.get('end'), ev.get('title'), ev.get('location'), json.dumps(ev.get('raw') or {}), ev.get('created_at')))
        conn.commit()
        return cur.lastrowid

def list_manual_events_db():
    with get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute('SELECT * FROM manual_events ORDER BY start')
        rows = [dict(r) for r in cur.fetchall()]
        # parse raw json
        for r in rows:
            try:
                r['raw'] = json.loads(r.get('raw') or '{}')
            except Exception:
                r['raw'] = {}
        return rows

def list_extracurricular_db():
    with get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute('SELECT * FROM extracurricular_events ORDER BY date, time, id')
        return [dict(row) for row in cur.fetchall()]

def delete_extracurricular_db(ev_id: int):
    with get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute('DELETE FROM extracurricular_events WHERE id = ?', (ev_id,))
        conn.commit()


def _remove_calendar_snapshots(out_dir, removed):
    for source in removed:
        (out_dir / f'events_{source}.json').unlink(missing_ok=True)
        (out_dir / f'extract_{source}.stdout.txt').unlink(missing_ok=True)
        (out_dir / f'extract_{source}.stderr.txt').unlink(missing_ok=True)
    # The schedule builder can fall back to the legacy file when the last
    # per-calendar snapshot disappears.
    legacy = out_dir / 'events.json'
    if removed and legacy.exists():
        update_json(legacy, lambda events: [ev for ev in events if ev.get('source') not in removed],
                    default=[])


def _invalidate_calendar_caches():
    with _file_cache_lock:
        _file_cache.clear()
    with _fp_cache_lock:
        _fp_cache['ts'] = 0


def delete_manual_db(man_id: int):
    with get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute('DELETE FROM manual_events WHERE id = ?', (man_id,))
        conn.commit()


def _run_extractors_parallel(entries) -> int:
    """Run _run_extractor_for_url for many calendars with bounded concurrency.

    allSettled semantics: every calendar is attempted; one failure never
    aborts the batch. Returns the number of calendars that succeeded.
    A summary (incl. failed calendar names) is appended to the extractor log.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed
    concurrency = max(1, int(os.environ.get('ICS_CONCURRENCY', '8')))
    succeeded = 0
    failed_names = []

    def _one(entry):
        u, name = entry[0], entry[1]
        html_fallback = entry[2] if len(entry) >= 3 else None
        try:
            return (name or u, _run_extractor_for_url(u, name, html_url=html_fallback))
        except Exception as e:
            app.logger.warning('extractor crashed for %s: %s', name or u, e)
            return (name or u, 1)

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = [pool.submit(_one, e) for e in entries]
        for fut in as_completed(futures):
            try:
                name, rc = fut.result()
            except Exception:
                continue
            if rc == 0:
                succeeded += 1
            else:
                failed_names.append(name)

    try:
        ts = datetime.now().isoformat()
        ll = extractor_state.setdefault('log', [])
        msg = (f"{ts} - BATCH SUMMARY: {succeeded}/{len(entries)} calendars fetched OK")
        if failed_names:
            msg += f"; failed: {', '.join(failed_names[:15])}" + (' …' if len(failed_names) > 15 else '')
        ll.append(msg)
        app.logger.info(msg)
        if len(ll) > 5000:
            del ll[0:len(ll)-5000]
    except Exception:
        pass
    return succeeded


def _launch_full_extraction(failed_only=False):
    """Detach imports from request lifetime and reap children while this worker lives."""
    base = pathlib.Path(__file__).parent.resolve()
    out_dir = base / 'playwright_captures'
    out_dir.mkdir(exist_ok=True)
    with (out_dir / 'extract_stdout.txt').open('a', encoding='utf-8') as stdout, (out_dir / 'extract_stderr.txt').open('a', encoding='utf-8') as stderr:
        command = [sys.executable, '-u', str(base / 'tools/run_full_extraction.py')]
        if failed_only:
            command.append('--failed-only')
        process = subprocess.Popen(command,
                                   cwd=base, stdout=stdout, stderr=stderr,
                                   start_new_session=True, close_fds=True)
    extractor_state.update(running=True, detached_pid=process.pid,
                           last_started=datetime.utcnow().isoformat())
    pidfile = out_dir / 'extract_detached.pid'
    pidfile.write_text(str(process.pid), encoding='utf-8')
    def reap():
        result = process.wait()
        if extractor_state.get('detached_pid') == process.pid:
            extractor_state.update(running=False, last_rc=result)
        try:
            if pidfile.read_text(encoding='utf-8').strip() == str(process.pid):
                pidfile.unlink(missing_ok=True)
        except FileNotFoundError:
            pass
    threading.Thread(target=reap, daemon=True).start()


def _run_extractor_background():
    """Use the canonical process-safe import pipeline for every full refresh."""
    if not _periodic_lock.acquire(blocking=False):
        return
    out_dir = pathlib.Path('playwright_captures')
    out_dir.mkdir(exist_ok=True)
    extractor_state.update(running=True, last_started=datetime.utcnow().isoformat(),
                           progress_message='Import running')
    try:
        with (out_dir / 'extract_stdout.txt').open('a', encoding='utf-8') as stdout, (out_dir / 'extract_stderr.txt').open('a', encoding='utf-8') as stderr:
            result = subprocess.run([sys.executable, 'tools/run_full_extraction.py'],
                                    stdout=stdout, stderr=stderr, timeout=7200)
        extractor_state['last_rc'] = result.returncode
    except Exception:
        app.logger.exception('Full calendar import failed')
        extractor_state['last_rc'] = 1
    finally:
        extractor_state['running'] = False
        extractor_state['progress_message'] = 'Import finished' if extractor_state.get('last_rc') == 0 else 'Import failed; previous snapshots retained'
        _periodic_lock.release()


def _run_single_calendar_import(url, calendar_name=None):
    extractor_state['running'] = True
    try:
        extractor_state['last_rc'] = _run_extractor_for_url(url, calendar_name)
    finally:
        extractor_state['running'] = False


def _run_extractor_for_url(url: str, calendar_name: str = None, html_url: str = None) -> int:
    validate_calendar_url(url)
    if html_url:
        validate_calendar_url(html_url)
    h = hashlib.sha1(url.encode('utf-8')).hexdigest()[:8]
    with file_lock(pathlib.Path('playwright_captures') / f'.calendar_{h}.lock'):
        init_db()
        with get_db_connection() as conn:
            calendar = conn.execute('SELECT html_url FROM calendars WHERE url = ?', (url,)).fetchone()
        if calendar is None:
            return 1
        html_url = html_url or calendar['html_url']
        from tools.import_status import record_result
        output = pathlib.Path('playwright_captures') / f'events_{h}.json'
        before = output.stat().st_mtime_ns if output.exists() else None
        try:
            result = _extract_calendar_url(url, calendar_name, html_url)
            updated = output.exists() and output.stat().st_mtime_ns != before
            data = json.loads(output.read_text()) if updated else None
            success = result == 0 and isinstance(data, list)
            record_result(output.parent, {'url': url}, success, len(data) if success else None)
            return result
        except Exception:
            record_result(output.parent, {'url': url}, False)
            raise


def _extract_calendar_url(url: str, calendar_name: str = None, html_url: str = None) -> int:
    """Run the extractor script for a specific URL (uses CLI arg). Returns returncode.

    Parameters:
        url          – Primary calendar URL (usually ICS).
        calendar_name – Display name for logging.
        html_url     – Optional HTML calendar URL used as Playwright fallback
                       when the ICS URL cannot be rendered in a browser.
    """
    out_dir = pathlib.Path('playwright_captures')
    out_dir.mkdir(exist_ok=True)
    h = hashlib.sha1(url.encode('utf-8')).hexdigest()[:8]
    stdout_path = out_dir / f'extract_{h}.stdout.txt'
    stderr_path = out_dir / f'extract_{h}.stderr.txt'

    # Update progress state and server-side log (so fast transitions are visible)
    extractor_state['current_calendar'] = _display_name_for(url, calendar_name)[:50]
    extractor_state['progress_message'] = f"Extracting events from {_display_name_for(url, calendar_name)}..."
    extractor_state['events_extracted'] = 0
    try:
        ts = datetime.now().isoformat()
        msg = f"{ts} - START: {_display_name_for(url, calendar_name)}"
        # keep a rolling server-side log (larger capacity to support bulk imports)
        ll = extractor_state.setdefault('log', [])
        ll.append(msg)
        # trim to last N entries to avoid unbounded growth (allow large imports)
        LOG_CAP = 5000
        if len(ll) > LOG_CAP:
            del ll[0:len(ll)-LOG_CAP]
    except Exception:
        pass

    # If the URL looks like a direct .ics feed, prefer fetching + parsing it directly
    try:
        url_l = (url or '').lower()
    except Exception:
        url_l = ''
    if '.ics' in url_l or url_l.endswith('.ics'):
        # Try to parse .ics directly (faster and more reliable than Playwright).
        # parse_ics_from_url now goes through tools/ics_fetch.py: timeouts,
        # retries with backoff, RRULE expansion, Europe/Bucharest timezone.
        ics_fetch_ok = False
        parsed = []
        try:
            today_ics = date.today()
            from_d_ics = today_ics - timedelta(days=30)
            to_d_ics = today_ics + timedelta(days=240)
            parsed = parse_ics_from_url(url, verbose=False,
                                        from_date=from_d_ics, to_date=to_d_ics)
            ics_fetch_ok = True
        except Exception as e:
            # Fetch/parse failed after retries — keep any previous events file
            # (graceful fallback) and let the Playwright path try below.
            try:
                ts = datetime.now().isoformat()
                ll = extractor_state.setdefault('log', [])
                ll.append(f"{ts} - ICS FETCH FAILED: {_display_name_for(url, calendar_name)} -> {e}")
                if len(ll) > 5000:
                    del ll[0:len(ll)-5000]
            except Exception:
                pass

        if ics_fetch_ok:
            data = []
            for ev in parsed:
                try:
                    if ev.start:
                        ev_date = ev.start.date() if hasattr(ev.start, 'date') else ev.start
                        if ev_date < from_d_ics or ev_date > to_d_ics:
                            continue
                    data.append({'start': ev.start.isoformat() if ev.start else None,
                                 'end': ev.end.isoformat() if ev.end else None,
                                 'title': ev.title or '',
                                 'location': ev.location or '',
                                 'organizer': getattr(ev, 'organizer', '') or '',
                                 'source': h,
                                 'raw': {}})
                except Exception:
                    continue

            # The fetch succeeded, so the result is authoritative: write the
            # file even when empty so stale events from removed bookings are
            # cleared and zero-event rooms are visible in diagnostics.
            try:
                out_dir = pathlib.Path('playwright_captures')
                out_dir.mkdir(exist_ok=True)
                ev_out = out_dir / f'events_{h}.json'
                atomic_write_json(ev_out, data)
                # update calendar_map.json with full metadata (incl. room)
                try:
                    map_path = out_dir / 'calendar_map.json'
                    cmap = {}
                    if map_path.exists():
                        with open(map_path, 'r', encoding='utf-8') as mf:
                            cmap = json.load(mf)
                    name = None
                    color = None
                    building = None
                    room = None
                    try:
                        init_db()
                        rows = list_calendar_urls()
                        for r in rows:
                            if r.get('url') == url:
                                name = r.get('name')
                                color = r.get('color')
                                building = r.get('building')
                                room = r.get('room')
                                break
                    except Exception:
                        pass
                    update_json(map_path, lambda current: {**current, h: {'url': url, 'name': name or '', 'color': color, 'building': building, 'room': room}})
                except Exception:
                    pass

                extractor_state['events_extracted'] = len(data)
                extractor_state['progress_message'] = f"Parsed {len(data)} events from ICS feed {_display_name_for(url, calendar_name)}"
                ts = datetime.now().isoformat()
                ll = extractor_state.setdefault('log', [])
                ll.append(f"{ts} - ICS PARSE: Parsed {len(data)} events from {_display_name_for(url, calendar_name)}")
                if len(ll) > 5000:
                    del ll[0:len(ll)-5000]
                return 0
            except Exception:
                # fallthrough to running playwright extractor if write failed
                pass

    # Playwright fallback: use the HTML calendar URL when available because the
    # ICS URL is not a renderable web page.  Hash stays based on the primary URL
    # so the events_<hash>.json filename is consistent across approaches.
    pw_url = html_url or url
    cmd = [sys.executable, str(pathlib.Path('tools') / 'extract_published_events.py'), pw_url]
    try:
        # force UTF-8 for child process to avoid Windows cp1252 / OEM codepage problems
        env = os.environ.copy()
        env.setdefault('PYTHONUTF8', '1')
        env.setdefault('PYTHONIOENCODING', 'utf-8')
        # Use a per-URL temp directory so concurrent/overlapping runs don't
        # clobber the shared events.json.
        tmp_out = out_dir / f'_tmp_{h}'
        tmp_out.mkdir(parents=True, exist_ok=True)
        (tmp_out / 'events.json').unlink(missing_ok=True)
        env['EXTRACT_OUTPUT_DIR'] = str(tmp_out)
        env.setdefault('PYTHONIOENCODING', 'utf-8')
        with open(stdout_path, 'w', encoding='utf-8') as out_f, open(stderr_path, 'w', encoding='utf-8') as err_f:
            proc = subprocess.run(cmd, stdout=out_f, stderr=err_f, text=True, env=env, timeout=300)
            rc = proc.returncode
        # collect child process stdout/stderr and push short diagnostic into server-side log
        try:
            try:
                so = stdout_path.read_text(encoding='utf-8')
            except Exception:
                so = ''
            try:
                se = stderr_path.read_text(encoding='utf-8')
            except Exception:
                se = ''
            # keep only tail to avoid huge entries
            def _tail_text(s, chars=2000):
                if not s:
                    return ''
                return s[-chars:]
            ll = extractor_state.setdefault('log', [])
            ts2 = datetime.now().isoformat()
            ll.append(f"{ts2} - SUBPROCESS STDOUT (last {min(2000,len(so))} chars):\n" + _tail_text(so))
            ll.append(f"{ts2} - SUBPROCESS STDERR (last {min(2000,len(se))} chars):\n" + _tail_text(se))
            # trim
            LOG_CAP = 5000
            if len(ll) > LOG_CAP:
                del ll[0:len(ll)-LOG_CAP]
        except Exception:
            pass
    except Exception as e:
        with open(stderr_path, 'a', encoding='utf-8') as err_f:
            err_f.write(str(e))
        rc = 1

    # If extractor produced an events.json in the per-URL temp dir, tag events and move
    try:
        out_dir = pathlib.Path('playwright_captures')
        tmp_out = out_dir / f'_tmp_{h}'
        ev_in = tmp_out / 'events.json'
        if rc == 0 and ev_in.exists():
            ev_out = out_dir / f'events_{h}.json'
            try:
                with open(ev_in, 'r', encoding='utf-8') as f:
                    data = json.load(f)
            except (OSError, ValueError):
                return 1
            if not isinstance(data, list):
                return 1

            # Update progress with event count
            extractor_state['events_extracted'] = len(data)
            extractor_state['progress_message'] = f"Extracted {len(data)} events from {_display_name_for(url, calendar_name)}"

            # Get the color from DB for this calendar
            cal_color = None
            try:
                init_db()
                rows = list_calendar_urls()
                for r in rows:
                    if r.get('url') == url:
                        cal_color = r.get('color')
                        break
            except Exception:
                pass

            # attach source id and color to each event
            for it in data:
                try:
                    it['source'] = h
                    if cal_color:
                        it['color'] = cal_color
                except Exception:
                    pass

            # write per-calendar events file
            try:
                atomic_write_json(ev_out, data)
            except Exception:
                pass

            # update mapping file (hash -> url/name/color)
            try:
                map_path = out_dir / 'calendar_map.json'
                cmap = {}
                if map_path.exists():
                    with open(map_path, 'r', encoding='utf-8') as f:
                        cmap = json.load(f)
                # attempt to get name/color/building/room from DB
                name = None
                color = None
                building = None
                room = None
                try:
                    init_db()
                    rows = list_calendar_urls()
                    for r in rows:
                        if r.get('url') == url:
                            name = r.get('name')
                            color = r.get('color')
                            building = r.get('building')
                            room = r.get('room')
                            break
                except Exception:
                    pass
                update_json(map_path, lambda current: {**current, h: {'url': url, 'name': name or '', 'color': color, 'building': building, 'room': room}})
            except Exception:
                pass

            # remove the temp events.json and clean up temp dir
            try:
                ev_in.unlink()
            except Exception:
                pass
            try:
                import shutil
                shutil.rmtree(tmp_out, ignore_errors=True)
            except Exception:
                pass

    except Exception:
        pass
    # Clean up temp dir even if events.json wasn't produced
    try:
        tmp_cleanup = pathlib.Path('playwright_captures') / f'_tmp_{h}'
        if tmp_cleanup.exists():
            import shutil
            shutil.rmtree(tmp_cleanup, ignore_errors=True)
    except Exception:
        pass

    # append a finish message to the server-side log so UI can show even
    # very quick runs that a client-side poll might miss
    try:
        ts = datetime.now().isoformat()
        cnt = extractor_state.get('events_extracted', 0)
        msg = f"{ts} - DONE: Extracted {cnt} events from {_display_name_for(url, calendar_name)} (rc={rc})"
        ll = extractor_state.setdefault('log', [])
        ll.append(msg)
        LOG_CAP = 5000
        if len(ll) > LOG_CAP:
            del ll[0:len(ll)-LOG_CAP]
    except Exception:
        pass

    return rc


def periodic_fetcher(interval_minutes: int = 60):
    """One leader schedules the same importer used by admin/CLI refreshes."""
    while True:
        periodic_fetch_state.update(running=True, last_run=datetime.utcnow().isoformat())
        try:
            _run_extractor_background()
            if extractor_state.get('last_rc') == 0:
                periodic_fetch_state['last_success'] = datetime.utcnow().isoformat()
        except Exception:
            app.logger.exception('Periodic import failed')
        finally:
            periodic_fetch_state['running'] = False
        time.sleep(interval_minutes * 60)


# Flag to ensure we only start the periodic fetcher once
_periodic_fetcher_started = False
_periodic_fetcher_lock = threading.Lock()

def start_periodic_fetcher_if_needed(interval_minutes: int = 60):
    """Start the periodic fetcher thread if not already started. Safe to call multiple times."""
    global _periodic_fetcher_started
    with _periodic_fetcher_lock:
        if _periodic_fetcher_started:
            return False
        _periodic_fetcher_started = True
    try:
        t = threading.Thread(target=periodic_fetcher, args=(interval_minutes,), daemon=True)
        t.start()
        print(f'Started periodic calendar fetcher (runs every {interval_minutes} minutes)')
        return True
    except Exception as e:
        print(f'Failed to start periodic fetcher: {e}')
        return False


# ── Lazy background-task start ──
# With Gunicorn --preload, threads started at import time in the master
# process are NOT inherited by forked workers. Instead, we use a
# before_request hook that runs once per worker to start the background
# threads (periodic fetcher, daily cleanup).
# IMPORTANT: Only ONE Gunicorn worker should run background tasks (periodic
# fetcher, daily cleanup) to avoid 8× the file-descriptor usage and 8×
# simultaneous extraction runs. We use a file-based lock that persists across
# workers: the first worker to acquire it runs the tasks; all others skip.
_background_tasks_initialized = False
_background_tasks_init_lock = threading.Lock()
_BG_LOCK_PATH = pathlib.Path('playwright_captures') / '.bg_tasks.lock'
# Module-level reference to the lock file descriptor so it is never GC'd /
# closed while the worker process lives.  Without this the fcntl lock would be
# released as soon as the local variable in _init_background_tasks() went out
# of scope, allowing a second worker to acquire the lock.
_bg_lock_fd = None  # type: ignore
_bg_next_attempt = 0.0


def _init_background_tasks():
    """Start background threads once per process, but only in ONE worker.

    Uses a file-based lock so that among 8 Gunicorn workers, only the first
    one to acquire the lock starts periodic_fetcher and daily_cleanup.
    Other workers skip background tasks entirely.
    """
    global _background_tasks_initialized, _bg_lock_fd, _bg_next_attempt
    if _background_tasks_initialized:
        return
    with _background_tasks_init_lock:
        if _background_tasks_initialized or time.monotonic() < _bg_next_attempt:
            return
        _bg_next_attempt = time.monotonic() + 30

    if os.environ.get('DISABLE_BACKGROUND_TASKS') == '1':
        _background_tasks_initialized = True
        return

    # Try to acquire a file-based lock (non-blocking).
    # Only the first worker to succeed will start the background threads.
    try:
        _BG_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        import fcntl
        fd = open(_BG_LOCK_PATH, 'w')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, IOError):
            # Another worker already holds the lock — skip bg tasks in this worker
            fd.close()
            return
        # Store in module-level variable so the fd (and its lock) survive
        # for the lifetime of this worker process.
        _bg_lock_fd = fd
        _bg_lock_fd.write(str(os.getpid()))
        _bg_lock_fd.flush()
    except Exception:
        app.logger.exception('Cannot acquire background-task lock; skipping startup')
        return

    _background_tasks_initialized = True
    app.logger.info('This worker (pid=%d) owns background tasks', os.getpid())
    start_periodic_fetcher_if_needed(60)
    start_daily_cleanup_if_needed()


@app.before_request
def validate_admin_inputs():
    if request.method == 'POST' and request.path in {
        '/admin/set_calendar_url', '/admin/import_calendar',
        '/admin/update_calendar', '/admin/update_calendar_color',
    }:
        if not check_admin_auth():
            return None
        for field in ('color', 'calendar_color'):
            value = request.form.get(field)
            if value and not re.fullmatch(r'#[0-9a-fA-F]{6}', value):
                return jsonify({'error': 'Colors must use #RRGGBB.'}), 400


@app.before_request
def _ensure_background_tasks():
    """Lazily start background tasks on first request in each worker."""
    _init_background_tasks()


# ----------------- Daily DB cleanup -----------------
_daily_cleanup_started = False
_daily_cleanup_lock = threading.Lock()


def cleanup_old_events(cutoff_days: int = 60, base_dir: str | pathlib.Path | None = None):
    """Delete events older than cutoff_days from the database and purge lightweight file caches.

    Returns a dict with counts of deleted rows for each table and files.
    """
    init_db()
    cutoff_date = date.today() - timedelta(days=cutoff_days)
    deleted_manual = 0
    deleted_extra = 0
    removed_from_file = 0

    # Clean manual_events by parsing their start timestamps
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute('SELECT id, start FROM manual_events')
            rows = cur.fetchall()
            ids_to_delete = []
            for r in rows:
                sid = r['start'] if r and 'start' in r.keys() else None
                if not sid:
                    continue
                try:
                    # Prefer built-in ISO parser, fallback to dateutil
                    try:
                        dt = datetime.fromisoformat(sid)
                    except Exception:
                        from dateutil import parser as dtparser
                        dt = dtparser.parse(sid)
                    if dt.date() < cutoff_date:
                        ids_to_delete.append(r['id'])
                except Exception:
                    # skip unparsable rows
                    continue
            for mid in ids_to_delete:
                cur.execute('DELETE FROM manual_events WHERE id = ?', (mid,))
            deleted_manual = len(ids_to_delete)
            conn.commit()
    except Exception:
        deleted_manual = 0

    # Clean extracurricular_events by date field
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute('SELECT id, date FROM extracurricular_events')
            rows = cur.fetchall()
            ids_to_delete = []
            for r in rows:
                dstr = r['date'] if r and 'date' in r.keys() else None
                if not dstr:
                    continue
                try:
                    try:
                        d = date.fromisoformat(dstr)
                    except Exception:
                        from dateutil import parser as dtparser
                        d = dtparser.parse(dstr).date()
                    if d < cutoff_date:
                        ids_to_delete.append(r['id'])
                except Exception:
                    continue
            for eid in ids_to_delete:
                cur.execute('DELETE FROM extracurricular_events WHERE id = ?', (eid,))
            deleted_extra = len(ids_to_delete)
            conn.commit()
    except Exception:
        deleted_extra = 0

    # Also attempt to prune playwright_captures/events.json (file-backed manual events)
    try:
        if base_dir:
            base = pathlib.Path(base_dir)
        else:
            base = pathlib.Path('.')
        evfile = base / 'playwright_captures' / 'events.json'
        if evfile.exists():
            with open(evfile, 'r', encoding='utf-8') as f:
                items = json.load(f)
            kept = []
            for it in items:
                s = it.get('start')
                if not s:
                    kept.append(it)
                    continue
                try:
                    try:
                        dt = datetime.fromisoformat(s)
                    except Exception:
                        from dateutil import parser as dtparser
                        dt = dtparser.parse(s)
                    if dt.date() < cutoff_date:
                        removed_from_file += 1
                        continue
                    kept.append(it)
                except Exception:
                    kept.append(it)
            # overwrite file if we removed anything
            if removed_from_file > 0:
                evfile.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_json(evfile, kept)
    except Exception:
        removed_from_file = 0

    # Also prune old events WITHIN per-calendar files (events_<hash>.json).
    # These files are rewritten on each extraction so their mtime is always
    # recent, but they may accumulate events outside the ±60 day window.
    calendar_events_pruned = 0
    calendar_files_removed = 0
    try:
        captures_dir = base / 'playwright_captures'
        if captures_dir.exists() and captures_dir.is_dir():
            for p in captures_dir.glob('events_*.json'):
                # skip staging temp files
                if p.name.endswith('.tmp.json'):
                    continue
                with file_lock(captures_dir / f'.calendar_{p.stem.removeprefix("events_")}.lock'):
                    try:
                        with open(p, 'r', encoding='utf-8') as f:
                            items = json.load(f)
                        if not isinstance(items, list):
                            continue
                        kept = []
                        for ev in items:
                            s = ev.get('start')
                            if not s:
                                kept.append(ev)
                                continue
                            try:
                                try:
                                    dt = datetime.fromisoformat(s)
                                except Exception:
                                    from dateutil import parser as dtparser
                                    dt = dtparser.parse(s)
                                d = dt.date()
                                if d < cutoff_date:
                                    calendar_events_pruned += 1
                                    continue
                                kept.append(ev)
                            except Exception:
                                kept.append(ev)
                        if len(kept) < len(items):
                            if kept:
                                atomic_write_json(p, kept)
                            else:
                                # no events left — remove the file entirely
                                p.unlink()
                                calendar_files_removed += 1
                    except Exception:
                        continue
    except Exception:
        calendar_events_pruned = 0

    return {
        'manual_deleted': deleted_manual,
        'extracurricular_deleted': deleted_extra,
        'file_removed': removed_from_file,
        'calendar_events_pruned': calendar_events_pruned,
        'calendar_files_removed': calendar_files_removed,
        'cutoff_date': cutoff_date.isoformat(),
    }


def read_rooms_publisher_csv(*, include_disabled=False):
    """Return (url, name, html_url) tuples from the publisher CSV in file order.

    Prefer the ICS column (index 5) then the HTML column (index 4). If a header
    row is present (contains 'Published' or 'Nume_Sala'), it will be skipped.
    Returns an empty list if CSV not found or parse fails.
    """
    csv_filename = 'Rooms_PUBLISHER_HTML-ICS(in).csv'
    csv_candidates = [pathlib.Path(__file__).parent / 'config' / csv_filename,
                      pathlib.Path(__file__).parent / csv_filename,
                      pathlib.Path(csv_filename)]
    csv_path = None
    for p in csv_candidates:
        try:
            if p.exists():
                csv_path = p
                break
        except Exception:
            continue
    if not csv_path:
        return []

    import re

    def _format_email_to_name(email: str) -> str:
        """Turn publisher email local-part into a human-friendly display name.

        Examples:
          utcn_room_airi_obs_525@campus.utcluj.ro -> "UTCN AIRI OBS 525"
        """
        if not email:
            return ''
        try:
            local = email.split('@', 1)[0]
        except Exception:
            local = email
        # split on non-alnum separators (usually underscores)
        parts = re.split(r'[^0-9A-Za-z]+', local)
        parts = [p for p in parts if p]
        # remove common filler token 'room'
        parts = [p for p in parts if p.lower() != 'room']
        if not parts:
            return local
        out_parts = []
        for i, p in enumerate(parts):
            if p.isdigit():
                out_parts.append(p)
            else:
                # prefer full uppercase for short tokens like 'utcn', 'obs', 'aiei'
                out_parts.append(p.upper())
        return ' '.join(out_parts)

    out = []
    try:
        with open(csv_path, 'r', encoding='utf-8') as f:
            rdr = csv.reader(f)
            first = True
            for row in rdr:
                if first:
                    first = False
                    # skip header-like first row
                    hdr = '|'.join(row).lower()
                    if 'published' in hdr or 'nume_sala' in hdr or 'publishedcalendarurl' in hdr:
                        continue
                if not row or len(row) < 6:
                    continue
                # Prefer a display name derived from the publisher email (col 1).
                # Fall back to the CSV human name (col 0) if email absent.
                email = (row[1] or '').strip() if len(row) > 1 else ''
                if email:
                    name = _format_email_to_name(email)
                else:
                    name = (row[0] or '').strip()
                html = (row[4] or '').strip() if len(row) > 4 else ''
                ics = (row[5] or '').strip() if len(row) > 5 else ''
                url = ics or html
                if url:
                    # Return (primary_url, display_name, html_url) 3-tuples.
                    # html_url is the HTML calendar URL used as Playwright
                    # fallback when ICS parsing yields no events.
                    html_fallback = html if (html and url != html) else None
                    out.append((url, name, html_fallback))
    except Exception:
        return []
    if include_disabled:
        return out
    disabled = _disabled_sources()
    return [entry for entry in out if hashlib.sha1(entry[0].encode()).hexdigest()[:8] not in disabled]


def read_rooms_publisher_csv_map():
    """Return a dict mapping normalized calendar URL -> publisher email address.

    Normalization: strip trailing slashes and lowercase. Returns empty dict if
    CSV not found or parse fails. This mirrors the candidate search used by
    read_rooms_publisher_csv().
    """
    csv_filename = 'Rooms_PUBLISHER_HTML-ICS(in).csv'
    csv_candidates = [pathlib.Path(__file__).parent / 'config' / csv_filename,
                      pathlib.Path(__file__).parent / csv_filename,
                      pathlib.Path(csv_filename)]
    csv_path = None
    for p in csv_candidates:
        try:
            if p.exists():
                csv_path = p
                break
        except Exception:
            continue
    if not csv_path:
        return {}

    out = {}
    try:
        with open(csv_path, 'r', encoding='utf-8') as f:
            rdr = csv.reader(f)
            first = True
            for row in rdr:
                if first:
                    first = False
                    hdr = '|'.join(row).lower()
                    if 'published' in hdr or 'nume_sala' in hdr or 'publishedcalendarurl' in hdr:
                        continue
                if not row or len(row) < 6:
                    continue
                email = (row[1] or '').strip()
                html = (row[4] or '').strip() if len(row) > 4 else ''
                ics = (row[5] or '').strip() if len(row) > 5 else ''
                for u in (html, ics):
                    if not u:
                        continue
                    key = u.strip().rstrip('/').lower()
                    out[key] = email
    except Exception:
        return {}
    return out


def _daily_cleanup_loop(cutoff_days: int = 60):
    """Run cleanup at local midnight every day."""
    while True:
        now = datetime.now()
        # next local midnight (+5 seconds safe margin)
        next_mid = (now + timedelta(days=1)).replace(hour=0, minute=0, second=5, microsecond=0)
        sleep_for = (next_mid - now).total_seconds()
        if sleep_for > 0:
            time.sleep(sleep_for)
        try:
            res = cleanup_old_events(cutoff_days=cutoff_days)
            print(f"Daily cleanup executed: {res}")
        except Exception as e:
            print(f"Daily cleanup failed: {e}")



def start_daily_cleanup_if_needed(cutoff_days: int = 60):
    """Start the daily cleanup thread once."""
    global _daily_cleanup_started
    with _daily_cleanup_lock:
        if _daily_cleanup_started:
            return False
        _daily_cleanup_started = True
    try:
        t = threading.Thread(target=_daily_cleanup_loop, args=(cutoff_days,), daemon=True)
        t.start()
        print(f"Started daily DB cleanup thread (removes events older than {cutoff_days} days)")
        return True
    except Exception as e:
        print(f"Failed to start daily cleanup: {e}")
        return False


# NOTE: Background tasks (periodic fetcher + daily cleanup) are started
# lazily via the @app.before_request hook (_ensure_background_tasks) so
# they survive Gunicorn --preload forking. Do NOT start them at import time.


# OLD FRONTEND ROUTE - DISABLED (use /app for React SPA)
# @app.route('/schedule', methods=['GET', 'POST'])
# def schedule_view(): ... (removed - old Jinja frontend)


@app.route('/calendars.json')
def calendars_json():
    """Return the calendar map with source hashes, names, and colors from DB."""
    try:
        init_db()
        calendars = list_calendar_urls()
        result = {}
        from tools.import_status import read_status
        statuses = read_status()
        for cal in calendars:
            url = cal.get('url', '')
            # Calculate hash the same way as in _run_extractor_for_url (SHA1, not MD5)
            url_hash = hashlib.sha1(url.encode('utf-8')).hexdigest()[:8]
            result[url_hash] = {
                'name': cal.get('name') or f"Calendar {cal.get('id')}",
                'color': cal.get('color'),
                'building': cal.get('building') or None,
                'room': cal.get('room') or None,
                'enabled': cal.get('enabled'),
                'freshness': {k: v for k, v in statuses.get(url_hash, {}).items()
                              if k in ('status', 'checked_at', 'last_success', 'window')}
            }
        return jsonify(result)
    except Exception:
        pass
    return jsonify({})


_normalized_events_lock = threading.Lock()
_normalized_events_cache = None
_EMPTY_CALENDAR_MAP = {}


def _normalized_schedule_events(schedule, _cmap_for_events):
    global _normalized_events_cache
    with _normalized_events_lock:
        cached = _normalized_events_cache
        if cached and cached[0] is schedule and cached[1] is _cmap_for_events:
            return cached[2]
        events = _build_normalized_schedule_events(schedule, _cmap_for_events)
        _normalized_events_cache = (schedule, _cmap_for_events, events)
        return events


def _build_normalized_schedule_events(schedule, _cmap_for_events):
    from tools.event_parser import parse_event
    from tools.title_parser import calendar_title_fields, parse_calendar_title
    events = {}
    for room, days in schedule.items():
        for day, evs in days.items():
            for e in evs:
                start = e.get('start')
                end = e.get('end')
                title = e.get('title') or ''
                location = e.get('location') or ''

                # Prefer structured fields stored at schedule-build time
                # (tools/build_schedule_by_room.py + tools/title_parser.py).
                # Re-parse with the legacy event parser only when the stored
                # data predates the structured pipeline.
                parsed_subject = e.get('subject') or ''
                parsed_prof = e.get('professor') or ''
                parsed_building = e.get('building') or ''
                parsed_room = ''
                display_title = e.get('display_title') or title
                parsed_year = e.get('year') or ''
                parsed_group = e.get('group') or ''
                has_structured = bool(e.get('activity_type') or e.get('raw_title'))

                if not has_structured and parse_event:
                    try:
                        parsed = parse_event(e)
                        parsed_subject = parsed.get('subject', '') or parsed_subject
                        parsed_prof = parsed.get('professor', '') or parsed_prof
                        parsed_building = parsed.get('building', '') or parsed_building
                        parsed_room = parsed.get('room', '')
                        display_title = parsed.get('display_title', '') or title
                        parsed_year = parsed.get('year', '') or parsed_year
                        parsed_group = parsed.get('group', '') or parsed_group
                    except Exception:
                        pass

                # Fallback to existing data if parser didn't find anything
                subject = parsed_subject or (e.get('subject') or '')
                prof = parsed_prof or (e.get('professor') or '')
                building = parsed_building or ''
                room_parsed = room or parsed_room

                ev = {
                    'title': title,
                    'display_title': display_title,
                    'raw_title': e.get('raw_title') or title,
                    'start': start,
                    'end': end,
                    'room': room_parsed or room,
                    'building': building,
                    'subject': subject,
                    'activity_type': e.get('activity_type') or '',
                    'professor': prof,
                    'location': location,
                    'color': None,
                    'source': e.get('source') if isinstance(e, dict) else None,
                    'calendar_name': None,
                    'year': parsed_year,
                    'group': parsed_group,
                    'group_display': parsed_group or '',
                    'parse_warnings': e.get('parse_warnings') or None,
                    'reservation': e.get('reservation', False),
                    'organizer': (e.get('organizer') or '') if e.get('reservation') else '',
                }
                if 'reservation' not in e:
                    meta = _cmap_for_events.get(e.get('source'))
                    fields = calendar_title_fields(parse_calendar_title(e, meta))
                    if fields:
                        if not fields['professor'] and not fields['reservation']:
                            fields['professor'] = prof
                        ev.update(fields, title=fields['display_title'], group_display=fields['group'])
                # resolve color and calendar_name from merged metadata or calendar_map
                try:
                    # if schedule already had a color (merged), preserve it
                    if isinstance(e, dict) and e.get('color'):
                        ev['color'] = e.get('color')

                    src = ev.get('source')
                    if src and src in _cmap_for_events:
                        meta = _cmap_for_events.get(src) or {}
                        if meta.get('color') and not ev['color']:
                            ev['color'] = meta.get('color')
                        if meta.get('name'):
                            ev['calendar_name'] = meta.get('name')
                except Exception:
                    # ignore any errors resolving calendar metadata
                    pass

                # Try to parse group/year from calendar_name or title if parser didn't find it
                try:
                    from tools.event_parser import parse_group_from_string
                    if not ev['reservation'] and not ev.get('year') and not ev.get('group'):
                        sample = ev.get('calendar_name') or ev.get('title') or ''
                        grp = parse_group_from_string(sample)
                        if grp and isinstance(grp, dict):
                            ev['year'] = grp.get('year', '')
                            ev['group'] = grp.get('group', '')
                            ev['group_display'] = grp.get('display', '')
                except Exception:
                    pass

                events.setdefault(day, []).append(ev)

    return events


@app.route('/events.json')
def events_json(*, schedule_snapshot=None, for_availability=False):
    """Return flattened events for FullCalendar or API clients.

    Query params: from, to, subject, professor
    Always fetches and stores events for the next 2 months by default.
    """
    from tools.title_parser import calendar_title_fields, parse_calendar_title

    # Import the event parser
    try:
        from tools.event_parser import parse_event, parse_title, parse_location
    except ImportError:
        parse_event = None
        parse_title = None
        parse_location = None
    from_s = request.values.get('from')
    to_s = request.values.get('to')
    subject_filter = (request.values.get('subject') or '').strip().lower()
    professor_filter = (request.values.get('professor') or '').strip().lower()
    room_filter = (request.values.get('room') or '').strip().lower()
    group_filter = (request.values.get('group') or '').strip().lower()
    today = date.today()

    # Always ensure we have an extended window of events stored (full semester)
    default_future = today + timedelta(days=240)

    try:
        from_date = date.fromisoformat(from_s) if from_s else today
    except Exception:
        from_date = today
    try:
        to_date = date.fromisoformat(to_s) if to_s else default_future
    except Exception:
        to_date = default_future

    if to_date < from_date:
        return jsonify({'error': 'to must be on or after from'}), 400

    # Availability reuses the snapshot already validated under its import lock.
    schedule = schedule_snapshot
    if schedule is None:
        try:
            jpath, cpath = ensure_schedule(from_date, to_date)
        except Exception as exc:
            # No schedule available yet - return empty array (not 500 error)
            app.logger.warning('ensure_schedule failed: %s', exc)
            return jsonify([])

        if not jpath or not os.path.exists(jpath):
            app.logger.warning('schedule file missing after ensure_schedule: %s', jpath)
            return jsonify([])

        # Use cached schedule data to avoid re-reading JSON on every request.
        schedule = _read_json_cached(str(jpath))
    if not isinstance(schedule, dict):
        return jsonify([])

    # Load calendar_map once (not per-event) using cached reader
    _cmap_for_events = _read_json_cached(
        str(pathlib.Path('playwright_captures') / 'calendar_map.json')
    ) or _EMPTY_CALENDAR_MAP

    has_date_filter = bool(from_s or to_s)
    events = []
    for day, day_events in _normalized_schedule_events(schedule, _cmap_for_events).items():
        if not for_availability and has_date_filter and not (from_date.isoformat() <= day <= to_date.isoformat()):
            continue
        events.extend(day_events)

    # Append manual admin events from DB
    try:
        init_db()
        manual = list_manual_events_db()
        from dateutil import parser as dtparser
        for me in manual:
            try:
                if not me.get('start'):
                    continue
                start_dt = me.get('start')
                # filter by range (string ISO)
                try:
                    d = dtparser.parse(start_dt).date()
                except Exception:
                    continue
                if not for_availability and has_date_filter and (d < from_date or d > to_date):
                    continue
                ev_obj = {
                    'title': me.get('title'),
                    'display_title': me.get('title'),
                    'start': me.get('start'),
                    'end': me.get('end'),
                    'room': me.get('location') or '',
                    'subject': '',
                    'professor': '',
                    'location': me.get('location') or '',
                    'color': '#004080',
                    'manual': True,
                }
                fields = calendar_title_fields(parse_calendar_title(me))
                if fields:
                    ev_obj.update(fields, title=fields['display_title'], raw_title=me.get('title'))
                events.append(ev_obj)
            except Exception:
                continue
    except Exception:
        if for_availability:
            raise

    # Append extracurricular events from DB so they appear in the calendar with a distinct color
    try:
        init_db()
        extra_events = list_extracurricular_db()
        from dateutil import parser as dtparser
        for xe in extra_events:
            d = xe.get('date')
            if not d:
                continue
            try:
                ev_date = dtparser.parse(d).date()
            except Exception:
                continue
            if not for_availability and has_date_filter and (ev_date < from_date or ev_date > to_date):
                continue
            time_s = (xe.get('time') or '').strip()
            if time_s:
                start_iso = f"{ev_date.isoformat()}T{time_s}:00"
            else:
                start_iso = ev_date.isoformat()
            try:
                from tools.event_parser import parse_title
                parsed = parse_title(xe.get('title', '') or '')
                disp = parsed.display_title
                subj = parsed.subject
            except Exception:
                disp = xe.get('title')
                subj = ''
            ev_obj = {
                'title': xe.get('title'),
                'display_title': disp,
                'start': start_iso,
                'end': None,
                'room': xe.get('location') or '',
                'subject': subj,
                'professor': xe.get('organizer') or '',
                'location': xe.get('location') or '',
                'color': '#7c3aed',  # purple for extracurricular
                'extracurricular': True,
            }
            events.append(ev_obj)
    except Exception:
        if for_availability:
            raise

    disabled_sources = _disabled_sources()

    def matches(ev):
        if ev.get('source') in disabled_sources:
            return False
        if for_availability:
            # Keep overnight/multi-day bookings and allow for timezone offsets.
            # The browser applies the exact interval; malformed times stay visible
            # so they cannot incorrectly establish a free room.
            try:
                start_dt = dtparser.parse(ev['start'])
                end_dt = dtparser.parse(ev['end'])
                if end_dt > start_dt:
                    return (start_dt.date() <= to_date + timedelta(days=1)
                            and end_dt.date() >= from_date - timedelta(days=1))
            except (ValueError, TypeError, KeyError, OverflowError):
                pass
            return True
        subject = ' '.join(str(ev.get(k) or '') for k in ('title', 'subject', 'display_title', 'activity_type')).lower()
        return (not subject_filter or subject_filter in subject) and (
            not professor_filter or professor_filter in str(ev.get('professor') or '').lower()) and (
            not room_filter or room_filter in str(ev.get('room') or '').lower()) and (
            not group_filter or group_filter in str(ev.get('group') or '').lower())
    return jsonify([ev for ev in events if matches(ev)])


@app.route('/availability-data.json')
def availability_data():
    from tools.storage import file_lock
    with file_lock(pathlib.Path('playwright_captures/.full_extraction.lock'), blocking=False) as available:
        if not available:
            return jsonify({'error': 'Import in progress; availability is not yet verified.'}), 503
        return _availability_data()


def _availability_data():
    """Availability must fail closed when the schedule cannot be read."""
    try:
        start = date.fromisoformat(request.args.get('from', ''))
        end = date.fromisoformat(request.args.get('to', ''))
        if end < start or (end - start).days > 7:
            raise ValueError()
    except ValueError:
        return jsonify({'error': 'Choose a valid interval of at most seven days.'}), 400
    try:
        path, _ = ensure_schedule(start, end)
        schedule = _read_json_cached(str(path)) if path else None
        if not isinstance(schedule, dict):
            raise ValueError('No complete schedule available')
        events = events_json(schedule_snapshot=schedule, for_availability=True).get_json()
    except Exception:
        return jsonify({'error': 'Schedule unavailable; room availability is unknown.'}), 503
    return jsonify({'events': events, 'calendars': calendars_json().get_json()})


@app.route('/export_room')
@require_admin
def export_room():
    """Render a printable timetable for a single room and optionally export to PDF/PNG.

    Query params: room (required), from, to, format=pdf|png
    """
    room = (request.values.get('room') or '').strip()
    if not room:
        return "Missing 'room' parameter", 400

    from_s = request.values.get('from')
    to_s = request.values.get('to')
    today = date.today()
    try:
        from_date = date.fromisoformat(from_s) if from_s else today
    except Exception:
        from_date = today
    try:
        to_date = date.fromisoformat(to_s) if to_s else from_date + timedelta(days=6)
    except Exception:
        to_date = from_date + timedelta(days=6)

    try:
        jpath, cpath = ensure_schedule(from_date, to_date)
    except Exception as e:
        return f'Failed to build schedule: {e}', 500

    with open(jpath, 'r', encoding='utf-8') as f:
        schedule = json.load(f)

    # collect events for room
    events = []
    for r, days in schedule.items():
        if r.lower() != room.lower():
            continue
        for day, evs in days.items():
            try:
                day_date = date.fromisoformat(day)
            except Exception:
                continue
            if day_date < from_date or day_date > to_date:
                continue
            for e in evs:
                events.append({
                    'date': day,
                    'start': e.get('start'),
                    'end': e.get('end'),
                    'title': e.get('title'),
                    'subject': e.get('subject'),
                    'professor': e.get('professor') or '',
                    'organizer': e.get('organizer') or '',
                    'location': e.get('location') or '',
                })

    # sort events by date and start time
    events.sort(key=lambda x: (x['date'], x.get('start') or ''))

    html = render_template('room_print.html', room=room, events=events, from_date=from_date, to_date=to_date)

    fmt = (request.values.get('format') or 'pdf').lower()
    if fmt == 'html':
        return html
    if fmt not in ('pdf', 'png', 'jpg', 'jpeg'):
        return 'Unsupported format', 400
    if (to_date - from_date).days > 31 or to_date < from_date:
        return 'Export range must be ordered and at most 31 days.', 400
    from io import BytesIO
    from werkzeug.utils import secure_filename
    with file_lock(pathlib.Path('playwright_captures') / '.export.lock', blocking=False) as acquired:
        if not acquired:
            return 'Another export is being rendered. Try again shortly.', 429
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                try:
                    page = browser.new_page(java_script_enabled=False)
                    page.route('**/*', lambda route: route.abort())
                    page.set_content(html, wait_until='domcontentloaded', timeout=15000)
                    if fmt == 'pdf':
                        content = page.pdf(format='A4', print_background=True)
                        suffix = 'pdf'
                    else:
                        suffix = 'jpeg' if fmt in ('jpg', 'jpeg') else 'png'
                        content = page.screenshot(type=suffix, full_page=True)
                finally:
                    browser.close()
        except Exception:
            app.logger.exception('Room export failed')
            return 'Could not render room export.', 500
    filename = secure_filename(f'{room}_{from_date}_{to_date}.{suffix}')
    return send_file(BytesIO(content), as_attachment=True, download_name=filename,
                     mimetype='application/pdf' if suffix == 'pdf' else f'image/{suffix}')


@app.route('/generate_events', methods=['POST'])
@require_admin
def generate_events():
    """Run the extractor script as a subprocess and show its output as diagnostics.

    This will call `tools/extract_published_events.py` using the same Python executable.
    """
    # Start extractor in background thread and return immediately with JSON
    script = pathlib.Path('tools') / 'extract_published_events.py'
    if not script.exists():
        return jsonify({'error': 'Extractor script not found: tools/extract_published_events.py'}), 404

    # If already running, return status
    if extractor_state.get('running'):
        return jsonify({'started': False, 'message': 'Extractor already running'}), 200

    # spawn background thread
    t = threading.Thread(target=_run_extractor_background, daemon=True)
    t.start()
    return jsonify({'started': True, 'message': 'Extractor started'}), 202


def _read_log_tail(path, limit=2000):
    try:
        with open(path, 'rb') as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - limit))
            return handle.read(limit).decode('utf-8', errors='replace')
    except (OSError, TypeError):
        return ''


@app.route('/generate_status')
@require_admin
def generate_status():
    """Return current extractor status and small tails of logs."""
    state = dict(extractor_state)
    state['stdout_tail'] = _read_log_tail(state.get('stdout_path'), 300)
    state['stderr_tail'] = _read_log_tail(state.get('stderr_path'), 300)
    return jsonify(state)


@app.route('/download/<path:filename>')
@require_admin
def download_file(filename: str):
    # Export allowlist: never expose repository files, databases, or credentials.
    allowed = {'schedule_by_room.json', 'schedule_by_room.csv', 'calendar_full.ics'}
    if filename == 'Rooms_PUBLISHER_HTML-ICS(in).csv':
        root = (pathlib.Path(__file__).parent / 'config').resolve()
        path = (root / filename).resolve()
        if path.parent != root or not path.is_file():
            return 'Not found', 404
        return send_file(path, as_attachment=True, download_name=filename)
    if filename not in allowed:
        return 'Not found', 404
    root = pathlib.Path('playwright_captures').resolve()
    path = (root / filename).resolve()
    if path.parent != root or not path.is_file():
        return 'Not found', 404
    return send_file(path, as_attachment=True, download_name=filename)


@app.route('/__last_response')
@require_admin
def last_response():
    path = 'last_ics_response.html'
    if os.path.exists(path):
        return send_file(path, as_attachment=True)
    return "No last response saved.", 404


@app.route('/__saved/<path:fname>')
@require_admin
def saved_response(fname: str):
    if pathlib.Path(fname).name != fname or not fname.startswith('last_response_'):
        return 'Not found', 404
    root = pathlib.Path(__file__).parent.resolve()
    path = (root / fname).resolve()
    if path.parent != root or not path.is_file():
        return 'Not found', 404
    return send_file(path, as_attachment=True)


@app.route('/departures')
def departures_view():
    """Departure board style view - shows today's and tomorrow's classes by building."""
    import unicodedata
    from dateutil import parser as dtparser
    from tools.title_parser import calendar_title_fields, parse_calendar_title

    def _normalize_building_code(name: str) -> str:
        """Normalize a building name to a simple ASCII key for comparison.

        Strips diacritics (e.g. 'Barițiu' -> 'baritiu') and lowercases so that
        building names from subject_parser (which includes Romanian diacritics)
        compare correctly against the URL query param codes.
        """
        if not name:
            return ''
        nfkd = unicodedata.normalize('NFKD', name)
        ascii_str = ''.join(c for c in nfkd if not unicodedata.combining(c))
        return ascii_str.lower()

    # Add tools directory to path for imports
    tools_dir = pathlib.Path(__file__).parent / 'tools'
    if str(tools_dir) not in sys.path:
        sys.path.insert(0, str(tools_dir))

    try:
        from event_parser import parse_location, parse_title, parse_event
    except ImportError:
        from tools.event_parser import parse_location, parse_title, parse_event

    # Building map for the dropdown (code -> display name)
    # Template expects a mapping so it can call `buildings.items()` and `buildings.get()`.
    BUILDINGS = {
        'baritiu': 'Baritiu',
        'daic': 'DAIC',
        'dorobantilor': 'Dorobantilor',
        'observatorului': 'Observatorului',
        'memorandumului': 'Memorandumului',
    }

    # Get selected building from query params (default: show all)
    selected_building = request.args.get('building', '').lower()

    # Load events — primary source is schedule_by_room.json (built from per-calendar
    # events_*.json files). Fall back to the legacy events.json for any manually-added
    # or old-pipeline events not yet covered by the schedule.
    all_events = []

    # 1. Load from schedule_by_room.json (the canonical aggregated schedule)
    schedule_file = pathlib.Path('playwright_captures/schedule_by_room.json')
    schedule_data = _read_json_cached(str(schedule_file))
    if schedule_data and isinstance(schedule_data, dict):
        for room, days in schedule_data.items():
            for day, evs in days.items():
                for e in evs:
                    ec = dict(e)  # copy so we don't mutate cache
                    # Inject the room key so building lookup can use it as fallback
                    ec.setdefault('room', room)
                    all_events.append(ec)

    # 2. Also load calendar_map.json once for building fallback lookups
    _cmap_departures = _read_json_cached(
        str(pathlib.Path('playwright_captures') / 'calendar_map.json')
    ) or {}

    # 3. Supplement with legacy events.json (manually-added events, etc.)
    events_file = pathlib.Path('playwright_captures/events.json')
    legacy_events = _read_json_cached(str(events_file))
    if legacy_events and isinstance(legacy_events, list):
        # Avoid duplicating events already loaded from schedule_by_room.json:
        # compare the published title before display formatting.
        sched_keys = set()
        for ev in all_events:
            sched_keys.add((ev.get('source'), ev.get('raw_title') or ev.get('title'), ev.get('start')))
        for ev in legacy_events:
            key = (ev.get('source'), ev.get('title'), ev.get('start'))
            if key not in sched_keys:
                all_events.append(ev)

    if not all_events:
        return render_template('departures.html',
                             events_by_day={},
                             buildings=BUILDINGS,
                             selected_building=selected_building,
                             current_time=datetime.now(),
                             error="No events found. Please go to Admin to import a calendar.")

    # Deduplicate loaded events by ItemId or title+start to avoid duplicates showing in Live
    try:
        deduped = []
        seen = set()
        for ev in all_events:
            try:
                raw = ev.get('raw') or {}
                iid = None
                if isinstance(raw, dict):
                    iid = raw.get('ItemId', {}).get('Id') if raw.get('ItemId') else None
            except Exception:
                iid = None
            key = iid or (ev.get('source'), ev.get('room'), ev.get('raw_title') or ev.get('title'), ev.get('start'))
            if key in seen:
                continue
            seen.add(key)
            deduped.append(ev)
        all_events = deduped
    except Exception:
        # if dedupe fails for any reason, fallback to original list
        pass

    # Also append extracurricular events persisted in DB so they appear on the departure board
    try:
        init_db()
        extra_events = list_extracurricular_db()
        for xe in extra_events:
            d = xe.get('date')
            if not d:
                continue
            t = (xe.get('time') or '').strip()
            if t:
                start = f"{d}T{t}:00"
            else:
                start = d
            evt = {
                'title': xe.get('title'),
                'start': start,
                'end': None,
                'location': xe.get('location') or '',
                'organizer': xe.get('organizer') or '',
                'extracurricular': True,
                'color': '#7c3aed',
            }
            all_events.append(evt)
    except Exception:
        # ignore DB errors and continue with file-based events
        pass

    # Get current datetime
    now = datetime.now()
    today = now.date()
    tomorrow = today + timedelta(days=1)

    # Build the set of dates to show on the board.
    # Always include today and tomorrow, then also include the remaining days
    # of the current week through Sunday so that weekend classes (common at
    # UTCN extension campuses) are visible even when checked on a weekday.
    # isoweekday(): Monday=1 … Sunday=7
    days_until_sunday = 7 - today.isoweekday()  # 0 on Sunday already
    # Show at minimum today+tomorrow; extend to Sunday (up to +6 days)
    look_ahead = max(1, days_until_sunday)
    shown_dates = {today + timedelta(days=i) for i in range(look_ahead + 1)}

    def _day_label(d: date) -> str:
        """Human-readable section label for a given date."""
        if d == today:
            return 'Astăzi'
        if d == tomorrow:
            return 'Mâine'
        return d.strftime('%A, %d %b')  # e.g. "Saturday, 10 May"

    # Per-date event buckets: date -> building_name -> [event_info]
    events_by_date: dict = {d: defaultdict(list) for d in sorted(shown_dates)}
    has_today_events = False

    disabled_sources = _disabled_sources()
    for ev in all_events:
        if ev.get('source') in disabled_sources:
            continue
        start_str = ev.get('start')
        if not start_str:
            continue

        try:
            start_dt = dtparser.parse(start_str)
            # If the parsed datetime is timezone-aware, convert to local timezone then drop tzinfo
            if getattr(start_dt, 'tzinfo', None) is not None:
                try:
                    start_dt = start_dt.astimezone().replace(tzinfo=None)
                except Exception:
                    # fallback to naive removal if astimezone not available
                    start_dt = start_dt.replace(tzinfo=None)
        except Exception:
            continue

        event_date = start_dt.date()

        # Only show dates in our look-ahead window
        if event_date not in shown_dates:
            continue

        # Parse end time consistently and for today filter out events that already ended
        end_str = ev.get('end')
        end_dt = None
        if end_str:
            try:
                end_dt = dtparser.parse(end_str)
                if getattr(end_dt, 'tzinfo', None) is not None:
                    try:
                        end_dt = end_dt.astimezone().replace(tzinfo=None)
                    except Exception:
                        end_dt = end_dt.replace(tzinfo=None)
            except Exception:
                end_dt = None

        # For today, only include events that haven't ended yet.
        # If an event has an explicit end time, require now < end.
        # If an event has no end time, only include it if it hasn't started yet (start >= now).
        if event_date == today:
            try:
                if end_dt is not None:
                    if end_dt < now:
                        continue
                else:
                    # no end time: skip events that already started to avoid perpetual "in progress"
                    if start_dt < now:
                        continue
            except Exception:
                pass

        # Parse location
        location = ev.get('location') or ''
        parsed_loc = parse_location(location)
        building_name = parsed_loc.get('building', '') or ''
        room = parsed_loc.get('room', '') or ''

        # Fallback: use building metadata from calendar_map.json via 'source' hash
        # This handles events from schedule_by_room.json where location may be empty
        # or where parse_location can't determine the building.
        if not building_name:
            src_hash = ev.get('source')
            if src_hash and src_hash in _cmap_departures:
                meta = _cmap_departures[src_hash]
                building_name = meta.get('building') or ''
                if not room:
                    room = meta.get('room') or ''

        # Also use the 'room' key injected from schedule_by_room.json as a last fallback
        if not room:
            room = ev.get('room') or ''

        building_name = building_name or 'Other'
        building_code = _normalize_building_code(building_name) if building_name else 'other'

        # Filter by building if selected
        if selected_building and building_code != selected_building:
            continue

        # Parse title
        title = ev.get('title') or ''
        parsed_title = parse_title(title)
        fields = calendar_title_fields(parse_calendar_title(ev, _cmap_departures.get(ev.get('source'))))

        # Build event info
        event_info = {
            'start': start_dt,
            'end_str': end_str,
            'end_dt': end_dt,
            'time': start_dt.strftime('%H:%M'),
            'subject': fields.get('subject', parsed_title.subject),
            'display_title': fields.get('display_title', parsed_title.display_title),
            'activity_type': fields.get('activity_type') or '',
            'professor': fields.get('professor') or ('' if fields.get('reservation') else parsed_title.professor),
            'organizer': fields.get('organizer') or '',
            'room': room,
            'room_display': room,
            'building_code': building_code,
            'building_name': building_name,
            # Consider an event "in progress" only when we have a parsed end time and now is between start and end.
            'is_now': event_date == today and (start_dt <= now and (end_dt is not None and end_dt >= now)),
            'date': event_date,
            'color': ev.get('color') if isinstance(ev, dict) else None,
        }

        events_by_date[event_date][building_name].append(event_info)
        if event_date == today:
            has_today_events = True

    # Sort events within each building by start time; sort buildings alphabetically
    for d in events_by_date:
        for building in events_by_date[d]:
            events_by_date[d][building].sort(key=lambda x: x['start'])
        events_by_date[d] = dict(sorted(events_by_date[d].items()))

    # Build the final events_by_day dict in chronological order.
    # Only include dates that actually have events (skip empty look-ahead days).
    events_by_day = {}
    for d in sorted(shown_dates):
        day_data = events_by_date.get(d)
        if day_data:
            events_by_day[_day_label(d)] = dict(day_data)

    return render_template('departures.html',
                         events_by_day=events_by_day,
                         buildings=BUILDINGS,
                         selected_building=selected_building,
                         current_time=now,
                         has_today_events=has_today_events,
                         error=None)


# =============================================================================
# ADMIN ROUTES (Password Protected)
# =============================================================================

@app.route('/admin/cleanup_old_events', methods=['POST'])
@require_admin
def admin_cleanup_old_events():
    """Admin endpoint to trigger the DB/file cleanup on demand.

    Returns JSON with counts e.g. { manual_deleted, extracurricular_deleted, file_removed, cutoff_date }
    """
    try:
        # If DB_PATH is set to a tempdir (tests), use its parent as base_dir so file pruning
        # operates on the same test workspace. Otherwise default to current working dir.
        try:
            db_parent = pathlib.Path(DB_PATH).parent
            base = db_parent.parent if db_parent.name == 'data' else db_parent
        except Exception:
            base = None
        res = cleanup_old_events(cutoff_days=60, base_dir=base)
        return jsonify(res)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/admin/api/status', methods=['GET'])
@require_admin
def admin_api_status():
    """API endpoint returning admin status for React frontend."""
    calendars = []
    manual_events = []
    events_count = 0
    last_import = None

    try:
        init_db()
        calendars = list_calendar_urls()
        from tools.import_status import read_status, source_key
        statuses = read_status()
        for calendar in calendars:
            calendar['import_status'] = statuses.get(source_key(calendar['url']))
            for field in ('url', 'html_url'):
                try:
                    calendar[field + '_link'] = validate_calendar_url(calendar.get(field) or '')
                except UnsafeCalendarURL:
                    calendar[field + '_link'] = None
        # try to enrich calendars with friendly email address from the publisher CSV
        try:
            # Use the centralized CSV helper to build a map from calendar URL -> email
            # so admin UI enrichment uses the same canonical CSV as the fetchers.
            csv_map = read_rooms_publisher_csv_map()

            for cal in calendars:
                try:
                    url = (cal.get('url') or '')
                    key = url.strip().rstrip('/').lower() if url else ''
                    # prefer existing DB value (if present), otherwise fall back to CSV map
                    existing = cal.get('email_address') or None
                    if not existing:
                        cal['email_address'] = csv_map.get(key) or None
                except Exception:
                    cal['email_address'] = None
        except Exception:
            # fail quietly if CSV isn't present or parse fails
            pass
        manual_events = list_manual_events_db()

        # Get events count from all events_*.json files.
        # Use stat-only counting to avoid opening hundreds of files on every
        # admin poll (which was a major source of FD exhaustion).
        out_dir = pathlib.Path('playwright_captures')
        event_files = list(out_dir.glob('events_*.json'))
        for ef in event_files:
            try:
                # Use the cached reader — this only opens the file when its
                # mtime has changed, and shares the parsed result across calls.
                data = _read_json_cached(str(ef))
                if isinstance(data, list):
                    events_count += len(data)
                # Track latest import time via stat (cheap, no FD held)
                mtime = ef.stat().st_mtime
                if last_import is None or mtime > last_import:
                    last_import = mtime
            except Exception:
                pass

        # Also check main events.json if it exists (fallback)
        events_file = pathlib.Path('playwright_captures/events.json')
        if events_file.exists() and not event_files:
            try:
                data = _read_json_cached(str(events_file))
                if isinstance(data, list):
                    events_count = len(data)
                last_import = events_file.stat().st_mtime
            except Exception:
                pass
        # Also include events from schedule_by_room.json (aggregated schedule)
        schedule_file = pathlib.Path('playwright_captures/schedule_by_room.json')
        sch_count = 0
        try:
            if schedule_file.exists():
                schedule = _read_json_cached(str(schedule_file))
                # schedule_by_room.json is a map room -> day -> [events]
                for room, days in (schedule.items() if isinstance(schedule, dict) else []):
                    try:
                        for day, evs in (days.items() if isinstance(days, dict) else []):
                            if isinstance(evs, list):
                                sch_count += len(evs)
                    except Exception:
                        continue
                mtime = schedule_file.stat().st_mtime
                if last_import is None or mtime > last_import:
                    last_import = mtime
        except Exception:
            sch_count = 0

        # Also check global events.json (fallback) and compute counts there
        events_file = pathlib.Path('playwright_captures/events.json')
        events_file_count = 0
        try:
            if events_file.exists():
                with open(events_file, 'r', encoding='utf-8') as f:
                    evs = json.load(f)
                if isinstance(evs, list):
                    events_file_count = len(evs)
                mtime = events_file.stat().st_mtime
                if last_import is None or mtime > last_import:
                    last_import = mtime
        except Exception:
            events_file_count = 0

        # manual/extracurricular events from DB are additional sources
        extracount = 0
        try:
            extracount = len(list_extracurricular_db() or [])
        except Exception:
            extracount = 0

        # Ensure events_count picks the largest available source to avoid
        # under-reporting during races between detached extraction and API calls.
        try:
            events_count = max(events_count, sch_count, events_file_count, len(manual_events or []), extracount)
        except Exception:
            # fallback to previous value
            pass
    except Exception as e:
        # Log the exception to container logs for diagnosis while keeping the
        # API resilient. Avoid exposing internals to clients.
        try:
            app.logger.exception('admin_api_status top-level error')
        except Exception:
            print('admin_api_status top-level error:', e)

    # If extractor_state doesn't yet have a planned_order (no run started),
    # provide a lightweight CSV preview by reading the canonical publisher CSV
    # so the admin UI can show the planned extraction order without starting
    # an extractor run.
    planned = extractor_state.get('planned_order')
    if not planned:
        try:
            rows = read_rooms_publisher_csv()
            planned = [entry[1] for entry in rows]
        except Exception:
            planned = []

    # If a detached extractor subprocess was launched, detect it via the
    # saved pid (in-memory or on-disk) so the admin UI reports running while
    # the external process is still active.
    extractor_running = extractor_state.get('running', False)
    detached_pid = extractor_state.get('detached_pid')
    pidfile = pathlib.Path(__file__).parent / 'playwright_captures' / 'extract_detached.pid'
    if not detached_pid:
        try:
            if pidfile.exists():
                try:
                    detached_pid = int(pidfile.read_text(encoding='utf-8').strip())
                except Exception:
                    detached_pid = None
        except Exception:
            detached_pid = None

    if detached_pid:
        try:
            # Check process aliveness; os.kill(pid, 0) raises OSError if not alive
            os.kill(int(detached_pid), 0)
            extractor_running = True
            if not extractor_state.get('progress_message'):
                extractor_state['progress_message'] = f'Detached extraction (pid {detached_pid}) running'
        except Exception:
            # process not running any more -> cleanup pidfile and state
            try:
                if pidfile.exists():
                    pidfile.unlink()
            except Exception:
                pass
            extractor_state.pop('detached_pid', None)

    # Provide filesystem-derived progress so the admin UI isn't stuck when the
    # extractor is running as a detached external process (which doesn't update
    # the in-memory extractor_state). We compute how many per-calendar files
    # have been written and how many contain events.
    try:
        files = list(out_dir.glob('events_*.json')) if out_dir.exists() else []
        files_sorted = sorted(files, key=lambda p: p.stat().st_mtime)
        files_count = len(files_sorted)
        nonzero_count = 0
        last_written = None
        for p in files_sorted:
            try:
                data = _read_json_cached(str(p))
                if isinstance(data, list) and data:
                    nonzero_count += 1
                last_written = p.name
            except Exception:
                continue
        # Always update filesystem-derived counters so the admin UI shows
        # accurate, up-to-date numbers immediately after uploads or during
        # detached extraction runs.
        try:
            extractor_state['fs_events_count'] = files_count
            extractor_state['fs_events_nonzero'] = nonzero_count
            extractor_state['fs_last_written'] = last_written
        except Exception:
            pass
    except Exception:
        pass

    # If present, read the runner's import_progress.json so the UI can show
    # precise per-calendar progress (total / succeeded / failed / files_count)
    import_progress = None
    try:
        prog_path = pathlib.Path('playwright_captures/import_progress.json')
        if prog_path.exists():
            try:
                with open(prog_path, 'r', encoding='utf-8') as pf:
                    import_progress = json.load(pf)
            except Exception:
                import_progress = None
    except Exception:
        import_progress = None

    # A completed full import must not remain running because of a stale PID.
    if import_progress and import_progress.get('finished'):
        from tools.storage import file_lock
        with file_lock(pathlib.Path('playwright_captures/.full_extraction.lock'), blocking=False) as available:
            if available:
                extractor_running = False

    return jsonify({
        'calendars': calendars,
        'manual_events': manual_events,
        'events_count': events_count,
        # breakdown fields for debugging and more robust UI decisions
        'events_count_by_files': events_count if events_count else None,
        'events_count_by_schedule': sch_count,
        'events_count_global_json': events_file_count,
        'events_count_manual': len(manual_events or []),
        'events_count_extracurricular': extracount,
        'last_import': last_import,
        'extractor_running': bool(extractor_running),
        'extractor_progress': {
            'current_calendar': extractor_state.get('current_calendar'),
            'message': extractor_state.get('progress_message'),
            'events_extracted': extractor_state.get('events_extracted', 0),
            'fs_events_count': extractor_state.get('fs_events_count', 0),
            'fs_events_nonzero': extractor_state.get('fs_events_nonzero', 0),
            'fs_last_written': extractor_state.get('fs_last_written'),
            'import_progress': import_progress,
        },
        'planned_order': planned or [],
        'planned_order_full': extractor_state.get('planned_order_full', []),
    # Provide the in-memory recent log entries; full stdout/stderr files are
    # intentionally not returned in the admin API to avoid showing the large
    # extractor stdout blob in the UI.
    'extractor_log': extractor_state.get('log', [])[-2000:],
        'periodic_fetcher': {
            'started': _periodic_fetcher_started,
            'running': periodic_fetch_state.get('running', False),
            'last_run': periodic_fetch_state.get('last_run'),
            'last_success': periodic_fetch_state.get('last_success'),
            'interval_minutes': 60
        }
    })


@app.route('/admin/set_calendar_url', methods=['POST'])
@require_admin
def admin_set_calendar_url():
    """Save a calendar outside the publisher inventory and start importing it."""
    url = request.form.get('calendar_url', '').strip()
    name = request.form.get('calendar_name', '').strip()
    color = request.form.get('calendar_color')

    # Check if this is an API call (wants JSON response)
    wants_json = request.headers.get('Accept', '').startswith('application/json') or request.is_json

    if not url:
        if wants_json:
            return jsonify({'success': False, 'error': 'URL is required'}), 400
        return redirect(url_for('admin_index'))

    try:
        url = validate_calendar_url(url)
    except UnsafeCalendarURL as exc:
        return jsonify({'error': str(exc)}), 400

    try:
        init_db()
        calendar_id = add_calendar_url(url, name, color)
    except Exception:
        app.logger.exception('Could not save calendar')
        return jsonify({'success': False, 'message': 'Could not save calendar.'}), 500

    # Immediately start importing events from this calendar in background
    if url and not extractor_state.get('running'):
        t = threading.Thread(target=_run_single_calendar_import, args=(url,), daemon=True)
        t.start()
        import_started = True
    else:
        import_started = False

    if wants_json:
        return jsonify({
            'success': True, 
            'calendar_id': calendar_id,
            'url': url,
            'name': name,
            'import_started': import_started,
            'message': 'Calendar added and import started' if import_started else 'Calendar added (import already in progress)'
        })

    return redirect(url_for('admin_index'))


@app.route('/admin/upload_rooms_publisher', methods=['POST'])
@require_admin
def admin_upload_rooms_publisher():
    """Replace only the calendars managed through the publisher inventory."""
    import io
    from contextlib import ExitStack
    from tools.room_csv import room_from_sala_name
    from tools.storage import atomic_write_bytes
    uploaded = request.files.get('file')
    if not uploaded or not uploaded.filename:
        return jsonify({'success': False, 'message': 'Choose a publisher CSV.'}), 400
    content = uploaded.read()
    try:
        rows = list(csv.reader(io.StringIO(content.decode('utf-8-sig'))))
        if not rows or 'nume_sala' not in '|'.join(rows[0]).lower():
            raise ValueError('Expected a publisher CSV header.')
        calendars = {}
        for row in rows[1:]:
            if not any(row):
                continue
            if len(row) < 6 or not (row[4].strip() or row[5].strip()):
                raise ValueError('Every room requires six columns and a calendar URL.')
            for value in row[4:6]:
                if value.strip():
                    validate_calendar_url(value.strip())
            url = row[5].strip() or row[4].strip()
            if url in calendars:
                raise ValueError('Duplicate calendar URLs are not allowed.')
            calendars[url] = (row[0].strip(), row[1].strip(), row[2].strip(),
                              room_from_sala_name(row[0]), row[4].strip() or None)
        if not calendars or len(calendars) > 1000:
            raise ValueError('Upload must contain between 1 and 1000 rooms.')
    except (UnicodeError, ValueError, csv.Error) as exc:
        return jsonify({'success': False, 'message': str(exc)}), 400
    out_dir = pathlib.Path('playwright_captures')
    try:
        with file_lock(out_dir / '.full_extraction.lock', blocking=False) as acquired:
            if not acquired:
                return jsonify({'success': False, 'message': 'An import is running; retry after it finishes.'}), 409
            init_db()
            with ExitStack() as stack:
                with get_db_connection() as conn:
                    conn.execute('BEGIN IMMEDIATE')
                    old_urls = {row['url'] for row in conn.execute(
                        'SELECT url FROM calendars WHERE from_publisher_csv = 1 AND url IS NOT NULL')}
                    for url in sorted(old_urls | calendars.keys()):
                        h = hashlib.sha1(url.encode()).hexdigest()[:8]
                        if not stack.enter_context(file_lock(out_dir / f'.calendar_{h}.lock', blocking=False)):
                            return jsonify({'success': False, 'message': 'A calendar import is running; retry later.'}), 409
                    metadata = {}
                    for url, (name, email, building, room, html_url) in calendars.items():
                        saved = conn.execute("""INSERT INTO calendars
                            (url, name, email_address, building, room, html_url, enabled, created_at, from_publisher_csv)
                            VALUES (?, ?, ?, ?, ?, ?, 1, ?, 1)
                            ON CONFLICT(url) DO UPDATE SET name=excluded.name,
                            email_address=excluded.email_address, building=excluded.building,
                            room=excluded.room, html_url=excluded.html_url
                            WHERE calendars.from_publisher_csv = 1""",
                            (url, name, email, building, room, html_url, datetime.now().isoformat()))
                        if saved.rowcount:
                            metadata[hashlib.sha1(url.encode()).hexdigest()[:8]] = {
                                'name': name, 'url': url, 'building': building, 'room': room,
                            }
                    removed_urls = old_urls - calendars.keys()
                    conn.executemany('DELETE FROM calendars WHERE url = ?', [(url,) for url in removed_urls])
                    target = pathlib.Path(__file__).parent / 'config' / 'Rooms_PUBLISHER_HTML-ICS(in).csv'
                    if target.exists():
                        atomic_write_bytes(target.with_name(target.name + '.bak'), target.read_bytes())
                    atomic_write_bytes(target, content)
                removed = {hashlib.sha1(url.encode()).hexdigest()[:8] for url in removed_urls}
                _remove_calendar_snapshots(out_dir, removed)
                update_json(out_dir / 'calendar_map.json', lambda old: {
                    **{key: value for key, value in old.items() if key not in removed},
                    **{key: {**old.get(key, {}), **value} for key, value in metadata.items()},
                })
                _invalidate_calendar_caches()
    except Exception:
        app.logger.exception('Could not update publisher inventory')
        return jsonify({'success': False, 'message': 'Could not save publisher inventory.'}), 500
    try:
        _launch_full_extraction()
    except Exception:
        app.logger.exception('Could not start inventory import')
        return jsonify({'success': False, 'message': 'Inventory saved, but the import could not start.'}), 500
    return jsonify({'success': True, 'message': 'Inventory saved; import scheduled.'}), 202


@app.route('/admin/import_calendar', methods=['POST'])
@require_admin
def admin_import_calendar():
    """Trigger calendar import from the configured URL."""
    # Accept optional url, name, color fields and persist the calendar before import
    # Also accept calendar_id from JSON body to import a specific calendar
    url = request.form.get('calendar_url') or request.form.get('url')
    name = request.form.get('calendar_name') or request.form.get('name')
    color = request.form.get('calendar_color') or request.form.get('color')

    # Check JSON body for calendar_id
    calendar_id = None
    if request.is_json:
        json_data = request.get_json(silent=True) or {}
        calendar_id = json_data.get('calendar_id')
        if not url:
            url = json_data.get('url')
        if not name:
            name = json_data.get('name')

    # Refresh a calendar selected by ID without changing its ownership.
    calendar = None
    if calendar_id and not url:
        init_db()
        with get_db_connection() as conn:
            calendar = conn.execute('SELECT url, name FROM calendars WHERE id = ?', (calendar_id,)).fetchone()
        if calendar is None:
            return jsonify({'success': False, 'message': 'Calendar not found.'}), 404
        url, name = calendar['url'], calendar['name']

    if url:
        try:
            validated_url = validate_calendar_url(url)
        except UnsafeCalendarURL as exc:
            return jsonify({'error': str(exc)}), 400
        if calendar is None:
            url = validated_url
            try:
                init_db()
                add_calendar_url(url, name, color)
            except Exception:
                app.logger.exception('Could not save calendar')
                return jsonify({'success': False, 'message': 'Could not save calendar.'}), 500

    failed_only = request.form.get('failed_only') == '1'
    if failed_only:
        from tools.import_status import read_status, source_key
        statuses = read_status()
        if not any(c.get('enabled') and statuses.get(source_key(c['url']), {}).get('status') == 'failed'
                   for c in list_calendar_urls()):
            return jsonify({'success': False, 'message': 'No failed calendars to retry.'}), 409
    from tools.storage import file_lock
    with file_lock(pathlib.Path('playwright_captures/.full_extraction.lock'), blocking=False) as available:
        busy = not available
    if busy or extractor_state.get('running'):
        return jsonify({'success': False, 'message': 'Import already in progress'}), 409

    # Update extractor state to show we're starting
    extractor_state['running'] = True
    extractor_state['progress_message'] = 'Starting import...'
    extractor_state['events_extracted'] = 0
    extractor_state['current_calendar'] = name or 'calendar'

    # If a specific URL was provided, run per-URL extractor in a thread
    if url:
        t = threading.Thread(target=_run_single_calendar_import, args=(url, name), daemon=True)
        t.start()
        return jsonify({'success': True, 'message': 'Import started', 'url': url}), 202

    try:
        _launch_full_extraction(failed_only=failed_only)
        return jsonify({'success': True, 'message': 'Full import scheduled.'}), 202
    except Exception:
        extractor_state['running'] = False
        app.logger.exception('Could not start calendar import')
        return jsonify({'success': False, 'message': 'Could not start calendar import.'}), 500


@app.route('/admin/add_event', methods=['POST'])
@require_admin
def admin_add_event():
    """Manually add an event."""
    from dateutil import parser as dtparser

    title = request.form.get('title', '').strip()
    start_date = request.form.get('start_date', '')
    start_time = request.form.get('start_time', '')
    end_time = request.form.get('end_time', '')
    location = request.form.get('location', '').strip()
    building = request.form.get('building', '').strip()
    room = request.form.get('room', '').strip()

    if not title or not start_date or not start_time:
        return jsonify({'success': False, 'message': 'Missing required fields'}), 400

    # Build location string if building/room provided
    if building and room and not location:
        location = f"utcn_room_ac_{building}_{room}@campus.utcluj.ro"

    # Store the same Romanian wall-clock ISO format used by the import pipeline.
    try:
        start_dt = datetime.fromisoformat(f'{date.fromisoformat(start_date)}T{start_time}')
        end_dt = datetime.fromisoformat(f'{date.fromisoformat(start_date)}T{end_time}') if end_time else None
        if start_dt.tzinfo or (end_dt and (end_dt.tzinfo or end_dt <= start_dt)):
            raise ValueError('End time must be after start time.')
    except ValueError:
        return jsonify({'success': False, 'message': 'Invalid date/time or event duration.'}), 400
    try:
        init_db()
        ev_id = add_manual_event_db({
            'start': start_dt.isoformat(), 'end': end_dt.isoformat() if end_dt else None,
            'title': title, 'location': location, 'raw': {'manual': True},
            'created_at': datetime.now().isoformat(),
        })
        return jsonify({'success': True, 'message': 'Event added successfully', 'id': ev_id})
    except Exception:
        app.logger.exception('Could not save manual event')
        return jsonify({'success': False, 'message': 'Could not save event.'}), 500


@app.route('/admin/delete_event', methods=['POST'])
@require_admin
def admin_delete_event():
    """Delete an event by index."""
    try:
        index = int(request.form.get('index', -1))
    except ValueError:
        return jsonify({'success': False, 'message': 'Invalid index'}), 400

    events_file = pathlib.Path('playwright_captures/events.json')
    if not events_file.exists():
        return jsonify({'success': False, 'message': 'No events file'}), 404

    with open(events_file, 'r', encoding='utf-8') as f:
        events = json.load(f)

    if index < 0 or index >= len(events):
        return jsonify({'success': False, 'message': 'Index out of range'}), 400

    events.pop(index)

    atomic_write_json(events_file, events)

    return jsonify({'success': True, 'message': 'Event deleted'})


@app.route('/admin/delete_calendar', methods=['POST'])
@require_admin
def admin_delete_calendar():
    """Delete a configured calendar by id (returns JSON)."""
    try:
        cal_id = int(request.form.get('id', -1))
    except Exception:
        return jsonify({'success': False, 'message': 'Invalid calendar id'}), 400

    try:
        init_db()
        out_dir = pathlib.Path('playwright_captures')
        with file_lock(out_dir / '.full_extraction.lock', blocking=False) as available:
            if not available:
                return jsonify({'success': False, 'message': 'An import is running; retry after it finishes.'}), 409
            with get_db_connection() as conn:
                conn.execute('BEGIN IMMEDIATE')
                row = conn.execute('SELECT url FROM calendars WHERE id = ?', (cal_id,)).fetchone()
                if row and row['url']:
                    h = hashlib.sha1(row['url'].encode()).hexdigest()[:8]
                    with file_lock(out_dir / f'.calendar_{h}.lock', blocking=False) as available:
                        if not available:
                            return jsonify({'success': False, 'message': 'This calendar is importing; retry later.'}), 409
                        _remove_calendar_snapshots(out_dir, {h})
                        map_path = out_dir / 'calendar_map.json'
                        if map_path.exists():
                            update_json(map_path, lambda old: {key: value for key, value in old.items() if key != h})
                        conn.execute('DELETE FROM calendars WHERE id = ?', (cal_id,))
                        conn.commit()
                elif row:
                    conn.execute('DELETE FROM calendars WHERE id = ?', (cal_id,))
            _invalidate_calendar_caches()

        today = date.today()
        ensure_schedule(today, today + timedelta(days=7))

        return jsonify({'success': True, 'message': 'Calendar deleted and events removed'})
    except Exception:
        app.logger.exception('Could not delete calendar %s', cal_id)
        return jsonify({'success': False, 'message': 'Could not delete calendar.'}), 500


@app.route('/admin/update_calendar_color', methods=['POST'])
@require_admin
def admin_update_calendar_color():
    """Update the color of a calendar by id (returns JSON)."""
    try:
        cal_id = int(request.form.get('id', -1))
        color = request.form.get('color', '').strip()
    except Exception:
        return jsonify({'success': False, 'message': 'Invalid parameters'}), 400

    if not color:
        return jsonify({'success': False, 'message': 'Color is required'}), 400

    try:
        init_db()
        with get_db_connection() as conn:
            cur = conn.cursor()
            # Get the URL for this calendar
            cur.execute('SELECT url FROM calendars WHERE id = ?', (cal_id,))
            row = cur.fetchone()
            if not row:
                return jsonify({'success': False, 'message': 'Calendar not found'}), 404
            url = row['url']
            # Update the color
            cur.execute('UPDATE calendars SET color = ? WHERE id = ?', (color, cal_id))
            conn.commit()

        # Also update calendar_map.json
        import hashlib
        h = hashlib.sha1(url.encode('utf-8')).hexdigest()[:8]
        map_path = pathlib.Path('playwright_captures') / 'calendar_map.json'
        if map_path.exists():
            try:
                with open(map_path, 'r', encoding='utf-8') as f:
                    cmap = json.load(f)
                if h in cmap:
                    update_json(map_path, lambda current: {**current, h: {**current.get(h, {}), 'color': color}})
            except Exception:
                pass

        return jsonify({'success': True, 'message': 'Color updated'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'Failed to update color: {e}'}), 500


@app.route('/admin/update_calendar', methods=['POST'])
@require_admin
def admin_update_calendar():
    """Update a calendar's name, color, and enabled status (returns JSON)."""
    try:
        cal_id = int(request.form.get('id', -1))
        name = request.form.get('name', '').strip()
        color = request.form.get('color', '').strip()
        enabled = request.form.get('enabled', '1')
        enabled_bool = enabled in ('1', 'true', 'on', 'True')
        # optional: update URL as well
        new_url = request.form.get('url', '').strip()
    except Exception:
        return jsonify({'success': False, 'message': 'Invalid parameters'}), 400

    if new_url:
        try:
            new_url = validate_calendar_url(new_url)
        except UnsafeCalendarURL as exc:
            return jsonify({'error': str(exc)}), 400

    try:
        init_db()
        with get_db_connection() as conn:
            cur = conn.cursor()
            # Get the URL for this calendar
            cur.execute('SELECT url FROM calendars WHERE id = ?', (cal_id,))
            row = cur.fetchone()
            if not row:
                return jsonify({'success': False, 'message': 'Calendar not found'}), 404
            url = row['url']

            # If a new URL was provided and is different, update url and try to extract upn
            if new_url and new_url != url:
                # extract upn-like substring from URL if present
                import re
                m = re.search(r'([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})', new_url)
                upn_val = m.group(1) if m else None
                cur.execute('UPDATE calendars SET url = ?, upn = ? WHERE id = ?', (new_url, upn_val, cal_id))
                url = new_url

            # Update the calendar name/color/enabled
            cur.execute('UPDATE calendars SET name = ?, color = ?, enabled = ? WHERE id = ?', 
                       (name, color or None, 1 if enabled_bool else 0, cal_id))
            conn.commit()

        # Also update calendar_map.json
        h = hashlib.sha1(url.encode('utf-8')).hexdigest()[:8]
        map_path = pathlib.Path('playwright_captures') / 'calendar_map.json'
        if map_path.exists():
            try:
                with open(map_path, 'r', encoding='utf-8') as f:
                    cmap = json.load(f)
                if h in cmap:
                    update_json(map_path, lambda current: {**current, h: {**current.get(h, {}), 'name': name, 'color': color}})
            except Exception:
                pass

        # Update events in events_{h}.json with new color
        if color:
            events_file = pathlib.Path('playwright_captures') / f'events_{h}.json'
            if events_file.exists():
                try:
                    with open(events_file, 'r', encoding='utf-8') as f:
                        events = json.load(f)
                    for ev in events:
                        ev['color'] = color
                    atomic_write_json(events_file, events)
                except Exception:
                    pass

            # Regenerate merged events.json
            try:
                today = date.today()
                ensure_schedule(today, today + timedelta(days=7))
            except Exception:
                pass

        return jsonify({'success': True, 'message': 'Calendar updated'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'Failed to update calendar: {e}'}), 500


@app.route('/admin/delete_manual', methods=['POST'])
@require_admin
def admin_delete_manual():
    """Delete a manual event by id (returns JSON)."""
    try:
        man_id = int(request.form.get('id', -1))
    except Exception:
        return jsonify({'success': False, 'message': 'Invalid event id'}), 400

    try:
        init_db()
        delete_manual_db(man_id)
        return jsonify({'success': True, 'message': 'Manual event deleted'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'Failed to delete manual event: {e}'}), 500


# =============================================================================
# EXTRACURRICULAR EVENTS ROUTES
# =============================================================================

@app.route('/events')
def extracurricular_events_view():
    """View extracurricular events."""
    # Read events from DB
    try:
        init_db()
        events = list_extracurricular_db()
    except Exception:
        # fallback to file
        events_file = pathlib.Path('config/extracurricular_events.json')
        events = []
        if events_file.exists():
            try:
                with open(events_file, 'r', encoding='utf-8') as f:
                    events = json.load(f)
            except Exception:
                events = []

    # Sort by date
    from dateutil import parser as dtparser
    for ev in events:
        try:
            ev['_date'] = dtparser.parse(ev.get('date', ''))
        except:
            ev['_date'] = datetime.max
    events.sort(key=lambda x: x['_date'])

    # Get unique categories for filtering
    categories = sorted(set(ev.get('category', 'Other') for ev in events))

    # Parse titles so UI shows cleaned/display titles (apply subject parsing rules)
    try:
        from tools.event_parser import parse_title
        for ev in events:
            try:
                parsed = parse_title(ev.get('title', '') or '')
                ev['display_title'] = parsed.display_title
                ev['subject'] = parsed.subject
            except Exception:
                ev['display_title'] = ev.get('title')
                ev['subject'] = ev.get('subject', '')
    except Exception:
        # If parser not available, fallback to raw title
        for ev in events:
            ev['display_title'] = ev.get('title')
            ev['subject'] = ev.get('subject', '')

    return render_template('extracurricular.html', events=events, categories=categories)


@app.route('/events/add', methods=['POST'])
@require_admin
def add_extracurricular_event():
    """Add a new extracurricular event."""
    title = request.form.get('title', '').strip()
    organizer = request.form.get('organizer', '').strip()
    date_str = request.form.get('date', '').strip()
    time_str = request.form.get('time', '').strip()
    location = request.form.get('location', '').strip()
    category = request.form.get('category', '').strip()
    description = request.form.get('description', '').strip()

    if not title or not date_str:
        return jsonify({'success': False, 'message': 'Title and date are required'}), 400

    # Store in DB
    try:
        init_db()
        new_event = {
            'title': title,
            'organizer': organizer,
            'date': date_str,
            'time': time_str,
            'location': location,
            'category': category or 'Other',
            'description': description,
            'created_at': datetime.now().isoformat()
        }
        ev_id = add_extracurricular_db(new_event)
        return jsonify({'success': True, 'message': 'Event added successfully', 'id': ev_id})
    except Exception:
        # fallback to file-based storage
        events_file = pathlib.Path('config/extracurricular_events.json')
        events_file.parent.mkdir(exist_ok=True)
        events = []
        if events_file.exists():
            try:
                with open(events_file, 'r', encoding='utf-8') as f:
                    events = json.load(f)
            except Exception:
                events = []
        new_event = {
            'id': len(events) + 1,
            'title': title,
            'organizer': organizer,
            'date': date_str,
            'time': time_str,
            'location': location,
            'category': category or 'Other',
            'description': description,
            'created_at': datetime.now().isoformat()
        }
        events.append(new_event)
        atomic_write_json(events_file, events)
        return jsonify({'success': True, 'message': 'Event added successfully'})


@app.route('/events/delete', methods=['POST'])
@require_admin
def delete_extracurricular_event():
    """Delete an extracurricular event."""
    try:
        event_id = int(request.form.get('id', -1))
    except ValueError:
        return jsonify({'success': False, 'message': 'Invalid event ID'}), 400

    # Try DB deletion first
    try:
        init_db()
        delete_extracurricular_db(event_id)
        return jsonify({'success': True, 'message': 'Event deleted'})
    except Exception:
        # fallback to file
        events_file = pathlib.Path('config/extracurricular_events.json')
        if not events_file.exists():
            return jsonify({'success': False, 'message': 'No events file'}), 404
        with open(events_file, 'r', encoding='utf-8') as f:
            events = json.load(f)
        events = [ev for ev in events if ev.get('id') != event_id]
        atomic_write_json(events_file, events)
        return jsonify({'success': True, 'message': 'Event deleted'})


# ─────────────────────────────────────────────────────────────────────────────
# React SPA frontend routes
# ─────────────────────────────────────────────────────────────────────────────

@app.route('/assets/<path:filename>')
def frontend_assets(filename):
    """Serve built frontend assets from frontend/dist.

    Uses send_from_directory (sets correct MIME types and handles path
    security).  When the exact file is missing (common after Vite rebuilds
    change content hashes) we fall back to any same-kind file under the
    assets/ subdirectory so stale browser caches still get CSS/JS.
    """
    assets_dir = pathlib.Path(__file__).parent / 'frontend' / 'dist' / 'assets'

    # 1. Try exact file
    target = assets_dir / filename
    if target.is_file():
        return send_from_directory(str(assets_dir), filename)

    # 2. Hash-mismatch fallback: map stale asset name to current one
    name = pathlib.Path(filename).name
    if assets_dir.is_dir():
        if name.endswith('.css'):
            for p in assets_dir.glob('index-*.css'):
                return send_from_directory(str(assets_dir), p.name)
        if name.endswith('.js'):
            # Prefer matching prefix (index-*, react-vendor-*, …)
            prefix = name.split('-')[0] + '-' if '-' in name else 'index-'
            for p in assets_dir.glob(f'{prefix}*.js'):
                return send_from_directory(str(assets_dir), p.name)
            # Broader fallback: any JS
            for p in assets_dir.glob('index-*.js'):
                return send_from_directory(str(assets_dir), p.name)

    return "Not found", 404


@app.route('/frontend/assets/<path:filename>')
def frontend_assets_legacy(filename):
    """Serve old /frontend/assets URLs for cached clients after the root move."""
    return frontend_assets(filename)


@app.route('/frontend/<path:filename>')
def frontend_path_legacy(filename):
    """Redirect old SPA paths under /frontend to root."""
    suffix = ''
    if request.query_string:
        suffix = '?' + request.query_string.decode('utf-8', errors='ignore')
    return redirect('/' + suffix, code=301)


@app.route('/departures.json')
def departures_json():
    """Return events for today and tomorrow as JSON for the departures board."""
    from dateutil import parser as dtparser
    from tools.title_parser import calendar_title_fields, parse_calendar_title

    today = date.today()
    tomorrow = today + timedelta(days=1)

    # Build look-ahead set: today through Sunday of current week (mirrors
    # departures_view logic so weekend extension-campus classes are always shown).
    days_until_sunday = 7 - today.isoweekday()
    look_ahead = max(1, days_until_sunday)
    shown_dates = {today + timedelta(days=i) for i in range(look_ahead + 1)}

    # Load events from schedule (use cached reads)
    events_file = pathlib.Path('playwright_captures/events.json')
    all_events = []

    loaded = _read_json_cached(str(events_file))
    if loaded and isinstance(loaded, list):
        # mark origin for debugging
        all_events = [dict(it, _origin='events_json') for it in loaded if isinstance(it, dict)]

    # Also load from schedule_by_room.json if available (cached)
    schedule_file = pathlib.Path('playwright_captures/schedule_by_room.json')
    schedule = _read_json_cached(str(schedule_file))
    cmap = _read_json_cached(str(schedule_file.with_name('calendar_map.json'))) or {}
    if schedule and isinstance(schedule, dict):
        for room, days in schedule.items():
            for day, evs in days.items():
                if day not in {d.isoformat() for d in shown_dates}:
                    continue
                for e in evs:
                    ec = dict(e)  # copy so we don't mutate cache
                    ec['room'] = room
                    if isinstance(ec, dict):
                        ec.setdefault('_origin', 'schedule_by_room')
                    all_events.append(ec)

    # Add extracurricular events from DB
    try:
        init_db()
        extra_events = list_extracurricular_db()
        for xe in extra_events:
            d = xe.get('date')
            if not d:
                continue
            t = (xe.get('time') or '').strip()
            start = f"{d}T{t}:00" if t else d
            evt = {
                'title': xe.get('title'),
                'start': start,
                'end': None,
                'location': xe.get('location') or '',
                'room': xe.get('location') or '',
                'color': '#7c3aed',
                'extracurricular': True,
                '_origin': 'extracurricular',
            }
            all_events.append(evt)
    except Exception:
        pass

    # Add manual events from DB
    try:
        manual = list_manual_events_db()
        for me in manual:
            evt = {
                'title': me.get('title'),
                'start': me.get('start'),
                'end': me.get('end'),
                'location': me.get('location') or '',
                'room': me.get('location') or '',
                'color': '#004080',
                'manual': True,
                '_origin': 'manual',
            }
            all_events.append(evt)
    except Exception:
        pass

    # Filter for the look-ahead window (today through Sunday, to show weekend classes)
    filtered = []
    disabled_sources = _disabled_sources()
    for ev in all_events:
        if ev.get('source') in disabled_sources:
            continue
        start_str = ev.get('start')
        if not start_str:
            continue
        try:
            start_dt = dtparser.parse(start_str)
            event_date = start_dt.date()
            if event_date in shown_dates:
                filtered.append(ev)
        except Exception:
            continue

    # Deduplicate events: events.json may contain the same items as schedule_by_room.json
    # Use raw.ItemId.Id when available, otherwise fallback to title|start|location key.
    # Improved deduplication: prefer events with more populated fields when duplicates
    deduped = []
    seen_map = {}  # map key_start_loc -> index in deduped
    def _log_duplicate(*args, **kwargs):
        # Public polling must not append unbounded diagnostics to disk.
        return
    import re

    def _normalize_location_for_key(ev: dict) -> str:
        """Return a compact location token suitable for dedupe keys.

        Prefer structured 'room' when present. Otherwise try to extract a
        reasonable room token from the free-form 'location' string (e.g.
        'Sala 40', 'Room 40', last numeric token). Fall back to the raw
        location trimmed.
        """
        meta = cmap.get(ev.get('source')) or {}
        room = (ev.get('room') or meta.get('room') or '').strip()
        if room:
            return room
        loc = (ev.get('location') or '').strip()
        if not loc:
            return ''
        # try common patterns
        m = re.search(r'sala\s*([A-Za-z0-9\-]+)', loc, flags=re.IGNORECASE)
        if m:
            return m.group(1)
        m = re.search(r'room\s*([A-Za-z0-9\-]+)', loc, flags=re.IGNORECASE)
        if m:
            return m.group(1)
        # last numeric token
        nums = re.findall(r'(\d+[A-Za-z\-]?)', loc)
        if nums:
            return nums[-1]
        # fallback: use trimmed, lowercased location (shortened)
        return loc.lower()
    for ev in filtered:
        try:
            raw = ev.get('raw') or {}
            iid = None
            if isinstance(raw, dict):
                try:
                    iid = raw.get('ItemId', {}).get('Id') if raw.get('ItemId') else None
                except Exception:
                    iid = None

            # If ItemId available, use a dedicated key
            if iid:
                pkey = f'ID:{iid}'
                if pkey in seen_map:
                    # compare scores and replace if new event is richer
                    idx = seen_map[pkey]
                    existing = deduped[idx]
                    def score(x):
                        return int(bool(x.get('room'))) + int(bool(x.get('professor'))) + int(bool(x.get('calendar_name'))) + int(bool(x.get('subject')))
                    if score(ev) > score(existing):
                        _log_duplicate(existing, ev, pkey, reason='iid_better_score')
                        deduped[idx] = ev
                else:
                    seen_map[pkey] = len(deduped)
                    deduped.append(ev)
                continue

            start = str(ev.get('start') or '').strip()
            loc = _normalize_location_for_key(ev)
            norm_title = str(ev.get('raw_title') or ev.get('title') or '').strip().lower()
            key_start_loc = (start, ev.get('source') or ev.get('building') or '', loc, norm_title)

            if key_start_loc in seen_map:
                idx = seen_map[key_start_loc]
                existing = deduped[idx]
                def score(x):
                    return int(bool(x.get('room'))) + int(bool(x.get('professor'))) + int(bool(x.get('calendar_name'))) + int(bool(x.get('subject')))
                if score(ev) > score(existing):
                    _log_duplicate(existing, ev, key_start_loc, reason='sl_better_score')
                    deduped[idx] = ev
                # else keep existing
            else:
                seen_map[key_start_loc] = len(deduped)
                deduped.append(ev)
        except Exception:
            deduped.append(ev)
    filtered = deduped

    # ensure buildings var exists even if enrichment fails
    buildings = {}

    # Enrich events with calendar_name and parsed group/year when possible
    try:
        # load parser utilities (for group/year, and richer location/title parsing)
        try:
            from tools.event_parser import parse_group_from_string, parse_event, parse_location
        except Exception:
            parse_group_from_string = None
            parse_event = None

        for ev in filtered:
            try:
                src = ev.get('source')
                calendar = cmap.get(src) or {}
                fields = calendar_title_fields(parse_calendar_title(ev, calendar))
                if calendar.get('name'):
                    ev['calendar_name'] = calendar['name']
                else:
                    ev['calendar_name'] = ev.get('calendar_name') if ev.get('calendar_name') is not None else None

                # Enrich event using backend parser when available. This ensures we have
                # structured 'room' and 'building' values instead of free-form location strings.
                if parse_event:
                    try:
                        parsed = parse_event(ev)
                        # The shared schedule and room-calendar metadata take precedence.
                        parsed_room = parsed.get('room')
                        if fields.get('reservation'):
                            parsed_room = parse_location(ev.get('location') or '').get('room')
                        ev['room'] = ev.get('room') or calendar.get('room') or parsed_room or ''
                        ev['building'] = ev.get('building') or calendar.get('building') or parsed.get('building') or ''
                        ev['professor'] = (parsed.get('professor') or ev.get('professor') or None)
                        ev['subject'] = (parsed.get('subject') or ev.get('subject') or ev.get('title'))
                        ev['display_title'] = (parsed.get('display_title') or ev.get('display_title') or ev.get('title'))
                        # year/group extracted by parser from the raw title (e.g. "3rd year/30221")
                        if parsed.get('year'):
                            ev['year'] = parsed.get('year', '')
                            ev['group'] = parsed.get('group', '')
                            ev['group_display'] = parsed.get('group', '') or ''
                    except Exception:
                        # ignore parsing failure per-event
                        ev['room'] = ev.get('room') or ''
                        ev['building'] = ev.get('building') or ''
                else:
                    ev['room'] = ev.get('room') or ''
                    ev['building'] = ev.get('building') or ''

                if fields:
                    if not fields['professor'] and not fields['reservation']:
                        fields['professor'] = ev.get('professor') or ''
                    ev.update(fields, title=fields['display_title'], group_display=fields['group'])
                else:
                    ev.pop('organizer', None)

                # parse group/year — fallback to calendar name if parser didn't find it above
                if not ev.get('reservation') and not ev.get('year') and not ev.get('group'):
                    sample = ev.get('calendar_name') or ev.get('title') or ''
                    if parse_group_from_string:
                        try:
                            grp = parse_group_from_string(sample)
                            if grp and isinstance(grp, dict):
                                ev['year'] = grp.get('year', '')
                                ev['group'] = grp.get('group', '')
                                ev['group_display'] = grp.get('display', '')
                            else:
                                ev.setdefault('year', '')
                                ev.setdefault('group', '')
                                ev.setdefault('group_display', '')
                        except Exception:
                            ev.setdefault('year', '')
                            ev.setdefault('group', '')
                            ev.setdefault('group_display', '')
                    else:
                        ev.setdefault('year', '')
                        ev.setdefault('group', '')
                        ev.setdefault('group_display', '')
            except Exception:
                # tolerate per-event failures
                ev['calendar_name'] = ev.get('calendar_name') if ev.get('calendar_name') is not None else None
                ev['year'] = ev.get('year', '') or ''
                ev['group'] = ev.get('group', '') or ''
                ev['group_display'] = ev.get('group_display', '') or ''

    except Exception:
        # ignore enrichment failures
        pass

    # Extract buildings from enriched events (prefer structured 'building' field)
    buildings = {}
    for ev in filtered:
        b = (ev.get('building') or '').strip()
        # normalize empty vs None
        if b:
            # keep unique canonical building names
            if b not in buildings:
                buildings[b] = b
        else:
            # fallback: try to extract building code from room (e.g. BT503 -> BT)
            room = (ev.get('room') or '').strip()
            if room:
                import re
                m = re.match(r'^([A-Z]{1,3})', room.upper())
                if m:
                    code = m.group(1)
                    if code not in buildings:
                        buildings[code] = code

    return jsonify({
        'events': filtered,
        'buildings': buildings,
        'today': today.isoformat(),
        'tomorrow': tomorrow.isoformat()
    })


if __name__ == "__main__":
    # Periodic fetcher is already started at module import level
    # (see start_periodic_fetcher_if_needed call above)

    # Initialize DB and migrate any existing JSON configuration into it
    try:
        init_db()
        migrate_from_files()
        print('Initialized DB and migrated existing configs (if any).')
    except Exception:
        print('DB initialization or migration failed; continuing with file-based config if present.')

    # Disable the auto-reloader to avoid Playwright event-loop lifecycle issues
    # when the Flask debug reloader spawns child processes.
    # Allow overriding the port using the PORT environment variable so the
    # server can be started on a different port when 5000 is in use by the
    # system (e.g. macOS AirPlay Receiver). Default remains 5000.
    import os
    port = int(os.environ.get('PORT', '5000'))
    app.run(debug=os.environ.get('FLASK_DEBUG') == '1', use_reloader=False, port=port)
