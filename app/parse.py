"""Strict parser for the BoodleBox submission block (format v1).

See boodlebox-bot-instructions.md. Rules:
- Text outside the block is ignored.
- Field names are case-insensitive; each field exactly once (STUDENT_EMAIL and GROUP are optional); no unknown fields.
- Any problem -> ParseError with a list of plain-language messages. Never guess.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

SUPPORTED_VERSION = 1

HEADER_RE = re.compile(r"^=+\s*SYNOVAIBRIDGE\s+SUBMISSION\s+v(\d+)\s*=+$", re.I)
END_RE = re.compile(r"^=+\s*END\s+SUBMISSION\s*=+$", re.I)
TSTART_RE = re.compile(r"^=+\s*TRANSCRIPT\s+START\s*=+$", re.I)
TEND_RE = re.compile(r"^=+\s*TRANSCRIPT\s+END\s*=+$", re.I)
FENCE_RE = re.compile(r"^(```|~~~)[\w-]*$")
FIELD_RE = re.compile(r"^([A-Za-z_]+)\s*:\s*(.*)$")
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")

FIELDS = ["STUDENT_EMAIL", "GROUP", "MOLECULE_NAME", "SMILES", "ROUTE_STEPS", "RATIONALE"]
# STUDENT_EMAIL and GROUP are optional: the signed-in session email is always used for SynovAI
# API calls, and the instructor's panel setting sets the submitting group. Both lines are still
# accepted when present (older bot output) and kept for the record.
OPTIONAL_FIELDS = {"STUDENT_EMAIL", "GROUP"}
MAX_NAME = 120
MAX_BLOCK_CHARS = 400_000  # generous; a long chat is still well under this


class ParseError(Exception):
    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


@dataclass
class Submission:
    student_email: str
    group: str
    molecule_name: str
    smiles: str
    route_steps: int
    rationale: str
    transcript: str
    raw_block: str


def allowed_domains(spec: str) -> list[str]:
    return [d.strip().lower().lstrip("@") for d in (spec or "").split(",") if d.strip().lstrip("@")]


def email_matches_domains(email: str, spec: str) -> bool:
    doms = allowed_domains(spec)
    return not doms or any(email.lower().endswith("@" + d) for d in doms)


def format_domains(spec: str) -> str:
    doms = ["@" + d for d in allowed_domains(spec)]
    if len(doms) <= 1:
        return doms[0] if doms else ""
    return ", ".join(doms[:-1]) + " or " + doms[-1]


def parse_block(text: str, email_domain: str = "") -> Submission:
    if len(text) > MAX_BLOCK_CHARS:
        raise ParseError(["The pasted text is too long. Paste only the submission block."])

    lines = [ln.strip() for ln in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    # BoodleBox's "Copy response" button keeps the ``` code-fence lines; drop them.
    lines = [ln for ln in lines if not FENCE_RE.match(ln)]

    headers = [i for i, ln in enumerate(lines) if HEADER_RE.match(ln)]
    if not headers:
        raise ParseError([
            "Couldn't find the line '=== SYNOVAIBRIDGE SUBMISSION v1 ==='. "
            "Copy the whole block the bot printed, from the first === line to the last."
        ])
    if len(headers) > 1:
        raise ParseError(["More than one submission block was pasted. Paste only the newest one."])
    start = headers[0]
    version = int(HEADER_RE.match(lines[start]).group(1))
    if version != SUPPORTED_VERSION:
        raise ParseError([
            f"This is a v{version} submission block, but the bridge reads v{SUPPORTED_VERSION}. "
            "Please ask the bot for a new submission block."
        ])

    end = next((i for i in range(start + 1, len(lines)) if END_RE.match(lines[i])), None)
    if end is None:
        raise ParseError([
            "The block is cut off: the last line '=== END SUBMISSION ===' is missing. "
            "Copy the whole block again."
        ])

    body = lines[start + 1 : end]
    raw_block = "\n".join(lines[start : end + 1])
    errors: list[str] = []

    ts = [i for i, ln in enumerate(body) if TSTART_RE.match(ln)]
    te = [i for i, ln in enumerate(body) if TEND_RE.match(ln)]
    if len(ts) == 1 and not te:
        # Bots sometimes drop '=== TRANSCRIPT END ==='; END SUBMISSION closes the transcript then.
        te = [len(body)]
    if len(ts) != 1 or len(te) != 1 or te[0] < ts[0]:
        errors.append(
            "The transcript section must start with '=== TRANSCRIPT START ===' and end with "
            "'=== TRANSCRIPT END ===', each exactly once."
        )
        # Stop reading fields where the transcript seems to begin, so one missing
        # marker gives one clear message instead of a flood of "unknown field" errors.
        speaker = [i for i, ln in enumerate(body) if re.match(r"^(STUDENT|BOT)\s*:", ln, re.I)]
        cut = min(ts + te + speaker) if (ts or te or speaker) else len(body)
        field_lines, transcript_lines, trailing = body[:cut], [], []
    else:
        field_lines = body[: ts[0]]
        transcript_lines = body[ts[0] + 1 : te[0]]
        trailing = [ln for ln in body[te[0] + 1 :] if ln]
        if trailing:
            errors.append("There is unexpected text between '=== TRANSCRIPT END ===' and '=== END SUBMISSION ==='.")

    values: dict[str, str] = {}
    for ln in field_lines:
        if not ln:
            continue
        m = FIELD_RE.match(ln)
        if not m:
            errors.append(f"This line isn't a 'FIELD: value' line: \"{_short(ln)}\". Each field must be on one line.")
            continue
        name, value = m.group(1).upper(), m.group(2).strip()
        if name not in FIELDS:
            errors.append(f"Unknown field '{m.group(1)}'.")
            continue
        if name in values:
            errors.append(f"{name} appears more than once.")
            continue
        values[name] = value

    for f in FIELDS:
        if f in OPTIONAL_FIELDS:
            continue
        if f not in values:
            errors.append(f"{f} is missing.")
        elif not values[f]:
            errors.append(f"{f} is empty.")

    email = values.get("STUDENT_EMAIL", "")
    if email:
        if not EMAIL_RE.match(email):
            errors.append(f"STUDENT_EMAIL '{_short(email)}' doesn't look like an email address.")
        elif email_domain and not email_matches_domains(email, email_domain):
            errors.append(f"STUDENT_EMAIL must be your {format_domains(email_domain)} address.")

    name = values.get("MOLECULE_NAME", "")
    if len(name) > MAX_NAME:
        errors.append(f"MOLECULE_NAME is {len(name)} characters; the limit is {MAX_NAME}.")

    smiles = values.get("SMILES", "")
    if smiles and re.search(r"\s", smiles):
        errors.append("SMILES must not contain spaces.")
    if "`" in smiles:
        errors.append("SMILES must not contain backticks (`).")

    steps_raw = values.get("ROUTE_STEPS", "")
    steps = 0
    if steps_raw:
        if not re.fullmatch(r"\d+", steps_raw):
            errors.append(f"ROUTE_STEPS must be a whole number from 2 to 8 (got '{_short(steps_raw)}').")
        else:
            steps = int(steps_raw)
            if not 2 <= steps <= 8:
                errors.append(f"ROUTE_STEPS must be from 2 to 8 (got {steps}).")

    transcript = "\n".join(transcript_lines).strip()
    if ts and te and not transcript:
        errors.append("The transcript is empty.")
    elif transcript:
        first = next(ln for ln in transcript_lines if ln)
        if not re.match(r"^(STUDENT|BOT)\s*:", first, re.I):
            errors.append("The transcript must start with a line beginning 'STUDENT:' or 'BOT:'.")

    if errors:
        raise ParseError(errors)

    return Submission(
        student_email=email.lower(),
        group=values.get("GROUP", ""),
        molecule_name=name,
        smiles=smiles,
        route_steps=steps,
        rationale=values["RATIONALE"],
        transcript=transcript,
        raw_block=raw_block,
    )


def _short(s: str, n: int = 60) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"
