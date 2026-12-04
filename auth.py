"""Session login, CSRF protection, and login rate limiting for the web UI."""
import hmac
import secrets
import threading
import time

from flask import abort, flash, jsonify, redirect, render_template, request, session, url_for
from flask_login import LoginManager, UserMixin, login_required, login_user, logout_user

import config


# --- login support --------------------------------------------------------
login_manager = LoginManager()
login_manager.login_view = 'login'

_LOGIN_RATE_LIMIT_MAX = 5
_LOGIN_RATE_LIMIT_WINDOW = 60.0
_login_attempts: dict[str, list[float]] = {}
_login_attempts_lock = threading.Lock()


class User(UserMixin):
    def __init__(self, id):
        self.id = id


@login_manager.user_loader
def load_user(user_id):
    if user_id and hmac.compare_digest(user_id.encode('utf-8'), config.ADMIN_USER.encode('utf-8')):
        return User(config.ADMIN_USER)
    return None


def get_csrf_token() -> str:
    """Return the per-session CSRF token, creating one if needed."""
    token = session.get('_csrf_token')
    if not token:
        token = secrets.token_urlsafe(32)
        session['_csrf_token'] = token
    return token


def _client_ip() -> str:
    return (request.remote_addr or 'unknown').strip()


def _is_rate_limited(ip: str, now: float | None = None) -> bool:
    now = time.monotonic() if now is None else now
    cutoff = now - _LOGIN_RATE_LIMIT_WINDOW
    with _login_attempts_lock:
        recent = [ts for ts in _login_attempts.get(ip, []) if ts > cutoff]
        _login_attempts[ip] = recent
        return len(recent) >= _LOGIN_RATE_LIMIT_MAX


def _record_failed_attempt(ip: str, now: float | None = None) -> None:
    now = time.monotonic() if now is None else now
    cutoff = now - _LOGIN_RATE_LIMIT_WINDOW
    with _login_attempts_lock:
        recent = [ts for ts in _login_attempts.get(ip, []) if ts > cutoff]
        recent.append(now)
        _login_attempts[ip] = recent


def _clear_failed_attempts(ip: str) -> None:
    with _login_attempts_lock:
        _login_attempts.pop(ip, None)


def check_csrf():
    """Enforce CSRF token on state-changing UI requests (exempting token-authed API)."""
    if request.method not in ('POST', 'PUT', 'PATCH', 'DELETE'):
        return None
    if request.blueprint == 'api_v1':
        return None
    expected = session.get('_csrf_token', '')
    supplied = (
        request.form.get('csrf_token')
        or request.headers.get('X-CSRFToken')
        or request.headers.get('X-CSRF-Token')
        or ''
    )
    if not expected or not supplied or not hmac.compare_digest(supplied, expected):
        if request.is_json or request.path.startswith('/api/'):
            return jsonify({'ok': False, 'error': 'Invalid or missing CSRF token'}), 400
        abort(400, description='Invalid or missing CSRF token')
    return None


def login():
    if request.method == 'POST':
        ip = _client_ip()
        if _is_rate_limited(ip):
            flash("Too many failed login attempts. Please wait a minute and try again.", "danger")
            return render_template('login.html'), 429

        username = request.form.get('username') or ''
        password = request.form.get('password') or ''
        user_ok = hmac.compare_digest(username.encode('utf-8'), config.ADMIN_USER.encode('utf-8'))
        pass_ok = hmac.compare_digest(password.encode('utf-8'), config.ADMIN_PASS.encode('utf-8'))
        if user_ok and pass_ok:
            _clear_failed_attempts(ip)
            user = User(config.ADMIN_USER)
            login_user(user)
            flash("Logged in successfully", "success")
            return redirect(url_for('video_cut'))

        _record_failed_attempt(ip)
        flash("Invalid credentials", "danger")
    return render_template('login.html')


@login_required
def logout():
    logout_user()
    flash("Logged out", "info")
    return redirect(url_for('login'))


def register(app):
    """Attach auth routes and CSRF protection to ``app``."""
    app.jinja_env.globals['csrf_token'] = get_csrf_token
    app.before_request(check_csrf)
    app.add_url_rule('/login', methods=['GET', 'POST'], view_func=login)
    app.add_url_rule('/logout', view_func=logout)
