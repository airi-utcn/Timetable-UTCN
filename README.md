# UTCN Timetable

UTCN Timetable brings the Technical University of Cluj-Napoca’s published Outlook room calendars into one searchable schedule. Students can follow their group, staff can check room availability, and campus screens can show what’s on now and what’s next.

[User and admin guide](GUIDE.md) · [Docker quick start](#docker-quick-start) · [Local development](#local-development) · [VM deployment](deployment/README.md)

## Using the timetable

| View | What you can do |
| --- | --- |
| **Schedule** | Switch between Day, Week and Browse. Search by course, professor, room or group. Open an event for its activity type, location and last successful calendar import. |
| **Groups** | Browse groups by study year for the next 60 days, or enter a group number and choose **View schedule**. Other filters stay in place. |
| **Live** | Filter by building to see classes in progress, upcoming classes and tomorrow’s schedule. |
| **Display** | Open a full-screen board with rotating **Now** and **Next** lists for campus TVs. |

### Find and share your classes

- Select `30223` to include all its subgroups. Enter `30223.1`, `30223/1` or `30223-1` for subgroup 1 alone. Clear the group filter to see classes listed only by study year.
- Look for color-coded activity labels such as **Lecture**, **Laboratory** and **Seminar**. Room-only bookings appear as **Room reserved**.
- Star frequently used rooms in the calendar sidebar. Favorites stay in your browser. **Share** creates a link with the selected date, view, filters and calendars.

### Check room availability

Use **Find available rooms** to check the next hour or a custom interval. This does not reserve a room.

**Verified free** means every enabled calendar for that room was imported successfully within the last two hours, covers the requested dates and shows no conflicting event. Failed, stale or incomplete imports leave availability unknown.

### Set up a campus TV

Open `/?tv=1` for all buildings or bookmark a building directly, for example `/?tv=1&building=AIRI`. On a TV remote, press **OK** to open the building list, move with **↑** and **↓**, then press **OK** to select.

## Docker quick start

From the repository root, copy the example configuration if you don’t already have a `.env` file.

```sh
cp -n .env.example .env
```

Set both values in `.env` before starting Docker Compose.

| Variable | Value |
| --- | --- |
| `ADMIN_PASSWORD` | A unique password of at least 12 characters for the default `admin` account |
| `FLASK_SECRET` | A random session secret of at least 32 characters. Generate one with `openssl rand -hex 32`. |

```sh
docker compose up --build -d
docker compose logs -f timetable
```

Open the [timetable](http://127.0.0.1:5000/) or sign in to [Admin](http://127.0.0.1:5000/admin). If port 5000 is busy, set `HOST_PORT` in `.env` and use that port in both links.

On startup, the container loads the room inventory from `config/Rooms_PUBLISHER_HTML-ICS(in).csv` and starts importing enabled calendars. The [health check](http://127.0.0.1:5000/health) can pass while the first import is still running. Check **Admin** for progress and per-calendar errors.

Press **Ctrl+C** to leave the logs. Run `docker compose down` to stop the stack and keep its named volumes.

## Local development

Use Python 3.12 and Node.js 22.12+ with npm. Configure `.env` as above. From the repository root, install the dependencies, build the public and admin interfaces, and load the room inventory.

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.lock pytest
python -m playwright install chromium

(cd frontend && npm ci && npm run build)
python tools/init_db.py
python tools/populate_calendars_from_csv.py
python app.py
```

Flask serves the built app at [127.0.0.1:5000](http://127.0.0.1:5000/). The first request starts background imports. To work offline with existing data, start Flask with `DISABLE_BACKGROUND_TASKS=1 python app.py`.

For live frontend updates, run Vite in a second terminal from the repository root.

```sh
cd frontend
npm run dev -- --host 127.0.0.1
```

Open [127.0.0.1:5173](http://127.0.0.1:5173/) for the public UI. Vite proxies schedule requests to Flask. Use Flask directly for `/admin` and rebuild after admin UI changes. If you change Flask’s `PORT`, set `VITE_BACKEND_URL` to the matching backend URL when starting Vite.

### Tests and production build

Run these checks from the repository root with the virtual environment active.

```sh
python -m pytest -q
(cd frontend && TZ=Europe/Bucharest npm test -- --run)
(cd frontend && npm run build)
```

## Calendar imports and administration

In [Admin](http://127.0.0.1:5000/admin), add a published calendar, upload a room inventory CSV, or choose **Import all**. If an import fails, inspect the calendar’s last successful check and use **Retry failed calendars**. The previous events may still appear in the timetable.

| Component | Responsibility |
| --- | --- |
| [Importer](tools/run_full_extraction.py) | Fetches ICS feeds, expands recurring events and uses Playwright for Outlook HTML fallback. |
| [Schedule builder](tools/build_schedule_by_room.py) | Combines per-calendar snapshots with room metadata and [parsed titles](tools/title_parser.py) in `playwright_captures/schedule_by_room.json`. |
| [Flask](app.py) | Stores calendar settings and manual events in `data/app.db`. Serves the UI and JSON endpoints such as `/events.json?group=30223`. |
| [React](frontend/src) | Renders the timetable, room finder, live board, TV display and admin workspace. |

For examples of how to publish classes and room bookings, see [event titles and room reservations](GUIDE.md#event-titles-and-room-reservations).

## Deployment

Keep `.env` private and set `SESSION_COOKIE_SECURE=1` when serving over HTTPS. To retain an admin-uploaded inventory across container restarts, set `KEEP_VOLUME_CSV=1`. Otherwise the container restores the CSV shipped with the image when the files differ.

[GitHub Actions](.github/workflows/ci-and-publish.yml) tests changes and publishes a smoke-tested image to GitHub Container Registry after eligible pull requests merge into `main`. See the [VM deployment guide](deployment/README.md) for timer setup, volume preservation and rollback.

## License

This project is distributed under a [proprietary license](LICENSE).
