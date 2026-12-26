import re
import pdfplumber

DAY_MAP = {"A": 0, "B": 1, "C": 2, "D": 3, "E": 4, "F": 5}
DAY_LABELS = ["A", "B", "C", "D", "E", "F"]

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


def _normalize_year(text: str) -> tuple[str, int] | None:
    """Maps a row's year token to (program_type, year_of_study)."""
    t = re.sub(r"[^A-Za-z0-9 ]", "", (text or "")).strip().upper()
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


def _classify_fixed_cell(raw_cell: str) -> tuple[str, bool] | None:
    """
    Returns (clean_label, needs_dept_faculty) if the cell is a college-wide fixed slot,
    or None if it is a regular department-specific subject.
    """
    text = re.sub(r"\s+", " ", (raw_cell or "")).strip()
    if not text or text in {"-", "–"}:
        return None

    # Strip trailing staff initials like "GE-TQM/KB" or "OE / LP"
    base = text.split("/", 1)[0].strip()

    # 1. Check GE / OE fixed slots (require department faculty allotment)
    m_elec = DEPT_FIXED_ELECTIVE_RE.search(base)
    if m_elec:
        lbl = m_elec.group(1).strip().upper()
        if lbl.startswith("GENERIC"):
            lbl = "GE"
        elif lbl.startswith("OPEN"):
            lbl = "OE"
        return (lbl, True)

    # 2. Check external department common slots (no department faculty)
    for pat, label in EXTERNAL_PATTERNS:
        if pat.search(text):
            return (label, False)

    return None


def parse_other_dept_timetable_pdf(pdf_path: str) -> dict:
    """
    Scans another department's Shift II timetable PDF and extracts common fixed slots
    grouped by cohort (I UG, II UG, III UG, I PG, II PG).
    """
    # Deduplicated map: (program_type, year_of_study, day_order, hour_slot) -> slot dict
    detected = {}
    pages_scanned = 0

    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            page_text = page.extract_text() or ""
            # Skip individual faculty timetable pages
            if re.search(r"INDIVIDUAL\s+FACULTY", page_text, re.I):
                continue

            pages_scanned += 1
            is_pg_page = bool(re.search(r"\bM\.?\s*(COM|SC|A)\b|I\s*PG|II\s*PG", page_text, re.I))

            for tbl in (page.extract_tables() or []):
                if not tbl or len(tbl) < 2:
                    continue
                header = " ".join((c or "").upper() for c in tbl[0])
                if "HOUR 1" not in header or "HOUR 5" not in header:
                    continue

                # Locate the 5 hour columns from the header row
                hour_cols = []
                for idx, cell in enumerate(tbl[0]):
                    if re.search(r"HOUR\s*[1-5]", (cell or ""), re.I):
                        hour_cols.append(idx)
                if len(hour_cols) != 5:
                    continue

                current_day = None
                for row in tbl[1:]:
                    if not row or len(row) <= max(hour_cols):
                        continue

                    day_cell = (row[0] or "").strip().upper()
                    year_cell = (row[1] or "").strip() if len(row) > 1 else ""

                    # Handle single or multi-line Day cells (e.g. "D\nE")
                    day_tokens = [t.strip() for t in re.split(r"[\n\s]+", day_cell) if t.strip() in DAY_MAP]
                    if len(day_tokens) == 1:
                        current_day = DAY_MAP[day_tokens[0]]

                    year_lines = [y.strip() for y in year_cell.split("\n") if _normalize_year(y)]
                    if not year_lines:
                        continue

                    # Expand merged multi-row PDF blocks line-by-line
                    hour_lines = [
                        [(row[col] or "").split("\n")[i].strip() if i < len((row[col] or "").split("\n")) else ""
                         for col in hour_cols]
                        for i in range(len(year_lines))
                    ]

                    for idx, yr_str in enumerate(year_lines):
                        yr_info = _normalize_year(yr_str)
                        if not yr_info:
                            continue
                        ptype, yr_num = yr_info
                        if is_pg_page and "PG" not in yr_str.upper() and yr_num <= 2:
                            ptype = "PG"

                        # Resolve day for multi-day merged rows
                        if len(day_tokens) > 1 and idx < len(day_tokens):
                            day_idx = DAY_MAP[day_tokens[idx]]
                        else:
                            day_idx = current_day

                        if day_idx is None:
                            continue

                        for h_zero, cell_val in enumerate(hour_lines[idx]):
                            found = _classify_fixed_cell(cell_val)
                            if not found:
                                continue
                            label, needs_faculty = found
                            key = (ptype, yr_num, day_idx, h_zero + 1)
                            # Prefer keeping elective labels if detected
                            if key not in detected or needs_faculty:
                                detected[key] = {
                                    "program_type": ptype,
                                    "year_of_study": yr_num,
                                    "cohort_label": f"{['', 'I', 'II', 'III'][yr_num]} {'PG' if ptype == 'PG' else 'UG'}",
                                    "day_order": day_idx,
                                    "day_label": DAY_LABELS[day_idx],
                                    "hour_slot": h_zero + 1,
                                    "subject_label": label,
                                    "needs_dept_faculty": needs_faculty,
                                }

    slots = sorted(
        detected.values(),
        key=lambda s: (s["program_type"] != "UG", s["year_of_study"], s["day_order"], s["hour_slot"]),
    )
    return {
        "pages_scanned": pages_scanned,
        "slots": slots,
        "external_count": sum(1 for s in slots if not s["needs_dept_faculty"]),
        "elective_count": sum(1 for s in slots if s["needs_dept_faculty"]),
    }