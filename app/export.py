"""Export individual student chat transcripts as Word (.docx), PDF (.pdf), or a ZIP bundle."""
from __future__ import annotations

import io
import re
import zipfile
from typing import Callable

from .store import now_iso

_XML_BAD_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_EMAIL_ANY_RE = re.compile(r"\b[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PAREN_NAME_RE = re.compile(r"(Based on your name\s*\()([^)]+)(\))", re.I)
_MY_NAME_RE = re.compile(r"(\b[Mm][Yy]\s+[Nn][Aa][Mm][Ee]\s+[Ii][Ss]\s+)([A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,2})")
_INLINE_MD_RE = re.compile(
    r"\[((?:[^\[\]]|\[[^\[\]]*\])+)\]\((https?://[^\s)]+)\)"
    r"|\*\*([^*\n]+?)\*\*"
    r"|`([^`\n]+?)`"
)
_BULLET_LINE_RE = re.compile(r"^(\s*)[-*]\s+(.*)$")
_NUMBERED_LINE_RE = re.compile(r"^(\s+)(\d+\.\s+.*)$")

_PDF_REPLACEMENTS = str.maketrans({
    "→": "->",
    "←": "<-",
    "↔": "<->",
    "⇌": "<=>",
    "–": "-",
    "—": "--",
    "‘": "'",
    "’": "'",
    "“": '"',
    "”": '"',
    "…": "...",
    "±": "+/-",
    "×": "x",
    "·": "*",
    "•": "-",
    "≤": "<=",
    "≥": ">=",
    "≠": "!=",
    "≈": "~",
    "°": " deg",
    "₀": "0", "₁": "1", "₂": "2", "₃": "3", "₄": "4",
    "₅": "5", "₆": "6", "₇": "7", "₈": "8", "₉": "9",
    "⁰": "0", "¹": "1", "²": "2", "³": "3", "⁴": "4",
    "⁵": "5", "⁶": "6", "⁷": "7", "⁸": "8", "⁹": "9",
    "⁺": "+", "⁻": "-",
    "α": "alpha", "β": "beta", "γ": "gamma", "δ": "delta", "Δ": "Delta",
    "μ": "u", "π": "pi", "σ": "sigma",
})


def _clean_xml(text: str) -> str:
    return _XML_BAD_RE.sub("", text or "")


def _pdf_safe(text: str) -> str:
    cleaned = _clean_xml(text).translate(_PDF_REPLACEMENTS)
    return cleaned.encode("latin-1", "replace").decode("latin-1")


def _parse_inline_md(line: str) -> list[tuple[str, str, str]]:
    """Split a line into (kind, text, url) spans: kind in {'text', 'bold', 'code', 'link'}."""
    spans: list[tuple[str, str, str]] = []
    pos = 0
    for m in _INLINE_MD_RE.finditer(line):
        if m.start() > pos:
            spans.append(("text", line[pos:m.start()], ""))
        if m.group(1) is not None:
            label = m.group(1).replace("**", "").strip()
            spans.append(("link", label, m.group(2)))
        elif m.group(3) is not None:
            spans.append(("bold", m.group(3), ""))
        elif m.group(4) is not None:
            spans.append(("code", m.group(4), ""))
        pos = m.end()
    if pos < len(line):
        spans.append(("text", line[pos:], ""))
    return spans or [("text", "", "")]


def _add_docx_hyperlink(paragraph, text: str, url: str) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    r_id = paragraph.part.relate_to(
        url,
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink",
        is_external=True,
    )
    hl = OxmlElement("w:hyperlink")
    hl.set(qn("r:id"), r_id)
    run = OxmlElement("w:r")
    rpr = OxmlElement("w:rPr")
    color = OxmlElement("w:color")
    color.set(qn("w:val"), "C94115")
    rpr.append(color)
    u = OxmlElement("w:u")
    u.set(qn("w:val"), "single")
    rpr.append(u)
    sz = OxmlElement("w:sz")
    sz.set(qn("w:val"), "20")
    rpr.append(sz)
    run.append(rpr)
    t = OxmlElement("w:t")
    t.set(qn("xml:space"), "preserve")
    t.text = text
    run.append(t)
    hl.append(run)
    paragraph._p.append(hl)


def redact_text(text: str, student_email: str = "") -> str:
    """Scrub email addresses, student handle, and explicit name patterns for anonymized exports."""
    if not text:
        return ""
    out = _EMAIL_ANY_RE.sub("[redacted email]", text)
    out = _PAREN_NAME_RE.sub(r"\1[redacted name]\3", out)
    out = _MY_NAME_RE.sub(r"\1[redacted name]", out)
    local = (student_email or "").split("@")[0].strip()
    if len(local) >= 3:
        out = re.sub(rf"\b{re.escape(local)}\b", "[redacted]", out, flags=re.I)
    return out


def _apply_anonymization(sub: dict, turns: list[dict], anon_label: str) -> tuple[dict, list[dict]]:
    email = sub.get("sso_email") or ""
    clean_sub = dict(sub)
    clean_sub["sso_email"] = anon_label
    if clean_sub.get("rationale"):
        clean_sub["rationale"] = redact_text(clean_sub["rationale"], email)
    clean_turns = [
        {"who": t.get("who", ""), "text": redact_text(t.get("text") or "", email)}
        for t in turns
    ]
    return clean_sub, clean_turns


def safe_filename(sub: dict, ext: str, *, anon_label: str = "") -> str:
    if anon_label:
        user_slug = re.sub(r"[^a-z0-9]+", "-", anon_label.lower()).strip("-") or "participant"
    else:
        email_user = (sub.get("sso_email") or "student").split("@")[0].lower()
        user_slug = re.sub(r"[^a-z0-9]+", "-", email_user).strip("-") or "student"
    mol_slug = re.sub(r"[^a-z0-9]+", "-", (sub.get("molecule_name") or "molecule").lower()).strip("-")[:40] or "molecule"
    return f"transcript-{user_slug}-sub{sub['id']}-{mol_slug}.{ext}"


def metadata_rows(sub: dict, *, group: str, status_label: str, tool_label: str,
                  anonymized: bool = False) -> list[tuple[str, str]]:
    tool = sub.get("run_tool") or "predict_route"
    if tool == "super_sample" and sub.get("lengths"):
        steps_val = f"{sub['lengths'].replace(',', ', ')} steps (SuperSample sweep; bot suggested {sub.get('route_steps')})"
    else:
        steps_val = f"{sub.get('route_steps') or ''} steps"
    rows = [
        ("Submission", f"#{sub['id']}"),
        ("Student", sub.get("sso_email") or ""),
        ("Group", group or "—"),
        ("Molecule", f"{sub.get('molecule_name') or ''}" + (f" ({sub['formula']})" if sub.get("formula") else "")),
        ("SMILES", sub.get("canonical_smiles") or sub.get("smiles") or ""),
        ("InChIKey", sub.get("inchikey") or "—"),
        ("Run method", f"{tool_label} ({tool})"),
        ("Route length", steps_val),
        ("Status", status_label),
        ("Submitted (UTC)", (sub.get("submitted_at") or sub.get("created_at") or "").replace("T", " ").replace("Z", " UTC")),
    ]
    if sub.get("flagged") and not anonymized:
        rows.append(("Flagged", "Yes — flagged for follow-up"))
    return rows


def build_docx(sub: dict, turns: list[dict], *, group: str, status_label: str, tool_label: str,
               anonymized: bool = False, anon_label: str = "") -> bytes:
    """Render one student's submission metadata and BoodleBox chat transcript as a Word (.docx) file."""
    from docx import Document
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Inches, Pt, RGBColor

    if anonymized:
        sub, turns = _apply_anonymization(sub, turns, anon_label or f"Participant #{sub['id']}")

    doc = Document()
    for section in doc.sections:
        section.top_margin = Inches(0.8)
        section.bottom_margin = Inches(0.8)
        section.left_margin = Inches(0.85)
        section.right_margin = Inches(0.85)

    normal = doc.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(10.5)
    normal.font.color.rgb = RGBColor(0x18, 0x1A, 0x19)

    # Header
    title = doc.add_paragraph()
    title.paragraph_format.space_after = Pt(2)
    kicker = "SYNOVAIBRIDGE  //  ANONYMIZED CHAT TRANSCRIPT\n" if anonymized else "SYNOVAIBRIDGE  //  STUDENT CHAT TRANSCRIPT\n"
    r_kicker = title.add_run(kicker)
    r_kicker.font.size = Pt(8.5)
    r_kicker.font.bold = True
    r_kicker.font.color.rgb = RGBColor(0xC9, 0x41, 0x15)
    r_main = title.add_run(_clean_xml(f"#{sub['id']} {sub.get('molecule_name') or 'Submission'}"))
    r_main.font.size = Pt(18)
    r_main.font.bold = True

    subline = doc.add_paragraph()
    subline.paragraph_format.space_after = Pt(10)
    r_sub = subline.add_run(_clean_xml(f"{sub.get('sso_email') or ''}  |  {group or 'No group'}  |  Exported {now_iso()[:10]} UTC"))
    r_sub.font.size = Pt(9.5)
    r_sub.font.color.rgb = RGBColor(0x55, 0x5D, 0x57)

    # Metadata table
    rows = metadata_rows(sub, group=group, status_label=status_label, tool_label=tool_label, anonymized=anonymized)
    table = doc.add_table(rows=len(rows), cols=2)
    table.style = "Table Grid"
    for idx, (k, v) in enumerate(rows):
        c0, c1 = table.rows[idx].cells
        c0.width = Inches(1.55)
        c1.width = Inches(5.25)
        shd = OxmlElement("w:shd")
        shd.set(qn("w:fill"), "ECEEEB")
        c0._tc.get_or_add_tcPr().append(shd)
        p0 = c0.paragraphs[0]
        p0.paragraph_format.space_before = Pt(3)
        p0.paragraph_format.space_after = Pt(3)
        rk = p0.add_run(_clean_xml("Participant" if anonymized and k == "Student" else k))
        rk.bold = True
        rk.font.size = Pt(9)
        rk.font.color.rgb = RGBColor(0x41, 0x47, 0x43)

        p1 = c1.paragraphs[0]
        p1.paragraph_format.space_before = Pt(3)
        p1.paragraph_format.space_after = Pt(3)
        rv = p1.add_run(_clean_xml(v))
        rv.font.size = Pt(9.5)
        if k in ("SMILES", "InChIKey"):
            rv.font.name = "Consolas"
            rv.font.size = Pt(8.5)

    if sub.get("rationale"):
        h_rat = doc.add_paragraph()
        h_rat.paragraph_format.space_before = Pt(12)
        h_rat.paragraph_format.space_after = Pt(3)
        r = h_rat.add_run("PROJECT RATIONALE")
        r.bold = True
        r.font.size = Pt(9)
        r.font.color.rgb = RGBColor(0x55, 0x5D, 0x57)
        p_rat = doc.add_paragraph(_clean_xml(sub["rationale"]))
        p_rat.paragraph_format.space_after = Pt(8)

    # Transcript section
    h_tr = doc.add_paragraph()
    h_tr.paragraph_format.space_before = Pt(12)
    h_tr.paragraph_format.space_after = Pt(4)
    r_tr = h_tr.add_run(f"CONVERSATION TRANSCRIPT ({len(turns)} TURN{'S' if len(turns) != 1 else ''})")
    r_tr.bold = True
    r_tr.font.size = Pt(10)
    r_tr.font.color.rgb = RGBColor(0x11, 0x13, 0x12)

    note = doc.add_paragraph()
    note.paragraph_format.space_after = Pt(10)
    note_txt = "Written by the BoodleBox bot from its memory of the conversation; may be condensed on long sessions."
    if anonymized:
        note_txt += " Anonymized export: student email and detected identity patterns were redacted."
    rn = note.add_run(note_txt)
    rn.italic = True
    rn.font.size = Pt(8.5)
    rn.font.color.rgb = RGBColor(0x55, 0x5D, 0x57)

    for turn in turns:
        who = (turn.get("who") or "NOTE").upper()
        text = _clean_xml(turn.get("text") or "").strip()
        p_who = doc.add_paragraph()
        p_who.paragraph_format.space_before = Pt(8)
        p_who.paragraph_format.space_after = Pt(2)
        p_who.paragraph_format.keep_with_next = True
        r_who = p_who.add_run(who)
        r_who.bold = True
        r_who.font.size = Pt(8.5)
        r_who.font.color.rgb = RGBColor(0xC9, 0x41, 0x15) if who == "STUDENT" else RGBColor(0x41, 0x47, 0x43)

        lines = text.splitlines() or ["-"]
        for raw_ln in lines:
            if not raw_ln.strip():
                continue
            indent = Inches(0.1) if who == "STUDENT" else Inches(0)
            bm = _BULLET_LINE_RE.match(raw_ln)
            nm = _NUMBERED_LINE_RE.match(raw_ln)
            if bm:
                indent = Inches(0.22)
                body = "• " + bm.group(2)
            elif nm:
                indent = Inches(0.28)
                body = nm.group(2)
            else:
                body = raw_ln.strip()
            p = doc.add_paragraph()
            p.paragraph_format.space_before = Pt(0)
            p.paragraph_format.space_after = Pt(3.5)
            p.paragraph_format.left_indent = indent
            for kind, span_txt, url in _parse_inline_md(body):
                if not span_txt:
                    continue
                if kind == "link":
                    _add_docx_hyperlink(p, span_txt, url)
                else:
                    r_txt = p.add_run(span_txt)
                    r_txt.font.size = Pt(10)
                    if kind == "bold":
                        r_txt.bold = True
                    elif kind == "code":
                        r_txt.font.name = "Consolas"
                        r_txt.font.size = Pt(9)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def build_pdf(sub: dict, turns: list[dict], *, group: str, status_label: str, tool_label: str,
              anonymized: bool = False, anon_label: str = "") -> bytes:
    """Render one student's submission metadata and BoodleBox chat transcript as a PDF file."""
    from fpdf import FPDF

    if anonymized:
        sub, turns = _apply_anonymization(sub, turns, anon_label or f"Participant #{sub['id']}")

    sub_id = sub["id"]
    exported = now_iso()[:10]

    class _TranscriptPDF(FPDF):
        def footer(self):
            saved_l = self.l_margin
            self.set_left_margin(16)
            self.set_y(-14)
            self.set_x(16)
            self.set_font("Helvetica", "", 8)
            self.set_text_color(95, 102, 97)
            tag = "Anonymized" if anonymized else f"Submission #{sub_id}"
            self.cell(self.w - 32, 6, f"SynovAIBridge  |  {tag}  |  Exported {exported} UTC  |  Page {self.page_no()}/{{nb}}", align="C")
            self.set_left_margin(saved_l)

    pdf = _TranscriptPDF(orientation="P", unit="mm", format="Letter")
    pdf.alias_nb_pages()
    pdf.set_auto_page_break(auto=True, margin=18)
    pdf.set_margins(16, 16, 16)
    pdf.add_page()
    usable_w = pdf.w - pdf.l_margin - pdf.r_margin

    # Header block
    pdf.set_font("Helvetica", "B", 8)
    pdf.set_text_color(201, 65, 21)
    kicker = "SYNOVAIBRIDGE  //  ANONYMIZED CHAT TRANSCRIPT" if anonymized else "SYNOVAIBRIDGE  //  STUDENT CHAT TRANSCRIPT"
    pdf.cell(0, 5, kicker, new_x="LMARGIN", new_y="NEXT")

    pdf.set_font("Helvetica", "B", 16)
    pdf.set_text_color(17, 19, 18)
    pdf.multi_cell(usable_w, 7.5, _pdf_safe(f"#{sub_id} {sub.get('molecule_name') or 'Submission'}"),
                   align="L", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(2)
    pdf.set_draw_color(201, 65, 21)
    pdf.set_line_width(0.5)
    pdf.line(pdf.l_margin, pdf.get_y(), pdf.w - pdf.r_margin, pdf.get_y())
    pdf.set_line_width(0.2)
    pdf.ln(4)

    # Metadata key/value ledger
    key_w = 34
    val_w = usable_w - key_w
    for k, v in metadata_rows(sub, group=group, status_label=status_label, tool_label=tool_label, anonymized=anonymized):
        y0 = pdf.get_y()
        if y0 > pdf.h - 28:
            pdf.add_page()
            y0 = pdf.get_y()
        pdf.set_font("Helvetica", "B", 8.5)
        pdf.set_text_color(85, 93, 87)
        pdf.set_xy(pdf.l_margin, y0)
        label_k = "PARTICIPANT" if anonymized and k == "Student" else k.upper()
        pdf.cell(key_w, 5.5, _pdf_safe(label_k))

        pdf.set_font("Courier" if k in ("SMILES", "InChIKey") else "Helvetica", "", 8.5 if k in ("SMILES", "InChIKey") else 9)
        if k == "Flagged":
            pdf.set_text_color(182, 34, 34)
        else:
            pdf.set_text_color(17, 19, 18)
        pdf.set_xy(pdf.l_margin + key_w, y0)
        pdf.multi_cell(val_w, 5.5, _pdf_safe(v), align="L", new_x="LMARGIN", new_y="NEXT")
        y1 = max(pdf.get_y(), y0 + 5.5)
        pdf.set_draw_color(210, 215, 210)
        pdf.line(pdf.l_margin, y1, pdf.w - pdf.r_margin, y1)
        pdf.set_y(y1 + 0.8)

    if sub.get("rationale"):
        pdf.ln(3)
        pdf.set_x(pdf.l_margin)
        pdf.set_font("Helvetica", "B", 8.5)
        pdf.set_text_color(85, 93, 87)
        pdf.cell(0, 5, "PROJECT RATIONALE", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", "", 9.5)
        pdf.set_text_color(17, 19, 18)
        pdf.multi_cell(usable_w, 5.2, _pdf_safe(sub["rationale"]), align="L", new_x="LMARGIN", new_y="NEXT")

    # Transcript section
    pdf.ln(5)
    pdf.set_x(pdf.l_margin)
    pdf.set_font("Helvetica", "B", 10)
    pdf.set_text_color(17, 19, 18)
    pdf.cell(0, 6, f"CONVERSATION TRANSCRIPT ({len(turns)} TURN{'S' if len(turns) != 1 else ''})", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "I", 8)
    pdf.set_text_color(95, 102, 97)
    note_txt = "Written by the BoodleBox bot from its memory of the conversation; may be condensed on long sessions."
    if anonymized:
        note_txt += " Anonymized export: student email and detected identity patterns were redacted."
    pdf.multi_cell(usable_w, 4.5, note_txt, align="L", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)

    base_l = pdf.l_margin
    for turn in turns:
        who = (turn.get("who") or "NOTE").upper()
        raw_text = _clean_xml(turn.get("text") or "").strip()
        if pdf.get_y() > pdf.h - 28:
            pdf.add_page()
        pdf.set_left_margin(base_l)
        pdf.set_x(base_l)
        pdf.set_font("Helvetica", "B", 8.5)
        if who == "STUDENT":
            pdf.set_text_color(201, 65, 21)
        else:
            pdf.set_text_color(65, 71, 67)
        pdf.cell(0, 5, who, new_x="LMARGIN", new_y="NEXT")

        lines = raw_text.splitlines() or ["-"]
        prev_blank = False
        for raw_ln in lines:
            if not raw_ln.strip():
                if not prev_blank:
                    pdf.ln(2.2)
                    prev_blank = True
                continue
            prev_blank = False
            indent_mm = 0.0
            bm = _BULLET_LINE_RE.match(raw_ln)
            nm = _NUMBERED_LINE_RE.match(raw_ln)
            if bm:
                indent_mm = 4.0
                body = "- " + bm.group(2)
            elif nm:
                indent_mm = 6.0
                body = nm.group(2)
            else:
                body = raw_ln.strip()
            pdf.set_left_margin(base_l + indent_mm)
            pdf.set_x(base_l + indent_mm)
            for kind, span_txt, url in _parse_inline_md(body):
                safe = _pdf_safe(span_txt)
                if not safe:
                    continue
                if kind == "link":
                    pdf.set_font("Helvetica", "U", 9.5)
                    pdf.set_text_color(201, 65, 21)
                    pdf.write(5.0, safe, link=url)
                elif kind == "bold":
                    pdf.set_font("Helvetica", "B", 9.5)
                    pdf.set_text_color(17, 19, 18)
                    pdf.write(5.0, safe)
                elif kind == "code":
                    pdf.set_font("Courier", "", 8.5)
                    pdf.set_text_color(20, 22, 21)
                    pdf.write(5.0, safe)
                else:
                    pdf.set_font("Helvetica", "", 9.5)
                    pdf.set_text_color(20, 22, 21)
                    pdf.write(5.0, safe)
            pdf.ln(5.2)
        pdf.set_left_margin(base_l)
        pdf.ln(2.5)

    return bytes(pdf.output())


def build_zip(subs: list[dict], *, fmt: str, turns_fn: Callable[[str], list[dict]],
              group_fn: Callable[[dict], str], labels: dict[str, str], tool_labels: dict[str, str],
              anonymized: bool = False) -> bytes:
    """Bundle individual student transcript files (.docx or .pdf) into a single ZIP archive."""
    builder = build_docx if fmt == "docx" else build_pdf
    buf = io.BytesIO()
    used: set[str] = set()
    # Consistent anonymized label per unique student email within the archive.
    participant_map: dict[str, str] = {}
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for sub in subs:
            anon_label = ""
            if anonymized:
                key = (sub.get("sso_email") or "").lower()
                if key not in participant_map:
                    participant_map[key] = f"Participant {len(participant_map) + 1:02d}"
                anon_label = participant_map[key]
            name = safe_filename(sub, fmt, anon_label=anon_label)
            if name in used:
                stem, dot, ext = name.rpartition(".")
                n = 2
                while f"{stem}-{n}.{ext}" in used:
                    n += 1
                name = f"{stem}-{n}.{ext}"
            used.add(name)
            tool = sub.get("run_tool") or "predict_route"
            data = builder(
                sub,
                turns_fn(sub.get("transcript") or ""),
                group=group_fn(sub),
                status_label=labels.get(sub.get("status") or "", sub.get("status") or ""),
                tool_label=tool_labels.get(tool, tool),
                anonymized=anonymized,
                anon_label=anon_label,
            )
            zf.writestr(name, data)
    return buf.getvalue()
