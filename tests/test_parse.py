from pathlib import Path

import pytest

from app.parse import ParseError, parse_block
from tests.conftest import make_block


def test_good_block_with_surrounding_text():
    s = parse_block(make_block(), "huntington.edu")
    assert s.student_email == "jdoe@huntington.edu"
    assert s.route_steps == 4 and s.molecule_name == "procaine"
    assert s.transcript.startswith("STUDENT: Hi")
    assert "It has an ester" in s.transcript  # multi-line turn kept


def test_case_insensitive_fields():
    s = parse_block(make_block().replace("SMILES:", "smiles:"))
    assert s.smiles.startswith("CCN")


def errs(text, domain=""):
    with pytest.raises(ParseError) as e:
        parse_block(text, domain)
    return " | ".join(e.value.errors)


def test_missing_header():
    assert "SYNOVAIBRIDGE SUBMISSION v1" in errs("SMILES: CCO")


def test_wrong_version():
    assert "new submission block" in errs(make_block().replace("v1 ===", "v2 ==="))


def test_cut_off():
    assert "END SUBMISSION" in errs(make_block().split("=== END")[0])


def test_missing_and_duplicate_fields():
    t = make_block().replace("SMILES: ", "XSMILES_GONE: ").replace("ROUTE_STEPS: 4\n", "ROUTE_STEPS: 4\nROUTE_STEPS: 5\n")
    t = t.replace("XSMILES_GONE: CCN(CC)CCOC(=O)c1ccc(N)cc1\n", "")
    e = errs(t)
    assert "SMILES is missing" in e and "ROUTE_STEPS appears more than once" in e


def test_group_is_optional():
    s = parse_block(make_block(group=None))
    assert s.group == ""
    assert parse_block(make_block()).group == "Group 1"  # still read when present


def test_student_email_is_optional():
    s = parse_block(make_block(email=None), "huntington.edu")
    assert s.student_email == ""
    assert s.molecule_name == "procaine"
    assert parse_block(make_block(), "huntington.edu").student_email == "jdoe@huntington.edu"


def test_unknown_field():
    assert "Unknown field 'COLOR'" in errs(make_block(extra_fields="COLOR: blue\n"))


def test_bad_values():
    e = errs(make_block(email="not-an-email", steps="12", smiles="CC O", name="x" * 121))
    assert "doesn't look like an email" in e
    assert "from 2 to 8" in e and "spaces" in e and "limit is 120" in e


def test_steps_not_number():
    assert "whole number" in errs(make_block(steps="four"))


def test_domain():
    assert "@huntington.edu" in errs(make_block(email="jdoe@gmail.com"), "huntington.edu")


def test_two_blocks():
    assert "More than one" in errs(make_block() + make_block())


def test_empty_transcript():
    assert "transcript is empty" in errs(make_block(transcript=""))


def test_transcript_must_start_with_speaker():
    assert "STUDENT:" in errs(make_block(transcript="hello there"))


def test_missing_transcript_markers_gives_one_clear_error():
    t = make_block().replace("=== TRANSCRIPT START ===\n", "")
    e = errs(t)
    assert "TRANSCRIPT START" in e and "Unknown field" not in e


# BoodleBox "Copy response" pastes
COPY_RESPONSE = (Path(__file__).parent / "fixtures" / "copy_response_missing_transcript_end.txt").read_text()


def test_copy_response_with_fences_and_missing_transcript_end():
    s = parse_block(COPY_RESPONSE, "huntington.edu")
    assert s.student_email == "doej@huntington.edu"
    assert s.smiles == "OC(c1ccccc1)c1c(C)cc(C)cc1C" and s.route_steps == 3
    assert s.transcript.startswith("STUDENT: Hi\nBOT: Hi! I'll help")
    assert s.transcript.endswith("If not, please type the correct one.")
    assert "```" not in s.transcript and "MolView" not in s.transcript


def test_fenced_block_with_transcript_end_still_parses():
    text = COPY_RESPONSE.replace("=== END SUBMISSION ===", "=== TRANSCRIPT END ===\n=== END SUBMISSION ===")
    assert parse_block(text).transcript.endswith("type the correct one.")


def test_transcript_end_without_start_is_still_an_error():
    text = COPY_RESPONSE.replace("=== TRANSCRIPT START ===", "=== TRANSCRIPT END ===")
    with pytest.raises(ParseError):
        parse_block(text)
