import io
from collections import defaultdict
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, PageBreak

from models import DepartmentSetting, AcademicClass, Faculty, FacultyExternalDuty, TimetableRun
from services.predictor import analyze_run_workload

DAY_LABELS = ["A", "B", "C", "D", "E", "F"]


def _build_grid_maps(run: TimetableRun):
    """Returns class_grids[class_id][(d, h)] and faculty_grids[initials][(d, h)]."""
    class_grids = defaultdict(dict)
    faculty_grids = defaultdict(lambda: defaultdict(list))

    class_map = {
        ac.id: ac
        for ac in AcademicClass.query.filter_by(
            academic_year=run.academic_year, semester_type=run.semester_type
        ).all()
    }

    for s in run.slots:
        class_grids[s.class_id][(s.day_order, s.hour_slot)] = s
        if s.faculty_initials:
            cls_name = class_map[s.class_id].display_name if s.class_id in class_map else ""
            for ini in [p.strip() for p in s.faculty_initials.split("+") if p.strip()]:
                faculty_grids[ini][(s.day_order, s.hour_slot)].append(
                    f"{s.subject_label}\n({cls_name})"
                )

    duties = FacultyExternalDuty.query.filter_by(
        academic_year=run.academic_year, semester_type=run.semester_type
    ).all()
    for d in duties:
        faculty_grids[d.faculty.initials][(d.day_order, d.hour_slot)].append(d.label)

    return class_grids, faculty_grids


def export_run_pdf(run_id: int) -> io.BytesIO:
    """Builds a print-ready landscape PDF with all Class & Individual Faculty timetables."""
    run = TimetableRun.query.get_or_404(run_id)
    settings = DepartmentSetting.query.first()
    classes = AcademicClass.query.filter_by(
        academic_year=run.academic_year, semester_type=run.semester_type
    ).order_by(AcademicClass.program_type.desc(), AcademicClass.year_of_study, AcademicClass.section).all()
    faculty_list = Faculty.query.filter_by(is_active=True).order_by(Faculty.id).all()

    class_grids, faculty_grids = _build_grid_maps(run)
    staff_legend = " | ".join(f"{f.initials}: {f.name}" for f in faculty_list)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=landscape(A4),
        leftMargin=14 * mm,
        rightMargin=14 * mm,
        topMargin=12 * mm,
        bottomMargin=12 * mm,
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "CollegeTitle", parent=styles["Heading2"], alignment=1,
        fontName="Helvetica-Bold", fontSize=13, spaceAfter=2, textColor=colors.HexColor("#1b365d")
    )
    sub_style = ParagraphStyle(
        "SubTitle", parent=styles["Normal"], alignment=1,
        fontName="Helvetica-Bold", fontSize=10, spaceAfter=4, textColor=colors.HexColor("#334155")
    )
    class_style = ParagraphStyle(
        "ClassTitle", parent=styles["Heading3"], alignment=1,
        fontName="Helvetica-Bold", fontSize=11, spaceAfter=8, textColor=colors.HexColor("#0f172a")
    )
    legend_style = ParagraphStyle(
        "Legend", parent=styles["Normal"], fontSize=8, leading=11,
        spaceBefore=8, textColor=colors.HexColor("#334155")
    )

    story = []
    col_widths = [24 * mm] + [49 * mm] * 5

    # --- Part 1: Class-Wise Timetables ---
    for idx, ac in enumerate(classes):
        story.append(Paragraph(settings.college_name.upper(), title_style))
        story.append(Paragraph(
            f"{settings.shift_label.upper()} / TIME TABLE ({run.academic_year} - {run.semester_type}) — {settings.department_name.upper()}",
            sub_style
        ))
        story.append(Paragraph(f"{ac.display_name} (Semester {ac.semester_number})", class_style))

        rows = [["DAY", "HOUR 1", "HOUR 2", "HOUR 3", "HOUR 4", "HOUR 5"]]
        grid = class_grids.get(ac.id, {})
        cell_styles = []

        for d in range(6):
            row = [DAY_LABELS[d]]
            for h in range(1, 6):
                slot = grid.get((d, h))
                if not slot:
                    row.append("-")
                elif slot.is_fixed:
                    fac_lbl = slot.faculty_initials.replace("+", " / ") if slot.faculty_initials else ""
                    row.append(f"{slot.subject_label}\n{fac_lbl}".strip())
                    cell_styles.append(("BACKGROUND", (h, d + 1), (h, d + 1), colors.HexColor("#fef3c7" if fac_lbl else "#f1f5f9")))
                else:
                    fac_lbl = slot.faculty_initials.replace("+", " / ") if slot.faculty_initials else ""
                    row.append(f"{slot.subject_label}\n{fac_lbl}".strip())
                    if slot.is_lab:
                        cell_styles.append(("BACKGROUND", (h, d + 1), (h, d + 1), colors.HexColor("#e0f2fe")))
            rows.append(row)

        tbl = Table(rows, colWidths=col_widths, rowHeights=[10 * mm] + [18 * mm] * 6)
        base_style = [
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1e3a8a")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("BACKGROUND", (0, 1), (0, -1), colors.HexColor("#eff6ff")),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTNAME", (0, 1), (0, -1), "Helvetica-Bold"),
            ("FONTNAME", (1, 1), (-1, -1), "Helvetica"),
            ("FONTSIZE", (0, 0), (-1, -1), 9),
            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("GRID", (0, 0), (-1, -1), 0.7, colors.HexColor("#94a3b8")),
        ] + cell_styles
        tbl.setStyle(TableStyle(base_style))
        story.append(tbl)
        story.append(Paragraph(f"<b>Staff Initials:</b> {staff_legend}", legend_style))
        story.append(PageBreak())

    # --- Part 2: Individual Faculty Timetables ---
    for idx, f in enumerate(faculty_list):
        story.append(Paragraph(settings.college_name.upper(), title_style))
        story.append(Paragraph(
            f"{settings.shift_label.upper()} / INDIVIDUAL FACULTY TIME TABLE — {run.academic_year} ({run.semester_type})",
            sub_style
        ))
        story.append(Paragraph(
            f"{f.name} ({f.initials}) — {f.designation} | Stream: {f.stream}",
            class_style
        ))

        rows = [["DAY", "HOUR 1", "HOUR 2", "HOUR 3", "HOUR 4", "HOUR 5"]]
        fgrid = faculty_grids.get(f.initials, {})
        cell_styles = []
        total_periods = 0

        for d in range(6):
            row = [DAY_LABELS[d]]
            for h in range(1, 6):
                entries = list(dict.fromkeys(fgrid.get((d, h), [])))
                if not entries:
                    row.append("-")
                else:
                    total_periods += 1
                    txt = "\n".join(entries)
                    row.append(txt)
                    if "lab" in txt.lower():
                        cell_styles.append(("BACKGROUND", (h, d + 1), (h, d + 1), colors.HexColor("#e0f2fe")))
            rows.append(row)

        tbl = Table(rows, colWidths=col_widths, rowHeights=[10 * mm] + [18 * mm] * 6)
        base_style = [
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1e3a8a")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("BACKGROUND", (0, 1), (0, -1), colors.HexColor("#eff6ff")),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTNAME", (0, 1), (0, -1), "Helvetica-Bold"),
            ("FONTNAME", (1, 1), (-1, -1), "Helvetica"),
            ("FONTSIZE", (0, 0), (-1, -1), 8.5),
            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("GRID", (0, 0), (-1, -1), 0.7, colors.HexColor("#94a3b8")),
        ] + cell_styles
        tbl.setStyle(TableStyle(base_style))
        story.append(tbl)
        story.append(Spacer(1, 6 * mm))
        story.append(Paragraph(
            f"<b>Total Assigned Periods per 6-Day Cycle:</b> {total_periods} (Configured Max Cap: {f.max_hours})",
            legend_style
        ))
        if idx < len(faculty_list) - 1:
            story.append(PageBreak())

    doc.build(story)
    buf.seek(0)
    return buf


def export_run_excel(run_id: int) -> io.BytesIO:
    """Builds a 3-sheet Excel workbook: Class Timetables, Faculty Timetables, Workload Audit."""
    run = TimetableRun.query.get_or_404(run_id)
    classes = AcademicClass.query.filter_by(
        academic_year=run.academic_year, semester_type=run.semester_type
    ).order_by(AcademicClass.program_type.desc(), AcademicClass.year_of_study, AcademicClass.section).all()
    faculty_list = Faculty.query.filter_by(is_active=True).order_by(Faculty.id).all()
    class_grids, faculty_grids = _build_grid_maps(run)
    audit = analyze_run_workload(run_id)

    wb = Workbook()
    header_fill = PatternFill("solid", fgColor="1E3A8A")
    sub_fill = PatternFill("solid", fgColor="E2E8F0")
    lab_fill = PatternFill("solid", fgColor="E0F2FE")
    fix_fill = PatternFill("solid", fgColor="F1F5F9")
    white_bold = Font(bold=True, color="FFFFFF")
    dark_bold = Font(bold=True, color="0F172A")
    thin = Side(border_style="thin", color="CBD5E1")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)

    # Sheet 1: Class Timetables
    ws1 = wb.active
    ws1.title = "Class Timetables"
    r = 1
    for ac in classes:
        ws1.cell(r, 1, f"{ac.display_name} (Sem {ac.semester_number})").font = dark_bold
        ws1.merge_cells(start_row=r, start_column=1, end_row=r, end_column=6)
        ws1.cell(r, 1).fill = sub_fill
        r += 1
        for col_i, h in enumerate(["Day", "Hour 1", "Hour 2", "Hour 3", "Hour 4", "Hour 5"], 1):
            c = ws1.cell(r, col_i, h)
            c.fill = header_fill
            c.font = white_bold
            c.alignment = center
            c.border = border
        r += 1
        grid = class_grids.get(ac.id, {})
        for d in range(6):
            c0 = ws1.cell(r, 1, DAY_LABELS[d])
            c0.font = dark_bold
            c0.alignment = center
            c0.border = border
            for h in range(1, 6):
                slot = grid.get((d, h))
                val = "-"
                if slot:
                    val = (
                            f"{slot.subject_label} ({slot.faculty_initials.replace('+', '/')})"
                            if slot.faculty_initials else slot.subject_label
                        )
                cell = ws1.cell(r, h + 1, val)
                cell.alignment = center
                cell.border = border
                if slot and slot.is_fixed:
                    cell.fill = fix_fill
                elif slot and slot.is_lab:
                    cell.fill = lab_fill
            ws1.row_dimensions[r].height = 28
            r += 1
        r += 1

    for col in ["A", "B", "C", "D", "E", "F"]:
        ws1.column_dimensions[col].width = 22 if col != "A" else 10

    # Sheet 2: Faculty Timetables
    ws2 = wb.create_sheet("Faculty Timetables")
    r = 1
    for f in faculty_list:
        ws2.cell(r, 1, f"{f.name} ({f.initials}) — {f.designation} | {f.stream}").font = dark_bold
        ws2.merge_cells(start_row=r, start_column=1, end_row=r, end_column=6)
        ws2.cell(r, 1).fill = sub_fill
        r += 1
        for col_i, h in enumerate(["Day", "Hour 1", "Hour 2", "Hour 3", "Hour 4", "Hour 5"], 1):
            c = ws2.cell(r, col_i, h)
            c.fill = header_fill
            c.font = white_bold
            c.alignment = center
            c.border = border
        r += 1
        fgrid = faculty_grids.get(f.initials, {})
        for d in range(6):
            c0 = ws2.cell(r, 1, DAY_LABELS[d])
            c0.font = dark_bold
            c0.alignment = center
            c0.border = border
            for h in range(1, 6):
                entries = list(dict.fromkeys(fgrid.get((d, h), [])))
                val = " | ".join(e.replace("\n", " ") for e in entries) if entries else "-"
                cell = ws2.cell(r, h + 1, val)
                cell.alignment = center
                cell.border = border
                if "lab" in val.lower():
                    cell.fill = lab_fill
            ws2.row_dimensions[r].height = 28
            r += 1
        r += 1

    for col in ["A", "B", "C", "D", "E", "F"]:
        ws2.column_dimensions[col].width = 26 if col != "A" else 10

    # Sheet 3: Workload Audit
    ws3 = wb.create_sheet("Workload Audit")
    headers = [
        "Initials", "Faculty Name", "Designation", "Stream", "Max Cap",
        "Commerce Hrs", "Computer Hrs", "Hybrid Hrs", "BCA Hrs",
        "Total Hrs", "Utilization %", "Status"
    ]
    for col_i, h in enumerate(headers, 1):
        c = ws3.cell(1, col_i, h)
        c.fill = header_fill
        c.font = white_bold
        c.alignment = center
        c.border = border

    for idx, row in enumerate(audit.get("faculty_rows", []), 2):
        vals = [
            row["initials"], row["name"], row["designation"], row["stream"], row["max_hours"],
            row["commerce_hours"], row["computer_hours"], row["hybrid_hours"], row["bca_hours"],
            row["total_hours"], row["utilization_pct"], row["status"]
        ]
        for col_i, v in enumerate(vals, 1):
            c = ws3.cell(idx, col_i, v)
            c.alignment = center if col_i != 2 else Alignment(horizontal="left", vertical="center")
            c.border = border

    ws3.column_dimensions["B"].width = 28
    ws3.column_dimensions["C"].width = 20
    for col in ["A", "D", "E", "F", "G", "H", "I", "J", "K", "L"]:
        ws3.column_dimensions[col].width = 14

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf