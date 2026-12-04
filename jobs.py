"""In-memory job state (persisted to SQLite jobs.db), naming and cancel/delete."""
import datetime
import json
import os
import re
import sqlite3
import subprocess
import threading
import unicodedata

from config import DOWNLOADS_DIR, JOBS_DB, JOBS_FILE


NON_TERMINAL_STATUSES = {
    'queued', 'running', 'starting', 'downloading', 'cutting', 'unsilencing',
    'skipping unsilence', 'cropping', 'skipping cropping', 'subtitling',
    'skipping cutting', 'skipping subtitles', 'rendering',
}

_event_emitter = None


def set_event_emitter(fn):
    """Register a callback ``fn(event_name, job_id, payload)`` for live UI updates."""
    global _event_emitter
    _event_emitter = fn


def emit_job_event(event_name, job_id, payload):
    if _event_emitter is not None:
        try:
            _event_emitter(event_name, job_id, payload)
        except Exception:
            pass


def _connect_jobs_db(db_path=None):
    conn = sqlite3.connect(db_path or JOBS_DB, timeout=30.0)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('''
        CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY,
            data TEXT NOT NULL
        )
    ''')
    return conn


def load_jobs(db_path=None, json_path=None):
    """Load jobs from SQLite, migrating from legacy jobs.json on first run."""
    json_path = json_path or JOBS_FILE
    conn = _connect_jobs_db(db_path)
    try:
        count = conn.execute('SELECT COUNT(*) FROM jobs').fetchone()[0]
        if count == 0 and os.path.exists(json_path):
            try:
                with open(json_path, encoding='utf-8') as f:
                    legacy = json.load(f)
                if isinstance(legacy, dict) and legacy:
                    conn.executemany(
                        'INSERT OR REPLACE INTO jobs (id, data) VALUES (?, ?)',
                        [(jid, json.dumps(job, ensure_ascii=False, default=str))
                         for jid, job in legacy.items() if isinstance(job, dict)],
                    )
                    conn.commit()
            except Exception as e:
                print(f"warning: failed to migrate jobs.json to SQLite: {e}")

        rows = conn.execute('SELECT id, data FROM jobs').fetchall()
        loaded = {}
        for jid, raw in rows:
            try:
                loaded[jid] = json.loads(raw)
            except Exception as e:
                print(f"warning: failed to decode job {jid}: {e}")
        return loaded
    finally:
        conn.close()


def _fingerprint(job):
    return json.dumps({k: v for k, v in job.items() if k != 'updated_at'},
                      sort_keys=True, default=str)


def _persist_single_job(job_id, job, now=None, db_path=None):
    conn = _connect_jobs_db(db_path)
    try:
        if job is None:
            conn.execute('DELETE FROM jobs WHERE id = ?', (job_id,))
        else:
            conn.execute(
                'INSERT OR REPLACE INTO jobs (id, data) VALUES (?, ?)',
                (job_id, json.dumps(job, ensure_ascii=False, default=str)),
            )
        conn.commit()
    finally:
        conn.close()


def save_job(job_id, db_path=None):
    """Persist a single job row to SQLite if changed (or delete if removed)."""
    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    try:
        job = active_jobs.get(job_id)
        if job is None:
            _job_fingerprints.pop(job_id, None)
            _persist_single_job(job_id, None, db_path=db_path)
            return
        fp = _fingerprint(job)
        if _job_fingerprints.get(job_id) != fp:
            job['updated_at'] = now
            _job_fingerprints[job_id] = fp
            _persist_single_job(job_id, job, db_path=db_path)
    except Exception as e:
        print(f"warning: failed to save job {job_id}: {e}")


def save_jobs(db_path=None):
    """Persist only changed/removed jobs to SQLite, stamping ``updated_at``."""
    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    try:
        deleted = [jid for jid in list(_job_fingerprints) if jid not in active_jobs]
        to_upsert = []
        for job_id, job in list(active_jobs.items()):
            fp = _fingerprint(job)
            if _job_fingerprints.get(job_id) != fp:
                job['updated_at'] = now
                _job_fingerprints[job_id] = fp
                to_upsert.append((job_id, json.dumps(job, ensure_ascii=False, default=str)))

        if not deleted and not to_upsert:
            return

        conn = _connect_jobs_db(db_path)
        try:
            for jid in deleted:
                _job_fingerprints.pop(jid, None)
                conn.execute('DELETE FROM jobs WHERE id = ?', (jid,))
            if to_upsert:
                conn.executemany('INSERT OR REPLACE INTO jobs (id, data) VALUES (?, ?)', to_upsert)
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        print(f"warning: failed to save jobs db: {e}")


def mark_interrupted_jobs(jobs_dict):
    """Mark any jobs left in a non-terminal status as ``interrupted``."""
    changed = False
    for job in jobs_dict.values():
        if not isinstance(job, dict):
            continue
        if job.get('status') in NON_TERMINAL_STATUSES:
            prev_status = job.get('status')
            job['status'] = 'interrupted'
            job.setdefault('log', []).append(
                f'job interrupted by server restart (was: {prev_status})'
            )
            changed = True
        if job.get('render_status') == 'rendering':
            job['render_status'] = 'interrupted'
            job['render_error'] = 'Render interrupted by server restart'
            job.setdefault('log', []).append('editor render interrupted by server restart')
            changed = True
    return changed


active_jobs = load_jobs()
_had_interrupted = mark_interrupted_jobs(active_jobs)
# fingerprints of the jobs as loaded: untouched legacy jobs keep their dates
_job_fingerprints = {jid: _fingerprint(j) for jid, j in active_jobs.items()}
jobs_lock = threading.RLock()  # Thread-safe reentrant access to active_jobs
if _had_interrupted:
    save_jobs()

# ── Cancel support ────────────────────────────────────────────────────
# Each job can be cancelled via the /cancel-job/<job_id> endpoint.
# ``job_cancel_events`` stores a threading.Event per job that the
# background_pipeline thread checks between major steps.
# ``_active_subprocesses`` maps job_id → subprocess.Popen so we can
# kill long-running subprocesses (e.g. subtitle generation) on cancel.
job_cancel_events: dict[str, threading.Event] = {}
_active_subprocesses: dict[str, subprocess.Popen] = {}


def update_job(job_id, status=None, log=None, **kwargs):
    """Mutate the job dictionary stored in ``active_jobs`` and persist that row."""
    with jobs_lock:
        job = active_jobs.setdefault(job_id, {})
        if status is not None:
            job['status'] = status
        if log is not None:
            job.setdefault('log', []).append(log)
            try:
                print(f"[job {job_id}] {log}")
            except Exception:
                pass
        job.update(kwargs)
        save_job(job_id)
        snapshot = {
            'job_id': job_id,
            'status': job.get('status'),
            'cancellable': job.get('status', '') in NON_TERMINAL_STATUSES,
            'video': job.get('video'),
            'srt': job.get('srt'),
            'ass': job.get('ass'),
            'msg': job.get('msg'),
            'render_status': job.get('render_status'),
            'render_progress': job.get('render_progress'),
            'render_error': job.get('render_error'),
            'render_preview': job.get('render_preview'),
            'log': (job.get('log') or [])[-20:],
        }
    emit_job_event('job_update', job_id, snapshot)


def make_project_name(label, when=None):
    """Build a project name: <source name>_YYYY-MM-DD_HH-MM-SS."""
    when = when or datetime.datetime.now()
    label = unicodedata.normalize('NFKC', label or '').strip()
    label = re.sub(r'[^\w\- ]', '', label, flags=re.UNICODE)
    label = re.sub(r'\s+', '_', label).strip('_-')[:60] or 'project'
    return f"{label}_{when.strftime('%Y-%m-%d_%H-%M-%S')}"


def fetch_youtube_title(url):
    """Return the video title via yt-dlp, or None if it can't be fetched."""
    try:
        r = subprocess.run(
            ["yt-dlp", "--no-warnings", "--skip-download", "--no-playlist",
             "--print", "title", url],
            capture_output=True, text=True, encoding='utf-8', timeout=30)
        lines = [l.strip() for l in r.stdout.splitlines() if l.strip()]
        return lines[0] if lines else None
    except Exception:
        return None


def request_cancel(job_id):
    """Cancel a running job or editor render.

    Sets the threading.Event that the pipeline/render checks and kills any
    active subprocess (e.g. subtitle generation or ffmpeg render) tied to it.
    """
    for key in (job_id, f"render:{job_id}"):
        cancel_evt = job_cancel_events.get(key)
        if cancel_evt:
            cancel_evt.set()

        proc = _active_subprocesses.pop(key, None)
        if proc and proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except Exception:
                pass

    snapshot = None
    with jobs_lock:
        if job_id in active_jobs:
            job = active_jobs[job_id]
            if job.get('render_status') == 'rendering' and job.get('status') not in NON_TERMINAL_STATUSES:
                job['render_status'] = 'cancelled'
                job['render_error'] = 'Render cancelled by user'
                job.setdefault('log', []).append('render cancelled by user')
            else:
                job['status'] = 'cancelled'
                job.setdefault('log', []).append('job cancelled by user')
            save_job(job_id)
            snapshot = {
                'job_id': job_id,
                'status': job.get('status'),
                'cancellable': False,
                'video': job.get('video'),
                'srt': job.get('srt'),
                'ass': job.get('ass'),
                'msg': job.get('msg'),
                'render_status': job.get('render_status'),
                'render_progress': job.get('render_progress'),
                'render_error': job.get('render_error'),
                'render_preview': job.get('render_preview'),
                'log': (job.get('log') or [])[-20:],
            }
    if snapshot is not None:
        emit_job_event('job_update', job_id, snapshot)


def remove_job(job_id):
    """Delete a job and its files. Returns False if the job doesn't exist."""
    with jobs_lock:
        job = active_jobs.pop(job_id, None)
        if not job:
            return False
        save_job(job_id)
    for key in ('video', 'srt', 'ass'):
        if job.get(key):
            try:
                os.remove(os.path.join(DOWNLOADS_DIR, job[key]))
            except Exception:
                pass
    return True


# ---------------------------------------------------------------------------
# Dates and grouping for the Projects tab
# ---------------------------------------------------------------------------

_DATE_FMT = '%Y-%m-%d %H:%M:%S'
_MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July',
           'August', 'September', 'October', 'November', 'December']
_WEEKDAYS = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']


def _parse_ts(value):
    try:
        return datetime.datetime.strptime(value, _DATE_FMT)
    except (TypeError, ValueError):
        return None


def _file_mtime(job):
    for key in ('video', 'srt', 'ass'):
        if job.get(key):
            path = os.path.join(DOWNLOADS_DIR, job[key])
            if os.path.exists(path):
                return datetime.datetime.fromtimestamp(os.path.getmtime(path))
    return None


def project_dates(job_id, job):
    """Return ``(created, updated)`` datetimes (either may be None).

    Older projects have no stored dates, so fall back to the timestamp in the
    job id (``J<epoch>``) and then to the modification time of the video file.
    """
    mtime = _file_mtime(job)
    created = _parse_ts(job.get('created_at'))
    if created is None:
        m = re.fullmatch(r'J(\d{9,10})(?:-\w+)?', job_id or '')
        if m:
            created = datetime.datetime.fromtimestamp(int(m.group(1)))
    created = created or mtime
    updated = _parse_ts(job.get('updated_at')) or mtime or created
    if created and updated and updated < created:
        updated = created
    return created, updated


def date_label(day, today=None):
    if day is None:
        return 'Unknown date'
    today = today or datetime.date.today()
    text = f"{day.day} {_MONTHS[day.month - 1]} {day.year}"
    if day == today:
        return f"Today · {text}"
    if day == today - datetime.timedelta(days=1):
        return f"Yesterday · {text}"
    return f"{_WEEKDAYS[day.weekday()]}, {text}"


def group_projects(sort='created'):
    """Projects grouped by day, newest first.

    ``sort`` is ``'created'`` or ``'updated'`` and decides both the order and
    which date the groups are based on.
    """
    with jobs_lock:
        items = [(jid, dict(job)) for jid, job in active_jobs.items()]
    rows = []
    for jid, job in items:
        created, updated = project_dates(jid, job)
        rows.append({'id': jid, 'job': job, 'name': job.get('name') or jid,
                     'created': created, 'updated': updated,
                     'key': updated if sort == 'updated' else created})
    rows.sort(key=lambda r: r['key'] or datetime.datetime.min, reverse=True)
    groups = []
    for r in rows:
        day = r['key'].date() if r['key'] else None
        if not groups or groups[-1]['day'] != day:
            groups.append({'day': day, 'label': date_label(day), 'items': []})
        groups[-1]['items'].append(r)
    return groups
