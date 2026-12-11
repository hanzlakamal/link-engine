"""Newsjacking radar: free news RSS (Bing News + Google News) and Google trending searches, every 30 min per project topic;
AI triage scores the comment opportunity and drafts a ready quote so we can react within the hour."""
from __future__ import annotations

import html
import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, urlparse

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Opportunity, Project

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"}
MAX_AGE_H = 48
# Outlet feeds checked to work from a server (Guardian, USA Today, People, Metro, Reddit block automated reads).
DEFAULT_FEEDS = {
    "BBC News": "https://feeds.bbci.co.uk/news/rss.xml", "BBC Business": "https://feeds.bbci.co.uk/news/business/rss.xml",
    "NYT": "https://rss.nytimes.com/services/xml/rss/nyt/HomePage.xml", "NYT Style": "https://rss.nytimes.com/services/xml/rss/nyt/FashionandStyle.xml",
    "NYT Business": "https://rss.nytimes.com/services/xml/rss/nyt/Business.xml", "Daily Mail": "https://www.dailymail.co.uk/articles.rss",
    "The Sun": "https://www.thesun.co.uk/feed/", "Mirror": "https://www.mirror.co.uk/?service=rss", "Evening Standard": "https://www.standard.co.uk/rss",
    "Sky News": "https://feeds.skynews.com/feeds/rss/home.xml", "Business Insider": "https://feeds.businessinsider.com/custom/all",
    "Forbes": "https://www.forbes.com/innovation/feed2", "CNBC": "https://www.cnbc.com/id/100003114/device/rss/rss.html",
    "Fox News": "https://moxie.foxnews.com/google-publisher/latest.xml", "NBC News": "https://feeds.nbcnews.com/nbcnews/public/news",
    "CBS News": "https://www.cbsnews.com/latest/rss/main", "Refinery29": "https://www.refinery29.com/en-us/rss.xml", "Vogue": "https://www.vogue.com/feed/rss",
    "Good Housekeeping": "https://www.goodhousekeeping.com/rss/all.xml/", "House Beautiful": "https://www.housebeautiful.com/rss/all.xml/",
    "TechCrunch": "https://techcrunch.com/feed/", "The Verge": "https://www.theverge.com/rss/index.xml", "Mashable": "https://mashable.com/feeds/rss/all",
    "Retail Dive": "https://www.retaildive.com/feeds/news/", "Retail Gazette": "https://www.retailgazette.co.uk/feed/", "Modern Retail": "https://www.modernretail.co/feed/",
}
# Big non-news websites (lifestyle, home, business, tech, music) that quote experts and give strong links.
BIG_SITES = {
    'Lifehacker': 'https://lifehacker.com/feed/rss',
    'Apartment Therapy': 'https://www.apartmenttherapy.com/main.rss',
    'Bustle': 'https://www.bustle.com/rss',
    'Entrepreneur': 'https://www.entrepreneur.com/latest.rss',
    'Inc': 'https://www.inc.com/rss/',
    'Fast Company': 'https://www.fastcompany.com/latest/rss',
    'Wired': 'https://www.wired.com/feed/rss',
    'Engadget': 'https://www.engadget.com/rss.xml',
    'Taste of Home': 'https://www.tasteofhome.com/feed/',
    'Cosmopolitan': 'https://www.cosmopolitan.com/rss/all.xml/',
    'Elle': 'https://www.elle.com/rss/all.xml/',
    'Esquire': 'https://www.esquire.com/rss/all.xml/',
    'Country Living': 'https://www.countryliving.com/rss/all.xml/',
    'Elle Decor': 'https://www.elledecor.com/rss/all.xml/',
    'Town & Country': 'https://www.townandcountrymag.com/rss/all.xml/',
    'Popular Mechanics': 'https://www.popularmechanics.com/rss/all.xml/',
    'Prevention': 'https://www.prevention.com/rss/all.xml/',
    'Delish': 'https://www.delish.com/rss/all.xml/',
    'HubSpot Blog': 'https://blog.hubspot.com/marketing/rss.xml',
    'Zapier Blog': 'https://zapier.com/blog/feeds/latest/',
    'Glamour': 'https://www.glamour.com/feed/rss',
    'GQ': 'https://www.gq.com/feed/rss',
    'Bon Appetit': 'https://www.bonappetit.com/feed/rss',
    'Architectural Digest': 'https://www.architecturaldigest.com/feed/rss',
    'Conde Nast Traveler': 'https://www.cntraveler.com/feed/rss',
    'Wired UK': 'https://www.wired.co.uk/feed/rss',
    'Hello Magazine': 'https://www.hellomagazine.com/rss',
    'Marie Claire UK': 'https://www.marieclaire.co.uk/feed',
    'Ideal Home': 'https://www.idealhome.co.uk/feed',
    'Homes & Gardens': 'https://www.homesandgardens.com/feeds/all',
    'Livingetc': 'https://www.livingetc.com/feeds/all',
    "Tom's Guide": 'https://www.tomsguide.com/feeds/all',
    'TechRadar': 'https://www.techradar.com/rss',
    'Woman & Home': 'https://www.womanandhome.com/feeds/all',
    'Rolling Stone': 'https://www.rollingstone.com/feed/',
    'Billboard': 'https://www.billboard.com/feed/',
    'Variety': 'https://variety.com/feed/',
    'Pitchfork': 'https://pitchfork.com/feed/feed-news/rss',
    'Huffington Post UK': 'https://www.huffingtonpost.co.uk/feeds/index.xml',
}
NEWS_CHANNELS = set(DEFAULT_FEEDS) | {"Bing News", "Google News", "GDELT"}
DEFAULT_FEEDS.update(BIG_SITES)


def _tag(block: str, name: str) -> str:
    m = re.search(rf"<{name}[^>]*>(.*?)</{name}>", block, re.S)
    return html.unescape(re.sub(r"<!\[CDATA\[|\]\]>", "", m.group(1))).strip() if m else ""


def _when(s: str) -> datetime | None:
    try:
        d = parsedate_to_datetime(s)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _iso(s: str) -> datetime | None:
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def parse_rss(xml: str, source: str) -> list[dict]:
    out = []
    for it in re.findall(r"<entry[ >](.*?)</entry>", xml, re.S):  # Atom
        lk = re.search(r'<link[^>]*href="([^"]+)"', it)
        out.append({"url": lk.group(1) if lk else "", "title": re.sub(r"<[^>]+>", "", _tag(it, "title")),
                    "published": _iso(_tag(it, "published") or _tag(it, "updated")),
                    "source": urlparse(lk.group(1)).netloc.removeprefix("www.") if lk else source,
                    "desc": re.sub(r"<[^>]+>", "", _tag(it, "summary") or _tag(it, "content"))[:400]})
    for it in re.findall(r"<item>(.*?)</item>", xml, re.S):
        link = _tag(it, "link")
        if source == "bing":
            link = parse_qs(urlparse(link).query).get("url", [link])[0]
        title = re.sub(r"<[^>]+>", "", _tag(it, "title"))
        pub = _when(_tag(it, "pubDate"))
        src = re.search(r'<source[^>]*url="([^"]+)"', it)
        by = _tag(it, "dc:creator") or _tag(it, "author")
        by = re.sub(r"^\S+@\S+\s*\(?|\)$", "", re.sub(r"<[^>]+>", "", by)).strip()
        out.append({"url": link, "title": title, "published": pub, "author": by[:120],
                    "source": (urlparse(src.group(1)).netloc if src else urlparse(link).netloc).removeprefix("www."),
                    "desc": re.sub(r"<[^>]+>", "", _tag(it, "description"))[:400]})
    return out


def gdelt(c: httpx.Client, topic: str) -> list[dict]:
    """GDELT global news index: free, one request per 5 seconds."""
    r = c.get("https://api.gdeltproject.org/api/v2/doc/doc", params={"query": f'"{topic}" sourcelang:english', "mode": "artlist",
                                                                     "maxrecords": 15, "format": "json", "timespan": "2d"})
    if r.status_code != 200 or not r.text.strip().startswith("{"):
        return []
    out = []
    for x in r.json().get("articles", []):
        try:
            pub = datetime.strptime(x.get("seendate", ""), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        out.append({"url": x.get("url", ""), "title": x.get("title", ""), "published": pub, "source": x.get("domain", ""), "desc": "", "channel": "GDELT"})
    return out


def outlet_items(c: httpx.Client, feeds: dict, health: dict | None = None) -> list[dict]:
    """All recent items from the watched outlet feeds (matched to topics later). health[url] = worked?"""
    from concurrent.futures import ThreadPoolExecutor

    def one(kv):
        name, url = kv
        try:
            r = c.get(url, timeout=15)
            items = [{**i, "channel": name} for i in parse_rss(r.text, name)] if r.status_code == 200 else []
        except httpx.HTTPError:
            items = []
        if health is not None:
            health[url] = bool(items)
        return items
    with ThreadPoolExecutor(8) as ex:
        return [i for lst in ex.map(one, feeds.items()) for i in lst]


def matches(item: dict, topic: str) -> bool:
    words = [w for w in re.findall(r"\w+", topic.lower()) if len(w) > 2]
    text = (item["title"] + " " + item.get("desc", "")).lower()
    return bool(words) and all(re.search(rf"\b{re.escape(w)}", text) for w in words)


def fetch_news(c: httpx.Client, topic: str, country: str = "US", days: int = 2) -> list[dict]:
    items = []
    try:
        r = c.get("https://www.bing.com/news/search", params={"q": topic, "format": "rss", "qft": 'interval="%s"' % ("7" if days <= 1 else "8" if days <= 7 else "9")})
        if r.status_code == 200:
            items += [{**i, "channel": "Bing News"} for i in parse_rss(r.text, "bing")]
    except httpx.HTTPError:
        pass
    try:
        r = c.get("https://news.google.com/rss/search", params={"q": f"{topic} when:{days}d", "hl": "en-US", "gl": country, "ceid": f"{country}:en"})
        if r.status_code == 200:
            items += [{**i, "channel": "Google News"} for i in parse_rss(r.text, "google")]
    except httpx.HTTPError:
        pass
    return dedupe(items, topic, max(MAX_AGE_H, days * 24))


def dedupe(items: list[dict], topic: str, max_age_h: int = MAX_AGE_H) -> list[dict]:
    now = datetime.now(timezone.utc)
    fresh = [i for i in items if i["published"] and now - i["published"] <= timedelta(hours=max_age_h) and i["title"] and i["url"]]
    seen, out = set(), []
    for i in sorted(fresh, key=lambda x: x["published"], reverse=True):
        k = re.sub(r"\W+", " ", i["title"].lower())[:80]
        if k not in seen:
            seen.add(k)
            out.append({**i, "topic": topic})
    return out


def trending(c: httpx.Client, geo: str = "US") -> list[dict]:
    r = c.get("https://trends.google.com/trending/rss", params={"geo": geo})
    if r.status_code != 200:
        return []
    out = []
    for it in re.findall(r"<item>(.*?)</item>", r.text, re.S):
        news = re.findall(r"<ht:news_item_title>(.*?)</ht:news_item_title>", it)
        out.append({"term": _tag(it, "title"), "traffic": _tag(it, "ht:approx_traffic"), "headlines": [html.unescape(n) for n in news[:3]],
                    "published": _when(_tag(it, "pubDate"))})
    return out


def feeds_for(project: Project, s: Session | None = None) -> dict:
    from app import pr
    ps = pr.settings(project)
    from app import prsites
    if s is not None and ps.get("radar_default_feeds") is not False:
        from app.prharvest import live_feeds
        feeds = live_feeds(s)  # built-ins (with moved feeds re-pointed) + auto-discovered big sites
    else:
        feeds = {} if ps.get("radar_default_feeds") is False else dict(DEFAULT_FEEDS)
    for line in ps.get("radar_feeds") or []:
        line = line.strip()
        if line.startswith("http"):
            feeds[urlparse(line).netloc.removeprefix("www.")] = line
    return feeds


def scan(s: Session, project: Project, topics: list[str], use_gdelt: bool = True) -> list[Opportunity]:
    import time

    from app import prsites
    made = []
    with httpx.Client(timeout=20, follow_redirects=True, headers=UA) as c:
        outlets = outlet_items(c, feeds_for(project, s)) if topics else []
        for n, t in enumerate(topics[:15]):
            found = fetch_news(c, t) + [i for i in outlets if matches(i, t)]
            if use_gdelt and n < 6:
                if n:
                    time.sleep(5.5)
                try:
                    found += gdelt(c, t)
                except httpx.HTTPError:
                    pass
            for a in dedupe(found, t)[:12]:
                key = ("u:" + a["url"])[:250]
                tkey = ("t:" + re.sub(r"\W+", " ", a["title"].lower()))[:250]
                if s.scalar(select(Opportunity.id).where(Opportunity.project_id == project.id, Opportunity.kind == "pr_news",
                                                         Opportunity.key.in_((key, tkey)))):
                    continue
                o = Opportunity(project_id=project.id, kind="pr_news", key=key, url=a["url"], domain=a["source"], title=a["title"][:300],
                                reason=a["desc"], score=0, status="new",
                                data={"topic": t, "published": a["published"].isoformat(), "source": a["source"], "channel": a.get("channel", ""),
                                      "triage": "pending"})
                s.add(o)
                made.append(o)
                ol = prsites.note_outlet(s, a["source"], a.get("channel", ""), "news" if a.get("channel") in NEWS_CHANNELS else "")
                if ol:
                    o.data = {**o.data, "rank": ol.rank, "tier": prsites.tier(ol.rank)}
        try:
            prsites.auto_watch(s, c)
        except Exception:  # noqa: BLE001
            pass
        try:
            trends = trending(c)
        except httpx.HTTPError:
            trends = []
    s.flush()
    return made, trends


TRIAGE_FIELDS = {"items": {"id": "str", "score": "str", "urgency": "str", "angle": "str", "quote": "str", "beats": "list"}}
TREND_FIELDS = {"matches": {"term": "str", "angle": "str", "quote": "str", "score": "str", "beats": "list"}}


def triage(s: Session, project: Project, opps: list[Opportunity], trends: list[dict]) -> int:
    from app import ai, pr
    prs = pr.settings(project)
    who = f"{prs.get('spokesperson') or project.name}, expert on: {prs.get('expertise') or project.niche or ''}. Quote bank:\n{prs.get('quote_bank') or '-'}"
    system = ("You run a newsjacking desk. For each news item decide if our expert can add a genuinely useful comment a journalist would "
              "quote in a follow-up or update. Be strict: a shared keyword is not a fit (a music album called 'First Dance' is not a wedding story; celebrity gossip is weak unless our expert adds real insight). score 0-100 (80+ = clear, timely fit; under 40 = not our area). urgency: now | today | "
              "this week. angle: one sentence on what we add. quote: 2-3 quotable sentences in the expert's voice, practical, no invented "
              "statistics. beats: 2-4 journalist beats that cover this.")
    n = 0
    for i in range(0, len(opps), 15):
        batch = opps[i:i + 15]
        items = "\n".join(f"id={o.id}: {o.title} ({o.domain}) - {o.reason[:200]}" for o in batch)
        out = ai.complete_json(f"Our expert: {who}\n\nNews:\n{items}", TRIAGE_FIELDS, system=system, max_tokens=6000)
        by = {str(o.id): o for o in batch}
        for it in out.get("items", []):
            o = by.get(str(it.get("id", "")).replace("id=", ""))
            if not o:
                continue
            try:
                o.score = max(0.0, min(100.0, float(it.get("score"))))
            except (TypeError, ValueError):
                o.score = 0
            o.data = {**(o.data or {}), "triage": "done", "urgency": it.get("urgency", ""), "angle": it.get("angle", ""),
                      "quote": it.get("quote", ""), "beats": [b.lower() for b in it.get("beats", [])][:4]}
            if o.score < 40:
                o.status = "rejected"  # not our area: kept for dedupe, hidden from the radar
            n += 1
    if trends:
        out = ai.complete_json(
            f"Our expert: {who}\n\nGoogle trending searches right now:\n" + "\n".join(f"- {t['term']} ({t['traffic']} searches): {'; '.join(t['headlines'])}" for t in trends[:20]),
            TREND_FIELDS, system="Pick ONLY trending searches where our expert can credibly comment (often none). Same fields as a news "
                                 "item: angle, quote, score 0-100, beats. Return an empty list if nothing fits.", max_tokens=3000)
        for m in out.get("matches", []):
            try:
                sc = float(m.get("score"))
            except (TypeError, ValueError):
                continue
            key = ("trend:" + m.get("term", "").lower())[:250]
            if sc < 60 or s.scalar(select(Opportunity.id).where(Opportunity.project_id == project.id, Opportunity.kind == "pr_news", Opportunity.key == key)):
                continue
            t = next((x for x in trends if x["term"].lower() == m.get("term", "").lower()), {})
            s.add(Opportunity(project_id=project.id, kind="pr_news", key=key, title=f"Trending: {m.get('term')}"[:300], domain="Google Trends",
                              reason="; ".join(t.get("headlines", [])), score=sc, status="new",
                              data={"trending": True, "traffic": t.get("traffic", ""), "published": (t.get("published") or datetime.now(timezone.utc)).isoformat(),
                                    "triage": "done", "urgency": "now", "angle": m.get("angle", ""), "quote": m.get("quote", ""),
                                    "beats": [b.lower() for b in m.get("beats", [])][:4], "topic": "trending"}))
            n += 1
    return n
