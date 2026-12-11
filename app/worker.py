"""Background worker: `python -m app.worker`.

DB-backed queue (Postgres SKIP LOCKED => several workers can run safely).
Add a job type by decorating a function with @job("name").
"""
from __future__ import annotations

import logging
import time
import traceback
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import pipeline
from app.config import get_settings, project_cfg
from app.db import SessionLocal, engine, init_db
from app.models import ContentItem, EarnedLink, Job, Opportunity, PlatformAccount, Project, utcnow
from app.registry import load_plugins

log = logging.getLogger("worker")
HANDLERS: dict = {}


def job(name: str):
    def deco(fn):
        HANDLERS[name] = fn
        return fn
    return deco


def enqueue(s: Session, type_: str, project_id: int | None = None, delay_s: int = 0, **payload) -> Job:
    j = Job(type=type_, project_id=project_id, payload=payload, run_at=utcnow() + timedelta(seconds=delay_s))
    s.add(j)
    return j


# ---------------------------------------------------------------- handlers
@job("discover_competitors")
def _discover(s, project, payload):
    return pipeline.discover_competitors(s, project)


@job("pull_backlinks")
def _pull(s, project, payload):
    return pipeline.pull_backlinks(s, project, payload.get("competitor_id"))


@job("build_opportunities")
def _build(s, project, payload):
    return pipeline.build_opportunities(s, project)


@job("reclassify")
def _reclassify(s, project, payload):
    n = pipeline.reclassify(s, project)
    return {"reclassified": n, **pipeline.build_opportunities(s, project)}


@job("full_discovery")
def _full(s, project, payload):
    r = pipeline.discover_competitors(s, project)
    if r.get("status") != "ok":
        return r
    s.flush()
    r2 = pipeline.pull_backlinks(s, project)
    s.flush()
    return {"discover": r, "pull": r2, "opps": pipeline.build_opportunities(s, project)}


@job("build_brand_voice")
def _voice(s, project, payload):
    from app import ai

    project.brand_voice = ai.build_brand_voice(project.domain)
    pipeline.event(s, project.id, "Brand voice profile drafted — review it in Settings.", "action")
    if not ((project.settings or {}).get("social") or {}).get("queries"):
        enqueue(s, "suggest_social", project.id)
    if project_cfg(project).get("pinterest", {}).get("enabled", True) and not s.scalar(
            select(ContentItem.id).where(ContentItem.project_id == project.id, ContentItem.channel == "pinterest").limit(1)):
        enqueue(s, "build_pins", project.id)  # first batch of pins for a new project
    return {"keys": list(project.brand_voice)}


def _site_pages(domain: str, limit: int = 60) -> list[str]:
    """Collection/category/landing paths from the sitemap (cheap: a few HTTP GETs, no API cost)."""
    import re as _re

    import httpx

    from app.auth import assert_public_url

    paths, seen = [], set()
    todo = [f"https://{domain}/sitemap_index.xml", f"https://{domain}/sitemap.xml"]
    while todo and len(seen) < 8:
        url = todo.pop(0)
        if url in seen:
            continue
        seen.add(url)
        try:
            assert_public_url(url)
            r = httpx.get(url, timeout=15, follow_redirects=True, headers={"User-Agent": "BuzzScoutsEngine/2.0"})
        except Exception:  # noqa: BLE001
            continue
        locs = _re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", r.text)
        for loc in locs:
            if loc.endswith(".xml"):
                if any(k in loc for k in ("category", "collection", "page", "product_cat")):
                    todo.append(loc)
            else:
                path = "/" + loc.split("://", 1)[-1].split("/", 1)[-1] if "/" in loc.split("://", 1)[-1] else "/"
                if path not in paths:
                    paths.append(path)
        if len(paths) >= limit:
            break
    return paths[:limit]


@job("ai_teammate")
def _ai_teammate(s, project, payload):
    from app import agent

    j = s.scalar(select(Job).where(Job.type == "ai_teammate", Job.project_id == project.id, Job.status == "running")
                 .order_by(Job.id.desc()).limit(1))
    return agent.run(s, project, j.id if j else None, payload.get("user_id"))


@job("build_pins")
def _build_pins(s, project, payload):
    from app import pinterest

    r = pinterest.build_pins(s, project, payload.get("n"))
    pipeline.event(s, project.id, f"Pinterest: {r['created']} new pin(s) ready for approval (Link publishing > Pins)"
                   if r["created"] else f"Pinterest: nothing new ({r.get('reason', 'all pages already pinned')})",
                   "action" if r["created"] else "info")
    return r


@job("suggest_social")
def _suggest_social(s, project, payload):
    """Claude fills the project's Social & Community settings (only empty fields), then pushes them to the engine."""
    from app import ai, social

    cfg = project_cfg(project)
    pages = _site_pages(project.domain)
    out = ai.social_targets(brand=cfg["business"].get("business_name") or project.name, domain=project.domain,
                            niche=project.niche or "", market=str(cfg.get("market", {}).get("country", "US")),
                            voice=project.brand_voice or {}, pages=pages)
    current = (project.settings or {}).get("social", {})
    merged = dict(current)
    for k, v in out.items():
        if not current.get(k) or payload.get("overwrite"):
            merged[k] = v
    project.settings = {**(project.settings or {}), "social": merged}
    res = social.push(s, project)
    pipeline.event(s, project.id, "Social targets suggested by Claude (Settings > Social & Community)"
                   + ("" if res is None else ("; pushed to the social engine" if not (res or {}).get("error")
                                              else f"; engine push failed: {res.get('error')}")), "action")
    return {"filled": [k for k in out if merged.get(k) == out[k]]}


@job("draft_for_opportunity")
def _draft(s, project, payload):
    from app import ai

    opp = s.get(Opportunity, payload["opportunity_id"])
    platform = (opp.platform or opp.kind).lower().split(" ")[0]
    ctype = (opp.data.get("content_types") or ["post"])[0] if opp.kind == "self_publish" else "outreach email"
    goal = payload.get("goal") or (
        f"Earn a genuine {ctype} presence on {opp.platform} like competitors did. Examples: {opp.data.get('examples', [])[:3]}"
        if opp.kind == "self_publish" else
        f"Pitch {opp.domain} to include {project.name} (page: {opp.url}). Reason: {opp.reason}")
    out = ai.draft_content(brand=project.name, domain=project.domain, voice=project.brand_voice,
                           platform="email" if opp.kind != "self_publish" else platform,
                           content_type=ctype, goal=goal, target_url=payload.get("target_url", ""),
                           premium=opp.kind in ("gift_guide", "pr_target", "pr_request"),
                           sender=project_cfg(project)["sender"])
    from app.models import Contact

    from app.outreach import best_contact

    contact = best_contact(s.scalars(select(Contact).where(Contact.opportunity_id == opp.id)).all())
    s.add(ContentItem(project_id=project.id, opportunity_id=opp.id, created_by=payload.get("user_id"),
                      contact_id=contact.id if contact else None,
                      channel="outreach_email" if opp.kind != "self_publish" else platform, content_type=ctype,
                      title=out.get("title", ""), body=out.get("body", ""),
                      data={"notes": out.get("notes_for_reviewer", "")}))
    opp.status = "in_progress"
    pipeline.event(s, project.id, f"Draft ready for approval: {opp.title}", "action")
    return {"ok": True}


@job("draft_article")
def _draft_article(s, project, payload):
    from app import ai

    from app.channels import HUB_PLATFORMS, hub_categories

    hub = s.scalar(select(PlatformAccount).where(PlatformAccount.project_id == project.id,
                   PlatformAccount.platform.in_(HUB_PLATFORMS), PlatformAccount.active.is_(True)))
    cats = hub_categories(hub) if hub else []
    out = ai.draft_content(brand=project.name, domain=project.domain, voice=project.brand_voice, platform="own_blog",
                           content_type="blog article", goal=payload["topic"], target_url=payload.get("target_url", ""),
                           premium=True, sender=project_cfg(project)["sender"], categories=cats or None)
    s.add(ContentItem(project_id=project.id, channel="own_blog", content_type="article", title=out.get("title", ""),
                      body=out.get("body", ""), target_url=payload.get("target_url", ""), created_by=payload.get("user_id"),
                      data={"notes": out.get("notes_for_reviewer", ""), "topic": payload["topic"],
                            "category": out.get("category", ""), "categories": cats}))
    pipeline.event(s, project.id, f"Blog article draft ready: {out.get('title', '')}", "action")
    return {"ok": True}


@job("publish_content")
def _publish(s, project, payload):
    """Publish an approved item via its channel API. Only runs because someone clicked Approve."""
    from app import limits
    from app.channels import HUB_PLATFORMS, get_channel

    item = s.get(ContentItem, payload["content_id"])
    if item is None or item.status not in ("approved", "scheduled"):
        return {"skipped": True}
    if item.channel in ("outreach_email", "email"):
        return HANDLERS["send_email"](s, project, payload)
    if item.channel == "pinterest":
        return _publish_pin(s, project, item, payload)
    from app import launch_engine

    cfg = project_cfg(project)
    ok, msg = limits.allow(s, cfg, project.id, item.channel)
    if not ok:
        item.status = "scheduled"
        if launch_engine.due_retry(item, project):  # launch autopilot: try again tomorrow by itself
            enqueue(s, "publish_content", project.id, delay_s=24 * 3600 + 600, content_id=item.id, autopilot=True)
            return {"deferred": msg, "retry": "tomorrow"}
        pipeline.event(s, project.id, f"{msg}. '{item.title[:50]}' stays approved; click Publish again tomorrow.", "info")
        return {"deferred": msg}
    if item.channel == "telegraph":
        launch_engine.ensure_telegraph_account(s, project)
    plats = HUB_PLATFORMS if item.channel == "own_blog" else (item.channel,)
    acct = s.scalar(select(PlatformAccount).where(PlatformAccount.project_id == project.id,
                    PlatformAccount.platform.in_(plats), PlatformAccount.active.is_(True)))
    res = get_channel(item.channel).publish(item, acct, cfg)
    if not res.ok:
        item.status = "failed"
        item.data = {**(item.data or {}), "error": res.message}
        pipeline.event(s, project.id, f"Publish failed on {item.channel}: {res.message}", "warn")
        return {"ok": False, "error": res.message}
    limits.record(s, project.id, item.channel, acct.id if acct else None)
    item.status, item.published_url = "published", res.url
    item.published_by = payload.get("user_id")
    tier = (item.data or {}).get("tier")
    # own blog is the hub, not a backlink; tier-2 pointers link to our articles, not to the site
    if item.channel != "own_blog" and tier != 2 and not (item.data or {}).get("indexer"):
        s.add(EarnedLink(project_id=project.id, source_url=res.url, target_url=item.target_url,
                         kind="parasite" if item.content_type == "parasite_article" else "self_publish",
                         status="pending", content_item_id=item.id, credited_to=payload.get("user_id")))
    pipeline.event(s, project.id, f"{item.channel}: {res.message} {res.url}", "win", user_id=payload.get("user_id"))
    launch_engine.after_publish(s, project, item)
    queue_auto_index(s, project)
    return {"ok": True, "url": res.url}


def queue_auto_index(s, project) -> None:
    """If auto-submit is on, batch new links into one index_submit ~30 min from now (one queued job at a time)."""
    if not project_cfg(project)["indexer"]["auto_submit_new"]:
        return
    from app.models import Job

    if s.scalar(select(Job.id).where(Job.project_id == project.id, Job.type == "index_submit",
                                     Job.status == "queued")) is None:
        enqueue(s, "index_submit", project.id, delay_s=1800)


def _publish_pin(s, project, item, payload):
    from app import limits, pinterest

    acct = s.scalar(select(PlatformAccount).where(PlatformAccount.project_id == project.id,
                    PlatformAccount.platform == "pinterest", PlatformAccount.active.is_(True)))
    if acct is None:  # no API access yet: stays approved and goes into the bulk CSV
        item.data = {**(item.data or {}), "note": "Approved. Waiting for the bulk CSV (or connect a Pinterest account)."}
        return {"deferred": "no pinterest account"}
    ok, msg = limits.allow(s, project_cfg(project), project.id, "pinterest")
    if not ok:
        item.status = "scheduled"
        return {"deferred": msg}
    ok, msg, url = pinterest.publish(item, acct)
    if not ok:
        item.status, item.data = "failed", {**(item.data or {}), "error": msg}
        pipeline.event(s, project.id, msg, "warn")
        return {"ok": False, "error": msg}
    limits.record(s, project.id, "pinterest", acct.id)
    item.status, item.published_url, item.published_by = "published", url, payload.get("user_id")
    return {"ok": True, "url": url}


@job("find_contacts")
def _find_contacts(s, project, payload):
    from app import outreach

    opp = s.get(Opportunity, payload["opportunity_id"])
    n = outreach.find_contacts(s, project, opp)
    pipeline.event(s, project.id, f"Contacts for {opp.domain}: {n} found" + ("" if n else " (try adding one manually)"),
                   "action" if n else "info")
    return {"found": n}


@job("send_email")
def _send_email(s, project, payload):
    from app import limits, outreach
    from app.models import Contact

    item = s.get(ContentItem, payload["content_id"])
    if item is None or item.status not in ("approved", "scheduled"):
        return {"skipped": True}
    cfg = project_cfg(project)
    if not outreach.in_business_hours(cfg):
        item.status = "scheduled"
        pipeline.event(s, project.id, f"Outside business hours ({cfg['outreach']['timezone']}). '{item.title[:40]}' "
                       "stays approved; click Send again during business hours.", "info")
        return {"deferred": "hours"}
    # Warm-up caps and mailbox rotation live in the email engine now.
    try:
        ok, msg, mid = outreach.send_email(s, project, item)
    except outreach.Deferred as d:
        item.status = "scheduled"
        pipeline.event(s, project.id, f"{d}. '{item.title[:40]}' stays approved; it goes out later.", "info")
        return {"deferred": str(d)}
    if not ok:
        item.status, item.data = "failed", {**(item.data or {}), "error": msg}
        pipeline.event(s, project.id, f"Email not sent: {msg}", "warn")
        return {"ok": False, "error": msg}
    limits.record(s, project.id, "email")
    item.status, item.published_by = "published", payload.get("user_id")
    item.data = {**(item.data or {}), "message_id": mid}
    if item.opportunity_id:
        opp = s.get(Opportunity, item.opportunity_id)
        opp.status = "in_progress"
    pipeline.event(s, project.id, msg, "win", user_id=payload.get("user_id"))
    return {"ok": True}


@job("draft_followups")
def _draft_followups(s, project, payload):
    from app import ai, outreach

    n = 0
    for it in outreach.due_followups(s, project):
        out = ai.draft_content(brand=project.name, domain=project.domain, voice=project.brand_voice, platform="email",
                               content_type="short follow-up email (2-3 sentences, polite, no guilt-tripping)",
                               goal=f"Follow up on: {it.title}. Original:\n{it.body[:1500]}",
                               sender=project_cfg(project)["sender"])
        s.add(ContentItem(project_id=project.id, opportunity_id=it.opportunity_id, contact_id=it.contact_id,
                          channel="outreach_email", content_type="follow-up",
                          title=out.get("title") or ("Re: " + it.title), body=out.get("body", ""),
                          data={"step": (it.data or {}).get("step", 1) + 1,
                                **{k: v for k, v in (it.data or {}).items() if k in ("pr", "campaign_id", "story_id")}}))
        it.data = {**(it.data or {}), "followed_up": True}
        n += 1
    pipeline.event(s, project.id, f"{n} follow-up drafts ready for approval.", "action" if n else "info")
    return {"drafted": n}


@job("check_inbox")
def _check_inbox(s, project, payload):
    from app import ai, outreach
    from app.models import Contact

    cfg = project_cfg(project)
    st = get_settings()
    engine_on = bool(st.engine_url and st.engine_key)
    ev = outreach.apply_engine_events(s) if engine_on else {}
    acct = s.scalar(select(PlatformAccount).where(PlatformAccount.project_id == project.id,
                    PlatformAccount.platform == "imap_inbox", PlatformAccount.active.is_(True)))
    if acct is None:
        if engine_on:  # outreach replies come from the engine; the IMAP inbox is only needed for journalist requests
            pipeline.event(s, project.id, f"Email engine: {ev.get('replies', 0)} replies, {ev.get('bounces', 0)} bounces, "
                           f"{ev.get('unsubscribes', 0)} unsubscribes.", "action" if ev.get("replies") else "info")
            return ev
        pipeline.event(s, project.id, "No imap_inbox account connected (Accounts tab).", "action")
        return {"error": "no inbox"}
    replies = prs = 0
    sender = cfg["sender"].get("name") or project.name
    sources = cfg["outreach"]["pr_sources"]
    known = {e.lower() for e in s.scalars(select(Contact.email).where(Contact.project_id == project.id)).all()}
    done_ids = list((acct.data or {}).get("seen_ids", []))
    msgs = outreach.read_inbox(acct, lambda a: a in known or any(a.split("@")[-1].endswith(x) for x in sources),
                               skip_ids=set(done_ids))
    acct.data = {**(acct.data or {}), "seen_ids": (done_ids + [m["message_id"] for m in msgs if m["message_id"]])[-2000:]}
    for m in msgs:
        dom = m["from"].split("@")[-1]
        if any(dom.endswith(src) for src in cfg["outreach"]["pr_sources"]):
            for req in ai.extract_pr_requests(project.name, project.niche, m["body"]):
                if not req.get("relevant"):
                    continue
                key = (req.get("title") or "")[:200]
                if not s.scalar(select(Opportunity).where(Opportunity.project_id == project.id,
                                Opportunity.kind == "pr_request", Opportunity.key == key)):
                    s.add(Opportunity(project_id=project.id, kind="pr_request", key=key, title=req.get("title", ""),
                                      domain=req.get("outlet", ""), score=70, reason=req.get("summary", ""),
                                      data={**req, "source": dom}))
                    s.flush()
                    new_opp = s.scalar(select(Opportunity).where(Opportunity.project_id == project.id, Opportunity.kind == "pr_request",
                                                                 Opportunity.key == key))
                    enqueue(s, "pr_request_draft", project.id, opportunity_id=new_opp.id)
                    prs += 1
            continue
        if engine_on:  # contact replies are handled from engine events (apply_engine_events)
            continue
        c = s.scalar(select(Contact).where(Contact.project_id == project.id, Contact.email == m["from"]))
        if c is None:
            continue
        bounce = "delivery status notification" in m["subject"].lower() or "undeliverable" in m["subject"].lower()
        if bounce:
            c.status = "bounced"
            continue
        c.status = "replied"
        res = ai.classify_reply(project.name, project.domain, m["subject"], m["body"], sender)
        c.data = {**(c.data or {}), "last_reply": res.get("summary", ""), "label": res.get("label", "")}
        if res.get("label") == "link_placed" and c.opportunity_id:
            s.get(Opportunity, c.opportunity_id).status = "done"
        if res.get("draft_reply"):
            s.add(ContentItem(project_id=project.id, opportunity_id=c.opportunity_id, contact_id=c.id,
                              channel="outreach_email", content_type="reply", title="Re: " + m["subject"].removeprefix("Re: "),
                              body=res["draft_reply"], data={"notes": f"{res.get('label')}: {res.get('summary')}"}))
        replies += 1
    replies += ev.get("replies", 0)
    pipeline.event(s, project.id, f"Inbox: {replies} replies, {prs} new journalist requests.", "action" if replies or prs else "info")
    return {"replies": replies, "pr_requests": prs}


# ---------------------------------------------------------------- content section (app/content)
@job("content_headlines")
def _content_headlines(s, project, payload):
    from app import content

    made = content.pitch_headlines(s, project)
    pipeline.event(s, project.id, f"Content: {len(made)} headlines pitched. Approve or reject them (Content > This week).", "action")
    return {"pitched": len(made)}


@job("content_draft")
def _content_draft(s, project, payload):
    from app import content
    from app.models import Headline

    h = s.get(Headline, payload["headline_id"])
    if h is None or h.project_id != project.id:
        return {"skipped": True}
    try:
        item = content.write_draft(s, h)
    except Exception:
        h.status = "approved"  # try again next tick
        raise
    ok = item.status != "failed"
    cs = content.settings(project)
    auto = ok and cs.get("autopilot") and cs.get("delivery") in ("draft", "publish")
    if auto:
        item.status = "approved"
        enqueue(s, "content_push", project.id, content_id=item.id)
    pipeline.event(s, project.id, f"Content draft {'passed QA' if ok else 'FAILED the quality gate'}: {item.title[:70]}"
                   + (f" · delivering ({cs['delivery']})" if auto else ""), "action" if ok else "warn")
    return {"item": item.id, "passed": ok, "auto_delivery": bool(auto)}


@job("content_push")
def _content_push(s, project, payload):
    from app import content

    item = s.get(ContentItem, payload["content_id"])
    if item is None or item.project_id != project.id or item.channel != "content":
        return {"skipped": True}
    ok, msg = content.push_draft(s, item, live=payload.get("live"), auto=payload.get("live") is None)
    item.status = "published" if ok else "pending_approval"
    item.data = {**(item.data or {}), "push": msg}
    pipeline.event(s, project.id, f"Content: {msg} · {item.title[:60]}", "win" if ok else "warn")
    return {"ok": ok, "message": msg}


@job("traffic_scan")
def _traffic_scan(s, project, payload):
    from app import traffic

    res = traffic.scan(s, project)
    pipeline.event(s, project.id, f"Traffic scan: {res['found']} threads found, {res['fresh']} new, {res['drafts']} answers drafted"
                   + (f" · issues: {'; '.join(res['errors'])}" if res["errors"] else ""), "action" if res["drafts"] else "info")
    return res


@job("pr_find_journalists")
def _pr_find(s, project, payload):
    from app import pr

    res = pr.find_journalists(s, project, payload.get("topics") or pr.settings(project)["topics"])
    pipeline.event(s, project.id, f"PR: {res['journalists']} journalists found ({res['with_email']} with email) from {res['articles']} articles"
                   + (f" · issues: {res['errors'][0]}" if res["errors"] else ""), "action" if res["journalists"] else "info")
    return res


@job("pr_research_story")
def _pr_story(s, project, payload):
    from app import pr

    st = pr.research_story(s, project)
    pipeline.event(s, project.id, f"PR: data story ready: {st.title[:80]}", "action")
    return {"title": st.title}


@job("pr_pitch")
def _pr_pitch(s, project, payload):
    from app import pr
    from app.models import Contact, PRStory

    c, st = s.get(Contact, payload["contact_id"]), s.get(PRStory, payload["story_id"])
    if not c or not st or c.project_id != project.id or not c.email:
        return {"skipped": True}
    it = pr.draft_pitch(s, project, c, st)
    if payload.get("campaign_id"):
        from app.models import PRCampaign, PRCampaignMember
        camp = s.get(PRCampaign, payload["campaign_id"])
        it.data = {**(it.data or {}), "campaign_id": payload["campaign_id"]}
        s.flush()
        m = s.scalar(select(PRCampaignMember).where(PRCampaignMember.campaign_id == payload["campaign_id"], PRCampaignMember.contact_id == c.id))
        if m:
            m.content_id = it.id
        if camp and (camp.settings or {}).get("auto_approve"):
            it.status = "approved"
            enqueue(s, "publish_content", project.id, content_id=it.id)
    pipeline.event(s, project.id, f"PR pitch drafted for {c.name}: {it.title[:60]} (PR > Journalists)", "action")
    return {"item": True}


@job("pr_news_watch")
def _pr_news_watch(s, project, payload):
    from app import pr, prradar
    topics = pr.settings(project).get("topics") or []
    made, trends = prradar.scan(s, project, topics)
    n = prradar.triage(s, project, made, trends) if (made or trends) else 0
    hot = [o for o in made if (o.score or 0) >= 70]
    pipeline.event(s, project.id, f"News radar: {len(made)} fresh articles, {len(hot)} strong comment chances (PR CRM > Radar).",
                   "action" if hot else "info")
    return {"new": len(made), "triaged": n, "hot": len(hot)}


@job("pr_news_pitch")
def _pr_news_pitch(s, project, payload):
    from app import pr

    opp = s.get(Opportunity, payload["opportunity_id"])
    it = pr.news_pitch(s, project, opp) if opp and opp.project_id == project.id else None
    pipeline.event(s, project.id, "PR: expert-comment pitch drafted" if it else "PR: author found but no email", "action" if it else "warn")
    return {"item": bool(it)}


@job("check_links")
def _check_links(s, project, payload):
    """Link monitor: is each earned link still there, and is it dofollow?"""
    import httpx
    from bs4 import BeautifulSoup

    from app.auth import assert_public_url

    from app.linkaudit import analyse

    terms = project_cfg(project)["quality"]["relevance_terms"]
    q = select(EarnedLink).where(EarnedLink.project_id == project.id)
    if payload.get("link_id"):
        q = q.where(EarnedLink.id == payload["link_id"])
    if payload.get("credited_to"):
        q = q.where(EarnedLink.credited_to == payload["credited_to"])
    n = live = 0
    for el in s.scalars(q):
        n += 1
        a = analyse(el.source_url, project.domain, terms)
        el.audit, el.score, el.anchor, el.last_checked = a, a["score"], a["anchor"], utcnow()
        if a["live"]:
            live += 1
            el.status, el.dofollow = "live", a["dofollow"]
        elif el.status == "live":
            el.status = "lost"
            pipeline.event(s, project.id, f"Link lost: {el.source_url}", "warn")
        elif el.status == "pending":
            el.status = "not_found"
    pipeline.event(s, project.id, f"Link check: {live}/{n} live.", "info")
    return {"checked": n, "live": live}


@job("profile_kit")
def _profile_kit(s, project, payload):
    from app import ai

    project.brand_voice = {**(project.brand_voice or {}),
                           "profile_kit": ai.profile_kit(project.name, project.domain, project.brand_voice)}
    pipeline.event(s, project.id, "Profile kit ready (Link publishing tab).", "action")
    return {"ok": True}


# ---------------------------------------------------------------- launch kit (app/launch_engine.py)
@job("launch_autopilot")
def _launch_autopilot(s, project, payload):
    from app import launch_engine

    return launch_engine.autopilot(s, project)


@job("launch_seed")
def _launch_seed(s, project, payload):
    from app import launchkit

    n = launchkit.seed(s, project)
    pipeline.event(s, project.id, f"Launch Kit: {n} sites added to the checklist.", "action" if n else "info")
    return {"added": n}


@job("launch_keywords")
def _launch_keywords(s, project, payload):
    from app import launch_engine

    r = launch_engine.research_keywords(s, project)
    pipeline.event(s, project.id, f"Parasite keywords: {r.get('added', 0)} new ({r.get('serp_checked', 0)} SERP-checked).", "info")
    return r


@job("launch_write")
def _launch_write(s, project, payload):
    from app import launch_engine

    r = launch_engine.write_articles(s, project, payload.get("n"), payload.get("opportunity_id"))
    pipeline.event(s, project.id, f"Parasite articles: {r.get('written', 0)} written, {r.get('auto_publishing', 0)} publishing "
                   "automatically.", "action" if r.get("written") else "info")
    return r


@job("launch_niche")
def _launch_niche(s, project, payload):
    from app import launch_engine

    r = launch_engine.niche_finder(s, project)
    pipeline.event(s, project.id, r.get("error") or f"Niche finder: {r['added']} relevant sites from {r['sites_checked']} checked "
                   "(Launch Kit > Niche sites).", "warn" if r.get("error") else "action")
    return r


@job("launch_indexer")
def _launch_indexer(s, project, payload):
    from app import launch_engine

    return launch_engine.update_indexer(s, project)


@job("launch_index_check")
def _launch_index_check(s, project, payload):
    from app import launch_engine

    r = launch_engine.index_check(s, project)
    pipeline.event(s, project.id, r.get("error") or f"Index check: {r['indexed']}/{r['checked']} indexed.", "info")
    return r


@job("index_submit")
def _index_submit(s, project, payload):
    from app import indexers

    r = indexers.submit(s, project, payload.get("urls"), payload.get("only"))
    if r.get("submitted") or r.get("error"):
        per = ", ".join(f"{k}: {v}" for k, v in (r.get("per_provider") or {}).items())
        pipeline.event(s, project.id, (f"Indexer: sent {r['submitted']} URL(s) ({per}). " if r.get("submitted") else "")
                       + (r.get("error") or "Click Refresh results on the Indexer tab in a day or two."),
                       "warn" if r.get("error") else "action")
    return r


@job("index_refresh")
def _index_refresh(s, project, payload):
    from app import indexers

    r = indexers.refresh(s, project)
    pipeline.event(s, project.id, r.get("error") or f"Indexer: {r['indexed']} backlink(s) confirmed indexed so far.",
                   "warn" if r.get("error") else "info")
    return r


@job("launch_syndicate")
def _launch_syndicate(s, project, payload):
    from app import launch_engine

    return launch_engine.syndicate(s, project)


@job("launch_asset")
def _launch_asset(s, project, payload):
    from app import launch_engine

    r = launch_engine.draft_asset(s, project, payload.get("asset", ""))
    pipeline.event(s, project.id, f"Launch Kit: {r.get('created', 0)} draft(s) for {payload.get('asset')} ready in Link publishing.",
                   "action")
    return r


# ---------------------------------------------------------------- loop
def _fail_stale(s: Session) -> None:
    """Jobs left 'running' by a restart are marked failed (never re-run automatically)."""
    cutoff = utcnow() - timedelta(minutes=30)
    for j in s.scalars(select(Job).where(Job.status == "running", Job.updated_at < cutoff)):
        j.status = "failed"
        j.error = (j.error + "\ninterrupted (worker restart) - run it again from the dashboard").strip()
    s.commit()


def _claim(s: Session) -> Job | None:
    _fail_stale(s)
    q = (select(Job).where(Job.status == "queued", Job.run_at <= utcnow())
         .order_by(Job.run_at).limit(1))
    if engine.dialect.name == "postgresql":
        q = q.with_for_update(skip_locked=True)
    j = s.scalar(q)
    if j:
        j.status, j.attempts = "running", j.attempts + 1
        s.commit()
    return j


def run_one() -> bool:
    s = SessionLocal()
    try:
        j = _claim(s)
        if not j:
            return False
        handler = HANDLERS.get(j.type)
        if handler is None and j.attempts < 6:
            # an older worker still running during a deploy: hand the job back for the new one
            j.status, j.run_at, j.error = "queued", utcnow() + timedelta(minutes=2), f"waiting for a worker that knows {j.type}"
            s.commit()
            return True
        try:
            if handler is None:
                raise RuntimeError(f"No handler for job type {j.type}")
            project = s.get(Project, j.project_id) if j.project_id else None
            j.result = handler(s, project, j.payload or {}) or {}
            j.status, j.error = "done", ""
            s.commit()
        except Exception as e:  # noqa: BLE001
            s.rollback()
            j = s.get(Job, j.id)
            j.error = f"{e}\n{traceback.format_exc()[-2000:]}"
            if j.attempts < get_settings().job_max_attempts:
                j.status, j.run_at = "queued", utcnow() + timedelta(minutes=2 ** j.attempts)
            else:
                j.status = "failed"
                pipeline.event(s, j.project_id, f"Job {j.type} failed: {e}", "warn")
            s.commit()
            log.exception("job %s failed", j.type)
        return True
    finally:
        s.close()


def traffic_tick(s) -> int:
    """Traffic autopilot: projects with Social & Community auto_scan on get a scan every scan_every_min."""
    from app.modules import platform_cfg

    n = 0
    for p in s.scalars(select(Project)):
        sc = project_cfg(p).get("social", {})
        if "traffic" not in platform_cfg(p)["modules"] or not sc.get("auto_scan") or not (sc.get("queries") or sc.get("subreddits")):
            continue
        last = s.scalar(select(Job.created_at).where(Job.project_id == p.id, Job.type == "traffic_scan").order_by(Job.id.desc()).limit(1))
        if last is not None:
            last = last if last.tzinfo else last.replace(tzinfo=__import__("datetime").timezone.utc)
            if utcnow() - last < timedelta(minutes=int(sc.get("scan_every_min") or 120)):
                continue
        enqueue(s, "traffic_scan", p.id)
        n += 1
    return n


def pr_tick(s) -> int:
    """PR news watch: once a day for projects that switched it on."""
    from app import pr
    from app.modules import platform_cfg

    n = 0
    for p in s.scalars(select(Project)):
        ps = pr.settings(p)
        if not ps.get("news_watch") or not ps.get("topics"):  # radar switched on in PR CRM > News radar
            continue
        last = s.scalar(select(Job.created_at).where(Job.project_id == p.id, Job.type == "pr_news_watch").order_by(Job.id.desc()).limit(1))
        if last is not None and utcnow() - (last if last.tzinfo else last.replace(tzinfo=__import__("datetime").timezone.utc)) < timedelta(minutes=30):
            continue
        enqueue(s, "pr_news_watch", p.id)  # radar: free RSS every 30 min
        n += 1
    last = s.scalar(select(Job.created_at).where(Job.type == "pr_harvest").order_by(Job.id.desc()).limit(1))  # journalist harvester: every 2h
    if last is None or utcnow() - (last if last.tzinfo else last.replace(tzinfo=__import__("datetime").timezone.utc)) >= timedelta(hours=2):
        enqueue(s, "pr_harvest", None)
        n += 1
    for p in s.scalars(select(Project)):  # coverage watch: once a day for every website (free news search)
        last = s.scalar(select(Job.created_at).where(Job.project_id == p.id, Job.type == "pr_coverage_watch").order_by(Job.id.desc()).limit(1))
        if last is None or utcnow() - (last if last.tzinfo else last.replace(tzinfo=__import__("datetime").timezone.utc)) >= timedelta(hours=24):
            enqueue(s, "pr_coverage_watch", p.id)
            n += 1
    return n


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    load_plugins()
    init_db()
    log.info("worker started; handlers=%s", sorted(HANDLERS))
    last_tick = 0.0
    while True:
        if time.monotonic() - last_tick > 300:  # every 5 min: content autopilot (due batches, approved headlines)
            last_tick = time.monotonic()
            try:
                from app import content

                with SessionLocal() as s:
                    if content.tick(s, enqueue) + traffic_tick(s) + pr_tick(s):
                        s.commit()
            except Exception:  # noqa: BLE001
                log.exception("content tick failed")
        if not run_one():
            time.sleep(get_settings().worker_poll_seconds)




@job("pr_score")
def _pr_score(s, project, payload):
    from app import prcampaigns
    from app.models import PRCampaign, PRCampaignMember

    camp = s.get(PRCampaign, payload["campaign_id"])
    if not camp or camp.project_id != project.id:
        return {"skipped": True}
    q = select(PRCampaignMember).where(PRCampaignMember.campaign_id == camp.id)
    if not payload.get("all"):
        q = q.where(PRCampaignMember.score.is_(None))
    n = prcampaigns.score_members(s, camp, s.scalars(q.limit(400)).all())
    pipeline.event(s, project.id, f"PR campaign '{camp.name}': fit scored for {n} journalists.", "info")
    return {"scored": n}


@job("pr_factory_angles")
def _pr_factory_angles(s, project, payload):
    from app import prfactory
    made = prfactory.suggest_angles(s, project, payload["app"], int(payload.get("n") or 6))
    pipeline.event(s, project.id, f"Data-story factory: {len(made)} story angles from {payload['app']} data (PR CRM > Data stories).", "action")
    return {"angles": len(made)}


@job("pr_factory_build")
def _pr_factory_build(s, project, payload):
    from app import prfactory
    from app.models import PRStory
    st = s.get(PRStory, payload["story_id"])
    if not st or st.project_id != project.id:
        return {"skipped": True}
    prfactory.build_story(s, st)
    pipeline.event(s, project.id, f"Press release and data page ready: {st.title[:60]}", "action")
    return {"ok": True}


@job("pr_search_study")
def _pr_search_study(s, project, payload):
    from app import prfactory, prsearch, prtrends
    src = payload.get("source") or "trends"
    d = prtrends.study(payload["keywords"], payload.get("geo") or "US") if src == "trends" else prsearch.study(payload["keywords"])
    made = prfactory.suggest_angles(s, project, src, int(payload.get("n") or 6), d=d)
    for st in made:
        st.data = {**(st.data or {}), "source": f"{'Google Trends' if src == 'trends' else 'DataForSEO'}: " + ", ".join(payload["keywords"][:5])}
    pipeline.event(s, project.id, f"Search-demand study: {len(made)} story angles (PR CRM > Data stories).", "action")
    return {"angles": len(made)}


@job("pr_request_draft")
def _pr_request_draft(s, project, payload):
    from app import prrequests
    from app.models import Opportunity
    opp = s.get(Opportunity, payload["opportunity_id"])
    if not opp or opp.project_id != project.id or opp.kind != "pr_request":
        return {"skipped": True}
    prrequests.draft_answer(s, opp)
    return {"ok": True}


@job("pr_coverage_watch")
def _pr_coverage_watch(s, project, payload):
    from app import prcoverage
    res = prcoverage.detect(s, project)
    if res["wins"]:
        pipeline.event(s, project.id, f"PR coverage: {res['wins']} new piece(s) mention {project.name}"
                       + (f", {res['unlinked']} without a link (link request drafted in Relationships)" if res["unlinked"] else ""), "action")
    return res


@job("pr_harvest")
def _pr_harvest(s, project, payload):
    """Journalist harvester: scheduled sweep, or a pasted URL list (Scrapebox) when payload has urls."""
    from app import prharvest
    from app.models import PRHarvestSeen
    if payload.get("urls"):
        return prharvest.harvest_urls(s, [(u, payload.get("beat") or "") for u in payload["urls"]], "harvest_list",
                                      budget=int(payload.get("budget") or 60), extra_emails=payload.get("emails") or {})
    s.query(PRHarvestSeen).filter(PRHarvestSeen.created_at < utcnow() - timedelta(days=90)).delete()
    return prharvest.run(s)


if __name__ == "__main__":
    main()
