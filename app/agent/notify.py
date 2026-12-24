"""Tells whoever sent a resume how its fill-in form ended, through Perfox: on WhatsApp with POST /messages (WhatsApp only),
on email with POST /outbound (sent as written, from the address on the agent's Email trigger)."""
import time

import httpx

from app import net, settings
from app.emails import EMAIL_RE
from app.intake import matching, questlight

TIMEOUT_S = 8
EMAIL_MAX = 2000  # Perfox's limit for an outbound opening message
# The candidate has not written to the agent, so there is no email thread to take a subject from: without one Perfox uses the first
# line of the message ("Hi Ravi,"). Perfox's optional "subject" on /outbound (email only) sets it.
CANDIDATE_SUBJECT = "Skillmine Technologies - Hiring Alerts - Application Successfully Received"  # the subject UAT asked for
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
    url = questlight.link_for(profile)  # the profile's page, on its own line so WhatsApp makes it clickable
    if profile.get("status") == "duplicate":
        head = f"{who}{code} is already in Questlight. Please check the profile" + (f":\n{url}" if url else ".")
    else:
        head = f"Profile created for {who}{code}." + (f"\nProfile: {url}" if url else "")
    roles = intake.roles or {}
    matches = [m for m in roles.get("matches") or [] if (m.get("screening") or {}).get("status") in ("screened", "already")]
    if profile.get("status") != "created":
        return head
    mailed = candidate_email_note(getattr(intake, "candidate_email", None))
    if mailed:
        head += "\n" + mailed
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
    if getattr(intake, "sender_role", "") == "applicant":  # someone outside the company: thank you, nothing from our side
        return thanks_for_intake(intake, email=True)
    profile = intake.profile or {}
    resume = f" ({intake.name})" if getattr(intake, "name", "") else ""
    name, code = _name(intake), profile.get("applicantId")
    shown_code = questlight.id_link(code, questlight.link_for(profile))  # the code links to the profile in Questlight
    total = (intake.parsed or {}).get("total_experience") or {}
    candidate = (["Candidate"] + ([f"- Name: {name}"] if name else []) + ([f"- Candidate ID: {shown_code}"] if code else [])
                 + ([f"- Experience: {total.get('years') or 0} years {total.get('months') or 0} months"] if total else []))
    if profile.get("status") == "duplicate":
        parts = [f"The form for the resume{resume} has been submitted. This candidate is already in Questlight, so no new profile was "
                 "created. Please check the profile there."]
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
        mailed = candidate_email_note(getattr(intake, "candidate_email", None))
        if mailed:
            parts.append(mailed)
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


# ---------- a file in a format that is not taken ----------
# Sent by the server itself, whatever the agent writes in its own reply: whoever sent the file (a recruiter or an applicant) is told
# plainly which formats are taken. Once per file (or per bulk email): asking again about the same file sends nothing more.

FORMAT_SUBJECT = "Skillmine Technologies - Hiring Alerts - File Format Not Accepted"
FORMAT_RULE = ("Resumes are accepted only as PDF, DOC or DOCX files (job descriptions as PDF, DOC, DOCX or TXT files). "
               "Please send it again in one of these formats.")
FORMAT_REPEAT_S = 24 * 3600
_format_sent: dict[str, float] = {}  # key -> when the notice went out


def _shown_name(name) -> str:
    """The file name as it may be written in the notice: no path, no control characters, not too long."""
    name = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = " ".join("".join(ch for ch in name if ch.isprintable()).split())
    return (name[:77] + "...") if len(name) > 80 else (name or "the file")


def format_notice(names: list) -> str:
    """The notice, as plain text in the agent's email style."""
    shown = [_shown_name(n) for n in names] or ["the file"]
    what = shown[0] if len(shown) == 1 else ", ".join(shown[:-1]) + " and " + shown[-1]
    verb = "was" if len(shown) == 1 else "were"
    body = f"{what} {verb} not accepted. {FORMAT_RULE}"
    return f"Hi,\n\n{body}\n\nRegards,\nRecruitment Team"[:EMAIL_MAX]


def _already_told(key: str) -> bool:
    now = time.time()
    for k, at in list(_format_sent.items()):  # forget the old ones so the dict never grows for good
        if now - at > FORMAT_REPEAT_S:
            _format_sent.pop(k, None)
    if not key:
        return False
    if key in _format_sent:
        return True
    _format_sent[key] = now
    return False


async def wrong_format(names: list, email: str = "", phone: str = "", key: str = "") -> dict:
    """Emails (POST /outbound) and/or WhatsApps (POST /messages) the sender the format notice. Never raises.
    Returns {"status": sent | skipped | failed, "message": ...}."""
    email, phone = (email or "").strip(), (phone or "").strip()
    if not (email or phone):
        return {"status": "skipped", "message": "no email address or WhatsApp number came with this file"}
    if _already_told(key):
        return {"status": "skipped", "message": "the sender was already told about this file's format"}
    text, done, problems = format_notice(names), [], []
    try:
        if email:
            if _key() and settings.PERFOX_AGENT_ID and settings.PERFOX_BASE_URL:
                failed, got = await _send("/outbound", {"agent_id": settings.PERFOX_AGENT_ID, "channel": "email", "to": email,
                                                        "subject": FORMAT_SUBJECT, "opening_message": text}, "format notice email")
                if not failed and got.get("send_authorized") is False:
                    failed = {"message": "Perfox did not send the format notice email: the agent has no Email Sender"}
                (problems.append(failed["message"]) if failed else done.append("email"))
            else:
                problems.append("the format notice email was not sent: PERFOX_AGENT_ID, a Perfox key or PERFOX_BASE_URL is not set")
        if phone:
            if _key() and settings.PERFOX_WHATSAPP_FROM and settings.PERFOX_BASE_URL:
                failed, _ = await _send("/messages", {"to": phone, "from": settings.PERFOX_WHATSAPP_FROM, "channel": "whatsapp",
                                                      "text": text}, "format notice WhatsApp message")
                (problems.append(failed["message"]) if failed else done.append("WhatsApp"))
            else:
                problems.append("the format notice was not sent on WhatsApp: PERFOX_WHATSAPP_FROM, a Perfox key or PERFOX_BASE_URL is not set")
    except Exception as exc:  # a notice must never break the intake
        problems.append(f"the format notice could not be sent ({type(exc).__name__})")
    for p in problems:
        print(f"[notify] WARNING: {p}", flush=True)
    if done:
        return {"status": "sent", "message": f"the sender was told by {' and '.join(done)} that the file's format is not accepted"}
    if key:
        _format_sent.pop(key, None)  # nothing went out: a later try may send it
    return {"status": "failed", "message": "; ".join(problems)}


# ---------- the candidate's own confirmation email ----------
# Sent by itself, to the address on the resume, when a profile has just been created and CANDIDATE_EMAIL_ENABLED is on: whoever
# sent the resume from a company address (or on the web page or WhatsApp). Never for a candidate who is already in Questlight,
# never when the email came from an outside sender (they are thanked in the reply itself), and never to an address outside
# CANDIDATE_EMAIL_ONLY_TO when that is set.

def plain_name(name) -> str:
    """The name as it may be written in a message that goes out from the company: "" when it is missing or is not a plain name
    (letters, spaces, dots, apostrophes, hyphens), because the name comes from the resume and nothing else is allowed into it."""
    name = " ".join(str(name or "").split())
    if not name or len(name) > 80 or not all(ch.isalpha() or ch in " .'’-" for ch in name):
        return ""
    if name.isupper() or name.islower():  # "RAVI KUMAR" or "ravi kumar": written as a name
        name = name.title()
    return name


def greeting_for(name) -> str:
    """"Dear Ravi Kumar,", or "Dear Candidate," when the name is missing or is not a plain name (see plain_name)."""
    name = plain_name(name)
    return f"Dear {name}," if name else "Dear Candidate,"


def candidate_greeting(intake) -> str:
    return greeting_for(_name(intake))


# The wording HR approved for the candidate's confirmation (email and WhatsApp): nothing is added to it, not even a sign-off.
CANDIDATE_THANKS = (
    "Thank you for sharing your profile with Skillmine Technologies!"
    "\n\nWe are pleased to confirm that we have successfully received your application. Our recruitment team will review your profile "
    "and assess it against our current opportunities."
    "\n\nIf your skills, experience, and qualifications align with any of our open positions, our team will reach out to you with "
    "further details."
    "\n\nWe appreciate your interest in being a part of Skillmine.")


def thanks_for(name) -> str:
    """HR's thank-you with its greeting: what the candidate reads, and what an outside sender (an applicant) is told once their profile
    exists. Plain text, no link, nothing from the recruiter's side (no job, score or candidate code), the same for a new profile and for
    a candidate who was already in Questlight."""
    return greeting_for(name) + "\n\n" + CANDIDATE_THANKS


# The sign-off under HR's thank-you in an email. The mail system can't add a signature of its own, so it is part of the text we send.
# No logo: Perfox's /outbound email shows text and links only. An HTML <img> tag showed as plain text, and a markdown image as a
# "!" and a link to the picture (both seen on UAT, 2026-12-21). It needs Perfox to allow pictures in the email body.
SIGNATURE = "Best Regards,\nRecruitment Team"


def thanks_email_for(name) -> str:
    """HR's thank-you as an email we send ourselves (POST /outbound): with the sign-off under it."""
    return thanks_for(name) + "\n\n" + SIGNATURE


def candidate_email_text(intake) -> str:
    return thanks_email_for(_name(intake))


def thanks_for_intake(intake, email: bool = False) -> str:
    """The same for an applicant: a candidate already in Questlight may not even have been read, so Questlight's name for them is used.
    email=True gives the email version (with the sign-off and the logo); the form page uses the plain one."""
    name = _name(intake) or ((intake.profile or {}).get("existing") or {}).get("name")
    return thanks_email_for(name) if email else thanks_for(name)


def _missing_phrases(items) -> list[str]:
    """What a resume lacks, in plain words ("email", "a job title for the job at Acme")."""
    words = [i["what"] if i.get("for") in (None, "", "the candidate") else f"{i['what']} for {i['for']}"
             for i in items or [] if isinstance(i, dict) and i.get("what")]
    return [" ".join(str(w).split()) for w in words]


def applicant_reply(out: dict) -> str:
    """The whole reply email to an applicant (someone outside the company who emailed their own resume), from a process_resume answer.
    Thank you, or what is missing with the fill-in link, or what to send again: never a job, a score, a candidate code or a profile
    link, and the same whether the candidate was new or already in Questlight."""
    profile = out.get("profile") or {}
    status, decision = profile.get("status"), out.get("decision")
    items = [i for i in out.get("missing_items") or [] if isinstance(i, dict)]
    if out.get("rejected_format"):
        body = f"We couldn't accept the file you sent. {FORMAT_RULE}"
    elif not out.get("ok", True) or decision == "error":
        body = "We couldn't open the file. Please send it again as a PDF, DOC or DOCX file."
    elif decision == "junk":
        body = "We couldn't find a resume in your email. Please send it again with your resume attached as a PDF, DOC or DOCX file."
    elif decision == "needs_review":
        body = "Thank you for applying. We have received your resume."
    elif status in ("created", "duplicate"):  # HR's wording as it is: its own greeting, no "Hi,", with the sign-off (no logo: the agent
        # sends this as its reply, and a tag in it could be changed on the way)
        return thanks_for((out.get("candidate") or {}).get("name") or (profile.get("existing") or {}).get("name")) + "\n\n" + SIGNATURE
    elif status in ("not_created", "skipped") and items:
        body = ("Thank you for applying. We couldn't complete your application because these details are missing from your resume:\n"
                + "\n".join(f"- {w}" for w in _missing_phrases(items)))
        if out.get("form_url") and all(i.get("can_supply", True) for i in items):
            body += ("\n\nYou can fill them in on this form and your profile will be completed:\n[Open the form](" + out["form_url"] + ")\n"
                     "The link works for 30 minutes. If it has expired, please send your resume to us again.")
        else:
            body += "\n\nPlease add them to your resume and send it to us again."
    else:
        body = "Thank you for applying. We couldn't process your resume right now. Please send it again later."
    return f"Hi,\n\n{body}\n\nRegards,\nRecruitment Team"


def candidate_email_note(result) -> str:
    """One sentence for the recruiter about how emailing the candidate went ("" when nothing is worth saying: no email was tried, or
    it was left out only because of a setting, which the audit log records)."""
    if not result or result.get("quiet"):
        return ""
    if result.get("status") == "sent":
        return "The candidate was emailed."
    if result.get("status") == "sending":
        return "The candidate is being emailed."
    return f"The candidate was not emailed: {result.get('message') or 'unknown reason'}."


def _on_test_list(address: str) -> bool:
    only = settings.CANDIDATE_EMAIL_ONLY_TO
    if not only:
        return True
    address = address.lower()
    return any(address == x.lower() or (x.startswith("@") and address.endswith(x.lower())) for x in only)


async def candidate_email(intake) -> dict | None:
    """Emails the candidate that the application and profile have been received, once per file. Returns how it went
    ({"status": sent | skipped | failed | sending, "message"}, kept on intake.candidate_email; a skip that is only about a setting has
    "quiet": true, so nobody is told), or None when there is nothing to do: the email came from an outside sender, or the profile
    does not exist yet (call again when it does), or it was not created here (a candidate already in Questlight). Never raises. A
    sent or failed email is never tried again: a second try could email the person twice."""
    try:
        if getattr(intake, "sender_role", "") == "applicant":  # the sender is the one thanked, in the reply itself
            return None
        if (intake.profile or {}).get("status") != "created":
            return None
        earlier = getattr(intake, "candidate_email", None)
        if earlier and earlier.get("status") in ("sending", "sent", "failed", "skipped"):
            return earlier
        address = str((intake.parsed or {}).get("email") or "").strip()
        agent = settings.CANDIDATE_EMAIL_AGENT_ID or settings.PERFOX_AGENT_ID
        if not settings.CANDIDATE_EMAIL_ENABLED:
            result = {"status": "skipped", "quiet": True, "message": "emails to candidates are switched off"}
        elif not address:
            result = {"status": "skipped", "message": "the resume shows no email address"}
        elif not EMAIL_RE.match(address) or any(ch in address for ch in ',;<>"'):
            result = {"status": "skipped", "message": "the email address on the resume doesn't look valid"}
        elif not _on_test_list(address):
            result = {"status": "skipped", "quiet": True, "message": "the address is not on the test list"}
        elif not (_key() and agent and settings.PERFOX_BASE_URL):
            result = {"status": "skipped", "quiet": True, "message": "no Perfox agent or key is set up to send it"}
        else:
            intake.candidate_email = {"status": "sending", "message": "the email is being sent"}  # set before waiting: no second send
            failed, got = await _send("/outbound", {"agent_id": agent, "channel": "email", "to": address, "subject": CANDIDATE_SUBJECT,
                                                    "opening_message": candidate_email_text(intake)}, "email to the candidate")
            if failed:
                result = {"status": "failed", "message": failed["message"]}
            elif got.get("send_authorized") is False:  # the conversation started, but the agent has no Email Sender
                result = {"status": "failed", "message": "Perfox did not send it: the agent has no Email Sender (send_authorized false)"}
            else:
                result = {"status": "sent", "message": "the candidate was emailed"}
        intake.candidate_email = result
        intake.run.log("notify_candidate", result["status"], result["message"])  # the outcome only: never the address
        return result
    except Exception as exc:  # a confirmation email must never break the intake
        intake.candidate_email = {"status": "failed", "message": f"unexpected error ({type(exc).__name__})"}
        return intake.candidate_email


# ---------- the candidate's own WhatsApp message ----------
# HR's approved template (one parameter: the name), sent by itself to the phone number on the resume under the same rules as the
# confirmation email and the same two settings: a profile just created, CANDIDATE_EMAIL_ENABLED on, never for a candidate already in
# Questlight, never when an outside sender emailed the resume, never twice for a file, and with CANDIDATE_EMAIL_ONLY_TO set only when
# the resume's email address is on that list. The templates' names and language must be exactly what WhatsApp approved.
# A template's text can't be changed once approved, so the sign-off ("Best Regards, Recruitment Team") is a second template with the
# same text, resume_received_v2. It stays "" (off) until WhatsApp has approved it: Perfox accepts a template that is not approved and
# WhatsApp rejects it afterwards (error 340), so there is no refusal to fall back on and the candidate would get nothing. Once it is
# approved, put its name here: it is then tried first, and HR's first template goes out only if Perfox refuses it straight away.
WHATSAPP_TEMPLATE_SIGNED = ""
WHATSAPP_TEMPLATE = "resume_received"
WHATSAPP_LANGUAGE = "en"
WHATSAPP_COUNTRY_CODE = "91"  # put in front of a 10-digit number written without a country code

def whatsapp_number(raw) -> str:
    """The phone number on a resume as WhatsApp needs it ("+919876543210"), or "" when it can't be told which number it is. A number
    written with its country code ("+91 98765 43210", "0091...", "91 98765 43210") is used as it is. A 10-digit number gets
    WHATSAPP_COUNTRY_CODE (for 91 it must start with 6 to 9, as Indian mobile numbers do). Anything else is not guessed: a
    number with a 0 in front could be a landline with its city code, so it is left out."""
    text = str(raw or "").strip()
    digits = "".join(ch for ch in text if ch.isdigit())
    code = WHATSAPP_COUNTRY_CODE
    if text.startswith("+") or text.startswith("00"):
        digits = digits[2:] if text.startswith("00") else digits
        return f"+{digits}" if 11 <= len(digits) <= 15 else ""
    if not code:
        return ""
    if len(digits) == 10 and (code != "91" or digits[0] in "6789"):
        return f"+{code}{digits}"
    if len(digits) == len(code) + 10 and digits.startswith(code):
        return f"+{digits}"
    return ""


async def candidate_whatsapp(intake) -> dict | None:
    """Sends the candidate HR's approved WhatsApp template, once per file. Returns how it went ({"status": sent | skipped | failed |
    sending, "message"}, kept on intake.candidate_whatsapp; a skip that is only about a setting has "quiet": true), or None when there
    is nothing to do (the same cases as candidate_email). Never raises. A sent or failed message is never tried again."""
    try:
        if getattr(intake, "sender_role", "") == "applicant" or (intake.profile or {}).get("status") != "created":
            return None
        earlier = getattr(intake, "candidate_whatsapp", None)
        if earlier and earlier.get("status") in ("sending", "sent", "failed", "skipped"):
            return earlier
        raw = str((intake.parsed or {}).get("phoneNumber") or "").strip()
        number = whatsapp_number(raw)
        if not settings.CANDIDATE_EMAIL_ENABLED:
            result = {"status": "skipped", "quiet": True, "message": "messages to candidates are switched off"}
        elif not raw:
            result = {"status": "skipped", "message": "the resume shows no phone number"}
        elif not number:
            result = {"status": "skipped", "message": "the phone number on the resume can't be used for WhatsApp"}
        elif not _on_test_list(str((intake.parsed or {}).get("email") or "").strip()):  # a test list holds email addresses
            result = {"status": "skipped", "quiet": True, "message": "the candidate is not on the test list"}
        elif not (_key() and settings.PERFOX_BASE_URL):
            result = {"status": "skipped", "quiet": True, "message": "no Perfox key is set up to send it"}
        else:
            intake.candidate_whatsapp = {"status": "sending", "message": "the WhatsApp message is being sent"}  # set before waiting: no second send
            for name in [n for n in (WHATSAPP_TEMPLATE_SIGNED, WHATSAPP_TEMPLATE) if n]:
                body = {"to": number, "channel": "whatsapp", "template": {"name": name, "language": WHATSAPP_LANGUAGE,
                                                                           "body_parameters": [plain_name(_name(intake)) or "Candidate"]}}
                if settings.PERFOX_WHATSAPP_FROM:  # without it Perfox picks the number
                    body["from"] = settings.PERFOX_WHATSAPP_FROM
                failed, _ = await _send("/messages", body, "WhatsApp message to the candidate")
                if not failed or failed.get("http") not in (400, 404, 422):
                    break  # sent, or a failure that is not about the template (no answer, a server error): never send a second message
            result = ({"status": "failed", "message": failed["message"]} if failed
                      else {"status": "sent", "message": "the candidate was messaged on WhatsApp"})
        intake.candidate_whatsapp = result
        intake.run.log("notify_candidate_whatsapp", result["status"], result["message"])  # the outcome only: never the number
        return result
    except Exception as exc:  # a WhatsApp message must never break the intake
        intake.candidate_whatsapp = {"status": "failed", "message": f"unexpected error ({type(exc).__name__})"}
        return intake.candidate_whatsapp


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
