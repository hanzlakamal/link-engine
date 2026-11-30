"""Platform sections ("modules"). Each one has ONE goal, its own tabs and a progress screen that answers in 10 seconds:
what did it do, is it working, what does it need from me.

Per project (settings["platform"]): which sections are on, and one focus section.
Shared setup (Settings, Accounts, Competitors) belongs to the project, not a section.
"""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings, project_cfg
from app.models import Contact, ContentItem, EarnedLink, Opportunity, PlatformAccount, Project, utcnow

# Opportunity kinds that are relationship work (PR section). Everything else is self-published (Links section).
PR_KINDS = ("pr_target", "pr_request", "pr_journalist", "pr_news", "link_gap", "outreach_list", "gift_guide", "blogger_review", "vendor_case_study",
            "charity", "roundup", "podcast")
EMAIL_CHANNELS = ("email", "outreach_email")

MODULES: dict[str, dict] = {
    "links": {"label": "Links", "goal": "Self-published links: directories, profiles, platform articles",
              "tabs": [("opportunities", "Opportunities"), ("launch", "Self-publish"), ("queue", "Publishing"),
                       ("links", "Links earned"), ("indexer", "Indexer")]},
    "pr": {"label": "PR", "goal": "Editorial links and press: journalists, link gap, gift guides",
           "tabs": [("pr", "Stories"), ("pr/journalists", "Journalists"), ("pr/news", "News watch"), ("opportunities", "Targets"),
                    ("outreach", "Outreach")]},
    "traffic": {"label": "Traffic", "goal": "Visitors from communities: Reddit, Quora, Pinterest",
                "tabs": [("social", "Community"), ("queue?show=pins", "Pinterest")]},
    "content": {"label": "Content", "goal": "Weekly articles on the site that rank (drafts only, a human publishes)",
                "tabs": [("content", "This week"), ("content/drafts", "Drafts"), ("content/knowledge", "Knowledge")]},
    "outbound": {"label": "Outbound", "goal": "Installs and sales from proof-based cold email", "tabs": [],
                 "soon": "Runs on App Promoter. Connect it in Global settings (Outbound URL + platform token).",
                 "link": "https://promoter.buzzscouts.com"},
}
SETUP_TABS = [("settings", "Settings"), ("accounts", "Accounts"), ("competitors", "Competitors")]
# Parked: still reachable by URL, hidden from navigation until they earn a place again.
PARKED_TABS = [("tasks", "Playbook tasks")]
DEFAULT_ON = ["links", "pr", "traffic"]


def platform_cfg(project: Project) -> dict:
    raw = (project.settings or {}).get("platform") or {}
    on = [m for m in raw.get("modules", DEFAULT_ON) if m in MODULES] or ["links"]
    focus = raw.get("focus") if raw.get("focus") in on else on[0]
    return {"modules": on, "focus": focus, "show_parked": bool(raw.get("show_parked"))}


def indexer_on(project: Project) -> bool:
    return bool(project_cfg(project).get("indexer", {}).get("providers"))


def nav(project: Project, tab: str, module_param: str = "") -> dict:
    """Navigation for the project header: sections (with sub-tabs), setup, parked."""
    pc = platform_cfg(project)
    active = module_param if module_param in MODULES else next(
        (k for k in pc["modules"] if any(t == tab for t, _ in MODULES[k]["tabs"])), "")
    if tab == "opportunities" and not module_param:
        active = "links"
    sections = []
    for k in pc["modules"]:
        m = MODULES[k]
        tabs = [(t, l) for t, l in m["tabs"] if t != "indexer" or indexer_on(project) or tab == "indexer"]
        first = tabs[0][0] if tabs else ""
        sections.append({"key": k, "label": m["label"], "tabs": tabs, "first": first, "soon": m.get("soon"),
                         "focus": k == pc["focus"], "on": k == active})
    return {"sections": sections, "active": active, "setup": SETUP_TABS,
            "parked": PARKED_TABS if pc["show_parked"] else []}


def tab_url(pid: int, tab: str, module: str = "") -> str:
    base = f"/p/{pid}" + ("" if tab == "overview" else f"/{tab}")
    return base + (f"?module={module}" if tab == "opportunities" and module else "")


# ------------------------------------------------------------------ progress screens
def _n(db: Session, q) -> int:
    return db.scalar(q) or 0


def progress(db: Session, project: Project, key: str) -> dict:
    """{health, headline: (label, value), stats: [(label, value)], needs: [text], note}"""
    return {"links": _links, "pr": _pr, "traffic": _traffic, "outbound": _outbound, "content": _content}.get(key, _soon)(db, project, key)


def _health(needs: list[tuple[str, str]]) -> tuple[str, list[str]]:
    levels = [lv for lv, _ in needs]
    return ("red" if "red" in levels else "amber" if levels else "green"), [t for _, t in needs]


def _links(db: Session, p: Project, _key: str) -> dict:
    week = utcnow() - timedelta(days=7)
    live = _n(db, select(func.count()).select_from(EarnedLink).where(EarnedLink.project_id == p.id, EarnedLink.status == "live"))
    lost = _n(db, select(func.count()).select_from(EarnedLink).where(EarnedLink.project_id == p.id, EarnedLink.status == "lost"))
    items = select(func.count()).select_from(ContentItem).where(ContentItem.project_id == p.id,
                                                               ContentItem.channel.notin_(EMAIL_CHANNELS + ("content",)))
    to_approve = _n(db, items.where(ContentItem.status.in_(("draft", "pending_approval"))))
    published7 = _n(db, items.where(ContentItem.status == "published", ContentItem.updated_at >= week))
    failed = _n(db, items.where(ContentItem.status == "failed"))
    opps = _n(db, select(func.count()).select_from(Opportunity).where(Opportunity.project_id == p.id, Opportunity.status == "new",
                                                                     Opportunity.kind.notin_(PR_KINDS)))
    needs = []
    if p.needs_input:
        needs.append(("red", f"Needs a competitor with data: {p.needs_input}"))
    if failed:
        needs.append(("red", f"{failed} posts failed to publish (Publishing > Failed: retry or fix)."))
    if to_approve:
        needs.append(("amber", f"{to_approve} posts waiting for your approval (Publishing)."))
    if not opps and not live:
        needs.append(("amber", "No opportunities yet: run discovery on the Overview."))
    health, texts = _health(needs)
    return {"health": health, "headline": ("Live links", live),
            "stats": [("Published (7d)", published7), ("Lost links", lost), ("To approve", to_approve), ("Open opportunities", opps)],
            "needs": texts}


def _pr(db: Session, p: Project, _key: str) -> dict:
    week = utcnow() - timedelta(days=7)
    st = get_settings()
    contacts = select(func.count()).select_from(Contact).where(Contact.project_id == p.id)
    replied = _n(db, contacts.where(Contact.status == "replied"))
    emails = select(func.count()).select_from(ContentItem).where(ContentItem.project_id == p.id, ContentItem.channel.in_(EMAIL_CHANNELS))
    sent7 = _n(db, emails.where(ContentItem.status == "published", ContentItem.updated_at >= week))
    to_approve = _n(db, emails.where(ContentItem.status.in_(("draft", "pending_approval"))))
    replies_to_send = _n(db, emails.where(ContentItem.content_type == "reply", ContentItem.status.in_(("draft", "pending_approval"))))
    requests = _n(db, select(func.count()).select_from(Opportunity).where(Opportunity.project_id == p.id, Opportunity.kind == "pr_request",
                                                                         Opportunity.status == "new"))
    pr_links = _n(db, select(func.count()).select_from(EarnedLink).where(EarnedLink.project_id == p.id, EarnedLink.status == "live",
                                                                        EarnedLink.kind.in_(PR_KINDS + ("outreach",))))
    needs = []
    if not (st.engine_url and st.engine_key):
        needs.append(("red", "Email engine not connected (Global settings)."))
    elif st.email_paused:
        needs.append(("amber", "Outreach email is paused (Global settings)."))
    if not project_cfg(p)["sender"].get("postal_address"):
        needs.append(("red", "Sender postal address missing (Settings > Sender)."))
    if replies_to_send:
        needs.append(("amber", f"{replies_to_send} reply drafts to review: someone answered (Publishing)."))
    if to_approve - replies_to_send > 0:
        needs.append(("amber", f"{to_approve - replies_to_send} pitches waiting for approval (Publishing)."))
    if requests:
        needs.append(("amber", f"{requests} new journalist requests (Targets)."))
    jr = [c for c in db.scalars(select(Contact).where(Contact.project_id == p.id)) if (c.data or {}).get("kind") == "journalist"]
    pitches = _n(db, emails.where(ContentItem.content_type == "pitch", ContentItem.status.in_(("draft", "pending_approval"))))
    if pitches:
        needs.append(("amber", f"{pitches} journalist pitches to approve (PR > Journalists)."))
    if not jr:
        needs.append(("amber", "No journalists yet: PR > Journalists > Find writers."))
    health, texts = _health(needs)
    return {"health": health, "headline": ("Editorial links", pr_links), "journalists": len(jr),
            "stats": [("Journalists", len(jr)), ("Pitches sent (7d)", sent7), ("Replies", replied), ("To approve", to_approve)],
            "needs": texts}


def _traffic(db: Session, p: Project, _key: str) -> dict:
    from app import traffic

    st = traffic.stats(db, p.id)
    by = st["byStatus"]
    pending = int(by.get("pending", 0))
    sc = project_cfg(p).get("social", {})
    needs = []
    if not (sc.get("queries") or sc.get("subreddits")):
        needs.append(("red", "No search phrases or subreddits yet (Settings > Social & Community, or 'Suggest targets')."))
    if pending:
        needs.append(("amber", f"{pending} Reddit/Quora answers drafted: post them yourself, then click Posted it (Community)."))
    if not sc.get("auto_scan"):
        needs.append(("amber", "Auto-scan is off: new threads are only found when you click Scan now."))
    from app.models import Job

    last = db.scalar(select(Job).where(Job.project_id == p.id, Job.type == "traffic_scan", Job.status == "done").order_by(Job.id.desc()).limit(1))
    errs = ((last.result or {}).get("errors") or []) if last else []
    if errs:
        needs.append(("red", "Last scan couldn't search: " + errs[0]))
    health, texts = _health(needs)
    return {"health": health, "headline": ("Answers to post", pending),
            "stats": [("Posted", int(by.get("posted", 0))), ("Skipped", int(by.get("skipped", 0))), ("Threads checked (14d)", st["seen"])],
            "needs": texts}


def _content(db: Session, p: Project, _key: str) -> dict:
    from app import content

    g = content.progress(db, p)
    health, texts = _health(g["needs"])
    return {"health": health, "headline": g["headline"], "stats": g["stats"], "needs": texts}


_OUT_CACHE: dict = {"t": 0.0, "v": None}


def outbound_summary() -> dict | None:
    """App Promoter summary (cached 60s). None when not configured; {"error": ...} when unreachable."""
    import time

    import httpx

    st = get_settings()
    if not (st.outbound_url and st.outbound_token):
        return None
    if _OUT_CACHE["v"] is not None and time.monotonic() - _OUT_CACHE["t"] < 60:
        return _OUT_CACHE["v"]
    try:
        r = httpx.get(st.outbound_url.rstrip("/") + "/api/platform/summary", headers={"x-platform-token": st.outbound_token}, timeout=10)
        v = r.json() if r.status_code == 200 else {"error": f"App Promoter answered {r.status_code}"}
    except Exception as e:  # noqa: BLE001
        v = {"error": f"App Promoter unreachable ({type(e).__name__})"}
    _OUT_CACHE.update(t=time.monotonic(), v=v)
    return v


def _outbound(db: Session, p: Project, key: str) -> dict:
    s = outbound_summary()
    if s is None:
        out = _soon(db, p, key)
        out["note"] = "Connect App Promoter: Global settings > Outbound URL + platform token."
        return out
    link = get_settings().outbound_url
    if s.get("error"):
        return {"health": "red", "headline": ("Installs", 0), "stats": [], "needs": [s["error"]], "link": link}
    t = s["totals"]
    rows = [(c["name"], f"{c['installs']} installs · {c['replied']} replies · {c['human_readers']} real readers · "
             f"{c['sent']} sent ({c['followups_sent']} follow-ups) · {c['bounce_pct']}% bounced · {c['status']}") for c in s["campaigns"]]
    return {"health": s["health"], "headline": ("Installs", t["installs"]),
            "stats": [("Emails sent", t["sent"]), ("Follow-ups sent", t["followups_sent"]), ("Real readers", t["human_readers"]),
                      ("Replies", t["replied"])],
            "needs": [n["text"] for n in s["needs"]], "rows": rows, "link": link,
            "note": f"Autopilot {'on' if s['autopilot'] else 'off'}. Views within {s['scanner_secs'] // 60} min of sending are scanners, not counted."}


def _soon(_db: Session, _p: Project, key: str) -> dict:
    m = MODULES[key]
    return {"health": "soon", "headline": None, "stats": [], "needs": [], "note": m.get("soon"), "link": m.get("link")}
