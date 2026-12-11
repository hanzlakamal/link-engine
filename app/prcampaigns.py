"""PR campaigns: story + journalists + sequence. Drafting/sending reuse pr.draft_pitch and the email engine path."""
from __future__ import annotations

import secrets

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import prcrm
from app.models import (PR_STAGES, Contact, ContentItem, PRCampaign, PRCampaignMember, PRJournalist, PRStory, Project)

DEFAULTS = {"followups": 2, "followup_days": 4, "auto_approve": False}


def create(s: Session, project_id: int, name: str, story_id: int | None, settings: dict | None = None, user_id: int | None = None) -> PRCampaign:
    c = PRCampaign(project_id=project_id, name=(name or "PR campaign")[:200], story_id=story_id,
                   settings={**DEFAULTS, **(settings or {})}, created_by=user_id)
    s.add(c)
    s.flush()
    return c


def contact_for(s: Session, project_id: int, j: PRJournalist) -> Contact | None:
    """The per-project Contact row the sending path uses (unsubscribe token, status, engine thread)."""
    if not j.email:
        return None
    c = s.scalar(select(Contact).where(Contact.project_id == project_id, Contact.email == j.email))
    if c is None:
        c = Contact(project_id=project_id, email=j.email, name=j.name, domain=j.outlet.domain if j.outlet else j.email.split("@")[1],
                    source="pr_crm", unsub_token=secrets.token_urlsafe(24),
                    data={"kind": "journalist", "outlet": j.outlet.name if j.outlet else "", "email_status": j.email_status,
                          "articles": list(reversed(j.articles or []))[-8:], "journalist_id": j.id})
        s.add(c)
        s.flush()
    return c


def add_members(s: Session, camp: PRCampaign, ids: list[int]) -> dict:
    have = set(s.scalars(select(PRCampaignMember.journalist_id).where(PRCampaignMember.campaign_id == camp.id)))
    added = skipped = 0
    for j in s.scalars(select(PRJournalist).where(PRJournalist.id.in_(ids))):
        if j.id in have:
            continue
        from app.prharvest import sendable
        if j.do_not_contact or not j.email or not sendable(j.email_status):
            skipped += 1  # no email, or only an unverified guess (bounces hurt the PR mailboxes)
            continue
        c = contact_for(s, camp.project_id, j)
        rel = prcrm.relation(s, camp.project_id, j.id)
        rel.data = {**(rel.data or {}), "contact_id": c.id}
        s.add(PRCampaignMember(campaign_id=camp.id, journalist_id=j.id, contact_id=c.id, score=rel.score, score_reason=rel.score_reason, data={}))
        added += 1
    s.flush()
    return {"added": added, "skipped": skipped}


def set_stage(s: Session, m: PRCampaignMember, stage: str, user_id: int | None = None) -> None:
    if stage not in PR_STAGES:
        raise ValueError("bad stage")
    if m.stage != stage:
        camp = s.get(PRCampaign, m.campaign_id)
        m.stage = stage
        prcrm.set_stage(s, camp.project_id, m.journalist_id, stage, user_id)


def stats(s: Session, camp_ids: list[int]) -> dict:
    out = {i: {st: 0 for st in PR_STAGES} | {"total": 0, "sent": 0, "drafts": 0} for i in camp_ids}
    if not camp_ids:
        return out
    for cid, stage, n in s.execute(select(PRCampaignMember.campaign_id, PRCampaignMember.stage, func.count())
                                   .where(PRCampaignMember.campaign_id.in_(camp_ids)).group_by(PRCampaignMember.campaign_id, PRCampaignMember.stage)):
        out[cid][stage] = n
        out[cid]["total"] += n
    for cid, n in s.execute(select(PRCampaignMember.campaign_id, func.count()).where(PRCampaignMember.campaign_id.in_(camp_ids),
                                                                                     PRCampaignMember.sent_at.isnot(None)).group_by(PRCampaignMember.campaign_id)):
        out[cid]["sent"] = n
    for it in s.scalars(select(ContentItem).where(ContentItem.content_type.in_(("pitch", "follow-up")), ContentItem.status == "pending_approval")):
        cid = (it.data or {}).get("campaign_id")
        if cid in out:
            out[cid]["drafts"] += 1
    for v in out.values():
        replied = v["replied"] + v["interested"] + v["covered"] + v["declined"]
        v["reply_rate"] = round(100 * replied / v["sent"]) if v["sent"] else 0
    return out


def drafts(s: Session, camp: PRCampaign) -> list[ContentItem]:
    items = s.scalars(select(ContentItem).where(ContentItem.project_id == camp.project_id, ContentItem.content_type.in_(("pitch", "follow-up")),
                                                ContentItem.status == "pending_approval").order_by(ContentItem.id)).all()
    return [i for i in items if (i.data or {}).get("campaign_id") == camp.id]


def to_draft(s: Session, camp: PRCampaign) -> list[PRCampaignMember]:
    """Members still at 'to pitch' without a pitch drafted yet."""
    return s.scalars(select(PRCampaignMember).where(PRCampaignMember.campaign_id == camp.id, PRCampaignMember.stage == "to_pitch",
                                                    PRCampaignMember.content_id.is_(None))).all()


# ---------- AI fit score ----------
SCORE_FIELDS = {"scores": {"id": "str", "score": "str", "reason": "str"}}


def score_members(s: Session, camp: PRCampaign, members: list[PRCampaignMember]) -> int:
    from app import ai
    story = s.get(PRStory, camp.story_id) if camp.story_id else None
    project = s.get(Project, camp.project_id)
    pitch = f"{story.title}\nAngle: {story.angle}" if story else (camp.settings or {}).get("goal") or project.niche or project.name
    n = 0
    for i in range(0, len(members), 20):
        batch = members[i:i + 20]
        people = "\n".join(
            f"id={m.id}: {m.journalist.name}, {m.journalist.role or 'journalist'} at {m.journalist.outlet.name if m.journalist.outlet else '?'}; "
            f"beats: {', '.join(m.journalist.beats or []) or '?'}; recent: " + "; ".join((a.get('title') or a['url'])[:90] for a in (m.journalist.articles or [])[:4])
            for m in batch)
        out = ai.complete_json(f"Story to pitch:\n{pitch}\n\nJournalists:\n{people}", SCORE_FIELDS, max_tokens=3000,
                               system="Rate 0-100 how likely each journalist is to cover this story, judging only from their beat and recent "
                                      "articles. 80+ = writes about exactly this; 50 = adjacent; under 30 = unrelated. reason: one short sentence.")
        by_id = {str(m.id): m for m in batch}
        for sc in out.get("scores", []):
            m = by_id.get(str(sc.get("id")).replace("id=", ""))
            if not m:
                continue
            try:
                m.score = max(0.0, min(100.0, float(sc.get("score"))))
            except (TypeError, ValueError):
                continue
            m.score_reason = (sc.get("reason") or "")[:300]
            rel = prcrm.relation(s, camp.project_id, m.journalist_id)
            rel.score, rel.score_reason = m.score, m.score_reason
            n += 1
    return n


# ---------- hooks from the sending path ----------
def _member_for(s: Session, item: ContentItem, contact) -> PRCampaignMember | None:
    cid = (item.data or {}).get("campaign_id")
    if cid and contact is not None:
        return s.scalar(select(PRCampaignMember).where(PRCampaignMember.campaign_id == cid, PRCampaignMember.contact_id == contact.id))
    return None


def _journalist_for(s: Session, contact) -> PRJournalist | None:
    jid = (contact.data or {}).get("journalist_id") if contact is not None else None
    return s.get(PRJournalist, jid) if jid else (prcrm.find_journalist(s, contact.email) if contact is not None and contact.email else None)


def on_sent(s: Session, item: ContentItem, contact) -> None:
    if not (item.data or {}).get("pr") and item.content_type not in ("pitch",):
        return
    j = _journalist_for(s, contact)
    if not j:
        return
    j.last_contacted = prcrm.now()
    step = (item.data or {}).get("step", 1)
    what = "Reply" if item.content_type == "reply" else "Pitch" if step == 1 else f"Follow-up {step - 1}"
    prcrm.log(s, j.id, "email_out", f"{what}: {item.title}", item.project_id, snippet=item.body[:1000],
              content_id=item.id, campaign_id=(item.data or {}).get("campaign_id"))
    m = _member_for(s, item, contact)
    if m:
        m.sent_at = m.sent_at or prcrm.now()
        if m.stage == "to_pitch":
            set_stage(s, m, "pitched")
    elif prcrm.relation(s, item.project_id, j.id).stage == "to_pitch":
        prcrm.set_stage(s, item.project_id, j.id, "pitched")


def on_event(s: Session, item: ContentItem, contact, kind: str, summary: str = "", label: str = "", **extra) -> None:
    """kind: reply | bounce | unsubscribe | open."""
    if not (item.data or {}).get("pr") and item.content_type not in ("pitch", "follow-up"):
        return
    j = _journalist_for(s, contact)
    if not j:
        return
    m = _member_for(s, item, contact)
    if kind == "reply" and label == "out_of_office":  # auto-replies are not real replies
        prcrm.log(s, j.id, "note", "Auto-reply: " + (summary or "out of office"), item.project_id)
        return
    if kind == "reply":
        prcrm.log(s, j.id, "reply", summary or "Replied", item.project_id, label=label, campaign_id=(item.data or {}).get("campaign_id"),
                  contact_id=contact.id, content_id=item.id, handled=False, **extra)
        stage = "interested" if label in ("interested", "positive", "link_placed") else "declined" if label in ("not_interested", "negative") else "replied"
    elif kind == "open":
        stage = "opened"
    else:
        if kind == "unsubscribe":
            j.do_not_contact = True
        if kind == "bounce":
            from app.prharvest import on_bounce
            on_bounce(s, j)  # learn: a bounced pattern address counts against that outlet's pattern
            j.email_status = "invalid"
            j.emails = [{**e, "status": "invalid"} if e["email"] == j.email else e for e in j.emails or []]
        prcrm.log(s, j.id, "note", "Bounced" if kind == "bounce" else "Unsubscribed", item.project_id)
        return
    order = {st: i for i, st in enumerate(PR_STAGES)}
    if m and order.get(stage, 0) > order.get(m.stage, 0):
        set_stage(s, m, stage)
    elif not m:
        r = prcrm.relation(s, item.project_id, j.id)
        if order.get(stage, 0) > order.get(r.stage, 0):
            prcrm.set_stage(s, item.project_id, j.id, stage)
