"""Journalist-request autopilot (HARO / Featured / Qwoted / SourceBottle / SOS / JournoLink): deadline sort, AI answer from the
project's quote bank, approve -> send by email (or copy for web-form platforms), requester saved to the media database."""
from __future__ import annotations

import re
import secrets
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import prcrm
from app.models import Contact, ContentItem, Opportunity, Project

EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def parse_deadline(text: str, now: datetime | None = None) -> datetime | None:
    """Best effort: '2026-12-14', '14 Dec', 'Dec 14, 5pm', '12/14'. Returns UTC midnight-ish datetime or None."""
    now = now or datetime.now(timezone.utc)
    t = (text or "").lower()
    if m := re.search(r"(20\d\d)-(\d{1,2})-(\d{1,2})", t):
        y, mo, d = map(int, m.groups())
    elif m := re.search(r"(\d{1,2})(?:st|nd|rd|th)?\s+(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)", t):
        d, mo, y = int(m.group(1)), MONTHS[m.group(2)], now.year
    elif m := re.search(r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\w*\.?\s+(\d{1,2})", t):
        mo, d, y = MONTHS[m.group(1)], int(m.group(2)), now.year
    elif m := re.search(r"\b(\d{1,2})/(\d{1,2})\b", t):
        mo, d, y = int(m.group(1)), int(m.group(2)), now.year
    else:
        return None
    try:
        dt = datetime(y, mo, d, 23, 0, tzinfo=timezone.utc)
    except ValueError:
        return None
    if dt < now and (now - dt).days > 200:  # 'Jan 3' seen in December means next year
        dt = dt.replace(year=y + 1)
    return dt


def reply_to(opp: Opportunity) -> str:
    d = opp.data or {}
    m = EMAIL.search(d.get("how_to_respond") or "") or EMAIL.search(d.get("summary") or "")
    return m.group(0).lower().rstrip(".") if m else ""


def open_requests(s: Session, pid: int | None, status: str = "open") -> list[Opportunity]:
    q = select(Opportunity).where(Opportunity.kind == "pr_request")
    q = q.where(Opportunity.status.in_(("new", "approved"))) if status == "open" else q.where(Opportunity.status.notin_(("new", "approved")))
    if pid:
        q = q.where(Opportunity.project_id == pid)
    rows = s.scalars(q.order_by(Opportunity.created_at.desc()).limit(400)).all()
    now = datetime.now(timezone.utc)

    def key(o):
        dl = parse_deadline((o.data or {}).get("deadline", ""), now)
        return (0 if dl and dl >= now else 1 if not dl else 2, dl or now)
    return sorted(rows, key=key) if status == "open" else rows


ANSWER_FIELDS = {"subject": "str", "answer": "str", "fit": "str", "fit_reason": "str"}


def draft_answer(s: Session, opp: Opportunity) -> dict:
    from app import ai, pr
    from app.config import project_cfg
    p = s.get(Project, opp.project_id)
    prs, snd = pr.settings(p), project_cfg(p)["sender"]
    d = opp.data or {}
    out = ai.complete_json(
        f"Journalist request ({d.get('source', '')}, outlet: {d.get('outlet') or opp.domain}, deadline: {d.get('deadline', '')}):\n"
        f"{opp.title}\n{opp.reason}\nHow to respond: {d.get('how_to_respond', '')}\n\n"
        f"Our expert: {prs.get('spokesperson') or snd.get('name') or p.name}, {snd.get('title') or ''} at {p.name} ({p.domain}).\n"
        f"What we can speak about: {prs.get('expertise') or p.niche or ''}\nQuote bank (approved lines, reuse or adapt):\n{prs.get('quote_bank') or '(none)'}",
        ANSWER_FIELDS, max_tokens=3000,
        system="You answer journalist source requests so the answer gets used. Rules: answer exactly what they asked, first sentence is "
               "the usable quote; 120-220 words; concrete, practical, first-person expert voice; no sales pitch, no links in the body "
               "except one site mention in the sign-off; end with name, title, company, website. Never invent statistics, client "
               "names or credentials beyond what is given. fit: high | medium | low (is our expert genuinely relevant?). fit_reason: "
               "one sentence. subject: 'Re: <their request title>' or what the request asks for.")
    opp.data = {**d, "answer": out.get("answer", ""), "answer_subject": out.get("subject") or f"Re: {opp.title[:120]}",
                "fit": out.get("fit", ""), "fit_reason": out.get("fit_reason", ""), "reply_to": reply_to(opp), "drafted_at": datetime.now(timezone.utc).isoformat()}
    return opp.data


def send_answer(s: Session, opp: Opportunity, subject: str, body: str, user_id: int | None) -> ContentItem:
    to = reply_to(opp) or (opp.data or {}).get("reply_to", "")
    if not to:
        raise ValueError("This request has no reply email (web-form platform): copy the answer and submit it on the site.")
    c = s.scalar(select(Contact).where(Contact.project_id == opp.project_id, Contact.email == to))
    if c is None:
        c = Contact(project_id=opp.project_id, opportunity_id=opp.id, email=to, name="", domain=to.split("@")[1], source="pr_request",
                    unsub_token=secrets.token_urlsafe(24), data={"kind": "journalist", "outlet": (opp.data or {}).get("outlet") or ""})
        s.add(c)
        s.flush()
    j, _ = prcrm.upsert_journalist(s, {"email": to, "outlet": (opp.data or {}).get("outlet") or "",
                                       "tags": (opp.data or {}).get("source") or "request"}, "request")
    if j:
        c.data = {**(c.data or {}), "journalist_id": j.id}
        prcrm.relation(s, opp.project_id, j.id)
    it = ContentItem(project_id=opp.project_id, opportunity_id=opp.id, contact_id=c.id, channel="outreach_email", content_type="pr_answer",
                     title=subject[:300], body=body, status="approved", approved_by=user_id,
                     data={"pr": True, "followed_up": True, "step": 99, "request_id": opp.id})
    s.add(it)
    s.flush()
    opp.status = "done"
    opp.data = {**(opp.data or {}), "answered_with": it.id, "answered_at": datetime.now(timezone.utc).isoformat()}
    return it
