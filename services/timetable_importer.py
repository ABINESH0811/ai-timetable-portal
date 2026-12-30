import re
import pdfplumber

DAY_MAP = {"A": 0, "B": 1, "C": 2, "D": 3, "E": 4, "F": 5}
DAY_LABELS = ["A", "B", "C", "D", "E", "F"]

# Normalize occasional Cyrillic lookalike letters in exported Word PDFs (e.g. "B.Com. (C.A.) – В")
HOMOGLYPH_MAP = str.maketrans({
    "\u0410": "A", "\u0412": "B", "\u0421": "C", "\u0415": "E",
    "\u041d": "H", "\u041a": "K", "\u041c": "M", "\u041e": "O",
    "\u0420": "P", "\u0422": "T", "\u0425": "X",
})

EXTERNAL_PATTERNS = [
    (re.compile(r"\btamil\b", re.I), "Tamil"),
    (re.compile(r"\benglish\b", re.I), "English"),
    (re.compile(r"\ballied\s*math|\bmath|\bstat", re.I), "Allied Maths"),
    (re.compile(r"\bevs\b|environ", re.I), "EVS"),
    (re.compile(r"\bhe\b|human\s*excel|value\s*ed", re.I), "HE"),
    (re.compile(r"religion|ethics", re.I), "Religion / Ethics"),
]

DEPT_FIXED_ELECTIVE_RE = re.compile(
    r"^\s*(GE(?:[\s\-][A-Za-z0-9]+)?|OE(?:[\s\-][A-Za-z0-9]+)?|Generic\s+Elective|Open\s+Elective|NME)\b",
    re.I,
)

LAB_RE = re.compile(r"\bLAB\b|LAB[\s\-_]+[A-Za-z0-9]+|\bPRACTICAL\b", re.I)

# Matches a wrapped staff-initials line like "FM/VF", "RA / GS", or "LP/SV"
STAFF_LINE_RE = re.compile(r"^[A-Z]{2,4}\s*/\s*[A-Z]{2,4}$")
# Matches trailing "LEAD/ASSIST" after whitespace at end of a lab cell
TRAILING_STAFF_PAIR_RE = re.compile(r"\s+([A-Z]{2,4})\s*/\s*([A-Z]{2,4})\s*$")
# Matches trailing "/ STAFF" at end of a cell
TRAILING_SINGLE_STAFF_RE = re.compile(r"/\s*([A-Z]{2,4})\s*$")


def _clean_homoglyphs(text: str) -> str:
    return (text or "").translate(HOMOGLYPH_MAP)


def _detect_page_section(page_text: str, is_pg_page: bool) -> str:
    """Extracts section letter ('A', 'B', 'C', ...) from page heading for UG sheets."""
    if is_pg_page:
        return ""
    norm = _clean_homoglyphs(page_text)
    # Match e.g. "B.Com. (C.A.) – A", "B.Com (CA) - B", "B.Com. (C.A.) – C (I & II Year)"
    m = re.search(r"B\.?\s*COM\.?\s*(?:\(?\s*C\.?\s*A\.?\s*\)?)?\s*[–—\-]\s*([A-F])\b", norm, re.I)
    if m:
        return m.group(1).upper()
    m2 = re.search(r"\bSEC(?:TION)?\s*[:\-–—]?\s*([A-F])\b", norm, re.I)
    if m2:
        return m2.group(1).upper()
    return ""


def _normalize_year(text: str) -> tuple[str, int] | None:
    """Maps a row's year token to (program_type, year_of_study)."""
    t = re.sub(r"[^A-Za-z0-9 ]", "", _clean_homoglyphs(text)).strip().upper()
    if t in {"I PG", "IPG", "1 PG", "PG I"}:
        return ("PG", 1)
    if t in {"II PG", "IIPG", "2 PG", "PG II"}:
        return ("PG", 2)
    if t in {"III", "3", "III UG"}:
        return ("UG", 3)
    if t in {"II", "2", "II UG"}:
        return ("UG", 2)
    if t in {"I", "1", "I UG"}:
        return ("UG", 1)
    return None


def _group_cell_lines(raw_cell: str, expected_rows: int) -> list[str]:
    """
    Merges wrapped 2-line PDF cell entries (like 'LAB-Excel\\nSV/JP' or 'Allied\\nMaths')
    so each logical entry aligns with its corresponding year row.
    """
    raw_lines = [ln.strip() for ln in (raw_cell or "").split("\n") if ln.strip()]
    if not raw_lines:
        return [""] * expected_rows

    if expected_rows == 1:
        return [" ".join(raw_lines)]

    merged = []
    for ln in raw_lines:
        if merged and (
            STAFF_LINE_RE.match(ln)
            or (ln.lower() in {"maths", "math", "lab"} and merged[-1].lower().endswith(("allied", "tally", "spss", "python", "excel")))
        ):
            merged[-1] = f"{merged[-1]} {ln}"
        else:
            merged.append(ln)

    while len(merged) < expected_rows:
        merged.append("")
    return merged[:expected_rows]


def _classify_fixed_cell(raw_cell: str) -> dict | None:
    """
    Classifies a timetable cell into:
      - slot_type='elective' (GE / OE)
      - slot_type='lab'      (LAB-C, LAB-R, LAB-Excel, Tally LAB, LAB-Python, SPSS LAB, ...)
      - slot_type='external' (Tamil, English, Allied Maths, EVS, HE, Religion / Ethics)
    Returns None for regular department theory subjects.
    """
    text = re.sub(r"\s+", " ", _clean_homoglyphs(raw_cell)).strip()
    if not text or text in {"-", "–", "—"}:
        return None

    # 1. GE / OE fixed slots (require department faculty allotment)
    base = text.split("/", 1)[0].strip()
    m_elec = DEPT_FIXED_ELECTIVE_RE.search(base)
    if m_elec:
        lbl = m_elec.group(1).strip().upper()
        if lbl.startswith("GENERIC"):
            lbl = "GE"
        elif lbl.startswith("OPEN"):
            lbl = "OE"
        m_staff = TRAILING_SINGLE_STAFF_RE.search(text)
        return {
            "subject_label": lbl,
            "slot_type": "elective",
            "is_lab": False,
            "needs_dept_faculty": True,
            "lead_initials": m_staff.group(1).upper() if m_staff else "",
            "assist_initials": "",
        }

    # 2. Shared Lab slots (fixed by lab incharges, with optional Lead / Assist initials)
    if LAB_RE.search(text):
        lead_ini = ""
        assist_ini = ""
        clean_lbl = text

        m_pair = TRAILING_STAFF_PAIR_RE.search(text)
        if m_pair:
            lead_ini = m_pair.group(1).upper()
            assist_ini = m_pair.group(2).upper()
            clean_lbl = text[:m_pair.start()].strip(" -/")
        else:
            m_single = TRAILING_SINGLE_STAFF_RE.search(text)
            if m_single:
                lead_ini = m_single.group(1).upper()
                clean_lbl = text[:m_single.start()].strip(" -/")

        return {
            "subject_label": clean_lbl or text,
            "slot_type": "lab",
            "is_lab": True,
            "needs_dept_faculty": True,
            "lead_initials": lead_ini,
            "assist_initials": assist_ini,
        }

    # 3. External department common slots (no department faculty)
    for pat, label in EXTERNAL_PATTERNS:
        if pat.search(text):
            return {
                "subject_label": label,
                "slot_type": "external",
                "is_lab": False,
                "needs_dept_faculty": False,
                "lead_initials": "",
                "assist_initials": "",
            }

    return None


def _extract_day_tokens(day_cell: str) -> list[str]:
    clean = _clean_homoglyphs(day_cell).upper()
    return [t.strip() for t in re.split(r"[\n\s]+", clean) if t.strip() in DAY_MAP]


def parse_other_dept_timetable_pdf(pdf_path: str) -> dict:
    """
    Scans a Shift II timetable PDF (department master or lab incharge schedule) and
    extracts fixed Lab slots, External slots, and GE/OE elective slots.
    """
    detected = {}
    pages_scanned = 0

    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            page_text = _clean_homoglyphs(page.extract_text() or "")
            # Skip individual faculty timetable pages
            if re.search(r"INDIVIDUAL\s+FACULTY", page_text, re.I):
                continue

            pages_scanned += 1
            is_pg_page = bool(re.search(r"\bM\.?\s*(COM|SC|A)\b|I\s*PG|II\s*PG", page_text, re.I))
            page_section = _detect_page_section(page_text, is_pg_page)

            for tbl in (page.extract_tables() or []):
                if not tbl or len(tbl) < 2:
                    continue
                header = " ".join((c or "").upper() for c in tbl[0])
                if "HOUR 1" not in header or "HOUR 5" not in header:
                    continue

                hour_cols = []
                for idx, cell in enumerate(tbl[0]):
                    if re.search(r"HOUR\s*[1-5]", (cell or ""), re.I):
                        hour_cols.append(idx)
                if len(hour_cols) != 5:
                    continue

                data_rows = tbl[1:]
                current_day = None
                seen_years_in_day = set()

                for r_idx, row in enumerate(data_rows):
                    if not row or len(row) <= max(hour_cols):
                        continue

                    day_tokens = _extract_day_tokens(row[0] or "")
                    year_cell = (row[1] or "").strip() if len(row) > 1 else ""
                    year_lines = [y.strip() for y in year_cell.split("\n") if _normalize_year(y)]

                    if len(day_tokens) == 1:
                        new_day = DAY_MAP[day_tokens[0]]
                        if new_day != current_day:
                            current_day = new_day
                            seen_years_in_day = set()

                    # Row only holds a vertically-centered Day letter (e.g. Sec C & M.Com)
                    if not year_lines:
                        continue

                    # If Year I / I PG starts with blank day cell, peek ahead for centered Day label
                    first_yr = _normalize_year(year_lines[0])
                    if not day_tokens and first_yr and first_yr[1] == 1:
                        for look_i in range(r_idx + 1, min(r_idx + 4, len(data_rows))):
                            nxt = data_rows[look_i]
                            if not nxt:
                                continue
                            nxt_days = _extract_day_tokens(nxt[0] or "")
                            nxt_yrs = [y.strip() for y in (nxt[1] or "").split("\n") if _normalize_year(y)]
                            if nxt_days:
                                current_day = DAY_MAP[nxt_days[0]]
                                seen_years_in_day = set()
                                break
                            if nxt_yrs and _normalize_year(nxt_yrs[0])[1] == 1:
                                break

                    # Align multi-line hour cells with year_lines
                    col_grouped = [
                        _group_cell_lines(row[col] or "", len(year_lines))
                        for col in hour_cols
                    ]

                    # Resolve day per line when multiple days are merged (e.g. "D\nE")
                    day_ptr = 0
                    prev_yr_num = None

                    for idx, yr_str in enumerate(year_lines):
                        yr_info = _normalize_year(yr_str)
                        if not yr_info:
                            continue
                        ptype, yr_num = yr_info
                        if is_pg_page and "PG" not in yr_str.upper() and yr_num <= 2:
                            ptype = "PG"

                        if len(day_tokens) > 1:
                            if prev_yr_num is not None and yr_num <= prev_yr_num and day_ptr + 1 < len(day_tokens):
                                day_ptr += 1
                                seen_years_in_day = set()
                            day_idx = DAY_MAP[day_tokens[day_ptr]]
                            current_day = day_idx
                        else:
                            day_idx = current_day

                        prev_yr_num = yr_num
                        if day_idx is None:
                            continue

                        # Fix PDF typo where Day A lists "II" twice (second "II" is III UG)
                        if ptype == "UG" and yr_num == 2 and (ptype, 2) in seen_years_in_day:
                            yr_num = 3
                        seen_years_in_day.add((ptype, yr_num))

                        for h_zero in range(5):
                            cell_val = col_grouped[h_zero][idx]
                            found = _classify_fixed_cell(cell_val)
                            if not found:
                                continue

                            # Labs are section-specific; external & GE/OE can be deduplicated by cohort
                            sec_key = page_section if found["is_lab"] else ""
                            key = (ptype, yr_num, sec_key, day_idx, h_zero + 1, found["slot_type"])

                            cohort_base = f"{['', 'I', 'II', 'III'][yr_num]} {'PG' if ptype == 'PG' else 'UG'}"
                            cohort_label = f"{cohort_base} {sec_key}".strip()

                            if key not in detected or found["lead_initials"]:
                                detected[key] = {
                                    "program_type": ptype,
                                    "year_of_study": yr_num,
                                    "section": sec_key,
                                    "cohort_label": cohort_label,
                                    "day_order": day_idx,
                                    "day_label": DAY_LABELS[day_idx],
                                    "hour_slot": h_zero + 1,
                                    "subject_label": found["subject_label"],
                                    "slot_type": found["slot_type"],
                                    "is_lab": found["is_lab"],
                                    "needs_dept_faculty": found["needs_dept_faculty"],
                                    "lead_initials": found["lead_initials"],
                                    "assist_initials": found["assist_initials"],
                                }

    type_rank = {"lab": 0, "elective": 1, "external": 2}
    slots = sorted(
        detected.values(),
        key=lambda s: (
            type_rank.get(s["slot_type"], 9),
            s["program_type"] != "UG",
            s["year_of_study"],
            s["section"],
            s["day_order"],
            s["hour_slot"],
        ),
    )
    return {
        "pages_scanned": pages_scanned,
        "slots": slots,
        "lab_count": sum(1 for s in slots if s["is_lab"]),
        "external_count": sum(1 for s in slots if s["slot_type"] == "external"),
        "elective_count": sum(1 for s in slots if s["slot_type"] == "elective"),
    }

def _classify_any_cell(raw_cell: str) -> dict | None:
    """
    Classifies ANY timetable cell: fixed (external / GE-OE / lab) OR regular
    department theory (single staff like 'F.AC/ASR' or paired staff like 'DSE-4 NM/NS').
    """
    fixed = _classify_fixed_cell(raw_cell)
    if fixed:
        return fixed

    text = re.sub(r"\s+", " ", _clean_homoglyphs(raw_cell)).strip()
    if not text or text in {"-", "–", "—"}:
        return None

    lead_ini = ""
    assist_ini = ""
    clean_lbl = text

    m_pair = TRAILING_STAFF_PAIR_RE.search(text)
    if m_pair and text[:m_pair.start()].strip():
        lead_ini = m_pair.group(1).upper()
        assist_ini = m_pair.group(2).upper()
        clean_lbl = text[:m_pair.start()].strip(" -/")
    else:
        m_single = TRAILING_SINGLE_STAFF_RE.search(text)
        if m_single and text[:m_single.start()].strip():
            lead_ini = m_single.group(1).upper()
            clean_lbl = text[:m_single.start()].strip(" -/")

    return {
        "subject_label": clean_lbl or text,
        "slot_type": "theory",
        "is_lab": False,
        "needs_dept_faculty": True,
        "lead_initials": lead_ini,
        "assist_initials": assist_ini,
    }


def parse_full_department_timetable_pdf(pdf_path: str) -> dict:
    """
    Scans a full department Shift II timetable PDF and extracts every period
    (all 30 hours per class: Theory, Labs, GE/OE, and External) per section
    for manual review and direct import into an editable TimetableRun.
    """
    detected = {}
    pages_scanned = 0

    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            page_text = _clean_homoglyphs(page.extract_text() or "")
            if re.search(r"INDIVIDUAL\s+FACULTY", page_text, re.I):
                continue

            pages_scanned += 1
            is_pg_page = bool(re.search(r"\bM\.?\s*(COM|SC|A)\b|I\s*PG|II\s*PG", page_text, re.I))
            page_section = _detect_page_section(page_text, is_pg_page)

            for tbl in (page.extract_tables() or []):
                if not tbl or len(tbl) < 2:
                    continue
                header = " ".join((c or "").upper() for c in tbl[0])
                if "HOUR 1" not in header or "HOUR 5" not in header:
                    continue

                hour_cols = [
                    idx for idx, cell in enumerate(tbl[0])
                    if re.search(r"HOUR\s*[1-5]", (cell or ""), re.I)
                ]
                if len(hour_cols) != 5:
                    continue

                data_rows = tbl[1:]
                current_day = None
                seen_years_in_day = set()

                for r_idx, row in enumerate(data_rows):
                    if not row or len(row) <= max(hour_cols):
                        continue

                    day_tokens = _extract_day_tokens(row[0] or "")
                    year_cell = (row[1] or "").strip() if len(row) > 1 else ""
                    year_lines = [y.strip() for y in year_cell.split("\n") if _normalize_year(y)]

                    if len(day_tokens) == 1:
                        new_day = DAY_MAP[day_tokens[0]]
                        if new_day != current_day:
                            current_day = new_day
                            seen_years_in_day = set()

                    if not year_lines:
                        continue

                    first_yr = _normalize_year(year_lines[0])
                    if not day_tokens and first_yr and first_yr[1] == 1:
                        for look_i in range(r_idx + 1, min(r_idx + 4, len(data_rows))):
                            nxt = data_rows[look_i]
                            if not nxt:
                                continue
                            nxt_days = _extract_day_tokens(nxt[0] or "")
                            nxt_yrs = [y.strip() for y in (nxt[1] or "").split("\n") if _normalize_year(y)]
                            if nxt_days:
                                current_day = DAY_MAP[nxt_days[0]]
                                seen_years_in_day = set()
                                break
                            if nxt_yrs and _normalize_year(nxt_yrs[0])[1] == 1:
                                break

                    col_grouped = [
                        _group_cell_lines(row[col] or "", len(year_lines))
                        for col in hour_cols
                    ]

                    day_ptr = 0
                    prev_yr_num = None

                    for idx, yr_str in enumerate(year_lines):
                        yr_info = _normalize_year(yr_str)
                        if not yr_info:
                            continue
                        ptype, yr_num = yr_info
                        if is_pg_page and "PG" not in yr_str.upper() and yr_num <= 2:
                            ptype = "PG"

                        if len(day_tokens) > 1:
                            if prev_yr_num is not None and yr_num <= prev_yr_num and day_ptr + 1 < len(day_tokens):
                                day_ptr += 1
                                seen_years_in_day = set()
                            day_idx = DAY_MAP[day_tokens[day_ptr]]
                            current_day = day_idx
                        else:
                            day_idx = current_day

                        prev_yr_num = yr_num
                        if day_idx is None:
                            continue

                        if ptype == "UG" and yr_num == 2 and (ptype, 2) in seen_years_in_day:
                            yr_num = 3
                        seen_years_in_day.add((ptype, yr_num))

                        cohort_base = f"{['', 'I', 'II', 'III'][yr_num]} {'PG' if ptype == 'PG' else 'UG'}"
                        cohort_label = f"{cohort_base} {page_section}".strip()

                        for h_zero in range(5):
                            cell_val = col_grouped[h_zero][idx]
                            found = _classify_any_cell(cell_val)
                            if not found:
                                continue

                            key = (ptype, yr_num, page_section, day_idx, h_zero + 1)
                            detected[key] = {
                                "program_type": ptype,
                                "year_of_study": yr_num,
                                "section": page_section,
                                "cohort_label": cohort_label,
                                "day_order": day_idx,
                                "day_label": DAY_LABELS[day_idx],
                                "hour_slot": h_zero + 1,
                                "subject_label": found["subject_label"],
                                "slot_type": found["slot_type"],
                                "is_lab": found["is_lab"],
                                "needs_dept_faculty": found["needs_dept_faculty"],
                                "lead_initials": found["lead_initials"],
                                "assist_initials": found["assist_initials"],
                            }

    slots = sorted(
        detected.values(),
        key=lambda s: (
            s["program_type"] != "UG",
            s["year_of_study"],
            s["section"],
            s["day_order"],
            s["hour_slot"],
        ),
    )
    cohorts = sorted(
        {s["cohort_label"] for s in slots},
        key=lambda lbl: ("PG" in lbl, lbl),
    )
    return {
        "pages_scanned": pages_scanned,
        "slots": slots,
        "cohorts": cohorts,
        "theory_count": sum(1 for s in slots if s["slot_type"] == "theory"),
        "lab_count": sum(1 for s in slots if s["is_lab"]),
        "external_count": sum(1 for s in slots if s["slot_type"] == "external"),
        "elective_count": sum(1 for s in slots if s["slot_type"] == "elective"),
    }