"""Word (.docx), PDF (.pdf), and ZIP export of individual student chat transcripts."""
import io
import zipfile

from app import export
from tests.test_admin import PROF, submit
from tests.test_flow import env, login  # noqa: F401


def test_safe_filename_and_unicode_sanitization():
    sub = {"id": 12, "sso_email": "DoeJ@huntington.edu", "molecule_name": "1-(2,4,6-trimethylphenyl) methanol"}
    assert export.safe_filename(sub, "docx") == "transcript-doej-sub12-1-2-4-6-trimethylphenyl-methanol.docx"
    assert export.safe_filename(sub, "pdf", anon_label="Participant 01") == "transcript-participant-01-sub12-1-2-4-6-trimethylphenyl-methanol.pdf"
    assert export._pdf_safe("SnCl₂ in HCl → amine — ±5%") == "SnCl2 in HCl -> amine -- +/-5%"
    redacted = export.redact_text(
        "Based on your name (Jane Doe), it should be: doej@huntington.edu. Hi doej, my name is Jane Doe.",
        "doej@huntington.edu",
    )
    assert "Jane Doe" not in redacted and "doej" not in redacted.lower()
    assert "[redacted email]" in redacted and "[redacted name]" in redacted


def test_inline_markdown_parser_handles_bold_and_nested_chemical_links():
    line = "**1. Lidocaine** [MolView](https://molview.org/?smiles=CCN) and [2-[4-(Oxiran-2-ylmethoxy)phenyl]acetamide](https://molview.org/?smiles=NC)"
    spans = export._parse_inline_md(line)
    assert ("bold", "1. Lidocaine", "") in spans
    assert ("link", "MolView", "https://molview.org/?smiles=CCN") in spans
    assert ("link", "2-[4-(Oxiran-2-ylmethoxy)phenyl]acetamide", "https://molview.org/?smiles=NC") in spans


def test_anonymized_exports_strip_student_identity(env):
    c, app, *_ = env
    csrf = login(c)
    sid = submit(c, csrf, transcript="STUDENT: My name is Jane Doe, email jdoe@huntington.edu\nBOT: Based on your name (Jane Doe), confirmed jdoe@huntington.edu.")
    login(c, PROF)

    r_docx = c.get(f"/admin/submissions/{sid}/transcript.docx?anon=1")
    assert r_docx.status_code == 200 and "jdoe" not in r_docx.headers["content-disposition"].lower()
    with zipfile.ZipFile(io.BytesIO(r_docx.content)) as zf:
        xml = zf.read("word/document.xml").decode("utf-8")
        assert "jdoe" not in xml.lower() and "Jane Doe" not in xml and "ANONYMIZED" in xml

    r_zip = c.get("/admin/transcripts.zip?fmt=docx&anon=1")
    assert r_zip.status_code == 200 and "anonymized" in r_zip.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(r_zip.content)) as zf:
        assert all("jdoe" not in n.lower() and "participant-01" in n for n in zf.namelist())


def test_export_individual_docx_pdf_and_zip(env):
    c, app, *_ = env
    csrf = login(c)
    sid = submit(c, csrf)

    # Students cannot access transcript exports
    assert c.get("/admin/transcripts").status_code == 403
    assert c.get(f"/admin/submissions/{sid}/transcript.docx").status_code == 403
    assert c.get(f"/admin/submissions/{sid}/transcript.pdf").status_code == 403

    login(c, PROF)
    page = c.get("/admin/transcripts")
    assert page.status_code == 200 and f"/admin/submissions/{sid}/transcript.docx" in page.text

    # Word (.docx) export is a valid OOXML zip containing the transcript text
    r_docx = c.get(f"/admin/submissions/{sid}/transcript.docx")
    assert r_docx.status_code == 200
    assert "wordprocessingml" in r_docx.headers["content-type"]
    assert r_docx.headers["cache-control"] == "no-store"
    with zipfile.ZipFile(io.BytesIO(r_docx.content)) as zf:
        xml = zf.read("word/document.xml").decode("utf-8")
        assert "procaine" in xml and "Maybe a local anesthetic" in xml

    # PDF export starts with %PDF header
    r_pdf = c.get(f"/admin/submissions/{sid}/transcript.pdf")
    assert r_pdf.status_code == 200 and r_pdf.headers["content-type"] == "application/pdf"
    assert r_pdf.content.startswith(b"%PDF-")

    # Bulk ZIP export bundles individual files
    r_zip = c.get("/admin/transcripts.zip?fmt=pdf")
    assert r_zip.status_code == 200 and r_zip.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(r_zip.content)) as zf:
        names = zf.namelist()
        assert len(names) == 1 and names[0].endswith(".pdf")
        assert zf.read(names[0]).startswith(b"%PDF-")
