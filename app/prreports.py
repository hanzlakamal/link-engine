"""Client-ready PR report for one website and period: headline numbers vs the previous period, coverage over time, outreach
funnel, site-size mix, top outlets, campaigns, requests and radar. All aggregate queries, so it stays fast at scale."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import prcampaigns, prsites
from app.models import EarnedLink, Opportunity, PRActivity, PRCampaign, PROutlet, PRRelation


def _host(url: str) -> str:
    try:
        return url.split("/")[2].lower().removeprefix("www.")
    except IndexError:
        return ""


def _activity(s: Session, pid: int, start: datetime, end: datetime) -> dict:
    out = {}
    for kind, n, people in s.execute(select(PRActivity.kind, func.count(), func.count(func.distinct(PRActivity.journalist_id)))
                                     .where(PRActivity.project_id == pid, PRActivity.created_at >= start, PRActivity.created_at < end,
                                            PRActivity.kind.in_(("email_out", "reply", "coverage")))
                                     .group_by(PRActivity.kind)):
        out[kind] = {"n": n, "people": people}
    return out


def _coverage(s: Session, pid: int, start: datetime, end: datetime) -> list[EarnedLink]:
    return s.scalars(select(EarnedLink).where(EarnedLink.project_id == pid, EarnedLink.kind == "pr_coverage", EarnedLink.created_at >= start,
                                              EarnedLink.created_at < end).order_by(EarnedLink.created_at.desc())).all()


def _headline(s: Session, pid: int, start: datetime, end: datetime, ranks: dict) -> dict:
    act, cov = _activity(s, pid, start, end), _coverage(s, pid, start, end)
    sent = act.get("email_out", {}).get("people", 0)
    replied = act.get("reply", {}).get("people", 0)
    big = sum(1 for c in cov if (ranks.get(_host(c.source_url)) or 10**9) <= 10_000)
    return {"coverage": len(cov), "links": sum(1 for c in cov if c.status == "live"), "dofollow": sum(1 for c in cov if c.status == "live" and c.dofollow),
            "big": big, "pitched": sent, "replied": replied, "reply_rate": round(100 * replied / sent) if sent else 0,
            "emails": act.get("email_out", {}).get("n", 0)}


def delta(cur: int, prev: int) -> str:
    if not prev:
        return "new" if cur else ""
    d = round(100 * (cur - prev) / prev)
    return f"{'+' if d >= 0 else ''}{d}%"


def build(s: Session, pid: int, start: datetime, end: datetime) -> dict:
    span = end - start
    cov = _coverage(s, pid, start, end)
    hosts = {_host(c.source_url) for c in cov}
    outlets = {o.domain: o for o in s.scalars(select(PROutlet).where(PROutlet.domain.in_(hosts)))} if hosts else {}
    ranks = {d: o.rank for d, o in outlets.items() if o.rank}
    for h in hosts - set(ranks):
        r = prsites.rank(h)
        if r:
            ranks[h] = r
    prev_cov = _coverage(s, pid, start - span, start)
    prev_ranks = dict(ranks)
    for h in {_host(c.source_url) for c in prev_cov} - set(prev_ranks):
        o = s.scalar(select(PROutlet).where(PROutlet.domain == h))
        if o and o.rank:
            prev_ranks[h] = o.rank
    cur, prev = _headline(s, pid, start, end, ranks), _headline(s, pid, start - span, start, prev_ranks)

    # coverage over time: weekly buckets up to ~16, else monthly
    weekly = span.days <= 120
    step = timedelta(days=7 if weekly else 30)
    buckets = []
    t = start
    while t < end:
        buckets.append({"label": t.strftime("%d %b" if weekly else "%b %Y"), "start": t, "n": 0, "links": 0})
        t += step
    for c in cov:
        ca = c.created_at if c.created_at.tzinfo else c.created_at.replace(tzinfo=start.tzinfo)
        i = min(len(buckets) - 1, int((ca - start) / step))
        buckets[i]["n"] += 1
        buckets[i]["links"] += 1 if c.status == "live" else 0

    tiers = {k: 0 for k in ["Mega", "Major", "Large", "Mid", "Smaller sites"]}
    for c in cov:
        tiers[prsites.tier(ranks.get(_host(c.source_url))) or "Smaller sites"] += 1
    top = {}
    for c in cov:
        h = _host(c.source_url)
        top.setdefault(h, {"domain": h, "name": outlets[h].name if h in outlets else h, "rank": ranks.get(h), "n": 0, "links": 0})
        top[h]["n"] += 1
        top[h]["links"] += 1 if c.status == "live" else 0
    top_outlets = sorted(top.values(), key=lambda x: (x["rank"] or 10**9, -x["n"]))[:12]

    camps = s.scalars(select(PRCampaign).where(PRCampaign.project_id == pid).order_by(PRCampaign.id.desc()).limit(20)).all()
    cst = prcampaigns.stats(s, [c.id for c in camps])
    camps = [(c, cst[c.id]) for c in camps if cst[c.id]["sent"] or c.created_at >= start]

    reqs = dict(s.execute(select(Opportunity.status, func.count()).where(Opportunity.project_id == pid, Opportunity.kind == "pr_request",
                                                                         Opportunity.created_at >= start, Opportunity.created_at < end).group_by(Opportunity.status)).all())
    radar = dict(s.execute(select(Opportunity.status, func.count()).where(Opportunity.project_id == pid, Opportunity.kind == "pr_news",
                                                                          Opportunity.created_at >= start, Opportunity.created_at < end).group_by(Opportunity.status)).all())
    warm = s.scalar(select(func.count()).select_from(PRRelation).where(PRRelation.project_id == pid, PRRelation.warm.is_(True))) or 0

    act = _activity(s, pid, start, end)
    funnel = [("Journalists pitched", cur["pitched"]), ("Replied", cur["replied"]),
              ("Covered us", act.get("coverage", {}).get("people", 0)), ("Warm relationships", warm)]
    acts = {a.url: a for a in s.scalars(select(PRActivity).where(PRActivity.kind == "coverage", PRActivity.project_id == pid,
                                                                  PRActivity.url.in_([c.source_url for c in cov])))} if cov else {}
    return {"cur": cur, "prev": prev, "delta": {k: delta(cur[k], prev[k]) for k in cur}, "buckets": buckets, "bmax": max([b["n"] for b in buckets] + [1]),
            "tiers": list(tiers.items()), "tmax": max(list(tiers.values()) + [1]), "top_outlets": top_outlets, "camps": camps,
            "requests": {"seen": sum(reqs.values()), "answered": reqs.get("done", 0)},
            "radar": {"seen": sum(radar.values()), "acted": radar.get("in_progress", 0) + radar.get("done", 0)},
            "funnel": funnel, "fmax": max([n for _, n in funnel] + [1]), "coverage": cov, "ranks": ranks, "acts": acts, "host": _host,
            "tier": prsites.tier, "weekly": weekly}
