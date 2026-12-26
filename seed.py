import re 
from app import app, init_defaults
from models import (
    db, SyllabusVersion, Course, Faculty, FacultyExternalDuty,
    AcademicClass, FixedSlot, CourseAllocation
)

# 15 Faculty members from Shift II 2026-27 Timetable
# Streams & designations are pre-populated from 2026-27 teaching assignments and editable in UI
STAFF_DATA = [
    ("VF",  "Dr. F.X. Virgin Fraga",      "HoD",                 "Commerce", 14),
    ("JP",  "Dr. D. John Prabakaran",     "Associate Professor", "Commerce", 16),
    ("JR",  "Dr. J. Rajees",              "Assistant Professor", "Commerce", 16),
    ("NM",  "Dr. N. Maheswari",           "Associate Professor", "Hybrid",   16),
    ("ASR", "Dr. J. Arputha Sahaya Raj",  "Assistant Professor", "Hybrid",   16),
    ("FM",  "Dr. B. Fathimamary",         "Assistant Professor", "Computer", 16),
    ("RA",  "Dr. R. Arul",                "Assistant Professor", "Hybrid",   16),
    ("SA",  "Dr. S. Arumugam",            "Assistant Professor", "Commerce", 16),
    ("LP",  "Dr. H. Lakshmi Priya",       "Assistant Professor", "Commerce", 16),
    ("SV",  "Dr. Sarlin Venotha",         "Assistant Professor", "Hybrid",   16),
    ("GS",  "Dr. George Stephen",         "Assistant Professor", "Commerce", 16),
    ("NS",  "Ms. N. Sumithra",            "Assistant Professor", "Hybrid",   16),
    ("RJ",  "Mr. J. Renish",              "Assistant Professor", "Computer", 16),
    ("MR",  "Ms. M. Ressmitha",           "Assistant Professor", "Hybrid",   16),
    ("KB",  "Mr. Balasubramanian",        "Assistant Professor", "Computer", 16),
]

# Cross-department BCA duties (Day A=0..F=5, Hour 1..5)
BCA_DUTIES = [
    ("RJ", 0, 2, "BCA Theory (BCA A)"),
    ("RJ", 1, 3, "BCA Lab (BCA A)"),
    ("RJ", 3, 4, "BCA Theory (BCA A)"),
    ("RJ", 3, 5, "BCA Lab (BCA A)"),
    ("RJ", 5, 3, "BCA Theory (BCA A)"),
    ("SA", 1, 3, "BCA Lab (BCA A)"),
    ("JP", 3, 5, "BCA Lab (BCA A)"),
    ("JP", 4, 5, "BCA Lab (BCA A)"),
    ("MR", 0, 1, "BCA Lab (BCA B)"),
    ("MR", 1, 3, "BCA Lab (BCA B)"),
    ("MR", 3, 2, "BCA Theory (BCA B)"),
    ("MR", 4, 1, "BCA Theory (BCA B)"),
    ("MR", 5, 1, "BCA Lab (BCA B)"),
    ("MR", 5, 4, "BCA Theory (BCA B)"),
    ("JR", 0, 1, "BCA Lab (BCA B)"),
    ("JR", 1, 3, "BCA Lab (BCA B)"),
    ("NM", 5, 1, "BCA Lab (BCA B)"),
]

# Programme Pattern course summaries:
# (sem, code, title, acronym, type, hours, credits, stream, is_ext, is_lab, lab_block, is_combined)
SYLLABUS_2023_UG = [
    # Sem 6 (Active for III B.Com CA in 2026-27 Even)
    (6, "23UCC63CC11", "Income Tax Law and Practice",                   "IT",        "CC", 7, 5, "Commerce", False, False, 1, False),
    (6, "23UCC63CC12", "Financial Accounting Package - TallyPrime",     "Tally",     "CC", 3, 2, "Hybrid",   False, False, 1, False),
    (6, "23UCC63CP04", "Core Practical: TallyPrime",                    "Tally LAB", "CP", 4, 3, "Hybrid",   False, True,  2, False),
    (6, "23UCC63ES03", "DSE-3: Investment Mgmt / Advertising",          "DSE-3",     "ES", 5, 3, "Commerce", False, False, 1, True),
    (6, "23UCC63ES04", "DSE-4: Entrepreneurship / Sales Mgmt",          "DSE-4",     "ES", 5, 3, "Commerce", False, False, 1, True),
    (6, "23UCC64EG02", "Generic Elective - 2 (TQM)",                    "GE-TQM",    "EG", 4, 2, "Commerce", False, False, 1, False),
    (6, "23UCC64SE02", "Skill Enhancement Course - 3",                  "SEC",       "SE", 2, 1, "Commerce", False, False, 1, False),
]

SYLLABUS_2025_UG = [
    # Sem 1 (ODD)
    (1, "25UTA11GL01", "General Tamil - 1",                             "Tamil",     "GL", 4, 3, "External", True,  False, 1, False),
    (1, "25UEN12GE01", "General English - 1",                           "English",   "GE", 5, 3, "External", True,  False, 1, False),
    (1, "25UCC13CC01", "Financial Accounting - 1",                      "F.AC",      "CC", 6, 5, "Commerce", False, False, 1, False),
    (1, "25UCC13CC02", "Office Automation",                             "OA",        "CC", 4, 2, "Computer", False, False, 1, False),
    (1, "25UCC13CP01", "Core Practical: Office Automation",             "LAB-OA",    "CP", 3, 2, "Computer", False, True,  3, False),
    (1, "25UCC13AC01", "Business Environment",                          "Bus. Env.", "AC", 6, 4, "Commerce", False, False, 1, False),
    (1, "25UHE14VE01", "Value Education - 1: Essentials of Humanity",   "HE",        "VE", 2, 1, "External", True,  False, 1, False),
    # Sem 2 (EVEN)
    (2, "25UTA21GL02", "General Tamil - 2",                             "Tamil",     "GL", 4, 3, "External", True,  False, 1, False),
    (2, "25UEN22GE02", "General English - 2",                           "English",   "GE", 5, 3, "External", True,  False, 1, False),
    (2, "25UCC23CC03", "Financial Accounting - 2",                      "F.AC",      "CC", 6, 4, "Commerce", False, False, 1, False),
    (2, "25UCC23CC04", "Fundamentals of C Programming",                 "C",         "CC", 3, 2, "Computer", False, False, 1, False),
    (2, "25UCC23CP02", "Core Practical: Programming in C",              "LAB-C",     "CP", 2, 2, "Computer", False, True,  2, False),
    (2, "25UCC23AC02", "Financial Modeling in Excel",                   "Excel",     "AC", 3, 2, "Hybrid",   False, False, 1, False),
    (2, "25UCC23AP01", "Allied Practical: Financial Modeling in Excel", "LAB-Excel", "AP", 3, 2, "Hybrid",   False, True,  3, False),
    (2, "25UHE24AE02", "Environmental Studies",                         "EVS",       "AE", 2, 1, "External", True,  False, 1, False),
    (2, "25UHE24VE02", "Value Education - 2: Human Rights",             "HE",        "VE", 2, 1, "External", True,  False, 1, False),
    # Sem 3 (ODD)
    (3, "25UTA31GL03", "General Tamil - 3",                             "Tamil",     "GL", 4, 3, "External", True,  False, 1, False),
    (3, "25UEN32GE03", "General English - 3",                           "English",   "GE", 5, 3, "External", True,  False, 1, False),
    (3, "25UCC33CC05", "Corporate Accounting",                          "C.AC",      "CC", 6, 4, "Commerce", False, False, 1, False),
    (3, "25UCC33CC06", "Database Management System",                    "DBMS",      "CC", 3, 2, "Computer", False, False, 1, False),
    (3, "25UCC33CP03", "Core Practical: Oracle SQL",                    "LAB-SQL",   "CP", 2, 2, "Computer", False, True,  2, False),
    (3, "25UCC33AO01", "Allied Optional - 1: Business Mathematics",     "Allied Maths","AO",6, 4, "External", True,  False, 1, False),
    (3, "25UHE34VE03", "Value Education - 3: Ethics / Religion",        "Religion / Ethics","VE",2,1,"External",True,False,1,False),
    (3, "25USS34SE01", "Skill Enhancement Course - 1: Soft Skills",     "Soft Skill","SE", 2, 1, "External", True,  False, 1, False),
    # Sem 4 (EVEN)
    (4, "25UTA41GL04", "General Tamil - 4: Business Tamil",             "Tamil",     "GL", 4, 3, "External", True,  False, 1, False),
    (4, "25UEN42GE04", "General English - 4",                           "English",   "GE", 5, 3, "External", True,  False, 1, False),
    (4, "25UCC43CC07", "Management Accounting",                         "M.AC",      "CC", 6, 4, "Commerce", False, False, 1, False),
    (4, "25UCC43CC08", "Big Data Analysis",                             "R",         "CC", 3, 2, "Computer", False, False, 1, False),
    (4, "25UCC43CP04", "Core Practical: Data Analysis using R",         "LAB-R",     "CP", 2, 2, "Computer", False, True,  2, False),
    (4, "25UCC43AO02", "Allied Optional - 2: Business Statistics",      "Allied Maths","AO",6, 4, "External", True,  False, 1, False),
    (4, "25UHE44VE04", "Value Education - 4: Ethics / Religion",        "Religion / Ethics","VE",2,1,"External",True,False,1,False),
    (4, "25UCC44SE02", "Skill Enhancement: Entrepreneurship Dev.",      "ED",        "SE", 2, 1, "Commerce", False, False, 1, False),
    # Sem 5 (ODD)
    (5, "25UCC53CC09", "Cost Accounting",                               "Cost Acc.", "CC", 6, 4, "Commerce", False, False, 1, False),
    (5, "25UCC53CC10", "Python Programming",                            "Python",    "CC", 3, 2, "Computer", False, False, 1, False),
    (5, "25UCC53CP05", "Core Practical: Python Programming",            "LAB-Python","CP", 3, 2, "Computer", False, True,  3, False),
    (5, "25UCC53CC11", "Research Methodology",                          "Res. Meth.","CC", 6, 3, "Commerce", False, False, 1, False),
    (5, "25UCC53ES01", "DSE-1: Accounts Asst / Machine Learning",       "DSE-1",     "ES", 4, 3, "Hybrid",   False, False, 1, True),
    (5, "25UCC53ES02", "DSE-2: HRM / Applications of IoT",              "DSE-2",     "ES", 4, 3, "Hybrid",   False, False, 1, True),
    (5, "25UCC54OE01", "Open Elective - 1: Innovation / AI in HR",      "OE-1",      "OE", 4, 2, "Commerce", False, False, 1, False),
    # Sem 6 (EVEN)
    (6, "25UCC63CC12", "Income Tax Law and Practice",                   "IT",        "CC", 6, 4, "Commerce", False, False, 1, False),
    (6, "25UCC63CC13", "Professional Accounting with TallyPrime",       "Tally",     "CC", 3, 2, "Hybrid",   False, False, 1, False),
    (6, "25UCC63CP06", "Core Practical: TallyPrime",                    "Tally LAB", "CP", 4, 2, "Hybrid",   False, True,  2, False),
    (6, "25UCC63CC14", "Advanced Auditing",                             "Auditing",  "CC", 5, 3, "Commerce", False, False, 1, False),
    (6, "25UCC63ES03", "DSE-3: Investment Mgmt / Business Law",         "DSE-3",     "ES", 4, 3, "Commerce", False, False, 1, True),
    (6, "25UCC63ES04", "DSE-4: AI in Business / TQM",                   "DSE-4",     "ES", 4, 3, "Hybrid",   False, False, 1, True),
    (6, "25UCC64OE02", "Open Elective - 2: Social Media / Banking",     "OE-2",      "OE", 4, 2, "Commerce", False, False, 1, False),
]

SYLLABUS_2025_PG = [
    # Sem 1 (ODD)
    (1, "25PCC1CC01", "Financial Management",                           "FM",        "CC", 6, 5, "Commerce", False, False, 1, False),
    (1, "25PCC1CC02", "Digital Marketing",                              "Dig. Mktg", "CC", 4, 3, "Hybrid",   False, False, 1, False),
    (1, "25PCC1CP01", "Core Practical: Digital Marketing",              "LAB-DM",    "CP", 4, 2, "Hybrid",   False, True,  2, False),
    (1, "25PCC1CC03", "Banking and Insurance",                          "B&I",       "CC", 6, 5, "Commerce", False, False, 1, False),
    (1, "25PCC1ES01", "DSE-1: Software Engg / Strategic HRM",           "DSE-1",     "ES", 4, 3, "Hybrid",   False, False, 1, False),
    (1, "25PCC1AE01", "AEC: Advanced Excel (Practical)",                "LAB-Excel", "AE", 2, 1, "Hybrid",   False, True,  2, False),
    (1, "25PCC1OE01", "OE-1: Financial Planning & Wealth Mgmt",         "OE",        "OE", 4, 2, "Commerce", False, False, 1, False),
    # Sem 2 (EVEN)
    (2, "25PCC2CC04", "Managerial Skills",                              "Mgr. Skills","CC",5, 3, "Commerce", False, False, 1, False),
    (2, "25PCC2CC05", "Cost Accounting Techniques",                     "Cost Acc.", "CC", 6, 5, "Commerce", False, False, 1, False),
    (2, "25PCC2CC06", "Operations Research",                            "OR",        "CC", 5, 3, "Commerce", False, False, 1, False),
    (2, "25PCC2CC07", "Python Programming",                             "Python",    "CC", 3, 3, "Computer", False, False, 1, False),
    (2, "25PCC2CP02", "Core Practical: Python Programming",             "LAB-Python","CP", 3, 2, "Computer", False, True,  3, False),
    (2, "25PCC2OE02", "OE-2: Behavioural Dynamics & Psychology",        "OE",        "OE", 4, 2, "Commerce", False, False, 1, False),
    (2, "25PSS2SE01", "Soft Skills",                                    "Soft Skill","SE", 4, 2, "Commerce", False, False, 2, False),
    # Sem 3 (ODD)
    (3, "25PCC3CC08", "Labour Legislations",                            "Lab. Law",  "CC", 5, 4, "Commerce", False, False, 1, False),
    (3, "25PCC3CC09", "Advanced Corporate Accounting",                  "Adv. C.AC", "CC", 6, 4, "Commerce", False, False, 1, False),
    (3, "25PCC3CC10", "Big Data Analysis",                              "Big Data",  "CC", 3, 2, "Computer", False, False, 1, False),
    (3, "25PCC3CP03", "Core Practical: Data Analysis using R",          "LAB-R",     "CP", 3, 2, "Computer", False, True,  3, False),
    (3, "25PCC3CC11", "Organizational Behaviour",                       "OB",        "CC", 5, 4, "Commerce", False, False, 1, False),
    (3, "25PCC3ES02", "DSE-2: Social Entrepreneurship / Data Mining",   "DSE-2",     "ES", 4, 3, "Hybrid",   False, False, 1, False),
    (3, "25SMS3RM01", "Intellectual Property Rights (IPR)",             "IPR",       "RM", 4, 2, "Commerce", False, False, 1, False),
    # Sem 4 (EVEN)
    (4, "25PCC4CC12", "Business Taxation",                              "Bus. Tax",  "CC", 6, 5, "Commerce", False, False, 1, False),
    (4, "25PCC4CC13", "Financial Accounting Package - TallyPrime",      "Tally",     "CC", 4, 3, "Hybrid",   False, False, 1, False),
    (4, "25PCC4CP04", "Core Practical: TallyPrime",                     "Tally LAB", "CP", 4, 2, "Hybrid",   False, True,  2, False),
    (4, "25PCC4CC14", "Research Methodology",                           "Res. Meth.","CC", 3, 2, "Commerce", False, False, 1, False),
    (4, "25PCC4CP05", "Core Practical: Data Analytics Using SPSS",      "SPSS LAB",  "CP", 3, 2, "Hybrid",   False, True,  3, False),
    (4, "25PCC4ES03", "DSE-3: Transformative AI / Business Logistics",  "AI",        "ES", 4, 3, "Computer", False, False, 1, False),
    (4, "25PCC4PW01", "Project",                                        "Project",   "PW", 6, 3, "Commerce", False, False, 1, False),
]

# Real 2026-27 Even Semester timetable cells (for seeding exact FixedSlots & CourseAllocations)
COLLEGE_2026_27_EVEN = {
    "I B.Com CA A":   ("UG", 1, 2, "A", "2025 B.Com CA", ["Tamil|F.AC:ASR|English|LAB-C:FM+VF|LAB-C:FM+LP","C:FM|F.AC:ASR|EVS|Excel:RJ|Tamil","Excel:RJ|English|EVS|F.AC:ASR|F.AC:JR","Tamil|HE|C:FM|English|F.AC:JR","English|HE|LAB-Excel:RJ+JR|LAB-Excel:RJ+LP|LAB-Excel:RJ+ASR","F.AC:JR|Excel:RJ|C:FM|Tamil|English"]),
    "II B.Com CA A":  ("UG", 2, 4, "A", "2025 B.Com CA", ["R:KB|Allied Maths|M.AC:SA|M.AC:SA|Tamil","Tamil|M.AC:SA|English|Allied Maths|ED:NS","LAB-R:KB+VF|LAB-R:KB+SA|English|M.AC:SA|Allied Maths","Religion / Ethics|Tamil|English|R:KB|Allied Maths","Religion / Ethics|Allied Maths|Tamil|M.AC:SA|English","M.AC:SA|Allied Maths|R:KB|ED:NS|English"]),
    "III B.Com CA A": ("UG", 3, 6, "A", "2023 B.Com CA", ["IT:ASR|DSE-4:NM+NS|DSE-3:LP+SV|GE-TQM:KB|Tally:MR","GE-TQM:RJ|IT:JR|DSE-3:LP+SV|Tally LAB:RA+GS|Tally LAB:RA+SV","IT:JR|DSE-4:NM+NS|DSE-3:LP+SV|IT:JR|SEC:NS","IT:ASR|DSE-3:LP+SV|DSE-4:NM+NS|Tally LAB:RA+VF|Tally LAB:RA+FM","DSE-4:NM+NS|DSE-3:LP+SV|Tally:MR|IT:ASR|GE-TQM:KB","GE-TQM:KB|Tally:MR|DSE-4:NM+NS|IT:ASR|SEC:NS"]),
    "I B.Com CA B":   ("UG", 1, 2, "B", "2025 B.Com CA", ["Tamil|F.AC:MR|English|Excel:SV|C:RJ","F.AC:MR|C:RJ|EVS|Excel:SV|Tamil","F.AC:NS|English|EVS|LAB-C:RJ+GS|LAB-C:RJ+SA","Tamil|HE|C:RJ|English|F.AC:MR","English|HE|F.AC:NS|Excel:SV|F.AC:MR","LAB-Excel:SV+JP|LAB-Excel:SV+ASR|LAB-Excel:SV+MR|Tamil|English"]),
    "II B.Com CA B":  ("UG", 2, 4, "B", "2025 B.Com CA", ["R:FM|Allied Maths|English|M.AC:LP|Tamil","Tamil|R:FM|English|Allied Maths|M.AC:LP","M.AC:LP|ED:SV|English|M.AC:LP|Allied Maths","Religion / Ethics|Tamil|English|M.AC:LP|Allied Maths","Religion / Ethics|Allied Maths|Tamil|LAB-R:FM+MR|LAB-R:FM+NM","R:FM|Allied Maths|M.AC:LP|ED:NM|English"]),
    "III B.Com CA B": ("UG", 3, 6, "B", "2023 B.Com CA", ["Tally:SA|DSE-4:NM+NS|DSE-3:LP+SV|GE-TQM:JR|IT:VF","GE-TQM:GS|IT:JP|DSE-3:LP+SV|Tally LAB:SA+JR|Tally LAB:SA+JP","IT:JP|DSE-4:NM+NS|DSE-3:LP+SV|IT:VF|SEC:MR","IT:JP|DSE-3:LP+SV|DSE-4:NM+NS|Tally LAB:SA+JR|Tally LAB:SA+GS","DSE-4:NM+NS|DSE-3:LP+SV|Tally:SA|IT:VF|GE-TQM:JR","GE-TQM:GS|Tally:SA|DSE-4:NM+NS|IT:VF|SEC:MR"]),
    "I B.Com CA C":   ("UG", 1, 2, "C", "2025 B.Com CA", ["Tamil|F.AC:GS|English|LAB-Excel:NS+JP|LAB-Excel:NS+KB","LAB-C:KB+SV|LAB-C:KB+NS|EVS|LAB-Excel:NS+NM|Tamil","F.AC:GS|English|EVS|Excel:NS|F.AC:GS","Tamil|HE|F.AC:GS|English|C:KB","English|HE|C:KB|Excel:NS|F.AC:GS","Excel:NS|C:KB|F.AC:GS|Tamil|English"]),
    "II B.Com CA C":  ("UG", 2, 4, "C", "2025 B.Com CA", ["M.AC:GS|Allied Maths|R:KB|English|Tamil","Tamil|M.AC:GS|English|Allied Maths|R:KB","ED:MR|M.AC:RA|LAB-R:KB+GS|LAB-R:KB+RA|Allied Maths","Religion / Ethics|Tamil|English|M.AC:GS|Allied Maths","Religion / Ethics|Allied Maths|Tamil|M.AC:GS|English","ED:LP|Allied Maths|M.AC:RA|R:KB|English"]),
    "I M.Com CA":     ("PG", 1, 2, "A", "2025 M.Com CA", ["Soft Skill:RA|Soft Skill:RA|Cost Acc.:VF|Mgr. Skills:RA|OR:SV","OE:LP|Mgr. Skills:RA|Python:FM|Cost Acc.:JP|OR:NM","OE:RA|Cost Acc.:VF|LAB-Python:FM+JP|LAB-Python:FM+JP|LAB-Python:FM+NM","Soft Skill:NM|Soft Skill:NM|Mgr. Skills:RA|Cost Acc.:JP|OR:SV","OE:LP|Python:FM|Cost Acc.:JP|OR:NM|Mgr. Skills:SA","OE:RA|OR:NM|Cost Acc.:JP|Python:FM|Mgr. Skills:SA"]),
    "II M.Com CA":    ("PG", 2, 4, "A", "2025 M.Com CA", ["Project:JP|Bus. Tax:JP|AI:NM|Project:ASR|Tally:ASR","Project:JR|Project:VF|AI:GS|Tally:ASR|Bus. Tax:VF","Tally LAB:ASR+NM|Tally LAB:ASR+LP|Res. Meth.:JR|AI:NM|Bus. Tax:VF","Res. Meth.:JR|Project:FM|Bus. Tax:VF|Tally LAB:ASR+SV|Tally LAB:ASR+LP","Bus. Tax:JP|Tally:ASR|SPSS LAB:RA+VF|SPSS LAB:RA+JR|SPSS LAB:RA+SV","Tally:ASR|Bus. Tax:JP|Res. Meth.:JR|Project:RA|AI:GS"]),
}


def infer_stream_from_label(label: str) -> str:
    low = label.lower()
    if any(k in low for k in ["tally", "excel", "spss"]):
        return "Hybrid"
    if any(k in low for k in ["lab-c", "lab-r", "lab-python", "python", "ai"]) or low in {"c", "r"}:
        return "Computer"
    return "Commerce"


def run_seed():
    with app.app_context():
        db.drop_all()
        db.create_all()
        init_defaults()

        # 1. Seed Faculty
        fac_map = {}
        for initials, name, desig, stream, max_h in STAFF_DATA:
            f = Faculty(initials=initials, name=name, designation=desig, stream=stream, max_hours=max_h)
            db.session.add(f)
            fac_map[initials] = f
        db.session.flush()

        # 2. Seed BCA External Duties
        for initials, day_order, hour_slot, label in BCA_DUTIES:
            db.session.add(FacultyExternalDuty(
                faculty_id=fac_map[initials].id,
                academic_year="2026-27",
                semester_type="EVEN",
                day_order=day_order,
                hour_slot=hour_slot,
                label=label,
            ))

        # 3. Seed Syllabi (2023 UG, 2025 UG, 2025 PG)
        syl_map = {}
        for name, ptype, year, items in [
            ("2023 B.Com CA", "UG", 2023, SYLLABUS_2023_UG),
            ("2025 B.Com CA", "UG", 2025, SYLLABUS_2025_UG),
            ("2025 M.Com CA", "PG", 2025, SYLLABUS_2025_PG),
        ]:
            sv = SyllabusVersion(name=name, program_type=ptype, revision_year=year)
            db.session.add(sv)
            db.session.flush()
            syl_map[name] = sv
            for row in items:
                db.session.add(Course(
                    syllabus_version_id=sv.id,
                    semester=row[0], course_code=row[1], title=row[2], acronym=row[3],
                    course_type=row[4], hours_per_week=row[5], credits=row[6],
                    stream=row[7], is_external=row[8], is_lab=row[9],
                    lab_block_size=row[10], is_combined=row[11],
                ))

        # 4. Seed 10 Active 2026-27 Even Classes + FixedSlots + CourseAllocations
        for display_name, (ptype, yr, sem, sec, syl_name, day_rows) in COLLEGE_2026_27_EVEN.items():
            ac = AcademicClass(
                academic_year="2026-27",
                semester_type="EVEN",
                program_type=ptype,
                year_of_study=yr,
                semester_number=sem,
                section=sec,
                display_name=display_name,
                syllabus_version_id=syl_map[syl_name].id,
            )
            db.session.add(ac)
            db.session.flush()

            # Parse 6x5 grid into FixedSlots and grouped CourseAllocations
            alloc_counts = {}
            for d, row_str in enumerate(day_rows):
                cells = row_str.split("|")
                h = 0
                while h < 5:
                    cell = cells[h]
                    if ":" not in cell:
                        # External department fixed slot
                        db.session.add(FixedSlot(
                            class_id=ac.id, day_order=d, hour_slot=h + 1, subject_label=cell
                        ))
                        h += 1
                        continue

                    subj, staff_str = cell.split(":", 1)
                    if re.match(r"^(GE|OE)(\b|-)", subj, re.I):
                        lead = staff_str.split("+")[0].strip()
                        db.session.add(FixedSlot(
                            class_id=ac.id,
                            day_order=d,
                            hour_slot=h + 1,
                            subject_label=subj,
                            faculty_id=fac_map[lead].id,
                            stream=infer_stream_from_label(subj),
                        ))
                        h += 1
                        continue
                    is_block = ("lab" in subj.lower()) or ("soft skill" in subj.lower())
                    block_len = 1
                    if is_block:
                        while h + block_len < 5 and cells[h + block_len].startswith(subj + ":"):
                            block_len += 1

                    # Extract lead and per-hour assist initials across the block
                    block_staff = [cells[h + k].split(":", 1)[1] for k in range(block_len)]
                    lead = block_staff[0].split("+")[0].strip()
                    assists = [
                        "+".join(s.split("+")[1:]).strip()
                        for s in block_staff if "+" in s
                    ]
                    assist_str = ",".join(assists) if assists else None
                    combined_grp = f"{subj}-IIIUG" if subj.upper().startswith("DSE") else None

                    key = (subj, lead, assist_str, block_len, "lab" in subj.lower(), combined_grp)
                    alloc_counts[key] = alloc_counts.get(key, 0) + 1
                    h += block_len

            for (subj, lead, assist_str, block_len, is_lab, combined_grp), times in alloc_counts.items():
                db.session.add(CourseAllocation(
                    class_id=ac.id,
                    subject_label=subj,
                    stream=infer_stream_from_label(subj),
                    lead_faculty_id=fac_map[lead].id,
                    assist_faculty_initials=assist_str,
                    times_per_cycle=times,
                    block_size=block_len,
                    is_lab=is_lab,
                    combined_group=combined_grp,
                ))

        db.session.commit()
        print("Seeded successfully:")
        print(f" - Faculty: {Faculty.query.count()}")
        print(f" - BCA External Duties: {FacultyExternalDuty.query.count()}")
        print(f" - Syllabi: {SyllabusVersion.query.count()} ({Course.query.count()} courses)")
        print(f" - Active Classes (2026-27 EVEN): {AcademicClass.query.count()}")
        print(f" - Pre-Locked External Slots: {FixedSlot.query.count()}")
        print(f" - Course Allocations: {CourseAllocation.query.count()}")


if __name__ == "__main__":
    run_seed()