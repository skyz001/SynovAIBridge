import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.chem import NameLookup  # noqa: E402
from app.config import Settings  # noqa: E402



def make_block(email="jdoe@huntington.edu", group="Group 1", name="procaine",
               smiles="CCN(CC)CCOC(=O)c1ccc(N)cc1", steps="4", extra_fields="", transcript=None):
    transcript = transcript if transcript is not None else (
        "STUDENT: Hi, I need to pick a molecule for my final project.\n"
        "BOT: Great. What kinds of molecules interest you?\n"
        "STUDENT: Maybe a local anesthetic.\n"
        "BOT: Procaine is a good fit.\nIt has an ester and an amine.")
    return (
        "Here is your block:\n```\n"
        "=== SYNOVAIBRIDGE SUBMISSION v1 ===\n"
        + (f"STUDENT_EMAIL: {email}\n" if email is not None else "")
        + (f"GROUP: {group}\n" if group is not None else "")
        + f"MOLECULE_NAME: {name}\nSMILES: {smiles}\n"
        f"ROUTE_STEPS: {steps}\n{extra_fields}"
        "RATIONALE: Local anesthetic with an ester and amine; short route.\n"
        "=== TRANSCRIPT START ===\n"
        f"{transcript}\n"
        "=== TRANSCRIPT END ===\n"
        "=== END SUBMISSION ===\n```\n"
    )


def rdkit_resolver(table):
    """Fake PubChem: name -> SMILES via a small table; unknown names -> not_found."""
    from rdkit import Chem

    def resolve(name):
        smi = table.get(name.lower())
        if smi is None:
            return NameLookup("not_found", detail="not in test table")
        return NameLookup("found", [Chem.MolToInchiKey(Chem.MolFromSmiles(smi))])
    return resolve


NAMES = {
    "procaine": "CCN(CC)CCOC(=O)c1ccc(N)cc1",
    "aspirin": "CC(=O)Oc1ccccc1C(=O)O",
    "benzocaine": "CCOC(=O)c1ccc(N)cc1",
    "l-alanine": "C[C@H](N)C(=O)O",
}


@pytest.fixture
def settings(tmp_path):
    return Settings(synovai_mode="mock", sso_mode="dev", db_path=str(tmp_path / "t.db"),
                    session_secret="test", instructor_emails=["prof@huntington.edu"],
                    mock_job_seconds=60, name_check="warn")
