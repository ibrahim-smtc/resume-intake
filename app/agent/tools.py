"""MCP tool definitions exposing resume, JD, profile, and candidate matching workflows."""
import asyncio
import contextlib
import os
from datetime import date

from app import job_pipeline, pipeline, settings
from app.agent import bulk, chat_bridge, downloads, formatting, forms, intakes, notify
from app.agent.mcp_app import end_user_email, end_user_phone, mcp, sender_role
from app.intake import candidates, corrections, jobs, matching, questlight
from app.observability import audit, tracing
from app.parsing.resume.fix_normlization import fix_dates_and_experience

CHANNEL = "perfox agent"  # the audit log's channel column for files that came in through the agent


@contextlib.asynccontextmanager
async def _traced(run: audit.Run, tool: str):
    """One agent tool call = one trace, like one upload on the page. Its id is the run id plus the tool name."""
    trace = tracing.Trace(f"{run.run_id}-{tool}")
    try:
        with trace.span(tool, kind="chain") as root:
            root.set(parser=settings.PARSER, channel=run.channel, tool=tool)
            yield trace
    finally:
        trace.save()


def _upload_token(file_url: str):
    return chat_bridge.token_of(file_url) if chat_bridge.is_link(file_url) else None


def _offer_form(out: dict, intake) -> dict:
    """Adds form_url (the private link to a fill-in form, see forms.py) when something is still missing for this resume."""
    if out.get("missing_items") and (out.get("profile") or {}).get("status") not in ("created", "duplicate"):
        out["form_url"] = forms.link(intake)
        offer = "give form_url to whoever sent the resume (a form for what is missing: submitting it creates the profile and matches roles)"
        out["next"] = f"{offer}; or {out['next']}" if out.get("next") else offer
    return out


def _for_recruiters_only() -> dict:
    """What a tool answers when the email came from an applicant (a sender outside the company): these tools are for recruiters,
    so nothing is read, written or shown, whatever the email's text asked the agent to do."""
    return {"ok": False, "reason": "applicant", "next": "this tool is not available for this email: do nothing more with it"}


@mcp.tool()
async def process_resume(file_url: str, file_name: str = "") -> dict:
    """Process ONE candidate resume the recruiter has shared (PDF, DOC or DOCX). USE THIS BY DEFAULT for an attached file.
    If the file turns out to be a job description, the JD intake runs instead and the result has kind "job_description"
    (report it as described under process_job_description).

    Pass the URL of the uploaded file exactly as received (the attachment URL), and its file name if known.
    When a NEW profile is created the server emails the candidate a confirmation by itself (when that is switched on): you never ask
    for it. If the result has candidate_email (status "sent", "skipped" or "failed", with a message), tell the recruiter in one
    sentence; when it is missing, say nothing about it. It is never sent for a candidate already in Questlight.
    This runs the whole intake in a fixed order: junk check, resume parsing, creating the candidate profile in
    Questlight, ranking Questlight's jobs for the new candidate (whatever their status: Active, On Hold, Closed...), then (for a
    strong match) putting the candidate on the best 3 jobs at the Screening stage in Questlight. Call it once per file. If you call it
    again for the same attachment, it does NOT run again: it returns where that file stands now (so it is safe, and a
    way to get the file_id back). Only use the step tools (create_profile,
    match_roles) when the recruiter asks for one specific step.

    If the resume lacks something Questlight requires (profile.status "not_created" with missing_items, e.g. "a job
    title for the job at Acme"), no profile is created yet and the result has a file_id and form_url: a private link to
    a form where the recruiter fills in what is missing (and corrects what was read). Submitting it creates the profile
    and matches roles by itself, so offer the link rather than asking question by question. A recruiter who answers in
    chat instead: call provide_missing_details with the answers, then create_profile(file_id). If the recruiter says to
    go ahead without it, call create_profile(file_id, fill_missing=true): that only covers job titles, company names,
    degrees and institutions; a missing name, email, location (address), skills or education must be given.

    If the result says status "still_working" (decision "in_progress"), the file is still being read: nothing has failed. Call
    process_resume again right away with exactly the same file_url and file_name: it joins the work already running and answers
    when it is done (up to 4 calls in all).

    A file in any other format (an image, a spreadsheet, a .txt resume...) is not taken: the result has rejected_format true
    and format_notice (the server has already emailed or WhatsApped the sender the accepted formats when status is "sent").
    Follow its "next": never say the file is being processed.

    Result fields to report to the recruiter:
    - decision: "accepted" (a resume), "junk" (not a resume, discarded), "needs_review" (unclear, a person must look),
      or "error" (see error).
    - candidate: name, contact details, experience, skills, as read from the resume.
    - profile_created / profile.status: "created" (new profile: write the ID as profile.candidate_id_link, a link to the
      new profile, the plain ID when there is none), "duplicate" (a profile with this
      email already exists, so no new profile was created: the check runs first, so the resume is often not even read and
      there is no candidate summary. Say the candidate is already in Questlight and ask the recruiter to check the profile
      there, writing the ID as profile.candidate_id_link (a link to the profile; the plain ID when there is none);
      profile.existing has its name, status in Questlight, whether a resume is on file and
      deleted=true when it was deleted there: say so plainly and do not offer to create it), "not_created" (required info missing), "failed" or "skipped".
    - profile.resume_attached: true when the resume file is stored on the profile (Questlight also makes the masked CV
      from it). false on a created profile means it was created WITHOUT the file: say so.
    - profile.adjusted: things Questlight's rules made us fill in or shorten on the profile (e.g. "a job title was empty"
      means that job was saved with the title "Not specified"). If not empty, TELL the recruiter, in plain words.
    - info_complete and missing_required: the fields the resume lacks; missing_recommended: nice to have (phone).
    - top_roles: the best matching jobs with score 0-100 (under 40 means no strong match), matched and missing skills. Jobs
      are matched whatever their status, so each has a status ("Active", "On Hold (not active)", "Closed (not active)"...)
      and active true or false: always say a job's status, and say plainly when one is not active.
    - inactive_notice: when it is not empty, some of the top_roles are not active. It is a ready sentence: where an email
      is written, put it after the list of roles exactly as given.
    - screening: whether the candidate was added to those jobs at the Screening stage in Questlight (status "screened",
      "partial", "failed" or "skipped", with a message). Tell the recruiter which jobs; if it failed, say so plainly.
    """
    token = _upload_token(file_url)
    earlier = intakes.find(file_url)
    if earlier and earlier.parse_done:  # already processed in this chat (a resume or a JD): say where it stands, don't run it again
        return _where_it_stands(earlier)
    key = token or intakes.file_key(file_url)
    return await _once(key, lambda: _resume_job(file_url, file_name, key), "process_resume")


@mcp.tool()
async def queue_resumes(files: list[dict[str, str]], wait: bool = False) -> dict:
    """Take in SEVERAL resumes from ONE email at once (email only). Use this instead of process_resume when an email has 2 or
    more resume files (.pdf, .doc, .docx). files is a list of {"file_url": ..., "file_name": ...}, one per resume, URLs exactly as received.
    Only the resumes attached to THIS email: never files from an earlier email in the thread (list_attachments shows those too).
    The candidate of each NEW profile is sent a confirmation email by the server itself (when that is switched on), never one
    already in Questlight: you never ask for it, and the summary says how it went.

    The files are read one by one in the background. Pass wait=true: the call then waits up to about 22 seconds for all of them,
    and the result says what to do next, by its status:
    - "done": every file is read. reply_text is the summary (profiles created, already in Questlight, and a fill-in link for each
      resume with missing details). Your whole reply is exactly reply_text, word for word. No summary email is sent.
    - "working": nothing has failed, the files are still being read. Call batch_result with the batch_id right away.
    - "queued": stop waiting. Reply briefly that you got N resumes and a summary email will follow.
    Do NOT call process_resume for these files as well.

    If the result says ok false (reason "no_sender" or "unavailable"), no summary can be sent: call process_resume for
    each file instead."""
    if sender_role.get() == "applicant":  # no summary email for someone outside the company: each file is answered on its own
        return {"ok": False, "reason": "applicant", "next": "call process_resume once for each file instead"}
    sender = end_user_email.get()
    if not sender:  # the summary goes to the address the email came from; on any other channel there is none
        return {"ok": False, "reason": "no_sender",
                "next": "there is no email sender to send a summary to: call process_resume once for each file instead"}
    if not bulk.can_email():  # queued files would be read, but nobody would ever hear how they ended
        print("[bulk] WARNING: a batch was refused: summary emails need PERFOX_AGENT_ID, a Perfox key and PERFOX_BASE_URL", flush=True)
        return {"ok": False, "reason": "unavailable",
                "next": "summary emails are not set up on this server: call process_resume once for each file instead"}
    try:
        return await bulk.queue(files, sender, bool(wait))
    except audit.STORE_ERRORS as exc:
        print(f"[bulk] WARNING: couldn't queue a batch ({audit.short(exc)})", flush=True)
        return {"ok": False, "reason": "unavailable",
                "next": "the batch store is down: call process_resume once for each file instead"}


@mcp.tool()
async def batch_result(batch_id: str) -> dict:
    """Wait for a batch of resumes that queue_resumes said is still "working" (email only). Pass the batch_id it gave. It waits up to
    about 22 seconds and answers like queue_resumes, by its status:
    - "done": every file is read. Your whole reply is exactly reply_text, word for word. No summary email is sent.
    - "working": the files are still being read. Call batch_result again right away with the same batch_id.
    - "queued": stop waiting. Reply briefly that you got the resumes and a summary email will follow.
    Never call it for a batch of another email."""
    sender = end_user_email.get()
    try:
        return await bulk.batch_result(batch_id, sender)
    except audit.STORE_ERRORS as exc:
        print(f"[bulk] WARNING: couldn't read a batch ({audit.short(exc)})", flush=True)
        return {"ok": True, "status": "queued", "batch_id": batch_id, "message": "the batch store is not answering",
                "next": "stop waiting: reply briefly that you got the resumes and that a summary email will follow"}


async def _resume_job(file_url: str, file_name: str, token) -> dict:
    data, name, err = await downloads.download(file_url, file_name)
    if err:
        return {"ok": False, "decision": "error", "error": err, "profile_created": False}
    return await _take_resume(name, data, token)


# The intakes running right now, by file (upload token, or the https link). The whole intake takes 15-60 s and a caller may
# give up and ask again after 30 s (Perfox's default tool timeout): the second call joins the one already running instead of
# starting another, so the file isn't parsed twice at once (the shared parser struggles with overlapping requests) and a
# caller that has gone away doesn't cancel it half way.
_running: dict = {}


def _soft_deadline() -> float:
    """How long one tool call waits for the intake before answering "still working". Perfox gives up on a tool call after 30 s
    whatever the integration's timeout says, so this stays well under that; the work itself carries on."""
    return float(os.getenv("PROCESS_SOFT_DEADLINE_S") or 24)


def _still_working(tool: str, doing: str = "this file is still being read (a long resume takes Perfox 20 to 60 seconds)",
                   same: str = "file_url (and file_name or text)") -> dict:
    return {"ok": True, "status": "still_working", "decision": "in_progress",
            "message": f"{doing}; nothing has failed",
            "next": f"call {tool} again right now with exactly the same {same}: it does not start again, it joins "
                    "the work already running and answers as soon as it is done. If it says still_working again, call it again (up to 4 "
                    "calls in all). Do not tell the recruiter that anything failed or timed out."}


async def _once(key: str, start, tool: str = "process_resume", **wording):
    """Runs start() once per key: a caller that comes while it runs joins it. Answers "still working" (wording: see
    _still_working) when it takes longer than the soft deadline."""
    task = _running.get(key)
    if task is None or task.done():
        task = asyncio.ensure_future(start())
        _running[key] = task
        task.add_done_callback(lambda t, k=key: (_running.pop(k, None) if _running.get(k) is t else None,
                                                 t.exception() if not t.cancelled() else None))
    done, _ = await asyncio.wait({task}, timeout=_soft_deadline())  # never cancels the task, whatever happens to this caller
    return task.result() if task in done else _still_working(tool, **wording)


async def _tell_wrong_format(out: dict, name: str, data: bytes, token) -> dict:
    """A file turned away for its format alone: the server itself tells whoever sent it (by email and/or WhatsApp, from this
    request's sender) which formats are taken, whatever the agent then writes. Adds format_notice to the answer."""
    if out.get("rejected_format") and not bulk.looks_like_logo(name):  # a signature's logo picked up by mistake: nobody is told
        key = str(token or intakes.content_token(data))
        out["format_notice"] = await notify.wrong_format([name], end_user_email.get(), end_user_phone.get(), key)
        out["next"] = ("the file's format is not accepted. " + (
            "The server has already sent the sender a notice with the accepted formats: say in one sentence that resumes are "
            "accepted only as PDF, DOC or DOCX and ask for the file again in one of them" if out["format_notice"]["status"] == "sent"
            else "Tell the sender plainly: resumes are accepted only as PDF, DOC or DOCX (job descriptions also as TXT); ask for "
                 "the file again in one of these formats"))
    return out


async def _take_resume(name: str, data: bytes, token, notice: bool = True) -> dict:
    """The resume intake for a downloaded file. A file that turns out to be a job description goes to the JD intake
    instead (pipeline.process_file does that), and the answer is the JD's. The candidate of a newly created profile is sent a
    confirmation email (notify.candidate_email), unless the email came from an outside sender. A file in a format that is not
    taken is answered by the format notice to its sender (notice=False: not here, the bulk summary does it)."""
    state = {}
    role = sender_role.get()  # someone outside the company: their email can never make a job
    result = await pipeline.process_file(name, data, CHANNEL, state, allow_jd=role != "applicant")
    if result.get("kind"):  # it was a job description: the JD intake ran
        return _jd_answer(state, name, data, result, token)
    out = formatting.for_agent(result)
    if notice:
        await _tell_wrong_format(out, name, data, token)
    intake = intakes.keep_for_follow_up(state, name, data, result, token)
    if intake:  # the same file can now be followed up: supply what is missing, retry, match roles
        intake.notify_phone = end_user_phone.get()  # where a fill-in form's outcome is sent: the WhatsApp number,
        intake.notify_email = end_user_email.get()  # or, on email, the address the resume came from
        intake.sender_role = role
        await notify.candidate_email(intake)  # does something only when the profile was just created; never raises
        await notify.candidate_whatsapp(intake)  # the same, on WhatsApp
        _show_candidate_email(out, intake)
        out["file_id"] = intake.id
        hint = formatting.next_hint((out["profile"] or {}).get("status"))
        if hint:
            out["next"] = hint
        _offer_form(out, intake)
    return formatting.for_applicant(out) if role == "applicant" else out


def _show_candidate_email(out: dict, intake) -> dict:
    """Adds candidate_email (how emailing the candidate went) to a result, unless it was left out only because of a setting."""
    if intake.candidate_email and not intake.candidate_email.get("quiet"):
        out["candidate_email"] = dict(intake.candidate_email)
    return out


def _jd_answer(state: dict, name: str, data: bytes, result: dict, token) -> dict:
    out = formatting.job_for_agent(result)
    intake = intakes.keep_jd_for_follow_up(state, name, data, result, token)
    if intake:
        out["jd_id"] = intake.id
        hint = formatting.job_next_hint(out.get("job_status"))
        if hint:
            out["next"] = hint
    return out


def _where_it_stands(intake: intakes.Intake) -> dict:
    """The answer for a file (or pasted JD) already taken in during this chat: nothing is run again."""
    if intake.kind == "jd":
        out = {"ok": True, "kind": "job_description", "file": intake.name, "decision": "job_description", "jd_id": intake.id,
               "reason": "this job description was already taken in during this chat, so nothing was run again",
               **formatting.job_view(intake.job or {"status": "not_created", "preview": job_pipeline.preview(intake.details or {})})}
        hint = formatting.job_next_hint(out.get("job_status"))
        if hint:
            out["next"] = hint
        return out
    out = _offer_form(_show_candidate_email(formatting.status_of(intake), intake), intake)
    return formatting.for_applicant(out) if intake.sender_role == "applicant" else out


def _resume_intake(ref: str):
    """(intake, error) for the resume step tools: a job description's reference is refused with what to use instead."""
    intake, err = intakes.lookup(ref)
    if intake and intake.kind == "jd":
        return None, "that reference is a job description, not a resume: use provide_job_details or create_job with it"
    return intake, err


@mcp.tool()
async def provide_missing_details(file_id: str, answers: list[dict[str, str]]) -> dict:
    """Store details the recruiter supplied for what the resume lacked. Nothing is written to Questlight by this tool:
    call create_profile(file_id) afterwards.

    file_id comes from the process_resume result; if you no longer have it, pass the attachment's
    file_url instead. answers is a list of {"id": ..., "value": ...}, using the ids from
    missing_items, for example {"id": "job_title:1", "value": "Data Engineer"}. The ids are job_title:N, job_company:N,
    degree:N, institution:N, job_start:N and job_end:N (N = the entry's number as given in missing_items; a job with no
    dates is asked for as job_start:N, and its end goes in job_end:N: both as month and year, like 03/2020, and the end
    may be "Present"; a resume with no education at all asks for degree:0 and institution:0), and name, email, phone, address or skills (a comma-separated list). Use ONLY ids from missing_items and only values the recruiter actually said:
    never guess a value. Returns what is still missing.

    When process_resume says the parser could not read the candidate's email or phone (missing_items has
    only those, and the location when the resume shows none), nothing else of the resume has been read yet: ask for just those items. Once all are given this tool
    reads the resume itself, and the result then has the candidate and anything else still missing. If reading fails the
    result says why (ok false); calling again with answers=[] retries."""
    if sender_role.get() == "applicant":
        return _for_recruiters_only()
    intake, err = _resume_intake(file_id)
    if err or intake is None:
        return {"ok": False, "error": err}
    if not intake.parse_done:
        return {"ok": False, "file_id": intake.id, "error": "this file has not been parsed yet: call process_resume first"}
    if intake.profile and intake.profile["status"] in ("created", "duplicate"):
        return {"ok": False, "file_id": intake.id, "error": "a profile already exists for this file, so there is nothing "
                "left to complete (this tool can't edit an existing Questlight profile)"}
    unread = intake.parsed is None  # the parser stopped on missing contact details: nothing of the resume has been read
    parsed = intake.contact if unread else intake.parsed
    applied, rejected = [], []
    for answer in answers if isinstance(answers, list) else []:
        key = str(answer.get("id", "")).strip() if isinstance(answer, dict) else ""
        value = " ".join(str(answer.get("value", "")).split()) if isinstance(answer, dict) else ""
        problem = ("only the details in missing_items can be given until the resume has been read"
                   if unread and key not in ("name", "email", "phone", "address") else corrections.apply_answer(parsed, key, value))
        (rejected.append(f"{key or '?'}: {problem}") if problem else applied.append(key))
    if not unread and any(k.partition(":")[0] in ("job_start", "job_end") for k in applied):
        fix_dates_and_experience(parsed, date.today())  # the job lengths and the total experience follow from the dates just given
    if applied:  # ids only (like "job_title:1"), never the values: the audit log holds no candidate details
        intake.run.log("correction", "applied", "the recruiter supplied missing details", fields=applied)
    read_error = None
    if unread:
        asked = {"phone": "phoneNumber"}
        wanted = [asked.get(i["id"], i["id"]) for i in questlight.unreadable_items(intake.incomplete)]
        if all(intake.contact.get(k) for k in wanted):  # everything the parser asked for is in: now read the resume itself
            async with _traced(intake.run, "provide_missing_details"):
                p = await pipeline.read_with_contact(intake.run, intake.name, intake.ext, intake.data, intake.text, intake.contact)
            if p["failed"]:
                read_error = p["failed"]["error"]
            else:
                intake.parsed, intake.incomplete = p["parsed"], None
        else:
            left = [i for i in questlight.unreadable_items(intake.incomplete) if not intake.contact.get(asked.get(i["id"], i["id"]))]
            return _offer_form({"ok": True, "file_id": intake.id, "applied": applied, "rejected": rejected, "info_complete": False,
                                "missing_required": [formatting.UNREADABLE], "missing_items": left,
                                "next": "ask the recruiter for only the items in missing_items; once all are given the resume is read"}, intake)
    if intake.parsed is None:  # reading it again failed (the reason is in `error`): the same call retries it
        return {"ok": False, "file_id": intake.id, "applied": applied, "rejected": rejected, "error": read_error,
                "next": "tell the recruiter what went wrong; calling provide_missing_details again (with answers=[]) tries once more"}
    checked = questlight.review(intake.parsed)
    return _offer_form({"ok": True, "file_id": intake.id, "applied": applied, "rejected": rejected,
                        **({"candidate": formatting.candidate(pipeline.redact(intake.parsed))} if unread else {}),
                        "info_complete": not checked["missing"], "missing_required": checked["missing"], "missing_items": checked["items"],
                        "next": "create_profile(file_id)" if not checked["missing"] else
                                "ask the recruiter for what is still missing, then call this again"}, intake)


@mcp.tool()
async def create_profile(file_id: str, fill_missing: bool = False) -> dict:
    """Create the candidate's profile in Questlight from the parsed resume. THIS WRITES TO QUESTLIGHT.

    file_id comes from the process_resume result; if you no longer have it, pass the attachment's
    file_url instead (the same file). The resume must
    have been parsed. Refuses (nothing is written) when a required detail is missing: ask the recruiter for it and
    store the answer with provide_missing_details first. Only when the recruiter says to go ahead without it, pass
    fill_missing=true: the missing job titles, company names, degrees or institutions are saved as "Not specified".
    status: "created" (see candidate_id_link), "duplicate" (a profile with this email exists, so no new profile was created),
    "not_created" (required info missing, see missing_items), "failed" or "skipped". Safe to repeat: a created or
    duplicate result is returned as saved, never sent to Questlight twice; anything else is tried again."""
    if sender_role.get() == "applicant":
        return _for_recruiters_only()
    intake, err = _resume_intake(file_id)
    if err or intake is None:
        return {"ok": False, "error": err}
    if not intake.parse_done:
        return {"ok": False, "file_id": intake.id, "error": "this file has not been parsed yet: call process_resume first"}
    # The lock: a fill-in form submitted while the agent calls this would otherwise create twice, and the second answer
    # (Questlight's "duplicate") would replace the first and skip the screening.
    async with intake.lock, _traced(intake.run, "create_profile") as trace:
        if intake.parsed is None and intake.profile and intake.profile["status"] == "duplicate":
            profile, missing, recommended = intake.profile, [], []  # found in Questlight by its email before the resume was read
        elif intake.parsed is None:  # the parser could not read name, email or phone, and nothing has been supplied
            profile = {"status": "not_created", "message": pipeline.NOT_CREATED,
                       "missing_items": questlight.unreadable_items(intake.incomplete)}
            missing, recommended = [formatting.UNREADABLE], []
        elif intake.profile and intake.profile["status"] in ("created", "duplicate"):
            profile = intake.profile
            checked = questlight.review(intake.parsed)
            missing, recommended = [], questlight.missing_recommended(checked["applicant"])
        else:
            missing, recommended, profile = await pipeline.load_into_questlight(
                intake.run, intake.data, intake.ext, intake.parsed, fill=fill_missing)
            intake.profile = profile
    await notify.candidate_email(intake)  # a profile created just now (the form, or the recruiter's answers): confirm to the candidate
    await notify.candidate_whatsapp(intake)
    return _offer_form(_show_candidate_email({"ok": True, "file_id": intake.id, "profile_created": profile["status"] == "created",
                        "profile": formatting.profile_view(profile),
                        "info_complete": not missing, "missing_required": missing, "missing_items": profile.get("missing_items") or [],
                        "missing_recommended": recommended, "trace_id": trace.id}, intake), intake)


@mcp.tool()
async def match_roles(file_id: str) -> dict:
    """Rank Questlight's jobs for a candidate (best 3, score 0-100, under 40 = no strong match). Every job counts, whatever its
    status (Active, On Hold, Closed...): each top role says its status, and inactive_notice is set when some are not active.
    For a candidate whose profile was just created, a strong match also puts them on those 3 jobs at the Screening stage
    in Questlight (see `screening` in the result); calling this again retries only the jobs that failed.

    file_id comes from the process_resume result; if you no longer have it, pass the attachment's
    file_url instead (a candidate whose resume was taken in with process_resume can be matched at any time within 30
    minutes, no profile step needed). The candidate must have been parsed and have a Questlight profile (just created by
    create_profile, or one that already existed: status "duplicate"). Refuses otherwise. THIS WRITES TO QUESTLIGHT only
    for a newly created profile (the Screening step); for an existing profile it is read-only."""
    if sender_role.get() == "applicant":
        return _for_recruiters_only()
    intake, err = _resume_intake(file_id)
    if err or intake is None:
        return {"ok": False, "error": err}
    if not intake.profile or intake.profile["status"] not in ("created", "duplicate"):
        return {"ok": False, "file_id": intake.id, "error": "this candidate has no Questlight profile yet: run "
                "create_profile first (matching only runs for candidates that are in Questlight)"}
    if intake.parsed is None:  # an existing candidate found by email: the resume itself was never read
        return {"ok": False, "file_id": intake.id, "error": "this candidate is already in Questlight and their resume was not "
                "read, so there is nothing to match: tell the recruiter the candidate is already in Questlight"}
    async with intake.lock, _traced(intake.run, "match_roles") as trace:  # one screening at a time (see create_profile)
        if intake.roles is None or intake.roles["status"] == "failed":
            intake.roles = await pipeline.match_open_roles(intake.run, intake.parsed, intake.text, intake.profile, allow_existing=True)
        elif (intake.roles.get("screening") or {}).get("status") in ("failed", "partial"):
            await pipeline.screen_top_roles(intake.run, intake.profile, intake.roles)  # retries only the jobs that failed
    return {"ok": True, "file_id": intake.id, "roles_status": intake.roles["status"],
            "roles_message": intake.roles["message"], "top_roles": formatting.top_roles(intake.roles),
            "inactive_notice": formatting.inactive_notice(intake.roles),
            "screening": formatting.screening(intake.roles), "trace_id": trace.id}


async def _resolve_job(ref: str):
    """The one open job the recruiter means. Returns (job, None), or (None, the tool result to hand back instead)."""
    jobs, err = await matching.fetch_open_jobs()
    if err:
        return None, {"ok": False, "error": err}
    job, choices = matching.find_job(ref, jobs)
    if job:
        return job, None
    if choices:
        return None, {"ok": True, "needs_choice": True, "matching_jobs": len(choices),
                      "message": "more than one open job fits: ask the recruiter which one, then call again with its job_id",
                      "jobs": [_job_line(j) for j in choices[:10]]}
    return None, {"ok": False, "error": "no open job matches that (only open jobs can be used): check the job ID or title"}


def _job_line(job: dict) -> dict:
    return {"title": str(job.get("jobPositionTitle") or "").strip(), "job_id": job.get("jobId"),
            "location": ", ".join(str(job[k]) for k in ("city", "state") if job.get(k) and not str(job[k]).isdigit())}


@mcp.tool()
async def find_candidates_for_job(job: str, top_k: int = 3) -> dict:
    """Which candidates already in Questlight fit an open job best? Read-only: nothing is written.

    job is the job ID (like JOB-020926-00005) or its title. A title that fits several open jobs returns needs_choice
    with the list: ask the recruiter which one, then call again with that job_id. top_k is how many to return (default 3,
    max 10). Candidates already hired or in onboarding are left out. Scoring is by rules (skills, experience, title,
    degree, location), not by you: report the scores as given, 0-100 (under 40 means no strong candidate), with the
    matched and missing skills. The first call takes a few seconds; later ones are quick.
    Candidates already on this job are left out (already_on_job counts them); if Questlight couldn't say who is on it,
    note explains. Do NOT add anyone to the job from here: only after the recruiter says yes to adding them, call
    add_candidates_to_job."""
    if sender_role.get() == "applicant":
        return _for_recruiters_only()
    found, other = await _resolve_job(job)
    if other:
        return other
    run = audit.Run(f"job {found.get('jobId')}", b"", CHANNEL)
    async with _traced(run, "find_candidates_for_job") as trace:
        result = await candidates.find_for_job(found, top_k)
    run.log("find_candidates", result["status"], result["message"], record_id=found.get("jobId"),
            considered=result["considered"], top=[{"candidate": c["code"], "score": c["score"]} for c in result["candidates"]])
    if result["status"] == "failed":
        return {"ok": False, "job": _job_line(found), "error": result["message"], "trace_id": trace.id}
    return {"ok": True, "job": _job_line(found), "status": result["status"], "message": result["message"],
            "considered": result["considered"], "left_out_hired_or_onboarding": result["left_out"],
            "already_on_job": result.get("already_on_job", 0),
            "candidates": [{"name": c["name"], "candidate_id": c["code"], "score": c["score"], "status": c["status"],
                            "location": c["location"], "experience": c["experience"],
                            "matched_skills": c["matchedSkills"][:8], "missing_skills": c["missingSkills"][:8]}
                           for c in result["candidates"]],
            "note": result.get("on_job_check"),
            "next": "to put them on this job at the Screening stage, ask the recruiter first, then add_candidates_to_job",
            "trace_id": trace.id}


@mcp.tool()
async def add_candidates_to_job(job: str, candidate_ids: list[str]) -> dict:
    """Put candidates on an open job at the Screening stage in Questlight (status Ongoing). THIS WRITES TO QUESTLIGHT.

    ONLY call this after the recruiter has seen the candidates and clearly said to add them, and only with the IDs
    they chose. job is the job ID (or an unambiguous title); candidate_ids are candidate IDs (like CAN-061026-00003) from
    find_candidates_for_job, at most 10 per call. Anyone who is hired or in onboarding, or unknown, is refused. A
    candidate already on the job counts as done. Returns each candidate's result: "screened", "already", "failed",
    "refused" or "not_found". Tell the recruiter the outcome for each one, plainly."""
    if sender_role.get() == "applicant":
        return _for_recruiters_only()
    ids = [str(c) for c in candidate_ids] if isinstance(candidate_ids, list) else []
    if not ids:
        return {"ok": False, "error": "no candidate IDs given"}
    if len(ids) > candidates.MAX_ADD:
        return {"ok": False, "error": f"at most {candidates.MAX_ADD} candidates per call"}
    found, other = await _resolve_job(job)
    if other:
        return other
    people, err = await candidates.fetch_candidates()
    if err:
        return {"ok": False, "error": err}
    chosen, problems = candidates.pick(ids, people)
    run = audit.Run(f"job {found.get('jobId')}", b"", CHANNEL)
    async with _traced(run, "add_candidates_to_job") as trace:
        with tracing.span("add candidates to screening"):
            results = problems + await candidates.add_to_job(found, chosen)
    done = [r for r in results if r["status"] in ("screened", "already")]
    status = "screened" if len(done) == len(results) else "partial" if done else "failed"
    run.log("add_to_screening", status, f"{len(done)} of {len(results)} candidates are on the job at the Screening stage",
            record_id=found.get("jobId"), candidates=[{"candidate": r["candidate"], "status": r["status"]} for r in results])
    return {"ok": True, "job": _job_line(found), "status": status, "results": results, "trace_id": trace.id}


# ---------- job descriptions: a JD in, a Questlight job out ----------

@mcp.tool()
async def process_job_description(file_url: str = "", file_name: str = "", text: str = "") -> dict:
    """Take in ONE job description (JD) and create the job in Questlight. THIS WRITES TO QUESTLIGHT.

    Pass EITHER the attached file (file_url exactly as received, and file_name if known; PDF, DOCX, TXT or DOC) OR, when
    the recruiter pasted the JD into the chat, the JD's text as `text` (copy it exactly, don't summarise). It runs in a
    fixed order: checks it is a JD, reads it with the JD parser, checks Questlight for the same job already open,
    creates the job (status Active), starts Questlight's own matching, then ranks the candidates already in Questlight and
    puts the best 3 on the new job at the Screening stage. A file that turns out to be a resume is taken in as a resume
    instead (kind "resume": report it like process_resume's result). Calling it again for the same attachment or text does
    NOT run it again: it returns where the job stands, with the jd_id.

    - job_status "created": report job_id, the job (title, client, location, experience, salary, skills), adjusted (what
      was filled in, e.g. the business head or openings: tell the recruiter), then top_candidates with scores and whether
      each was screened (screening).
    - job_status "not_created": Questlight needs details the JD lacks (missing_items, e.g. the client or the salary
      range). ASK the recruiter for each, then provide_job_details(jd_id, answers), then create_job(jd_id).
    - job_status "duplicate_found": an open job with the same title, client and city exists (duplicates). Tell the
      recruiter and ask; only if they say to create it anyway, call create_job(jd_id, allow_duplicate=true).
    - kind "junk" or "unclear": not a JD (reason says why); nothing was created."""
    if sender_role.get() == "applicant":
        return _for_recruiters_only()
    text = (text or "").strip()
    if not file_url and not text:
        return {"ok": False, "error": "pass the attached file's file_url, or the pasted JD as text"}
    key = (_upload_token(file_url) or intakes.file_key(file_url)) if file_url else intakes.pasted_token(text)
    return await _once(key, lambda: _jd_job(file_url, file_name, text), "process_job_description")


async def _jd_job(file_url: str, file_name: str, text: str) -> dict:
    if file_url:
        token = _upload_token(file_url)
        earlier = intakes.find(file_url) if token else None
        if earlier and earlier.parse_done:
            return _where_it_stands(earlier)
        data, name, err = await downloads.download(file_url, file_name)
        if err:
            return {"ok": False, "decision": "error", "error": err, "job_created": False}
        if not token:  # an ordinary https link: the same file sent again is recognised by its content
            token = intakes.content_token(data)
            earlier = intakes.find(token)
            if earlier and earlier.parse_done:
                return _where_it_stands(earlier)
        state = {}
        result = await job_pipeline.process_jd(name, data, channel=CHANNEL, state=state)
        if result.get("kind") == "resume":  # a resume after all: the resume intake takes it
            out = await _take_resume(name, data, token)
            out["kind"] = "resume"
            return out
        if result.get("rejected_format"):
            return await _tell_wrong_format(formatting.job_for_agent(result), name, data, token)
        return _jd_answer(state, name, data, result, token)
    token = intakes.pasted_token(text)
    earlier = intakes.find(token)
    if earlier and earlier.kind == "jd":
        return _where_it_stands(earlier)
    state = {}
    result = await job_pipeline.process_jd(job_pipeline.PASTED, None, text, CHANNEL, state)
    if result.get("kind") == "resume":
        return {"ok": False, "kind": "resume", "error": "this text looks like a resume, not a job description: a resume has to be "
                "attached as a PDF, DOC or DOCX file"}
    return _jd_answer(state, job_pipeline.PASTED, text.encode("utf-8"), result, token)


def _jd_intake(ref: str):
    intake, err = intakes.lookup(ref)
    if intake and intake.kind != "jd":
        return None, "that reference is a resume, not a job description: use the resume tools with it"
    return intake, err


@mcp.tool()
async def provide_job_details(jd_id: str, answers: list[dict[str, str]]) -> dict:
    """Store details the recruiter supplied for what a job description lacked. Nothing is written to Questlight by this
    tool: call create_job(jd_id) afterwards.

    jd_id comes from the process_job_description result (if you no longer have it, pass the attachment's file_url). answers
    is a list of {"id": ..., "value": ...} using the ids from missing_items: title, summary, client (a client name),
    business_head (a person's name), location ("City" or "City, State"), experience ("4-8"), salary ("12-18 LPA"),
    skills and skill_domains (comma-separated), industry. Use ONLY values the recruiter actually said: never guess. A
    client or business head that doesn't match exactly one in Questlight is rejected with the list to choose from: show
    it to the recruiter. Returns what is still missing."""
    if sender_role.get() == "applicant":
        return _for_recruiters_only()
    intake, err = _jd_intake(jd_id)
    if err or intake is None:
        return {"ok": False, "error": err}
    if (intake.job or {}).get("status") == "created":
        return {"ok": False, "jd_id": intake.id, "error": "the job was already created in Questlight; it can't be edited from here"}
    details = intake.details or {}
    applied, rejected = [], []
    for answer in answers if isinstance(answers, list) else []:
        key = str(answer.get("id", "")).strip() if isinstance(answer, dict) else ""
        value = str(answer.get("value", "")) if isinstance(answer, dict) else ""
        problem = await jobs.apply_answer(details, key, value)
        (rejected.append(f"{key or '?'}: {problem}") if problem else applied.append(key))
    intake.details = details
    if applied:  # ids only, never the values
        intake.run.log("job_details", "applied", "the recruiter supplied missing job details", fields=applied)
    checked = jobs.review(details)
    return {"ok": True, "jd_id": intake.id, "applied": applied, "rejected": rejected, "info_complete": not checked["missing"],
            "missing_items": checked["items"], "job": job_pipeline.preview(details),
            "next": "create_job(jd_id)" if not checked["missing"] else "ask the recruiter for what is still missing, then call this again"}


@mcp.tool()
async def create_job(jd_id: str, allow_duplicate: bool = False) -> dict:
    """Create the job from a job description that was taken in, then screen the best candidates for it, exactly as
    process_job_description does. THIS WRITES TO QUESTLIGHT.

    Use it after provide_job_details has filled what was missing, or with allow_duplicate=true ONLY when the recruiter
    said to create the job although a similar one is open. jd_id comes from process_job_description (or pass the
    attachment's file_url). Refuses (nothing is written) while required details are missing. Safe to repeat: a job that
    was created is never created twice; the saved result is returned.

    If the result says status "still_working", Questlight is still creating the job (that alone can take two minutes): call
    create_job again right away with the same jd_id. It joins the work already running; it never creates a second job."""
    if sender_role.get() == "applicant":
        return _for_recruiters_only()
    intake, err = _jd_intake(jd_id)
    if err or intake is None:
        return {"ok": False, "error": err}
    # Through _once, like process_resume: Perfox gives up on a call after 30 s, and a retry while Questlight is still creating
    # the job must join that create, not start a second one (Questlight's duplicate check can't see a job not yet saved).
    return await _once(f"{intake.id}:create_job", lambda: _create_job(intake, allow_duplicate), "create_job",
                       doing="Questlight is still creating the job (it writes the summary and screening questions with AI)",
                       same="jd_id")


async def _create_job(intake: intakes.Intake, allow_duplicate: bool) -> dict:
    if (intake.job or {}).get("status") != "created":
        async with _traced(intake.run, "create_job") as trace:
            intake.job = await job_pipeline.create_and_scan(intake.run, intake.details or {}, allow_duplicate=allow_duplicate)
        trace_id = trace.id
    else:
        trace_id = None
    out = {"ok": True, "kind": "job_description", "jd_id": intake.id, **formatting.job_view(intake.job or {}), "trace_id": trace_id}
    hint = formatting.job_next_hint(out.get("job_status"))
    if hint:
        out["next"] = hint
    return out
