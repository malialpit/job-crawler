"""sponsorjobs dashboard: `sponsorjobs dashboard` (or `uv run streamlit run dashboard/app.py`).

Nothing here submits an application. Prefill opens a browser and stops before Submit.
"""

from __future__ import annotations

import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pandas as pd
import streamlit as st
from sqlmodel import select

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sponsorjobs.config import load_settings  # noqa: E402
from sponsorjobs.db import Company, Job, Lead, init_db, loads, session_scope, to_utc, utcnow  # noqa: E402
from sponsorjobs.pipeline import load_stats, rescore_company  # noqa: E402
from sponsorjobs.scoring import DECISION_LABELS, LABELS  # noqa: E402
from sponsorjobs import tracker  # noqa: E402

st.set_page_config(page_title="sponsorjobs", page_icon="🧭", layout="wide")
settings = load_settings()
init_db(settings)

STATUSES = ["new", "drafted", "prefilled", "applied", "skipped"]
DECISIONS = list(DECISION_LABELS)


def load_leads(include_closed: bool) -> pd.DataFrame:
    with session_scope(settings) as session:
        rows = session.exec(select(Lead, Job, Company)
                            .where(Lead.job_id == Job.id, Job.company_id == Company.id)).all()
        records = []
        today = utcnow().date()
        for lead, job, company in rows:
            if not include_closed and not job.is_active:
                continue
            reasons = lead.reason_list()
            pending = sum(1 for r in reasons if r.get("pending"))
            posted = to_utc(job.posted_at)
            records.append({
                "id": lead.id, "score": lead.score, "if confirmed": lead.score + pending,
                "decision": DECISION_LABELS[lead.decision], "region": job.region,
                "company": job.company_name, "title": job.title, "location": job.location,
                "posted": posted.date() if posted else None,
                "age (days)": (today - posted.date()).days if posted else None,
                "new today": to_utc(lead.created_at).date() == today,
                "source": job.source, "status": lead.status, "rank": lead.rank,
                "url": job.url, "open": job.is_active,
                "_decision": lead.decision, "_company_id": company.id,
            })
    frame = pd.DataFrame(records)
    if not frame.empty:
        frame = frame.sort_values(["rank", "posted"], ascending=[False, False])
    return frame


# ------------------------------------------------------------------ sidebar ---

st.sidebar.title("sponsorjobs")
st.sidebar.caption("Finds, checks and prepares. You click Submit yourself.")
include_closed = st.sidebar.toggle("Include closed postings", value=False)
data = load_leads(include_closed)

regions = st.sidebar.multiselect("Region", sorted(settings.regions), default=sorted(settings.regions))
min_score = st.sidebar.slider("Minimum score", 0, 7, 0)
decisions = st.sidebar.multiselect("Decision", DECISIONS, default=DECISIONS,
                                   format_func=lambda d: DECISION_LABELS[d])
statuses = st.sidebar.multiselect("Status", STATUSES, default=["new", "drafted", "prefilled"])
only_today = st.sidebar.toggle("Only leads first seen today", value=False)
max_age = st.sidebar.slider("Posted within (days)", 1, 365, 365)
search = st.sidebar.text_input("Search company or title")

stats = load_stats(settings)
if stats:
    st.sidebar.divider()
    st.sidebar.caption(f"Last run {stats.get('finished_at', '')[:16].replace('T', ' ')} UTC")
    st.sidebar.caption(f"{sum(stats.get('raw_by_source', {}).values()):,} postings read, "
                       f"{sum(stats.get('relevant_by_source', {}).values())} relevant")

# --------------------------------------------------------------------- body ---

st.title("Today's leads")
if data.empty:
    st.info("No leads yet. Run `sponsorjobs init`, then `sponsorjobs run`.")
    st.stop()

view = data[data["region"].isin(regions) & (data["score"] >= min_score)
            & data["_decision"].isin(decisions) & data["status"].isin(statuses)]
view = view[view["age (days)"].isna() | (view["age (days)"] <= max_age)]
if only_today:
    view = view[view["new today"]]
if search:
    needle = search.lower()
    view = view[view["company"].str.lower().str.contains(needle, regex=False)
                | view["title"].str.lower().str.contains(needle, regex=False)]

due = tracker.followups(settings)
c1, c2, c3, c4, c5 = st.columns(5)
c1.metric("Leads shown", len(view))
c2.metric("Apply (7/7)", int((view["_decision"] == "apply").sum()))
c3.metric("Apply with referral", int((view["_decision"] == "apply_with_referral").sum()))
c4.metric("Reach 5+ once confirmed", int(((view["score"] < 5) & (view["if confirmed"] >= 5)).sum()))
c5.metric("Follow-ups due", len(due))

columns = ["id", "score", "if confirmed", "decision", "region", "company", "title", "location",
           "posted", "status", "source"]
selection = st.dataframe(
    view[columns], hide_index=True, use_container_width=True, on_select="rerun",
    selection_mode="single-row", key="leads",
    column_config={"score": st.column_config.ProgressColumn("score", min_value=0, max_value=7,
                                                            format="%d/7"),
                   "if confirmed": st.column_config.NumberColumn(
                       help="Score once you confirm the manual checks")})

rows = selection.selection.rows if selection and selection.selection else []
if not rows:
    st.caption("Select a row to see the reasons and act on the lead.")
else:
    picked = view.iloc[rows[0]]
    lead_id = int(picked["id"])
    with session_scope(settings) as session:
        lead = session.get(Lead, lead_id)
        job = session.get(Job, lead.job_id)
        company = session.get(Company, job.company_id)
        session.expunge_all()

    st.divider()
    st.subheader(f"#{lead.id} {job.title}")
    st.caption(f"{company.name} · {job.location} · {job.region} · source: {job.source} · "
               f"status: {lead.status}{'' if job.is_active else ' · posting closed'}")
    left, right = st.columns([3, 2])

    with left:
        st.markdown(f"**{lead.score}/7 · {DECISION_LABELS[lead.decision]}**")
        for reason in lead.reason_list():
            mark = "✅" if reason["points"] else ("🟡" if reason.get("pending") else "❌")
            manual = " *(manual)*" if reason["mode"] == "manual" else ""
            st.markdown(f"{mark} **{LABELS.get(reason['name'], reason['name'])}**{manual}: "
                        f"{reason['detail']}")

        st.markdown("**Your checks** (apply to every lead of this company)")
        footprint = st.checkbox(
            f"I looked at {company.name} on LinkedIn and the headcount is real",
            value=company.footprint_confirmed, key=f"fp-{company.id}")
        options = {"Not checked": None, "Confirmed sponsor": True, "Not a sponsor": False}
        current = next(k for k, v in options.items() if v == company.sponsor_confirmed)
        sponsor = st.radio("Sponsor status (needed for DE and AE; overrides the register)",
                           list(options), index=list(options).index(current), horizontal=True,
                           key=f"sp-{company.id}")
        if footprint != company.footprint_confirmed or options[sponsor] != company.sponsor_confirmed:
            with session_scope(settings) as session:
                row = session.get(Company, company.id)
                row.footprint_confirmed = footprint
                row.sponsor_confirmed = options[sponsor]
                session.add(row)
            rescore_company(settings, company.id)
            st.toast(f"Re-scored every lead of {company.name}")
            st.rerun()

    with right:
        st.link_button("Open posting", job.url, use_container_width=True)
        if st.button("Draft cover letter and notes", use_container_width=True):
            from sponsorjobs.drafting import DraftError, draft_lead
            try:
                with st.spinner(f"Drafting with {settings.drafting.model} ..."):
                    result = draft_lead(lead_id, settings)
                st.success(f"Drafted into {result.folder}")
                if result.pdf is None:
                    st.warning(result.compile_note)
                for note in result.notes:
                    st.caption(note)
            except DraftError as exc:
                st.error(f"Draft failed: {exc}")
            except Exception as exc:  # noqa: BLE001 - API or credential errors, shown plainly
                st.error(f"Draft failed: {type(exc).__name__}: {exc}")

        if st.button("Prefill application (opens Chromium)", use_container_width=True):
            log_dir = settings.leads_dir / str(lead_id)
            log_dir.mkdir(parents=True, exist_ok=True)
            log = (log_dir / "prefill.log").open("w")
            subprocess.Popen([sys.executable, "-m", "sponsorjobs.cli", "prefill", str(lead_id)],
                             cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log,
                             stderr=subprocess.STDOUT, start_new_session=True)
            st.info("Chromium is opening with the form filled. Review it there and click "
                    f"Submit yourself. Log: {log_dir / 'prefill.log'}")

        note = st.text_input("Note for the log", key=f"note-{lead_id}")
        if st.button("Mark applied", type="primary", use_container_width=True):
            logged = tracker.mark_applied(settings, lead_id, note)
            st.success(f"Logged. Follow up on {logged.application.followup_due:%d %b %Y}.")
            if logged.sync:
                (st.caption if logged.sync.status in ("written", "nothing") else st.warning)(
                    logged.sync.message)
        if st.button("Skip", use_container_width=True):
            tracker.mark_skipped(settings, lead_id)
            st.rerun()

    draft = loads(lead.draft_json, {}) if lead.draft_json else {}
    if draft:
        with st.expander("Draft", expanded=True):
            st.markdown(f"**Hook:** I am applying for the {draft.get('role')} position at "
                        f"{draft.get('company')} because {draft.get('hook')}.")
            st.markdown("**Referral note** (send it yourself)")
            st.code(draft.get("referral_note", ""), language=None, wrap_lines=True)
            st.markdown("**Follow-up note** (day 7)")
            st.code(draft.get("followup_note", ""), language=None, wrap_lines=True)
            if lead.cover_letter_pdf and Path(lead.cover_letter_pdf).exists():
                st.download_button("Cover letter PDF", Path(lead.cover_letter_pdf).read_bytes(),
                                   file_name=f"cover_letter_{company.name}.pdf",
                                   mime="application/pdf")

if due:
    st.divider()
    st.subheader("Follow-ups due")
    for item in due:
        late = (utcnow().date() - item.application.followup_due).days
        st.markdown(f"**#{item.lead.id} {item.job.company_name}**: {item.job.title}, applied "
                    f"{to_utc(item.application.applied_at):%d %b}, due "
                    f"{item.application.followup_due:%d %b}"
                    f"{f' ({late} days late)' if late > 0 else ''}")
        cols = st.columns([1, 4])
        if cols[0].button("Done", key=f"fu-{item.lead.id}"):
            tracker.mark_followup_done(settings, item.lead.id)
            st.rerun()
        if item.lead.draft_dir and (Path(item.lead.draft_dir) / "followup_note.txt").exists():
            cols[1].code((Path(item.lead.draft_dir) / "followup_note.txt").read_text(),
                         language=None, wrap_lines=True)

st.caption(f"Database: {settings.db_path} · updated {utcnow() + timedelta(0):%H:%M} UTC")
