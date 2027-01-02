import re
from werkzeug.security import generate_password_hash
from app import app, db, Faculty

TARGET_STAFF = [
    {"faculty_id": "09TCM03", "initials": "VF",  "name": "Dr. F. X. VIRGIN FRAGA",    "email": "virginfraga_cc2@mail.sjctni.edu",      "stream": "Commerce"},
    {"faculty_id": "06TCM02", "initials": "JP",  "name": "Dr. D. JOHN PRABAKARAN",    "email": "johnprabakaran_cc2@mail.sjctni.edu",   "stream": "Commerce"},
    {"faculty_id": "09TCM02", "initials": "JR",  "name": "Dr. J. RAJEES",             "email": "rajees_cc2@mail.sjctni.edu",           "stream": "Commerce"},
    {"faculty_id": "11TCC02", "initials": "NM",  "name": "Dr. N. MAHESWARI",          "email": "maheswari_cc2@mail.sjctni.edu",        "stream": "Commerce"},
    {"faculty_id": "12TCM06", "initials": "ASR", "name": "Dr. J. ARPUTHA SAHAYA RAJ", "email": "arputhasahayaraj_cc2@mail.sjctni.edu", "stream": "Commerce"},
    {"faculty_id": "14TCC01", "initials": "FM",  "name": "Dr. B. FATHIMAMARY",        "email": "fathimamary_cc2@mail.sjctni.edu",      "stream": "Computer"},
    {"faculty_id": "15TCC02", "initials": "RA",  "name": "Dr. R. ARUL",               "email": "arul_cc2@mail.sjctni.edu",             "stream": "Commerce"},
    {"faculty_id": "22CCC51", "initials": "SA",  "name": "Dr. S. ARUMUGAM",           "email": "arumugam_co2@mail.sjctni.edu",         "stream": "Commerce"},
    {"faculty_id": "25CCC51", "initials": "LP",  "name": "Dr. H. LAKSHMIPRIYA",       "email": "lakshmipriya_cc2@mail.sjctni.edu",     "stream": "Commerce"},
    {"faculty_id": "26CCC51", "initials": "SV",  "name": "Dr. A. SARLIN VENOTHA",     "email": "sarlinvenotha_co2@mail.sjctni.edu",    "stream": "Commerce"},
    {"faculty_id": "26CCC52", "initials": "GS",  "name": "Dr. P. GEORGE STEPHEN",     "email": "georgestephen_c2@mail.sjctni.edu",     "stream": "Commerce"},
]


def core_name(val):
    no_parens = re.sub(r"\([^)]*\)", " ", val or "")
    no_titles = re.sub(r"\b(dr|prof|mr|mrs|ms|rev|fr|sr)\.?\b", " ", no_parens, flags=re.IGNORECASE)
    return "".join(t for t in re.findall(r"[a-z]+", no_titles.lower()) if len(t) > 1)


with app.app_context():
    uri = app.config.get("SQLALCHEMY_DATABASE_URI", "")
    print("Connected DB:", uri.split("@")[-1] if "@" in uri else uri)

    all_fac = Faculty.query.all()
    by_fid = {(f.faculty_id or "").strip().upper(): f for f in all_fac if (f.faculty_id or "").strip()}
    by_email = {(f.email or "").strip().lower(): f for f in all_fac if (f.email or "").strip()}
    by_initials = {(f.initials or "").strip().upper(): f for f in all_fac if (f.initials or "").strip()}
    by_name = {core_name(f.name): f for f in all_fac if f.name}

    pw_hash = generate_password_hash("123456")
    created, updated, skipped, conflicts = [], [], [], []

    for entry in TARGET_STAFF:
        fid_key = entry["faculty_id"].strip().upper()
        init_key = entry["initials"].strip().upper()
        email_key = entry["email"].strip().lower()
        name_key = core_name(entry["name"])

        fac = by_fid.get(fid_key) or by_email.get(email_key) or by_name.get(name_key)

        if fac:
            if (fac.password_hash or "").strip():
                skipped.append(fac.initials)
                continue

            if fid_key not in by_fid or by_fid[fid_key].id == fac.id:
                fac.faculty_id = fid_key
                by_fid[fid_key] = fac
            if email_key not in by_email or by_email[email_key].id == fac.id:
                fac.email = email_key
                by_email[email_key] = fac
            if not (fac.initials or "").strip() and init_key not in by_initials:
                fac.initials = init_key
                by_initials[init_key] = fac

            fac.designation = "Assistant Professor"
            fac.password_hash = pw_hash
            if hasattr(fac, "approval_status"):
                fac.approval_status = "approved"
            updated.append(f"{fac.initials} ({fid_key})")
        else:
            if init_key in by_initials:
                conflicts.append(f"{entry['name']} (initials '{init_key}' already in use)")
                continue

            new_fac = Faculty(
                initials=init_key,
                name=entry["name"],
                designation="Assistant Professor",
                stream=entry["stream"],
                max_hours=18,
                faculty_id=fid_key,
                email=email_key,
                password_hash=pw_hash,
            )
            if hasattr(new_fac, "approval_status"):
                new_fac.approval_status = "approved"
            if hasattr(new_fac, "is_active"):
                new_fac.is_active = True

            db.session.add(new_fac)
            by_fid[fid_key] = new_fac
            by_email[email_key] = new_fac
            by_initials[init_key] = new_fac
            by_name[name_key] = new_fac
            created.append(f"{init_key} ({fid_key})")

    db.session.commit()
    print("Created:  ", created)
    print("Updated:  ", updated)
    print("Skipped:  ", skipped)
    print("Conflicts:", conflicts)