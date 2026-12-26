import math
from collections import defaultdict
from models import (
    DepartmentSetting, SyllabusVersion, Course, Faculty,
    FacultyExternalDuty, TimetableRun, TimetableSlot, CourseAllocation
)


def _infer_stream(label: str) -> str:
    low = (label or "").lower()
    if any(k in low for k in ["tally", "excel", "spss"]):
        return "Hybrid"
    if any(k in low for k in ["lab-c", "lab-r", "lab-python", "python", "ai", "bca", "sql", "dbms"]) or low in {"c", "r"}:
        return "Computer"
    return "Commerce"


def analyze_run_workload(run_id: int) -> dict:
    """
    Audits a saved TimetableRun and computes exact per-faculty workloads
    (Commerce, Computer, Hybrid, Lab Lead/Assist, and External BCA duties).
    Deduplicates combined electives so a teacher teaching III A & B together is counted once.
    """
    run = TimetableRun.query.get(run_id)
    if not run:
        return {"ok": False, "error": "Timetable run not found."}

    faculty_list = Faculty.query.filter_by(is_active=True).order_by(Faculty.id).all()
    fac_map = {f.initials: f for f in faculty_list}

    alloc_map = {
        a.id: a for a in CourseAllocation.query.all()
    }

    external_duties = FacultyExternalDuty.query.filter_by(
        academic_year=run.academic_year, semester_type=run.semester_type
    ).all()

    # Track unique (initials, day_order, hour_slot) -> slot metadata
    booked = defaultdict(dict)

    for slot in run.slots:
        if not slot.faculty_initials:
            continue
        alloc = alloc_map.get(slot.allocation_id)
        stream = alloc.stream if alloc else _infer_stream(slot.subject_label)
        people = [p.strip() for p in slot.faculty_initials.split("+") if p.strip()]

        for idx, ini in enumerate(people):
            key = (slot.day_order, slot.hour_slot)
            # Deduplicate combined classes (e.g. DSE-3 in III A and III B at same slot)
            if key not in booked[ini]:
                booked[ini][key] = {
                    "stream": stream,
                    "is_lab": slot.is_lab,
                    "is_assist": slot.is_lab and idx > 0,
                    "is_bca": False,
                    "subject": slot.subject_label,
                }

    for duty in external_duties:
        ini = duty.faculty.initials
        key = (duty.day_order, duty.hour_slot)
        if key not in booked[ini]:
            booked[ini][key] = {
                "stream": "Computer",
                "is_lab": "lab" in duty.label.lower(),
                "is_assist": False,
                "is_bca": True,
                "subject": duty.label,
            }

    rows = []
    dept_totals = {"Commerce": 0, "Computer": 0, "Hybrid": 0, "BCA": 0, "Total": 0, "OverloadedStaff": 0}

    for f in faculty_list:
        entries = booked.get(f.initials, {})
        commerce_h = computer_h = hybrid_h = bca_h = lab_lead_h = lab_assist_h = 0
        daily_counts = [0, 0, 0, 0, 0, 0]

        for (day_order, _hour), meta in entries.items():
            daily_counts[day_order] += 1
            if meta["is_bca"]:
                bca_h += 1
            elif meta["stream"] == "Commerce":
                commerce_h += 1
            elif meta["stream"] == "Computer":
                computer_h += 1
            else:
                hybrid_h += 1

            if meta["is_lab"]:
                if meta["is_assist"]:
                    lab_assist_h += 1
                else:
                    lab_lead_h += 1

        total_h = len(entries)
        overload = max(0, total_h - f.max_hours)
        util_pct = round((total_h / f.max_hours) * 100) if f.max_hours else 0

        if total_h > f.max_hours:
            status = "Overloaded"
            dept_totals["OverloadedStaff"] += 1
        elif total_h < max(8, f.max_hours - 4):
            status = "Underutilized"
        else:
            status = "Balanced"

        dept_totals["Commerce"] += commerce_h
        dept_totals["Computer"] += computer_h
        dept_totals["Hybrid"] += hybrid_h
        dept_totals["BCA"] += bca_h
        dept_totals["Total"] += total_h

        rows.append({
            "id": f.id,
            "initials": f.initials,
            "name": f.name,
            "designation": f.designation,
            "stream": f.stream,
            "max_hours": f.max_hours,
            "commerce_hours": commerce_h,
            "computer_hours": computer_h,
            "hybrid_hours": hybrid_h,
            "bca_hours": bca_h,
            "lab_lead_hours": lab_lead_h,
            "lab_assist_hours": lab_assist_h,
            "total_hours": total_h,
            "overload_hours": overload,
            "utilization_pct": util_pct,
            "daily_counts": daily_counts,
            "peak_day_hours": max(daily_counts),
            "status": status,
        })

    rows.sort(key=lambda r: r["total_hours"], reverse=True)
    return {
        "ok": True,
        "run_id": run.id,
        "run_name": run.name,
        "faculty_rows": rows,
        "dept_totals": dept_totals,
    }


def _resolve_syllabus(program_type: str, requested_id: int | None):
    if requested_id:
        sv = SyllabusVersion.query.get(requested_id)
        if sv:
            return sv
    return (
        SyllabusVersion.query.filter_by(program_type=program_type)
        .order_by(SyllabusVersion.revision_year.desc())
        .first()
    )


def forecast_staffing(
    semester_type: str = "EVEN",
    ug_sections: dict[int, int] | None = None,
    pg_sections: dict[int, int] | None = None,
    ug_syllabus_by_year: dict[int, int] | None = None,
    pg_syllabus_by_year: dict[int, int] | None = None,
    hybrid_commerce_ratio: float = 0.5,
    lab_staff_multiplier: int = 2,
    include_bca_duties: bool = True,
    academic_year_for_bca: str = "2026-27",
) -> dict:
    """
    Predicts required faculty hours & additional headcount separately for
    Commerce and Computer streams given section counts and per-year syllabi.
    """
    settings = DepartmentSetting.query.first()
    norm_hours = settings.new_hire_norm_hours if settings else 16
    ug_sections = ug_sections or {1: 3, 2: 3, 3: 2}
    pg_sections = pg_sections or {1: 1, 2: 1}
    ug_syllabus_by_year = ug_syllabus_by_year or {}
    pg_syllabus_by_year = pg_syllabus_by_year or {}

    sem_offset = 0 if semester_type.upper() == "EVEN" else -1
    raw_demand = {"Commerce": 0.0, "Computer": 0.0, "Hybrid": 0.0}
    total_lab_slots = 0
    year_breakdown = []

    def process_program(ptype: str, sec_map: dict, syl_map: dict):
        nonlocal total_lab_slots
        for yr in sorted(sec_map.keys()):
            n_sec = int(sec_map[yr])
            if n_sec <= 0:
                continue
            sem_num = yr * 2 + sem_offset  # EVEN: 2,4,6 | ODD: 1,3,5
            sv = _resolve_syllabus(ptype, syl_map.get(yr))
            if not sv:
                continue

            courses = Course.query.filter_by(
                syllabus_version_id=sv.id, semester=sem_num, is_external=False
            ).all()

            # Fallback if an older syllabus (e.g., 2023) doesn't store earlier semesters
            if not courses:
                fallback_sv = _resolve_syllabus(ptype, None)
                if fallback_sv and fallback_sv.id != sv.id:
                    sv = fallback_sv
                    courses = Course.query.filter_by(
                        syllabus_version_id=sv.id, semester=sem_num, is_external=False
                    ).all()

            yr_comm = yr_comp = yr_hyb = yr_lab_hrs = 0.0
            for c in courses:
                if c.hours_per_week <= 0:
                    continue
                mult = lab_staff_multiplier if c.is_lab else 1
                # Combined electives scale with section count (1 batch/teacher per section)
                req_hrs = n_sec * c.hours_per_week * mult

                if c.is_lab:
                    yr_lab_hrs += n_sec * c.hours_per_week
                    total_lab_slots += n_sec * c.hours_per_week

                if c.stream == "Commerce":
                    yr_comm += req_hrs
                elif c.stream == "Computer":
                    yr_comp += req_hrs
                else:
                    yr_hyb += req_hrs

            raw_demand["Commerce"] += yr_comm
            raw_demand["Computer"] += yr_comp
            raw_demand["Hybrid"] += yr_hyb

            roman = {1: "I", 2: "II", 3: "III"}.get(yr, str(yr))
            year_breakdown.append({
                "cohort": f"{roman} {'B.Com CA' if ptype == 'UG' else 'M.Com CA'}",
                "semester": sem_num,
                "sections": n_sec,
                "syllabus": sv.name,
                "commerce_hrs": round(yr_comm),
                "computer_hrs": round(yr_comp),
                "hybrid_hrs": round(yr_hyb),
                "lab_room_hrs": round(yr_lab_hrs),
                "total_faculty_hrs": round(yr_comm + yr_comp + yr_hyb),
            })

    process_program("UG", ug_sections, ug_syllabus_by_year)
    process_program("PG", pg_sections, pg_syllabus_by_year)

    # Cross-department BCA duties (Computer stream)
    bca_hrs = 0
    if include_bca_duties:
        bca_hrs = FacultyExternalDuty.query.filter_by(
            academic_year=academic_year_for_bca, semester_type=semester_type.upper()
        ).count()
        raw_demand["Computer"] += bca_hrs

    # Effective stream demand after splitting Hybrid subjects (e.g., Tally, Excel, SPSS)
    hyb_to_comm = raw_demand["Hybrid"] * hybrid_commerce_ratio
    hyb_to_comp = raw_demand["Hybrid"] * (1.0 - hybrid_commerce_ratio)

    eff_comm_demand = raw_demand["Commerce"] + hyb_to_comm
    eff_comp_demand = raw_demand["Computer"] + hyb_to_comp

    # Current faculty supply (respecting HoD reduced cap and per-staff max_hours)
    active_staff = Faculty.query.filter_by(is_active=True).all()
    raw_supply = {"Commerce": 0.0, "Computer": 0.0, "Hybrid": 0.0}
    staff_counts = {"Commerce": 0, "Computer": 0, "Hybrid": 0, "Total": len(active_staff)}
    hod_info = []

    for f in active_staff:
        s = f.stream if f.stream in raw_supply else "Commerce"
        raw_supply[s] += f.max_hours
        staff_counts[s] += 1
        if f.designation.strip().lower() == "hod":
            hod_info.append({"name": f.name, "initials": f.initials, "cap": f.max_hours, "stream": s})

    eff_comm_supply = raw_supply["Commerce"] + raw_supply["Hybrid"] * hybrid_commerce_ratio
    eff_comp_supply = raw_supply["Computer"] + raw_supply["Hybrid"] * (1.0 - hybrid_commerce_ratio)

    def summarize_stream(demand: float, supply: float) -> dict:
        deficit = max(0.0, demand - supply)
        surplus = max(0.0, supply - demand)
        new_hires = math.ceil(deficit / norm_hours) if deficit > 0 else 0
        util = round((demand / supply) * 100) if supply > 0 else 0
        return {
            "demand_hours": round(demand),
            "supply_hours": round(supply),
            "deficit_hours": round(deficit),
            "surplus_hours": round(surplus),
            "additional_faculty_needed": new_hires,
            "utilization_pct": util,
        }

    comm_summary = summarize_stream(eff_comm_demand, eff_comm_supply)
    comp_summary = summarize_stream(eff_comp_demand, eff_comp_supply)

    total_demand = eff_comm_demand + eff_comp_demand
    total_supply = eff_comm_supply + eff_comp_supply
    total_deficit = max(0.0, total_demand - total_supply)
    # Recommended parallel lab rooms (30 slots/cycle; keep utilization under 80% -> 24 hrs/lab)
    recommended_labs = max(1, math.ceil(total_lab_slots / 24))

    return {
        "semester_type": semester_type.upper(),
        "hybrid_commerce_ratio": hybrid_commerce_ratio,
        "new_hire_norm_hours": norm_hours,
        "staff_counts": staff_counts,
        "hod_info": hod_info,
        "raw_demand": {k: round(v) for k, v in raw_demand.items()},
        "bca_duty_hours": bca_hrs,
        "commerce": comm_summary,
        "computer": comp_summary,
        "overall": {
            "demand_hours": round(total_demand),
            "supply_hours": round(total_supply),
            "deficit_hours": round(total_deficit),
            "total_additional_faculty": comm_summary["additional_faculty_needed"] + comp_summary["additional_faculty_needed"],
            "utilization_pct": round((total_demand / total_supply) * 100) if total_supply else 0,
            "total_lab_room_hours": round(total_lab_slots),
            "recommended_lab_rooms": recommended_labs,
        },
        "year_breakdown": year_breakdown,
    }


def forecast_multi_year_rollout(
    start_year: int = 2026,
    current_ug_sections: dict[int, int] | None = None,
    new_intake_sections: int = 4,
    pg_sections: dict[int, int] | None = None,
    semester_type: str = "EVEN",
    hybrid_commerce_ratio: float = 0.5,
) -> list[dict]:
    """
    Projects staffing demand across 4 academic years as a newly added UG intake section
    progresses from I UG -> II UG -> III UG.
    """
    cur = dict(current_ug_sections or {1: 3, 2: 3, 3: 2})
    pg_sections = pg_sections or {1: 1, 2: 1}

    syl_2023 = SyllabusVersion.query.filter_by(program_type="UG", revision_year=2023).first()
    syl_2025 = SyllabusVersion.query.filter_by(program_type="UG", revision_year=2025).first()
    syl_latest = (
        SyllabusVersion.query.filter_by(program_type="UG")
        .order_by(SyllabusVersion.revision_year.desc())
        .first()
    )

    timeline = []
    sec_state = dict(cur)

    for step in range(4):
        ay_label = f"{start_year + step}-{str(start_year + step + 1)[-2:]}"
        if step == 0:
            ug_syl = {
                1: syl_2025.id if syl_2025 else None,
                2: syl_2025.id if syl_2025 else None,
                3: syl_2023.id if syl_2023 else (syl_2025.id if syl_2025 else None),
            }
        else:
            # Incoming cohort uses latest uploaded UG syllabus (e.g., 2027 once uploaded)
            ug_syl = {
                1: syl_latest.id if syl_latest else None,
                2: syl_2025.id if syl_2025 else None,
                3: syl_2025.id if syl_2025 else None,
            }

        res = forecast_staffing(
            semester_type=semester_type,
            ug_sections=dict(sec_state),
            pg_sections=pg_sections,
            ug_syllabus_by_year=ug_syl,
            hybrid_commerce_ratio=hybrid_commerce_ratio,
        )

        timeline.append({
            "academic_year": ay_label,
            "ug_sections": f"I:{sec_state[1]} | II:{sec_state[2]} | III:{sec_state[3]}",
            "total_ug_classes": sum(sec_state.values()),
            "commerce_demand": res["commerce"]["demand_hours"],
            "commerce_hires": res["commerce"]["additional_faculty_needed"],
            "computer_demand": res["computer"]["demand_hours"],
            "computer_hires": res["computer"]["additional_faculty_needed"],
            "total_hires": res["overall"]["total_additional_faculty"],
            "recommended_labs": res["overall"]["recommended_lab_rooms"],
        })

        # Advance cohorts by 1 academic year (new intake enters Year I)
        sec_state = {1: new_intake_sections, 2: sec_state[1], 3: sec_state[2]}

    return timeline