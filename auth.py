"""
auth.py
=======
Authentication, sessions, CSRF protection and role/scope authorization for the
WIC Digital Clearance and Documents Request Management System.

Wire it up once in app.py::

    from auth import init_auth
    app.secret_key = os.environ["SECRET_KEY"]
    init_auth(app)

Assumed endpoints (the blueprints still to be written in routes/):
    public.login            -> login page, accepts ?portal=student|staff|admin&next=...
    public.landing          -> landing page
    student.dashboard, staff.dashboard, admin.dashboard   -> each portal's home

Design notes
------------
* Three strictly separate portals (database.PORTALS). The portal a person signed
  in through is stored in the session and must match their role.
* Passwords use PBKDF2-SHA256 (Werkzeug), which works on every Python build.
* Login throttling is derived from audit_logs, so it needs no extra table:
  5 failures for one ID within 15 minutes locks that ID until the window passes.
* CSRF: every POST/PUT/PATCH/DELETE must carry ``csrf_token`` (form field) or an
  ``X-CSRFToken`` header. In templates: ``<input type="hidden" name="csrf_token"
  value="{{ csrf_token() }}">``.
* Authenticated pages are sent with ``Cache-Control: no-store`` so the browser's
  back button cannot show them after logout.
"""
from __future__ import annotations

import hmac
import math
import secrets
import time
from datetime import timedelta
from functools import wraps

from datetime import datetime

from flask import abort, current_app, flash, g, jsonify, redirect, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from database import (
    ADMIN_PORTAL_ROLES, PORTAL_LABELS, PORTALS, ROLE_LABELS,
    audit, get_db, now_dt, now_str, query_one, TS_FMT,
)

# --------------------------------------------------------------------------
# Tunables (override in app.config with the same names if needed)
# --------------------------------------------------------------------------
MAX_FAILED_ATTEMPTS = 5
LOCKOUT_MINUTES = 15
IDLE_TIMEOUT_MINUTES = 30
MIN_PASSWORD_LENGTH = 8
HASH_METHOD = "pbkdf2:sha256:600000"
OVERRIDE_ROLES = ("school_admin", "admin")      # may override a clearance step

_DUMMY_HASH = generate_password_hash("not-a-real-password", method="pbkdf2:sha256:1000")
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


# --------------------------------------------------------------------------
# Passwords
# --------------------------------------------------------------------------
def hash_password(password: str) -> str:
    return generate_password_hash(password, method=HASH_METHOD)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return check_password_hash(password_hash, password)
    except (ValueError, TypeError):
        return False


def password_problems(password: str) -> list[str]:
    """Return a list of human-readable problems; empty means the password is acceptable."""
    problems = []
    if len(password or "") < MIN_PASSWORD_LENGTH:
        problems.append(f"Use at least {MIN_PASSWORD_LENGTH} characters.")
    if not any(c.isalpha() for c in password or ""):
        problems.append("Include at least one letter.")
    if not any(c.isdigit() for c in password or ""):
        problems.append("Include at least one number.")
    return problems


def change_password(user_id: int, current: str | None, new: str, *, require_current: bool = True,
                    db=None) -> list[str]:
    """Change a password. Returns a list of errors (empty on success, already committed)."""
    conn = db or get_db()
    row = conn.execute("SELECT password_hash FROM users WHERE id = ?", (user_id,)).fetchone()
    if not row:
        return ["Account not found."]
    if require_current and not verify_password(row["password_hash"], current or ""):
        return ["Your current password is incorrect."]
    problems = password_problems(new)
    if problems:
        return problems
    conn.execute("UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
                 (hash_password(new), now_str(), user_id))
    audit("auth.password_change", "user", user_id, db=conn)
    conn.commit()
    return []


# --------------------------------------------------------------------------
# Login throttling (uses audit_logs; details column holds the lower-cased login id)
# --------------------------------------------------------------------------
def _lockout_remaining_minutes(login_id: str, db) -> int:
    """Minutes left on a lockout, or 0 when the ID may try again."""
    key = login_id.lower()
    cutoff = (now_dt() - timedelta(minutes=LOCKOUT_MINUTES)).strftime(TS_FMT)
    row = db.execute(
        """SELECT COUNT(*) AS n, MAX(created_at) AS last_at FROM audit_logs
           WHERE action = 'auth.login_failed' AND details = ? AND created_at >= ?
             AND created_at > COALESCE((SELECT MAX(created_at) FROM audit_logs
                                        WHERE action = 'auth.login' AND details = ?), '')""",
        (key, cutoff, key),
    ).fetchone()
    if row["n"] < MAX_FAILED_ATTEMPTS:
        return 0
    last = datetime.strptime(row["last_at"], TS_FMT)
    left = timedelta(minutes=LOCKOUT_MINUTES) - (now_dt() - last)
    return max(1, math.ceil(left.total_seconds() / 60))


def authenticate(portal: str, login_id: str, password: str, db=None):
    """Check credentials for one portal. Returns ``(user_row, None)`` or ``(None, error_message)``.

    Wrong-portal and deactivated messages are only revealed after the password was
    verified, so the form cannot be used to discover which IDs exist.
    """
    conn = db or get_db()
    login_id = (login_id or "").strip()
    if portal not in PORTALS:
        return None, "Unknown portal."
    if not login_id or not password:
        return None, "Enter your ID and password."

    wait = _lockout_remaining_minutes(login_id, conn)
    if wait:
        return None, f"Too many failed attempts. Try again in about {wait} minute{'s' if wait != 1 else ''}."

    user = conn.execute("SELECT * FROM users WHERE login_id = ?", (login_id,)).fetchone()
    ok = verify_password(user["password_hash"] if user else _DUMMY_HASH, password)
    if not (user and ok):
        audit("auth.login_failed", "login", None, login_id.lower(),
              actor={"full_name": "Anonymous", "role": "anonymous"}, db=conn)
        conn.commit()
        return None, "Invalid ID or password."

    if not user["is_active"]:
        return None, "This account has been deactivated. Please contact the Registrar's Office."
    if user["role"] not in PORTALS[portal]:
        right = next(p for p, roles in PORTALS.items() if user["role"] in roles)
        return None, f"This account cannot sign in here. Please use the {PORTAL_LABELS[right]}."

    conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (now_str(), user["id"]))
    audit("auth.login", "user", user["id"], login_id.lower(),
          actor={"id": user["id"], "full_name": user["full_name"], "role": user["role"]}, db=conn)
    conn.commit()
    return user, None


# --------------------------------------------------------------------------
# Session handling
# --------------------------------------------------------------------------
def portal_for_role(role: str) -> str | None:
    return next((p for p, roles in PORTALS.items() if role in roles), None)


def home_url(portal: str | None) -> str:
    return url_for(f"{portal}.dashboard") if portal in PORTALS else url_for("public.landing")


def login_session(user, portal: str) -> None:
    """Start a fresh session (clears the old one to prevent session fixation)."""
    session.clear()
    session["uid"] = user["id"]
    session["portal"] = portal
    session["csrf"] = secrets.token_urlsafe(32)
    session["seen"] = time.time()
    session.permanent = True


def logout_session() -> None:
    if g.get("user"):
        audit("auth.logout", "user", g.user["id"])
        get_db().commit()
    session.clear()


def safe_next(target: str | None, fallback: str) -> str:
    """Only allow same-site relative redirects (blocks open-redirect via ?next=)."""
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return fallback


def _load_user() -> None:
    g.user = None
    g.portal = None
    g.session_expired = False
    if request.endpoint == "static":
        return
    uid = session.get("uid")
    if not uid:
        return
    idle = current_app.config.get("IDLE_TIMEOUT_MINUTES", IDLE_TIMEOUT_MINUTES) * 60
    now = time.time()
    if now - session.get("seen", 0) > idle:
        session.clear()
        g.session_expired = True
        return
    row = query_one("SELECT * FROM users WHERE id = ? AND is_active = 1", (uid,))
    portal = session.get("portal")
    if not row or portal not in PORTALS or row["role"] not in PORTALS[portal]:
        session.clear()
        return
    g.user = dict(row)
    g.portal = portal
    if now - session.get("seen", 0) > 60:      # avoid rewriting the cookie on every request
        session["seen"] = now


# --------------------------------------------------------------------------
# CSRF
# --------------------------------------------------------------------------
def csrf_token() -> str:
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


def _check_csrf() -> None:
    if request.method in _SAFE_METHODS or request.endpoint == "static":
        return
    sent = request.form.get("csrf_token") or request.headers.get("X-CSRFToken", "")
    expected = session.get("csrf", "")
    if not expected or not hmac.compare_digest(sent, expected):
        abort(400, description="Your session security token is missing or has expired. "
                               "Reload the page and try again.")


# --------------------------------------------------------------------------
# Decorators
# --------------------------------------------------------------------------
def _wants_json() -> bool:
    return request.is_json or request.headers.get("X-Requested-With") == "XMLHttpRequest"


def _unauthenticated(portal: str | None):
    if _wants_json():
        return jsonify(error="Please sign in again."), 401
    if g.get("session_expired"):
        flash("Your session expired due to inactivity. Please sign in again.", "warning")
    nxt = request.full_path.rstrip("?") if request.method == "GET" else None
    return redirect(url_for("public.login", portal=portal, next=nxt))


def login_required(view):
    """Any signed-in user, in whichever portal they used."""
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not g.get("user"):
            return _unauthenticated(None)
        return view(*args, **kwargs)
    return wrapper


def portal_required(portal: str):
    """Only users signed in through the given portal ('student', 'staff' or 'admin')."""
    def deco(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            if not g.get("user"):
                return _unauthenticated(portal)
            if g.portal != portal:
                abort(403)
            return view(*args, **kwargs)
        return wrapper
    return deco


def roles_required(*roles: str):
    """Restrict a view to specific roles (e.g. registrar-only pages inside the admin portal)."""
    def deco(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            if not g.get("user"):
                return _unauthenticated(portal_for_role(roles[0]) if roles else None)
            if g.user["role"] not in roles:
                abort(403)
            return view(*args, **kwargs)
        return wrapper
    return deco


# --------------------------------------------------------------------------
# Authorization helpers (data scope)
# --------------------------------------------------------------------------
def can_review_step(user: dict, step_no: int) -> bool:
    """Staff review only the clearance step their account is assigned to."""
    return bool(user) and user.get("step_no") == step_no


def can_override(user: dict) -> bool:
    return bool(user) and user["role"] in OVERRIDE_ROLES


def roster_scope(user: dict, alias: str = "r", db=None) -> tuple[str, list]:
    """SQL WHERE fragment limiting v_roster / v_step_queue rows to what ``user`` may see.

    * student                 -> only their own enrollments
    * registrar/school_admin/admin -> everybody
    * adviser / cashier / office   -> rows in staff_assignments (NULL column = wildcard);
      advisers with no assignment see nobody, other offices with none see everybody.
    """
    role = user["role"]
    if role == "student":
        return f"{alias}.user_id = ?", [user["id"]]
    if role in ADMIN_PORTAL_ROLES:
        return "1 = 1", []
    rows = (db or get_db()).execute(
        "SELECT department_id, year_level, section_id FROM staff_assignments WHERE user_id = ?",
        (user["id"],)).fetchall()
    if not rows:
        return ("1 = 0" if role == "adviser" else "1 = 1"), []
    clauses, params = [], []
    for a in rows:
        parts = []
        for col in ("department_id", "year_level", "section_id"):
            if a[col] is not None:
                parts.append(f"{alias}.{col} = ?")
                params.append(a[col])
        clauses.append("(" + " AND ".join(parts or ["1 = 1"]) + ")")
    return "(" + " OR ".join(clauses) + ")", params


def can_view_enrollment(user: dict, enrollment_id: int, db=None) -> bool:
    where, params = roster_scope(user, "r", db)
    row = (db or get_db()).execute(
        f"SELECT 1 FROM v_roster r WHERE r.enrollment_id = ? AND {where}", [enrollment_id, *params]).fetchone()
    return row is not None


# --------------------------------------------------------------------------
# App wiring
# --------------------------------------------------------------------------
def init_auth(app) -> None:
    app.config.setdefault("SESSION_COOKIE_HTTPONLY", True)
    app.config.setdefault("SESSION_COOKIE_SAMESITE", "Lax")
    app.config.setdefault("PERMANENT_SESSION_LIFETIME", timedelta(hours=8))
    if not app.secret_key:
        raise RuntimeError("Set app.secret_key (e.g. from the SECRET_KEY environment variable) before init_auth().")

    @app.before_request
    def _auth_before():
        _load_user()
        _check_csrf()

    @app.after_request
    def _auth_after(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        if g.get("user") and request.endpoint != "static":
            resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.context_processor
    def _auth_context():
        unread = 0
        if g.get("user"):
            row = query_one("SELECT COUNT(*) AS n FROM notifications WHERE user_id = ? AND is_read = 0",
                            (g.user["id"],))
            unread = row["n"]
        return {
            "csrf_token": csrf_token,
            "current_user": g.get("user"),
            "current_portal": g.get("portal"),
            "unread_notifications": unread,
            "ROLE_LABELS": ROLE_LABELS,
            "PORTAL_LABELS": PORTAL_LABELS,
        }
