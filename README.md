# SynovAIBridge server

FastAPI + RDKit + SQLite. Students sign in, paste the BoodleBox submission block, confirm, and the server submits a `super_sample` or `predict_route` run to SynovAI with the class key and tracks its status.

**Test mode is the default** (switch to publish mode in the control panel): a type-your-email sign-in (`SSO_MODE=dev`) and simulated SynovAI runs, so the bridge isn't connected to SynovAI yet (`SYNOVAI_MODE=mock`). No key or SSO needed.

## Run it

Needs Python 3.10+.

```bash
python -m venv venv
source venv/bin/activate          # Windows: venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env              # Windows: copy .env.example .env
uvicorn app.main:get_app --factory --reload --port 8000
```

Open http://localhost:8000, sign in with any `@huntington.edu` email, paste a block (example in `tests/conftest.py` or `boodlebox-bot-instructions.md`).
Add your email to `INSTRUCTOR_EMAILS` in `.env` to open the control panel at `/admin`. `/dev/mock` lets you approve a group, poll now, and see simulated jobs.
For faster testing set `MOCK_JOB_SECONDS=20` and `POLL_JOB_SECONDS=10`.

## Deploy a test server

See [RAILWAY.md](RAILWAY.md).

## Run the tests

```bash
python -m pytest -q
```

## Mock triggers

| Put this in… | …to get |
|---|---|
| email: `notenrolled` | `student_not_enrolled` |
| email: `twoprojects` | two open projects, student picks one |
| molecule name: `blocked` / `dangerous` | `compound_blocked` / `dangerous_target` |
| molecule name: `failrun` | run ends in error |
| molecule name: `busy` | first submit gets 429 `class_busy`, bridge retries |

Mock allowed lengths are 2, 4, 7 and each student gets 2 runs (change in `.env`).

## Test mode and publish mode

The control panel (`/admin`, top card) switches between:

- **Test mode**: runs are simulated, nothing reaches SynovAI, test controls at `/dev/mock`.
- **Publish mode**: runs go to the real SynovAI with the class key. It can't be switched on without a key and asks for a confirmation tick.

`SYNOVAI_MODE` is only the starting mode; the panel's choice is kept in the database and wins after that.
Every submission records which mode it was made in, and the bridge keeps checking simulated runs against the simulator and real runs against SynovAI, so switching never mixes them.

**Sign-in in publish mode.** Until Huntington SSO is on (`SSO_MODE=oidc`), publish mode keeps the test sign-in but only lets in the admins, the emails invited in the panel ("Invited for publish mode") and `DEV_LOGIN_ALLOWED_EMAILS`. Anyone else who is signed in is signed out. A shared password can't prove who a student is, so this stops one student spending another's runs. With SSO on, the list isn't used.

### The SynovAI class key

Two ways, and both work on Railway and on the campus server:

1. **Paste it in the panel** ("SynovAI class key" card). It's stored encrypted (Fernet) in the database, with an encryption key derived from `KEY_ENCRYPTION_KEY` if set, otherwise `SESSION_SECRET`. Those stay in the environment, so the database file alone can't reveal the key. The panel only ever shows the last 4 characters, has Replace, Remove and "Check key with SynovAI" (one call), and logs who changed it but never the key. If `SESSION_SECRET`/`KEY_ENCRYPTION_KEY` changes, the saved key can't be unlocked: the bridge drops to test mode and the panel asks for the key again.
2. **`SYNOVAI_CLASS_KEY` in the environment** (Railway Variables, or a root-only `chmod 600` env file loaded by systemd `EnvironmentFile=` on the RHEL server). When set it always wins and the panel can't change it.

Never put the key in code or commit it to git.

## Layout

| File | Does |
|---|---|
| `app/main.py` | Pages and flow: login, paste, confirm, status, mock controls |
| `app/admin.py` | Instructor control panel (`/admin`) |
| `app/mode.py` | Test/publish mode switch and where the SynovAI key comes from |
| `app/secretbox.py` | Encrypts the key pasted in the panel |
| `app/parse.py` | Strict submission block parser (v1) |
| `app/chem.py` | RDKit parse, drawing, InChIKey; PubChem name check |
| `app/synovai.py` | Class-key client, shared rate limiter, retry on 429, mock SynovAI |
| `app/explain.py` | Route explainer: SynovAI's route tree -> forward steps, reagent names, lab-rule flags |
| `app/export.py` | Word (`.docx`), PDF (`.pdf`), and ZIP exports of student chat transcripts (with optional anonymization) |
| `app/poller.py` | Background job/approval polling within the rate budget |
| `app/store.py` | SQLite |
| `app/auth.py` | Session, sign-in (`dev`, `codes`, `oidc`), CSRF, login rate limiting |
| `app/entra.py` | Huntington SSO through Microsoft Entra ID (OIDC code flow + PKCE) |

## Per-student access codes (`SSO_MODE=codes`)

If Microsoft Entra SSO isn't set up, set `SSO_MODE=codes` and `ADMIN_LOGIN_PASSWORD` (8+ characters) in the server's environment:

- Instructors sign in with their email and `ADMIN_LOGIN_PASSWORD` and open `/admin/codes` to paste the class roster and generate a unique 8-character code (`XXXX-XXXX`) per student.
- Codes are stored only as salted PBKDF2-SHA256 hashes (never plaintext) and shown once with a CSV download/copy/print view.
- Resetting a student's code immediately invalidates any prior session for that student; revoking signs them out immediately.
- Failed sign-in attempts are rate-limited per IP and per email.

## Huntington SSO (Microsoft Entra ID)

Set `SSO_MODE=oidc` plus `ENTRA_TENANT_ID`, `ENTRA_CLIENT_ID`, `ENTRA_CLIENT_SECRET` from IT's app registration. The redirect URI registered with IT must be `https://<host>/auth/callback`; on Railway it's worked out from `RAILWAY_PUBLIC_DOMAIN`, otherwise set `ENTRA_REDIRECT_URI`.

- Sign-in is the authorization code flow with PKCE, single tenant. The server checks the ID token's signature (Microsoft's published keys), issuer, audience, tenant, nonce and expiry.
- The email comes from the first of `preferred_username`, `email`, `upn` (change with `ENTRA_EMAIL_CLAIMS`), lowercased, and must end in `@STUDENT_EMAIL_DOMAIN`. That signed-in email is sent to SynovAI (`on_behalf_of`), so check with IT which claim matches your SynovAI class roster. (`STUDENT_EMAIL` is optional in the pasted block.)
- Sign-in always asks which account to use, and Sign out also signs out of Microsoft, so shared lab computers don't carry the last student's account over.
- `TEST_LOGIN_PASSWORD` and `DEV_LOGIN_ALLOWED_EMAILS` aren't used in this mode.

## Behaviour notes

- **Name check:** PubChem name → InChIKey compared with the SMILES. Different structure blocks; same skeleton but different stereo/charge warns; PubChem unreachable or unknown name only warns (`NAME_CHECK=warn`).
- **Rate limit:** all SynovAI calls share one budget (`SYNOVAI_CALLS_PER_MIN`, default 40 of the class's 60). Job polls every 30 s, approval checks every 5 min per student, and polling always leaves 10 calls/min free for students clicking Submit. Status pages only read the database.
- **Double submit:** a draft can be sent only once (atomic draft → submitting).
- **Dropped connection during submit:** marked "Unclear whether it was sent" and not retried automatically, so a run isn't spent twice.
- **Approval:** shown when SynovAI reports the group as locked. Rejection/feedback isn't in the API.

## Control panel (`/admin`)

For the people in `INSTRUCTOR_EMAILS` (plus anyone they add in the panel):

- **Submitting group** (default `Group 1`). Every new submission is recorded under it; the block's `GROUP` line is optional and only kept for the record. If SynovAI has the student in another group, the panel either warns the student or stops them (setting).
- **Pause / open submissions**, with a message students see while paused. Runs already in SynovAI keep being tracked.
- **Submissions**: filter by status, group, flag; search by email, molecule, SMILES, InChIKey, job ID or `#id`; CSV export of the filtered list (with transcripts).
- **Submission detail**: drawing, name check, SMILES/InChIKey, SynovAI job status, links and raw result, the transcript as a chat, the exact pasted block, private notes, a follow-up flag, other submissions of the same molecule.
- **Fixes**: check one job now, link a SynovAI job to an "unclear whether it was sent" submission, void a draft/refused/failed/unclear submission so the student can resubmit.
- **Students**: runs sent, in progress, done, approved, problems per student, plus one-click SynovAI enrollment checks.
- **Access codes**: generate, reset, revoke, and export per-student access codes when `SSO_MODE=codes`.
- **Transcripts**: export individual student chat transcripts as Word (`.docx`), PDF (`.pdf`), or a bulk ZIP archive, with an optional anonymization toggle for presentations.
- **SynovAI traffic**: live outbound request log, emergency kill switch, background poller pause, and 24-hour live call cap.
- **Run method**: toggle between `super_sample` (default, with optional instructor-configured route lengths) and `predict_route`.
- **Data & backups**: one-click SQLite `.db` backup download, hide/delete test-mode runs, and end-of-semester submission purge.
- **Activity log** of every change made in the panel.

Panel settings live in the database, so they survive restarts if the database does (see RAILWAY.md, step 4).

## Route explainer

When a run succeeds, SynovAI's `GET /jobs/{id}` answer carries the whole route tree in `result`. The poller already saves it (`job_result`), so the explainer only reads the database and never calls SynovAI.

The student status page and the panel's submission page show every route SynovAI returned, its top pick (`max_conf_idx`) first and the others folded. Each route is drawn as numbered forward steps from the starting materials to the target: structures (drawn locally by RDKit at `/mol.svg`, signed-in users only), a readable reaction name (`Nitrotoamino` -> "Nitro to amine reduction"), reagent and solvent names for common SMILES (others show their formula, SMILES on hover), expected yield ± spread, confidence and scalability, and the route's scores.

Steps that break the lab's hard rules are **flagged, never hidden**, with "Dr. Baker will review this step": metal-catalysed reductions that need H2 gas (Pd, Pt, Ni, Rh, Ru, Ir; not flagged with a transfer-hydrogenation donor such as ammonium formate), pyrophorics (organolithiums, organoaluminums, dialkylzincs, LiAlH4), explosive groups (azides, diazo, perchlorates, polynitro, peroxides other than H2O2/mCPBA, acetylides) and lethal gases (HCN and cyanide salts, phosgene and its sources, Cl2, CO, H2S...). These are hints for the instructor review, not a safety system. Rules live in `app/explain.py` (`step_flags`, `hazards_of`).

In mock mode the simulated backend returns a made-up two-step route in the same shape so the page can be tried.
