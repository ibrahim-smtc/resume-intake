# Questlight Resume & JD Intake MCP Server

FastAPI application and MCP server integrating **Perfox** document extraction with **Questlight** ATS workflows.

Recruiters interact via a Perfox agent (WhatsApp or chat over `POST /mcp`) or the built-in web UI (`/`). Uploaded resumes and job descriptions are validated locally, parsed via Perfox `extract_structured`, loaded into Questlight, and matched/screened against Questlight jobs (whatever their status: Active, On Hold, Closed...) or existing candidates.

## Workflow Overview

- **Resume Intake (`app/pipeline.py`):** File validation (size, type, ZIP/DOCX bounds) -> rule-based junk/JD classification -> existing-candidate check by email (`GET /applicants/{email}`) -> structured extraction -> Questlight profile creation (or fill-in form `/fill/{token}` when required fields are missing) -> job scoring (every job that is not deleted, each shown with its status) and top-3 Screening attachment.
- **JD Intake (`app/job_pipeline.py`):** File/text validation -> JD extraction -> duplicate open-job check -> Questlight job creation -> semantic matching trigger -> ranking existing candidates and Screening strong matches.

## Project Structure

```text
app/
  main.py            FastAPI entrypoint (MCP mount, JSON APIs, web pages)
  settings.py        Environment configuration loader
  security.py        HTTP Basic guard (optional password)
  net.py             Shared SSL context httpx client factory
  pipeline.py        Resume intake orchestrator
  job_pipeline.py    Job description intake orchestrator
  intake/            Validation, junk rules, Questlight API client, matching & ranking
  parsing/           Perfox extraction client, normalization, verification, /parsing/* routes
  agent/             FastMCP server (/mcp), 9 MCP tools, session store, /fill/{token}, WhatsApp notify
  observability/     MongoDB audit log (/log), span tracing (/trace) and Perfox token usage
  static/            Web UI, audit/trace viewers, and fill-in form assets
docs/
  perfox-agent-setup.md   Perfox MCP integration, prompt, and webhook configuration
run.py               Local development server (uvicorn)
```

## Local Setup

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
python run.py
```

A MongoDB must be running for the audit log and traces (locally: install MongoDB Community Server, e.g. `winget install MongoDB.Server`; the default URI is `mongodb://localhost:27017`). If it is down, uploads still work but the audit log, traces and usage are not recorded, and a warning is printed.

Server starts at `http://127.0.0.1:8000` (`/` chat UI, `/classic` direct upload, `/log` audit log, `/trace` step timings, `/mcp` MCP endpoint).

For local Perfox testing over HTTPS, expose port `8000` with Cloudflare quick tunnel (`cloudflared tunnel --url http://127.0.0.1:8000`). Without `APP_PASSWORD` the pages are open, tunnel or not.

## Environment Variables

See [`.env.example`](.env.example) for the complete list. Key variables:

| Variable | Purpose |
|---|---|
| `QUESTLIGHT_TOKEN` | Questlight API bearer token (10-day validity) |
| `PERFOX_API_KEY`, `PERFOX_BASE_URL` | Perfox API credentials (`documents:extract` scope) |
| `MCP_TOKEN` | Bearer token enforced on `POST /mcp` |
| `PERFOX_WEBHOOK_URL`, `PERFOX_WEBHOOK_SECRET` | Connects the web chat UI (`/api/chat`) to the Perfox webhook trigger |
| `PERFOX_WHATSAPP_FROM`, `PERFOX_MESSAGING_KEY` | Optional WhatsApp notification after `/fill/{token}` submission |
| `PERFOX_AGENT_ID` | Optional. The resume agent's Perfox id: emails the `/fill/{token}` result to whoever emailed the resume |
| `CANDIDATE_EMAIL_ENABLED`, `CANDIDATE_EMAIL_AGENT_ID`, `CANDIDATE_EMAIL_ONLY_TO` | Optional. The confirmation email to the candidate of every newly created profile (sent by itself, not for an outside sender, who is thanked in the reply). Off unless `CANDIDATE_EMAIL_ENABLED=true`; sent through `CANDIDATE_EMAIL_AGENT_ID` (default `PERFOX_AGENT_ID`); `CANDIDATE_EMAIL_ONLY_TO` is a test list of addresses or `@domain` that limits who may get it. See `docs/perfox-agent-setup.md` |
| `CANDIDATE_WHATSAPP_ENABLED`, `CANDIDATE_WHATSAPP_TEMPLATE`, `CANDIDATE_WHATSAPP_LANGUAGE`, `CANDIDATE_WHATSAPP_COUNTRY_CODE`, `CANDIDATE_WHATSAPP_ONLY_TO` | Optional. HR's approved WhatsApp template sent to the phone number on the resume of every newly created profile, from `PERFOX_WHATSAPP_FROM` (needs a key with `conversations:write`). Off unless `CANDIDATE_WHATSAPP_ENABLED=true`. The template name (default `resume_received`) and language (default `en`) must be exactly what WhatsApp approved. `CANDIDATE_WHATSAPP_COUNTRY_CODE` (default `91`) is put in front of a 10-digit number; `CANDIDATE_WHATSAPP_ONLY_TO` is a test list of numbers. See `docs/perfox-agent-setup.md` |
| `RECRUITER_EMAIL_DOMAINS` | Optional. Who counts as a recruiter when an email reaches the agent: an address on one of these domains (comma separated, subdomains included) gets the full answer; any other sender is an applicant and gets only a thank-you. Empty = `skill-mine.com`, `skill-mine.co`, `skill-mine.co.in`, `skill-mine.in`, `scifi-sys.com`. See `docs/perfox-agent-setup.md` |
| `BULK_MAX_FILES` | Optional. The most files taken at once, from one email with several resumes or from the page's several-file upload (default 20). The summary email for an emailed batch needs `PERFOX_AGENT_ID` |
| `BULK_REPLY_WAIT_S` | Optional. How long `queue_resumes` / `batch_result` wait for a batch (default 22 seconds, under Perfox's 30 s limit on a tool call). When the agent asks to wait (`wait: true` in `queue_resumes`), a batch that finishes in time is answered in the agent's own reply, which stays in the sender's email thread. `0` turns waiting off: the agent says "received" and the summary is emailed (as a new conversation, with Perfox's subject) |
| `APP_PASSWORD` | Optional HTTP Basic Auth password protecting UI and JSON routes |

## Deploying to a company cloud or container

The app is a plain ASGI application (`app.main:app`, Python 3.12+). Start it with:

```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

`run.py` is for development only (it binds to 127.0.0.1 and reloads on change). Configuration is by environment variables only (see [`.env.example`](.env.example)); no `.env` file is needed in a container (one is only read if it exists). Logs go to stdout and stderr.

**Run exactly one replica with one worker.** The agent's working state lives in the memory of the process: the files it is working on, the fill-in form links, the "still working, call again" bookkeeping and the job and candidate caches. A second worker or replica would not see another's state (Perfox's tool calls cannot be pinned to one instance), so a follow-up call would answer "no file found for that reference". Running more than one needs that state moved to a shared store such as Redis first. A restart loses whatever was in progress (files are kept for 30 minutes anyway); a recruiter just sends the file again. Resumes sent in bulk by email are the exception: their queue is kept in MongoDB, so after a restart the worker carries on and the summary email still goes out (the fill-in links in it still die with a restart).

**Settings that must be set** (the defaults suit development, not production):

| Setting | Why |
|---|---|
| `QUESTLIGHT_BASE_URL`, `MATCHING_BASE_URL` | Both default to dev (`dev-api.quest-light.com`) for now. UAT (`uat-api.quest-light.com`) is the other option: set both to it to switch back. `QUESTLIGHT_TOKEN` must be one issued for the same environment |
| `QUESTLIGHT_UI_URL` | Where recruiters open Questlight in a browser (`https://questlight.skill-mine.com` for production). Used for the link on every candidate ID, for a profile just created and for a candidate who is already in Questlight (`<it>/profiles/CAN-151226-00013`). Optional on dev and UAT: it is worked out from `QUESTLIGHT_BASE_URL` (`dev-api.quest-light.com` gives `dev.quest-light.com`). Set it on production, where it cannot be worked out; without it the ID is shown without a link |
| `QUESTLIGHT_TOKEN` | Valid for 10 days. Ask the Questlight team for a service account or API key; until then it must be renewed and the app restarted |
| `PUBLIC_BASE_URL` | The address people reach the app at, e.g. `https://intake.example.com`. Without this the fill-in form links sent on WhatsApp or by email are `/fill/<token>` with no host and do not open on a phone |
| `MCP_TOKEN` | Bearer token required on `POST /mcp` (register the same value in the Perfox integration) |
| `APP_PASSWORD` | Without it the pages, the audit log and the upload APIs are open to anyone who can reach the URL. `/parsing/*` has no login in any case: keep it off the public internet, or put the company's SSO or ingress authentication in front |
| `MCP_FILE_HOSTS` | Comma-separated hosts the agent may download resumes from (Perfox's file storage host; the `[mcp] downloaded N bytes from <host>` log line shows it). **Set it in every deployment**: empty means any https host, including addresses inside the company network |
| `MONGODB_URI` | Connection string of the MongoDB that holds the audit log, traces and Perfox usage (default `mongodb://localhost:27017`). Hosts, replica set, SRV, credentials, TLS, pool size and timeouts all go in the string. Use a MongoDB with authentication turned on, and keep the string out of git and logs. The user needs read and write on the database; the app creates its six collections and their indexes itself on first use (if the user may not create indexes, it prints one warning and carries on, and a DBA can create them). A MongoDB that is down, or credentials that are refused, are given up on after 5 s (set `serverSelectionTimeoutMS` in the string to change that) and are not tried again for 60 s, so intake carries on without logging instead of stalling; each skipped write prints an `[audit] WARNING` line, and `/log` and `/trace` answer 503 meanwhile |
| `MONGODB_DB` | Database name. Default: the database named in the URI, else `questlight_local`: set it to the production database |

**MongoDB collections.** The app creates these, and their indexes, on first use; apart from the two `bulk_` ones (see below), they hold no resume text or candidate details (times are stored in IST, with the +05:30 offset):

| Collection | Holds | Indexes |
|---|---|---|
| `audit_log` | one document per decision of an upload (step, decision, reason, file name and hash, Questlight ID) | `run_id`, `ts` |
| `trace_spans` | one document per step of a run (timing, status, tokens) | `(trace_id, seq)`, `parent_id` |
| `llm_perfox_usage_events` | one document per Perfox parse call (tokens, duration, status) | `(trace_id, span_id)` unique, `ts` |
| `llm_perfox_usage_daily` | the usage rolled up per day, provider and model | `(day, provider, model)` unique |
| `bulk_batches` | one document per bulk email: the sender's address, status, the summary's outcome (`summary`: `in_reply` when it went into the agent's own reply, else sent or failed, how many emails, how many fill-in forms were needed and how many links went out, tries). While the agent waits it holds `reply_until` and `waits`; while an emailed summary is being sent it holds the email text (`outbox`). Removed after 14 days | `status`, `created` (TTL 14 days) |
| `bulk_files` | one document per file of a bulk email: its name and, **only until it is read**, the file itself; then its outcome (candidate name and Questlight ID, what is missing). Removed after 14 days | `(status, created, seq)`, `batch_id`, `created` (TTL 14 days) |

Collection names can be changed with `MONGODB_AUDIT_COLLECTION`, `MONGODB_TRACE_COLLECTION`, `MONGODB_USAGE_EVENTS_COLLECTION`, `MONGODB_USAGE_DAILY_COLLECTION`, `MONGODB_BULK_BATCH_COLLECTION` and `MONGODB_BULK_FILE_COLLECTION`.

**Questlight's AI cost dashboards (optional).** Each Perfox parse call can also be written to Questlight's shared `llm_usage_events` and `llm_usage_daily` collections, in the schema Questlight's own services use. Off until both `LLM_USAGE_MONGO_URL` and `LLM_USAGE_DB_NAME` are set. The app never creates those collections or their indexes: run Questlight's `scripts/create-llm-usage-indexes.js` on that database first. The MongoDB user needs only insert and update on the two collections. Events are queued and written in the background, so a parse never waits for this MongoDB. When a write fails, the events are printed as `LLM_USAGE_EVENT {json}` lines (with `not_written` naming what is missing) and that MongoDB is skipped for 30 s. No cost is recorded, because Perfox doesn't report one.

| Setting | Purpose |
|---|---|
| `LLM_USAGE_MONGO_URL`, `LLM_USAGE_DB_NAME` | Questlight's usage MongoDB and database. Both are needed to turn the writer on |
| `PERFOX_EXTRACT_MODEL` | Optional. The model name written on each event, since Perfox doesn't send it (default `unreported`). Also shown on `/trace` |

Everything else is fixed: service `resume-agent-mcp`, provider `perfox`, operations `resume.extract` and `jd.extract`, the tenant and user from `QUESTLIGHT_TOKEN`, and writes every 5 s or 200 events.

**Network:**
- The ingress or load balancer must allow request bodies up to `MAX_UPLOAD_MB` (default 5 MB; nginx's default limit is 1 MB, which would refuse most resumes) and wait at least **300 s** for a response on `/mcp`. The page routes (`/api/chat`, `/api/process`, the fill-in form's submit) answer at once with an id and the page polls `GET /api/chat/{id}`, `/api/process/{id}` and `/api/form/{token}/job/{id}` every few seconds (several files attached at once go to `POST /api/bulk`, which also answers at once, and the page polls `GET /api/bulk/{id}`) (`app/tasks.py`, `static/poll.js`), so none of them holds a request open for long: they work behind a proxy such as Cloudflare, which cuts a request after 100 s with a 524. Route those paths too (`/api/*`, `/static/*`, `/fill/*`).
- Outbound HTTPS is needed to the Perfox API, the Questlight API and matching service, and the file storage Perfox links point to.
- `GET /parsing/health` answers 200 without a login and suits a liveness probe.

**Long-running tool calls.** Perfox gives up on an MCP tool call after 30 s. Long parse and create calls therefore answer `status: "still_working"` after 24 s (`PROCESS_SOFT_DEADLINE_S`) while the work continues in the background; the agent's next call for the same file joins it and gets the finished result.
