"""Unified PR inbox: every journalist reply across projects/campaigns, AI-suggested answer, send, move stage."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import prcrm
from app.models import ContentItem, PRActivity, PRCampaign, PRJournalist, PRStory, Project


def _flag(a: PRActivity, **kv) -> None:
    a.data = {**(a.data or {}), **kv}


def threads(s: Session, pid: int | None, status: str = "open", limit: int = 200) -> list[PRActivity]:
    q = select(PRActivity).where(PRActivity.kind == "reply").order_by(PRActivity.created_at.desc()).limit(1000)
    if pid:
        q = q.where(PRActivity.project_id == pid)
    rows = s.scalars(q).all()
    if status == "open":
        rows = [a for a in rows if not (a.data or {}).get("handled")]
    elif status == "done":
        rows = [a for a in rows if (a.data or {}).get("handled")]
    return rows[:limit]


def open_count(s: Session, pid: int | None) -> int:
    return len(threads(s, pid, "open", 1000))


def context(s: Session, a: PRActivity) -> dict:
    d = a.data or {}
    j = s.get(PRJournalist, a.journalist_id)
    sent = s.get(ContentItem, d["content_id"]) if d.get("content_id") else None
    camp = s.get(PRCampaign, d["campaign_id"]) if d.get("campaign_id") else None
    draft = None
    if d.get("contact_id"):  # reply draft the engine sync already wrote, if any
        draft = s.scalar(select(ContentItem).where(ContentItem.contact_id == d["contact_id"], ContentItem.content_type == "reply",
                                                   ContentItem.status == "pending_approval").order_by(ContentItem.id.desc()))
    history = s.scalars(select(PRActivity).where(PRActivity.journalist_id == a.journalist_id, PRActivity.kind.in_(("email_out", "reply")))
                        .order_by(PRActivity.created_at)).all()
    return {"a": a, "j": j, "sent": sent, "camp": camp, "draft": draft, "history": history,
            "project": s.get(Project, a.project_id) if a.project_id else None}


REPLY_FIELDS = {"subject": "str", "body": "str", "next_stage": "str"}


def suggest(s: Session, a: PRActivity) -> dict:
    """AI answer in the spokesperson's voice, using only the story facts. Raises if AI is unavailable."""
    from app import ai, pr
    from app.config import project_cfg
    ctx = context(s, a)
    p, j, camp = ctx["project"], ctx["j"], ctx["camp"]
    story = s.get(PRStory, camp.story_id) if camp and camp.story_id else None
    prs = pr.settings(p) if p else {}
    snd = project_cfg(p)["sender"] if p else {}
    convo = "\n\n".join(f"{'US' if h.kind == 'email_out' else 'THEM'}: {(h.data or {}).get('snippet') or h.summary}" for h in ctx["history"][-6:])
    prompt = (f"Journalist: {j.name} ({j.outlet.name if j.outlet else ''}).\nConversation so far:\n{convo}\n\n"
              f"Their latest reply:\n{(a.data or {}).get('snippet') or a.summary}\n\n"
              + (f"Our story: {story.title}\nFacts (only use these):\n{story.facts}\nAsset: {story.asset_url}\n" if story else "")
              + f"Brand: {p.name if p else ''}. Expertise: {prs.get('expertise') or ''}. Sign as: {prs.get('spokesperson') or snd.get('name') or ''}.")
    system = ("You answer journalists for a brand's PR team. Be fast, useful and brief (2-6 sentences). Give exactly what they asked "
              "for: data, a quote, an image, a call. If they want a quote, write a quotable 2-3 sentence quote from the spokesperson. "
              "Never invent facts or numbers beyond the provided facts; if something is missing, offer to send it shortly. No fluff. "
              "next_stage: one of replied, interested, covered, declined, based on their reply.")
    out = ai.complete_json(prompt, REPLY_FIELDS, system=system, max_tokens=2000)
    subj = (a.data or {}).get("subject") or (ctx["sent"].title if ctx["sent"] else "")
    return {"subject": out.get("subject") or ("Re: " + subj.removeprefix("Re: ")), "body": out.get("body", ""),
            "next_stage": out.get("next_stage") if out.get("next_stage") in prcrm.PR_STAGES else ""}


def send(s: Session, a: PRActivity, subject: str, body: str, user_id: int | None) -> ContentItem:
    """Queue the answer through the normal approved-send path (same thread, same pr mailbox pool)."""
    ctx = context(s, a)
    d = a.data or {}
    if not d.get("contact_id"):
        raise ValueError("No contact on this reply")
    it = ctx["draft"] or ContentItem(project_id=a.project_id, contact_id=d["contact_id"], channel="outreach_email", content_type="reply")
    if ctx["sent"] is not None:
        it.opportunity_id = ctx["sent"].opportunity_id
    it.title, it.body, it.status, it.approved_by = subject[:300], body, "approved", user_id
    it.data = {**(it.data or {}), "pr": True, "campaign_id": d.get("campaign_id"), "followed_up": True, "step": 99}
    s.add(it)
    s.flush()
    _flag(a, handled=True, answered_with=it.id)
    return it


def set_handled(a: PRActivity, on: bool = True) -> None:
    _flag(a, handled=on)
