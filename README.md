# JobAppBot

Find new-grad software jobs, review sponsorship and suitability, and prepare applications with Claude Code or ChatGPT / Codex. You review the completed form and submit it yourself.

## Quick start

From the project directory, with Python 3.9+ installed:

```bash
pip install -r requirements.txt
mkdir -p ~/bin
ln -s "$PWD/bin/jobfilter" ~/bin/jobfilter  # ensure ~/bin is on your PATH

cp setup/search.template.json setup/search.json
cp setup/profile.template.json setup/profile.json
mkdir -p setup/resume
cp ~/Downloads/Resume.pdf setup/resume/Resume_SDE.pdf
# optional: an MLE resume for ML / AI job titles (see setup/README.md)
# cp ~/Downloads/Resume_MLE.pdf setup/resume/Resume_MLE.pdf
# optional: Word cover letter templates with [placeholders] (see setup/README.md)
# mkdir -p setup/cover_letter && cp ~/Downloads/Cover_Letter_Template_SDE.docx setup/cover_letter/

jobfilter start       # hourly scanning and screening
jobfilter ui open     # http://127.0.0.1:8765
```

Configure your profile and sign in to the provider you want to use:

- **Claude Code:** install Claude in Chrome and run `claude --chrome` once. See [application setup](docs/APPLY_AUTOMATION.md).
- **ChatGPT / Codex:** follow the [browser bridge setup](docs/CODEX_INTEGRATION.md).

Claude applications load a short [core workflow](jobFilter/guidance/SKILL.md), with platform guides and historical lessons read only when needed. Complete applicant history stays in the prompt. See the [context optimization notes](docs/CLAUDE_COST_REVIEW.md#implemented-2026-10-06).

## Frontend workflow

The header has two fixed rows: filters and search on top, actions below them on the left — **Scan now**, **Pre-screen (free)** and **Screen now**.

Click **Scan now** in the top bar whenever you want fresh jobs. It uses your saved sources, filters, and screening settings, shows progress, and refreshes the list when finished. The hourly schedule continues as usual; overlapping scans are skipped.

1. **Find jobs.** Browse hiring.cafe, Simplify, startup.jobs, ApplyGuy, SpeedyApply and employer boards by source or date found. The Greenhouse and Ashby sources read a vendored registry of public boards (`setup/boards/`, 6,093 US Greenhouse and 3,836 Ashby; see its ATTRIBUTION.md) on top of the companies pinned in `setup/search.json`. Greenhouse is swept whole each scan (~13 minutes at 8 requests a second); Ashby, whose responses carry the posting bodies, is rotated `registry_per_scan` boards at a time. A board that fails three scans in a row is dropped from the rotation. Postings rejected on their title alone are no longer stored — at this scale they are the bulk of the volume and nobody audits them. Search by title, company, or location. Jobs rejected by your search rules stay hidden. Employer job IDs and URL variants identify exact duplicates, including repeats within one source. Existing copies show **seen before / also listed**; title-and-location matches show **Possible repeat** because they may be separate requisitions. Matching source listings appear in one expandable group; different employer requisitions stay separate. Expand the group to access each listing’s status and tags. Warnings include prior application status, and preparing another application asks for confirmation. Use the **clock icon** to mark a job **Pending** while waiting for a referral or saving it for later; the **Pending** view keeps these jobs across all dates. Starting an application or marking it submitted clears Pending.
2. **Review suitability.** Each job shows **Suitable**, **Not suitable**, or **Needs review**. Every scan ends with this same pre-screen, on the postings nobody has read yet, so the list is already read and filtered before you open it; the button re-runs it on demand and `prescreen` in `setup/search.json` caps and disables it. It reads the posting of every job that passed your search rules and has no screening yet, and rejects only the ones whose own text states a bar — US citizenship, a security clearance, ITAR / export control, or an outright refusal to sponsor. No model is called and nothing is charged; the matched sentence is stored as the evidence. Postings are read from the ATS's own JSON where there is one (Workday, Greenhouse, Lever, SmartRecruiters, Ashby, Workable, BambooHR, hiring.cafe, YC), else from the schema.org JobPosting markup on the page, else from the page's own visible text — which is why a board too small for an adapter still gets read, and why a posting whose page is built entirely in the browser (UltiPro, Oracle Recruiting, Dover) does not. A page that is too short, or that reads like a careers search page rather than one job, is treated as unread instead of being stored as that job's description. A posting it cannot read, or one that states nothing, is left untouched for screening, because an employer with no H-1B history reads as unlikely only after a web search. **Screen now** is the paid step and works on the unscreened jobs in the current list, so the bill matches what you are looking at; it asks before spending. Click the **left-side screening icon** to screen or re-screen a single job without expanding it; a spinner stays visible until the new result arrives. Manual tag edits remain in place. Only clear blockers trigger automatic rejection; uncertain sponsorship stays **Needs review**. Turn on **hide not suitable** to narrow the list.
3. **Prepare an application.** Expand a job, choose its provider, model, and GPT thinking level, then click **Prepare application**. Your last-used choices are remembered. **Resume** defaults to the version that matches the job title (MLE for ML / AI roles, SDE otherwise); change it for that job if the title misleads. If you keep cover letter templates in `setup/cover_letter/` and the form has a cover letter field (required or optional), the run pauses there briefly while a one-page letter tailored to the posting is written, then uploads it. Forms without the field skip this. Open the letter from the application to check it before you submit. Screening has its own provider setting under **AI settings**.
4. **Track progress.** Working applications appear first and expand automatically, followed by queued jobs. The bottom-right activity box shows the active count; click it for details or to jump to an application. **Stop** ends a queued or running attempt (a usage limit, a stuck run, or a change of mind); it is kept as failed so you can **Run again**. **Delete** stops it if needed and removes the application with its questions, log, screenshots, and cover letter; the job stays in Jobs.
5. **Finish and record.** Answer questions in Applications, complete any login or CAPTCHA handoff, then review and submit on the employer’s site. Mark the job submitted in JobAppBot—even if you applied entirely outside the tool.

### Quick actions on collapsed rows

Available in both **Jobs** and **Applications**, with descriptions on hover or keyboard focus:

| Icon | Action |
| --- | --- |
| Clock | Toggle **Pending** for a referral or later application. Amber while saved. |
| ✓ | Mark submitted. The icon turns green once recorded. |
| ⊖ | Mark unavailable: the posting is closed or you already applied. Stops a running attempt first. The icon turns amber for **unavailable** or **already applied**, including when the agent reports it; click again to clear. |
| ⊘ | Mark not suitable, or clear the mark to **Needs review**. |
| Tag | Edit suitability, new-grad fit, sponsorship, citizenship/clearance requirements, and custom tags. |

Manual conclusions and tag edits survive rescans. The tag editor shows the automatic reasoning and lets you reset to automatic mode. See [suitability rules and overrides](docs/JOB_REVIEW.md).

In **Applications**, **Active** is expanded by default, followed by collapsible **Failed**, **Submitted**, **Already applied**, **Unavailable**, and **Skipped** categories with counts. Completed entries collapse automatically; a new failure opens its error details. Working, queued, and pending applications (answers, login, CAPTCHA, or final review) stay in Active and the activity box. **Unfinished only** hides completed categories but keeps Failed. Sorting applies within categories, with newest submission first by default. Submission time is recorded when you mark the job submitted.

**Review top 10 with AI** sends the ten highest-scoring jobs in the current list that have not been screened to your provider, after a confirmation that names them with their scores and prices the batch from your own measured average. Click it again for the next ten: the ten just screened are no longer unscreened. It is disabled while a pre-screen is running, so no money is spent on a posting that is about to be rejected for free.

**Top picks** ranks everything still open by two local scores, computed free and offline, and deliberately kept apart:

- **Eligible / 100** — can you get it? Sponsorship evidence (screening verdict, else the employer's cached H-1B history, else what the source says), level (title signals and any stated experience minimum, including one stated only in the body), and requirements only the posting states, such as a doctorate or an internship that requires going back to school. A posting that *states* a bar is not ranked low, it is gone: the rules drop it and the free pre-screen marks it Not suitable. So a middling score here means "nobody has checked yet" — which is exactly what the AI review resolves.
- **Match / 100** — is it the right job for you? Whether it is really a software/ML/data role (a bare "engineer" in a title also matches mechanical and field engineering), plus how much of your resume's vocabulary the posting uses. Scored once per resume version, best one wins, so the number also answers **which resume to send** — shown as an SDE or MLE chip. Where the posting has not been read, that falls back to the old title rule and says so.

- **Location bonus** — the blend (not either score) adds 12 points for the Seattle area and California, so between two similar jobs the one there ranks first. Change the places or points under `ranking.location_bonus` in `setup/search.json`.

Match also counts which of the posting's named technologies (Python, React, Kubernetes…) are on the resume and names the missing ones, and ranks embedded, firmware, QA and mobile titles below backend, full-stack and AI/ML ones.

Sort by either score or by the blend. Hover a number, or expand the job, for the points and the sentence behind each part. Jobs already ruled out or applied to are capped so they cannot sit at the top. Both scores read the posting body when one has been stored — **Pre-screen (free)** and screening both keep what they fetch — so pre-screening a batch also sharpens its ranking.

**Profile** holds your details, resume status, and answer bank. **Answer once** saves an answer for that application; **Answer & save to bank** also makes it reusable.

Before marking an application ready, both agents must verify complete saved descriptions and bullet counts, using full textareas or untruncated saved cards. Site-required semicolon/comma or typographic-quote changes are allowed only after comparison with the canonical role text; missing bullets or changed facts still fail. **Run again** after a verification failure continues the existing Claude session and draft. Reaching Review alone is insufficient.

If Claude reaches its per-attempt turn limit, the summary shows the reason. **Run again** continues the same session and existing application tab with the same turn cap; it does not automatically start another paid attempt.


## Useful commands

| Command | Purpose |
| --- | --- |
| `jobfilter ui open` | Open the frontend |
| `jobfilter status` | Check scheduler and scan status |
| `jobfilter run` | Scan now |
| `jobfilter excel` | Open today's workbook |
| `jobfilter stop` / `start` | Pause / resume scheduled scans |
| `jobfilter log` | Read scan logs |

Search sources, filters, and screening limits are configured in `setup/search.json`. Personal setup files are ignored by Git; templates are provided. Jobs, reviews, and application history are stored in `data/jobs.db`, with exports in `data/excel/` and application logs in `data/apply/`.

More: [technical reference](jobFilter/README.md) · [search options](docs/SEARCH_OPTIONS.md) · [Codex integration](docs/CODEX_INTEGRATION.md).
