import re
import pdfplumber

# Matches St. Joseph's 10/11-char LOCF course codes (tolerant of minor PDF spacing/0-O typos)
# Examples: 25UCC13CC01, 23UCC63ES03A, 25PCC2CP02, 25UTA11GL01
COURSE_CODE_RE = re.compile(
    r"\b(\d{2})([UP][A-Z]{2})\s*([1-6])([1-5])?([A-Z]{2})(\d{2}|O\d|\dO)([A-C])?\b"
)

# Standard department acronym rules matching SJC Commerce CA timetables
KNOWN_ACRONYMS = [
    ("general tamil", "Tamil"),
    ("business tamil", "Tamil"),
    ("general english", "English"),
    ("english for management", "English"),
    ("elements of mathematics", "Allied Maths"),
    ("business mathematics", "Allied Maths"),
    ("elements of statistics", "Allied Maths"),
    ("business statistics", "Allied Maths"),
    ("environmental studies", "EVS"),
    ("essentials of humanity", "HE"),
    ("fundamentals of human rights", "HE"),
    ("social ethics", "Religion / Ethics"),
    ("religious doctrine", "Religion / Ethics"),
    ("soft skills", "Soft Skill"),
    ("financial accounting - 1", "F.AC"),
    ("financial accounting - 2", "F.AC"),
    ("financial accounting", "F.AC"),
    ("management accounting", "M.AC"),
    ("corporate accounting", "C.AC"),
    ("advanced corporate accounting", "Adv. C.AC"),
    ("cost accounting", "Cost Acc."),
    ("income tax", "IT"),
    ("business taxation", "Bus. Tax"),
    ("financial management", "FM"),
    ("banking and insurance", "B&I"),
    ("managerial skills", "Mgr. Skills"),
    ("operations research", "OR"),
    ("research methodology", "Res. Meth."),
    ("entrepreneurship development", "ED"),
    ("advanced auditing", "Auditing"),
    ("business environment", "Bus. Env."),
    ("modern marketing", "Marketing"),
    ("digital marketing", "Dig. Mktg"),
    ("principles of management", "POM"),
    ("labour legislations", "Lab. Law"),
    ("organizational behaviour", "OB"),
    ("intellectual property rights", "IPR"),
    ("office automation", "OA"),
    ("financial modeling in excel", "Excel"),
    ("advanced excel", "Adv. Excel"),
    ("programming in c++", "C++"),
    ("object oriented programming", "C++"),
    ("programming in c", "C"),
    ("fundamentals of c", "C"),
    ("database management", "DBMS"),
    ("rdbms", "RDBMS"),
    ("oracle sql", "SQL"),
    ("data analysis using r", "R"),
    ("r programming", "R"),
    ("big data analysis", "R"),
    ("python programming", "Python"),
    ("tally", "Tally"),
    ("spss", "SPSS"),
    ("transformative applications of ai", "AI"),
    ("ai in business", "AI-Bus"),
    ("machine learning", "ML"),
    ("internet of things", "IoT"),
    ("applications of iot", "IoT"),
    ("software engineering", "SE"),
    ("data mining", "DM"),
    ("project", "Project"),
]

COMPUTER_KEYWORDS = [
    "programming", "python", "oracle", "sql", "dbms", "rdbms", "database",
    "big data", "data analysis", "data mining", "machine learning",
    "artificial intelligence", "ai ", " ai", "iot", "internet of things",
    "office automation", "software engineering", "cloud computing",
    "information security", "security in information", "orange data",
    "computer", "c++", "using r", "r programming",
]

HYBRID_KEYWORDS = [
    "tally", "excel", "spss", "financial modeling", "business analytics",
    "digital marketing",
]

EXTERNAL_DEPT_CODES = {"UTA", "UFR", "UHI", "USA", "UEN", "UHE", "USS", "UNC", "UAI", "UCW", "PGC", "PCW"}
STOPWORDS = {"of", "and", "in", "for", "with", "using", "to", "the", "a", "an", "on", "by"}


def clean_course_title(raw_title: str) -> str:
    """Removes prefixes like 'Core Course - 1:' and extra whitespace."""
    title = re.sub(r"\s+", " ", (raw_title or "")).strip()
    title = re.sub(r"\*+$", "", title).strip()
    return title


def strip_course_prefix(title: str) -> str:
    """Strips leading label before ':' for cleaner acronym generation."""
    if ":" in title:
        left, right = title.split(":", 1)
        if any(k in left.lower() for k in [
            "core", "allied", "discipline", "open elective", "generic",
            "skill", "value", "ability", "foundation", "self", "common"
        ]):
            return right.strip()
    return title.strip()


def detect_course_type(code: str, title: str) -> str:
    """Extracts standard course type code (CC, CP, AC, AP, AO, ES, OE, GL, GE, VE, AE, SE, PW)."""
    m = COURSE_CODE_RE.search(code)
    if m:
        ct = m.group(5).upper()
        if ct == "A0":
            return "AO"
        if ct == "0E":
            return "OE"
        return ct
    low = title.lower()
    if "practical" in low or "lab" in low:
        return "CP"
    if "discipline specific elective" in low:
        return "ES"
    if "open elective" in low:
        return "OE"
    return "CC"


def classify_stream(code: str, title: str, course_type: str) -> tuple[str, bool]:
    """
    Returns (stream, is_external):
      stream: 'Commerce' | 'Computer' | 'Hybrid' | 'External'
      is_external: True if taught by another department and pre-locked by admin.
    """
    m = COURSE_CODE_RE.search(code)
    dept_code = m.group(2).upper() if m else ""
    low = title.lower()

    # Non-department subjects (Languages, English, Value Ed, EVS, Allied Maths/Stats, NCC)
    if (
        dept_code in EXTERNAL_DEPT_CODES
        or course_type in {"GL", "GE", "VE", "AE", "AO", "OR", "EC"}
        or any(k in low for k in [
            "general tamil", "french", "hindi", "sanskrit", "general english",
            "environmental studies", "value education", "human rights",
            "essentials of humanity", "social ethics", "religious doctrine",
            "elements of mathematics", "business mathematics",
            "elements of statistics", "business statistics",
            "introduction to ncc", "communicative english",
        ])
    ):
        return "External", True

    # Open Electives / Generic Electives taken from other departments vs offered by dept
    if dept_code and dept_code not in {"UCC", "PCC", "PSS", "SMS"}:
        return "External", True

    # Hybrid subjects (overlap Commerce & Computer Applications)
    if any(k in low for k in HYBRID_KEYWORDS):
        return "Hybrid", False

    # Computer / IT subjects
    if course_type in {"CP", "AP", "OP"} or any(k in low for k in COMPUTER_KEYWORDS):
        return "Computer", False

    return "Commerce", False


def generate_acronym(title: str, course_type: str, is_lab: bool) -> str:
    """Generates concise timetable acronyms matching SJC CCA conventions."""
    low = title.lower()

    # Keep DSE numbering explicit (e.g., DSE-3, DSE-4)
    dse_match = re.search(r"discipline\s+specific\s+elective\s*[-–]?\s*(\d)", low)
    if dse_match:
        return f"DSE-{dse_match.group(1)}"

    # Keep Open / Generic Elective tags clear
    if course_type in {"OE", "EG"}:
        short = strip_course_prefix(title)
        words = [w for w in re.findall(r"[A-Za-z]+", short) if w.lower() not in STOPWORDS]
        tag = "".join(w[0].upper() for w in words[:3]) if words else "OE"
        prefix = "GE" if course_type == "EG" else "OE"
        return f"{prefix}-{tag}"

    # Match known department titles
    for keyword, acronym in KNOWN_ACRONYMS:
        if keyword in low:
            if is_lab and not acronym.upper().startswith("LAB") and "LAB" not in acronym.upper():
                if acronym in {"Tally", "SPSS"}:
                    return f"{acronym} LAB"
                return f"LAB-{acronym}"
            return acronym

    # Generic fallback for new 2027 syllabus titles
    clean = strip_course_prefix(title)
    words = [w for w in re.findall(r"[A-Za-z0-9]+", clean) if w.lower() not in STOPWORDS]
    if not words:
        base = course_type
    elif len(words) == 1:
        base = words[0][:8]
    else:
        base = "".join(w[0].upper() for w in words[:4])

    return f"LAB-{base}" if is_lab else base


def parse_syllabus_pdf(pdf_path: str) -> dict:
    """
    Parses an SJC LOCF syllabus PDF and returns metadata + extracted courses.
    Uses individual course specification pages (which have consistent 5-column headers)
    and falls back to Programme Pattern tables when needed.
    """
    revision_year = 2025
    program_type = "UG"
    courses_by_key = {}

    with pdfplumber.open(pdf_path) as pdf:
        # 1. Detect program type and revision year from the first 5 pages
        front_text = "\n".join((pdf.pages[i].extract_text() or "") for i in range(min(5, len(pdf.pages))))
        if re.search(r"M\.?\s*COM|POSTGRADUATE", front_text, re.I):
            program_type = "PG"
        year_match = re.search(r"SYLLABUS\s*(20\d{2})", front_text, re.I)
        if year_match:
            revision_year = int(year_match.group(1))

        # 2. Scan every page for standard course header tables:
        #    [Semester | Course Code | Title of the Course | Hours/Week | Credits]
        for page in pdf.pages:
            tables = page.extract_tables() or []
            for tbl in tables:
                if not tbl or len(tbl) < 2:
                    continue
                header = " ".join((c or "").lower() for c in tbl[0])
                if "course code" in header and ("title" in header or "course" in header) and "credits" in header:
                    for row in tbl[1:]:
                        if not row or len(row) < 4:
                            continue
                        row_text = " ".join((c or "") for c in row)
                        m = COURSE_CODE_RE.search(row_text)
                        if not m:
                            continue

                        raw_code = m.group(0).replace(" ", "")
                        sem = int(m.group(3))

                        # Extract title, hours, and credits cleanly from cells
                        cells = [re.sub(r"\s+", " ", (c or "")).strip() for c in row]
                        code_idx = next((i for i, c in enumerate(cells) if m.group(1) in c and m.group(2) in c), 1)
                        title_candidates = [c for i, c in enumerate(cells) if i > code_idx and len(c) > 3 and not c.isdigit()]
                        title = clean_course_title(title_candidates[0] if title_candidates else raw_code)

                        nums = [int(x) for c in cells[code_idx + 1:] for x in re.findall(r"\b(\d{1,2})\b", c)]
                        hours = nums[0] if len(nums) >= 2 else (nums[0] if nums and "hours" in header else 0)
                        credits = nums[1] if len(nums) >= 2 else (nums[0] if nums else 0)

                        # Sanity check: weekly class hours are between 0 and 10
                        if hours > 10:
                            hours = 0

                        ct = detect_course_type(raw_code, title)
                        is_lab = ct in {"CP", "AP", "OP"} or "practical" in title.lower()
                        stream, is_external = classify_stream(raw_code, title, ct)
                        acronym = generate_acronym(title, ct, is_lab)
                        lab_block = (3 if hours == 3 else 2) if is_lab and hours > 0 else 1
                        is_combined = ct in {"ES"}

                        # Group alternative languages (Tamil/French/Hindi/Sanskrit) & elective options cleanly
                        key = (sem, raw_code)
                        if key not in courses_by_key or courses_by_key[key]["hours_per_week"] == 0:
                            courses_by_key[key] = {
                                "semester": sem,
                                "course_code": raw_code,
                                "title": title,
                                "acronym": acronym,
                                "course_type": ct,
                                "hours_per_week": hours,
                                "credits": credits,
                                "stream": stream,
                                "is_external": is_external,
                                "is_lab": is_lab,
                                "lab_block_size": lab_block,
                                "is_combined": is_combined,
                            }

    courses = sorted(courses_by_key.values(), key=lambda x: (x["semester"], x["course_code"]))
    return {
        "program_type": program_type,
        "revision_year": revision_year,
        "suggested_name": f"{revision_year} {'B.Com CA' if program_type == 'UG' else 'M.Com CA'}",
        "courses": courses,
    }