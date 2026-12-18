"""Application configuration loaded from environment variables and local .env files."""
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
if not os.getenv("SKIP_DOTENV"):  # Allows isolated runs to skip loading local .env
    load_dotenv(ROOT / ".env")

STATIC_DIR = ROOT / "app" / "static"

# Resumes and JDs are read by Perfox's extract_structured (app/parsing/service.py).
PARSER = "perfox"

# Perfox API credentials
PERFOX_BASE_URL = os.getenv("PERFOX_BASE_URL", "").rstrip("/")
PERFOX_API_KEY = os.getenv("PERFOX_API_KEY", "")
PERFOX_EXTRACT_MODEL = os.getenv("PERFOX_EXTRACT_MODEL", "").strip()
# WhatsApp notification settings for completed fill-in forms (PERFOX_MESSAGING_KEY overrides PERFOX_API_KEY).
PERFOX_MESSAGING_KEY = os.getenv("PERFOX_MESSAGING_KEY", "")
PERFOX_WHATSAPP_FROM = os.getenv("PERFOX_WHATSAPP_FROM", "").strip()
# The resume agent's id in Perfox: completed fill-in forms are emailed from its Email trigger's address (off when empty).
PERFOX_AGENT_ID = os.getenv("PERFOX_AGENT_ID", "").strip()
# A confirmation email to the candidate of every newly created profile (app/agent/notify.py), unless an outside sender sent the resume.
# Off unless CANDIDATE_EMAIL_ENABLED=true: until then no candidate is ever emailed. It goes out through CANDIDATE_EMAIL_AGENT_ID (a Perfox agent with an Email Sender; when empty,
# PERFOX_AGENT_ID), and a reply from the candidate lands in that agent. CANDIDATE_EMAIL_ONLY_TO limits it to these addresses or
# domains (comma separated, "@example.com" for a whole domain): for testing, so a real person is never emailed by mistake.
CANDIDATE_EMAIL_ENABLED = os.getenv("CANDIDATE_EMAIL_ENABLED", "false").strip().lower() == "true"
CANDIDATE_EMAIL_AGENT_ID = os.getenv("CANDIDATE_EMAIL_AGENT_ID", "").strip()
CANDIDATE_EMAIL_ONLY_TO = [x.strip().lower() for x in os.getenv("CANDIDATE_EMAIL_ONLY_TO", "").split(",") if x.strip()]
# The same for WhatsApp: the candidate of every newly created profile gets HR's approved WhatsApp template, sent from PERFOX_WHATSAPP_FROM,
# to the phone number on the resume. Off unless CANDIDATE_WHATSAPP_ENABLED=true. The template's name and language must be exactly what
# WhatsApp approved (one body parameter, {{1}}, the candidate's name). A number written without a country code gets
# CANDIDATE_WHATSAPP_COUNTRY_CODE (empty: such numbers are skipped). CANDIDATE_WHATSAPP_ONLY_TO is a test list of numbers.
CANDIDATE_WHATSAPP_ENABLED = os.getenv("CANDIDATE_WHATSAPP_ENABLED", "false").strip().lower() == "true"
CANDIDATE_WHATSAPP_TEMPLATE = os.getenv("CANDIDATE_WHATSAPP_TEMPLATE", "resume_received").strip()
CANDIDATE_WHATSAPP_LANGUAGE = os.getenv("CANDIDATE_WHATSAPP_LANGUAGE", "en").strip()
CANDIDATE_WHATSAPP_COUNTRY_CODE = os.getenv("CANDIDATE_WHATSAPP_COUNTRY_CODE", "91").strip().lstrip("+")
CANDIDATE_WHATSAPP_ONLY_TO = [x.strip() for x in os.getenv("CANDIDATE_WHATSAPP_ONLY_TO", "").split(",") if x.strip()]

# Who emails the resume agent: an email from one of these domains (or a subdomain of one) is from a recruiter and gets the full
# answer; an email from any other domain is from an applicant and gets only a short thank-you (app/agent/mcp_app.py, role_of).
# RECRUITER_EMAIL_DOMAINS (comma separated) replaces the list; with nothing valid in it the list below is used.
DEFAULT_RECRUITER_DOMAINS = ["skill-mine.com", "skill-mine.co", "skill-mine.co.in", "skill-mine.in", "scifi-sys.com"]
RECRUITER_EMAIL_DOMAINS = ([d for d in (x.strip().lower().lstrip("@").removeprefix("*.").rstrip(".")
                                        for x in os.getenv("RECRUITER_EMAIL_DOMAINS", "").split(",")) if d]
                           or DEFAULT_RECRUITER_DOMAINS)

# Questlight's matching service (its own semantic matching), started for each job created from a JD.
# Dev for now (temporary); UAT: https://uat-api.quest-light.com/matching
MATCHING_BASE_URL = os.getenv("MATCHING_BASE_URL", "https://dev-api.quest-light.com/matching")
# How many of the best candidates a job created from a JD is screened with.
JD_SCREEN_TOP = int(os.getenv("JD_SCREEN_TOP") or 3)

# Enables candidate PII redaction and masked PDF requests when true.
MASKING = os.getenv("MASKING_ENABLED", "false").lower() == "true"

# Max upload size in MB.
MAX_UPLOAD_MB = float(os.getenv("MAX_UPLOAD_MB") or 5)
MAX_UPLOAD_BYTES = int(MAX_UPLOAD_MB * 1024 * 1024)
MAX_UPLOAD_LABEL = f"{MAX_UPLOAD_MB:g} MB"

# Public base URL for generated /fill/{token} links (relative paths when not set).
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")

# MongoDB holds the audit log, the step traces and the Perfox usage. Everything about the deployment (hosts, replica set, SRV,
# credentials, TLS, pool size, timeouts) goes in the connection string, so scaling up is a config change.
MONGODB_URI = os.getenv("MONGODB_URI") or "mongodb://localhost:27017"
# Database: MONGODB_DB, else the database named in the URI, else this default.
MONGODB_DB = os.getenv("MONGODB_DB", "").strip()
DEFAULT_MONGODB_DB = "questlight_local"
# Collection names (overridable, so several environments can share one cluster).
AUDIT_COLLECTION = os.getenv("MONGODB_AUDIT_COLLECTION") or "audit_log"
TRACE_COLLECTION = os.getenv("MONGODB_TRACE_COLLECTION") or "trace_spans"
USAGE_EVENTS_COLLECTION = os.getenv("MONGODB_USAGE_EVENTS_COLLECTION") or "llm_perfox_usage_events"
USAGE_DAILY_COLLECTION = os.getenv("MONGODB_USAGE_DAILY_COLLECTION") or "llm_perfox_usage_daily"
BULK_BATCH_COLLECTION = os.getenv("MONGODB_BULK_BATCH_COLLECTION") or "bulk_batches"  # bulk resumes by email (app/agent/bulk.py)
BULK_FILE_COLLECTION = os.getenv("MONGODB_BULK_FILE_COLLECTION") or "bulk_files"
