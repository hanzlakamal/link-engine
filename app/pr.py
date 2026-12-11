"""PR section engine: find the writers who cover your topics, turn your data / assets into stories, watch the news for
moments to comment, draft short personal pitches. A human approves every pitch; sending goes through the email engine
(`pr` mailbox pool, separate domain).

Per project settings["pr"]: topics, news_watch, research_app (e.g. cleanload), expertise (what we can comment on), spokesperson.
"""
from __future__ import annotations

import json
import re
import secrets
from urllib.parse import urljoin, urlparse

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Contact, ContentItem, Opportunity, PRStory, Project

SKIP = ("reddit.com", "quora.com", "youtube.com", "facebook.com", "x.com", "twitter.com", "linkedin.com", "instagram.com",
        "tiktok.com", "pinterest.com", "amazon.", "wikipedia.org", "apps.shopify.com", "github.com", "medium.com/tag")
UA = {"User-Agent": "Mozilla/5.0 (compatible; BuzzScoutsPR/1.0; research for press outreach)"}
DEFAULTS = {"topics": [], "news_watch": False, "research_app": "", "expertise": "", "spokesperson": ""}


def settings(project: Project) -> dict:
    return {**DEFAULTS, **((project.settings or {}).get("pr") or {})}


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower().removeprefix("www.")


# ------------------------------------------------------------------ articles + authors
def find_articles(c: httpx.Client, topic: str, recency: str = "m", n: int = 10) -> list[dict]:
    """Free first (Google + Bing News RSS); paid web search only if that finds nothing."""
    from app import prradar
    from app.traffic import _serp

    free = [a for a in prradar.fetch_news(c, topic, days={"d": 1, "w": 7}.get(recency, 30)) if "news.google.com" not in a["url"]
            and not any(x in a["url"] for x in SKIP)]
    if free:
        return [{"url": a["url"], "title": a["title"], "description": a.get("desc", ""), "date": a["published"].isoformat(), "topic": topic}
                for a in free[:n]]
    out = []
    for it in _serp(c, topic, recency):
        url = it.get("url") or ""
        if not url.startswith("http") or any(x in url for x in SKIP):
            continue
        out.append({"url": url, "title": it.get("title") or "", "description": it.get("description") or "", "date": it.get("timestamp") or "",
                    "topic": topic})
        if len(out) >= n:
            break
    return out


def _jsonld_authors(html: str) -> list[dict]:
    out = []
    for block in re.findall(r'<script[^>]+application/ld\+json[^>]*>([\s\S]*?)</script>', html, re.I):
        try:
            data = json.loads(block.strip())
        except ValueError:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            d = stack.pop()
            if isinstance(d, dict):
                if "@graph" in d:
                    stack.extend(d["@graph"] if isinstance(d["@graph"], list) else [d["@graph"]])
                a = d.get("author")
                for x in (a if isinstance(a, list) else [a] if a else []):
                    if isinstance(x, dict) and x.get("name"):
                        out.append({"name": str(x["name"]).strip(), "url": x.get("url") or (x.get("sameAs") if isinstance(x.get("sameAs"), str) else "")})
                    elif isinstance(x, str):
                        out.append({"name": x.strip(), "url": ""})
    return out


def extract_author(html: str, url: str) -> dict:
    """Author name, author page, outlet name and any e-mail addresses on an article page."""
    meta = lambda rx: (re.search(rx, html, re.I) or [None, ""])[1].strip()  # noqa: E731
    authors = _jsonld_authors(html)
    name = authors[0]["name"] if authors else (meta(r'<meta[^>]+name=["\']author["\'][^>]+content=["\']([^"\']+)')
                                               or meta(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']author["\']'))
    if name.startswith("http"):
        name = ""
    author_url = (authors[0]["url"] if authors and authors[0]["url"] else "") or meta(r'<a[^>]+rel=["\']author["\'][^>]+href=["\']([^"\']+)')
    outlet = (meta(r'<meta[^>]+property=["\']og:site_name["\'][^>]+content=["\']([^"\']+)')
              or meta(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:site_name["\']') or _host(url))
    emails = sorted(set(e.lower() for e in re.findall(r'mailto:([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})', html)))
    name = re.sub(r"\s+", " ", re.sub(r"^(by|written by)\s+", "", name, flags=re.I)).strip()[:120]
    return {"name": name, "author_url": urljoin(url, author_url) if author_url else "", "outlet": outlet[:120], "emails": emails}


def guess_emails(name: str, domain: str) -> list[str]:
    parts = [p for p in re.sub(r"[^a-z ]", "", name.lower()).split() if p]
    if len(parts) < 2 or not domain:
        return []
    f, l = parts[0], parts[-1]
    return [f"{f}.{l}@{domain}", f"{f}@{domain}", f"{f}{l}@{domain}", f"{f[0]}{l}@{domain}", f"{f[0]}.{l}@{domain}", f"{l}@{domain}"]


def verify(email: str) -> str:
    """MillionVerifier (key in Global settings): ok | catch_all | invalid | disposable | unknown | not_verified."""
    from app.config import get_settings

    key = get_settings().millionverifier_api_key
    if not key:
        return "not_verified"
    try:
        r = httpx.get("https://api.millionverifier.com/api/v3/", params={"api": key, "email": email, "timeout": 10}, timeout=25)
        return str(r.json().get("result") or "unknown").lower()
    except Exception:  # noqa: BLE001
        return "unknown"


def find_email(c: httpx.Client, author: dict, article_url: str) -> tuple[str, str]:
    """Best address + status: published address first, then verified patterns on the outlet's domain."""
    domain = _host(article_url)
    pages = [author.get("author_url")] if author.get("author_url") else []
    found = list(author.get("emails") or [])
    for pg in pages:
        try:
            r = c.get(pg, headers=UA)
            if r.status_code == 200:
                found += [e.lower() for e in re.findall(r'mailto:([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})', r.text)]
        except Exception:  # noqa: BLE001
            pass
    first = (author.get("name") or "").lower().split(" ")[0]
    personal = [e for e in dict.fromkeys(found) if first and first in e.split("@")[0]] or \
               [e for e in dict.fromkeys(found) if not re.match(r"(info|news|tips|press|editor|contact|hello|support)@", e)]
    for e in personal[:2]:
        st = verify(e)
        if st in ("ok", "catch_all", "not_verified"):
            return e, "published" if st != "catch_all" else "published_catch_all"
    for e in guess_emails(author.get("name", ""), domain):
        st = verify(e)
        if st == "ok":
            return e, "verified"
        if st == "catch_all":
            return guess_emails(author["name"], domain)[0], "catch_all_guess"  # server accepts all: best-pattern guess
        if st == "not_verified":
            return e, "unverified_guess"
    return "", "not_found"


def add_journalist(s: Session, project: Project, article: dict, author: dict, email: str, status: str, source: str = "finder") -> Contact | None:
    if not author.get("name"):
        return None
    domain = _host(article["url"])
    key = email or f"{author['name'].lower()}|{domain}"
    c = s.scalar(select(Contact).where(Contact.project_id == project.id, Contact.email == email)) if email else None
    if c is None:
        c = s.scalar(select(Contact).where(Contact.project_id == project.id, Contact.name == author["name"], Contact.domain == domain))
    arts = [{"url": article["url"], "title": article.get("title", ""), "date": article.get("date", ""), "topic": article.get("topic", "")}]
    if c is None:
        opp = s.scalar(select(Opportunity).where(Opportunity.project_id == project.id, Opportunity.kind == "pr_journalist", Opportunity.key == key[:250]))
        if opp is None:
            opp = Opportunity(project_id=project.id, kind="pr_journalist", key=key[:250], domain=domain, url=article["url"],
                              title=f"{author['name']} · {author.get('outlet') or domain}", score=60, reason=article.get("title", "")[:300],
                              data={"source": source})
            s.add(opp)
            s.flush()
        c = Contact(project_id=project.id, opportunity_id=opp.id, email=email, name=author["name"], domain=domain, source=source,
                    unsub_token=secrets.token_urlsafe(24),
                    data={"kind": "journalist", "outlet": author.get("outlet") or domain, "author_url": author.get("author_url", ""),
                          "email_status": status, "articles": arts})
        s.add(c)
    else:
        d = dict(c.data or {})
        known = {a["url"] for a in d.get("articles", [])}
        d["articles"] = (d.get("articles", []) + [a for a in arts if a["url"] not in known])[-8:]
        if email and not c.email:
            c.email, d["email_status"] = email, status
        c.data = d
    s.flush()
    from app import prcrm  # keep the shared media database in step
    prcrm.sync_contact(s, c)
    return c


def find_journalists(s: Session, project: Project, topics: list[str], per_topic: int = 8, max_new: int = 25) -> dict:
    out = {"articles": 0, "journalists": 0, "with_email": 0, "errors": []}
    with httpx.Client(timeout=25, follow_redirects=True) as c:
        for topic in topics:
            try:
                arts = find_articles(c, topic, "m", per_topic)
            except Exception as e:  # noqa: BLE001
                out["errors"].append(str(e)[:120])
                break
            for a in arts:
                if out["journalists"] >= max_new:
                    break
                out["articles"] += 1
                try:
                    r = c.get(a["url"], headers=UA)
                    if r.status_code >= 300:
                        continue
                    author = extract_author(r.text, a["url"])
                    if not author["name"]:
                        continue
                    email, st = find_email(c, author, a["url"])
                    if add_journalist(s, project, a, author, email, st):
                        out["journalists"] += 1
                        out["with_email"] += 1 if email else 0
                except Exception as e:  # noqa: BLE001
                    out["errors"].append(str(e)[:120])
    return out


# ------------------------------------------------------------------ stories
def research_story(s: Session, project: Project) -> PRStory:
    """Turn App Promoter's audit data into a data story (facts are numbers only; Claude suggests the angle)."""
    from app import ai
    from app.config import get_settings

    app_name = settings(project).get("research_app") or "cleanload"
    st = get_settings()
    r = httpx.get(st.outbound_url.rstrip("/") + f"/api/platform/research/{app_name}", headers={"x-platform-token": st.outbound_token}, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"App Promoter research: {r.status_code} {r.text[:120]}")
    d = r.json()
    top = ", ".join(f"{t['name']} {t['pct']}%" for t in d["top_trackers"][:6])
    facts = (f"Sample: {d['stores']} Shopify stores checked {d['period']['from']} to {d['period']['to']}.\n"
             f"- {d['pct_any_tracker']}% load at least one tracking script before the visitor makes any consent choice.\n"
             f"- {d['pct_ad_pixels']}% load advertising pixels or tag managers before consent.\n"
             f"- {d['pct_session_replay']}% load session-recording tools before consent.\n"
             f"- {d['pct_no_consent_tool']}% have no consent tool at all; {d['pct_tool_but_firing']}% have one but trackers still load before consent.\n"
             f"- Median {d['median_trackers']} pre-consent trackers per store (average {d['avg_trackers']}).\n"
             f"- Most common pre-consent trackers: {top}.\n"
             + "".join(f"- {c['country']}: {c['pct_any_tracker']}% of {c['stores']} stores.\n" for c in d["by_country"])
             + f"Method: {d['method']}\nSample note: {d['sample_note']}")
    sug = ai.complete_json(f"Brand: {project.name} ({project.domain}).\nResearch facts:\n{facts}\n\nSuggest the strongest press angle.",
                           {"headline": "str", "angle": "str"},
                           system="You are a senior PR strategist. Suggest one news headline a journalist would actually run and the angle in 2 "
                                  "sentences, using ONLY the facts given (no new numbers). Be precise about the sample (Shopify stores in our "
                                  "dataset, not all stores).", max_tokens=3000)
    story = PRStory(project_id=project.id, kind="data", title=(sug.get("headline") or "Data study")[:300], angle=sug.get("angle") or "",
                    facts=facts, status="active")
    s.add(story)
    return story


# ------------------------------------------------------------------ pitches
PITCH_FIELDS = {"subject": "str", "body": "str"}


def draft_pitch(s: Session, project: Project, contact: Contact, story: PRStory) -> ContentItem:
    from app import ai
    from app.config import project_cfg

    cfg = project_cfg(project)
    snd, prs = cfg["sender"], settings(project)
    arts = (contact.data or {}).get("articles", [])
    recent = "\n".join(f"- {a.get('title') or a['url']} ({a['url']})" for a in arts[-3:]) or "- (none known)"
    first = (contact.name or "").split(" ")[0] or "there"
    prompt = (f"Write a press pitch email to {contact.name} ({(contact.data or {}).get('outlet', contact.domain)}).\n"
              f"Their recent articles:\n{recent}\n\nStory ({story.kind}): {story.title}\nAngle: {story.angle}\nFacts (use only these):\n{story.facts}\n"
              + (f"Asset: {story.asset_url}\n" if story.asset_url else "")
              + f"\nBrand: {project.name} ({project.domain}). What we can comment on: {prs.get('expertise') or 'our product area'}.\n"
              f"Spokesperson / signature: {prs.get('spokesperson') or snd.get('name') or project.name}, {snd.get('title') or ''}.\n")
    system = ("You write pitches that busy journalists actually answer. Rules: 4-6 short sentences, plain text. Open by referencing "
              f"one of THEIR recent articles specifically (Hi {first}, ...). Give the single most striking fact. Offer the full data, an "
              "exclusive first look, or a quote, whichever fits. No hype words, no 'I hope this finds you well', no attachments, no "
              "fake familiarity, no claims beyond the facts. Subject: specific and under 9 words, no clickbait. Sign with the "
              "spokesperson name only.")
    out = ai.complete_json(prompt, PITCH_FIELDS, system=system, max_tokens=4000)
    item = ContentItem(project_id=project.id, opportunity_id=contact.opportunity_id, contact_id=contact.id, channel="outreach_email",
                       content_type="pitch", title=(out.get("subject") or story.title)[:300], body=out.get("body") or "",
                       status="pending_approval", data={"story_id": story.id, "step": 1, "pr": True})
    s.add(item)
    return item


# ------------------------------------------------------------------ news watch
def news_watch(s: Session, project: Project, per_topic: int = 6) -> dict:
    """Fresh articles (past day) on the project's topics: chances to offer expert comment."""
    out = {"new": 0, "errors": []}
    with httpx.Client(timeout=25, follow_redirects=True) as c:
        for topic in settings(project).get("topics") or []:
            try:
                arts = find_articles(c, topic, "d", per_topic)
            except Exception as e:  # noqa: BLE001
                out["errors"].append(str(e)[:120])
                break
            for a in arts:
                key = a["url"][:250]
                if s.scalar(select(Opportunity.id).where(Opportunity.project_id == project.id, Opportunity.kind == "pr_news", Opportunity.key == key)):
                    continue
                s.add(Opportunity(project_id=project.id, kind="pr_news", key=key, url=a["url"], domain=_host(a["url"]),
                                  title=a["title"][:300] or a["url"], reason=a["description"][:400], score=50, data={"topic": topic}))
                out["new"] += 1
    return out


def news_pitch(s: Session, project: Project, opp: Opportunity) -> ContentItem | None:
    """Expert-comment pitch to the author of a fresh article."""
    with httpx.Client(timeout=25, follow_redirects=True) as c:
        r = c.get(opp.url, headers=UA)
        if r.status_code >= 300:
            raise RuntimeError(f"article {r.status_code}")
        author = extract_author(r.text, opp.url)
        if not author["name"]:
            raise RuntimeError("no author found on the article")
        email, st = find_email(c, author, opp.url)
        contact = add_journalist(s, project, {"url": opp.url, "title": opp.title, "topic": (opp.data or {}).get("topic", "")}, author,
                                 email, st, source="news")
    s.flush()
    story = PRStory(project_id=project.id, kind="reactive", title=f"Expert comment: {opp.title}"[:300],
                    angle=f"React to this article ({opp.url}) with a useful expert view the writer can quote or use in a follow-up.",
                    facts=(settings(project).get("expertise") or "") + "\n" + (opp.reason or ""), asset_url="", status="active")
    s.add(story)
    s.flush()
    opp.status = "in_progress"
    return draft_pitch(s, project, contact, story) if contact and contact.email else None
