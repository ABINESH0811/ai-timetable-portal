from datetime import datetime
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import generate_password_hash, check_password_hash

db = SQLAlchemy()


class AdminUser(db.Model):
    __tablename__ = "admin_users"
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(64), unique=True, nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)

    def set_password(self, password: str):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password: str) -> bool:
        return check_password_hash(self.password_hash, password)


class DepartmentSetting(db.Model):
    """Stores department-wide scheduling & UGC workload rules."""
    __tablename__ = "department_settings"
    id = db.Column(db.Integer, primary_key=True)
    department_name = db.Column(db.String(120), default="Department of Commerce Computer Applications")
    college_name = db.Column(db.String(150), default="St. Joseph's College (Autonomous), Tiruchirappalli")
    shift_label = db.Column(db.String(32), default="Shift II")
    days_per_cycle = db.Column(db.Integer, default=6)       # Day Orders A-F
    hours_per_day = db.Column(db.Integer, default=5)        # Hours 1-5
    computer_lab_rooms = db.Column(db.Integer, default=2)   # Max parallel computer labs per hour
    hod_max_hours = db.Column(db.Integer, default=14)
    assoc_prof_max_hours = db.Column(db.Integer, default=14)
    asst_prof_max_hours = db.Column(db.Integer, default=18)
    new_hire_norm_hours = db.Column(db.Integer, default=18)


class SyllabusVersion(db.Model):
    """Tracks biennial LOCF syllabus revisions (2023, 2025, 2027...)."""
    __tablename__ = "syllabus_versions"
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), unique=True, nullable=False)  # e.g., "2025 B.Com (CA)"
    program_type = db.Column(db.String(10), nullable=False)        # "UG" or "PG"
    revision_year = db.Column(db.Integer, nullable=False)          # 2023, 2025, 2027
    source_pdf = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    courses = db.relationship("Course", backref="syllabus", cascade="all, delete-orphan")


class Course(db.Model):
    """Subjects parsed from a SyllabusVersion with editable acronyms and streams."""
    __tablename__ = "courses"
    id = db.Column(db.Integer, primary_key=True)
    syllabus_version_id = db.Column(db.Integer, db.ForeignKey("syllabus_versions.id"), nullable=False)
    semester = db.Column(db.Integer, nullable=False)               # 1-6 (UG) or 1-4 (PG)
    course_code = db.Column(db.String(32), nullable=False)         # e.g., 25UCC23CC03
    title = db.Column(db.String(200), nullable=False)
    acronym = db.Column(db.String(32), nullable=False)             # e.g., F.AC, M.AC, LAB-R
    course_type = db.Column(db.String(20), nullable=False)         # CC, CP, AC, AP, AO, ES, OE, GL, GE, VE, AECC, SEC
    hours_per_week = db.Column(db.Integer, nullable=False, default=0)
    credits = db.Column(db.Integer, nullable=False, default=0)
    stream = db.Column(db.String(20), nullable=False, default="Commerce")  # Commerce | Computer | Hybrid | External
    is_external = db.Column(db.Boolean, default=False)             # Locked manually by admin (Tamil, English, Maths, etc.)
    is_lab = db.Column(db.Boolean, default=False)                  # Requires continuous block + 2 staff per hour
    lab_block_size = db.Column(db.Integer, default=1)              # 1 for theory, 2 or 3 for labs
    is_combined = db.Column(db.Boolean, default=False)             # True for shared electives like DSE-3 / DSE-4


class Faculty(db.Model):
    """Department faculty roster with stream and designation-based hour caps."""
    __tablename__ = "faculty"
    id = db.Column(db.Integer, primary_key=True)
    initials = db.Column(db.String(10), unique=True, nullable=False)  # VF, JP, ASR...
    name = db.Column(db.String(120), nullable=False)
    designation = db.Column(db.String(40), nullable=False, default="Assistant Professor")
    # Roles: "HoD", "Professor", "Associate Professor", "Assistant Professor"
    stream = db.Column(db.String(20), nullable=False, default="Commerce")  # Commerce | Computer | Hybrid
    max_hours = db.Column(db.Integer, nullable=False, default=18)
    is_active = db.Column(db.Boolean, default=True)
    faculty_id = db.Column(db.String(20), unique=True, nullable=True)
    email = db.Column(db.String(120), nullable=True)
    password_hash = db.Column(db.String(255), nullable=True)
    approval_status = db.Column(db.String(20), nullable=False, default="approved")  # pending | approved | rejected

    external_duties = db.relationship("FacultyExternalDuty", backref="faculty", cascade="all, delete-orphan")


class FacultyExternalDuty(db.Model):
    """Cross-department commitments (e.g., BCA Theory / BCA Lab) blocked before solving."""
    __tablename__ = "faculty_external_duties"
    id = db.Column(db.Integer, primary_key=True)
    faculty_id = db.Column(db.Integer, db.ForeignKey("faculty.id"), nullable=False)
    academic_year = db.Column(db.String(16), nullable=False)       # e.g., "2026-27"
    semester_type = db.Column(db.String(8), nullable=False)        # "ODD" or "EVEN"
    day_order = db.Column(db.Integer, nullable=False)              # 0=A ... 5=F
    hour_slot = db.Column(db.Integer, nullable=False)              # 1..5
    label = db.Column(db.String(100), nullable=False)              # e.g., "BCA Theory (BCA A)"


class AcademicClass(db.Model):
    """Active class cohort bound to a specific SyllabusVersion (e.g., I B.Com CA C -> 2025)."""
    __tablename__ = "academic_classes"
    id = db.Column(db.Integer, primary_key=True)
    academic_year = db.Column(db.String(16), nullable=False)       # e.g., "2026-27"
    semester_type = db.Column(db.String(8), nullable=False)        # "ODD" or "EVEN"
    program_type = db.Column(db.String(10), nullable=False)        # "UG" or "PG"
    year_of_study = db.Column(db.Integer, nullable=False)          # 1, 2, 3
    semester_number = db.Column(db.Integer, nullable=False)        # 1..6 (UG) or 1..4 (PG)
    section = db.Column(db.String(10), nullable=False, default="A")
    display_name = db.Column(db.String(64), nullable=False)        # e.g., "I B.Com CA A"
    syllabus_version_id = db.Column(db.Integer, db.ForeignKey("syllabus_versions.id"), nullable=False)

    syllabus = db.relationship("SyllabusVersion")
    fixed_slots = db.relationship("FixedSlot", backref="academic_class", cascade="all, delete-orphan")
    allocations = db.relationship("CourseAllocation", backref="academic_class", cascade="all, delete-orphan")


class FixedSlot(db.Model):
    """Pre-locked fixed periods: external (Tamil/English/Maths), dept-staffed (GE/OE), or shared Labs."""
    __tablename__ = "fixed_slots"
    id = db.Column(db.Integer, primary_key=True)
    class_id = db.Column(db.Integer, db.ForeignKey("academic_classes.id"), nullable=False)
    day_order = db.Column(db.Integer, nullable=False)              # 0=A ... 5=F
    hour_slot = db.Column(db.Integer, nullable=False)              # 1..5
    subject_label = db.Column(db.String(64), nullable=False)       # Tamil, Allied Maths, GE-TQM, LAB-C...
    course_id = db.Column(db.Integer, db.ForeignKey("courses.id"), nullable=True)
    faculty_id = db.Column(db.Integer, db.ForeignKey("faculty.id"), nullable=True)  # Lead for GE / OE / Lab
    assist_faculty_initials = db.Column(db.String(64), nullable=True)               # Per-hour Lab Assistant (e.g. "VF")
    stream = db.Column(db.String(20), nullable=False, default="External")  # External | Commerce | Computer | Hybrid | Lab

    faculty = db.relationship("Faculty")

    __table_args__ = (
        db.UniqueConstraint("class_id", "day_order", "hour_slot", name="uq_fixed_class_slot"),
    )

    @property
    def is_lab_slot(self) -> bool:
        lbl = (self.subject_label or "").lower()
        return (self.stream or "").lower() == "lab" or "lab" in lbl or "practical" in lbl

    def staff_initials_list(self) -> list[str]:
        """Returns [LEAD] or [LEAD, ASSIST] for solver blocking, workload, and display."""
        staff = []
        if self.faculty_id and self.faculty:
            staff.append(self.faculty.initials.strip().upper())
        if self.assist_faculty_initials:
            for tok in self.assist_faculty_initials.replace("+", ",").split(","):
                ini = tok.strip().upper()
                if ini and ini not in staff:
                    staff.append(ini)
        return staff


class CourseAllocation(db.Model):
    """Maps a department subject to faculty (and lab co-teachers) for a specific class."""
    __tablename__ = "course_allocations"
    id = db.Column(db.Integer, primary_key=True)
    class_id = db.Column(db.Integer, db.ForeignKey("academic_classes.id"), nullable=False)
    course_id = db.Column(db.Integer, db.ForeignKey("courses.id"), nullable=True)
    subject_label = db.Column(db.String(64), nullable=False)       # Acronym shown on timetable
    stream = db.Column(db.String(20), nullable=False, default="Commerce")
    lead_faculty_id = db.Column(db.Integer, db.ForeignKey("faculty.id"), nullable=False)
    # Comma-separated assisting initials per hour in a lab block, e.g., "VF,LP" or "JR,LP,ASR"
    assist_faculty_initials = db.Column(db.String(100), nullable=True)
    times_per_cycle = db.Column(db.Integer, nullable=False, default=1)
    block_size = db.Column(db.Integer, nullable=False, default=1)  # 1=theory, 2 or 3=continuous lab
    is_lab = db.Column(db.Boolean, default=False)
    # Shared key (e.g. "DSE-3-IIIUG") tells the solver to schedule multiple classes together
    combined_group = db.Column(db.String(64), nullable=True)

    lead_faculty = db.relationship("Faculty", foreign_keys=[lead_faculty_id])
    course = db.relationship("Course")


class TimetableRun(db.Model):
    """Saved timetable snapshots (drafts & published versions)."""
    __tablename__ = "timetable_runs"
    id = db.Column(db.Integer, primary_key=True)
    academic_year = db.Column(db.String(16), nullable=False)
    semester_type = db.Column(db.String(8), nullable=False)
    name = db.Column(db.String(120), nullable=False)
    solver_status = db.Column(db.String(32), default="OPTIMAL")
    is_published = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    slots = db.relationship("TimetableSlot", backref="run", cascade="all, delete-orphan")


class TimetableSlot(db.Model):
    """Individual cell in a generated timetable (supports manual tap-to-swap edits)."""
    __tablename__ = "timetable_slots"
    id = db.Column(db.Integer, primary_key=True)
    run_id = db.Column(db.Integer, db.ForeignKey("timetable_runs.id"), nullable=False)
    class_id = db.Column(db.Integer, db.ForeignKey("academic_classes.id"), nullable=False)
    day_order = db.Column(db.Integer, nullable=False)              # 0=A ... 5=F
    hour_slot = db.Column(db.Integer, nullable=False)              # 1..5
    subject_label = db.Column(db.String(64), nullable=False)
    faculty_initials = db.Column(db.String(64), nullable=True)     # e.g., "FM+VF" or "ASR"
    is_fixed = db.Column(db.Boolean, default=False)
    is_lab = db.Column(db.Boolean, default=False)
    allocation_id = db.Column(db.Integer, db.ForeignKey("course_allocations.id"), nullable=True)

    academic_class = db.relationship("AcademicClass")

    from datetime import datetime


class FacultyRequest(db.Model):
    __tablename__ = "faculty_request"

    id = db.Column(db.Integer, primary_key=True)
    # 'mutual_exchange' | 'substitution' | 'leave_permission'
    request_type = db.Column(db.String(30), nullable=False)

    faculty_id = db.Column(db.Integer, db.ForeignKey("faculty.id"), nullable=False)
    target_faculty_id = db.Column(db.Integer, db.ForeignKey("faculty.id"), nullable=True)

    request_date = db.Column(db.String(20), nullable=False)          # YYYY-MM-DD
    day_order = db.Column(db.String(10), nullable=True)              # A - F
    hour_slot = db.Column(db.String(20), nullable=True)              # Hour 1 - 5 or All Day
    class_section = db.Column(db.String(80), nullable=True)          # e.g. II B.Com CA - A
    subject_name = db.Column(db.String(120), nullable=True)

    # Extra fields for Mutual Exchange
    swap_day_order = db.Column(db.String(10), nullable=True)         # Partner's Day Order
    swap_hour_slot = db.Column(db.String(20), nullable=True)         # Partner's Hour Slot

    # Extra field for Permission / Leave
    # 'Single Hour Permission' | 'Half Day Leave' | 'Full Day Leave'
    leave_scope = db.Column(db.String(40), nullable=True)

    reason = db.Column(db.Text, nullable=False)
    # 'pending' | 'approved' | 'rejected'
    status = db.Column(db.String(20), nullable=False, default="pending")
    hod_remarks = db.Column(db.String(255), nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    reviewed_at = db.Column(db.DateTime, nullable=True)

    requester = db.relationship("Faculty", foreign_keys=[faculty_id], lazy="joined")
    target_faculty = db.relationship("Faculty", foreign_keys=[target_faculty_id], lazy="joined")