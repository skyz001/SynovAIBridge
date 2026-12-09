# Deploy the test server to Railway

This puts the **test build** online: test sign-in protected by a shared password, and simulated SynovAI runs (not connected to SynovAI yet). No real key, no real student data.

## 1. Get the code onto your computer

Clone the GitHub repo (or download and unzip it). The repository root contains `Dockerfile` and `railway.json`, so Railway builds from the Dockerfile automatically.

## 2. Deploy (pick one)

### A. Railway CLI, no GitHub needed (quickest)

```bash
npm i -g @railway/cli        # or: brew install railway
railway login
railway init                 # run from the repo root; name the project e.g. synbbaibridge-test
railway up                   # uploads this folder and builds it
```

The first build fails its health check until the variables in step 3 are set. That's expected: the server refuses to start publicly without a password and a session secret.

### B. From a GitHub repo (redeploys on every push)

1. Create an empty private repo on GitHub and push this repository to it (`.gitignore` already keeps `.env` and the database out).
2. In Railway: **New Project → Deploy from GitHub repo** → pick the repo.
3. The code is at the repo root, so no Root Directory setting is needed.

## 3. Set the variables

Service → **Variables** → add these (or CLI: `railway variables --set "NAME=value"`):

| Variable | Value |
|---|---|
| `SESSION_SECRET` | A long random string. Make one: `python -c "import secrets; print(secrets.token_urlsafe(32))"` |
| `TEST_LOGIN_PASSWORD` | A shared password for testers (8+ characters) |
| `INSTRUCTOR_EMAILS` | Your email and the professor's, comma-separated, so you can open the control panel at `/admin` |
| `SYNOVAI_MODE` | `mock` |
| `SSO_MODE` | `dev` |
| `STUDENT_EMAIL_DOMAIN` | `huntington.edu` |

You don't need `SYNOVAI_CLASS_KEY` here: paste the key in the control panel instead (it's stored encrypted on the volume) and switch to publish mode there. If you do set it in Variables, it wins over the panel. Optional: `KEY_ENCRYPTION_KEY` (a separate long random value) encrypts the saved key instead of `SESSION_SECRET`; changing either later means pasting the key again.

Optional for faster demos: `MOCK_JOB_SECONDS=20`, `POLL_JOB_SECONDS=10`.

## 4. Keep the database between deploys

Without a volume, **every deploy erases all submissions, transcripts and control-panel settings**. The control panel shows a red warning while that's the case.

1. In the Railway project canvas, right-click the service → **Attach Volume** (or Command palette → "New Volume" and pick the service).
2. Mount path: `/data`.
3. Redeploy. Railway sets `RAILWAY_VOLUME_MOUNT_PATH`, and the bridge then keeps its database at `/data/bridge.db` by itself. You don't need to set `DB_PATH` (if you already set it to `/data/bridge.db`, that's fine too).
4. Open `/admin`: the SynovAI card should say **Database: Kept across deploys**.

Railway volumes keep the service at one replica, which this app needs anyway. Use the control panel's **Download CSV** now and then as a backup.

## 5. Get the public URL

Service → **Settings → Networking → Generate Domain** (or CLI: `railway domain`). Open it, sign in with any `@huntington.edu` email plus the test password, and paste a block.

Check it's healthy: `https://<your-domain>/health` should show `"ok": true`.

## Things to know

- **The test password is the only lock.** Anyone with it can sign in as *any* email. Share it only with testers, and use made-up students, not real student data (FERPA).
- **Simulated runs live in memory.** A redeploy or restart forgets mock jobs and run counts. Jobs that were still running then show "Run failed: SynovAI no longer knows this job." That's the mock, not a bug.
- **Keep one replica.** The rate limiter and the mock are in memory; `railway.json` already sets 1.
- **PubChem name check** requires outbound HTTPS access to PubChem, which works from Railway.
- **Switching to per-student access codes (no IT setup needed):** set `SSO_MODE=codes` and `ADMIN_LOGIN_PASSWORD` (8+ characters, for instructors) in Railway Variables, then remove `TEST_LOGIN_PASSWORD`. Open `/admin/codes` to paste your class roster and generate unique personal codes (stored only as salted hashes) with a one-time CSV download.
- **Switching to Huntington SSO:** once IT sends the app registration, set `SSO_MODE=oidc`, `ENTRA_TENANT_ID`, `ENTRA_CLIENT_ID` and `ENTRA_CLIENT_SECRET` in Variables (never commit the secret to git). The redirect URI IT registers must be `https://<your-domain>/auth/callback`. If you add a custom domain, set `ENTRA_REDIRECT_URI=https://<custom-domain>/auth/callback` and ask IT to add it too. You can then remove `TEST_LOGIN_PASSWORD`.
- **Publish mode before SSO:** switch it in the control panel. Until Huntington SSO is on, only admins and the emails invited in the panel can sign in, so students can't spend each other's runs.
- Railway needs a paid plan or trial credit; this app is small (one process, ~250 MB RAM).
