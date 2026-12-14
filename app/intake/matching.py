"""Job scoring and candidate-to-job matching against Questlight roles. A resume is matched against every job that is not
deleted, whatever its status (Active, On Hold, Closed...), and each match carries that status."""
import asyncio
import html
import math
import re
import time
from collections import Counter
from datetime import date

import httpx

from app import net
from app.intake import questlight
from app.observability import tracing

OPEN_STATUSES = {"active", "open"}  # the dev data uses both
KEEP_UPDATED = "We will keep you updated regarding the future availability of these job positions."
CLOSING_PASSED = "closing date passed"  # why a job Questlight still calls Active counts as Closed
TOP_N = 3
WEAK_BELOW = 40  # best score under this is reported as "no strong match"
WEIGHTS = {"skills": 40, "text": 20, "title": 15, "experience": 15, "degree": 5, "location": 5}
TEXT_FULL = 0.30  # a TF-IDF cosine this high counts as a full text match
THIN_SKILLS = 3  # jobs with fewer skills than this get proportionally less skill credit
THIN_TEXT_WORDS = 25  # jobs with fewer description words than this get proportionally less text credit
CACHE_S = 600  # the job list is big, so it is kept for 10 minutes
TIMEOUT_S = 60

STOP = set("""a an and are as at be by for from has have in is it of on or that the this to was were will with you your our
we they their them he she his her who what which about into over per via using use used work working role roles
resource resources requirement requirements position positions hiring urgent opening openings job jobs candidate
experience experienced years year strong good knowledge skills skill ability responsible responsibilities""".split())

_cache: dict = {"at": 0.0, "jobs": [], "all": []}  # jobs: the open ones; all: every job that is not deleted
_lock = asyncio.Lock()


def plain(text) -> str:
    return html.unescape(re.sub(r"<[^>]+>", " ", str(text or "")))


def words(text) -> list:
    return [w for w in re.findall(r"[a-z0-9][a-z0-9+#.]*", plain(text).lower().replace(" ", " "))
            if len(w) > 1 and w not in STOP]


def _has_phrase(haystack: str, phrase: str) -> bool:
    return bool(re.search(r"(?<![a-z0-9+#])" + re.escape(phrase) + r"(?![a-z0-9+#])", haystack))


def job_state(job: dict, today: date | None = None) -> dict:
    """Where a job stands, in words a recruiter uses: {"label", "detail", "active"}. label is Active, On Hold, Closed, Inactive or
    Not active; detail is what Questlight itself says when that is more specific ("Hold by Client", "Filled by us"), else "".
    A job Questlight still calls Active whose closing date has gone counts as Closed."""
    raw = " ".join(str(job.get("jobStatus") or "").split())
    low = raw.lower()
    if low in OPEN_STATUSES:
        closing = str(job.get("closingDate") or "")[:10]
        if closing[:4] >= "2000" and closing < (today or date.today()).isoformat():  # 1970 means "never set"
            return {"label": "Closed", "detail": CLOSING_PASSED, "active": False}
        return {"label": "Active", "detail": "", "active": True}
    if re.search(r"\bhold\b", low):
        label = "On Hold"
    elif re.search(r"\b(closed|filled|lost|cancelled|canceled)\b", low):
        label = "Closed"
    elif re.search(r"\bin-?active\b", low):
        label = "Inactive"
    else:
        label = "Not active"
    return {"label": label, "detail": raw if raw.lower() != label.lower() else "", "active": False}


def status_words(match: dict) -> str:
    """A match's status as written in an email or message: "Active", "On Hold (not active)", or "Closed (closing date passed)" for a
    job Questlight still calls Active whose closing date has gone. Empty when the match has none."""
    label = match.get("status") or ""
    if label == "Closed" and match.get("statusDetail") == CLOSING_PASSED:
        return f"Closed ({CLOSING_PASSED})"
    return f"{label} (not active)" if label in ("On Hold", "Closed") else label


def inactive_notice(matches: list) -> str | None:
    """The sentence that goes after a list of matched jobs when some of them are not active, or None when all are active. The
    same words everywhere (the agent's email, the form's email, the bulk summary)."""
    total = len(matches)
    off = sum(1 for m in matches if m.get("status") and not m.get("active"))
    if not off:
        return None
    if off == total:
        said = "This position is not active at the moment." if total == 1 else "These positions are not active at the moment."
    else:
        said = f"{off} of these positions {'is' if off == 1 else 'are'} not active at the moment."
    return f"Note: {said} {KEEP_UPDATED}"


def _is_open(job: dict, today: date) -> bool:
    return not job.get("isDeleted") and job_state(job, today)["active"]


async def fetch_open_jobs():
    """Returns (open jobs, error message). Cached for CACHE_S seconds. For what must only touch jobs that are open now: adding
    candidates to a job a recruiter names, and spotting a duplicate job."""
    return await _fetch("fetch open jobs", "jobs", "open_jobs")


async def fetch_all_jobs():
    """Returns (every job that is not deleted, whatever its status, error message). Cached for CACHE_S seconds. What a new
    resume is matched against, so jobs On Hold or Closed show up too, with their status."""
    return await _fetch("fetch jobs", "all", "jobs")


async def _fetch(span_name: str, key: str, count_name: str):
    with tracing.span(span_name) as s:
        async with _lock:  # requests arriving together on a cold cache (or the early warm-up and the match) download it once
            cached = bool(_cache[key]) and time.time() - _cache["at"] < CACHE_S
            err = None if cached else await _download_jobs()
            jobs = [] if err else _cache[key]
        s.set(from_cache=cached, **{count_name: len(jobs)})
        if err:
            s.fail(err)
        return jobs, err


async def warm_open_jobs():
    """Starts the job-list download early, so it runs while the resume is still being read and match_roles then finds
    it cached. Never raises: if the download fails, match_roles asks again and reports the error itself."""
    try:
        await fetch_all_jobs()
    except Exception:  # a background warm-up must not take the run down
        pass


async def _download_jobs():
    """Downloads Questlight's job list into the cache (both lists). Returns an error message, or None when it worked."""
    headers = questlight.auth_headers()
    if not headers:
        return "QUESTLIGHT_TOKEN is not set"
    try:
        async with net.client(TIMEOUT_S) as client:
            resp = await client.get(f"{questlight.api_base()}/jobs/all", headers=headers)
    except httpx.TimeoutException:
        return f"Questlight's job list didn't answer within {TIMEOUT_S}s"
    except httpx.HTTPError as exc:
        return f"couldn't reach Questlight ({type(exc).__name__}: {exc or 'no detail'})"
    tracing.current().set(http_status=resp.status_code)
    if resp.status_code != 200:
        return f"Questlight's job list returned HTTP {resp.status_code}"
    try:
        jobs = resp.json()["data"]
    except (ValueError, KeyError, TypeError):
        return "Questlight's job list had an unexpected format"
    today = date.today()
    alive = [j for j in jobs if not j.get("isDeleted")]
    _cache.update(at=time.time(), jobs=[j for j in alive if _is_open(j, today)], all=alive)
    tracing.current().set(all_jobs=len(jobs))
    return None


def add_open_job(job: dict) -> None:
    """A job just created from a JD, added to the cached lists so the next resume can be matched to it at once. A new list
    is made rather than appending, because a ranking may be reading the old one in another thread."""
    for key in ("jobs", "all"):
        if _cache[key]:  # nothing cached yet: the next download brings it anyway
            _cache[key] = [*_cache[key], job]


# ---------- the six scores, each 0..1 ----------

def _skills(job: dict, haystack: str):
    primary = [s.strip() for s in job.get("primarySkills") or [] if isinstance(s, str) and len(s.strip()) > 1]
    secondary = [s.strip() for s in job.get("secondarySkills") or [] if isinstance(s, str) and len(s.strip()) > 1]
    weighted = [(s, 1.0) for s in primary] + [(s, 0.5) for s in secondary]
    if not weighted:
        return 0.5, [], []
    hit = [(s, w) for s, w in weighted if _has_phrase(haystack, s.lower())]
    total = sum(w for _, w in weighted)
    # a job that lists one skill can't prove much: matching 1 of 1 counts for a third of a full 3-skill match
    got = sum(w for _, w in hit) / total * min(1.0, total / THIN_SKILLS)
    return got, [s for s, _ in hit], [s for s in primary if not _has_phrase(haystack, s.lower())]


TITLE_SAME = {"engineer": "developer", "programmer": "developer", "coder": "developer", "swe": "developer",
              "sr": "senior", "jr": "junior", "mgr": "manager", "exec": "executive"}


def _title_words(text) -> set:
    return {TITLE_SAME.get(w, w) for w in words(text)} - {"senior", "junior", "lead", "associate"}


def _title(job: dict, titles: list) -> float:
    want = _title_words(job.get("jobPositionTitle"))
    if not want or not titles:
        return 0.0
    return max(len(want & _title_words(t)) / len(want) for t in titles)


def _experience(job: dict, years: float):
    lo, hi = job.get("minExperience"), job.get("maxExperience")
    lo = lo if isinstance(lo, (int, float)) else 0
    hi = hi if isinstance(hi, (int, float)) else 0
    if not lo and not hi:
        return 0.5, "the job doesn't state a range"
    hi = hi or float("inf")
    if lo <= years <= hi:
        return 1.0, f"{years:.0f} yrs fits {lo}-{hi if hi != float('inf') else '+'}"
    if years < lo:
        return max(0.0, 1 - (lo - years) / max(lo, 1)), f"{years:.0f} yrs is under the {lo} wanted"
    return max(0.5, 1 - 0.1 * (years - hi)), f"{years:.0f} yrs is over the {hi:.0f} maximum"


def _degree(job: dict, degrees: list) -> float:
    raw = str(job.get("degree") or "").lower()
    if not raw.strip():
        return 0.5
    if not degrees:
        return 0.0
    if "graduate" in raw:  # "Graduate" / "Any graduate": any degree will do
        return 1.0
    wanted = {re.sub(r"[.\s]", "", t) for t in re.split(r"[/,;&|]|\bor\b|\band\b", raw)} - {""}
    have = {re.sub(r"[.\s]", "", d.lower()) for d in degrees}
    # "btech" matches "btechincomputerscience"; very short codes ("be") must match exactly
    return 1.0 if any(w == h or (len(w) >= 3 and w in h) or (len(h) >= 3 and h in w) for w in wanted for h in have) else 0.0


def _location(job: dict, address: str) -> float:
    # some jobs store numeric codes instead of place names; those can't be compared
    where = {w for w in words(" ".join(str(job.get(k) or "") for k in ("city", "state", "workLocation")))
             if not w.isdigit()} - {"india"}
    if not where:
        return 0.5
    mine = set(words(address)) - {"india"}
    if not mine:
        return 0.5
    return 1.0 if where & mine else 0.0


def job_text(job: dict):
    """A job as text for the index: (its words with the title counted 3 times, how many words it says apart from the title)."""
    body = " ".join([" ".join(map(str, job.get("primarySkills") or [])), plain(job.get("jobSummary")),
                     plain(job.get("additionalDetails"))])
    return Counter(words(" ".join([str(job.get("jobPositionTitle") or "")] * 3 + [body]))), len(words(body))


class TextIndex:
    """TF-IDF over a set of documents (the open jobs, or the candidates), so words that appear in nearly every document
    ("team", "development") count for little. docs: (word counts, size) pairs; size is how much the document actually
    says apart from its title, because a one-line document can't match on text."""

    def __init__(self, docs: list):
        self.docs = [d for d, _ in docs]
        self.sizes = [size for _, size in docs]
        df = Counter(w for d in self.docs for w in d)
        n = len(self.docs)
        self.idf = {w: math.log((1 + n) / (1 + c)) + 1 for w, c in df.items()}
        self.norms = [math.sqrt(sum((self._tf(c) * self.idf[w]) ** 2 for w, c in d.items())) or 1 for d in self.docs]

    @staticmethod
    def _tf(count: int) -> float:
        return 1 + math.log(count)

    def similarity(self, resume_words: Counter):
        q = {w: self._tf(c) * self.idf[w] for w, c in resume_words.items() if w in self.idf}
        qn = math.sqrt(sum(v * v for v in q.values())) or 1
        for d, norm, size in zip(self.docs, self.norms, self.sizes):
            cosine = sum(v * self._tf(d[w]) * self.idf[w] for w, v in q.items() if w in d) / (qn * norm)
            yield cosine * min(1.0, size / THIN_TEXT_WORDS)  # a job with a one-line description can't match on text


def score_fit(job: dict, text_sim: float, haystack: str, years: float, titles: list, degrees: list, address: str) -> dict:
    """How well one candidate fits one job, 0-100, from the six parts. This is the whole scoring: resume -> jobs (rank below)
    and job -> candidates (candidates.py) both call it. text_sim is the TF-IDF similarity from a TextIndex; haystack is the
    candidate's lower-cased text and skills."""
    s_skills, matched, missing = _skills(job, haystack)
    s_exp, exp_note = _experience(job, years)
    parts = {"skills": s_skills, "text": min(1.0, text_sim / TEXT_FULL), "title": _title(job, titles),
             "experience": s_exp, "degree": _degree(job, degrees), "location": _location(job, address)}
    return {"score": round(sum(WEIGHTS[k] * v for k, v in parts.items()), 1), "matchedSkills": matched, "missingSkills": missing,
            "experience": exp_note, "parts": {k: round(v * WEIGHTS[k], 1) for k, v in parts.items()}}


def find_job(ref: str, jobs: list):
    """Finds the one open job a recruiter means, by its job ID (JOB-...), its long ID or its title. Returns (job, choices):
    the job when exactly one fits, else None with the jobs that fit (empty when nothing does, so the recruiter can pick)."""
    want = " ".join(str(ref or "").lower().split())
    if not want:
        return None, []
    for j in jobs:
        if want in (str(j.get("jobId") or "").lower(), str(j.get("_id") or "").lower()):
            return j, []
    title = lambda j: " ".join(str(j.get("jobPositionTitle") or "").lower().split())
    same = [j for j in jobs if title(j) == want]
    if len(same) == 1:
        return same[0], []
    found = same or [j for j in jobs if all(_has_phrase(title(j), w) for w in want.split())]
    return (found[0], []) if len(found) == 1 else (None, found)


# ---------- the block ----------

def rank(jobs: list, parsed: dict, resume_text: str, top_n: int = TOP_N) -> list:
    """Scores every job for this candidate and returns the best top_n, best first."""
    skills = [s for s in (parsed.get("technical_skills") or []) + (parsed.get("skills") or []) if isinstance(s, str)]
    haystack = (resume_text.lower() + "\n" + "\n".join(s.lower() for s in skills))
    exp = parsed.get("total_experience") or {}
    years = (exp.get("years") or 0) + (exp.get("months") or 0) / 12
    titles = [j.get("jobTitle") for j in (parsed.get("workExperience") or [])[:3] if j.get("jobTitle")]
    degrees = [e.get("degree") for e in parsed.get("education") or [] if e.get("degree")]
    address = str(parsed.get("address") or "")
    sims = list(TextIndex([job_text(j) for j in jobs]).similarity(Counter(words(resume_text))))
    today = date.today()

    scored = []
    for job, sim in zip(jobs, sims):
        fit = score_fit(job, sim, haystack, years, titles, degrees, address)
        state = job_state(job, today)
        scored.append({"jobId": job.get("jobId"), "id": job.get("_id"), "title": str(job.get("jobPositionTitle") or "").strip(),
                       "status": state["label"], "statusDetail": state["detail"], "active": state["active"],
                       **fit, "location": ", ".join(str(job[k]) for k in ("city", "state") if job.get(k) and not str(job[k]).isdigit())})
    scored.sort(key=lambda m: m["score"], reverse=True)
    return scored[:top_n]


async def match_roles(parsed: dict, resume_text: str) -> dict:
    """Returns {"status": ok | no_strong_match | failed, "message", "jobs", "active_jobs", "matches"}. Every job that is not
    deleted is scored, whatever its status; each match says what its status is (see job_state)."""
    jobs, err = await fetch_all_jobs()
    if err:
        return {"status": "failed", "message": err, "jobs": 0, "active_jobs": 0, "matches": []}
    if not jobs:
        return {"status": "failed", "message": "Questlight has no jobs to match against", "jobs": 0, "active_jobs": 0, "matches": []}
    today = date.today()
    active = sum(1 for j in jobs if job_state(j, today)["active"])
    with tracing.span("score jobs") as s:
        # Plain CPU work (a few hundred jobs, under a second): a worker thread keeps the server answering other requests meanwhile.
        matches = await asyncio.to_thread(rank, jobs, parsed, resume_text)
        s.set(jobs_scored=len(jobs), best_score=matches[0]["score"])
    if matches[0]["score"] < WEAK_BELOW:
        return {"status": "no_strong_match", "jobs": len(jobs), "active_jobs": active, "matches": matches,
                "message": f"no strong match among {len(jobs)} jobs (best is {matches[0]['score']}, under {WEAK_BELOW})"}
    return {"status": "ok", "jobs": len(jobs), "active_jobs": active, "matches": matches,
            "message": f"best match: {matches[0]['title']} ({matches[0]['score']}) out of {len(jobs)} jobs"}
