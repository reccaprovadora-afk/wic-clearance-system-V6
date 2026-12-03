"""
database.py
===========
SQLite schema, shared constants and data-access helpers for the WIC Digital
Clearance and Documents Request Management System.

Every module (app.py, seed.py, routes/*) imports its constants, schema and
low-level helpers from here so there is exactly one definition of the data model.

Conventions
-----------
* Timestamps are naive Philippine Standard Time (UTC+8): ``YYYY-MM-DD HH:MM:SS``.
  Dates are ``YYYY-MM-DD``. Use ``now_str()`` instead of SQLite's clock.
* Money is REAL pesos rounded to 2 decimals (see ``money()``).
* Enumerations are stored as short lower-case codes; use the ``*_LABELS`` dicts
  for display text.
* Accounts are deactivated (``is_active = 0``), not deleted, so history stays
  meaningful. ``audit_logs`` is append-only (enforced by triggers).
* One ``enrollments`` row = one student in one term. COR rows, fee items, the
  tuition ledger and the 8 clearance steps all hang off the enrollment, so the
  active term and archived terms are queried the same way.
"""
from __future__ import annotations

import json
import os
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import current_app, g, has_app_context, has_request_context, request

# --------------------------------------------------------------------------
# Paths and upload rules
# --------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
INSTANCE_DIR = BASE_DIR / "instance"
DB_PATH = Path(os.environ.get("WIC_DB_PATH", str(INSTANCE_DIR / "wic_clearance.db")))
STATIC_DIR = BASE_DIR / "static"
UPLOAD_ROOT = STATIC_DIR / "uploads"
UPLOAD_SUBDIRS = ("clearance", "reviews")      # student submissions / reviewer files
FORMS_DIR = STATIC_DIR / "forms"               # downloadable sample forms

MAX_UPLOAD_BYTES = 5 * 1024 * 1024             # 5 MB (also MAX_CONTENT_LENGTH)
ALLOWED_EXTENSIONS = {"pdf", "jpg", "jpeg", "png"}
MIME_BY_EXT = {
    "pdf": "application/pdf",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
}

SCHEMA_VERSION = 1

# --------------------------------------------------------------------------
# Time helpers (Philippines has no DST, so a fixed UTC+8 offset is exact)
# --------------------------------------------------------------------------
PH_TZ = timezone(timedelta(hours=8))
TS_FMT = "%Y-%m-%d %H:%M:%S"
DATE_FMT = "%Y-%m-%d"


def now_dt() -> datetime:
    """Current Philippine time as a naive datetime (no microseconds)."""
    return datetime.now(PH_TZ).replace(tzinfo=None, microsecond=0)


def now_str() -> str:
    return now_dt().strftime(TS_FMT)


def today_str() -> str:
    return now_dt().strftime(DATE_FMT)


def money(value) -> float:
    """Round to centavos; None becomes 0.0."""
    return round(float(value or 0) + 0.0, 2)


def peso(value) -> str:
    """Format as Philippine pesos, e.g. 12345.5 -> '\u20b112,345.50'."""
    return "\u20b1{:,.2f}".format(money(value))


# --------------------------------------------------------------------------
# Domain constants
# --------------------------------------------------------------------------
YEAR_LEVELS = ("Grade 11", "Grade 12", "1st Year", "2nd Year", "3rd Year", "4th Year")
LEVEL_GROUPS = ("SHS", "College")
YEAR_LEVELS_BY_GROUP = {
    "SHS": ("Grade 11", "Grade 12"),
    "College": ("1st Year", "2nd Year", "3rd Year", "4th Year"),
}
YEAR_ORDER = {"Grade 11": 1, "Grade 12": 2, "1st Year": 1, "2nd Year": 2, "3rd Year": 3, "4th Year": 4}

ROLES = ("student", "adviser", "cashier", "office", "registrar", "school_admin", "admin")
ROLE_LABELS = {
    "student": "Student",
    "adviser": "Subject Teacher / Adviser",
    "cashier": "Cashier",
    "office": "Clearance Office",
    "registrar": "Registrar",
    "school_admin": "School Administrator",
    "admin": "System Administrator",
}
# Strict portal separation: which roles may sign in at which portal.
PORTALS = {
    "student": ("student",),
    "staff": ("adviser", "cashier", "office"),
    "admin": ("registrar", "school_admin", "admin"),
}
PORTAL_LABELS = {
    "student": "Student Portal",
    "staff": "Adviser & Office Portal",
    "admin": "Admin & Registrar Portal",
}
PORTAL_ID_LABELS = {
    "student": "Student ID Number",
    "staff": "Staff ID / Username",
    "admin": "Admin / Registrar ID",
}
STAFF_ROLES = PORTALS["staff"]
ADMIN_PORTAL_ROLES = PORTALS["admin"]

# The 8 sequential signatory steps. Source of truth for seed.py and the UI;
# seeded into clearance_step_defs so SQL can join on it.
CLEARANCE_STEPS = (
    {"no": 1, "key": "teachers", "title": "Subject Teachers Signature", "short": "Teachers",
     "office": "Subject Teachers / Advisers", "handler": "Adviser", "role": "adviser",
     "description": "Each subject teacher confirms that your class requirements, projects and grades for the term are complete."},
    {"no": 2, "key": "cashier", "title": "Cashier", "short": "Cashier",
     "office": "Cashier's Office", "handler": "Office", "role": "cashier",
     "description": "Confirms that your account is settled or covered by an approved payment arrangement."},
    {"no": 3, "key": "library", "title": "Libraries/Property Custodian", "short": "Library",
     "office": "Library and Property Office", "handler": "Office", "role": "office",
     "description": "Confirms that all borrowed books, equipment and school property have been returned."},
    {"no": 4, "key": "academic", "title": "Academic Affair Officer", "short": "Academic",
     "office": "Academic Affairs Office", "handler": "Office", "role": "office",
     "description": "Evaluates your academic standing, subject load and any incomplete grades."},
    {"no": 5, "key": "processing", "title": "Processing Officer", "short": "Processing",
     "office": "Enrollment Processing Unit", "handler": "Office", "role": "office",
     "description": "Checks your enrollment forms and supporting documents."},
    {"no": 6, "key": "guidance", "title": "Guidance Marketing Officer", "short": "Guidance",
     "office": "Guidance and Marketing Office", "handler": "Office", "role": "office",
     "description": "Confirms your student information sheet and guidance requirements."},
    {"no": 7, "key": "registrar", "title": "Registrar SHS Coordinator", "short": "SHS Registrar",
     "office": "Registrar's Office, SHS Desk", "handler": "Office", "role": "office",
     "description": "Verifies your academic records and credentials on file."},
    {"no": 8, "key": "admin", "title": "School Administrator", "short": "Administrator",
     "office": "Office of the School Administrator", "handler": "Admin", "role": "school_admin",
     "description": "Gives the final institutional sign-off once every other office has approved."},
)
TOTAL_STEPS = len(CLEARANCE_STEPS)
STEP_BY_NO = {s["no"]: s for s in CLEARANCE_STEPS}

# clearance_steps.status codes -> display labels
STEP_STATUSES = ("locked", "pending", "submitted", "returned", "hold", "approved")
STEP_STATUS_LABELS = {
    "approved": "Approved",
    "submitted": "Submitted / Under Review",
    "returned": "Returned with Remarks",
    "hold": "Clearance Hold",
    "pending": "Pending",
    "locked": "Locked",
}
# Derived per-enrollment status (v_roster.status)
ENROLLMENT_STATUS_LABELS = {
    "not_started": "Not Started",
    "in_progress": "In Progress",
    "hold": "On Clearance Hold",
    "ready": "Ready for Enrollment",
    "enrolled": "Officially Enrolled",
}

DOC_TYPES = (
    "Certificate of Grades",
    "Good Moral Character",
    "Certificate of Enrollment",
    "Transcript of Records",
)
DOC_STATUSES = ("pending", "processing", "ready", "completed", "returned")
DOC_STATUS_LABELS = {
    "pending": "Pending",
    "processing": "Processing",
    "ready": "Ready for Release / Pickup",
    "completed": "Completed",
    "returned": "Returned / Remarks",
}

LEDGER_TYPES = ("Payment", "Discount", "Scholarship", "Adjustment", "Refund")
SEMESTERS = ("1st Semester", "2nd Semester", "Summer")

# --------------------------------------------------------------------------
# SQL schema
# --------------------------------------------------------------------------
_YL = "'Grade 11','Grade 12','1st Year','2nd Year','3rd Year','4th Year'"
_NOW = "(datetime('now', '+8 hours'))"

TABLES_SQL = f"""
CREATE TABLE IF NOT EXISTS settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT {_NOW}
);

CREATE TABLE IF NOT EXISTS terms (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    code        TEXT NOT NULL UNIQUE,                 -- e.g. 2026-1
    school_year TEXT NOT NULL,                        -- e.g. 2026-2027
    semester    TEXT NOT NULL CHECK (semester IN ('1st Semester','2nd Semester','Summer')),
    label       TEXT NOT NULL,                        -- e.g. AY 2026-2027 \u00b7 1st Semester
    start_date  TEXT,
    end_date    TEXT,
    is_active   INTEGER NOT NULL DEFAULT 0 CHECK (is_active IN (0,1)),
    archived_at TEXT,
    created_at  TEXT NOT NULL DEFAULT {_NOW}
);
-- at most one active term; every other term is a read-only archive
CREATE UNIQUE INDEX IF NOT EXISTS ux_terms_single_active ON terms(is_active) WHERE is_active = 1;

CREATE TABLE IF NOT EXISTS clearance_step_defs (
    step_no       INTEGER PRIMARY KEY CHECK (step_no BETWEEN 1 AND 8),
    step_key      TEXT NOT NULL UNIQUE,
    title         TEXT NOT NULL,
    short_title   TEXT NOT NULL,
    office_name   TEXT NOT NULL,
    handler       TEXT NOT NULL CHECK (handler IN ('Adviser','Office','Admin')),
    reviewer_role TEXT NOT NULL CHECK (reviewer_role IN ('adviser','cashier','office','school_admin')),
    description   TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS step_requirements (          -- per-office pre-submission checklist
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    step_no    INTEGER NOT NULL REFERENCES clearance_step_defs(step_no) ON DELETE CASCADE,
    label      TEXT NOT NULL,
    detail     TEXT NOT NULL DEFAULT '',
    is_required INTEGER NOT NULL DEFAULT 1 CHECK (is_required IN (0,1)),
    sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS step_forms (                 -- downloadable sample forms (static/forms/)
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    step_no     INTEGER NOT NULL REFERENCES clearance_step_defs(step_no) ON DELETE CASCADE,
    title       TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    filename    TEXT NOT NULL,
    sort_order  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS deficiency_tags (            -- categorized tags for "Return with Remarks"
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    step_no  INTEGER REFERENCES clearance_step_defs(step_no) ON DELETE CASCADE,   -- NULL = any step
    category TEXT NOT NULL,
    label    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS departments (                -- SHS strands and College programs
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    code        TEXT NOT NULL UNIQUE COLLATE NOCASE,
    name        TEXT NOT NULL,
    level_group TEXT NOT NULL CHECK (level_group IN ('SHS','College')),
    is_active   INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0,1)),
    created_at  TEXT NOT NULL DEFAULT {_NOW}
);

CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    login_id      TEXT NOT NULL UNIQUE COLLATE NOCASE,   -- Student ID / Staff ID / Admin ID
    password_hash TEXT NOT NULL,
    full_name     TEXT NOT NULL,                         -- "Surname, Given Name M."
    role          TEXT NOT NULL CHECK (role IN ('student','adviser','cashier','office','registrar','school_admin','admin')),
    step_no       INTEGER REFERENCES clearance_step_defs(step_no),   -- signatory step handled
    position      TEXT,
    office_name   TEXT,
    email         TEXT,
    contact_no    TEXT,
    is_active     INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0,1)),
    last_login_at TEXT,
    created_at    TEXT NOT NULL DEFAULT {_NOW},
    updated_at    TEXT NOT NULL DEFAULT {_NOW},
    CHECK (
        (role = 'student'      AND step_no IS NULL) OR
        (role = 'adviser'      AND step_no = 1) OR
        (role = 'cashier'      AND step_no = 2) OR
        (role = 'office'       AND step_no BETWEEN 3 AND 7) OR
        (role = 'school_admin' AND step_no = 8) OR
        (role IN ('registrar','admin') AND step_no IS NULL)
    )
);

CREATE TABLE IF NOT EXISTS sections (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    department_id INTEGER NOT NULL REFERENCES departments(id) ON DELETE CASCADE,
    year_level    TEXT NOT NULL CHECK (year_level IN ({_YL})),
    name          TEXT NOT NULL,                         -- e.g. STEM 11-A, BSIT 3-A
    adviser_id    INTEGER REFERENCES users(id) ON DELETE SET NULL,
    is_active     INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0,1)),
    UNIQUE (department_id, year_level, name)
);

-- Which students a staff account can see. NULL column = wildcard.
-- Advisers with no rows see nobody; offices with no rows see everybody.
CREATE TABLE IF NOT EXISTS staff_assignments (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    department_id INTEGER REFERENCES departments(id) ON DELETE CASCADE,
    year_level    TEXT CHECK (year_level IS NULL OR year_level IN ({_YL})),
    section_id    INTEGER REFERENCES sections(id) ON DELETE CASCADE,
    subjects      TEXT                                   -- informational, comma-separated codes
);

CREATE TABLE IF NOT EXISTS students (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id          INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
    sex              TEXT CHECK (sex IS NULL OR sex IN ('Male','Female')),
    guardian_name    TEXT,
    guardian_contact TEXT,
    created_at       TEXT NOT NULL DEFAULT {_NOW}
);

CREATE TABLE IF NOT EXISTS enrollments (                -- student x term (placement + clearance record)
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    student_id       INTEGER NOT NULL REFERENCES students(id) ON DELETE CASCADE,
    term_id          INTEGER NOT NULL REFERENCES terms(id) ON DELETE RESTRICT,
    department_id    INTEGER NOT NULL REFERENCES departments(id) ON DELETE RESTRICT,
    year_level       TEXT NOT NULL CHECK (year_level IN ({_YL})),
    section_id       INTEGER NOT NULL REFERENCES sections(id) ON DELETE RESTRICT,
    reference_code   TEXT NOT NULL UNIQUE,              -- printed on COR/clearance; /verify/<code>
    enrolled_at      TEXT,                              -- set when OFFICIALLY ENROLLED
    enrolled_by      INTEGER REFERENCES users(id) ON DELETE SET NULL,
    enrolled_by_name TEXT,
    created_at       TEXT NOT NULL DEFAULT {_NOW},
    UNIQUE (student_id, term_id)
);

CREATE TABLE IF NOT EXISTS clearance_steps (            -- 8 rows per enrollment
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    enrollment_id    INTEGER NOT NULL REFERENCES enrollments(id) ON DELETE CASCADE,
    step_no          INTEGER NOT NULL REFERENCES clearance_step_defs(step_no),
    status           TEXT NOT NULL DEFAULT 'locked'
                     CHECK (status IN ('locked','pending','submitted','returned','hold','approved')),
    student_note     TEXT,
    checklist_json   TEXT,                              -- JSON list of ticked step_requirements ids
    submitted_at     TEXT,
    submission_count INTEGER NOT NULL DEFAULT 0,
    reviewed_by      INTEGER REFERENCES users(id) ON DELETE SET NULL,
    reviewed_by_name TEXT,
    reviewed_at      TEXT,                              -- last approve / return / hold action
    reviewer_remarks TEXT,
    deficiency_tags  TEXT,                              -- JSON list of tag labels
    hold_reason      TEXT,
    hold_at          TEXT,
    hold_by_name     TEXT,
    is_override      INTEGER NOT NULL DEFAULT 0 CHECK (is_override IN (0,1)),
    override_reason  TEXT,
    updated_at       TEXT NOT NULL DEFAULT {_NOW},
    UNIQUE (enrollment_id, step_no),
    CHECK (status <> 'submitted' OR submitted_at IS NOT NULL),
    CHECK (status <> 'approved'  OR reviewed_at  IS NOT NULL),
    CHECK (status <> 'hold'      OR hold_reason  IS NOT NULL)
);

CREATE TABLE IF NOT EXISTS step_files (                 -- student uploads + reviewer verification files
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    step_id          INTEGER NOT NULL REFERENCES clearance_steps(id) ON DELETE CASCADE,
    kind             TEXT NOT NULL CHECK (kind IN ('student','reviewer')),
    original_name    TEXT NOT NULL,
    stored_name      TEXT NOT NULL UNIQUE,              -- path relative to static/uploads/
    mime_type        TEXT NOT NULL,
    size_bytes       INTEGER NOT NULL DEFAULT 0,
    note             TEXT,
    submission_no    INTEGER NOT NULL DEFAULT 1,
    uploaded_by      INTEGER REFERENCES users(id) ON DELETE SET NULL,
    uploaded_by_name TEXT,
    uploaded_at      TEXT NOT NULL DEFAULT {_NOW}
);

CREATE TABLE IF NOT EXISTS cor_items (                  -- Certificate of Registration rows
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    enrollment_id INTEGER NOT NULL REFERENCES enrollments(id) ON DELETE CASCADE,
    subject_code  TEXT NOT NULL,
    subject_title TEXT NOT NULL,
    units         REAL NOT NULL DEFAULT 0 CHECK (units >= 0),
    section_label TEXT,
    schedule      TEXT,
    room          TEXT,
    faculty       TEXT,
    sort_order    INTEGER NOT NULL DEFAULT 0,
    updated_by    INTEGER REFERENCES users(id) ON DELETE SET NULL,
    updated_at    TEXT NOT NULL DEFAULT {_NOW}
);

CREATE TABLE IF NOT EXISTS fee_items (                  -- assessed fees (itemized)
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    enrollment_id INTEGER NOT NULL REFERENCES enrollments(id) ON DELETE CASCADE,
    fee_name      TEXT NOT NULL,
    category      TEXT NOT NULL DEFAULT 'Miscellaneous' CHECK (category IN ('Tuition','Laboratory','Miscellaneous','Other')),
    amount        REAL NOT NULL CHECK (amount >= 0),
    sort_order    INTEGER NOT NULL DEFAULT 0
);

-- credit = reduces the balance (payment, discount, scholarship); debit = increases it
CREATE TABLE IF NOT EXISTS ledger_entries (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    enrollment_id    INTEGER NOT NULL REFERENCES enrollments(id) ON DELETE CASCADE,
    entry_date       TEXT NOT NULL,
    entry_type       TEXT NOT NULL CHECK (entry_type IN ('Payment','Discount','Scholarship','Adjustment','Refund')),
    effect           TEXT NOT NULL CHECK (effect IN ('credit','debit')),
    reference_no     TEXT NOT NULL,
    amount           REAL NOT NULL CHECK (amount > 0),
    remarks          TEXT,
    recorded_by      INTEGER REFERENCES users(id) ON DELETE SET NULL,
    recorded_by_name TEXT,
    created_at       TEXT NOT NULL DEFAULT {_NOW},
    CHECK (entry_type NOT IN ('Payment','Discount','Scholarship') OR effect = 'credit'),
    CHECK (entry_type <> 'Refund' OR effect = 'debit')
);

CREATE TABLE IF NOT EXISTS document_requests (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    tracking_code     TEXT NOT NULL UNIQUE,             -- e.g. DR-2026-00012
    student_id        INTEGER NOT NULL REFERENCES students(id) ON DELETE CASCADE,
    term_id           INTEGER NOT NULL REFERENCES terms(id) ON DELETE RESTRICT,
    doc_type          TEXT NOT NULL CHECK (doc_type IN
                      ('Certificate of Grades','Good Moral Character','Certificate of Enrollment','Transcript of Records')),
    purpose           TEXT NOT NULL,
    notes             TEXT,
    copies            INTEGER NOT NULL DEFAULT 1 CHECK (copies BETWEEN 1 AND 10),
    status            TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','processing','ready','completed','returned')),
    release_remarks   TEXT,
    claim_schedule    TEXT,
    claimed_by        TEXT,
    processed_by      INTEGER REFERENCES users(id) ON DELETE SET NULL,
    processed_by_name TEXT,
    requested_at      TEXT NOT NULL DEFAULT {_NOW},
    updated_at        TEXT NOT NULL DEFAULT {_NOW},
    released_at       TEXT
);

CREATE TABLE IF NOT EXISTS notifications (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind       TEXT NOT NULL DEFAULT 'info' CHECK (kind IN ('info','success','warning','danger')),
    title      TEXT NOT NULL,
    body       TEXT NOT NULL DEFAULT '',
    link       TEXT,
    is_read    INTEGER NOT NULL DEFAULT 0 CHECK (is_read IN (0,1)),
    created_at TEXT NOT NULL DEFAULT {_NOW}
);

-- No foreign key on actor_id on purpose: history must survive account changes.
CREATE TABLE IF NOT EXISTS audit_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at  TEXT NOT NULL DEFAULT {_NOW},
    actor_id    INTEGER,
    actor_name  TEXT NOT NULL DEFAULT 'System',
    actor_role  TEXT NOT NULL DEFAULT 'system',
    action      TEXT NOT NULL,                          -- e.g. clearance.approve
    entity_type TEXT,
    entity_id   INTEGER,
    details     TEXT,
    ip_address  TEXT
);

CREATE INDEX IF NOT EXISTS ix_users_role        ON users(role, is_active);
CREATE INDEX IF NOT EXISTS ix_users_step        ON users(step_no, is_active);
CREATE INDEX IF NOT EXISTS ix_sections_dept     ON sections(department_id, year_level);
CREATE INDEX IF NOT EXISTS ix_assign_user       ON staff_assignments(user_id);
CREATE INDEX IF NOT EXISTS ix_enroll_term       ON enrollments(term_id, department_id, year_level, section_id);
CREATE INDEX IF NOT EXISTS ix_enroll_student    ON enrollments(student_id);
CREATE INDEX IF NOT EXISTS ix_steps_queue       ON clearance_steps(step_no, status);
CREATE INDEX IF NOT EXISTS ix_files_step        ON step_files(step_id);
CREATE INDEX IF NOT EXISTS ix_cor_enrollment    ON cor_items(enrollment_id, sort_order);
CREATE INDEX IF NOT EXISTS ix_fee_enrollment    ON fee_items(enrollment_id);
CREATE INDEX IF NOT EXISTS ix_ledger_enrollment ON ledger_entries(enrollment_id, entry_date);
CREATE INDEX IF NOT EXISTS ix_requests_student  ON document_requests(student_id, status);
CREATE INDEX IF NOT EXISTS ix_requests_status   ON document_requests(status, requested_at);
CREATE INDEX IF NOT EXISTS ix_notif_user        ON notifications(user_id, is_read, created_at);
CREATE INDEX IF NOT EXISTS ix_audit_created     ON audit_logs(created_at);
CREATE INDEX IF NOT EXISTS ix_audit_entity      ON audit_logs(entity_type, entity_id);
CREATE INDEX IF NOT EXISTS ix_audit_actor       ON audit_logs(actor_id);
"""

# Views are re-created on every init so definition changes apply to old files.
VIEWS_SQL = """
DROP VIEW IF EXISTS v_step_queue;
DROP VIEW IF EXISTS v_roster;
DROP VIEW IF EXISTS v_balances;

-- tuition balance per enrollment: assessed + debits - credits
CREATE VIEW v_balances AS
SELECT enrollment_id, assessed, credits, debits,
       ROUND(assessed + debits - credits, 2) AS balance
FROM (
    SELECT e.id AS enrollment_id,
           ROUND(COALESCE((SELECT SUM(f.amount) FROM fee_items f WHERE f.enrollment_id = e.id), 0), 2) AS assessed,
           ROUND(COALESCE((SELECT SUM(l.amount) FROM ledger_entries l
                           WHERE l.enrollment_id = e.id AND l.effect = 'credit'), 0), 2) AS credits,
           ROUND(COALESCE((SELECT SUM(l.amount) FROM ledger_entries l
                           WHERE l.enrollment_id = e.id AND l.effect = 'debit'), 0), 2) AS debits
    FROM enrollments e
);

-- Section & Enrollment Roster: one row per student per term with derived status.
-- status: not_started | in_progress | hold | ready | enrolled
CREATE VIEW v_roster AS
SELECT
    e.id               AS enrollment_id,
    e.term_id          AS term_id,
    t.code             AS term_code,
    t.label            AS term_label,
    t.is_active        AS term_is_active,
    s.id               AS student_id,
    u.id               AS user_id,
    u.login_id         AS student_no,
    u.full_name        AS full_name,
    u.is_active        AS account_active,
    e.department_id    AS department_id,
    d.code             AS dept_code,
    d.name             AS dept_name,
    d.level_group      AS level_group,
    e.year_level       AS year_level,
    CASE e.year_level WHEN 'Grade 11' THEN 1 WHEN 'Grade 12' THEN 2
                      WHEN '1st Year' THEN 1 WHEN '2nd Year' THEN 2
                      WHEN '3rd Year' THEN 3 WHEN '4th Year' THEN 4 END AS year_order,
    e.section_id       AS section_id,
    sec.name           AS section_name,
    e.reference_code   AS reference_code,
    e.enrolled_at      AS enrolled_at,
    e.enrolled_by_name AS enrolled_by_name,
    COALESCE(c.approved_count, 0)  AS approved_count,
    COALESCE(c.submitted_count, 0) AS submitted_count,
    COALESCE(c.returned_count, 0)  AS returned_count,
    COALESCE(c.hold_count, 0)      AS hold_count,
    c.current_step                 AS current_step,
    CASE
        WHEN e.enrolled_at IS NOT NULL THEN 'enrolled'
        WHEN COALESCE(c.hold_count, 0) > 0 THEN 'hold'
        WHEN COALESCE(c.approved_count, 0) >= (SELECT COUNT(*) FROM clearance_step_defs) THEN 'ready'
        WHEN COALESCE(c.approved_count, 0) = 0 AND COALESCE(c.submitted_count, 0) = 0
             AND COALESCE(c.returned_count, 0) = 0 THEN 'not_started'
        ELSE 'in_progress'
    END AS status,
    COALESCE(b.assessed, 0) AS assessed,
    COALESCE(b.credits, 0)  AS credits,
    COALESCE(b.debits, 0)   AS debits,
    COALESCE(b.balance, 0)  AS balance
FROM enrollments e
JOIN terms t       ON t.id = e.term_id
JOIN students s    ON s.id = e.student_id
JOIN users u       ON u.id = s.user_id
JOIN departments d ON d.id = e.department_id
JOIN sections sec  ON sec.id = e.section_id
LEFT JOIN (
    SELECT enrollment_id,
           SUM(CASE WHEN status = 'approved'  THEN 1 ELSE 0 END) AS approved_count,
           SUM(CASE WHEN status = 'submitted' THEN 1 ELSE 0 END) AS submitted_count,
           SUM(CASE WHEN status = 'returned'  THEN 1 ELSE 0 END) AS returned_count,
           SUM(CASE WHEN status = 'hold'      THEN 1 ELSE 0 END) AS hold_count,
           MIN(CASE WHEN status <> 'approved' THEN step_no END)  AS current_step
    FROM clearance_steps GROUP BY enrollment_id
) c ON c.enrollment_id = e.id
LEFT JOIN v_balances b ON b.enrollment_id = e.id;

-- Review queue: every clearance step joined to its student's roster row.
CREATE VIEW v_step_queue AS
SELECT
    cs.id               AS step_id,
    cs.step_no          AS step_no,
    cs.status           AS step_status,
    cs.student_note     AS student_note,
    cs.submitted_at     AS submitted_at,
    cs.submission_count AS submission_count,
    cs.reviewed_at      AS reviewed_at,
    cs.reviewed_by_name AS reviewed_by_name,
    cs.reviewer_remarks AS reviewer_remarks,
    cs.deficiency_tags  AS deficiency_tags,
    cs.hold_reason      AS hold_reason,
    cs.is_override      AS is_override,
    sd.title            AS step_title,
    sd.short_title      AS step_short,
    r.*
FROM clearance_steps cs
JOIN clearance_step_defs sd ON sd.step_no = cs.step_no
JOIN v_roster r ON r.enrollment_id = cs.enrollment_id;
"""

TRIGGERS_SQL = """
DROP TRIGGER IF EXISTS trg_audit_logs_no_update;
DROP TRIGGER IF EXISTS trg_audit_logs_no_delete;

CREATE TRIGGER trg_audit_logs_no_update BEFORE UPDATE ON audit_logs
BEGIN
    SELECT RAISE(ABORT, 'audit_logs is append-only');
END;

CREATE TRIGGER trg_audit_logs_no_delete BEFORE DELETE ON audit_logs
BEGIN
    SELECT RAISE(ABORT, 'audit_logs is append-only');
END;
"""
