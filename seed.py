#!/usr/bin/env python3
"""
seed.py
=======
Creates the database and fills it with starting data.

    python seed.py                 # schema + reference data + staff/admin accounts
    python seed.py --demo          # ...plus sample students, clearance progress, fees, requests
    python seed.py --demo --reset  # delete the existing database first, then rebuild
    python seed.py --db /path/x.db # use another database file

Passwords come from the environment (defaults are for local demos ONLY):
    WIC_ADMIN_PASSWORD   staff, registrar and admin accounts   (default Wic@Admin2026)
    WIC_SEED_PASSWORD    demo student accounts                 (default Wic@Student2026)

Everything here is placeholder data (strands, programs, subjects, fees, names).
Edit it in the Admin portal or change the lists below to match the real school.
Running without --reset is safe: existing rows are left alone.
"""
from __future__ import annotations

import argparse
import json
import os
import random
from datetime import timedelta
from pathlib import Path

import database as dbm
from auth import hash_password
from database import CLEARANCE_STEPS, STEP_BY_NO, now_dt

TS = dbm.TS_FMT

# --------------------------------------------------------------------------
# Reference data
# --------------------------------------------------------------------------
SETTINGS = {
    "school_name": "Winzelle International College",
    "school_short": "WIC",
    "school_address": "",
    "registrar_email": "",
    "registrar_phone": "",
    "office_hours": "Monday to Friday, 8:00 AM to 5:00 PM",
    "max_resubmissions": "5",
}

TERMS = [  # code, school_year, semester, label, start, end, active, archived_at
    ("2025-2", "2025-2026", "2nd Semester", "AY 2025-2026 \u00b7 2nd Semester",
     "2026-01-12", "2026-05-30", 0, "2026-06-15 09:00:00"),
    ("2026-1", "2026-2027", "1st Semester", "AY 2026-2027 \u00b7 1st Semester",
     "2026-08-10", "2026-12-19", 1, None),
]

DEPARTMENTS = [  # code, name, level_group
    ("STEM", "Science, Technology, Engineering and Mathematics", "SHS"),
    ("ABM", "Accountancy, Business and Management", "SHS"),
    ("HUMSS", "Humanities and Social Sciences", "SHS"),
    ("ICT", "TVL - Information and Communications Technology", "SHS"),
    ("BSIT", "Bachelor of Science in Information Technology", "College"),
    ("BSBA", "Bachelor of Science in Business Administration", "College"),
    ("BSED", "Bachelor of Secondary Education", "College"),
    ("BSHM", "Bachelor of Science in Hospitality Management", "College"),
]
SECTION_LETTERS = ("A", "B")

REQUIREMENTS = {  # step_no -> [(label, detail, required)]
    1: [("Class requirements complete", "Projects, quizzes and assignments are submitted for every subject.", 1),
        ("Grades finalized with each subject teacher", "Teachers have no pending grade corrections.", 1),
        ("Borrowed teaching materials returned", "Only if you borrowed any.", 0)],
    2: [("Statement of account reviewed", "Check your balance in the Tuition Ledger first.", 1),
        ("Official receipt or payment arrangement on file", "Upload a photo or scan of the receipt or approved arrangement.", 1)],
    3: [("Library books returned", "All borrowed books are back on the shelf.", 1),
        ("School property and laboratory equipment returned", "Includes keys, lockers and lab tools.", 1),
        ("Library clearance slip", "Only if one was issued to you.", 0)],
    4: [("No incomplete (INC) grades", "Resolve any INC with the subject teacher.", 1),
        ("Subject load verified", "Matches your Certificate of Registration.", 1)],
    5: [("Enrollment form accomplished", "Download the sample form below and fill it in.", 1),
        ("Copy of latest report card or grades", "Clear scan or photo.", 1),
        ("2x2 ID photo", "Plain background.", 0)],
    6: [("Student information sheet accomplished", "Download the sample form below and fill it in.", 1),
        ("Guidance orientation form", "Only if requested by the Guidance Office.", 0)],
    7: [("Academic records verified", "Registrar checks the records on file.", 1),
        ("Credentials on file", "PSA birth certificate and Form 137 / Transcript of Records.", 1)],
    8: [("All previous steps approved", "The administrator signs last.", 1)],
}

FORMS = [  # step_no, title, description, filename (files live in static/forms/)
    (1, "Subject Teachers Clearance Form", "Have each subject teacher sign the sheet.", "teachers-clearance-form.pdf"),
    (3, "Library and Property Clearance Slip", "Present this at the Library and Property Office.", "library-clearance-slip.pdf"),
    (5, "Enrollment Form", "Sample enrollment form for the new term.", "enrollment-form.pdf"),
    (6, "Student Information Sheet", "Sample information sheet for the Guidance Office.", "student-information-sheet.pdf"),
]

TAGS = [  # step_no (None = any step), category, label
    (None, "General", "Incomplete submission"), (None, "General", "Unclear or unreadable file"),
    (None, "General", "Wrong document attached"), (None, "General", "Signature needed"),
    (1, "Academic", "Missing project or requirement"), (1, "Academic", "Grades not yet finalized"),
    (2, "Finance", "Unpaid balance"), (2, "Finance", "Missing official receipt"),
    (3, "Property", "Unreturned book"), (3, "Property", "Unreturned equipment"),
    (4, "Academic", "Incomplete grade (INC)"), (4, "Academic", "Subject load error"),
    (5, "Documents", "Missing enrollment form"), (5, "Documents", "Missing ID photo"),
    (6, "Guidance", "Student information sheet incomplete"),
    (7, "Records", "Missing PSA birth certificate"), (7, "Records", "Missing Form 137 / TOR"),
]

# login_id, full_name, role, step_no, position, office_name
STAFF_FIXED = [
    ("admin", "Administrator, System", "admin", None, "System Administrator", "IT Office"),
    ("registrar01", "Villanueva, Marites L.", "registrar", None, "College Registrar", "Registrar's Office"),
    ("schooladmin", "Alcantara, Roberto D.", "school_admin", 8, "School Administrator", "Office of the School Administrator"),
    ("cashier01", "Dizon, Carmela P.", "cashier", 2, "Cashier", "Cashier's Office"),
    ("library01", "Navarro, Joselito T.", "office", 3, "Library and Property Custodian", "Library and Property Office"),
    ("academic01", "Bautista, Lourdes M.", "office", 4, "Academic Affairs Officer", "Academic Affairs Office"),
    ("processing01", "Soriano, Angelo R.", "office", 5, "Processing Officer", "Enrollment Processing Unit"),
    ("guidance01", "Ramos, Teresita C.", "office", 6, "Guidance and Marketing Officer", "Guidance and Marketing Office"),
    ("shsreg01", "Mercado, Jessa B.", "office", 7, "Registrar SHS Coordinator", "Registrar's Office, SHS Desk"),
]
ADVISER_NAMES = ["Aquino, Felipe S.", "Castillo, Rhea A.", "Domingo, Noel V.", "Estrada, Grace N.",
                 "Fabian, Mark Anthony J.", "Gonzales, Liza T.", "Hernandez, Ramon C.", "Ignacio, Beth D."]

SURNAMES = ["Abad", "Bautista", "Cruz", "Dela Cruz", "Enriquez", "Flores", "Garcia", "Hernandez", "Ilagan",
            "Javier", "Lim", "Mendoza", "Natividad", "Ocampo", "Pascual", "Quiambao", "Reyes", "Santos",
            "Tolentino", "Valdez"]
GIVEN = ["Andrea", "Bryan", "Camille", "Daniel", "Elaine", "Francis", "Gabriel", "Hannah", "Isaac", "Jasmine",
         "Kenneth", "Lara", "Miguel", "Nicole", "Oliver", "Patricia", "Rafael", "Sophia", "Tristan", "Vanessa"]

SCENARIOS = ["enrolled", "enrolled", "ready", "progress", "progress", "returned", "hold",
             "not_started", "progress", "returned"]

SHS_SUBJECTS = [("Oral Communication", 3), ("General Mathematics", 3), ("Earth and Life Science", 3),
                ("Physical Education and Health", 2), ("Understanding Culture, Society and Politics", 3),
                ("Empowerment Technologies", 3)]
COLLEGE_SUBJECTS = {
    "BSIT": [("Computer Programming", 3), ("Discrete Mathematics", 3), ("Database Management Systems", 3),
             ("Web Systems and Technologies", 3), ("Networking Fundamentals", 3), ("Systems Analysis and Design", 3),
             ("Operating Systems", 3), ("Information Assurance and Security", 3)],
    "BSBA": [("Principles of Management", 3), ("Business Mathematics", 3), ("Financial Accounting", 3),
             ("Marketing Management", 3), ("Business Law", 3), ("Operations Management", 3),
             ("Human Resource Management", 3), ("Entrepreneurship", 3)],
    "BSED": [("The Teaching Profession", 3), ("Child and Adolescent Development", 3), ("Facilitating Learning", 3),
             ("Assessment of Learning", 3), ("Curriculum Development", 3), ("Educational Technology", 3),
             ("Field Study", 3), ("Principles of Teaching", 3)],
    "BSHM": [("Introduction to Hospitality", 3), ("Food Safety and Sanitation", 3), ("Kitchen Essentials", 3),
             ("Front Office Operations", 3), ("Housekeeping Operations", 3), ("Bar and Beverage Service", 3),
             ("Events Management", 3), ("Tourism and Hospitality Law", 3)],
}
LAB_DEPTS = {"STEM", "ICT", "BSIT", "BSHM"}
ROOMS = ["Room 101", "Room 102", "Room 203", "Room 204", "Lab 1", "Lab 2"]
SCHEDULES = ["MWF 8:00-9:00 AM", "TTh 9:00-10:30 AM", "MWF 10:00-11:00 AM", "TTh 1:00-2:30 PM",
             "MWF 1:00-2:00 PM", "Sat 8:00-11:00 AM"]


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def ts(dt) -> str:
    return dt.strftime(TS)


def ensure_user(db, pw_hash, login_id, full_name, role, step_no=None, position=None, office=None):
    row = db.execute("SELECT id FROM users WHERE login_id = ?", (login_id,)).fetchone()
    if row:
        return row["id"]
    cur = db.execute(
        "INSERT INTO users (login_id, password_hash, full_name, role, step_no, position, office_name, "
        "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (login_id, pw_hash, full_name, role, step_no, position, office, dbm.now_str(), dbm.now_str()))
    return cur.lastrowid


def seed_reference(db) -> None:
    for k, v in SETTINGS.items():
        db.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))

    for t in TERMS:
        db.execute("INSERT OR IGNORE INTO terms (code, school_year, semester, label, start_date, end_date, "
                   "is_active, archived_at) VALUES (?,?,?,?,?,?,?,?)", t)

    for s in CLEARANCE_STEPS:
        db.execute("INSERT OR IGNORE INTO clearance_step_defs (step_no, step_key, title, short_title, office_name, "
                   "handler, reviewer_role, description) VALUES (?,?,?,?,?,?,?,?)",
                   (s["no"], s["key"], s["title"], s["short"], s["office"], s["handler"], s["role"], s["description"]))

    if not db.execute("SELECT 1 FROM step_requirements").fetchone():
        for step_no, items in REQUIREMENTS.items():
            for i, (label, detail, req) in enumerate(items, 1):
                db.execute("INSERT INTO step_requirements (step_no, label, detail, is_required, sort_order) "
                           "VALUES (?,?,?,?,?)", (step_no, label, detail, req, i))
    if not db.execute("SELECT 1 FROM step_forms").fetchone():
        for i, (step_no, title, desc, fn) in enumerate(FORMS, 1):
            db.execute("INSERT INTO step_forms (step_no, title, description, filename, sort_order) "
                       "VALUES (?,?,?,?,?)", (step_no, title, desc, fn, i))
    if not db.execute("SELECT 1 FROM deficiency_tags").fetchone():
        db.executemany("INSERT INTO deficiency_tags (step_no, category, label) VALUES (?,?,?)", TAGS)

    for code, name, group in DEPARTMENTS:
        db.execute("INSERT OR IGNORE INTO departments (code, name, level_group) VALUES (?,?,?)", (code, name, group))

    for d in db.execute("SELECT id, code, level_group FROM departments").fetchall():
        for yl in dbm.YEAR_LEVELS_BY_GROUP[d["level_group"]]:
            num = {"Grade 11": 11, "Grade 12": 12}.get(yl) or int(yl[0])
            for letter in SECTION_LETTERS:
                db.execute("INSERT OR IGNORE INTO sections (department_id, year_level, name) VALUES (?,?,?)",
                           (d["id"], yl, f"{d['code']} {num}-{letter}"))


def seed_staff(db, pw_hash) -> dict:
    """Create fixed staff/admin accounts plus one adviser per department. Returns {login_id: user_id}."""
    ids = {}
    for login, name, role, step, pos, office in STAFF_FIXED:
        ids[login] = ensure_user(db, pw_hash, login, name, role, step, pos, office)

    for i, d in enumerate(db.execute("SELECT id, code FROM departments ORDER BY id").fetchall()):
        login = f"adviser{i + 1:02d}"
        uid = ensure_user(db, pw_hash, login, ADVISER_NAMES[i % len(ADVISER_NAMES)], "adviser", 1,
                          f"Adviser, {d['code']}", "Subject Teachers / Advisers")
        ids[login] = uid
        if not db.execute("SELECT 1 FROM staff_assignments WHERE user_id = ?", (uid,)).fetchone():
            db.execute("INSERT INTO staff_assignments (user_id, department_id) VALUES (?, ?)", (uid, d["id"]))
        db.execute("UPDATE sections SET adviser_id = ? WHERE department_id = ? AND adviser_id IS NULL", (uid, d["id"]))
    return ids


# --------------------------------------------------------------------------
# Demo data
# --------------------------------------------------------------------------
def make_cor_and_fees(db, eid, dept_code, group, year_level, section_name, rnd):
    year_no = {"Grade 11": 1, "Grade 12": 2}.get(year_level) or int(year_level[0])
    if group == "SHS":
        subjects = SHS_SUBJECTS
        tuition = 17500.00
    else:
        pool = COLLEGE_SUBJECTS[dept_code]
        start = ((year_no - 1) * 2) % len(pool)
        subjects = [pool[(start + i) % len(pool)] for i in range(5)]
        tuition = sum(u for _, u in subjects) * 480.00
    for i, (title, units) in enumerate(subjects, 1):
        db.execute(
            "INSERT INTO cor_items (enrollment_id, subject_code, subject_title, units, section_label, schedule, "
            "room, faculty, sort_order, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (eid, f"{dept_code}{year_no}{i:02d}", title, units, section_name, SCHEDULES[(i - 1) % len(SCHEDULES)],
             ROOMS[rnd.randrange(len(ROOMS))], rnd.choice(ADVISER_NAMES), i, dbm.now_str()))
    fees = [("Tuition Fee", "Tuition", tuition), ("Registration Fee", "Miscellaneous", 800.00),
            ("Library Fee", "Miscellaneous", 500.00), ("Athletic and Cultural Fee", "Miscellaneous", 400.00),
            ("ID and Insurance", "Miscellaneous", 350.00)]
    if dept_code in LAB_DEPTS:
        fees.append(("Laboratory Fee", "Laboratory", 2500.00))
    for i, (name, cat, amt) in enumerate(fees, 1):
        db.execute("INSERT INTO fee_items (enrollment_id, fee_name, category, amount, sort_order) VALUES (?,?,?,?,?)",
                   (eid, name, cat, dbm.money(amt), i))
    return dbm.money(sum(a for _, _, a in fees))


def add_payment(db, eid, amount, when, ref, cashier, entry_type="Payment", remarks=None):
    db.execute(
        "INSERT INTO ledger_entries (enrollment_id, entry_date, entry_type, effect, reference_no, amount, remarks, "
        "recorded_by, recorded_by_name, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (eid, when.strftime(dbm.DATE_FMT), entry_type, "credit", ref, dbm.money(amount), remarks,
         cashier["id"], cashier["full_name"], ts(when)))


def set_step(db, eid, step_no, status, *, when, reviewer=None, note=None, remarks=None, tags=None,
             hold_reason=None, submissions=1):
    submitted_at = ts(when - timedelta(hours=3)) if status in ("submitted", "approved", "returned") else None
    reviewed_at = ts(when) if status in ("approved", "returned", "hold") else None
    db.execute(
        """UPDATE clearance_steps SET status = ?, student_note = ?, submitted_at = ?, submission_count = ?,
               reviewed_by = ?, reviewed_by_name = ?, reviewed_at = ?, reviewer_remarks = ?, deficiency_tags = ?,
               hold_reason = ?, hold_at = ?, hold_by_name = ?, updated_at = ?
           WHERE enrollment_id = ? AND step_no = ?""",
        (status, note, submitted_at, submissions if status != "pending" else 0,
         reviewer["id"] if reviewer else None, reviewer["full_name"] if reviewer else None, reviewed_at,
         remarks, json.dumps(tags) if tags else None, hold_reason,
         ts(when) if status == "hold" else None, reviewer["full_name"] if status == "hold" and reviewer else None,
         ts(when), eid, step_no))


def apply_scenario(db, eid, scenario, reviewers, registrar, rnd, base):
    """Walk an enrollment through the clearance. Returns number of approved steps."""
    def approve_upto(n):
        for no in range(1, n + 1):
            set_step(db, eid, no, "approved", when=base + timedelta(days=no), reviewer=reviewers[no],
                     note="Submitted all requirements.", remarks="Cleared.")
    if scenario in ("enrolled", "ready"):
        approve_upto(8)
        if scenario == "enrolled":
            when = base + timedelta(days=9)
            db.execute("UPDATE enrollments SET enrolled_at = ?, enrolled_by = ?, enrolled_by_name = ? WHERE id = ?",
                       (ts(when), registrar["id"], registrar["full_name"], eid))
        return 8
    if scenario == "progress":
        k = rnd.randint(1, 7)
        approve_upto(k - 1)
        set_step(db, eid, k, "submitted", when=base + timedelta(days=k + 1),
                 note="Good day! Attached are my requirements for this step.")
        return k - 1
    if scenario == "returned":
        k = rnd.randint(1, 6)
        approve_upto(k - 1)
        tag = rnd.choice([t for t in TAGS if t[0] in (None, k)])[2]
        set_step(db, eid, k, "returned", when=base + timedelta(days=k + 1), reviewer=reviewers[k],
                 note="Submitted for review.", remarks="Please fix the item below and resubmit.", tags=[tag])
        return k - 1
    if scenario == "hold":
        approve_upto(1)
        set_step(db, eid, 2, "hold", when=base + timedelta(days=3), reviewer=reviewers[2],
                 hold_reason="Outstanding tuition balance. Please see the Cashier's Office.")
        return 1
    return 0


def seed_demo(db, staff_ids, student_pw_hash, n_students=40) -> list[dict]:
    rnd = random.Random(2026)
    active = dbm.get_active_term(db)
    archived = db.execute("SELECT * FROM terms WHERE is_active = 0 ORDER BY id DESC").fetchone()
    registrar = dict(db.execute("SELECT id, full_name FROM users WHERE login_id = 'registrar01'").fetchone())
    cashier = dict(db.execute("SELECT id, full_name FROM users WHERE login_id = 'cashier01'").fetchone())
    reviewers = {}
    for step_no in range(1, 9):
        row = db.execute("SELECT id, full_name FROM users WHERE step_no = ? ORDER BY id LIMIT 1", (step_no,)).fetchone()
        reviewers[step_no] = dict(row)
    depts = db.execute("SELECT * FROM departments ORDER BY id").fetchall()
    base_day = now_dt() - timedelta(days=14)
    created = []

    for i in range(n_students):
        dept = depts[i % len(depts)]
        year = rnd.choice(dbm.YEAR_LEVELS_BY_GROUP[dept["level_group"]])
        section = db.execute("SELECT * FROM sections WHERE department_id = ? AND year_level = ? ORDER BY RANDOM() LIMIT 1",
                             (dept["id"], year)).fetchone()
        surname, given = rnd.choice(SURNAMES), rnd.choice(GIVEN)
        login = f"2026-{i + 1:04d}"
        uid = ensure_user(db, student_pw_hash, login, f"{surname}, {given} {rnd.choice('ABCDEFGHJKLMNOPRST')}.",
                          "student")
        if db.execute("SELECT 1 FROM students WHERE user_id = ?", (uid,)).fetchone():
            continue
        sex = rnd.choice(["Male", "Female"])
        sid = db.execute("INSERT INTO students (user_id, sex, guardian_name, guardian_contact) VALUES (?,?,?,?)",
                         (uid, sex, f"{rnd.choice(SURNAMES)}, Guardian", f"0917{rnd.randint(1000000, 9999999)}")).lastrowid

        # archived (previous term) enrollment for students above the lowest year level
        order = dbm.YEAR_ORDER[year]
        if archived and order > 1:
            prev_year = dbm.YEAR_LEVELS_BY_GROUP[dept["level_group"]][order - 2]
            prev_sec = db.execute("SELECT * FROM sections WHERE department_id = ? AND year_level = ? LIMIT 1",
                                  (dept["id"], prev_year)).fetchone()
            peid = dbm.create_enrollment(db, sid, archived["id"], dept["id"], prev_year, prev_sec["id"])
            total = make_cor_and_fees(db, peid, dept["code"], dept["level_group"], prev_year, prev_sec["name"], rnd)
            old = now_dt() - timedelta(days=200)
            add_payment(db, peid, total, old, f"OR-2026-A{i + 1:04d}", cashier)
            apply_scenario(db, peid, "enrolled", reviewers, registrar, rnd, old - timedelta(days=12))

        scenario = SCENARIOS[i % len(SCENARIOS)]
        eid = dbm.create_enrollment(db, sid, active["id"], dept["id"], year, section["id"])
        total = make_cor_and_fees(db, eid, dept["code"], dept["level_group"], year, section["name"], rnd)
        approved = apply_scenario(db, eid, scenario, reviewers, registrar, rnd, base_day)
        paid_at = base_day + timedelta(days=1)
        if approved >= 2:                                   # cashier signed, so the account is settled
            half = dbm.money(total / 2)
            add_payment(db, eid, half, paid_at - timedelta(days=60), f"OR-2026-{i + 1:04d}1", cashier, remarks="Downpayment")
            add_payment(db, eid, dbm.money(total - half), paid_at, f"OR-2026-{i + 1:04d}2", cashier, remarks="Final payment")
        elif scenario != "hold":
            add_payment(db, eid, dbm.money(total * 0.3), paid_at - timedelta(days=60), f"OR-2026-{i + 1:04d}1",
                        cashier, remarks="Downpayment")

        link = "/student/clearance"
        if scenario == "returned":
            dbm.notify(uid, "Clearance step returned", "A reviewer returned your submission with remarks.", "warning", link, db)
        elif scenario == "hold":
            dbm.notify(uid, "Clearance hold", "The Cashier placed a hold on your clearance.", "danger", link, db)
        elif scenario == "enrolled":
            dbm.notify(uid, "Officially enrolled", "Your clearance is complete. Your COR is ready.", "success", "/student/cor", db)
        created.append({"login": login, "name": dept["code"] + " / " + year, "scenario": scenario, "student_id": sid})

    # a few document requests
    types = list(dbm.DOC_TYPES)
    purposes = ["Scholarship application", "Transfer of school", "Employment", "Board exam requirements"]
    statuses = ["pending", "processing", "ready", "completed", "returned"]
    for j, c in enumerate(created[:10]):
        status = statuses[j % len(statuses)]
        when = now_dt() - timedelta(days=j + 1)
        db.execute(
            """INSERT INTO document_requests (tracking_code, student_id, term_id, doc_type, purpose, copies, status,
                   release_remarks, claim_schedule, processed_by, processed_by_name, requested_at, updated_at, released_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (dbm.next_tracking_code(db), c["student_id"], active["id"], types[j % len(types)],
             purposes[j % len(purposes)], 1 + j % 2, status,
             "Missing valid ID photo." if status == "returned" else None,
             ts(when + timedelta(days=3)) if status in ("ready", "completed") else None,
             registrar["id"] if status != "pending" else None, registrar["full_name"] if status != "pending" else None,
             ts(when), ts(when), ts(when + timedelta(days=3)) if status == "completed" else None))
    return created


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def main() -> None:
    ap = argparse.ArgumentParser(description="Create and seed the WIC clearance database.")
    ap.add_argument("--demo", action="store_true", help="also create sample students and activity")
    ap.add_argument("--reset", action="store_true", help="delete the existing database first")
    ap.add_argument("--db", help="database file path (default: instance/wic_clearance.db)")
    ap.add_argument("--students", type=int, default=40, help="number of demo students (default 40)")
    args = ap.parse_args()

    if args.db:
        dbm.DB_PATH = Path(args.db)
    if args.reset:
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(dbm.DB_PATH) + suffix)
            if p.exists():
                p.unlink()
        print(f"Removed {dbm.DB_PATH}")

    admin_pw = os.environ.get("WIC_ADMIN_PASSWORD", "Wic@Admin2026")
    student_pw = os.environ.get("WIC_SEED_PASSWORD", "Wic@Student2026")

    db = dbm.connect()
    try:
        dbm.init_db(db)
        admin_hash = hash_password(admin_pw)       # hashed once and reused: PBKDF2 is deliberately slow
        student_hash = hash_password(student_pw) if student_pw != admin_pw else admin_hash
        seed_reference(db)
        staff_ids = seed_staff(db, admin_hash)
        created = seed_demo(db, staff_ids, student_hash, args.students) if args.demo else []
        dbm.audit("system.seed", "system", None, {"demo": args.demo, "students": len(created)},
                  actor={"full_name": "System", "role": "system"}, db=db)
        db.commit()

        counts = {t: db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                  for t in ("users", "departments", "sections", "enrollments", "document_requests")}
        n_students = db.execute("SELECT COUNT(*) FROM students").fetchone()[0]
    finally:
        db.close()

    print(f"\nDatabase ready: {dbm.DB_PATH}")
    print("  " + ", ".join(f"{k}: {v}" for k, v in counts.items()))
    print("\nSign-in accounts (change these passwords before real use):")
    print(f"  Admin portal    admin / registrar01 / schooladmin      password: {admin_pw}")
    print(f"  Staff portal    adviser01..08, cashier01, library01,")
    print(f"                  academic01, processing01, guidance01,")
    print(f"                  shsreg01                               password: {admin_pw}")
    if n_students:
        print(f"  Student portal  2026-0001 .. 2026-{n_students:04d}                  password: {student_pw}")


if __name__ == "__main__":
    main()
