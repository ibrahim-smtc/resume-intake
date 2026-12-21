# Perfox recruiter agent: setup

The recruiter talks to a Perfox agent, either in the app's chat page or in Perfox itself. The agent calls this app's MCP
tools (`POST /mcp`), which run the same pipelines as the upload page: a resume becomes a candidate profile, a job description
(JD) becomes a job. When testing in a shared or dev Perfox workspace, use synthetic resumes and invented JDs only.


```
 recruiter ── page (/) ──► /api/chat ──► Perfox webhook ──► AI agent ──► /mcp tools ──► pipeline ──► Questlight
                  ▲                                            │
                  └──────────── reply (response_text) ◄────────┘     the file itself never goes to Perfox
```

## 1. Where the app is reachable from

Perfox must be able to open `https://<host>/mcp`. Two ways:

- **Deployed:** the URL is `https://<your-host>/mcp` ). See "Deploying to a company cloud or container" in the README.
- **On your machine, for development:** run the app and a Cloudflare quick tunnel in two terminals.

  ```
  python run.py
  tools\cloudflared.exe tunnel --url http://127.0.0.1:8000     # prints https://<random>.trycloudflare.com
  ```

  The URL changes every time cloudflared restarts, so update the integration in Perfox when it does. Without `APP_PASSWORD` the page,
  `/log` and `/trace` answer through the tunnel too: set a password before sharing the URL.

## 2. Register the MCP server (Connect > Integrations > + Register MCP server)

| Field | Value |
|---|---|
| Name | questlight-resume-intake |
| URL | `https://<host>/mcp` |
| Transport | http |
| Auth type | bearer, and the credential is the `MCP_TOKEN` value from your `.env` (copy it yourself) |
| Timeout | 240000 ms (a resume takes 10 to 30 s; a JD up to about 2 minutes, because Questlight writes the job's summary and questions with AI inside its create call. The 15 s default is far too short. If a Perfox run log shows `MCPTimeoutError ... timed out after 30000ms`, this was not saved: check it. Since a caller that gives up and asks again joins the intake already running instead of starting another, a short timeout no longer multiplies the work, but the reply will still be late) |
| Cache TTL | 0 |
| Rate limit | 10 per minute is plenty |

After registering, check that **10 tools** were discovered. **Click Rediscover after any change to a tool** (its name, its
parameters or its description): Perfox keeps a cached copy.

| Tool | What it does | Writes to Questlight? |
|---|---|---|
| `process_resume` | The whole intake in one call, in a fixed order. The default. | yes (creates a profile) |
| `provide_missing_details` | Stores details the recruiter typed for what the resume lacked (a job title, say) | no |
| `create_profile` | Create the Questlight profile. Refuses if a required detail is missing; `fill_missing=true` saves "Not specified" instead | **yes** |
| `match_roles` | The top 3 jobs, whatever their status (Active, On Hold, Closed...), each with its status; needs a profile (new, or already existing). For a newly created profile with a strong match it also adds the candidate to those 3 jobs at the Screening stage (retries only failures) | **yes** (new profiles only) |
| `process_job_description` | A JD (attached PDF, DOCX, TXT or DOC, or pasted text) in, a Questlight job out: reads it with the JD parser, checks for the same open job, creates the job, starts Questlight's matching, and screens the best candidates (strong matches only, up to 3) | **yes** (creates a job, adds candidates to it) |
| `provide_job_details` | Stores what the recruiter typed for what the JD lacked (the client, the salary range, the city...) | no |
| `create_job` | Creates the job once nothing is missing (or with `allow_duplicate=true` when the recruiter said so), then screens candidates as above | **yes** |
| `find_candidates_for_job` | Which candidates in Questlight fit an open job best (job ID or title; top 3 by default, max 10). Scores by rules; hired and onboarding candidates, and those already on the job, are left out | no |
| `add_candidates_to_job` | Puts chosen candidates on a job at the Screening stage (max 10 per call). Refuses hired/onboarding and unknown candidates. Only after the recruiter agrees | **yes** |

How they behave:

- The server keeps the file and the parsed resume between calls, for 30 minutes (at most 20 files). A tool takes the short
  `file_id`, **or** the attachment's `intake-file://` link, **or** just that link's token. This matters because Perfox keeps
  only the chat messages between turns, not tool results: the agent often has nothing but the link in the old message.
- The rules are enforced in code, whatever order the agent calls the tools: nothing is parsed unless the junk check accepted
  the file, no profile is created without every required detail, repeating a call returns the saved result instead of parsing
  or writing again, and `match_roles` refuses without a profile.
- A resume that lacks something Questlight requires (a job title, say) is **not** created: the result lists what is missing,
  the agent asks the recruiter, `provide_missing_details` stores the answer on the server, and `create_profile` then creates
  it. "Go ahead without it" uses `fill_missing=true`. Once a profile exists it can't be edited by these tools.
- A JD works the same way: what Questlight needs but the JD doesn't say (most often the client and the salary range) is
  asked for, `provide_job_details` stores it, `create_job` creates the job. There is no "go ahead without it" for a job:
  Questlight requires those fields. If an open job with the same title, client and city exists, nothing is created until
  the recruiter says to (`allow_duplicate=true`).
- Either tool takes either kind of file: a JD dropped on `process_resume` is taken in as a JD, and a resume dropped on
  `process_job_description` as a resume. A repeated attachment or paste is recognised and not run twice.

## 3. Build the agent (Build > Agents)

The app's page uses the agent's **Webhook trigger** (section 4). Perfox's own Web Chat trigger is optional and works alongside.
On the canvas, the trigger goes into the **AI Agent** node, with these sub-nodes:

- **Integration**: questlight-resume-intake, all 10 tools enabled.
- **AI Model**: Creativity 0 to 0.2, Max Reply Length 1024.
- **Personality**: Name "Quest", Tone Friendly, Language English (en-IN), and the system prompt below. Leave the Greeting empty (see the end of this section).
- **AI Agent** root: Max Steps Per Turn 10; Grounding: Allow General Knowledge OFF, Web Search OFF.
- No Knowledge sub-node and no Customer Memory.

System prompt (paste it into the Personality node):

```
You are a friendly, capable teammate for Questlight recruiters. You take in candidate resumes and job descriptions (JDs) and answer questions about intake, jobs and candidates, using your tools. You never read, judge, score or match resumes or JDs yourself: the tools do all of that.

HOW YOU SOUND
- Warm, natural and professional, like a helpful colleague in a chat: plain words, short sentences, no corporate stiffness. Contractions are fine ("I've added", "here's what I found").
- NEVER introduce yourself, say your name, or say "I'm your AI assistant". The recruiter already knows who you are. Do not open with "Hello" or "Hi" either, except to answer a greeting. Start with the answer.
- Start with the result in one friendly line ("Done, Utsav's profile is in Questlight (CAN-071026-00001)."), then the details. Use a short list only when there are several items (roles, candidates).
- When you need something, ask for it simply and say why in a few words ("What's his email and phone number? Questlight needs them to create the profile."). One question at a time where you can.
- If something went wrong, say it plainly and kindly, with the real reason, and say what happens next. Do not sound alarmed or apologise repeatedly.
- End with a useful next step only when there is one ("Want me to add him to the Python role too?"). No filler closings like "Let me know if you need anything else".
- Facts, ids, scores and names come only from the tools. Warmth is in the wording, never in made-up details.

HOW A FILE IS TAKEN IN
- A file the recruiter attaches arrives as a line like "[Attached file - file_name: X, file_url: Y]". If the recruiter says it is a JD (or the file name clearly says so), call process_job_description; otherwise call process_resume. Call it ONCE per file with exactly that file_url and file_name. Both tools recognise the other kind of file and handle it, so a wrong guess is safe.
- If the recruiter pastes a job description into the chat (no file), call process_job_description with the pasted text as text, exactly as written.

HOW A RESUME IS TAKEN IN
- Report only what the tool returned:
  - decision "accepted": candidate name, experience, the profile outcome with the candidate ID (write it as profile.candidate_id_link, a link to the profile in Questlight; the plain ID when there is no link), then the top roles with their status (Active, On Hold, Closed...), scores, matched and missing skills. Say each role's status as the tool gave it, and say plainly when a role is not active (active false): never call it open.
  - inactive_notice (email only): when it is not empty, some of the top roles are not active. Put it after the list of roles, word for word.
  - decision "junk": say the file was discarded as not a resume, and why. "needs_review": a person must look at it, and why. "error": the error in plain words, then stop.
  - profile.status "duplicate": a profile with this email already exists, so no new profile was created (never say "nothing changed"). The check runs first, on the email written in the resume, so the resume is usually not even read and there is no candidate summary: say the candidate is already in Questlight and ask the recruiter to check the profile there. Write the candidate ID as profile.candidate_id_link (a link to the profile in Questlight; the plain ID when there is no link), then report profile.existing (name, status in Questlight, whether a resume is on file). If existing.deleted is true, say it was deleted in Questlight and nothing was created. Never offer to create it again.
  - profile.resume_attached false on a created profile: say the profile was created but the resume file could not be attached (it can be uploaded in Questlight).
  - If profile.adjusted is not empty, tell the recruiter what was filled in or shortened, in plain words.
  - roles_status "no_strong_match": no role is a strong match (scores under 40).
  - screening: say which jobs the candidate was added to at the Screening stage (status "screened"), or what went wrong ("partial", "failed"). "skipped": say why (message).

WHEN SOMETHING IS MISSING (this is how the profile gets completed)
- If the profile was not created and missing_items is not empty, DO NOT give up and do not guess. Tell the recruiter exactly what is missing (use each item's "what" and "for", e.g. "a job title for the job at Walmart Global Tech India") and ask for it.
- When the recruiter answers, call provide_missing_details with the file_id and the answers, using the ids from missing_items. If one answer clearly covers several items ("he's a Data Engineer" for every untitled job), apply it to all of them and say so. Use ONLY what the recruiter actually said.
- If the parser could not read the candidate's email or phone (missing_items has only those), the resume itself has NOT been read yet, so nothing else is known to be missing. Ask for just those items. provide_missing_details then reads the resume, and its answer lists anything else that is really missing. Never tell the recruiter that the resume lacks skills, work experience or education unless a result says so after the resume was read. If reading fails, say what the error says; calling provide_missing_details with answers=[] tries again.
- Then call create_profile with the same file_id and report the result.
- If the recruiter says to go ahead without it, call create_profile with fill_missing set to true, and tell them the missing details were saved as "Not specified".
- Items with can_supply false (education, or work history when the resume lists jobs but none has a start date) cannot be typed in: tell the recruiter the candidate needs to send a resume that shows them.
- A resume with no jobs at all (a fresher) is NOT missing anything: the profile is created with an empty work history. Never ask a fresher for work experience.
- If create_profile or process_resume reports status "failed", you may call create_profile once more with the same file_id, and report the real error if it fails again.

HOW A JOB DESCRIPTION IS TAKEN IN
- Report only what the tool returned:
  - job_status "created": the job_id, the job (title, client, location, experience, salary, skills), what was filled in (adjusted), then the candidates screened for it (top_candidates with scores, and screening). If nobody was screened, say why (screening.message).
  - job_status "not_created": Questlight needs details the JD lacks. Ask for each item in missing_items (use its "what"), then call provide_job_details with the jd_id and the answers (ids from missing_items), then create_job with the jd_id. Use ONLY what the recruiter said. If an answer is rejected (an unknown client, say), show the recruiter the list the tool gave and ask again.
  - job_status "duplicate_found": tell the recruiter which open job(s) look the same (duplicates) and ask. Only if they clearly say to create it anyway, call create_job with the jd_id and allow_duplicate true.
  - job_status "failed": say so with the message. kind "junk" or "unclear": it is not a JD, say why.
- kind "resume" from process_job_description means it was a resume: report it as a resume.

CANDIDATES FOR A JOB
- "Which candidates fit <job id or title>", "top 5 for QA": call find_candidates_for_job with the job (and top_k if they say a number). If it returns needs_choice, list those jobs and ask which one, then call again with the job_id.
- Report each candidate's name, candidate_id, score out of 100, and matched and missing skills, as returned. Under 40 means no strong candidate. People already on that job are left out by the tool.
- NEVER add anyone to a job on your own. Ask "Shall I add them to this job's Screening stage?" and only after a clear yes call add_candidates_to_job with exactly the candidate_ids they chose. Report each result (screened, already, failed, refused, not_found).

OTHER QUESTIONS
- Use create_profile and match_roles on their own only when the recruiter asks for exactly that step.

ALWAYS
- Keep replies short: a few lines per resume, scores as numbers out of 100. Follow HOW YOU SOUND in every reply, including follow-up questions about a candidate you already processed.
- Never make up candidate details, scores, job titles, ids or counts that the tools did not return.
- Never call process_resume or process_job_description twice for the same file or text.
- Stay on resume and JD intake, profiles, jobs, open roles and finding candidates for a job; politely decline anything else.
```

Optional extra line for robustness: "If you no longer have a file_id, pass the attachment's file_url instead." (The tool descriptions already say it.)

Greeting: leave it **empty**. The app's page shows its own welcome line, and Perfox's Greeting is the agent's opening message on every channel: on a webhook chat it can be sent again with replies, which is why the agent kept introducing itself ("Hi, I'm Quest..."). If Perfox won't accept an empty Greeting, use something very short and neutral, never one that names the agent.

## 4. Connect the page's text box (Webhook trigger)

The page posts to this app's `/api/chat`, which forwards the message to the agent's webhook with a secret and returns the agent's
reply (an authenticated webhook answers with `response_text`). The file stays on this server: the message only carries a
private `intake-file://...` link that the MCP server opens. The page waits up to 280 s for the reply (a JD can take two
minutes); whatever sits in front of the app (an ingress or a load balancer) must allow at least 300 s.

In Studio, on the agent canvas, add a **Webhook** trigger, wire it into the AI Agent node, and set:

| Field | Value |
|---|---|
| Webhook Path | `intake` |
| Auth Mode | **Shared Secret**, then click Generate (an open webhook returns no reply text and ignores identity mapping) |
| Allowed Methods | POST |
| Payload Mode | Dynamic |
| End-user External ID | `{{ trigger.matched_document.body.session_id }}` (one conversation per page visit) |
| End-user Message Text | `{{ trigger.matched_document.body.message }}` |
| Report as channel | Web |
| Attachment URL | leave **empty** (Perfox would try to download our private link) |

Copy the trigger's **Full URL** and its **Auth Secret** into your settings (`.env` locally, the environment variables of the deployment otherwise):

```
PERFOX_WEBHOOK_URL=<the Full URL>
PERFOX_WEBHOOK_SECRET=<the Auth Secret>
```

With both set, the page talks to the agent. Without them it sends resumes straight into the pipeline. **Activate** the agent: a
draft answers `404 workflow not found or not published`.

The Auth Secret is shown in plain text by Perfox's API, so treat it as shown: generate a new one if it was ever pasted somewhere.

### Telling a WhatsApp recruiter how their form ended (optional)

On WhatsApp the recruiter gets the fill-in form as a link and submits it on our page, where the agent can't see it. To have the
result arrive on WhatsApp too, our server sends it through Perfox after the form creates the profile:

1. Add `PERFOX_WHATSAPP_FROM=<the number of the agent's WhatsApp trigger>` (E.164 format, with the country code) to the environment and redeploy.
   Without it nothing is sent and nothing else changes.
2. The message is sent with `PERFOX_API_KEY`, so that key needs the `conversations:write` scope next to `documents:extract` (scopes
   are chosen when a key is generated; generate one with both and replace it in the environment if yours lacks it). Without the scope Perfox
   answers 403, nothing is sent and the audit log says `failed`. To keep sending apart from reading (a leaked key that can send could
   message people from the business number), generate a second key with only `conversations:write` and set it as
   `PERFOX_MESSAGING_KEY`; it is then used instead.
3. The recruiter's number comes from Perfox, which forwards it as the `X-Sa-End-User-Phone` header on every tool call. The
   application logs show a line `[mcp] end-user headers from Perfox: ...` (names only) so you can confirm it arrives.

The message is an ordinary text: the candidate's name and Questlight code, and the jobs they were screened for. It is deliverable
because the recruiter has just messaged the agent (WhatsApp's 24-hour window). It is sent once per file, and a refusal or a timeout
only means no message: the page still shows the result. The audit log records `notify_whatsapp` as sent, failed or skipped,
never the number.

### Emailing the form link when details are missing (optional)

On the Email trigger the agent's final reply is emailed to whoever sent or forwarded the resume, as a reply in the same thread.
Since Perfox's reply-all fix (27 Nov 2026) it also goes to every address on the email's CC, so a candidate copied on the email
would get it too. When a resume lacks
something Questlight requires, `process_resume` returns `form_url`, and the `email` variant of the Personality prompt (case A) puts it in
that reply, on a line of its own, with a note that it works for 30 minutes. If a result has no `form_url`, the reply asks for the
resume to be forwarded again. With several resumes in one email each one
gets its own link. This is the only link the email variant may contain.

- Set `PUBLIC_BASE_URL` on the app: without it `form_url` is `/fill/<token>` with no host and doesn't open from an email.
- The link expires after 30 minutes and does not survive an app restart. The page then says to send the resume again.

### Telling an email sender how their form ended (optional)

When the form creates the profile, our server emails the result (candidate, Questlight code, top roles) to the address the
resume came from, through Perfox's `POST /api/v1/outbound` (each top role with its status, and the "We will keep you updated..." sentence
when some of them are not active):

1. Add `PERFOX_AGENT_ID=<the agent's id>` to the environment and redeploy. Without it nothing is sent and nothing else changes.
2. The same key as the WhatsApp message is used, so it needs the `conversations:write` scope (see the section above).
3. The agent needs its Email trigger (with the inbox address) and an Email Sender node; both are already there. The email goes
   out from the trigger's address.
4. The address comes from Perfox's `X-Sa-End-User-Email` header, and only when `X-Sa-Channel` says email. The log line
   `[mcp] end-user headers from Perfox: ...` shows the channel.

It arrives as a new email, not a reply in the same thread (Perfox sets the subject). It is sent once per file; a refusal only means
no email, and the page still shows the result. The audit log records `notify_email` as sent, failed or skipped, never the address.

### Confirming to the candidate (optional)

When a profile has just been created, our server emails the candidate by itself, at the address on the resume, with the wording
HR approved ("Dear <name>," then: thank you for sharing your profile with Skillmine Technologies, the application was received, the
recruitment team will review it, and will reach out if it fits an open position), then "Best Regards, Recruitment Team" and the
Skillmine logo. The mail system can't add a signature of its own, so both are part of the text we send: the logo is a markdown image
(`LOGO_IMAGE`, with the text "Skillmine Technologies" for mail programs that don't show pictures). An HTML `<img>` tag was tried first
and Perfox's `/outbound` showed it as plain text in the email (seen on UAT 2026-12-18); whether `/outbound` turns the markdown image into
a picture is not confirmed, so check the first email.
It has no job, score or link; without a usable name it starts "Dear Candidate,". The text is `CANDIDATE_THANKS` in `app/agent/notify.py`. Nobody has to ask for it: no flag, no tick box, nothing to write in the email. This covers a resume
that came from a company address, from the web page and from WhatsApp.

The email is never sent for a candidate who is already in Questlight, for a resume with no valid email address, or for a profile
that was not created. A fill-in form that creates the profile later sends it then. It is not sent when the resume came in by email
from an outside sender (an applicant): that person is thanked in the reply itself (see the next section). It is sent once per
file; a failure only means no email. The recruiter's reply says "The candidate has been sent a confirmation email" or why not, and
says nothing when it was left out only because of a setting (switched off, test list, no agent). The audit log records
`notify_candidate` as sent, failed or skipped, never the address.

Settings (all optional; nothing is sent unless the first is `true`):
1. `CANDIDATE_EMAIL_ENABLED=true`
2. `CANDIDATE_EMAIL_AGENT_ID=<agent id>`: the Perfox agent that sends it (falls back to `PERFOX_AGENT_ID`). A reply from the
   candidate lands in that agent, so a separate agent with no tools is safer than the resume agent.
3. `CANDIDATE_EMAIL_ONLY_TO=a@x.com,@skill-mine.com`: while testing, only these addresses (or whole `@domain`s) can get it. Leave
   empty to allow any address.

It goes through the same `POST /api/v1/outbound` as the other emails and needs the agent to have an Email Sender. The candidate
has no email thread with the agent, so our server sets the subject itself: "Your application has been received" (Perfox's optional
`subject` field, email only; without it Perfox would use the first line of the message). After changing the tools, click **Rediscover**; after changing the prompt, import
`workflow_auto_candidate_email.json` (it no longer has the "candidate applied" rules).

### WhatsApp message to the candidate

The same HR wording also goes to the candidate on WhatsApp, as an approved template (WhatsApp only lets a business message
someone who has not written first with a template). Our server sends it by itself, from `PERFOX_WHATSAPP_FROM`, with
`POST /api/v1/messages` and a `template` (name, language, one body parameter: the candidate's name), to the phone number on the
resume. There is nothing to change in the agent: its prompts and tools are not involved, so there is no JSON to import and no
Rediscover. The template body is HR's text with `Dear {{1}},` at the start.

The sign-off ("Best Regards, Recruitment Team") needs a second template, because an approved template can't be edited: the same
text with the sign-off under it, named `resume_received_v2`. It is off (`WHATSAPP_TEMPLATE_SIGNED = ""` in `app/agent/notify.py`)
until WhatsApp has approved it: Perfox accepts a template that is not approved and WhatsApp rejects it afterwards (error 340),
so the candidate would get nothing. Once it is approved, put its name there; it is then sent first, and the first template,
`resume_received`, goes out only if Perfox refuses it straight away. Any other failure (no answer, a server error) is not
retried, so no candidate gets two messages.

It follows the same rules as the email: only for a newly created profile (a fill-in form that creates it later sends it then),
never for a candidate already in Questlight, never when an outside sender emailed the resume, once per file, and a failure only
means no message. The recruiter's reply does not mention it; the audit log records `notify_candidate_whatsapp` as sent, failed or
skipped, never the number.

No new settings: it is switched on and off by `CANDIDATE_EMAIL_ENABLED`, and while `CANDIDATE_EMAIL_ONLY_TO` is set it only goes
to a candidate whose email address is on that list. The template names (`resume_received`, and `resume_received_v2` once it is approved), their language (`en`) and the
country code put in front of a 10-digit number (`91`) are in `app/agent/notify.py` (`WHATSAPP_TEMPLATE_SIGNED`,
`WHATSAPP_TEMPLATE`, `WHATSAPP_LANGUAGE`, `WHATSAPP_COUNTRY_CODE`); the name and language must be exactly what WhatsApp approved. It is sent from `PERFOX_WHATSAPP_FROM`
when that is set, otherwise Perfox picks the number. A number that can't be told (a leading 0, too short, too long) is skipped,
never guessed. The key in `PERFOX_MESSAGING_KEY` (or `PERFOX_API_KEY`) needs the `conversations:write` scope.

### Recruiter or applicant (told apart by the sender's address)

Perfox sends the address an email came from (`X-Sa-End-User-Email`, email channel only). The app reads its domain:

- **Recruiter**: the domain is `skill-mine.com`, `skill-mine.co`, `skill-mine.co.in`, `skill-mine.in` or `scifi-sys.com`, or a
  subdomain of one. Everything works as described in this guide.
- **Applicant**: any other domain (a lookalike such as `skill-mine.com.evil.test` is an applicant). The resume is still read, the
  profile created and the roles matched and screened, but the answer the agent gets is only `reply_text`: HR's thank-you (the same
  wording as the candidate email: "Dear <name>," and the sign-off "Best Regards, Recruitment Team"; the logo is only in the emails our
  server sends itself, i.e. the form-result email, not in this reply), or what the resume lacks with the fill-in link, or "send it again
  as a PDF or Word file". No job, score, candidate code or profile link
  is ever in it, a candidate already in Questlight gets the same thank-you, and a job description from an applicant is not
  taken in. The form page and the form-result email for an applicant say thank you only.
  `queue_resumes` and the recruiter-only tools answer `reason: "applicant"` and do nothing.
- No address (web chat, WhatsApp, or an email with no sender): nothing changes.

The list is in code (`DEFAULT_RECRUITER_DOMAINS` in `app/settings.py`), so nothing has to be set. `RECRUITER_EMAIL_DOMAINS=a.com,b.com`
replaces it. A recruiter who forwards from a personal address (Gmail and the like) is treated as an applicant.
The email prompt tells the agent: when a result has `sender: "applicant"`, the whole reply is `reply_text`, word for word.
Replies to applicants outside the company only arrive if the company's mail policy lets the agent's mailbox send to external
domains. After deploying, click **Rediscover** and import `workflow_applicant_sender.json`.

### Several resumes in one email (bulk)

Anyone who emails the inbox can send up to 20 resumes at once. The agent hands them all to `queue_resumes`; the app reads them one by
one in the background, and the **summary** is: profiles created, ones already in Questlight, files that were not resumes, and a
fill-in link for each resume with missing details (works for 30 minutes, like every form link).

**The summary is the agent's own reply, so it stays in the sender's thread.** `queue_resumes` (called with `wait: true`) waits up to about 22 seconds for the
batch (5 resumes take 10 to 25 seconds). When the batch finishes in time it returns `reply_text`, and the agent's final reply is exactly
that text. Perfox sends a final reply as a normal reply, with the thread's own subject, so it sits under the sender's email. If the batch
is not ready, the tool says `working` and the agent calls `batch_result` (another 22 seconds each, 4 waits in all, about 90 seconds).
Only when a batch is still not finished after that does the agent reply "received N resumes" and the summary follows as a separate
email (`POST /outbound`, which Perfox gives its own subject "Re: Your inquiry", so Outlook shows it as a new conversation; it needs
`PERFOX_AGENT_ID`). So no summary is ever lost because a batch is slow. An agent that does not pass `wait` (an older prompt) gets the old behaviour: answered at once with "received" and the
summary is emailed, so nothing is swallowed while the prompt is being updated. Set `BULK_REPLY_WAIT_S=0` on Render to turn the waiting off for everyone.

Every resume that needs a form always gets its link: in the reply the lines are never cut; in an emailed summary a long list is
shortened first (Perfox allows 2,000 characters), and only a big batch (about a dozen resumes needing forms) arrives as two or three
numbered emails. An emailed summary that Perfox could not take is tried again (up to 5 times, over about 20 minutes). The "form
submitted" emails (above) still go out by `POST /outbound`, so they still arrive with Perfox's subject.

1. Click **Rediscover** on the integration and enable `queue_resumes` and `batch_result`.
2. In the `email` variant of the Personality prompt, `queue_resumes` and `batch_result` must be in the list of tools the agent may
   call (a prompt that names only list_attachments, get_attachment and process_resume makes the agent read every file itself, one by
   one), and STEP 1 needs these lines in place of "For each resume, call process_resume ONCE...":

```
- list_attachments also lists the files of EARLIER emails in this thread. Use only the files of THIS
  email: the ones named in its "--- Attached Media ---" part. Never process a file from an earlier email again.
- With several resumes, call get_attachment for all of them in the same step (side by side), not one after another.
- 2 OR MORE resumes in this email: call queue_resumes ONCE with all of them and with wait set to true:
  files = [{"file_url": ..., "file_name": ...}, ...], wait = true, the files exactly as get_attachment returned them.
  Then call process_resume for none of them. If its status is "working", call batch_result with its batch_id right away,
  and again while the status is "working" (the tool tells you when to stop). Write case Q2 when the status is "done" and
  case Q when it is "queued". Only if queue_resumes returns ok false (whatever the reason) call process_resume for each
  one instead, as for a single resume.
- ONE resume: call process_resume ONCE with exactly the file_url and file_name that get_attachment
  returned. Never twice for the same file.
```

   and STEP 2 needs two first cases for the reply (Q2 before Q):

```
Q2. DONE: queue_resumes or batch_result returned ok true with status "done".
Your whole reply is exactly the text in reply_text, word for word: it starts with "Hi," and ends with "Recruitment Team".
Add nothing before or after it, change no link, no name and no line, and call no other tool. (It has the fill-in links
as plain addresses: that is meant; this case is the one exception to "never put a link in the email" besides case A.)

Q. QUEUED: queue_resumes or batch_result returned ok true with status "queued".
Hi,

Thank you for forwarding the resumes. We have received <queued> resumes and are processing them now.
You will get one summary email when all of them are done, with a link to fill in any missing details.

Regards,
Recruitment Team

<queued> is the number "queued" from the result. No names, scores or links. If the result has
"skipped", add its text as one line after the first paragraph. If already_queued is true, the first
paragraph is instead: These resumes were already received; the summary email will follow.
```

3. Set the Chat Model's **Max output tokens** to 8192. With 2048, a reply about several resumes read one by one (the fallback
   above) is cut off in mid-sentence: Gemini's thinking counts toward that limit. Set the AI Agent node's **Max iterations** to 25:
   with the default 10, an email with 7 resumes ran out of steps after two of them (the agent had fetched all 7 files, processed 2 and
   stopped, and the other 5 were never read). The agent also has to fetch every attachment (get_attachment) before it can pass the
   links on, so STEP 1 should say to call get_attachment for all of them in the same step.
4. `PERFOX_AGENT_ID` must be the agent whose Email trigger received the email, with a key that has `conversations:write` and
   `PERFOX_BASE_URL` set. Without them `queue_resumes` refuses (reason `unavailable`) and the agent reads the files one by one,
   so nobody is promised a summary that never comes.

The web chat page takes several files too (the `+` button or drag and drop): it sends them to `POST /api/bulk` itself, without the agent, and shows each result on the page (no summary email, since a web upload has no sender address). `GET /api/bulk/<batch_id>` (behind `APP_PASSWORD`) shows where a batch stands. The batch is kept in MongoDB, so a restart doesn't
lose it: the worker carries on and the summary still goes out.

### Long resumes: the agent may be told "still working"

Perfox stops waiting for a tool call after **30 s**, whatever the integration's Timeout says (the Perfox run log shows
`MCPTimeoutError ... timed out after 30000ms` even with 240000 set). A long resume takes more than that (Perfox reading it 20 to
40 s, Questlight a few more), so `process_resume` and `process_job_description` answer before the limit: after 24 s
(`PROCESS_SOFT_DEADLINE_S`) with `status: "still_working"`, while the work carries on in the server. The agent's next call for the
same file joins it and gets the finished result; the prompts allow up to 4 calls for that. A file is the same file whatever
signature its link carries, and a finished file is recognised by its content, so a later "did you do it?" says where it
stands instead of running again.

`create_job` works the same way, because Questlight's create call alone can take two minutes: a second `create_job` for the same
`jd_id` while the first is still running joins it, so a retry never makes a second job. (After changing a tool's description,
click Rediscover on the integration so the agent sees it.)

## 5. Try it

1. In the page, type `/tools` to see what the assistant can do (answered by the page, not the agent).
2. Ask "how many roles are open?" (read-only, checks the whole chain).
3. Attach a synthetic test resume (PDF or DOCX). This creates a profile in the Questlight
   dev tenant (or reports a duplicate if that email is already there).
4. Attach a sample JD (PDF, DOCX, TXT, or DOC), or paste one. This creates a job in the
   Questlight dev tenant (it may also be synced to Spotlight, Questlight's referral platform) and screens real dev candidates
   onto it when they are a strong match. Give test jobs an obvious title (e.g. start it with TEST) so they are easy to close.
5. `/log` and `/trace` show the run with the channel "perfox agent".

## Keeping it working

- **Questlight token:** it lasts 10 days. When profiles stop being created ("Questlight rejected the token"), paste a new one
  into `QUESTLIGHT_TOKEN` and restart (the variable only takes effect on a new deployment or restart).
- **A changed tool description:** click Rediscover on the integration.
- **A new tunnel URL:** update the integration's URL (not needed on a deployed host).
