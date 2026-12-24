"""Shaping results for the agent: short, with decision flags and a few plain facts, never the full parsed resume."""
from app import pipeline, settings
from app.agent import notify
from app.agent.intakes import Intake
from app.intake import matching, questlight
from app.observability import tracing

TOP_SKILLS = 20  # skills listed back to the agent; the profile in Questlight gets all of them
UNREADABLE = "name, email, phone or location (the parser couldn't read them)"


def candidate(parsed):
    """A short summary of the candidate. `parsed` is the (redacted when MASKING_ENABLED=true) resume JSON."""
    if not parsed:
        return None
    exp = parsed.get("total_experience") or {}
    skills = [s for s in (parsed.get("technical_skills") or []) + (parsed.get("skills") or []) if isinstance(s, str)]
    return {"name": parsed.get("name"), "email": parsed.get("email"), "phone": parsed.get("phoneNumber"),
            "location": parsed.get("address"),
            "experience": f"{exp.get('years') or 0} years {exp.get('months') or 0} months" if exp else None,
            "recent_roles": [" at ".join(x for x in (j.get("jobTitle"), j.get("companyName")) if x)
                             for j in (parsed.get("workExperience") or [])[:3]],
            "education": [e.get("degree") or e.get("institution") for e in parsed.get("education") or []],
            "skills": skills[:TOP_SKILLS]}


def top_roles(roles):
    """The matched jobs. status is what to write next to the job ("Active", "On Hold (not active)"); active is false for a job
    that is on hold, closed or otherwise not open; status_detail is Questlight's own word for it when that says more."""
    return [{"title": m["title"], "job_id": m["jobId"], "status": matching.status_words(m) or None, "active": m.get("active"),
             "status_detail": m.get("statusDetail") or None, "score": m["score"], "location": m["location"],
             "matched_skills": m["matchedSkills"][:8], "missing_skills": m["missingSkills"][:8],
             "experience": m["experience"], "screening": (m.get("screening") or {}).get("status")}
            for m in (roles or {}).get("matches") or []]


def inactive_notice(roles):
    """The sentence for the end of an email when some matched jobs are not active (None when they all are)."""
    return matching.inactive_notice((roles or {}).get("matches") or [])


def screening(roles):
    """Whether the candidate was put on the top jobs at the Screening stage: {status, message}, or None (not applicable)."""
    return (roles or {}).get("screening")


def profile_view(profile: dict) -> dict:
    view = {"status": profile.get("status"), "message": profile.get("message"),
            "candidate_id": profile.get("applicantId"), "resume_attached": profile.get("resume_attached"),
            "adjusted": profile.get("adjusted") or [],
            **({"existing": profile["existing"]} if profile.get("existing") else {})}
    url = questlight.link_for(profile)  # a profile just created or already there: where to open it
    if url:
        view["profile_url"] = url
        view["candidate_id_link"] = questlight.id_link(view["candidate_id"], url)
    return view


def next_hint(status):
    """What the agent should do next, for a profile in this state (None when there is nothing more to do)."""
    if status == "failed":
        return "create_profile(file_id) retries the creation"
    if status == "duplicate":
        return ("tell the recruiter this candidate is already in Questlight and to check the profile there (see profile.existing: its "
                "status, whether a resume is on file). Write the candidate ID as profile.candidate_id_link, which is a link to the "
                "profile (profile.candidate_id on its own when there is no link)")
    if status in ("not_created", "skipped"):
        return ("ask the recruiter for each missing item, then provide_missing_details(file_id, answers) and "
                "create_profile(file_id); or create_profile(file_id, fill_missing=true) if they say to go ahead without it")
    return None


def for_agent(result: dict) -> dict:
    """Trims the pipeline's result to what the agent needs."""
    if not result["ok"]:
        out = {"ok": False, "decision": "error", "file": result["file"], "error": result["error"], "profile_created": False}
        if result.get("rejected_format"):
            out["rejected_format"] = True
        return out
    profile = result.get("profile") or {}
    roles = result.get("roles") or {}
    return {
        "ok": True, "file": result["file"], "parser": result.get("parser"),
        "decision": result["decision"], "reason": result["reason"],
        "candidate": candidate(result.get("redacted")),
        "profile_created": profile.get("status") == "created",
        "profile": profile_view(profile) if profile else None,
        "info_complete": not result.get("missing_fields"),
        "missing_required": result.get("missing_fields") or [],
        "missing_items": profile.get("missing_items") or [],
        "missing_recommended": result.get("missing_recommended") or [],
        "note": result.get("warning"),
        "roles_status": roles.get("status"), "roles_message": roles.get("message"), "top_roles": top_roles(roles),
        "inactive_notice": inactive_notice(roles), "screening": screening(roles), "trace_id": (result.get("trace") or {}).get("trace_id"),
        "timings_s": tracing.stage_seconds(result.get("trace")),
    }


def for_applicant(out: dict) -> dict:
    """What the agent is given when the email came from an applicant (a sender outside the company): only the reply to send. The
    candidate, the roles, the screening, the candidate code and the profile link are left out, so nothing of them can end up in it."""
    return {"ok": out.get("ok", True), "sender": "applicant", "file": out.get("file"), "decision": out.get("decision"),
            **({"format_notice": out["format_notice"]} if out.get("format_notice") else {}),
            "reply_text": notify.applicant_reply(out),
            "next": "your whole reply is reply_text, word for word: this email is from an applicant, not a recruiter. Add nothing"}


def status_of(intake: Intake) -> dict:
    """What process_resume answers for a file it already processed in this chat: where things stand now (including
    details supplied since), without parsing or writing anything again."""
    profile = intake.profile or {"status": "not_created", "message": "no profile has been created yet"}
    exists = profile.get("status") in ("created", "duplicate")
    checked = questlight.review(intake.parsed) if intake.parsed is not None else None
    if exists:
        missing, items = [], []
    elif checked:
        missing, items = checked["missing"], checked["items"]
    else:
        missing, items = [UNREADABLE], questlight.unreadable_items(intake.incomplete)
    roles = intake.roles or {}
    out = {"ok": True, "file": intake.name, "parser": settings.PARSER, "decision": "accepted",
           "reason": "this file was already processed in this chat, so nothing was run again",
           "candidate": candidate(pipeline.redact(intake.parsed)) if intake.parsed else None,
           "profile_created": profile.get("status") == "created", "profile": profile_view(profile),
           "info_complete": not missing, "missing_required": missing, "missing_items": items,
           "missing_recommended": questlight.missing_recommended(checked["applicant"]) if checked else [],
           "note": None, "roles_status": roles.get("status"), "roles_message": roles.get("message"),
           "top_roles": top_roles(roles), "inactive_notice": inactive_notice(roles), "screening": screening(roles), "file_id": intake.id}
    hint = next_hint(profile.get("status"))
    if hint:
        out["next"] = hint
    elif not roles:
        out["next"] = "match_roles(file_id) shows the best matching roles"
    return out


# ---------- job descriptions ----------

def job_for_agent(result: dict) -> dict:
    """Trims the JD intake's result (app/job_pipeline.py) to what the agent needs."""
    if not result["ok"]:
        out = {"ok": False, "kind": "job_description", "decision": "error", "file": result.get("file"),
               "error": result["error"], "job_created": False}
        if result.get("rejected_format"):
            out["rejected_format"] = True
        return out
    kind = result.get("kind")
    if kind in ("junk", "unclear"):
        return {"ok": True, "kind": kind, "decision": result["decision"], "file": result.get("file"),
                "reason": result.get("reason"), "job_created": False}
    job = result.get("job") or {}
    return {"ok": True, "kind": "job_description", "file": result.get("file"), "decision": "job_description",
            **job_view(job), "trace_id": (result.get("trace") or {}).get("trace_id"),
            "timings_s": tracing.stage_seconds(result.get("trace"))}


def job_view(job: dict) -> dict:
    """Where a JD's job stands: the job itself, what is missing, and (once created) the candidates screened."""
    scan = job.get("candidates") or {}
    screening = job.get("screening") or {}
    by_code = {r["candidate"]: r["status"] for r in screening.get("results") or []}
    out = {"job_created": job.get("status") == "created", "job_status": job.get("status"), "job_message": job.get("message"),
           "job_id": job.get("job_id"), "job": job.get("preview"), "adjusted": job.get("adjusted") or [],
           "missing_items": job.get("missing_items") or [], "duplicates": job.get("duplicates") or []}
    if job.get("status") == "created":
        out.update(questlight_matching=(job.get("questlight_matching") or {}).get("message"),
                   candidates_status=scan.get("status"), candidates_message=scan.get("message"),
                   top_candidates=[{"name": c["name"], "candidate_id": c["code"], "score": c["score"], "status": c["status"],
                                    "experience": c["experience"], "matched_skills": c["matchedSkills"][:8],
                                    "missing_skills": c["missingSkills"][:8], "screening": by_code.get(c["code"])}
                                   for c in scan.get("candidates") or []],
                   screening={"status": screening.get("status"), "message": screening.get("message")})
        if scan.get("on_job_check"):
            out["note"] = scan["on_job_check"]
    return out


def job_next_hint(status) -> str | None:
    if status == "not_created":
        return "ask the recruiter for each missing item, then provide_job_details(jd_id, answers) and create_job(jd_id)"
    if status == "duplicate_found":
        return "show the recruiter the matching open job(s) and ask; only if they say to create it anyway, call create_job(jd_id, allow_duplicate=true)"
    if status == "failed":
        return "create_job(jd_id) tries again (check Questlight first if the message says the job may have been created)"
    return None
