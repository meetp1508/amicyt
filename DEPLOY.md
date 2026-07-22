# Deploy guide — Indian Stock Market AI (free tier)

There are **two ways to run the UI**:

1. **Tailwind frontend (primary, recommended)** — a lightweight static site in `frontend/web/`
   (Tailwind + vanilla JS, matches the "Amicyt" design) served by the FastAPI app
   (`backend/main.py`), which also answers its `/ask`, `/feedback`, `/ticker` calls. One
   process serves both the page and the API.
2. **Streamlit app (fallback, zero-JS)** — `frontend/app.py` calls the orchestrator directly;
   handy for Streamlit Community Cloud and Google-login saved chats.

A GitHub Actions cron keeps the data fresh and Supabase awake.

## Prerequisites (one-time)
- A GitHub account, a [Supabase](https://supabase.com) project (schema applied — see
  `db/schema.sql`), and a [Google AI Studio](https://aistudio.google.com/apikey) key.
- The trained model `prediction_engine/model.pkl` is committed (the prediction tool needs it).
  If it's missing, run `python -m prediction_engine.train` first.

### Upgrading an existing deployment to v4
`db/schema.sql` is idempotent — **re-apply the whole file** in the Supabase SQL editor. It adds:
- `corporate_events` (the earnings flag on `get_prediction`), and
- `interaction_log.session_id` (groups a conversation's turns).

Both are handled gracefully if you *don't*: the events lookup is best-effort, and `log_interaction`
retries without the new column. But you'll silently lose both features, with no error anywhere.

Two other things this upgrade needs, and they are **not** optional:
- **`pip install -r requirements.txt` again.** The 6-month model is now an ensemble whose members
  include LightGBM, so `model.pkl` will not unpickle without it and every prediction fails.
- **Nifty 50 + India VIX must exist as instruments.** The daily cron creates them on its first run
  (`ensure_market_indices()`); until then, predictions fall back to fetching the Nifty live from
  yfinance and the volatility-regime block is simply absent. To do it now:
  `python -c "from data_pipeline.ingest_prices import ensure_market_indices; ensure_market_indices()"`

## 1. Push to GitHub
```bash
git init
git add .
git commit -m "Indian Stock Market AI — steps 0-5"
git branch -M main
git remote add origin https://github.com/<you>/<repo>.git
git push -u origin main
```
`.env` and `.streamlit/secrets.toml` are gitignored — your keys stay local. Make the repo
**public** so GitHub Actions minutes are unlimited.

## 2. Deploy the app → Streamlit Community Cloud
1. Go to [share.streamlit.io](https://share.streamlit.io) → **New app** → pick your repo/branch.
2. Set **Main file path** to `frontend/app.py`.
3. Open **Advanced settings → Secrets** and paste the contents of
   `.streamlit/secrets.toml.example` with your real values (`GEMINI_API_KEY`, `SUPABASE_URL`,
   `SUPABASE_KEY`, `SUPABASE_SERVICE_KEY`, `SUPABASE_DB_PASSWORD`, and optionally `EMBED_MODEL`,
   `GEMINI_MODEL`, plus the `[auth]` block below for Google login).
4. Deploy. First build installs `requirements.txt` (a few minutes). You get a public URL.

> Free-tier note: `gemini-2.5-flash` allows only ~20 requests/**day**; each question costs a
> few. Use `GEMINI_MODEL = "gemini-2.5-flash-lite"` for more headroom, or enable API billing.

## 2b. Enable Google login (saved user sessions)
Without this the app still runs — anonymous, chats aren't saved. To turn on sign-in:
1. **Service key:** Supabase → **Project Settings → API → `service_role`** key → set
   `SUPABASE_SERVICE_KEY` in secrets (needed because the chat tables are RLS-protected).
2. **Google OAuth client:** [Google Cloud Console](https://console.cloud.google.com/) →
   *APIs & Services → Credentials → Create Credentials → OAuth client ID → Web application*.
   Under **Authorized redirect URIs** add both:
   - `http://localhost:8501/oauth2callback` (local)
   - `https://<your-app>.streamlit.app/oauth2callback` (deployed)
   Copy the **Client ID** and **Client secret**.
3. **Secrets `[auth]` block** (in Streamlit Secrets, or `.streamlit/secrets.toml` locally):
   ```toml
   [auth]
   redirect_uri = "https://<your-app>.streamlit.app/oauth2callback"   # localhost:8501 locally
   cookie_secret = "<any long random string>"
   client_id = "<google client id>"
   client_secret = "<google client secret>"
   server_metadata_url = "https://accounts.google.com/.well-known/openid-configuration"
   ```
4. Redeploy / restart. A **Sign in with Google** button appears; signing in gives each user a
   saved-conversations sidebar.

## 3. Turn on the daily cron → GitHub Actions
1. Repo **Settings → Secrets and variables → Actions → New repository secret**: add
   `SUPABASE_URL`, `SUPABASE_KEY`, `SUPABASE_DB_PASSWORD`, `GEMINI_API_KEY` (and `NEWSAPI_KEY`
   if used).
2. The workflow `.github/workflows/daily_pipeline.yml` runs `python -m data_pipeline.run_daily`
   daily (refresh cached prices + ping Supabase). Trigger a test run from the **Actions** tab
   (**Run workflow**).

## 4. Tailwind frontend + API → Render (recommended)
The FastAPI service serves the `frontend/web/` UI **and** the API from one process:
- New **Web Service** from the repo, runtime Python.
- Build: `pip install -r requirements.txt` · Start: `uvicorn backend.main:app --host 0.0.0.0 --port $PORT`
- Add the same env vars as secrets.
- The UI is at `/`; endpoints are `GET /health`, `POST /ask` (accepts `{message, history,
  conversation_id}`), `POST /feedback`, `GET /ticker` (live NIFTY/SENSEX/BANK NIFTY),
  `GET/POST/PATCH/DELETE /conversations…` (saved chats), and `/auth/*` (Google login).
- Tailwind + fonts + markdown libs load from public CDNs at runtime (no build step). To go
  fully offline/self-hosted, swap the CDN `<script>`/`<link>` tags in `frontend/web/index.html`
  for a vendored Tailwind build and local font/JS files.

### 4b. Login on the Tailwind frontend (optional)
The sidebar "Log in" button opens a modal with **two** ways to sign in: **Continue with Google**
and **email + password**. Anonymous users can still chat (nothing saved); signed-in users get
the resumable **Recent** list. Both methods key saved chats by email, so the same address gets
the same history either way.

**Email/password** needs the `users` table — apply `db/schema.sql` (or just its `users` block)
to your Supabase once. Passwords are PBKDF2-SHA256 hashed (stdlib) in an RLS-protected table
reached only via the service-role key. Set `AUTH_SECRET` (signs the login cookie).

**Google** — to enable Continue-with-Google:
1. Create an **OAuth 2.0 Web client** (Google Cloud Console → APIs & Services → Credentials).
2. Add **Authorised redirect URIs**: `http://localhost:8000/oauth2callback` (local) and
   `https://<your-service>/oauth2callback` (deployed).
3. Set env vars: `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `AUTH_SECRET` (any long random
   string). Behind a proxy where the callback host differs, set `OAUTH_REDIRECT_URI` explicitly.
Saved chats reuse the same Supabase `conversations`/`messages` tables (RLS-protected, reached
via the service-role key) as the Streamlit app — so login works the same on both UIs.

## Local run
```bash
source .venv/bin/activate

# Tailwind frontend + API (one process) — open http://localhost:8000
uvicorn backend.main:app --reload

# OR the Streamlit fallback UI — http://localhost:8501
streamlit run frontend/app.py
```
