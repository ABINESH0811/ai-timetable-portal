import os
import re
from collections import defaultdict
from functools import wraps
from flask import (
    Flask, render_template, request, redirect, url_for,
    flash, session, jsonify, send_file
)
from werkzeug.utils import secure_filename
from werkzeug.security import check_password_hash, generate_password_hash
from sqlalchemy import inspect, text 
from models import (
    db, AdminUser, DepartmentSetting, SyllabusVersion, Course,
    Faculty, FacultyExternalDuty, AcademicClass, FixedSlot,
    CourseAllocation, TimetableRun, TimetableSlot, FacultyRequest
)
from datetime import datetime, date
from services.syllabus_parser import parse_syllabus_pdf
from services.solver import generate_timetable
from services.predictor import analyze_run_workload, forecast_staffing, forecast_multi_year_rollout
from services.exporter import export_run_pdf, export_run_excel
from services.timetable_importer import parse_other_dept_timetable_pdf, parse_full_department_timetable_pdf

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "sjc-cca-portal-secret-2026")

@app.route("/health")
def health():
    return "ok", 200

db_url = os.environ.get("DATABASE_URL", "sqlite:///timetable_portal.db")
if db_url.startswith("postgres://"):
    db_url = db_url.replace("postgres://", "postgresql+psycopg2://", 1)
elif db_url.startswith("postgresql://"):
    db_url = db_url.replace("postgresql://", "postgresql+psycopg2://", 1)

app.config["SQLALCHEMY_DATABASE_URI"] = db_url
engine_options = {
    "pool_pre_ping": True,
    "pool_recycle": 240,
}
if db_url.startswith("postgresql"):
    engine_options["connect_args"] = {"connect_timeout": 15}
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = engine_options
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
# Prevents dropped-connection errors when Neon wakes from idle
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"pool_pre_ping": True, "pool_recycle": 300}
app.config["UPLOAD_FOLDER"] = os.path.join(os.path.dirname(__file__), "uploads")
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {
    "pool_pre_ping": True,
    "pool_recycle": 280,
    "connect_args": {"connect_timeout": 15} if "postgresql" in app.config["SQLALCHEMY_DATABASE_URI"] else {},
}
os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)

db.init_app(app)

DAY_LABELS = ["A", "B", "C", "D", "E", "F"]


def init_defaults():
    if not AdminUser.query.filter_by(username="admin").first():
        admin = AdminUser(username="admin")
        admin.set_password("admin123")
        db.session.add(admin)
    if not DepartmentSetting.query.first():
        db.session.add(DepartmentSetting())
    db.session.commit()


with app.app_context():
    db.create_all()
    from sqlalchemy import text

def ensure_faculty_columns():
    stmts = [
        "ALTER TABLE faculty ADD COLUMN IF NOT EXISTS faculty_id VARCHAR(20)",
        "ALTER TABLE faculty ADD COLUMN IF NOT EXISTS email VARCHAR(120)",
        "ALTER TABLE faculty ADD COLUMN IF NOT EXISTS password_hash VARCHAR(255)",
        "ALTER TABLE faculty ADD COLUMN IF NOT EXISTS approval_status VARCHAR(20) NOT NULL DEFAULT 'approved'",
    ]
    for sql in stmts:
        try:
            db.session.execute(text(sql))
            db.session.commit()
        except Exception:
            db.session.rollback()
    insp = inspect(db.engine)
    if "fixed_slots" in insp.get_table_names():
        fs_cols = {c["name"] for c in insp.get_columns("fixed_slots")}
        if "assist_faculty_initials" not in fs_cols:
            db.session.execute(text("ALTER TABLE fixed_slots ADD COLUMN assist_faculty_initials VARCHAR(64)"))
            db.session.commit()
    init_defaults()


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("admin_id"):
            return redirect(url_for("login"))
        return fn(*args, **kwargs)
    return wrapper


@app.context_processor
def inject_globals():
    return {
        "dept_settings": DepartmentSetting.query.first(),
        "day_labels": DAY_LABELS,
        "admin_username": session.get("admin_username"),
    }


def _detect_run_clashes(run: TimetableRun):
    """Returns (clashes_list, faculty_bookings_map) for a TimetableRun."""
    class_map = {
        ac.id: ac
        for ac in AcademicClass.query.filter_by(
            academic_year=run.academic_year, semester_type=run.semester_type
        ).all()
    }
    bookings = defaultdict(lambda: defaultdict(list))

    for s in run.slots:
        if not s.faculty_initials:
            continue
        cls_name = class_map[s.class_id].display_name if s.class_id in class_map else ""
        for ini in [p.strip() for p in s.faculty_initials.split("+") if p.strip()]:
            bookings[ini][(s.day_order, s.hour_slot)].append({
                "class_name": cls_name,
                "subject": s.subject_label,
                "is_lab": s.is_lab,
                "is_bca": False,
            })

    duties = FacultyExternalDuty.query.filter_by(
        academic_year=run.academic_year, semester_type=run.semester_type
    ).all()
    for d in duties:
        bookings[d.faculty.initials][(d.day_order, d.hour_slot)].append({
            "class_name": "External",
            "subject": d.label,
            "is_lab": "lab" in d.label.lower(),
            "is_bca": True,
        })

    fac_names = {f.initials: f.name for f in Faculty.query.all()}
    clashes = []
    clash_cells = set()  # (initials, day_order, hour_slot)

    for ini, slot_map in bookings.items():
        for (d, h), items in slot_map.items():
            if len(items) > 1:
                # Combined electives (same DSE subject across multiple classes) are not clashes
                is_combined_dse = all(
                    (not x["is_bca"]) and x["subject"].upper().startswith("DSE") and x["subject"] == items[0]["subject"]
                    for x in items
                )
                if not is_combined_dse:
                    clash_cells.add((ini, d, h))
                    desc = " and ".join(f"{x['subject']} ({x['class_name']})" for x in items)
                    clashes.append({
                        "faculty": f"{fac_names.get(ini, ini)} ({ini})",
                        "slot": f"Day {DAY_LABELS[d]} - Hour {h}",
                        "detail": desc,
                    })

    return clashes, bookings, clash_cells


# -------------------- AUTH --------------------

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        session.pop("_flashes", None)  # Prevent stale flashes from piling up
        login_role = (request.form.get("login_role") or "hod").strip().lower()
        username = (request.form.get("username") or "").strip()
        password = (request.form.get("password") or "").strip()

        if login_role == "faculty":
            identifier = (request.form.get("username") or "").strip().upper()
            password = (request.form.get("password") or "").strip()

            if not identifier or not password:
                flash("Please enter your Faculty ID or Initial and password.", "warning")
                return redirect(url_for("login", role="faculty"))

            fac = Faculty.query.filter(
                db.or_(
                    db.func.upper(db.func.trim(Faculty.faculty_id)) == identifier,
                    db.func.upper(db.func.trim(Faculty.initials)) == identifier,
                )
            ).first()

            if not fac or not fac.password_hash or not check_password_hash(fac.password_hash, password):
                flash("Invalid Faculty ID / Initial or password.", "danger")
                return redirect(url_for("login", role="faculty"))

            if fac.approval_status == "pending":
                flash("Your account is pending HOD approval. You can sign in once approved.", "warning")
                return redirect(url_for("login", role="faculty"))

            if fac.approval_status == "rejected":
                flash("Your registration request was rejected by the HOD. Please contact the department.", "danger")
                return redirect(url_for("login", role="faculty"))

            session.clear()
            session["logged_in"] = True
            session["user"] = fac.initials
            session["role"] = "faculty"
            session["faculty_id"] = fac.id
            flash(f"Welcome, {fac.name}!", "success")
            return redirect(url_for("faculty_portal"))

        # HOD Login branch (only runs when login_role == "hod")
        # HOD Login branch (runs when login_role == "hod")
        # HOD Login branch (runs when login_role == "hod")
        user = AdminUser.query.filter_by(username=username).first()
        if user and check_password_hash(user.password_hash, password):
            session.clear()
            session["admin_id"] = user.id
            session["admin_username"] = user.username
            session["logged_in"] = True
            session["user"] = user.username
            session["role"] = "hod"
            flash("Welcome back, HOD!", "success")
            return redirect(url_for("dashboard"))

        flash("Invalid HOD username or password.", "danger")
        return redirect(url_for("login", role="hod"))

        flash("Invalid HOD username or password.", "danger")
        return redirect(url_for("login", role="hod"))

    return render_template("login.html")

@app.context_processor
def inject_user_context():
    return {
        "admin_username": session.get("admin_username"),
        "portal_role": session.get("role"),
        "faculty_name": session.get("faculty_name"),
    }


@app.route("/logout")
def logout():
    was_faculty = (session.get("role") == "faculty")
    session.clear()
    flash("You have been signed out.", "info")
    return redirect(url_for("login", role="faculty" if was_faculty else "hod"))


# -------------------- DASHBOARD --------------------

@app.route("/")
@login_required
def dashboard():
    latest_run = TimetableRun.query.order_by(TimetableRun.created_at.desc()).first()
    audit = analyze_run_workload(latest_run.id) if latest_run else None
    forecast = forecast_staffing(semester_type="EVEN")

    stats = {
        "classes": AcademicClass.query.count(),
        "faculty": Faculty.query.filter_by(is_active=True).count(),
        "syllabi": SyllabusVersion.query.count(),
        "fixed_slots": FixedSlot.query.count(),
        "runs": TimetableRun.query.count(),
    }
    hod = Faculty.query.filter(db.func.lower(Faculty.designation) == "hod").first()
    hod_load = 0
    if audit and hod:
        match = [r for r in audit["faculty_rows"] if r["id"] == hod.id]
        hod_load = match[0]["total_hours"] if match else 0

    faculty_requests = (
        Faculty.query.filter(
            db.or_(
                Faculty.password_hash.isnot(None),
                Faculty.approval_status.in_(["pending", "rejected"]),
            )
        )
        .order_by(
            db.case(
                (Faculty.approval_status == "pending", 0),
                (Faculty.approval_status == "approved", 1),
                else_=2,
            ),
            Faculty.id.desc(),
        )
        .all()
    )
    pending_faculty_count = sum(1 for f in faculty_requests if f.approval_status == "pending")

    faculty_action_requests = (
        FacultyRequest.query.order_by(
            db.case(
                (FacultyRequest.status == "pending", 0),
                (FacultyRequest.status == "approved", 1),
                else_=2,
            ),
            FacultyRequest.created_at.desc(),
        ).all()
    )
    pending_action_count = sum(1 for r in faculty_action_requests if r.status == "pending")

    return render_template(
        "dashboard.html",
        stats=stats,
        latest_run=latest_run,
        audit=audit,
        forecast=forecast,
        hod=hod,
        hod_load=hod_load,
        faculty_requests=faculty_requests, 
        pending_faculty_count=pending_faculty_count,
        faculty_action_requests=faculty_action_requests, 
        pending_action_count=pending_action_count,
        all_active_faculty = Faculty.query.filter_by(is_active=True).order_by(Faculty.name.asc()).all(),
    )

@app.route("/faculty/requests/<int:req_id>/cancel", methods=["POST"])
def faculty_cancel_request(req_id):
    if session.get("role") != "faculty" or not session.get("faculty_id"):
        flash("Please sign in to manage your requests.", "warning")
        return redirect(url_for("login", role="faculty"))

    req = FacultyRequest.query.get_or_404(req_id)
    if req.faculty_id != session["faculty_id"]:
        flash("You can only cancel your own submitted requests.", "danger")
        return redirect(url_for("faculty_portal"))

    if req.status == "cancelled":
        flash("This request is already cancelled.", "info")
    elif req.status == "rejected":
        flash("Rejected requests cannot be cancelled. You can delete it instead.", "warning")
    else:
        req.status = "cancelled"
        db.session.commit()
        flash("Request cancelled successfully.", "info")

    return redirect(url_for("faculty_portal"))


@app.route("/faculty/requests/<int:req_id>/delete", methods=["POST"])
def faculty_delete_request(req_id):
    if session.get("role") != "faculty" or not session.get("faculty_id"):
        flash("Please sign in to manage your requests.", "warning")
        return redirect(url_for("login", role="faculty"))

    req = FacultyRequest.query.get_or_404(req_id)
    if req.faculty_id != session["faculty_id"]:
        flash("You can only delete your own submitted requests.", "danger")
        return redirect(url_for("faculty_portal"))

    db.session.delete(req)
    db.session.commit()
    flash("Request deleted permanently.", "info")
    return redirect(url_for("faculty_portal"))

@app.route("/hod/faculty/<int:fid>/approve", methods=["POST"])
def hod_approve_faculty(fid):
    fac = Faculty.query.get_or_404(fid)
    fac.approval_status = "approved"
    db.session.commit()
    flash(f"Approved faculty account: {fac.name} ({fac.initials}). They can now sign in.", "success")
    return redirect(request.referrer or "/")


@app.route("/hod/faculty/<int:fid>/reject", methods=["POST"])
def hod_reject_faculty(fid):
    fac = Faculty.query.get_or_404(fid)
    fac.approval_status = "rejected"
    db.session.commit()
    flash(f"Rejected faculty registration: {fac.name} ({fac.initials}).", "warning")
    return redirect(request.referrer or "/")

DAY_INDEX_TO_LETTER = {0: "A", 1: "B", 2: "C", 3: "D", 4: "E", 5: "F"}


def _matches_faculty_initials(raw_initials, target_initials):
    """Match faculty initials even when multiple staff share a lab cell (e.g. 'ASR, VF' or 'ASR/VF/LP')."""
    if not raw_initials or not target_initials:
        return False
    tokens = {t.strip().upper() for t in re.split(r"[,/+&()]+|\s+", str(raw_initials)) if t.strip()}
    return target_initials.strip().upper() in tokens

DAY_ORDERS = ["A", "B", "C", "D", "E", "F"]
HOURS = [1, 2, 3, 4, 5]
DAY_INDEX_TO_LETTER = {0: "A", 1: "B", 2: "C", 3: "D", 4: "E", 5: "F"}

def get_faculty_timetable_grid(fac):
    """Build a 6x5 (Day A-F x Hour 1-5) schedule from the active TimetableRun and FacultyExternalDuty."""
    grid = {d: {h: None for h in HOURS} for d in DAY_ORDERS}

    # Prefer latest published run; fall back to latest run overall
    active_run = (
        TimetableRun.query.filter_by(is_published=True)
        .order_by(TimetableRun.created_at.desc(), TimetableRun.id.desc())
        .first()
        or TimetableRun.query.order_by(TimetableRun.created_at.desc(), TimetableRun.id.desc()).first()
    )

    if active_run:
        class_map = {c.id: c.display_name for c in AcademicClass.query.all()}
        slots = TimetableSlot.query.filter_by(run_id=active_run.id).all()

        for s in slots:
            if not _matches_faculty_initials(s.faculty_initials, fac.initials):
                continue

            d = DAY_INDEX_TO_LETTER.get(s.day_order, str(s.day_order).strip().upper())
            h = parse_hour_int(s.hour_slot)
            if d not in grid or h not in grid[d]:
                continue

            sec_name = class_map.get(s.class_id, f"Class {s.class_id}")
            subj_name = (s.subject_label or "").strip()
            tag = "LAB" if s.is_lab else ("Fixed" if s.is_fixed else "")

            # Merge combined-class sections occupying the exact same slot
            if grid[d][h] is None:
                grid[d][h] = {"section": sec_name, "subject": subj_name, "room": tag}
            else:
                if sec_name and sec_name not in grid[d][h]["section"]:
                    grid[d][h]["section"] += f" + {sec_name}"
                if subj_name and subj_name not in grid[d][h]["subject"]:
                    grid[d][h]["subject"] += f" / {subj_name}"

    # Include external / BCA duties for the same academic year & semester
    duty_q = FacultyExternalDuty.query.filter_by(faculty_id=fac.id)
    if active_run:
        duty_q = duty_q.filter_by(
            academic_year=active_run.academic_year,
            semester_type=active_run.semester_type,
        )

    for duty in duty_q.all():
        d = DAY_INDEX_TO_LETTER.get(duty.day_order, str(duty.day_order).strip().upper())
        h = parse_hour_int(duty.hour_slot)
        if d in grid and h in grid[d] and grid[d][h] is None:
            grid[d][h] = {
                "section": "External / BCA",
                "subject": duty.label or "External Duty",
                "room": "External",
            }

    assigned_hours = sum(
        1 for d in DAY_ORDERS for h in HOURS if grid[d][h] is not None
    )
    return grid, assigned_hours

def _get_logged_in_faculty():
    """Resolve the currently logged-in Faculty record from session."""
    if session.get("role") != "faculty":
        return None
    for key in ("faculty_db_id", "faculty_pk", "user_id", "faculty_id"):
        val = session.get(key)
        if val is not None:
            if isinstance(val, int) or (isinstance(val, str) and val.isdigit()):
                fac = Faculty.query.get(int(val))
                if fac:
                    return fac
            if isinstance(val, str):
                fac = Faculty.query.filter(
                    db.or_(
                        Faculty.faculty_id == val,
                        Faculty.initials == val,
                        Faculty.email == val,
                    )
                ).first()
                if fac:
                    return fac
    if session.get("user"):
        u = str(session.get("user")).strip()
        return Faculty.query.filter(
            db.or_(
                Faculty.faculty_id == u,
                Faculty.initials == u,
                Faculty.email == u,
            )
        ).first()
    return None


def _get_active_run_and_maps():
    """Return active TimetableRun, class map, active faculty list, and per-faculty busy schedule."""
    active_run = (
        TimetableRun.query.filter_by(is_published=True)
        .order_by(TimetableRun.created_at.desc(), TimetableRun.id.desc())
        .first()
        or TimetableRun.query.order_by(TimetableRun.created_at.desc(), TimetableRun.id.desc()).first()
    )
    class_map = {c.id: c.display_name for c in AcademicClass.query.all()}
    active_faculty = Faculty.query.filter_by(is_active=True).order_by(Faculty.name.asc()).all()
    fac_by_ini = {f.initials.strip().upper(): f for f in active_faculty if f.initials}

    # busy_map[ini_upper][(day_letter, hour_int)] = list of slot dicts
    busy_map = {ini: {} for ini in fac_by_ini}

    if active_run:
        slots = TimetableSlot.query.filter_by(run_id=active_run.id).all()
        for s in slots:
            if not s.faculty_initials:
                continue
            d = DAY_INDEX_TO_LETTER.get(s.day_order, str(s.day_order).strip().upper())
            h = parse_hour_int(s.hour_slot)
            if d not in DAY_ORDERS or h not in HOURS:
                continue
            sec_name = class_map.get(s.class_id, f"Class {s.class_id}")
            tokens = {
                t.strip().upper()
                for t in re.split(r"[,/+&()]+|\s+", str(s.faculty_initials))
                if t.strip()
            }
            for ini in tokens:
                if ini not in busy_map:
                    continue
                busy_map[ini].setdefault((d, h), []).append({
                    "class_name": sec_name,
                    "subject": (s.subject_label or "").strip(),
                    "is_lab": bool(s.is_lab),
                    "is_fixed": bool(s.is_fixed),
                    "is_external": False,
                })

        duties = FacultyExternalDuty.query.filter_by(
            academic_year=active_run.academic_year,
            semester_type=active_run.semester_type,
        ).all()
        for duty in duties:
            if not duty.faculty or not duty.faculty.initials:
                continue
            ini = duty.faculty.initials.strip().upper()
            if ini not in busy_map:
                continue
            d = DAY_INDEX_TO_LETTER.get(duty.day_order, str(duty.day_order).strip().upper())
            h = parse_hour_int(duty.hour_slot)
            if d not in DAY_ORDERS or h not in HOURS:
                continue
            busy_map[ini].setdefault((d, h), []).append({
                "class_name": "External / BCA",
                "subject": (duty.label or "External Duty").strip(),
                "is_lab": "lab" in (duty.label or "").lower(),
                "is_fixed": True,
                "is_external": True,
            })

    return active_run, class_map, active_faculty, fac_by_ini, busy_map


@app.route("/api/faculty/exchange-partners")
def api_faculty_exchange_partners():
    """Return faculties teaching at (partner_day, partner_hour) with class, subject, and swap clash status."""
    me = _get_logged_in_faculty()
    if not me:
        return jsonify({"ok": False, "error": "Please sign in as faculty."}), 401

    my_day = (request.args.get("my_day") or "").strip().upper()
    my_hour = parse_hour_int(request.args.get("my_hour"))
    partner_day = (request.args.get("partner_day") or "").strip().upper()
    partner_hour = parse_hour_int(request.args.get("partner_hour"))
    selected_class = (request.args.get("class_section") or "").strip()

    if partner_day not in DAY_ORDERS or partner_hour not in HOURS:
        return jsonify({"ok": False, "error": "Select a valid Partner Day Order and Hour."}), 400

    active_run, _, active_faculty, _, busy_map = _get_active_run_and_maps()
    if not active_run:
        return jsonify({"ok": False, "error": "No timetable has been published yet."}), 200

    my_ini = me.initials.strip().upper()
    my_busy = busy_map.get(my_ini, {})
    same_slot = (my_day == partner_day and my_hour == partner_hour)

    me_at_partner_entries = my_busy.get((partner_day, partner_hour), [])
    me_free_at_partner = (len(me_at_partner_entries) == 0)
    me_partner_conflict = ", ".join(
        f"{e['class_name']} ({e['subject']})" for e in me_at_partner_entries
    )

    my_at_my_entries = my_busy.get((my_day, my_hour), []) if (my_day in DAY_ORDERS and my_hour in HOURS) else []
    my_slot_summary = ", ".join(
        f"{e['class_name']} ({e['subject']})" for e in my_at_my_entries
    ) or "Free Hour"

    results = []
    sel_cls_low = selected_class.lower()

    for f in active_faculty:
        if f.id == me.id or not f.initials:
            continue
        ini = f.initials.strip().upper()
        f_busy = busy_map.get(ini, {})
        entries = f_busy.get((partner_day, partner_hour), [])
        if not entries:
            continue

        # Merge combined sections cleanly
        classes_taken = []
        subjects_taken = []
        has_lab = False
        is_external_only = True
        for e in entries:
            if e["class_name"] and e["class_name"] not in classes_taken:
                classes_taken.append(e["class_name"])
            if e["subject"] and e["subject"] not in subjects_taken:
                subjects_taken.append(e["subject"])
            if e["is_lab"]:
                has_lab = True
            if not e["is_external"]:
                is_external_only = False

        if is_external_only:
            continue

        class_display = " + ".join(classes_taken)
        subject_display = " / ".join(subjects_taken)

        same_class = bool(
            sel_cls_low
            and any(sel_cls_low in c.lower() or c.lower() in sel_cls_low for c in classes_taken)
        )

        partner_at_my_entries = (
            f_busy.get((my_day, my_hour), [])
            if (my_day in DAY_ORDERS and my_hour in HOURS)
            else []
        )
        partner_free_at_my = (len(partner_at_my_entries) == 0)
        partner_conflict = ", ".join(
            f"{e['class_name']} ({e['subject']})" for e in partner_at_my_entries
        )

        results.append({
            "id": f.id,
            "name": f.name,
            "initials": f.initials,
            "designation": f.designation,
            "stream": f.stream,
            "class_name": class_display,
            "subject": subject_display,
            "is_lab": has_lab,
            "same_class": same_class,
            "partner_free_at_my_slot": partner_free_at_my,
            "partner_conflict": partner_conflict,
            "swap_clean": (not same_slot) and me_free_at_partner and partner_free_at_my,
        })

    # Rank: same class first, clean clash-free swaps first, non-lab first, then name
    results.sort(key=lambda r: (
        0 if r["same_class"] else 1,
        0 if r["partner_free_at_my_slot"] else 1,
        1 if r["is_lab"] else 0,
        r["name"].lower(),
    ))

    return jsonify({
        "ok": True,
        "same_slot": same_slot,
        "my_slot_summary": my_slot_summary,
        "me_free_at_partner_slot": me_free_at_partner,
        "me_partner_conflict": me_partner_conflict,
        "partners": results,
    })


@app.route("/api/faculty/free-substitutes")
def api_faculty_free_substitutes():
    """Return faculties who have a free hour at (day, hour), ranked like HOD substitutions."""
    me = _get_logged_in_faculty()
    if not me:
        return jsonify({"ok": False, "error": "Please sign in as faculty."}), 401

    day = (request.args.get("day") or "").strip().upper()
    hour = parse_hour_int(request.args.get("hour"))

    if day not in DAY_ORDERS or hour not in HOURS:
        return jsonify({"ok": False, "error": "Select a valid Day Order and Hour Slot."}), 400

    active_run, _, active_faculty, _, busy_map = _get_active_run_and_maps()
    if not active_run:
        return jsonify({"ok": False, "error": "No timetable has been published yet."}), 200

    free_list = []
    for f in active_faculty:
        if f.id == me.id or not f.initials:
            continue
        ini = f.initials.strip().upper()
        f_busy = busy_map.get(ini, {})

        # Skip anyone teaching or on external duty during (day, hour)
        if (day, hour) in f_busy:
            continue

        day_hours = sorted(h for (d, h) in f_busy.keys() if d == day)
        daily_load = len(day_hours)
        cycle_load = len(f_busy)

        # Check if taking this hour creates 3 consecutive teaching hours
        occupied = set(day_hours) | {hour}
        creates_streak = any(
            (s in occupied and (s + 1) in occupied and (s + 2) in occupied)
            for s in (1, 2, 3)
        )

        is_hod = (f.designation or "").strip().lower() == "hod"
        free_list.append({
            "id": f.id,
            "name": f.name,
            "initials": f.initials,
            "designation": f.designation,
            "stream": f.stream,
            "daily_load": daily_load,
            "cycle_load": cycle_load,
            "max_hours": f.max_hours,
            "creates_streak": creates_streak,
            "is_hod": is_hod,
            "busy_hours_text": ", ".join(f"Hr {h}" for h in day_hours) if day_hours else "Free all day",
        })

    # Smart ranking: avoid 3-hour streak, non-HoD preference, lightest day load, lightest cycle load
    free_list.sort(key=lambda r: (
        1 if r["creates_streak"] else 0,
        1 if r["is_hod"] else 0,
        r["daily_load"],
        r["cycle_load"],
        r["name"].lower(),
    ))

    return jsonify({
        "ok": True,
        "day": day,
        "hour": hour,
        "free_faculty": free_list,
    })

@app.route("/faculty/portal")
def faculty_portal():
    if session.get("role") != "faculty" or not session.get("faculty_id"):
        flash("Please sign in through the Faculty Portal.", "warning")
        return redirect(url_for("login", role="faculty"))

    fac = Faculty.query.get_or_404(session["faculty_id"])
    selected_day = (request.args.get("day") or "A").strip().upper()
    if selected_day not in DAY_ORDERS:
        selected_day = "A"

    grid, assigned_hours = get_faculty_timetable_grid(fac)

    other_faculty = (
        Faculty.query.filter(Faculty.id != fac.id, Faculty.is_active == True)
        .order_by(Faculty.name.asc())
        .all()
    )

    my_requests = (
        FacultyRequest.query.filter_by(faculty_id=fac.id)
        .order_by(FacultyRequest.created_at.desc())
        .all()
    )

    incoming_requests = (
        FacultyRequest.query.filter_by(target_faculty_id=fac.id)
        .order_by(FacultyRequest.created_at.desc())
        .all()
    )

    pending_count = sum(1 for r in my_requests if r.status == "pending")
    approved_count = sum(1 for r in my_requests if r.status == "approved")

    overrides = build_faculty_schedule_overrides(fac)

    # Classes dropdown options from active TimetableRun (fallback to all AcademicClass)
    active_run = (
        TimetableRun.query.filter_by(is_published=True)
        .order_by(TimetableRun.created_at.desc(), TimetableRun.id.desc())
        .first()
        or TimetableRun.query.order_by(TimetableRun.created_at.desc(), TimetableRun.id.desc()).first()
    )
    if active_run:
        class_rows = AcademicClass.query.filter_by(
            academic_year=active_run.academic_year,
            semester_type=active_run.semester_type,
        ).order_by(AcademicClass.program_type.desc(), AcademicClass.year_of_study, AcademicClass.section).all()
    else:
        class_rows = AcademicClass.query.order_by(
            AcademicClass.program_type.desc(), AcademicClass.year_of_study, AcademicClass.section
        ).all()

    class_options = [c.display_name for c in class_rows]
    # Also include any combined class labels present in this faculty's own timetable grid
    for d in DAY_ORDERS:
        for h in HOURS:
            slot = grid[d][h]
            if slot and slot.get("section") and slot["section"] != "External / BCA":
                if slot["section"] not in class_options:
                    class_options.append(slot["section"])

    pending_incoming_count = sum(1 for r in incoming_requests if r.status == "pending")

    return render_template(
        "faculty_portal.html",
        faculty=fac,
        day_orders=DAY_ORDERS,
        hours=HOURS,
        selected_day=selected_day,
        grid=grid,
        assigned_hours=assigned_hours,
        other_faculty=other_faculty,
        my_requests=my_requests,
        incoming_requests=incoming_requests,
        pending_count=pending_count,
        approved_count=approved_count,
        today_iso=date.today().isoformat(),
        overrides=overrides,
        class_options=class_options,
        pending_incoming_count=pending_incoming_count,
    )

@app.route("/faculty/change-password", methods=["POST"])
def faculty_change_password():
    me = _get_logged_in_faculty()
    if not me:
        flash("Please sign in as faculty to change your password.", "warning")
        return redirect(url_for("login", role="faculty"))

    current_password = (request.form.get("current_password") or "").strip()
    new_password = (request.form.get("new_password") or "").strip()
    confirm_password = (request.form.get("confirm_password") or "").strip()

    if not current_password or not new_password or not confirm_password:
        flash("All password fields are required.", "danger")
        return redirect(url_for("faculty_portal"))

    if not me.password_hash or not check_password_hash(me.password_hash, current_password):
        flash("Current password is incorrect.", "danger")
        return redirect(url_for("faculty_portal"))

    if len(new_password) < 6:
        flash("New password must be at least 6 characters long.", "danger")
        return redirect(url_for("faculty_portal"))

    if new_password != confirm_password:
        flash("New password and confirm password do not match.", "danger")
        return redirect(url_for("faculty_portal"))

    if new_password == current_password:
        flash("New password must be different from your current password.", "warning")
        return redirect(url_for("faculty_portal"))

    me.password_hash = generate_password_hash(new_password)
    db.session.commit()
    flash("Your password has been updated successfully.", "success")
    return redirect(url_for("faculty_portal"))


@app.route("/faculty/requests/submit", methods=["POST"])
def faculty_submit_request():
    if session.get("role") != "faculty" or not session.get("faculty_id"):
        flash("Please sign in to submit requests.", "warning")
        return redirect(url_for("login", role="faculty"))

    fac = Faculty.query.get_or_404(session["faculty_id"])
    req_type = (request.form.get("request_type") or "").strip()
    req_date = (request.form.get("request_date") or "").strip()
    day_order = (request.form.get("day_order") or "").strip().upper()
    hour_slot = (request.form.get("hour_slot") or "").strip()
    class_section = (request.form.get("class_section") or "").strip()
    subject_name = (request.form.get("subject_name") or "").strip()
    reason = (request.form.get("reason") or "").strip()

    if req_type not in ("mutual_exchange", "substitution", "leave_permission"):
        flash("Invalid request type.", "danger")
        return redirect(url_for("faculty_portal"))

    if not req_date or not reason:
        flash("Please select a date and provide a reason.", "warning")
        return redirect(url_for("faculty_portal"))

    raw_target_id = (request.form.get("target_faculty_id") or "").strip()
    try:
        target_faculty_id = int(raw_target_id) if raw_target_id else None
    except ValueError:
        target_faculty_id = None

    swap_day_order = (request.form.get("swap_day_order") or "").strip().upper() or None
    swap_hour_slot = (request.form.get("swap_hour_slot") or "").strip() or None
    leave_scope = (request.form.get("leave_scope") or "").strip() or None

    if req_type == "mutual_exchange":
        if not target_faculty_id or not day_order or not hour_slot or not swap_day_order or not swap_hour_slot:
            flash("For Mutual Exchange, select the partner faculty and both hour slots.", "warning")
            return redirect(url_for("faculty_portal"))
        if target_faculty_id == fac.id:
            flash("You cannot select yourself as an exchange partner.", "warning")
            return redirect(url_for("faculty_portal"))
    elif req_type == "substitution":
        if not day_order or not hour_slot:
            flash("For Substitution, select the Day Order and Hour Slot.", "warning")
            return redirect(url_for("faculty_portal"))
        if target_faculty_id == fac.id:
            flash("You cannot select yourself as a substitute.", "warning")
            return redirect(url_for("faculty_portal"))
    elif req_type == "leave_permission":
        target_faculty_id = None
        leave_scope = leave_scope or "Single Hour Permission"
        if leave_scope == "Single Hour Permission" and not hour_slot:
            flash("Please choose which hour you need permission for.", "warning")
            return redirect(url_for("faculty_portal"))
        if leave_scope != "Single Hour Permission":
            hour_slot = leave_scope

    target_fac = Faculty.query.get(target_faculty_id) if target_faculty_id else None
    if target_faculty_id and not target_fac:
        flash("Selected faculty member could not be found.", "danger")
        return redirect(url_for("faculty_portal"))

    new_req = FacultyRequest(
        request_type=req_type,
        faculty_id=fac.id,
        target_faculty_id=target_fac.id if target_fac else None,
        request_date=req_date,
        day_order=day_order or None,
        hour_slot=hour_slot or None,
        class_section=class_section or None,
        subject_name=subject_name or None,
        swap_day_order=swap_day_order,
        swap_hour_slot=swap_hour_slot,
        leave_scope=leave_scope,
        reason=reason,
        status="pending",
    )
    db.session.add(new_req)
    db.session.commit()

    labels = {
        "mutual_exchange": "Mutual Hour Exchange",
        "substitution": "Substitution",
        "leave_permission": leave_scope or "Permission / Leave",
    }
    if target_fac:
        flash(
            f"{labels[req_type]} request sent to HOD and notified {target_fac.name} ({target_fac.initials}).",
            "success",
        )
    else:
        flash(f"{labels[req_type]} request submitted to the HOD for approval.", "success")

    return redirect(url_for("faculty_portal"))


@app.route("/faculty/requests/<int:req_id>/cancel", methods=["POST"])
def faculty_cancel_request(req_id):
    if session.get("role") != "faculty" or not session.get("faculty_id"):
        return redirect(url_for("login", role="faculty"))

    req = FacultyRequest.query.get_or_404(req_id)
    if req.faculty_id != session["faculty_id"]:
        flash("You can only cancel your own requests.", "danger")
        return redirect(url_for("faculty_portal"))

    if req.status != "pending":
        flash("Only pending requests can be cancelled.", "warning")
        return redirect(url_for("faculty_portal"))

    db.session.delete(req)
    db.session.commit()
    flash("Request cancelled.", "info")
    return redirect(url_for("faculty_portal"))


# -------------------- SYLLABUS MANAGER & PDF PARSER --------------------

@app.route("/syllabi", methods=["GET", "POST"])
@login_required
def syllabi():
    parsed_preview = None

    if request.method == "POST":
        action = request.form.get("action")

        if action == "upload_pdf":
            pdf_file = request.files.get("syllabus_pdf")
            if not pdf_file or not pdf_file.filename.lower().endswith(".pdf"):
                flash("Please upload a valid LOCF syllabus PDF file.", "danger")
                return redirect(url_for("syllabi"))
            fname = secure_filename(pdf_file.filename)
            fpath = os.path.join(app.config["UPLOAD_FOLDER"], fname)
            pdf_file.save(fpath)
            try:
                parsed_preview = parse_syllabus_pdf(fpath)
                parsed_preview["source_pdf"] = fname
                flash(
                    f"Extracted {len(parsed_preview['courses'])} courses from {fname}. "
                    "Review acronyms & streams below, then click Save Syllabus.",
                    "info",
                )
            except Exception as exc:
                flash(f"PDF parsing error: {exc}", "danger")

        elif action == "save_parsed":
            name = request.form.get("syllabus_name", "").strip()
            ptype = request.form.get("program_type", "UG")
            ryear = int(request.form.get("revision_year", 2027))
            src_pdf = request.form.get("source_pdf", "")

            if not name:
                flash("Syllabus name is required.", "danger")
                return redirect(url_for("syllabi"))
            if SyllabusVersion.query.filter_by(name=name).first():
                flash(f"A syllabus named '{name}' already exists. Choose a unique name.", "warning")
                return redirect(url_for("syllabi"))

            sv = SyllabusVersion(name=name, program_type=ptype, revision_year=ryear, source_pdf=src_pdf)
            db.session.add(sv)
            db.session.flush()

            sems = request.form.getlist("semester[]")
            codes = request.form.getlist("course_code[]")
            titles = request.form.getlist("title[]")
            acronyms = request.form.getlist("acronym[]")
            ctypes = request.form.getlist("course_type[]")
            hours_list = request.form.getlist("hours_per_week[]")
            credits_list = request.form.getlist("credits[]")
            streams = request.form.getlist("stream[]")
            labs = request.form.getlist("is_lab[]")

            saved_count = 0
            for i in range(len(codes)):
                hrs = int(hours_list[i] or 0)
                stream = streams[i]
                is_ext = (stream == "External")
                is_lab = (labs[i] == "1")
                db.session.add(Course(
                    syllabus_version_id=sv.id,
                    semester=int(sems[i] or 1),
                    course_code=codes[i].strip(),
                    title=titles[i].strip(),
                    acronym=acronyms[i].strip() or codes[i].strip(),
                    course_type=ctypes[i].strip(),
                    hours_per_week=hrs,
                    credits=int(credits_list[i] or 0),
                    stream=stream,
                    is_external=is_ext,
                    is_lab=is_lab,
                    lab_block_size=(3 if hrs == 3 else 2) if is_lab and hrs > 0 else 1,
                    is_combined=(ctypes[i].strip() == "ES"),
                ))
                saved_count += 1

            db.session.commit()
            flash(f"Saved '{name}' with {saved_count} courses.", "success")
            return redirect(url_for("syllabi", view_id=sv.id))

        elif action == "update_course":
            cid = int(request.form.get("course_id"))
            course = Course.query.get_or_404(cid)

            old_acronym = (course.acronym or "").strip()
            new_acronym = (request.form.get("acronym") or "").strip() or old_acronym

            course.acronym = new_acronym
            course.hours_per_week = int(request.form.get("hours_per_week", course.hours_per_week))
            course.stream = request.form.get("stream", course.stream)
            course.is_external = (course.stream == "External")
            course.is_lab = ("is_lab" in request.form)

            synced_slots = 0
            updated_slot_ids = set()

            # 1. Sync all TimetableSlot rows linked directly through CourseAllocation
            #    (Updates published & draft timetables, Faculty Portal grid, and exports)
            alloc_model = globals().get("CourseAllocation")
            if alloc_model is not None:
                alloc_ids = [
                    a.id for a in alloc_model.query.filter_by(course_id=course.id).all()
                ]
                if alloc_ids:
                    linked_slots = TimetableSlot.query.filter(
                        TimetableSlot.allocation_id.in_(alloc_ids)
                    ).all()
                    for slot in linked_slots:
                        if old_acronym and old_acronym in (slot.subject_label or ""):
                            slot.subject_label = slot.subject_label.replace(old_acronym, new_acronym, 1)
                        else:
                            slot.subject_label = new_acronym
                        slot.is_lab = course.is_lab
                        updated_slot_ids.add(slot.id)
                        synced_slots += 1

            # 2. Identify classes using this syllabus & semester for unlinked/fixed slots & requests
            class_query = AcademicClass.query
            if hasattr(AcademicClass, "syllabus_version_id"):
                class_query = class_query.filter_by(syllabus_version_id=course.syllabus_version_id)
            elif hasattr(AcademicClass, "syllabus_id"):
                class_query = class_query.filter_by(syllabus_id=course.syllabus_version_id)
            if hasattr(AcademicClass, "semester_number"):
                class_query = class_query.filter_by(semester_number=course.semester)

            matching_classes = class_query.all()
            matching_class_ids = [c.id for c in matching_classes]
            matching_class_names = [
                c.display_name for c in matching_classes if getattr(c, "display_name", None)
            ]

            if old_acronym and old_acronym != new_acronym and matching_class_ids:
                # 2a. Sync any TimetableSlot rows without allocation_id (e.g., fixed/GE/OE slots)
                fallback_slots = TimetableSlot.query.filter(
                    TimetableSlot.class_id.in_(matching_class_ids),
                    TimetableSlot.subject_label == old_acronym,
                ).all()
                for slot in fallback_slots:
                    if slot.id not in updated_slot_ids:
                        slot.subject_label = new_acronym
                        slot.is_lab = course.is_lab
                        synced_slots += 1

                # 2b. Sync pre-locked FixedSlot templates if that model exists
                fixed_model = globals().get("FixedSlot")
                if fixed_model is not None and hasattr(fixed_model, "subject_label"):
                    fixed_rows = fixed_model.query.filter(
                        fixed_model.class_id.in_(matching_class_ids),
                        fixed_model.subject_label == old_acronym,
                    ).all()
                    for fx in fixed_rows:
                        fx.subject_label = new_acronym

                # 2c. Sync Faculty Portal exchange/substitution request history
                req_model = globals().get("FacultyRequest")
                if req_model is not None and matching_class_names:
                    req_rows = req_model.query.filter(
                        req_model.class_section.in_(matching_class_names),
                        req_model.subject_name == old_acronym,
                    ).all()
                    for req in req_rows:
                        req.subject_name = new_acronym
            if old_acronym and old_acronym != new_acronym:
                for alloc in CourseAllocation.query.filter(
                    db.or_(
                        CourseAllocation.course_id == course.id,
                        db.and_(
                            CourseAllocation.class_id.in_(matching_class_ids) if matching_class_ids else False,
                            CourseAllocation.subject_label == old_acronym,
                        ),
                    )
                ).all():
                    alloc.subject_label = new_acronym
            db.session.commit()
            if synced_slots:
                flash(
                    f"Updated {course.course_code} ({course.acronym}) and synced {synced_slots} timetable slot(s).",
                    "success",
                )
            else:
                flash(f"Updated {course.course_code} ({course.acronym}).", "success")
            return redirect(url_for("syllabi", view_id=course.syllabus_version_id))

        elif action == "delete_syllabus":
            sid = int(request.form.get("syllabus_id"))
            if AcademicClass.query.filter_by(syllabus_version_id=sid).first():
                flash("Cannot delete a syllabus currently linked to active classes.", "danger")
            else:
                sv = SyllabusVersion.query.get_or_404(sid)
                db.session.delete(sv)
                db.session.commit()
                flash("Syllabus deleted.", "info")
            return redirect(url_for("syllabi"))

    all_syllabi = SyllabusVersion.query.order_by(SyllabusVersion.revision_year.desc(), SyllabusVersion.program_type).all()
    view_id = request.args.get("view_id", type=int) or (all_syllabi[0].id if all_syllabi else None)
    selected_syllabus = SyllabusVersion.query.get(view_id) if view_id else None
    courses = (
        Course.query.filter_by(syllabus_version_id=selected_syllabus.id)
        .order_by(Course.semester, Course.course_code).all()
        if selected_syllabus else []
    )

    return render_template(
        "syllabi.html",
        syllabi=all_syllabi,
        selected_syllabus=selected_syllabus,
        courses=courses,
        parsed_preview=parsed_preview,
    )


# -------------------- FACULTY & EXTERNAL BCA DUTIES --------------------

@app.route("/faculty", methods=["GET", "POST"])
@login_required
def faculty():
    if request.method == "POST":
        action = request.form.get("action")

        if action == "add_faculty":
            initials = request.form.get("initials", "").strip().upper()
            name = request.form.get("name", "").strip()
            designation = request.form.get("designation", "Assistant Professor")
            stream = request.form.get("stream", "Commerce")
            max_hours = int(request.form.get("max_hours", 14 if designation == "HoD" else 18))
            if not initials or not name:
                flash("Initials and Name are required.", "danger")
            elif Faculty.query.filter_by(initials=initials).first():
                flash(f"Faculty with initials '{initials}' already exists.", "warning")
            else:
                db.session.add(Faculty(
                    initials=initials, name=name, designation=designation,
                    stream=stream, max_hours=max_hours
                ))
                db.session.commit()
                flash(f"Added {name} ({initials}).", "success")

        elif action == "update_faculty":
            fid = int(request.form.get("faculty_id"))
            f = Faculty.query.get_or_404(fid)

            old_initials = (f.initials or "").strip()
            new_initials = (request.form.get("initials") or old_initials).strip().upper()

            if not new_initials:
                flash("Faculty initials cannot be empty.", "danger")
                return redirect(url_for("faculty"))

            if new_initials != old_initials:
                dup = Faculty.query.filter(Faculty.initials == new_initials, Faculty.id != f.id).first()
                if dup:
                    flash(f"Initials '{new_initials}' are already assigned to {dup.name}.", "danger")
                    return redirect(url_for("faculty"))

            f.initials = new_initials
            f.name = request.form.get("name", f.name).strip()
            f.designation = request.form.get("designation", f.designation)
            f.stream = request.form.get("stream", f.stream)
            f.max_hours = int(request.form.get("max_hours", f.max_hours))
            f.is_active = ("is_active" in request.form)

            synced = sync_faculty_initials_everywhere(old_initials, new_initials)
            db.session.commit()

            if synced:
                flash(f"Updated {f.name} ({f.initials}) and synced {synced} timetable/slot record(s).", "success")
            else:
                flash(f"Updated {f.name} ({f.initials}).", "success")

        elif action == "add_duty":
            fid = int(request.form.get("faculty_id"))
            day_order = int(request.form.get("day_order"))
            hour_slot = int(request.form.get("hour_slot"))
            label = request.form.get("label", "").strip()
            ay = request.form.get("academic_year", "2026-27")
            sem_type = request.form.get("semester_type", "EVEN")
            if label:
                db.session.add(FacultyExternalDuty(
                    faculty_id=fid, academic_year=ay, semester_type=sem_type,
                    day_order=day_order, hour_slot=hour_slot, label=label
                ))
                db.session.commit()
                flash("Cross-department duty blocked on faculty calendar.", "success")

        elif action == "delete_duty":
            did = int(request.form.get("duty_id"))
            duty = FacultyExternalDuty.query.get_or_404(did)
            db.session.delete(duty)
            db.session.commit()
            flash("Removed external duty.", "info")

        return redirect(url_for("faculty"))

    staff = Faculty.query.order_by(Faculty.is_active.desc(), Faculty.id).all()
    duties = FacultyExternalDuty.query.order_by(
        FacultyExternalDuty.faculty_id, FacultyExternalDuty.day_order, FacultyExternalDuty.hour_slot
    ).all()
    return render_template("faculty.html", staff=staff, duties=duties)

# -------------------- CLASSES, PRE-LOCK FIXED SLOTS & ALLOCATIONS --------------------

@app.route("/classes", methods=["GET", "POST"])
@login_required
def classes_setup():
    detected_import = None

    if request.method == "POST":
        action = request.form.get("action")

        if action == "add_class":
            ay = request.form.get("academic_year", "2026-27").strip()
            sem_type = request.form.get("semester_type", "EVEN")
            ptype = request.form.get("program_type", "UG")
            year_study = int(request.form.get("year_of_study", 1))
            sem_num = year_study * 2 if sem_type == "EVEN" else year_study * 2 - 1
            section = request.form.get("section", "D").strip().upper()
            syl_id = int(request.form.get("syllabus_version_id"))
            roman = {1: "I", 2: "II", 3: "III"}.get(year_study, str(year_study))
            display = f"{roman} B.Com CA {section}" if ptype == "UG" else f"{roman} M.Com CA"

            ac = AcademicClass(
                academic_year=ay, semester_type=sem_type, program_type=ptype,
                year_of_study=year_study, semester_number=sem_num, section=section,
                display_name=display, syllabus_version_id=syl_id
            )
            db.session.add(ac)
            db.session.commit()
            flash(f"Added class '{display}'. Lock fixed slots and assign faculty below.", "success")
            return redirect(url_for("classes_setup", class_id=ac.id))

        elif action == "update_class":
            cid = int(request.form.get("class_id"))
            ac = AcademicClass.query.get_or_404(cid)
            old_display = (ac.display_name or "").strip()
            new_display = (request.form.get("display_name") or "").strip()

            if not new_display:
                flash("Class display name cannot be empty.", "danger")
                return redirect(url_for("classes_setup", class_id=cid))

            ac.display_name = new_display
            if request.form.get("section"):
                ac.section = request.form.get("section").strip().upper()
            if request.form.get("syllabus_version_id"):
                ac.syllabus_version_id = int(request.form.get("syllabus_version_id"))

            synced = sync_class_name_everywhere(old_display, ac.display_name)
            db.session.commit()
            if synced:
                flash(f"Updated class '{ac.display_name}' and synced {synced} request record(s).", "success")
            else:
                flash(f"Updated class '{ac.display_name}'.", "success")
            return redirect(url_for("classes_setup", class_id=cid))

        elif action == "delete_class":
            cid = int(request.form.get("class_id"))
            ac = AcademicClass.query.get_or_404(cid)
            TimetableSlot.query.filter_by(class_id=cid).delete()
            db.session.delete(ac)
            db.session.commit()
            flash(f"Removed class '{ac.display_name}'.", "info")
            return redirect(url_for("classes_setup"))

        elif action == "save_fixed_slots":
            cid = int(request.form.get("class_id"))
            ac = AcademicClass.query.get_or_404(cid)
            apply_all = ("apply_all_sections" in request.form)

            targets = [ac]
            if apply_all:
                targets = AcademicClass.query.filter_by(
                    academic_year=ac.academic_year,
                    semester_type=ac.semester_type,
                    program_type=ac.program_type,
                    year_of_study=ac.year_of_study,
                ).all()

            fac_lookup = {f.id: f.initials.upper() for f in Faculty.query.all()}
            total_pub_synced = 0
            total_pub_conflicts = 0

            for target in targets:
                prev_fac = {
                    (fs.day_order, fs.hour_slot): (fs.faculty_id, fs.assist_faculty_initials)
                    for fs in target.fixed_slots if fs.faculty_id or fs.assist_faculty_initials
                }
                FixedSlot.query.filter_by(class_id=target.id).delete()
                for d in range(6):
                    for h in range(1, 6):
                        val = request.form.get(f"fix_{d}_{h}", "").strip()
                        if not val:
                            continue
                        raw_fid = request.form.get(f"fix_fac_{d}_{h}", "").strip()
                        raw_assist = request.form.get(f"fix_assist_{d}_{h}", "").strip().upper()

                        if target.id == ac.id:
                            fac_id = int(raw_fid) if raw_fid else None
                            assist_ini = raw_assist or None
                        else:
                            prev_fid, prev_assist = prev_fac.get((d, h), (None, None))
                            fac_id = prev_fid if raw_fid else None
                            assist_ini = prev_assist if raw_assist else None

                        if fac_id and assist_ini and fac_lookup.get(fac_id) == assist_ini:
                            assist_ini = None

                        is_lab_lbl = ("lab" in val.lower()) or ("practical" in val.lower())
                        stream = "Lab" if is_lab_lbl else ("Commerce" if fac_id else "External")
                        db.session.add(FixedSlot(
                            class_id=target.id, day_order=d, hour_slot=h,
                            subject_label=val, faculty_id=fac_id,
                            assist_faculty_initials=assist_ini, stream=stream
                        ))

                db.session.flush()
                s_cnt, c_cnt = sync_fixed_slots_to_published(target, fac_lookup)
                total_pub_synced += s_cnt
                total_pub_conflicts += c_cnt

            db.session.commit()
            sync_note = f" Synced {total_pub_synced} slot(s) to the published timetable." if total_pub_synced else ""
            conflict_note = (
                f" ({total_pub_conflicts} slot(s) already hold a scheduled theory/lab hour—re-generate or swap to apply.)"
                if total_pub_conflicts else ""
            )
            if apply_all:
                flash(
                    f"Copied locked time slots to all {len(targets)} section(s) in Year {ac.year_of_study}.{sync_note}{conflict_note}",
                    "success",
                )
            else:
                flash(f"Saved locked fixed slots for {ac.display_name}.{sync_note}{conflict_note}", "success")
            return redirect(url_for("classes_setup", class_id=cid))

        elif action == "detect_fixed_pdf":
            pdf_file = request.files.get("other_dept_pdf")
            import_mode = (request.form.get("pdf_import_mode") or "fixed_only").strip()
            if not pdf_file or not pdf_file.filename.lower().endswith(".pdf"):
                flash("Please upload a valid timetable PDF file.", "danger")
                return redirect(url_for("classes_setup"))
            fname = secure_filename(pdf_file.filename)
            fpath = os.path.join(app.config["UPLOAD_FOLDER"], f"ref_{fname}")
            pdf_file.save(fpath)
            try:
                if import_mode == "full_timetable":
                    detected_import = parse_full_department_timetable_pdf(fpath)
                    detected_import["import_mode"] = "full_timetable"
                    detected_import["filename"] = fname
                    flash(
                        f"Parsed full department timetable from {fname}: {len(detected_import['slots'])} slot(s) "
                        f"across {len(detected_import['cohorts'])} class(es) "
                        f"({detected_import['theory_count']} theory, {detected_import['lab_count']} lab, "
                        f"{detected_import['external_count']} external, {detected_import['elective_count']} GE/OE). "
                        f"Edit any cell below and click Import as Editable Timetable.",
                        "info",
                    )
                else:
                    detected_import = parse_other_dept_timetable_pdf(fpath)
                    detected_import["import_mode"] = "fixed_only"
                    detected_import["filename"] = fname
                    flash(
                        f"Detected {len(detected_import['slots'])} fixed slot(s) "
                        f"({detected_import['lab_count']} lab + {detected_import['external_count']} external + "
                        f"{detected_import['elective_count']} GE/OE) from {fname}. Review and apply below.",
                        "info",
                    )
            except Exception as exc:
                flash(f"Could not parse timetable PDF: {exc}", "danger")

        elif action == "apply_detected_fixed":
            raw_target = (request.form.get("target_class_id") or "").strip()
            apply_all_yr = ("apply_all_year_sections" in request.form)
            remove_dup_labs = ("remove_duplicate_lab_allocs" in request.form)
            auto_match = (raw_target == "AUTO")

            selected_indices = set(request.form.getlist("include_idx[]"))
            days = request.form.getlist("imp_day[]")
            hours = request.form.getlist("imp_hour[]")
            labels = request.form.getlist("imp_label[]")
            fac_ids = request.form.getlist("imp_fac[]")
            assists = request.form.getlist("imp_assist[]")
            slot_types = request.form.getlist("imp_type[]")
            ptypes = request.form.getlist("imp_ptype[]")
            years = request.form.getlist("imp_year[]")
            sections = request.form.getlist("imp_sec[]")

            all_classes_list = AcademicClass.query.all()
            fac_lookup = {f.id: f.initials.upper() for f in Faculty.query.all()}
            redirect_cid = None
            ac = None
            fixed_targets = []

            if not auto_match:
                target_class_id = int(raw_target)
                redirect_cid = target_class_id
                ac = AcademicClass.query.get_or_404(target_class_id)
                fixed_targets = (
                    AcademicClass.query.filter_by(
                        academic_year=ac.academic_year,
                        semester_type=ac.semester_type,
                        program_type=ac.program_type,
                        year_of_study=ac.year_of_study,
                    ).all()
                    if apply_all_yr else [ac]
                )

            applied = 0
            touched_classes = set()
            classes_with_new_labs = set()

            for idx_str in selected_indices:
                i = int(idx_str)
                d, h = int(days[i]), int(hours[i])
                lbl = labels[i].strip()
                raw_f = fac_ids[i].strip()
                raw_a = assists[i].strip().upper() if i < len(assists) else ""
                stype = slot_types[i].strip().lower() if i < len(slot_types) else "external"
                if not lbl:
                    continue

                if auto_match:
                    row_ptype = ptypes[i].strip().upper()
                    row_yr = int(years[i])
                    row_sec = sections[i].strip().upper()
                    targets = [
                        c for c in all_classes_list
                        if c.program_type.upper() == row_ptype
                        and c.year_of_study == row_yr
                        and (not row_sec or c.section.upper() == row_sec)
                    ]
                else:
                    targets = fixed_targets

                for target in targets:
                    existing = FixedSlot.query.filter_by(class_id=target.id, day_order=d, hour_slot=h).first()
                    if auto_match:
                        assign_staff = (len(targets) == 1)
                    else:
                        assign_staff = bool(ac and target.id == ac.id)

                    fac_id = (int(raw_f) if raw_f else None) if assign_staff else None
                    assist_ini = (raw_a or None) if (assign_staff and stype == "lab") else None
                    if fac_id and assist_ini and fac_lookup.get(fac_id) == assist_ini:
                        assist_ini = None

                    if stype == "lab":
                        stream_val = "Lab"
                        classes_with_new_labs.add(target.id)
                    elif fac_id:
                        stream_val = "Commerce"
                    else:
                        stream_val = "External"

                    if existing:
                        existing.subject_label = lbl
                        existing.stream = stream_val
                        if fac_id is not None:
                            existing.faculty_id = fac_id
                        if stype == "lab":
                            existing.assist_faculty_initials = assist_ini
                    else:
                        db.session.add(FixedSlot(
                            class_id=target.id, day_order=d, hour_slot=h,
                            subject_label=lbl, faculty_id=fac_id,
                            assist_faculty_initials=assist_ini,
                            stream=stream_val,
                        ))
                    touched_classes.add(target.id)
                applied += 1

            removed_ai_labs = 0
            if remove_dup_labs and classes_with_new_labs:
                old_lab_allocs = CourseAllocation.query.filter(
                    CourseAllocation.class_id.in_(classes_with_new_labs),
                    CourseAllocation.is_lab.is_(True),
                ).all()
                for old_a in old_lab_allocs:
                    TimetableSlot.query.filter_by(allocation_id=old_a.id).update(
                        {"allocation_id": None}, synchronize_session=False
                    )
                    db.session.delete(old_a)
                    removed_ai_labs += 1

            db.session.commit()
            extra_msg = f" Cleared {removed_ai_labs} duplicate AI lab allocation(s)." if removed_ai_labs else ""
            flash(
                f"Applied {applied} detected fixed slot(s) across {len(touched_classes)} class(es).{extra_msg}",
                "success",
            )
            return redirect(url_for("classes_setup", class_id=redirect_cid))

        elif action == "apply_full_timetable_import":
            import json

            raw_json = request.form.get("full_slots_json", "[]")
            run_name = (request.form.get("run_name") or "").strip() or "Imported Department Timetable"
            sync_fixed = ("sync_fixed_slots" in request.form)

            try:
                rows = json.loads(raw_json)
            except Exception:
                flash("Could not read submitted timetable rows. Please try again.", "danger")
                return redirect(url_for("classes_setup"))

            if not rows:
                flash("No slots were selected to import.", "warning")
                return redirect(url_for("classes_setup"))

            all_classes_list = AcademicClass.query.all()
            fac_by_ini = {f.initials.strip().upper(): f.id for f in Faculty.query.all()}

            sample_cls = all_classes_list[0] if all_classes_list else None
            academic_year = sample_cls.academic_year if sample_cls else "2026-27"
            semester_type = sample_cls.semester_type if sample_cls else "EVEN"

            run = TimetableRun(
                academic_year=academic_year,
                semester_type=semester_type,
                name=run_name,
                solver_status="IMPORTED",
                is_published=False,
            )
            db.session.add(run)
            db.session.flush()

            inserted_slots = 0
            matched_classes = set()
            unmatched_cohorts = set()

            for r in rows:
                lbl = (r.get("subject_label") or "").strip()
                if not lbl:
                    continue
                d = int(r["day_order"])
                h = int(r["hour_slot"])
                row_ptype = (r.get("program_type") or "UG").strip().upper()
                row_yr = int(r["year_of_study"])
                row_sec = (r.get("section") or "").strip().upper()
                stype = (r.get("slot_type") or "theory").strip().lower()
                lead_ini = (r.get("lead_initials") or "").strip().upper()
                assist_ini = (r.get("assist_initials") or "").strip().upper()

                if assist_ini and assist_ini == lead_ini:
                    assist_ini = ""

                targets = [
                    c for c in all_classes_list
                    if c.program_type.upper() == row_ptype
                    and c.year_of_study == row_yr
                    and (not row_sec or c.section.upper() == row_sec)
                ]
                if not targets:
                    unmatched_cohorts.add(r.get("cohort_label") or f"{row_ptype} Y{row_yr} {row_sec}")
                    continue

                is_lab = (stype == "lab")
                is_fixed = stype in {"external", "elective", "lab"}
                staff_parts = [p for p in (lead_ini, assist_ini) if p]
                fac_str = "" if stype == "external" else "+".join(staff_parts)

                for target in targets:
                    db.session.add(TimetableSlot(
                        run_id=run.id,
                        class_id=target.id,
                        day_order=d,
                        hour_slot=h,
                        subject_label=lbl,
                        faculty_initials=fac_str,
                        is_fixed=is_fixed,
                        is_lab=is_lab,
                        allocation_id=None,
                    ))
                    inserted_slots += 1
                    matched_classes.add(target.id)

                    if sync_fixed and is_fixed:
                        fac_id = fac_by_ini.get(lead_ini) if lead_ini and stype != "external" else None
                        stream_val = "Lab" if is_lab else ("Commerce" if fac_id else "External")
                        existing_fs = FixedSlot.query.filter_by(
                            class_id=target.id, day_order=d, hour_slot=h
                        ).first()
                        if existing_fs:
                            existing_fs.subject_label = lbl
                            existing_fs.faculty_id = fac_id
                            existing_fs.assist_faculty_initials = assist_ini if is_lab else None
                            existing_fs.stream = stream_val
                        else:
                            db.session.add(FixedSlot(
                                class_id=target.id,
                                day_order=d,
                                hour_slot=h,
                                subject_label=lbl,
                                faculty_id=fac_id,
                                assist_faculty_initials=assist_ini if is_lab else None,
                                stream=stream_val,
                            ))

            db.session.commit()
            warn = f" (Skipped unmatched classes: {', '.join(sorted(unmatched_cohorts))})" if unmatched_cohorts else ""
            flash(
                f"Imported '{run.name}' with {inserted_slots} slot(s) across {len(matched_classes)} class(es). "
                f"You can now edit or swap periods manually here.{warn}",
                "success",
            )
            return redirect(url_for("timetable"))

        elif action == "add_allocation":
            cid = int(request.form.get("class_id"))
            subject_label = request.form.get("subject_label", "").strip()
            stream = request.form.get("stream", "Commerce")
            lead_id = int(request.form.get("lead_faculty_id"))
            times = max(1, int((request.form.get("times_per_cycle") or "1").strip() or 1))
            block_size = max(1, int((request.form.get("block_size") or "1").strip() or 1))
            is_lab = ("is_lab" in request.form) or (block_size > 1)
            combined_grp = request.form.get("combined_group", "").strip() or None

            if not subject_label:
                flash("Please enter or select a subject name.", "warning")
                return redirect(url_for("classes_setup", class_id=cid))

            if is_lab:
                assist_slots = [x.strip().upper() for x in request.form.getlist("add_assist_slot[]")][:block_size]
                lead_fac = Faculty.query.get(lead_id)
                lead_ini = lead_fac.initials.upper() if lead_fac else ""
                if lead_ini and lead_ini in [x for x in assist_slots if x]:
                    flash(f"{lead_ini} is already the Lab Lead for all hours. Pick a different assistant or 'None'.", "warning")
                    return redirect(url_for("classes_setup", class_id=cid))
                while assist_slots and not assist_slots[-1]:
                    assist_slots.pop()
                assist = ",".join(assist_slots) if any(assist_slots) else None

                db.session.add(CourseAllocation(
                    class_id=cid, subject_label=subject_label, stream=stream,
                    lead_faculty_id=lead_id, assist_faculty_initials=assist,
                    times_per_cycle=times, block_size=block_size,
                    is_lab=True, combined_group=combined_grp,
                ))
            else:
                raw_second_id = (request.form.get("second_faculty_id") or "").strip()
                second_times = int((request.form.get("second_times_per_cycle") or "0").strip() or 0)

                if raw_second_id and second_times > 0 and int(raw_second_id) == lead_id:
                    flash("Staff 1 and Staff 2 must be different faculty members. Combine the hours under Staff 1 instead.", "warning")
                    return redirect(url_for("classes_setup", class_id=cid))

                db.session.add(CourseAllocation(
                    class_id=cid, subject_label=subject_label, stream=stream,
                    lead_faculty_id=lead_id, assist_faculty_initials=None,
                    times_per_cycle=times, block_size=1,
                    is_lab=False, combined_group=combined_grp,
                ))

                if raw_second_id and second_times > 0:
                    cg2 = f"{combined_grp}#2" if combined_grp else None
                    db.session.add(CourseAllocation(
                        class_id=cid, subject_label=subject_label, stream=stream,
                        lead_faculty_id=int(raw_second_id), assist_faculty_initials=None,
                        times_per_cycle=second_times, block_size=1,
                        is_lab=False, combined_group=cg2,
                    ))

            db.session.commit()
            flash(f"Saved staff allotment for {subject_label}.", "success")
            return redirect(url_for("classes_setup", class_id=cid))

        elif action == "save_subject_allotment":
            raw_aid1 = (request.form.get("alloc_id_1") or "").strip()
            raw_fid1 = (request.form.get("lead_faculty_id_1") or "").strip()
            if not raw_aid1 or not raw_fid1:
                flash("Missing allotment or Staff 1 selection. Please refresh and try again.", "warning")
                return redirect(url_for("classes_setup"))

            a1 = CourseAllocation.query.get_or_404(int(raw_aid1))
            cid = a1.class_id

            fid1 = int(raw_fid1)
            t1 = max(1, int((request.form.get("times_1") or "1").strip() or 1))
            synced_slots = 0

            if a1.is_lab or a1.block_size > 1:
                assist_slots = [x.strip().upper() for x in request.form.getlist("assist_slot[]")][:max(1, a1.block_size)]
                lead_fac = Faculty.query.get(fid1)
                lead_ini = lead_fac.initials.upper() if lead_fac else ""
                if lead_ini and lead_ini in [x for x in assist_slots if x]:
                    flash(f"{lead_ini} is already the Lab Lead for all hours. Pick a different assistant or 'None'.", "warning")
                    return redirect(url_for("classes_setup", class_id=cid))

                while assist_slots and not assist_slots[-1]:
                    assist_slots.pop()

                a1.lead_faculty_id = fid1
                a1.times_per_cycle = t1
                a1.assist_faculty_initials = ",".join(assist_slots) if any(assist_slots) else None
                synced_slots += sync_allocation_faculty_to_timetables(a1)
            else:
                raw_fid2 = (request.form.get("lead_faculty_id_2") or "").strip()
                t2 = int((request.form.get("times_2") or "0").strip() or 0)

                if raw_fid2 and t2 > 0 and int(raw_fid2) == fid1:
                    flash("Staff 1 and Staff 2 cannot be the same faculty. Combine the hours under Staff 1 instead.", "warning")
                    return redirect(url_for("classes_setup", class_id=cid))

                a1.lead_faculty_id = fid1
                a1.times_per_cycle = t1
                synced_slots += sync_allocation_faculty_to_timetables(a1)

                raw_aid2 = (request.form.get("alloc_id_2") or "").strip()
                a2 = CourseAllocation.query.get(int(raw_aid2)) if raw_aid2 else None

                if raw_fid2 and t2 > 0:
                    base_cg = (a1.combined_group or "").split("#")[0] or None
                    cg2 = f"{base_cg}#2" if base_cg else None
                    if a2:
                        a2.lead_faculty_id = int(raw_fid2)
                        a2.times_per_cycle = t2
                        a2.subject_label = a1.subject_label
                        a2.stream = a1.stream
                        a2.block_size = a1.block_size
                        a2.is_lab = a1.is_lab
                        a2.combined_group = cg2
                        synced_slots += sync_allocation_faculty_to_timetables(a2)
                    else:
                        db.session.add(CourseAllocation(
                            class_id=a1.class_id, course_id=a1.course_id,
                            subject_label=a1.subject_label, stream=a1.stream,
                            lead_faculty_id=int(raw_fid2), assist_faculty_initials=None,
                            times_per_cycle=t2, block_size=a1.block_size,
                            is_lab=a1.is_lab, combined_group=cg2,
                        ))
                elif a2:
                    TimetableSlot.query.filter_by(allocation_id=a2.id).update(
                        {"allocation_id": None}, synchronize_session=False
                    )
                    db.session.delete(a2)

            db.session.commit()
            if synced_slots:
                flash(
                    f"Updated staff allotment for {a1.subject_label} and synced {synced_slots} timetable slot(s).",
                    "success",
                )
            else:
                flash(f"Updated staff allotment for {a1.subject_label}.", "success")
            return redirect(url_for("classes_setup", class_id=cid))

        elif action == "delete_allocation":
            cid = None
            for key in ("allocation_id", "alloc_id_1", "alloc_id_2"):
                raw_id = (request.form.get(key) or "").strip()
                if raw_id:
                    alloc = CourseAllocation.query.get(int(raw_id))
                    if alloc:
                        cid = alloc.class_id
                        TimetableSlot.query.filter_by(allocation_id=alloc.id).update(
                            {"allocation_id": None}, synchronize_session=False
                        )
                        db.session.delete(alloc)
            db.session.commit()
            flash("Subject allotment removed.", "info")
            return redirect(url_for("classes_setup", class_id=cid))

    all_classes = AcademicClass.query.order_by(
        AcademicClass.program_type.desc(), AcademicClass.year_of_study, AcademicClass.section
    ).all()
    selected_id = request.args.get("class_id", type=int) or (all_classes[0].id if all_classes else None)
    selected_class = AcademicClass.query.get(selected_id) if selected_id else None

    fixed_grid = {}
    external_checklist = []
    syllabus_dept_courses = []
    subject_allotments = []
    total_fixed = total_dept = 0

    faculty_load = defaultdict(int)
    for a in CourseAllocation.query.all():
        if a.lead_faculty:
            faculty_load[a.lead_faculty.initials] += a.times_per_cycle * a.block_size
        if a.assist_faculty_initials:
            for ini in [x.strip().upper() for x in a.assist_faculty_initials.split(",") if x.strip()]:
                if not a.lead_faculty or ini != a.lead_faculty.initials:
                    faculty_load[ini] += a.times_per_cycle
    for fs in FixedSlot.query.all():
        for ini in fs.staff_initials_list():
            faculty_load[ini] += 1
    for duty in FacultyExternalDuty.query.all():
        if duty.faculty:
            faculty_load[duty.faculty.initials] += 1

    if selected_class:
        for fs in selected_class.fixed_slots:
            fixed_grid[(fs.day_order, fs.hour_slot)] = fs
        total_fixed = len(selected_class.fixed_slots)
        total_dept = sum(a.times_per_cycle * a.block_size for a in selected_class.allocations)

        sem_courses = Course.query.filter_by(
            syllabus_version_id=selected_class.syllabus_version_id,
            semester=selected_class.semester_number,
        ).all()
        placed_counts = defaultdict(int)
        for fs in fixed_grid.values():
            placed_counts[fs.subject_label.lower()] += 1

        for c in sem_courses:
            if (c.is_external or c.course_type in {"EG", "OE"}) and c.hours_per_week > 0:
                external_checklist.append({
                    "acronym": c.acronym,
                    "title": c.title,
                    "required": c.hours_per_week,
                    "placed": placed_counts.get(c.acronym.lower(), 0),
                    "needs_dept_faculty": c.course_type in {"EG", "OE"},
                })
            elif not c.is_external and c.hours_per_week > 0:
                syllabus_dept_courses.append(c)

        theory_grouped = {}
        for a in sorted(selected_class.allocations, key=lambda r: (r.subject_label.lower(), r.id)):
            if a.is_lab or a.block_size > 1:
                raw_assists = [x.strip().upper() for x in (a.assist_faculty_initials or "").split(",")]
                assist_slots = [raw_assists[j] if j < len(raw_assists) else "" for j in range(max(1, a.block_size))]
                subject_allotments.append({
                    "a1": a,
                    "a2": None,
                    "subject_label": a.subject_label,
                    "stream": a.stream,
                    "block_size": a.block_size,
                    "is_lab": True,
                    "assist_slots": assist_slots,
                    "combined_group": (a.combined_group or "").split("#")[0],
                    "total_hours": a.times_per_cycle * a.block_size,
                })
            else:
                base_cg = (a.combined_group or "").split("#")[0]
                key = (a.subject_label.strip().lower(), base_cg)
                theory_grouped.setdefault(key, []).append(a)

        for rows in theory_grouped.values():
            for i in range(0, len(rows), 2):
                pair = rows[i:i + 2]
                a1 = pair[0]
                a2 = pair[1] if len(pair) > 1 else None
                subject_allotments.append({
                    "a1": a1,
                    "a2": a2,
                    "subject_label": a1.subject_label,
                    "stream": a1.stream,
                    "block_size": 1,
                    "is_lab": False,
                    "assist_slots": [],
                    "combined_group": (a1.combined_group or "").split("#")[0],
                    "total_hours": a1.times_per_cycle + (a2.times_per_cycle if a2 else 0),
                })

        subject_allotments.sort(key=lambda x: (x["is_lab"], x["subject_label"].lower(), x["a1"].id))

    return render_template(
        "classes.html",
        classes=all_classes,
        selected_class=selected_class,
        fixed_grid=fixed_grid,
        external_checklist=external_checklist,
        syllabus_dept_courses=syllabus_dept_courses,
        total_fixed=total_fixed,
        total_dept=total_dept,
        detected_import=detected_import,
        subject_allotments=subject_allotments,
        faculty_load=faculty_load,
        syllabi=SyllabusVersion.query.order_by(SyllabusVersion.revision_year.desc()).all(),
        faculty_list=Faculty.query.filter_by(is_active=True).order_by(Faculty.initials).all(),
    )
# -------------------- AI TIMETABLE GENERATOR & INTERACTIVE VIEWER --------------------

@app.route("/timetable", methods=["GET", "POST"])
@login_required
def timetable():
    if request.method == "POST":
        action = request.form.get("action")
        if action == "generate":
            run_name = request.form.get("run_name", "").strip() or None
            time_limit = float(request.form.get("time_limit", 15))
            res = generate_timetable(
                academic_year="2026-27",
                semester_type="EVEN",
                time_limit_sec=time_limit,
                save_run=True,
                run_name=run_name,
            )
            if res["ok"]:
                flash(
                    f"Generated clash-free timetable ({res['status']}) in {res['solve_time_sec']}s. "
                    f"Max parallel labs used: {res['stats']['max_parallel_labs_used']}.",
                    "success",
                )
                return redirect(url_for("timetable", run_id=res["run_id"]))
            flash(res["error"], "danger")
            return redirect(url_for("timetable"))

        elif action == "publish":
            rid = int(request.form.get("run_id"))
            TimetableRun.query.update({TimetableRun.is_published: False})
            run = TimetableRun.query.get_or_404(rid)
            run.is_published = True
            db.session.commit()
            flash(f"Published '{run.name}' as the official department schedule.", "success")
            return redirect(url_for("timetable", run_id=rid))

    runs = TimetableRun.query.order_by(TimetableRun.created_at.desc()).all()
    run_id = request.args.get("run_id", type=int) or (runs[0].id if runs else None)
    current_run = TimetableRun.query.get(run_id) if run_id else None

    all_classes = AcademicClass.query.order_by(
        AcademicClass.program_type.desc(), AcademicClass.year_of_study, AcademicClass.section
    ).all()
    all_faculty = Faculty.query.filter_by(is_active=True).order_by(Faculty.id).all()

    view_mode = request.args.get("mode", "class")  # class | faculty | audit
    selected_class_id = request.args.get("class_id", type=int) or (all_classes[0].id if all_classes else None)
    selected_fac = request.args.get("fac") or (all_faculty[0].initials if all_faculty else "VF")

    class_grid = {}
    faculty_grid = {}
    clashes = []
    clash_cells = set()
    audit = None

    if current_run:
        clashes, bookings, clash_cells = _detect_run_clashes(current_run)
        audit = analyze_run_workload(current_run.id)

        for s in current_run.slots:
            if s.class_id == selected_class_id:
                has_clash = False
                if s.faculty_initials:
                    for ini in [p.strip() for p in s.faculty_initials.split("+") if p.strip()]:
                        if (ini, s.day_order, s.hour_slot) in clash_cells:
                            has_clash = True
                class_grid[(s.day_order, s.hour_slot)] = {"slot": s, "clash": has_clash}

        for (d, h), items in bookings.get(selected_fac, {}).items():
            faculty_grid[(d, h)] = {
                "items": items,
                "clash": (selected_fac, d, h) in clash_cells,
            }

    return render_template(
        "timetable.html",
        runs=runs,
        current_run=current_run,
        view_mode=view_mode,
        classes=all_classes,
        selected_class_id=selected_class_id,
        faculty_list=all_faculty,
        selected_fac=selected_fac,
        class_grid=class_grid,
        faculty_grid=faculty_grid,
        clashes=clashes,
        audit=audit,
    )

@app.route("/substitutions")
@login_required
def substitutions():
    day_labels = ["A", "B", "C", "D", "E", "F"]
    selected_day = request.args.get("day", default=0, type=int)
    selected_hour = request.args.get("hour", default=1, type=int)
    stream_filter = (request.args.get("stream", default="All") or "All").strip()
    absent_id = request.args.get("absent_id", type=int)

    selected_day = selected_day if 0 <= selected_day <= 5 else 0
    selected_hour = selected_hour if 1 <= selected_hour <= 5 else 1

    active_faculty = Faculty.query.filter_by(is_active=True).order_by(Faculty.initials).all()
    fac_by_id = {f.id: f for f in active_faculty}
    class_by_id = {c.id: c.display_name for c in AcademicClass.query.all()}

    latest_run = TimetableRun.query.order_by(TimetableRun.id.desc()).first()

    busy_map = defaultdict(list)       # (day, hour, INI) -> [duty descriptions]
    day_hours_map = defaultdict(set)   # (day, INI) -> {1, 2, ...}
    cycle_slots_map = defaultdict(set) # INI -> {(day, hour), ...}

    def _split_initials(raw):
        if not raw:
            return []
        return [tok.strip().upper() for tok in re.split(r"[+,/\s]+", raw) if tok.strip()]

    # 1. Generated timetable slots (handles both theory "ASR" and lab "FM+VF")
    if latest_run:
        run_slots = TimetableSlot.query.filter_by(run_id=latest_run.id).all()
        for slot in run_slots:
            cls_name = class_by_id.get(slot.class_id, f"Class #{slot.class_id}")
            desc = f"{cls_name} — {slot.subject_label}" + (" (Lab)" if slot.is_lab else "")
            for ini in _split_initials(slot.faculty_initials):
                key = (slot.day_order, slot.hour_slot, ini)
                if desc not in busy_map[key]:
                    busy_map[key].append(desc)
                day_hours_map[(slot.day_order, ini)].add(slot.hour_slot)
                cycle_slots_map[ini].add((slot.day_order, slot.hour_slot))

    # 2. Pre-locked fixed slots assigned to department staff (GE/OE + Fixed Lab Lead & Assist)
    for fs in FixedSlot.query.all():
        staff_list = fs.staff_initials_list()
        if not staff_list:
            continue
        cls_name = class_by_id.get(fs.class_id, f"Class #{fs.class_id}")
        tag = "Fixed Lab" if fs.is_lab_slot else "Fixed"
        for ini in staff_list:
            key = (fs.day_order, fs.hour_slot, ini)
            if not any(cls_name in item for item in busy_map[key]):
                busy_map[key].append(f"{cls_name} — {fs.subject_label} ({tag})")
            day_hours_map[(fs.day_order, ini)].add(fs.hour_slot)
            cycle_slots_map[ini].add((fs.day_order, fs.hour_slot))

    # 3. Cross-department external duties (e.g., BCA Theory / BCA Lab)
    ext_query = FacultyExternalDuty.query
    run_ay = getattr(latest_run, "academic_year", None)
    run_sem = getattr(latest_run, "semester_type", None)
    if run_ay and run_sem:
        ext_query = ext_query.filter_by(academic_year=run_ay, semester_type=run_sem)

    for duty in ext_query.all():
        fac = fac_by_id.get(duty.faculty_id)
        if not fac:
            continue
        ini = fac.initials.upper()
        desc = f"External Duty — {duty.label}"
        key = (duty.day_order, duty.hour_slot, ini)
        if desc not in busy_map[key]:
            busy_map[key].append(desc)
        day_hours_map[(duty.day_order, ini)].add(duty.hour_slot)
        cycle_slots_map[ini].add((duty.day_order, duty.hour_slot))

    def _build_slot_availability(day_idx, hr, preferred_stream="All", exclude_ini=None):
        free_list = []
        busy_list = []

        for f in active_faculty:
            ini = f.initials.upper()
            if exclude_ini and ini == exclude_ini:
                continue

            duties = busy_map.get((day_idx, hr, ini), [])
            today_set = day_hours_map.get((day_idx, ini), set())
            total_load = len(cycle_slots_map.get(ini, set()))

            if duties:
                busy_list.append({
                    "faculty": f,
                    "duties": duties,
                    "today_hours": len(today_set),
                    "total_load": total_load,
                })
            else:
                # Filter by stream if requested (Hybrid matches both Commerce & Computer)
                if preferred_stream != "All":
                    if f.stream.lower() not in {preferred_stream.lower(), "hybrid"}:
                        continue

                # Check if taking this hour creates 3 consecutive teaching hours
                prev_busy = (hr - 1) in today_set
                next_busy = (hr + 1) in today_set
                prev2_busy = (hr - 2) in today_set
                next2_busy = (hr + 2) in today_set
                would_make_3_streak = (
                    (prev_busy and next_busy)
                    or (prev_busy and prev2_busy)
                    or (next_busy and next2_busy)
                )
                same_stream = (
                    preferred_stream != "All"
                    and f.stream.lower() == preferred_stream.lower()
                )

                free_list.append({
                    "faculty": f,
                    "today_hours": len(today_set),
                    "total_load": total_load,
                    "would_make_3_streak": would_make_3_streak,
                    "same_stream": same_stream,
                    "today_schedule": sorted(today_set),
                })

        # Rank best substitutes first: exact stream -> no 3-streak -> fewest today -> fewest cycle
        free_list.sort(key=lambda r: (
            0 if r["same_stream"] else 1,
            1 if r["would_make_3_streak"] else 0,
            r["today_hours"],
            r["total_load"],
            r["faculty"].initials,
        ))
        busy_list.sort(key=lambda r: r["faculty"].initials)
        return free_list, busy_list

    # Single-hour lookup
    free_staff, busy_staff = _build_slot_availability(
        selected_day, selected_hour, preferred_stream=stream_filter
    )

    # Full-day leave coverage plan + multi-hour AI Best-Fit optimizer
    absent_faculty = fac_by_id.get(absent_id) if absent_id else None
    leave_plan = []
    if absent_faculty:
        absent_ini = absent_faculty.initials.upper()
        target_stream = (
            stream_filter if stream_filter != "All" else (absent_faculty.stream or "Commerce")
        )

        # Track simulated load across the day so AI spreads substitutions fairly
        sim_day_hours = {
            f.initials.upper(): set(day_hours_map.get((selected_day, f.initials.upper()), set()))
            for f in active_faculty
        }
        sim_cycle_load = {
            f.initials.upper(): len(cycle_slots_map.get(f.initials.upper(), set()))
            for f in active_faculty
        }
        sim_sub_count = defaultdict(int)

        def _makes_3_streak(hours_set, hr):
            return (
                ((hr - 1) in hours_set and (hr + 1) in hours_set)
                or ((hr - 1) in hours_set and (hr - 2) in hours_set)
                or ((hr + 1) in hours_set and (hr + 2) in hours_set)
            )

        for hr in range(1, 6):
            duties = busy_map.get((selected_day, hr, absent_ini), [])
            if not duties:
                continue

            candidates, _ = _build_slot_availability(
                selected_day, hr,
                preferred_stream=stream_filter,
                exclude_ini=absent_ini,
            )

            ai_pick_value = ""
            ai_reason = "No free staff available under current filter"

            if candidates:
                is_lab_duty = any("(Lab)" in d or "LAB" in d.upper() for d in duties)
                preferred_for_hr = (
                    "Computer" if (is_lab_duty and stream_filter == "All") else target_stream
                )

                def _ai_score(cand):
                    f = cand["faculty"]
                    ini = f.initials.upper()
                    hrs_today = sim_day_hours[ini]
                    streak = _makes_3_streak(hrs_today, hr)
                    over_cap = sim_cycle_load[ini] >= f.max_hours
                    stream_rank = (
                        0 if f.stream.lower() == preferred_for_hr.lower()
                        else (1 if f.stream.lower() == "hybrid" else 2)
                    )
                    hod_tiebreak = 1 if f.designation.lower() == "hod" else 0
                    return (
                        sim_sub_count[ini],        # 1. Spread subs across different staff
                        1 if streak else 0,        # 2. Avoid 3 consecutive teaching hours
                        stream_rank,               # 3. Exact stream -> Hybrid -> Other
                        1 if over_cap else 0,      # 4. Prefer staff under max_hours cap
                        len(hrs_today),            # 5. Fewest hours today
                        sim_cycle_load[ini],       # 6. Lightest overall cycle load
                        hod_tiebreak,              # 7. Spare HoD on exact ties
                        ini,
                    )

                best = min(candidates, key=_ai_score)
                bf = best["faculty"]
                b_ini = bf.initials.upper()
                had_streak = _makes_3_streak(sim_day_hours[b_ini], hr)
                before_today = len(sim_day_hours[b_ini])

                # Build concise explanation shown when AI button is clicked
                reasons = []
                if bf.stream.lower() == preferred_for_hr.lower():
                    reasons.append(f"{bf.stream} match")
                elif bf.stream.lower() == "hybrid":
                    reasons.append("Hybrid fit")
                else:
                    reasons.append(f"{bf.stream} fallback")
                reasons.append(f"{before_today}/5 hrs today")
                reasons.append("No 3-hr streak" if not had_streak else "3-hr streak unavoidable")
                if sim_cycle_load[b_ini] < bf.max_hours:
                    reasons.append(f"Cycle {sim_cycle_load[b_ini]}/{bf.max_hours}")

                ai_pick_value = f"{bf.initials} — {bf.name}"
                ai_reason = " · ".join(reasons)

                # Commit simulated pick so the next affected hour balances around it
                sim_day_hours[b_ini].add(hr)
                sim_cycle_load[b_ini] += 1
                sim_sub_count[b_ini] += 1

            leave_plan.append({
                "hour": hr,
                "duties": duties,
                "candidates": candidates,
                "ai_pick_value": ai_pick_value,
                "ai_reason": ai_reason,
            })

    portal_substitutions = (
        FacultyRequest.query.filter(
            FacultyRequest.status == "approved",
            FacultyRequest.request_type.in_(["mutual_exchange", "substitution"]),
        )
        .order_by(FacultyRequest.request_date.desc(), FacultyRequest.reviewed_at.desc())
        .all()
    )

    return render_template(
        "substitutions.html",
        latest_run=latest_run,
        day_labels=day_labels,
        selected_day=selected_day,
        selected_hour=selected_hour,
        stream_filter=stream_filter,
        faculty_list=active_faculty,
        absent_faculty=absent_faculty,
        free_staff=free_staff,
        busy_staff=busy_staff,
        leave_plan=leave_plan,
        portal_substitutions=portal_substitutions,
    )


@app.route("/api/timetable/<int:run_id>/swap", methods=["POST"])
@login_required
def api_swap_slots(run_id):
    """Tap-to-swap endpoint for manual HOD adjustments; protects locked external slots."""
    data = request.get_json(force=True)
    class_id = int(data["class_id"])
    d1, h1 = int(data["d1"]), int(data["h1"])
    d2, h2 = int(data["d2"]), int(data["h2"])

    if (d1, h1) == (d2, h2):
        return jsonify({"ok": True, "clashes": 0})

    s1 = TimetableSlot.query.filter_by(run_id=run_id, class_id=class_id, day_order=d1, hour_slot=h1).first()
    s2 = TimetableSlot.query.filter_by(run_id=run_id, class_id=class_id, day_order=d2, hour_slot=h2).first()

    if (s1 and s1.is_fixed) or (s2 and s2.is_fixed):
        return jsonify({
            "ok": False,
            "error": "Locked external department periods (Tamil, English, Maths, etc.) cannot be moved here. Edit them in Classes & Pre-Lock Setup."
        }), 400

    if s1:
        s1.day_order, s1.hour_slot = d2, h2
    if s2:
        s2.day_order, s2.hour_slot = d1, h1

    db.session.commit()
    run = TimetableRun.query.get_or_404(run_id)
    clashes, _, _ = _detect_run_clashes(run)
    return jsonify({"ok": True, "clashes": len(clashes)})


# -------------------- EXPORTS (PDF & EXCEL) --------------------

@app.route("/export/pdf/<int:run_id>")
@login_required
def export_pdf(run_id):
    run = TimetableRun.query.get_or_404(run_id)
    pdf_buf = export_run_pdf(run_id)
    fname = f"SJC_CCA_Timetable_{run.academic_year}_{run.semester_type}.pdf"
    return send_file(pdf_buf, as_attachment=True, download_name=fname, mimetype="application/pdf")


@app.route("/export/excel/<int:run_id>")
@login_required
def export_excel(run_id):
    run = TimetableRun.query.get_or_404(run_id)
    xls_buf = export_run_excel(run_id)
    fname = f"SJC_CCA_Timetable_{run.academic_year}_{run.semester_type}.xlsx"
    return send_file(
        xls_buf,
        as_attachment=True,
        download_name=fname,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


# -------------------- WORKLOAD & SECTION-EXPANSION PREDICTOR --------------------

@app.route("/predictor", methods=["GET", "POST"])
@login_required
def predictor():
    ug_syllabi = SyllabusVersion.query.filter_by(program_type="UG").order_by(SyllabusVersion.revision_year.desc()).all()
    pg_syllabi = SyllabusVersion.query.filter_by(program_type="PG").order_by(SyllabusVersion.revision_year.desc()).all()

    default_ug_latest = ug_syllabi[0].id if ug_syllabi else None
    default_ug_2023 = next((s.id for s in ug_syllabi if s.revision_year == 2023), default_ug_latest)
    default_pg_latest = pg_syllabi[0].id if pg_syllabi else None

    params = {
        "semester_type": request.values.get("semester_type", "EVEN"),
        "ug1": int(request.values.get("ug1", 4)),
        "ug2": int(request.values.get("ug2", 3)),
        "ug3": int(request.values.get("ug3", 3)),
        "pg1": int(request.values.get("pg1", 1)),
        "pg2": int(request.values.get("pg2", 1)),
        "syl_ug1": int(request.values.get("syl_ug1", default_ug_latest or 0)) or None,
        "syl_ug2": int(request.values.get("syl_ug2", default_ug_latest or 0)) or None,
        "syl_ug3": int(request.values.get("syl_ug3", default_ug_2023 or 0)) or None,
        "syl_pg1": int(request.values.get("syl_pg1", default_pg_latest or 0)) or None,
        "syl_pg2": int(request.values.get("syl_pg2", default_pg_latest or 0)) or None,
        "hybrid_pct": int(request.values.get("hybrid_pct", 50)),
        "include_bca": request.values.get("include_bca", "1") == "1",
        "new_intake": int(request.values.get("new_intake", 4)),
    }

    result = forecast_staffing(
        semester_type=params["semester_type"],
        ug_sections={1: params["ug1"], 2: params["ug2"], 3: params["ug3"]},
        pg_sections={1: params["pg1"], 2: params["pg2"]},
        ug_syllabus_by_year={1: params["syl_ug1"], 2: params["syl_ug2"], 3: params["syl_ug3"]},
        pg_syllabus_by_year={1: params["syl_pg1"], 2: params["syl_pg2"]},
        hybrid_commerce_ratio=params["hybrid_pct"] / 100.0,
        include_bca_duties=params["include_bca"],
    )

    rollout = forecast_multi_year_rollout(
        start_year=2026,
        current_ug_sections={1: 3, 2: 3, 3: 2},
        new_intake_sections=params["new_intake"],
        pg_sections={1: params["pg1"], 2: params["pg2"]},
        semester_type=params["semester_type"],
        hybrid_commerce_ratio=params["hybrid_pct"] / 100.0,
    )

    return render_template(
        "predictor.html",
        params=params,
        result=result,
        rollout=rollout,
        ug_syllabi=ug_syllabi,
        pg_syllabi=pg_syllabi,
    )


# -------------------- DEPARTMENT SETTINGS --------------------

@app.route("/settings", methods=["GET", "POST"])
@login_required
def settings():
    s = DepartmentSetting.query.first()

    if request.method == "POST":
        action = request.form.get("action", "save_settings")

        if action == "update_password":
            current_pwd = request.form.get("current_password", "")
            new_pwd = request.form.get("new_password", "").strip()
            confirm_pwd = request.form.get("confirm_password", "").strip()

            user = AdminUser.query.get(session.get("user_id"))
            if not user:
                user = AdminUser.query.filter_by(username=session.get("username", "admin")).first()

            if not user:
                flash("Could not locate your admin account. Please sign in again.", "danger")
                return redirect(url_for("settings"))

            if not check_password_hash(user.password_hash, current_pwd):
                flash("Current password is incorrect.", "danger")
                return redirect(url_for("settings"))

            if len(new_pwd) < 6:
                flash("New password must be at least 6 characters long.", "warning")
                return redirect(url_for("settings"))

            if new_pwd != confirm_pwd:
                flash("New password and confirmation do not match.", "warning")
                return redirect(url_for("settings"))

            if new_pwd == current_pwd:
                flash("New password must be different from your current password.", "warning")
                return redirect(url_for("settings"))

            user.password_hash = generate_password_hash(new_pwd)
            db.session.commit()
            flash("Password updated successfully.", "success")
            return redirect(url_for("settings"))

        # Default action: save department settings
        s.college_name = request.form.get("college_name", s.college_name).strip()
        s.department_name = request.form.get("department_name", s.department_name).strip()
        s.shift_label = request.form.get("shift_label", s.shift_label).strip()
        s.computer_lab_rooms = int(request.form.get("computer_lab_rooms", s.computer_lab_rooms))
        s.hod_max_hours = int(request.form.get("hod_max_hours", s.hod_max_hours))
        s.assoc_prof_max_hours = int(request.form.get("assoc_prof_max_hours", s.assoc_prof_max_hours))
        s.asst_prof_max_hours = int(request.form.get("asst_prof_max_hours", s.asst_prof_max_hours))
        s.new_hire_norm_hours = int(request.form.get("new_hire_norm_hours", s.new_hire_norm_hours))

        # Sync all existing Assistant Professors with the updated default cap
        Faculty.query.filter_by(designation="Assistant Professor").update(
            {"max_hours": s.asst_prof_max_hours}
        )
        db.session.commit()
        flash("Department settings saved.", "success")
        return redirect(url_for("settings"))

    return render_template("settings.html", settings=s)

@app.route("/faculty/register", methods=["GET", "POST"])
def faculty_register():
    if request.method == "POST":
        full_name = (request.form.get("full_name") or "").strip()
        faculty_id = (request.form.get("faculty_id") or "").strip().upper()
        initials = (request.form.get("initials") or "").strip().upper()
        designation = (request.form.get("designation") or "Assistant Professor").strip()
        email = (request.form.get("email") or "").strip().lower()
        password = (request.form.get("password") or "").strip()
        confirm_password = (request.form.get("confirm_password") or "").strip()

        if not full_name or not faculty_id or not initials or not email:
            flash("Please fill in all required faculty details.", "warning")
            return redirect(url_for("faculty_register"))

        if len(password) < 6:
            flash("Password must be at least 6 characters long.", "warning")
            return redirect(url_for("faculty_register"))

        if password != confirm_password:
            flash("Passwords do not match.", "warning")
            return redirect(url_for("faculty_register"))

        if hasattr(Faculty, "faculty_id"):
            dup_id = Faculty.query.filter(db.func.upper(Faculty.faculty_id) == faculty_id).first()
            if dup_id and dup_id.initials.upper() != initials:
                flash(f"Faculty ID '{faculty_id}' is already registered.", "warning")
                return redirect(url_for("faculty_register"))

        existing = Faculty.query.filter(db.func.upper(Faculty.initials) == initials).first()
        s = DepartmentSetting.query.first()
        default_cap = (
            s.assoc_prof_max_hours if s and designation == "Associate Professor"
            else (s.asst_prof_max_hours if s else 18)
        )

        if existing:
            if hasattr(existing, "password_hash") and existing.password_hash:
                status = getattr(existing, "approval_status", "approved")
                if status == "pending":
                    flash(f"Registration for '{initials}' is already submitted and awaiting HOD approval.", "warning")
                elif status == "rejected":
                    flash(f"Registration for '{initials}' was rejected. Please contact the HOD.", "danger")
                else:
                    flash(f"Faculty '{initials}' is already registered. Please sign in.", "warning")
                return redirect(url_for("login", role="faculty"))

            if hasattr(existing, "faculty_id"):
                existing.faculty_id = faculty_id
            if hasattr(existing, "email"):
                existing.email = email
            if hasattr(existing, "password_hash"):
                existing.password_hash = generate_password_hash(password)
            if hasattr(existing, "approval_status"):
                existing.approval_status = "pending"

            db.session.commit()
            flash(f"Registration submitted for {existing.name} ({initials}). Awaiting HOD approval before sign in.", "info")
            return redirect(url_for("login", role="faculty"))

        new_fac = Faculty(
            name=full_name,
            initials=initials,
            designation=designation,
            max_hours=default_cap,
        )
        if hasattr(new_fac, "faculty_id"):
            new_fac.faculty_id = faculty_id
        if hasattr(new_fac, "email"):
            new_fac.email = email
        if hasattr(new_fac, "password_hash"):
            new_fac.password_hash = generate_password_hash(password)
        if hasattr(new_fac, "approval_status"):
            new_fac.approval_status = "pending"

        db.session.add(new_fac)
        db.session.commit()
        flash(f"Registration submitted for {full_name} ({initials}). Awaiting HOD approval before sign in.", "info")
        return redirect(url_for("login", role="faculty"))

    return render_template("faculty_register.html")

def ensure_faculty_columns():
    insp = inspect(db.engine)
    if not insp.has_table("faculty"):
        return
    existing_cols = {c["name"] for c in insp.get_columns("faculty")}
    needed = {
        "faculty_id": "VARCHAR(20)",
        "email": "VARCHAR(120)",
        "password_hash": "VARCHAR(255)",
        "approval_status": "VARCHAR(20) NOT NULL DEFAULT 'approved'",
    }
    for col_name, col_def in needed.items():
        if col_name not in existing_cols:
            db.session.execute(text(f"ALTER TABLE faculty ADD COLUMN {col_name} {col_def}"))
    db.session.commit()

@app.route("/hod/requests/<int:req_id>/approve", methods=["POST"])
def hod_approve_request(req_id):
    if session.get("role") != "hod" and not session.get("admin_username"):
        flash("HOD authorization required.", "danger")
        return redirect(url_for("login", role="hod"))

    req = FacultyRequest.query.get_or_404(req_id)
    req.status = "approved"
    req.hod_remarks = (request.form.get("hod_remarks") or "").strip() or "Approved by HOD"
    req.reviewed_at = datetime.utcnow()
    db.session.commit()
    flash(f"Approved {req.request_type.replace('_', ' ').title()} request from {req.requester.name}.", "success")
    return redirect(request.referrer or url_for("dashboard"))


@app.route("/hod/requests/<int:req_id>/reject", methods=["POST"])
def hod_reject_request(req_id):
    if session.get("role") != "hod" and not session.get("admin_username"):
        flash("HOD authorization required.", "danger")
        return redirect(url_for("login", role="hod"))

    req = FacultyRequest.query.get_or_404(req_id)
    req.status = "rejected"
    req.hod_remarks = (request.form.get("hod_remarks") or "").strip() or "Rejected by HOD"
    req.reviewed_at = datetime.utcnow()
    db.session.commit()
    flash(f"Rejected {req.request_type.replace('_', ' ').title()} request from {req.requester.name}.", "warning")
    return redirect(request.referrer or url_for("dashboard"))

def parse_hour_int(slot_val):
    """Convert 'Hour 3', '3', or 3 into integer 1..5."""
    if slot_val is None:
        return None
    digits = "".join(ch for ch in str(slot_val) if ch.isdigit())
    if not digits:
        return None
    val = int(digits)
    return val if val in HOURS else None


def build_faculty_schedule_overrides(fac):
    """Return approved exchange, substitution, and permission badges per (Day Order, Hour)."""
    overrides = {d: {h: [] for h in HOURS} for d in DAY_ORDERS}

    approved_reqs = (
        FacultyRequest.query.filter(
            FacultyRequest.status == "approved",
            db.or_(
                FacultyRequest.faculty_id == fac.id,
                FacultyRequest.target_faculty_id == fac.id,
            ),
        )
        .order_by(FacultyRequest.request_date.desc(), FacultyRequest.id.desc())
        .all()
    )

    for r in approved_reqs:
        d1 = (r.day_order or "").strip().upper()
        h1 = parse_hour_int(r.hour_slot)
        d2 = (r.swap_day_order or "").strip().upper()
        h2 = parse_hour_int(r.swap_hour_slot)

        req_tag = r.requester.initials if r.requester else "Faculty"
        tgt_tag = r.target_faculty.initials if r.target_faculty else "HOD Assigned"
        cls_txt = f" · {r.class_section}" if r.class_section else ""

        if r.request_type == "mutual_exchange":
            if r.faculty_id == fac.id:
                if d1 in overrides and h1 in overrides[d1]:
                    overrides[d1][h1].append({
                        "kind": "exchange_out",
                        "badge": f"Swapped Out → {tgt_tag}",
                        "detail": f"Taken by {tgt_tag} ({r.request_date})",
                        "card_cls": "bg-warning-subtle border-warning",
                        "badge_cls": "bg-warning text-dark",
                    })
                if d2 in overrides and h2 in overrides[d2]:
                    overrides[d2][h2].append({
                        "kind": "exchange_in",
                        "badge": f"Swapped In ← {tgt_tag}",
                        "detail": f"Swapped with {tgt_tag}{cls_txt} ({r.request_date})",
                        "card_cls": "bg-info-subtle border-info",
                        "badge_cls": "bg-info text-dark",
                    })
            elif r.target_faculty_id == fac.id:
                if d2 in overrides and h2 in overrides[d2]:
                    overrides[d2][h2].append({
                        "kind": "exchange_out",
                        "badge": f"Swapped Out → {req_tag}",
                        "detail": f"Taken by {req_tag} ({r.request_date})",
                        "card_cls": "bg-warning-subtle border-warning",
                        "badge_cls": "bg-warning text-dark",
                    })
                if d1 in overrides and h1 in overrides[d1]:
                    overrides[d1][h1].append({
                        "kind": "exchange_in",
                        "badge": f"Swapped In ← {req_tag}",
                        "detail": f"Swapped with {req_tag}{cls_txt} ({r.request_date})",
                        "card_cls": "bg-info-subtle border-info",
                        "badge_cls": "bg-info text-dark",
                    })

        elif r.request_type == "substitution":
            if d1 in overrides and h1 in overrides[d1]:
                if r.faculty_id == fac.id:
                    overrides[d1][h1].append({
                        "kind": "sub_out",
                        "badge": f"Covered by {tgt_tag}",
                        "detail": f"Substitute: {tgt_tag} ({r.request_date})",
                        "card_cls": "bg-secondary-subtle border-secondary",
                        "badge_cls": "bg-secondary text-white",
                    })
                elif r.target_faculty_id == fac.id:
                    overrides[d1][h1].append({
                        "kind": "sub_in",
                        "badge": f"Sub Duty for {req_tag}",
                        "detail": f"Cover {req_tag}{cls_txt} ({r.request_date})",
                        "card_cls": "bg-success-subtle border-success",
                        "badge_cls": "bg-success text-white",
                    })

        elif r.request_type == "leave_permission" and r.faculty_id == fac.id:
            if d1 in overrides:
                if r.leave_scope == "Single Hour Permission" and h1 in overrides[d1]:
                    overrides[d1][h1].append({
                        "kind": "leave",
                        "badge": "Permission Approved",
                        "detail": f"Single-Hour Permission ({r.request_date})",
                        "card_cls": "bg-danger-subtle border-danger",
                        "badge_cls": "bg-danger text-white",
                    })
                elif r.leave_scope != "Single Hour Permission":
                    for h in HOURS:
                        overrides[d1][h].append({
                            "kind": "leave",
                            "badge": r.leave_scope or "Leave Approved",
                            "detail": f"{r.leave_scope} ({r.request_date})",
                            "card_cls": "bg-danger-subtle border-danger",
                            "badge_cls": "bg-danger text-white",
                        })

    return overrides

def _replace_initials_token(raw_val, old_init, new_init):
    """Replace exact faculty initials inside single or co-taught strings like 'FM+VF'."""
    if not raw_val or not old_init or old_init == new_init:
        return raw_val, False
    parts = re.split(r"(\s*[+/,]\s*)", raw_val)
    changed = False
    rebuilt = []
    for part in parts:
        if part.strip() == old_init:
            rebuilt.append(new_init)
            changed = True
        else:
            rebuilt.append(part)
    return "".join(rebuilt), changed


def sync_faculty_initials_everywhere(old_initials, new_initials):
    """Cascade updated faculty initials to all timetable slots, pre-locks, and cached fields."""
    old_init = (old_initials or "").strip()
    new_init = (new_initials or "").strip()
    if not old_init or not new_init or old_init == new_init:
        return 0

    synced = 0

    # 1. Sync TimetableSlot rows (published & draft schedules, Faculty Portal grid, exports)
    slots = TimetableSlot.query.filter(
        TimetableSlot.faculty_initials.isnot(None),
        TimetableSlot.faculty_initials.contains(old_init),
    ).all()
    for slot in slots:
        updated, changed = _replace_initials_token(slot.faculty_initials, old_init, new_init)
        if changed:
            slot.faculty_initials = updated
            synced += 1

    # 2. Sync pre-locked FixedSlot templates (Dept GE/OE slots with assigned faculty)
    fixed_model = globals().get("FixedSlot")
    if fixed_model is not None and hasattr(fixed_model, "faculty_initials"):
        fixed_rows = fixed_model.query.filter(
            fixed_model.faculty_initials.isnot(None),
            fixed_model.faculty_initials.contains(old_init),
        ).all()
        for fx in fixed_rows:
            updated, changed = _replace_initials_token(fx.faculty_initials, old_init, new_init)
            if changed:
                fx.faculty_initials = updated
                synced += 1

    # 3. Sync any External/BCA duty table that stores initials as text
    for model_name in ("ExternalDuty", "BCADuty"):
        duty_model = globals().get(model_name)
        if duty_model is not None and hasattr(duty_model, "faculty_initials"):
            duty_rows = duty_model.query.filter(
                duty_model.faculty_initials.isnot(None),
                duty_model.faculty_initials.contains(old_init),
            ).all()
            for row in duty_rows:
                updated, changed = _replace_initials_token(row.faculty_initials, old_init, new_init)
                if changed:
                    row.faculty_initials = updated
                    synced += 1

    return synced


def sync_class_name_everywhere(old_name, new_name):
    """Cascade updated AcademicClass display names to text-based request and schedule fields."""
    old_cls = (old_name or "").strip()
    new_cls = (new_name or "").strip()
    if not old_cls or not new_cls or old_cls == new_cls:
        return 0

    synced = 0

    # 1. Sync FacultyRequest history & active exchanges/substitutions
    #    (TimetableSlot links by class_id FK, so it updates automatically via relationship)
    req_model = globals().get("FacultyRequest")
    if req_model is not None and hasattr(req_model, "class_section"):
        req_rows = req_model.query.filter_by(class_section=old_cls).all()
        for req in req_rows:
            req.class_section = new_cls
            synced += 1

    # 2. Sync any optional model that stores class name as plain text
    for model_name in ("ExternalDuty", "BCADuty", "FixedSlot"):
        mdl = globals().get(model_name)
        if mdl is not None:
            for col in ("class_name", "class_section"):
                if hasattr(mdl, col):
                    rows = mdl.query.filter(getattr(mdl, col) == old_cls).all()
                    for row in rows:
                        setattr(row, col, new_cls)
                        synced += 1

    return synced

def sync_fixed_slots_to_published(academic_class, fac_lookup):
    """Sync a class's FixedSlot edits directly to the currently published TimetableRun."""
    pub_run = TimetableRun.query.filter_by(is_published=True).order_by(TimetableRun.id.desc()).first()
    if not pub_run:
        return 0, 0

    fixed_map = {
        (fs.day_order, fs.hour_slot): fs
        for fs in FixedSlot.query.filter_by(class_id=academic_class.id).all()
    }
    existing_slots = {
        (s.day_order, s.hour_slot): s
        for s in TimetableSlot.query.filter_by(run_id=pub_run.id, class_id=academic_class.id).all()
    }

    synced = 0
    skipped_conflicts = 0

    # Remove published fixed slots that were cleared in Pre-Lock
    for key, slot in list(existing_slots.items()):
        if slot.is_fixed and key not in fixed_map:
            db.session.delete(slot)
            synced += 1

    # Update or insert current fixed slots on the published timetable
    for (d, h), fs in fixed_map.items():
        lead_ini = fac_lookup.get(fs.faculty_id, "") if fs.faculty_id else ""
        assist_ini = (fs.assist_faculty_initials or "").strip().upper()
        if assist_ini == lead_ini:
            assist_ini = ""
        fac_str = "+".join([p for p in (lead_ini, assist_ini) if p]) or None
        is_lab = (
            (fs.stream == "Lab")
            or ("lab" in fs.subject_label.lower())
            or ("practical" in fs.subject_label.lower())
        )

        cur = existing_slots.get((d, h))
        if cur is None:
            db.session.add(TimetableSlot(
                run_id=pub_run.id,
                class_id=academic_class.id,
                day_order=d,
                hour_slot=h,
                subject_label=fs.subject_label,
                faculty_initials=fac_str,
                is_fixed=True,
                is_lab=is_lab,
                allocation_id=None,
            ))
            synced += 1
        elif cur.is_fixed:
            cur.subject_label = fs.subject_label
            cur.faculty_initials = fac_str
            cur.is_lab = is_lab
            synced += 1
        else:
            skipped_conflicts += 1

    return synced, skipped_conflicts


def sync_allocation_faculty_to_timetables(alloc):
    """Sync updated Lead/Assistant staff on a CourseAllocation to all linked TimetableSlots."""
    lead_fac = Faculty.query.get(alloc.lead_faculty_id) if alloc.lead_faculty_id else None
    lead_ini = lead_fac.initials.strip().upper() if lead_fac else ""
    slots = TimetableSlot.query.filter_by(allocation_id=alloc.id).order_by(
        TimetableSlot.run_id, TimetableSlot.day_order, TimetableSlot.hour_slot
    ).all()
    if not slots:
        return 0

    if alloc.is_lab or (alloc.block_size or 1) > 1:
        assist_slots = [x.strip().upper() for x in (alloc.assist_faculty_initials or "").split(",")]
        grouped = defaultdict(list)
        for s in slots:
            grouped[(s.run_id, s.day_order)].append(s)
        for day_slots in grouped.values():
            day_slots.sort(key=lambda x: x.hour_slot)
            for idx, s in enumerate(day_slots):
                assist_ini = assist_slots[idx] if idx < len(assist_slots) else ""
                if assist_ini == lead_ini:
                    assist_ini = ""
                parts = [p for p in (lead_ini, assist_ini) if p]
                s.faculty_initials = "+".join(parts) or None
                s.subject_label = alloc.subject_label
    else:
        for s in slots:
            s.faculty_initials = lead_ini or None
            s.subject_label = alloc.subject_label

    return len(slots)
with app.app_context():
    db.create_all()
    ensure_faculty_columns()
if __name__ == "__main__":
    with app.app_context():
        db.create_all()
        init_defaults()
    app.run(debug=True)