"""Tells whoever sent a resume how its fill-in form ended, through Perfox: on WhatsApp with POST /messages (WhatsApp only),
on email with POST /outbound (sent as written, from the address on the agent's Email trigger)."""
import httpx

from app import net, settings
from app.intake import matching

TIMEOUT_S = 8
EMAIL_MAX = 2000  # Perfox's limit for an outbound opening message
SCREENING_WORDS = {"screened": "added to Screening", "already": "already on this job", "failed": "Screening failed",
                   "skipped": "not screened"}


def _name(intake) -> str:
    return " ".join(str((intake.parsed or {}).get("name") or "").split())


def message_for(intake) -> str:
    """The WhatsApp text: what happened to the profile, then the roles. Short, WhatsApp style (*bold* with single asterisks)."""
    profile = intake.profile or {}
    name = _name(intake)
    who = f"*{name}*" if name else "The candidate"
    code = profile.get("applicantId")
    code = f" ({code})" if code else ""
    if profile.get("status") == "duplicate":
        head = f"{who}{code} is already in Questlight, so nothing was changed."
    else:
        head = f"Profile created for {who}{code}."
    roles = intake.roles or {}
    matches = [m for m in roles.get("matches") or [] if (m.get("screening") or {}).get("status") in ("screened", "already")]
    if profile.get("status") != "created":
        return head
    if matches:
        lines = [f"- {m['title']} ({round(m['score'])}/100)" + (f" - {matching.status_words(m)}" if m.get("status") else "")
                 for m in matches[:3]]
        return head + "\nAdded to Screening for:\n" + "\n".join(lines)
    if roles.get("status") == "no_strong_match":
        return head + "\nNo role is a strong match yet."
    return head


def _score(value) -> str:
    try:
        return f"{round(float(value), 1):g}"
    except (TypeError, ValueError):
        return "?"


def email_for(intake) -> str:
    """The email: plain text in the agent's email style ("Hi," to "Recruitment Team"), with the profile and up to 3 roles.
    Never the candidate's own email address or phone number."""
    profile = intake.profile or {}
    resume = f" ({intake.name})" if getattr(intake, "name", "") else ""
    name, code = _name(intake), profile.get("applicantId")
    total = (intake.parsed or {}).get("total_experience") or {}
    candidate = (["Candidate"] + ([f"- Name: {name}"] if name else []) + ([f"- Candidate ID: {code}"] if code else [])
                 + ([f"- Experience: {total.get('years') or 0} years {total.get('months') or 0} months"] if total else []))
    if profile.get("status") == "duplicate":
        parts = [f"The form for the resume{resume} has been submitted. This candidate is already in Questlight, so nothing was "
                 "created or changed."]
        if len(candidate) > 1:
            parts.append("\n".join(candidate[:3]))  # name and ID: the experience is what the resume says, not what Questlight has
    else:
        parts = [f"The form for the resume{resume} has been submitted, and the profile has been created in Questlight."]
        if len(candidate) > 1:
            parts.append("\n".join(candidate))
        roles = intake.roles or {}
        lines = []
        shown = (roles.get("matches") or [])[:3]
        for n, m in enumerate(shown, 1):
            said = SCREENING_WORDS.get((m.get("screening") or {}).get("status") or "")
            status = matching.status_words(m)
            lines.append(f"{n}. {m.get('title') or 'A role'} ({m.get('jobId') or '?'})" + (f" - Status: {status}" if status else "")
                         + f" - score {_score(m.get('score'))}/100" + (f" - {said}" if said else ""))
        if lines:
            parts.append("Top matching roles\n" + "\n".join(lines))
            notice = matching.inactive_notice(shown)
            if notice:  # some of these jobs are on hold or closed
                parts.append(notice)
        elif roles.get("status") == "no_strong_match":
            parts.append("No role is a strong match (none scored 40 or more).")
    text = "Hi,\n\n" + "\n\n".join(parts) + "\n\nRegards,\nRecruitment Team"
    return text[:EMAIL_MAX]


def _key() -> str:
    """PERFOX_MESSAGING_KEY when set (a send-only key), else the key that reads resumes (PERFOX_API_KEY) as long as it carries the
    conversations:write scope; without that scope Perfox answers 403 and the message is simply not sent."""
    key = (settings.PERFOX_MESSAGING_KEY or settings.PERFOX_API_KEY or "").strip()
    return key[7:].strip() if key.lower().startswith("bearer ") else key


def _refusal(resp: httpx.Response) -> str:
    code = ""
    try:
        got = resp.json()
        code = got.get("error") or got.get("code") or ""
        if isinstance(code, dict):
            code = code.get("code") or ""
    except (ValueError, AttributeError):
        pass
    return f"HTTP {resp.status_code}" + (f" ({code})" if code else "")


async def _send(path: str, body: dict, what: str, timeout: float = TIMEOUT_S) -> tuple[dict | None, dict]:
    """POSTs to Perfox. Returns (a failed result, or None when Perfox accepted it, and what Perfox answered).
    A failed result carries "http" (Perfox's status code) when Perfox answered at all, and none when it could not be reached or
    did not answer in time: that is how a caller tells a hiccup worth trying again from a refusal that will repeat."""
    try:
        async with net.client(timeout) as client:
            resp = await client.post(f"{settings.PERFOX_BASE_URL}{path}", headers={"Authorization": f"Bearer {_key()}"}, json=body)
    except httpx.HTTPError as exc:
        return {"status": "failed", "message": f"the {what} could not be sent ({type(exc).__name__})"}, {}
    if resp.status_code not in (200, 201, 202):
        return {"status": "failed", "message": f"Perfox refused the {what}: {_refusal(resp)}", "http": resp.status_code}, {}
    try:
        got = resp.json()
    except ValueError:
        got = {}
    return None, got if isinstance(got, dict) else {}


async def _whatsapp(intake, phone: str) -> dict:
    if not (phone and _key() and settings.PERFOX_WHATSAPP_FROM and settings.PERFOX_BASE_URL):
        why = ("no WhatsApp number or email address was forwarded with this file" if not phone else
               "PERFOX_WHATSAPP_FROM, a Perfox key or PERFOX_BASE_URL is not set")
        return {"status": "skipped", "message": why}
    intake.notified = True  # whatever happens next, one attempt per file: a retry could message the recruiter twice
    failed, _ = await _send("/messages", {"to": phone, "from": settings.PERFOX_WHATSAPP_FROM, "channel": "whatsapp",
                                          "text": message_for(intake)}, "WhatsApp message")
    return failed or {"status": "sent", "message": "the outcome was sent to the recruiter on WhatsApp"}


async def _email(intake, address: str) -> dict:
    if not (_key() and settings.PERFOX_AGENT_ID and settings.PERFOX_BASE_URL):
        return {"status": "skipped", "message": "PERFOX_AGENT_ID, a Perfox key or PERFOX_BASE_URL is not set"}
    intake.notified = True  # one attempt per file, as on WhatsApp
    failed, got = await _send("/outbound", {"agent_id": settings.PERFOX_AGENT_ID, "channel": "email", "to": address,
                                            "opening_message": email_for(intake)}, "email")
    if failed:
        return failed
    if got.get("send_authorized") is False:  # the conversation started, but the agent has no Email Sender, so nothing went out
        return {"status": "failed", "message": "Perfox did not send the email: the agent has no Email Sender (send_authorized false)"}
    return {"status": "sent", "message": "the outcome was emailed to whoever sent the resume"}


async def form_result(intake) -> dict:
    """Sends the outcome of a submitted form to whoever sent the resume, once per file: on WhatsApp to the recruiter's number,
    on email to the address the resume came from. Returns {"status": sent | skipped | failed, "message"}; it never raises."""
    if getattr(intake, "notified", False):
        return {"status": "skipped", "message": "already told"}
    phone, address = getattr(intake, "notify_phone", ""), getattr(intake, "notify_email", "")
    if address and not phone:
        step, result = "notify_email", await _email(intake, address)
    else:
        step, result = "notify_whatsapp", await _whatsapp(intake, phone)
    intake.run.log(step, result["status"], result["message"])  # outcomes only: never the number or the address
    return result
