import os
import time
from collections import defaultdict
from ortools.sat.python import cp_model
from models import (
    db, DepartmentSetting, AcademicClass, Faculty,
    FacultyExternalDuty, TimetableRun, TimetableSlot
)


def _is_soft_skill(subject_label: str) -> bool:
    return "soft skill" in (subject_label or "").lower()


def get_block_staff(allocation, block_size: int | None = None) -> list[list[str]]:
    """
    Returns per-hour faculty initials for an allocation block.
    Example: lead='FM', assist='VF,LP', block_size=2 -> [['FM', 'VF'], ['FM', 'LP']]
    """
    lead = allocation.lead_faculty.initials
    raw = (allocation.assist_faculty_initials or "").strip()
    assist_parts = [p.strip() for p in raw.split(",") if p.strip()] if raw else []

    effective_block = block_size if block_size is not None else allocation.block_size
    per_hour = []
    for offset in range(effective_block):
        staff = [lead]
        if assist_parts:
            token = assist_parts[min(offset, len(assist_parts) - 1)]
            for extra in token.split("+"):
                ini = extra.strip()
                if ini and ini not in staff:
                    staff.append(ini)
        per_hour.append(staff)
    return per_hour


def _build_groups(classes: list[AcademicClass]) -> list[dict]:
    """
    Converts CourseAllocation rows into scheduling groups.
    - Allocations sharing a `combined_group` key (e.g. DSE-3 across III A & B)
      are merged into a single synchronized group.
    - Non-lab Soft Skill allocations with 2+ hours are automatically paired into
      2-hour continuous theory blocks (without consuming lab rooms).
    """
    groups = []
    combined_buckets = defaultdict(list)

    for ac in classes:
        for alloc in ac.allocations:
            if alloc.combined_group:
                combined_buckets[alloc.combined_group].append((ac, alloc))
            elif (
                _is_soft_skill(alloc.subject_label)
                and not alloc.is_lab
                and alloc.block_size == 1
                and alloc.times_per_cycle >= 2
            ):
                pair_count = alloc.times_per_cycle // 2
                rem_count = alloc.times_per_cycle % 2
                groups.append({
                    "key": f"alloc_{alloc.id}_pair",
                    "allocs": [(ac, alloc)],
                    "subject_label": alloc.subject_label,
                    "times": pair_count,
                    "block_size": 2,
                    "is_lab": False,
                    "per_hour_staff": get_block_staff(alloc, block_size=2),
                })
                if rem_count:
                    groups.append({
                        "key": f"alloc_{alloc.id}_rem",
                        "allocs": [(ac, alloc)],
                        "subject_label": alloc.subject_label,
                        "times": rem_count,
                        "block_size": 1,
                        "is_lab": False,
                        "per_hour_staff": get_block_staff(alloc, block_size=1),
                    })
            else:
                groups.append({
                    "key": f"alloc_{alloc.id}",
                    "allocs": [(ac, alloc)],
                    "subject_label": alloc.subject_label,
                    "times": alloc.times_per_cycle,
                    "block_size": alloc.block_size,
                    "is_lab": alloc.is_lab,
                    "per_hour_staff": get_block_staff(alloc),
                })

    for grp_name, items in combined_buckets.items():
        first_alloc = items[0][1]
        is_lab_grp = any(a.is_lab for _, a in items)
        raw_block = first_alloc.block_size
        raw_times = max(a.times_per_cycle for _, a in items)

        sub_specs = []
        if (
            _is_soft_skill(first_alloc.subject_label)
            and not is_lab_grp
            and raw_block == 1
            and raw_times >= 2
        ):
            sub_specs.append((f"comb_{grp_name}_pair", raw_times // 2, 2))
            if raw_times % 2:
                sub_specs.append((f"comb_{grp_name}_rem", 1, 1))
        else:
            sub_specs.append((f"comb_{grp_name}", raw_times, raw_block))

        for g_key, g_times, g_block in sub_specs:
            merged_staff = []
            for offset in range(g_block):
                seen = []
                for _, alloc in items:
                    for ini in get_block_staff(alloc, block_size=g_block)[offset]:
                        if ini not in seen:
                            seen.append(ini)
                merged_staff.append(seen)

            groups.append({
                "key": g_key,
                "allocs": items,
                "subject_label": first_alloc.subject_label,
                "times": g_times,
                "block_size": g_block,
                "is_lab": is_lab_grp,
                "per_hour_staff": merged_staff,
            })

    return groups


def validate_inputs(classes, faculty_list, external_duties, settings):
    """Fast pre-checks before invoking CP-SAT. Returns (errors, warnings)."""
    errors = []
    warnings = []
    max_slots = settings.days_per_cycle * settings.hours_per_day

    # 1. Check class total hours <= 30
    for ac in classes:
        fixed_hrs = len(ac.fixed_slots)
        dept_hrs = sum(a.times_per_cycle * a.block_size for a in ac.allocations)
        total = fixed_hrs + dept_hrs
        if total > max_slots:
            errors.append(
                f"{ac.display_name} requires {total} hours ({fixed_hrs} fixed + {dept_hrs} dept), "
                f"exceeding the {max_slots}-hour cycle."
            )

    # 2. Check faculty total hours & pre-locked slot clashes (External duties + Fixed GE/OE/Labs)
    fac_hours = defaultdict(int)
    fixed_busy_check = defaultdict(list)

    for duty in external_duties:
        if duty.faculty:
            ini = duty.faculty.initials.strip().upper()
            fac_hours[ini] += 1
            fixed_busy_check[(duty.day_order, duty.hour_slot, ini)].append(
                f"External ({duty.label})"
            )

    for ac in classes:
        for fs in ac.fixed_slots:
            for ini in fs.staff_initials_list():
                fac_hours[ini] += 1
                fixed_busy_check[(fs.day_order, fs.hour_slot, ini)].append(
                    f"{ac.display_name} ({fs.subject_label})"
                )

    day_names = ["A", "B", "C", "D", "E", "F"]
    for (d, h, ini), places in sorted(fixed_busy_check.items()):
        if len(places) > 1:
            day_lbl = day_names[d] if 0 <= d < len(day_names) else str(d)
            errors.append(
                f"Pre-locked clash for {ini} on Day {day_lbl} H{h}: {' vs '.join(places)}."
            )

    groups = _build_groups(classes)
    for g in groups:
        for offset_staff in g["per_hour_staff"]:
            for ini in offset_staff:
                fac_hours[ini.strip().upper()] += g["times"]

    fac_by_ini = {f.initials.strip().upper(): f for f in faculty_list}
    for ini, total_h in sorted(fac_hours.items()):
        f = fac_by_ini.get(ini)
        if total_h > max_slots:
            errors.append(f"Faculty {ini} has {total_h} assigned hours (max possible is {max_slots}).")
        elif f and total_h > f.max_hours:
            warnings.append(
                f"{f.name} ({f.designation}) is assigned {total_h} hrs/cycle "
                f"(cap: {f.max_hours} hrs)."
            )

    return errors, warnings


def _solve_once(
    classes, groups, faculty_list, external_duties, settings,
    max_lab_rooms, time_limit_sec, no_consec_theory_hard: bool = True
):
    """Core OR-Tools CP-SAT model builder and solver."""
    D = settings.days_per_cycle   # 6 (A..F)
    H = settings.hours_per_day    # 5 (0..4 internal, 1..5 in DB)

    model = cp_model.CpModel()

    # Pre-blocked cells for classes (FixedSlots) and faculty (ExternalDuties + Fixed GE/OE/Labs)
    class_fixed = defaultdict(set)
    fixed_lab_usage = defaultdict(int)
    for ac in classes:
        for fs in ac.fixed_slots:
            class_fixed[ac.id].add((fs.day_order, fs.hour_slot - 1))
            if fs.is_lab_slot:
                fixed_lab_usage[(fs.day_order, fs.hour_slot - 1)] += 1

    fac_busy = defaultdict(set)
    for duty in external_duties:
        fac_busy[duty.faculty.initials.upper()].add((duty.day_order, duty.hour_slot - 1))

    for ac in classes:
        for fs in ac.fixed_slots:
            for ini in fs.staff_initials_list():
                fac_busy[ini].add((fs.day_order, fs.hour_slot - 1))

    class_fac_fixed_theory = defaultdict(set)
    for ac in classes:
        for fs in ac.fixed_slots:
            if not fs.is_lab_slot:
                for ini in fs.staff_initials_list():
                    class_fac_fixed_theory[(ac.id, ini.strip().upper())].add(
                        (fs.day_order, fs.hour_slot - 1)
                    )

    hod_initials = {f.initials for f in faculty_list if f.designation.strip().lower() == "hod"}

    # Decision variables: x[(g_idx, d, h)] == 1 iff group g starts on day d at hour h
    x = {}
    class_slot_vars = defaultdict(list)         # (class_id, d, h) -> [vars]
    fac_slot_vars = defaultdict(list)           # (initials, d, h) -> [vars]
    lab_slot_vars = defaultdict(list)           # (d, h) -> [vars]
    class_subj_day_vars = defaultdict(list)     # (class_id, subject_label, d) -> [vars]
    class_fac_theory_vars = defaultdict(list)   # (class_id, ini_upper, d, h) -> [vars]
    theory_pairs = set()                        # (class_id, ini_upper)
    penalties = []

    for g_idx, g in enumerate(groups):
        L = g["block_size"]
        valid_starts = []
        candidate_hours = list(range(H - L + 1))

        for d in range(D):
            fixed_in_4_5 = any(
                (d, hh) in class_fixed[ac.id]
                for ac, _ in g["allocs"]
                for hh in (3, 4)
            )

            for h in candidate_hours:
                # Skip any start where a class fixed slot or faculty external duty blocks the block
                blocked = False
                for offset in range(L):
                    slot = (d, h + offset)
                    if any(slot in class_fixed[ac.id] for ac, _ in g["allocs"]):
                        blocked = True
                        break
                    if any(slot in fac_busy[ini] for ini in g["per_hour_staff"][offset]):
                        blocked = True
                        break
                if blocked:
                    continue

                var = model.NewBoolVar(f"x_{g_idx}_{d}_{h}")
                x[(g_idx, d, h)] = var
                valid_starts.append(var)

                # Break-aware block slot priority (0-indexed: 0=Hr1, 1=Hr2, 2=Hr3, [BREAK], 3=Hr4, 4=Hr5)
                # 2-hr labs: Hr 4-5 (0) > Hr 1-2 (40 if other dept in 4-5, else 120) > Hr 2-3 (400) > Hr 3-4 (2000 emergency)
                if g["is_lab"] and H == 5 and L == 2:
                    if h == 0:
                        penalties.append(var * (40 if fixed_in_4_5 else 120))
                    elif h == 1:
                        penalties.append(var * 400)
                    elif h == 2:
                        penalties.append(var * 2000)
                # 3-hr labs: Hr 1-3 (0) or Hr 3-5 (0) > Hr 2-4 (2000 emergency)
                elif g["is_lab"] and H == 5 and L == 3 and h == 1:
                    penalties.append(var * 2000)
                # 2-hr continuous theory blocks (e.g. Soft Skill): avoid crossing the Hr 3 / Hr 4 break
                elif not g["is_lab"] and H == 5 and L == 2 and h == 2:
                    penalties.append(var * 2000)

                for offset in range(L):
                    hh = h + offset
                    for ac, _ in g["allocs"]:
                        class_slot_vars[(ac.id, d, hh)].append(var)
                        class_subj_day_vars[(ac.id, g["subject_label"], d)].append(var)
                    for ini in g["per_hour_staff"][offset]:
                        fac_slot_vars[(ini, d, hh)].append(var)
                    if g["is_lab"]:
                        lab_slot_vars[(d, hh)].append(var)

                # Track single-hour non-lab theory classes for no-consecutive-theory constraint
                # (2-hr Soft Skill blocks have L == 2, so they remain continuous)
                if not g["is_lab"] and L == 1:
                    for ac, alloc in g["allocs"]:
                        for ini in get_block_staff(alloc, block_size=1)[0]:
                            ini_u = ini.strip().upper()
                            class_fac_theory_vars[(ac.id, ini_u, d, h)].append(var)
                            theory_pairs.add((ac.id, ini_u))

        if len(valid_starts) < g["times"]:
            return None, f"Not enough free slots for {g['subject_label']} (needs {g['times']}, only {len(valid_starts)} open)."

        # Hard 1: Every allocation meets its exact weekly count
        model.Add(sum(valid_starts) == g["times"])

    # Hard 2: Zero class clashes
    for vars_list in class_slot_vars.values():
        if len(vars_list) > 1:
            model.Add(sum(vars_list) <= 1)

    # Hard 3: Zero faculty clashes
    for vars_list in fac_slot_vars.values():
        if len(vars_list) > 1:
            model.Add(sum(vars_list) <= 1)

    # Hard 4: Computer lab room capacity per (day, hour), accounting for pre-locked fixed labs
    if max_lab_rooms is not None:
        for (d, hh), vars_list in lab_slot_vars.items():
            remaining_rooms = max_lab_rooms - fixed_lab_usage.get((d, hh), 0)
            if remaining_rooms <= 0:
                model.Add(sum(vars_list) == 0)
            elif len(vars_list) > remaining_rooms:
                model.Add(sum(vars_list) <= remaining_rooms)

    # Hard 5 (or heavy soft fallback): No 2 consecutive single-hour theory periods for same faculty & class
    for cid, ini in theory_pairs:
        fixed_set = class_fac_fixed_theory.get((cid, ini), set())
        for d in range(D):
            for h in range(H - 1):
                v_curr = class_fac_theory_vars.get((cid, ini, d, h), [])
                v_next = class_fac_theory_vars.get((cid, ini, d, h + 1), [])
                if not v_curr and not v_next:
                    continue

                f_curr = 1 if (d, h) in fixed_set else 0
                f_next = 1 if (d, h + 1) in fixed_set else 0
                if (len(v_curr) + f_curr) == 0 or (len(v_next) + f_next) == 0:
                    continue

                pair_expr = sum(v_curr) + sum(v_next) + f_curr + f_next
                if no_consec_theory_hard:
                    model.Add(pair_expr <= 1)
                else:
                    viol = model.NewBoolVar(f"cth_{cid}_{ini}_{d}_{h}")
                    model.Add(pair_expr - 1 <= viol)
                    penalties.append(viol * 500)

    # --- Soft Objectives (Quality & Workload Comfort) ---

    # Soft 1: Spread same subject across different days (allow 2 hrs/day for Soft Skill, 3 for labs, 1 for regular theory)
    for (cid, subj, d), vars_list in class_subj_day_vars.items():
        if len(vars_list) <= 1:
            continue
        is_lab_subj = "lab" in subj.lower()
        is_soft_skill = _is_soft_skill(subj)
        limit = 3 if is_lab_subj else (2 if is_soft_skill else 1)
        weight = 25 if is_lab_subj else (40 if is_soft_skill else 60)
        excess = model.NewIntVar(0, H, f"rep_{cid}_{d}_{abs(hash(subj)) % 10000}")
        model.Add(excess >= sum(vars_list) - limit)
        penalties.append(excess * weight)

    # Soft 2: Faculty daily load balance & anti-fatigue (avoid 4+ hrs/day and 3+ consecutive hrs)
    all_initials = {f.initials for f in faculty_list}
    for ini in all_initials:
        is_hod = ini in hod_initials
        daily_soft_cap = 3 if is_hod else 4
        daily_weight = 18 if is_hod else 8
        consec_window = 3 if is_hod else 4
        consec_weight = 20 if is_hod else 10

        for d in range(D):
            # Build indicator for whether faculty is busy at (d, h)
            busy_h = []
            for h in range(H):
                if (d, h) in fac_busy[ini]:
                    busy_h.append(1)
                else:
                    vlist = fac_slot_vars.get((ini, d, h), [])
                    if not vlist:
                        busy_h.append(0)
                    elif len(vlist) == 1:
                        busy_h.append(vlist[0])
                    else:
                        b = model.NewBoolVar(f"fb_{ini}_{d}_{h}")
                        model.Add(b == sum(vlist))
                        busy_h.append(b)

            # Daily overload penalty
            over = model.NewIntVar(0, H, f"over_{ini}_{d}")
            model.Add(over >= sum(busy_h) - daily_soft_cap)
            penalties.append(over * daily_weight)

            # Consecutive hours fatigue penalty
            for h_start in range(H - consec_window + 1):
                window = busy_h[h_start:h_start + consec_window]
                # Only add constraint if at least one variable is in window
                if any(not isinstance(v, int) for v in window):
                    streak = model.NewBoolVar(f"strk_{ini}_{d}_{h_start}")
                    model.Add(sum(window) - (consec_window - 1) <= streak)
                    penalties.append(streak * consec_weight)

    if penalties:
        model.Minimize(sum(penalties))

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = float(time_limit_sec)
    solver.parameters.num_search_workers = int(os.environ.get("SOLVER_WORKERS", 2))

    status = solver.Solve(model)
    status_name = solver.StatusName(status)

    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return None, status_name

    # Extract solved placements
    placements = []
    lab_usage = defaultdict(int)
    for (g_idx, d, h), var in x.items():
        if solver.Value(var) == 1:
            g = groups[g_idx]
            for offset in range(g["block_size"]):
                hh = h + offset
                if g["is_lab"]:
                    lab_usage[(d, hh)] += 1
                for ac, alloc in g["allocs"]:
                    staff_str = "+".join(get_block_staff(alloc, block_size=g["block_size"])[offset])
                    placements.append({
                        "class_id": ac.id,
                        "day_order": d,
                        "hour_slot": hh + 1,
                        "subject_label": alloc.subject_label,
                        "faculty_initials": staff_str,
                        "is_fixed": False,
                        "is_lab": alloc.is_lab,
                        "allocation_id": alloc.id,
                    })

    for slot_key, cnt in fixed_lab_usage.items():
        lab_usage[slot_key] += cnt
    max_labs_used = max(lab_usage.values(), default=0)
    return {"status": status_name, "placements": placements, "max_labs_used": max_labs_used}, None


def generate_timetable(
    academic_year: str = "2026-27",
    semester_type: str = "EVEN",
    time_limit_sec: float = 15.0,
    save_run: bool = True,
    run_name: str | None = None,
) -> dict:
    """
    Main entry point called by Flask routes or CLI.
    Solves a clash-free timetable and optionally saves it as a TimetableRun.
    """
    t0 = time.time()
    settings = DepartmentSetting.query.first()
    classes = AcademicClass.query.filter_by(
        academic_year=academic_year, semester_type=semester_type
    ).order_by(AcademicClass.program_type.desc(), AcademicClass.year_of_study, AcademicClass.section).all()

    if not classes:
        return {"ok": False, "error": f"No classes found for {academic_year} ({semester_type})."}

    faculty_list = Faculty.query.filter_by(is_active=True).all()
    external_duties = FacultyExternalDuty.query.filter_by(
        academic_year=academic_year, semester_type=semester_type
    ).all()

    errors, warnings = validate_inputs(classes, faculty_list, external_duties, settings)
    if errors:
        return {"ok": False, "error": " | ".join(errors), "warnings": warnings}

    groups = _build_groups(classes)

    # First attempt: enforce configured computer lab room capacity + strict no-consecutive-theory rule
    result, fail_reason = _solve_once(
        classes, groups, faculty_list, external_duties,
        settings, settings.computer_lab_rooms, time_limit_sec,
        no_consec_theory_hard=True,
    )

    # Second attempt: keep lab room limit, soften consecutive-theory rule to heavy penalty (500)
    if result is None:
        result, fail_reason = _solve_once(
            classes, groups, faculty_list, external_duties,
            settings, settings.computer_lab_rooms, time_limit_sec,
            no_consec_theory_hard=False,
        )
        if result is not None:
            warnings.append(
                "Tight fixed slots required softening the no-consecutive-theory rule to a high-priority preference."
            )

    # Diagnostic fallback: if lab room limit caused infeasibility, check minimum labs required
    if result is None:
        relaxed, _ = _solve_once(
            classes, groups, faculty_list, external_duties,
            settings, None, time_limit_sec,
            no_consec_theory_hard=False,
        )
        if relaxed is not None:
            return {
                "ok": False,
                "error": (
                    f"Infeasible with {settings.computer_lab_rooms} computer lab room(s). "
                    f"A clash-free schedule requires at least {relaxed['max_labs_used']} parallel lab room(s). "
                    "Increase 'Computer Lab Rooms' in Settings and try again."
                ),
                "warnings": warnings,
            }
        return {
            "ok": False,
            "error": f"No clash-free timetable exists ({fail_reason}). Check fixed slots and BCA duties.",
            "warnings": warnings,
        }

    # Add pre-locked fixed slots (External, GE/OE, and Shared Labs) into the complete slot list
    all_slots = list(result["placements"])
    for ac in classes:
        for fs in ac.fixed_slots:
            all_slots.append({
                "class_id": ac.id,
                "day_order": fs.day_order,
                "hour_slot": fs.hour_slot,
                "subject_label": fs.subject_label,
                "faculty_initials": "+".join(fs.staff_initials_list()),
                "is_fixed": True,
                "is_lab": fs.is_lab_slot,
                "allocation_id": None,
            })

    run_id = None
    if save_run:
        run = TimetableRun(
            academic_year=academic_year,
            semester_type=semester_type,
            name=run_name or f"AI Schedule ({academic_year} {semester_type})",
            solver_status=result["status"],
            is_published=False,
        )
        db.session.add(run)
        db.session.flush()
        for s in all_slots:
            db.session.add(TimetableSlot(run_id=run.id, **s))
        db.session.commit()
        run_id = run.id

    elapsed = round(time.time() - t0, 2)
    return {
        "ok": True,
        "run_id": run_id,
        "status": result["status"],
        "solve_time_sec": elapsed,
        "warnings": warnings,
        "stats": {
            "classes": len(classes),
            "slots_filled": len(all_slots),
            "max_parallel_labs_used": result["max_labs_used"],
            "lab_room_limit": settings.computer_lab_rooms,
        },
    }


def _allowed_lab_starts(block_len: int) -> list[int]:
    """
    0-indexed hour slots: 0=Hr1, 1=Hr2, 2=Hr3, [BREAK], 3=Hr4, 4=Hr5.
    - 2-hr labs: Hr 4-5 (start=3) preferred, Hr 1-2 (start=0) fallback.
    - 3-hr labs: Hr 1-3 (start=0) or Hr 3-5 (start=2) only.
    """
    if block_len == 2:
        return [3, 0]
    if block_len == 3:
        return [0, 2]
    return list(range(5 - block_len + 1))

def _is_soft_skill(subject_label: str) -> bool:
    lbl = (subject_label or "").strip().lower()
    compact = "".join(ch for ch in lbl if ch.isalnum())
    return "softskill" in compact or compact in {"ss", "sskill"}