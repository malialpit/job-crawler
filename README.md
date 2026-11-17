# sponsorjobs

A local tool that finds visa-sponsored data and AI engineering jobs in the Netherlands,
Germany and the UAE. For each job it:

1. checks the employer against the public sponsor registers (IND for the Netherlands,
   the UK register as a second signal),
2. scores the lead out of 7 for genuineness and says apply, apply with referral, or skip,
3. drafts the four tailored lines of your cover letter, a referral note and a follow-up
   note with Claude, and compiles the PDF,
4. opens the application form in Chromium and fills it in, then **stops before Submit**.

You click Submit yourself. Everything runs on your Mac. There is no server and no Docker.

## What this tool will never do

- **Never submit an application.** Prefill does not click buttons at all. It refuses any
  control whose text means submit, apply, send or confirm (in English, Dutch and German).
  It never presses Enter, because Enter in a text field can submit a form. While it fills
  a page it also blocks any form-submission navigation, as a second safety net.
- **Never log in on your behalf.** It never types a password. When a site (Workday, for
  example) needs an account, you sign in yourself in the browser window. The browser
  profile in `data/browser` remembers your sessions.
- **Never scrape LinkedIn, Indeed or Glassdoor.** Those hosts are blocked in the HTTP
  client itself (including redirects to them), so no source can reach them even by
  accident. The "company footprint" check asks *you* to look at LinkedIn; the tool never
  visits it.
- **Never tick consent boxes.** Privacy, GDPR and "I confirm" checkboxes are listed for
  you to tick if you agree.
- **Never overwrite something already in a form field**, and never send your CV or data
  anywhere except the application form you opened.
- **Never invent facts in a draft.** Every number in a draft must appear in your CV,
  your context file or the job text; a draft that invents one is refused, not saved.

## Setup (MacBook Air M1)

```bash
brew install uv tectonic          # tectonic compiles the cover letter; pdflatex also works
cd job-crawler
make install                      # uv sync + Playwright's Chromium
cp profile.example.yaml profile.yaml   # then fill it in (already done on this Mac)
cp .env.example .env                   # put ANTHROPIC_API_KEY in it, or run `ant auth login`
uv run sponsorjobs init           # database, sponsor registers, ATS discovery (about 5 minutes)
```

Files you own and that stay out of git (`.gitignore`):

| File | What it is |
|---|---|
| `profile.yaml` | Name, contact details, CV paths per region, answers to common form questions. Any value starting with `PLACEHOLDER` is never typed into a form. |
| `templates/cover_nl.tex`, `cover_de.tex`, `cover_ae.tex` | Your cover letter per region. `cover_nl.tex` is your `cover.tex`. The DE and AE versions only change the country lines: **read them once**. |
| `CONTEXT_abroad_job_search.md` | Ground truth for drafting. Drop it in the repo root and drafting uses it automatically. Until then, drafting uses your final CV (`resume_eu.tex` for NL and DE, `resume_uae.tex` for the UAE). |
| `Visa_Sponsor_Application_Guide.xlsx` | Your guide. Put it in the repo root (or set `tracker.workbook` in `config.yaml` to its path). |
| `data/` | SQLite database, register downloads, drafts and PDFs, browser profile, backups. |

`config.yaml` holds the targets: regions and weights, titles, keywords, exclusions,
salary floors, seed companies, sources and the schedule. It is safe to edit.

## Daily routine

1. **08:00 IST, automatically:** `sponsorjobs run` fetches every source and scores new
   jobs. Either add it to cron (`crontab -e`, the Mac must be awake):

   ```
   0 8 * * * cd /Users/alpitmali/Samniti/Github/job-crawler && /opt/homebrew/bin/uv run sponsorjobs run >> data/run.log 2>&1
   ```

   or keep `make daemon` (`sponsorjobs run --daemon`) running in a terminal tab; it uses
   APScheduler and the time under `schedule:` in `config.yaml`.
2. **Open the dashboard:** `sponsorjobs dashboard`, then http://localhost:8501. Leads are
   sorted by score, then by region weight (NL first).
3. **Do your two manual checks** on promising leads: look at the company's LinkedIn
   headcount and tick "footprint" in the dashboard; for DE and UAE jobs, confirm the
   sponsor status. Both apply to every lead of that company and re-score them at once.
   The "if confirmed" column shows what a lead will score once you do.
4. **Draft** (7/7 or 5-6/7 leads): `sponsorjobs draft <id>` or the Draft button. Read the
   hook; it is the only sentence of your letter that Claude writes.
5. **Ask for a referral** for 5-6/7 leads using the referral note (you send it yourself).
6. **Prefill:** `sponsorjobs prefill <id>` or the Prefill button. Check every field, fix the
   yellow ones, attach anything listed under "Needs your input", then click Submit.
7. **Log it:** `sponsorjobs applied <id> --note "..."` or Mark applied. This writes the
   Application Log sheet and sets the follow-up for day 7.
8. **Follow up:** `sponsorjobs followups` lists what is due with the drafted note;
   `sponsorjobs followups --done <id>` once you sent it.

## Commands

```
sponsorjobs init [--refresh] [--rediscover]   database, registers (weekly cache), ATS tokens
sponsorjobs fetch [-s SOURCE ...]             run sources, upsert jobs, dedupe
sponsorjobs score [--all]                     score unscored jobs into leads
sponsorjobs run [--daemon]                    init check + fetch + score (daily job)
sponsorjobs leads [-m MIN_SCORE]              list leads with their ids
sponsorjobs show <lead_id>                    every check with its reason
sponsorjobs draft <lead_id>                   cover letter PDF, referral and follow-up notes
sponsorjobs prefill <lead_id>                 fill the form in Chromium, stop before Submit
sponsorjobs applied <lead_id> --note "..."    log it, follow-up date +7 days
sponsorjobs followups [--all] [--done ID]     due follow-ups
sponsorjobs dashboard [--port 8501]           Streamlit dashboard
```

## How a lead is scored (1 point each)

| # | Check | How |
|---|---|---|
| 1 | Registered sponsor | NL: the company (or an alias in `config.yaml`) matches the IND register at 90+; a UK-register-only match also counts but is flagged. DE and UAE have no public register: you confirm it. |
| 2 | On the careers page | The posting came from the company's own ATS or careers site, not only an aggregator. |
| 3 | Fresh | Posted within 30 days and not a repost of the same title seen in the last 60 days. |
| 4 | Salary OK | Stated and at or above the floor (NL EUR 4,357 a month, DE EUR 45,934 a year, UAE none). An NL posting without a salary gets 0. Dutch annual figures are divided by 12.96 because the IND threshold excludes the 8% holiday allowance. |
| 5 | Named contact | A recruiter or hiring manager is named, or a person's email is given. |
| 6 | Company footprint | Manual: you checked LinkedIn. 0 until you confirm. |
| 7 | No fee | 1 unless the posting asks you for a fee, deposit or processing charge. |

7 = apply, 5-6 = apply with referral, 4 or less = skip. Every reason is stored with the
lead (`sponsorjobs show <id>`).

The name matcher is deliberately strict. "Booking.com" matches "Booking.com B.V." and
"ING" matches "ING Groep N.V.", but "IMC" does not match the unrelated "IMC Systems Ltd"
on the UK register. When a company's legal name shares no words with its brand (Miro is
"RealtimeBoard" on the IND register), add it under `aliases` in `config.yaml`.

## Sources

| Source | Type | What it reads |
|---|---|---|
| greenhouse | company ATS | `boards-api.greenhouse.io/v1/boards/{token}/jobs` |
| lever | company ATS | `api.lever.co/v0/postings/{company}` (and the EU instance) |
| workable | company ATS | `apply.workable.com/api/v1/widget/accounts/{token}` |
| smartrecruiters | company ATS | Public Posting API. **Off by default**, see Compliance. |
| careers_sitemap | company site | `sitemap.xml` plus JSON-LD `JobPosting`, for seed companies without a public ATS API (Workday, iCIMS, Ashby, custom sites). Opens only pages whose URL looks like a target role in a target place. |
| relocate_me | aggregator | relocate.me listings and their JSON-LD |
| eures | aggregator | The European Commission's EURES public search (NL and DE; EURES does not cover the UAE) |

`sponsorjobs init` finds each seed company's board token by reading its careers site
(landing page, listing pages and job pages, where the embedded application form shows
the token) and by probing the public APIs with slugs made from the name. A probed board
only counts when it identifies as the company; short brand names also need the board
to link back to the company's careers domain or share job ids with it.

## Compliance

- **robots.txt is obeyed on every request**, HTML or API, through one HTTP client
  (`sponsorjobs/http.py`), including `Crawl-delay`. A host whose robots.txt cannot be read
  (server error) is treated as closed.
- **One request per second per host**, slower when robots.txt asks for it.
- **User-Agent:** `sponsorjobs/0.1.0 (personal job search tool; contact: <your email>)`,
  with the email from `profile.yaml`.
- **No LinkedIn, Indeed or Glassdoor**, as above.
- **SmartRecruiters** is off: `api.smartrecruiters.com/robots.txt` disallows all agents.
  The API is documented for public careers pages, and your rule covers robots.txt for
  HTML sources, so you may switch it on in `config.yaml`; it then reads only the
  documented JSON endpoints at the same rate. None of the seed companies uses it today.
- Sponsor registers are downloaded at most once a week.

## Things to know

- **Attaching a CV uploads it straight away.** Greenhouse (and some other ATSes) send an
  attached file to their storage the moment it is selected, before Submit, exactly as if
  you attached it by hand. The application itself is only sent when you click Submit.
- **The Excel guide is edited with openpyxl.** That keeps cells, formulas and formatting,
  but may drop charts, images or pivot tables. A timestamped backup is written to
  `data/backups/` before every save, and the workbook is not touched while it is open
  in Excel.
- **Drafting** uses `claude-opus-5-5` at effort `high`, with server-side refusal fallback
  on (a request declined by a safety classifier is retried on another model) and the
  CV prompt cached. A draft costs a few cents.
- **A fresh database** (deleting `data/sponsorjobs.db`) should be paired with deleting
  `data/cache/`, which remembers careers pages already read.
- Tests: `make test` (about 470 tests; the browser tests need `make install`).
