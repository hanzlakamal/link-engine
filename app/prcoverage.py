"""Coverage tracking + relationship nurture + link reclamation.

detect(): searches news for the brand / domain (free: Google News, Bing News, GDELT), opens each article, checks for a link
to us, finds the writer and matches them to the CRM. A win moves the journalist to 'covered', marks them warm, saves the
link, and schedules a nurture plan. An unlinked mention schedules a polite link request (reclamation).

Nurture plan (relation.data["tasks"]): thank_you (now), share (now, manual), reclaim (unlinked), check_in (+30 days),
first_look (when a new story goes active and their beats match). Each email task gets an AI draft you approve and send.
"""
from __future__ import annotations

import re
from datetime import timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import prcrm
from app.models import ContentItem, EarnedLink, PRActivity, PRCampaignMember, PRJournalist, PRRelation, PRStory, Project

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"}
TASKS = {"thank_you": "Say thanks", "share": "Share their piece", "reclaim": "Ask for the link", "check_in": "Check in",
         "first_look": "Offer a first look"}
EMAIL_TASKS = {"thank_you", "reclaim", "check_in", "first_look"}


def brand_terms(p: Project) -> list[str]:
    from app import pr
    extra = pr.settings(p).get("brand_terms") or []
    return [t for t in dict.fromkeys([p.name, p.domain.removeprefix("www."), *extra]) if t and len(t) > 3]


def search_mentions(c: httpx.Client, p: Project, days: int = 30) -> list[dict]:
    from app import prradar
    found = []
    for t in brand_terms(p)[:4]:
        found += prradar.fetch_news(c, f'"{t}"', days=days)
    seen, out = set(), []
    for a in found:
        if a["url"] in seen or p.domain.removeprefix("www.") in a["source"]:
            continue
        seen.add(a["url"])
        out.append(a)
    return out


def known(s: Session, pid: int, url: str) -> bool:
    return bool(s.scalar(select(PRActivity.id).where(PRActivity.project_id == pid, PRActivity.kind == "coverage", PRActivity.url == url[:1000]))) or \
        bool(s.scalar(select(EarnedLink.id).where(EarnedLink.project_id == pid, EarnedLink.source_url == url)))


def check_article(c: httpx.Client, p: Project, url: str) -> dict | None:
    """Fetch the article: does it mention us, does it link, who wrote it."""
    from app import pr
    from app.linkaudit import analyse
    try:
        r = c.get(url, headers=UA, timeout=20)
    except httpx.HTTPError:
        return None
    if r.status_code != 200:
        return None
    html, real = r.text, str(r.url)
    text = re.sub(r"<[^>]+>", " ", html).lower()
    a = analyse(real, p.domain, [])
    dom = p.domain.lower().removeprefix("www.")
    if not a.get("live") and dom not in text:
        return None  # brand names are often generic ("Hollywood DJ"): only a link or our web address proves it is us
    au = pr.extract_author(html, real)
    return {"url": real, "linked": bool(a.get("live")), "dofollow": a.get("dofollow"), "anchor": a.get("anchor") or "",
            "author": au.get("name") or "", "author_url": au.get("url") or "", "outlet": au.get("outlet") or "", "emails": au.get("emails") or []}


def match_journalist(s: Session, p: Project, art: dict) -> PRJournalist | None:
    out = prcrm.outlet_for(s, art["url"].split("/")[2], art.get("outlet") or "")
    j = prcrm.find_journalist(s, name=art.get("author") or "", outlet_id=out.id if out else None) if art.get("author") else None
    if j is None and out:  # anyone we pitched at that outlet for this project
        j = s.scalar(select(PRJournalist).join(PRRelation, PRRelation.journalist_id == PRJournalist.id)
                     .where(PRRelation.project_id == p.id, PRJournalist.outlet_id == out.id, PRRelation.stage != "to_pitch")
                     .order_by(PRRelation.last_activity.desc().nulls_last()))
    if j is None and art.get("author"):
        j, _ = prcrm.upsert_journalist(s, {"name": art["author"], "email": (art.get("emails") or [""])[0], "outlet": art.get("outlet") or "",
                                           "domain": out.domain if out else ""}, "coverage")
    return j


def add_task(rel: PRRelation, kind: str, due=None, **extra) -> None:
    d = dict(rel.data or {})
    tasks = [t for t in d.get("tasks", []) if not (t["type"] == kind and not t.get("done") and t.get("ref") == extra.get("ref"))]
    tasks.append({"id": max([t.get("id", 0) for t in tasks] + [0]) + 1, "type": kind, "due": (due or prcrm.now()).isoformat(), "done": False, **extra})
    d["tasks"] = tasks[-30:]
    rel.data = d


def record(s: Session, p: Project, j: PRJournalist | None, art: dict, title: str = "", source: str = "auto", user_id: int | None = None) -> EarnedLink:
    """One coverage win. The EarnedLink row is the coverage register (status live = links to us, pending = mention without a
    link; the link monitor flips pending -> live when they add it). Attributed wins also get an activity, stage, warm tier and plan."""
    el = s.scalar(select(EarnedLink).where(EarnedLink.project_id == p.id, EarnedLink.source_url == art["url"]))
    if el is None:
        el = EarnedLink(project_id=p.id, source_url=art["url"], kind="pr_coverage", dofollow=art.get("dofollow"),
                        status="live" if art.get("linked") else "pending", anchor=art.get("anchor") or (title[:300] or None), last_checked=prcrm.now())
        s.add(el)
    if j:
        prcrm.log(s, j.id, "coverage", (title or art["url"])[:300], p.id, url=art["url"][:1000], user_id=user_id, linked=art.get("linked"),
                  dofollow=art.get("dofollow"), outlet=art.get("outlet") or "", author=art.get("author") or "", source=source)
        rel = prcrm.relation(s, p.id, j.id)
        rel.stage, rel.last_activity, rel.warm = "covered", prcrm.now(), True
        d = dict(rel.data or {})
        d.update(warm=True, covered_count=int(d.get("covered_count") or 0) + 1, last_coverage=art["url"], last_coverage_title=title[:200])
        rel.data = d
        for m in s.scalars(select(PRCampaignMember).where(PRCampaignMember.journalist_id == j.id)):
            if m.stage in ("pitched", "opened", "replied", "interested"):
                m.stage = "covered"
        add_task(rel, "thank_you", ref=art["url"])
        add_task(rel, "share", ref=art["url"])
        if not art.get("linked"):
            add_task(rel, "reclaim", ref=art["url"])
        add_task(rel, "check_in", prcrm.now() + timedelta(days=30))
    s.flush()
    return el


def detect(s: Session, p: Project) -> dict:
    out = {"checked": 0, "wins": 0, "unlinked": 0}
    with httpx.Client(timeout=20, follow_redirects=True, headers=UA) as c:
        for m in search_mentions(c, p)[:25]:
            if known(s, p.id, m["url"]):
                continue
            art = check_article(c, p, m["url"])
            out["checked"] += 1
            if not art or known(s, p.id, art["url"]):
                continue
            j = match_journalist(s, p, art)
            record(s, p, j, art, m["title"])
            out["wins"] += 1
            out["unlinked"] += 0 if art["linked"] else 1
    return out


def offer_first_looks(s: Session, story: PRStory) -> int:
    """New story went active: warm journalists whose beats match get a first-look task."""
    beats = {b.lower() for b in (story.data or {}).get("beats", [])}
    n = 0
    for rel in s.scalars(select(PRRelation).where(PRRelation.project_id == story.project_id, PRRelation.warm.is_(True))):
        j = s.get(PRJournalist, rel.journalist_id)
        if not j or j.do_not_contact or (beats and not beats & {b.lower() for b in (j.beats or [])}):
            continue
        add_task(rel, "first_look", ref=f"story:{story.id}", story_id=story.id)
        n += 1
    return n


# ------------------------------------------------------------------ relationships screen data
def warm(s: Session, pid: int | None) -> list[dict]:
    q = select(PRRelation, PRJournalist).join(PRJournalist, PRJournalist.id == PRRelation.journalist_id).where(PRRelation.warm.is_(True))
    if pid:
        q = q.where(PRRelation.project_id == pid)
    now, out = prcrm.now(), []
    for rel, j in s.execute(q):
        d = rel.data or {}
        last = rel.last_activity
        days = (now - (last if last.tzinfo else last.replace(tzinfo=now.tzinfo))).days if last else 999
        due = [t for t in d.get("tasks", []) if not t.get("done") and t["due"] <= now.isoformat()]
        health = "strong" if days <= 30 else "cooling" if days <= 75 else "cold"
        out.append({"rel": rel, "j": j, "days": days, "health": health, "covered": int(d.get("covered_count") or 0), "due": due,
                    "upcoming": [t for t in d.get("tasks", []) if not t.get("done") and t["due"] > now.isoformat()]})
    return sorted(out, key=lambda x: (-len(x["due"]), x["days"]))


DRAFT_FIELDS = {"subject": "str", "body": "str"}
BRIEF = {
    "thank_you": "Thank them for covering us in the piece below. Specific (mention something from it), warm, 60-90 words, no ask.",
    "reclaim": "They mentioned us in the piece below but did not link. Thank them, then politely ask if they could add a link to {domain} "
               "so readers can find us; give the exact URL. 60-90 words, zero pressure.",
    "check_in": "A friendly check-in a month after they covered us. Offer something useful for their beat (an expert comment, data, a "
                "tip-off). 60-90 words, no hard pitch.",
    "first_look": "Offer them an exclusive first look at our new story below before anyone else, because they covered us before. "
                  "Summarise the hook in one line, offer the data/press release early with an embargo they can choose. 80-120 words.",
}


def draft(s: Session, rel: PRRelation, task: dict) -> dict:
    from app import ai, pr
    p, j = s.get(Project, rel.project_id), s.get(PRJournalist, rel.journalist_id)
    d = rel.data or {}
    ctx = f"Covered piece: {d.get('last_coverage_title') or ''} {task.get('ref') if str(task.get('ref', '')).startswith('http') else d.get('last_coverage', '')}"
    if task["type"] == "first_look" and task.get("story_id"):
        st = s.get(PRStory, task["story_id"])
        ctx += f"\nNew story: {st.title}\nAngle: {st.angle}\nKey facts:\n{st.facts[:1200]}" if st else ""
    hist = "\n".join(f"- {a.created_at:%d %b}: {a.kind} {a.summary[:100]}" for a in s.scalars(
        select(PRActivity).where(PRActivity.journalist_id == j.id).order_by(PRActivity.id.desc()).limit(6)))
    snd = pr.settings(p).get("spokesperson") or p.name
    out = ai.complete_json(f"Journalist: {j.name} ({j.outlet.name if j.outlet else ''}), beats: {', '.join(j.beats or [])}\n{ctx}\nRecent history:\n{hist}\n"
                           f"We are {snd} at {p.name} ({p.domain}).", DRAFT_FIELDS, max_tokens=1500,
                           system="Write a short, human email from a PR person to a journalist they already know. " + BRIEF[task["type"]].format(domain=p.domain)
                           + " Plain text, first name greeting, no flattery clichés, sign off with the sender name.")
    task.update(subject=out.get("subject", ""), body=out.get("body", ""))
    _save(rel, task)
    return task


def _save(rel: PRRelation, task: dict) -> None:
    d = dict(rel.data or {})
    d["tasks"] = [task if t.get("id") == task.get("id") else t for t in d.get("tasks", [])]
    rel.data = d


def task(rel: PRRelation, tid: int) -> dict | None:
    return next((dict(t) for t in (rel.data or {}).get("tasks", []) if t.get("id") == tid), None)


def complete(s: Session, rel: PRRelation, t: dict, user_id: int | None, subject: str = "", body: str = "") -> ContentItem | None:
    from app import prcampaigns
    it = None
    if t["type"] in EMAIL_TASKS and body.strip():
        j = s.get(PRJournalist, rel.journalist_id)
        if not j or j.do_not_contact:
            raise ValueError("This journalist is marked do-not-contact")
        c = prcampaigns.contact_for(s, rel.project_id, j)
        if c is None:
            raise ValueError("No email for this journalist yet: add one on their profile")
        it = ContentItem(project_id=rel.project_id, contact_id=c.id, channel="outreach_email", content_type="pr_nurture", title=subject[:300],
                         body=body, status="approved", approved_by=user_id,
                         data={"pr": True, "followed_up": True, "step": 99, "nurture": t["type"], "story_id": t.get("story_id")})
        s.add(it)
        s.flush()
    t.update(done=True, done_at=prcrm.now().isoformat(), item_id=it.id if it else None)
    _save(rel, t)
    rel.last_activity = prcrm.now()
    prcrm.log(s, rel.journalist_id, "note", f"{TASKS.get(t['type'], t['type'])}: done", rel.project_id, user_id=user_id)
    return it
