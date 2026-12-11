"""Journalist Harvester: builds the media database from articles, for free.

Sources: every outlet / big-site feed item (last 48h), Google + Bing News for every project topic and a set of broad beats,
and URL lists pasted in (e.g. from Scrapebox). For each article: writer name, author page, X / LinkedIn / Muck Rack, outlet,
beat, article history. Emails: (1) published on the article / author page, (2) the outlet's learned pattern (learned from one
verified address, then reused for every writer there), (3) verified pattern guesses (MillionVerifier) for valuable writers,
within a per-run budget. Unverified guesses are stored but never sent to.
"""
from __future__ import annotations

import hashlib
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import prcrm
from app.models import PRHarvestSeen, PRJournalist, PROutlet, Project

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"}
BEATS = ["wedding", "weddings planning", "music industry", "home and garden", "interior design", "pest control", "fashion", "streetwear",
         "ecommerce", "shopify", "small business", "lifestyle", "parenting", "travel", "food and drink", "health and wellness",
         "personal finance", "technology", "beauty", "home improvement", "events", "sleep", "bedding"]
SENDABLE = {"ok", "valid", "verified", "published", "published_catch_all", "pattern", "catch_all_guess", "unknown", "imported"}
NOT_SENDABLE = {"unverified_guess", "invalid", "disposable", "not_found", "guess"}
PATTERNS = {"first.last": "{f}.{l}", "first": "{f}", "firstlast": "{f}{l}", "flast": "{fi}{l}", "f.last": "{fi}.{l}", "last": "{l}",
            "first_last": "{f}_{l}", "first-last": "{f}-{l}"}
VERIFY_BUDGET = 40  # MillionVerifier checks per run
SOCIAL = {"twitter": re.compile(r'https?://(?:www\.)?(?:twitter|x)\.com/([A-Za-z0-9_]{2,15})(?=["/?\s])'),
          "linkedin": re.compile(r'https?://(?:[a-z]{2,3}\.)?linkedin\.com/in/[A-Za-z0-9_%-]+'),
          "muckrack": re.compile(r'https?://(?:www\.)?muckrack\.com/[A-Za-z0-9_-]+')}
BAD_NAMES = re.compile(r"(staff|editor|editorial|team|desk|news|admin|contributor|guest|reporter|writer|press|agency|reuters|associated press|ap\b|afp)", re.I)


def sendable(status: str) -> bool:
    return (status or "unknown") not in NOT_SENDABLE


def _key(url: str) -> str:
    return hashlib.sha1(url.split("#")[0].split("?")[0].encode()).hexdigest()


def _parts(name: str) -> tuple[str, str] | None:
    p = [x for x in re.sub(r"[^a-z ]", "", name.lower()).split() if x]
    return (p[0], p[-1]) if len(p) >= 2 else None


def apply_pattern(pattern: str, name: str, domain: str) -> str:
    pr = _parts(name)
    if not pr or pattern not in PATTERNS:
        return ""
    f, l = pr
    return PATTERNS[pattern].format(f=f, l=l, fi=f[0]) + "@" + domain


def learn_pattern(email: str, name: str) -> str:
    pr = _parts(name)
    if not pr or "@" not in email:
        return ""
    local = email.split("@")[0].lower()
    f, l = pr
    return next((k for k, v in PATTERNS.items() if v.format(f=f, l=l, fi=f[0]) == local), "")


def mail_domain(outlet: PROutlet | None, url: str) -> str:
    if outlet and (outlet.data or {}).get("email_domain"):
        return outlet.data["email_domain"]
    host = urlparse(url).netloc.lower().removeprefix("www.")
    parts = host.split(".")
    if len(parts) > 2 and len(parts[-1]) == 2 and parts[-2] in ("co", "com", "org", "net", "ac"):  # bbc.co.uk
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


# ------------------------------------------------------------------ fetch + parse (threads, no DB)
def parse_article(url: str, c: httpx.Client) -> dict | None:
    from app import pr
    try:
        r = c.get(url, timeout=15)
    except httpx.HTTPError:
        return None
    if r.status_code != 200 or "html" not in r.headers.get("content-type", ""):
        return None
    html, real = r.text[:600_000], str(r.url)
    au = pr.extract_author(html, real)
    name = au.get("name") or ""
    if not name or BAD_NAMES.search(name) or len(name.split()) > 4 or not _parts(name):
        return None
    title = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)', html, re.I)
    date = re.search(r'"datePublished"\s*:\s*"([^"]+)"', html)
    out = {"url": real, "name": name, "author_url": au.get("author_url") or "", "outlet": au.get("outlet") or "", "emails": au.get("emails") or [],
           "title": (title.group(1) if title else "")[:200], "date": (date.group(1) if date else "")[:10], "social": {}}
    pages = [html]
    if out["author_url"] and out["author_url"].startswith("http"):
        try:
            ar = c.get(out["author_url"], timeout=12)
            if ar.status_code == 200:
                pages.append(ar.text[:400_000])
                out["emails"] += re.findall(r'mailto:([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})', ar.text)
        except httpx.HTTPError:
            pass
    first = _parts(name)[0]
    # socials only from the author page (the article page carries the outlet's own accounts)
    src = pages[-1] if len(pages) > 1 else ""
    for k, rx in SOCIAL.items():
        m = rx.search(src)
        if m:
            out["social"][k] = m.group(0)
    out["emails"] = [e.lower() for e in dict.fromkeys(out["emails"])
                     if first in e.lower().split("@")[0] and not re.match(r"(info|news|tips|press|editor|contact|hello|support)@", e.lower())]
    return out


def fetch_many(urls: list[str], threads: int = 8) -> list[dict]:
    with httpx.Client(follow_redirects=True, headers=UA) as c, ThreadPoolExecutor(threads) as ex:
        return [x for x in ex.map(lambda u: parse_article(u, c), urls) if x]


# ------------------------------------------------------------------ save (DB)
class Budget:
    def __init__(self, n: int):
        self.n = n


def resolve_email(s: Session, j: PRJournalist, art: dict, outlet: PROutlet | None, budget: Budget) -> None:
    from app import pr
    if j.email and sendable(j.email_status):
        return
    dom = mail_domain(outlet, art["url"])
    od = dict(outlet.data or {}) if outlet else {}

    def keep(email: str, status: str):
        prcrm.upsert_journalist(s, {"name": j.name, "email": email, "email_status": status, "outlet_domain": outlet.domain if outlet else ""}, "harvest")
        if not sendable(j.email_status) and sendable(status):
            j.email, j.email_status = email, status

    for e in art.get("emails") or []:  # published
        edom = e.split("@")[1]
        if outlet and edom != dom and not prcrm._freemail(e) and learn_pattern(e, j.name):
            od["email_domain"], dom = edom, edom  # e.g. Vogue writers use @condenast.com
        st = pr.verify(e) if budget.n > 0 else "not_verified"
        budget.n -= 1 if st != "not_verified" else 0
        if st in ("ok", "catch_all", "not_verified", "unknown"):
            keep(e, "published")
            if outlet and e.endswith("@" + dom) and (pat := learn_pattern(e, j.name)):
                outlet.data = od
                add_evidence(outlet, pat, "published")
            return
    if od.get("email_pattern") and od.get("pattern_trust"):
        e = apply_pattern(od["email_pattern"], j.name, dom)
        if e:
            keep(e, "pattern")
            return
    if budget.n <= 0 or od.get("catch_all") or not _parts(j.name):
        if not j.email and (g := pr.guess_emails(j.name, dom)):
            keep(g[0], "unverified_guess")
        return
    for e in pr.guess_emails(j.name, dom)[:4]:
        st = pr.verify(e)
        if st == "not_verified":  # no MillionVerifier key
            keep(e, "unverified_guess")
            return
        budget.n -= 1
        if st == "ok":
            keep(e, "verified")
            if outlet:
                outlet.data = od
                add_evidence(outlet, learn_pattern(e, j.name), "verified")
            return
        if st == "catch_all":
            od["catch_all"] = True
            if outlet:
                outlet.data = od
            keep(e, "catch_all_guess")
            return
        if budget.n <= 0:
            break


SECTION_SKIP = {"news", "article", "articles", "story", "stories", "uk", "us", "world", "en", "en-us", "en-gb", "amp", "p", "a", "post",
                "posts", "blog", "content", "sites", "www", "index", "live", "video", "videos", "gallery", "home", "latest", "rss"}
SECTION_MAP = {"sciencetech": "science and tech", "tvshowbiz": "entertainment", "femail": "lifestyle", "realestate": "real estate",
               "lifeandstyle": "lifestyle", "homes": "home and garden", "home-garden": "home and garden", "style": "fashion and style"}


def section_beat(url: str) -> str:
    """Beat from the article's section, e.g. /style/..., /business/... (dates, ids and generic words skipped)."""
    for seg in urlparse(url).path.lower().split("/")[1:6]:
        if not seg or seg.isdigit():
            continue  # /2026/12/10/
        if seg in SECTION_SKIP or not re.fullmatch(r"[a-z][a-z-]{2,20}", seg) or seg.count("-") > 1:
            return ""  # first real segment is generic or a slug: no section
        return SECTION_MAP.get(seg, seg.replace("-", " "))
    return ""


def save(s: Session, art: dict, beat: str, budget: Budget, source: str = "harvest") -> tuple[PRJournalist | None, str]:
    from app import prsites
    beat = beat or section_beat(art["url"])
    host = urlparse(art["url"]).netloc.lower().removeprefix("www.")
    outlet = prsites.note_outlet(s, host, source)
    if outlet and art.get("outlet") and outlet.name == outlet.domain:
        outlet.name = art["outlet"][:200]
    mv = moved(s, art, outlet)
    rec = {"name": art["name"], "outlet_domain": outlet.domain if outlet else "", "beats": beat, "twitter": art["social"].get("twitter", ""),
           "linkedin": art["social"].get("linkedin", ""), "website": art.get("author_url") or "",
           "articles": [{"url": art["url"], "title": art.get("title") or "", "date": art.get("date") or ""}]}
    j, state = prcrm.upsert_journalist(s, rec, source)
    if not j:
        return None, "skipped"
    touch(j)
    if mv and mv.id == j.id:
        state = "moved"
    if art["social"].get("muckrack"):
        j.data = {**(j.data or {}), "muckrack": art["social"]["muckrack"]}
    big = outlet is not None and outlet.rank is not None and outlet.rank <= 50_000
    resolve_email(s, j, art, outlet, budget if big or art.get("emails") else Budget(0))
    return j, state


def seen(s: Session, urls: list[str]) -> set[str]:
    keys = {_key(u): u for u in urls}
    have = set(s.scalars(select(PRHarvestSeen.key).where(PRHarvestSeen.key.in_(list(keys)))))
    return {keys[k] for k in have}


def mark(s: Session, urls: list[str]) -> None:
    for u in urls:
        s.add(PRHarvestSeen(key=_key(u)))
    s.flush()


def harvest_urls(s: Session, items: list[tuple[str, str]], source: str = "harvest", budget: int = VERIFY_BUDGET,
                 extra_emails: dict | None = None) -> dict:
    """items = [(url, beat)]. Returns counts."""
    items = list({u: (u, b) for u, b in items if u.startswith("http")}.values())
    old = seen(s, [u for u, _ in items])
    todo = [(u, b) for u, b in items if u not in old]
    mark(s, [u for u, _ in todo])
    beat_of = dict(todo)
    out = {"articles": len(todo), "writers": 0, "added": 0, "with_email": 0}
    bud = Budget(budget)
    got = fetch_many([u for u, _ in todo])
    have = {a["url"] for a in got}
    for u, _ in todo:  # page blocked / no byline in HTML: fall back to the feed's own byline
        m = FEED_META.get(u)
        if u in have or not m:
            continue
        for nm in byline_names(m["name"]):
            got.append({"url": u, "name": nm, "author_url": "", "outlet": m["outlet"], "emails": [], "title": m["title"][:200], "date": "", "social": {}})
    ok_hosts = {urlparse(a["url"]).netloc.lower().removeprefix("www.") for a in got}
    for u, _ in todo:
        h = urlparse(u).netloc.lower().removeprefix("www.")
        note_parse(s, h, h in ok_hosts)
    for art in got:
        if extra_emails and extra_emails.get(art["url"]):
            art["emails"] = list(dict.fromkeys(art["emails"] + extra_emails[art["url"]]))
        beat = beat_of.get(art["url"]) or next((b for u, b in todo if urlparse(u).path == urlparse(art["url"]).path), "")
        j, state = save(s, art, beat, bud, source)
        if j:
            out["writers"] += 1
            out["added"] += state == "added"
            out["moved"] = out.get("moved", 0) + (state == "moved")
            out["with_email"] += 1 if j.email and sendable(j.email_status) else 0
    out["verifications"] = budget - bud.n
    return out


def candidates(s: Session, per_query: int = 10) -> list[tuple[str, str]]:
    """Fresh article URLs: outlet feeds (beat = matched topic or outlet's own section) + news search for topics and beats."""
    from app import pr, prradar
    topics = []
    for p in s.scalars(select(Project)):
        topics += pr.settings(p).get("topics") or []
    queries = list(dict.fromkeys([t.lower() for t in topics] + BEATS))
    out = []
    with httpx.Client(timeout=20, follow_redirects=True, headers=UA) as c:
        health = {}
        feed_items = prradar.outlet_items(c, live_feeds(s), health)
        now = datetime.now(timezone.utc)
        for i in feed_items:
            if i.get("published") and now - i["published"] > timedelta(hours=48):
                continue
            beat = next((q for q in queries if prradar.matches(i, q)), "")
            out.append((i["url"], beat))
            if i.get("author"):
                FEED_META[i["url"]] = {"name": i["author"], "title": i.get("title") or "", "outlet": i.get("channel") or ""}
        for q in queries:
            for a in prradar.fetch_news(c, q, days=3)[:per_query]:
                if "news.google.com" not in a["url"]:
                    out.append((a["url"], q))
    feed_health(s, health)
    return out


def live_feeds(s: Session) -> dict:
    """Built-in feeds minus ones that moved (their new address is used instead) + auto-watched big sites."""
    from app import prradar, prsites
    moved_from = {(o.data or {}).get("feed_note", "").removeprefix("feed moved from ") for o in s.scalars(select(PROutlet).where(PROutlet.rank.is_not(None)))}
    feeds = {k: v for k, v in prradar.DEFAULT_FEEDS.items() if v not in moved_from}
    feeds.update({k: v for k, v in prsites.watched_feeds(s).items() if v not in feeds.values()})
    return feeds


def byline_names(by: str) -> list[str]:
    """'Alexandra Alter and Ronda Kaysen' -> both; 'Paul Tassi, Senior Contributor' -> 'Paul Tassi'."""
    out = []
    for part in re.split(r"\s+and\s+|\s*&\s*|;", by or ""):
        nm = part.split(",")[0].strip()
        if nm and not BAD_NAMES.search(nm) and _parts(nm) and len(nm.split()) <= 4:
            out.append(nm)
    return out[:3]


FEED_META: dict[str, dict] = {}  # url -> byline from the feed (used when the article page blocks servers)


def run(s: Session, limit: int = 160) -> dict:
    cands = candidates(s)
    old = seen(s, [u for u, _ in cands])
    fresh = [(u, b) for u, b in cands if u not in old]
    fresh.sort(key=lambda x: 0 if x[1] else 1)  # beat-matched first
    res = harvest_urls(s, fresh[:limit])
    res["candidates"] = len(cands)
    res["rechecked"] = recheck_patterns(s, Budget(10))
    return res


URL_RE = re.compile(r"https?://[^\s,;\"'<>]+")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def parse_paste(text: str) -> tuple[list[str], dict]:
    """Scrapebox / any list: one URL per line, optionally 'email,url' or 'url email' (email grabber output)."""
    urls, emails = [], {}
    for line in (text or "").splitlines():
        u = URL_RE.search(line)
        if not u:
            continue
        url = u.group(0).rstrip(").,")
        urls.append(url)
        for e in EMAIL_RE.findall(line.replace(url, "")):
            emails.setdefault(url, []).append(e.lower())
    return list(dict.fromkeys(urls)), emails


def stats(s: Session) -> dict:
    from sqlalchemy import func
    week = prcrm.now() - timedelta(days=7)
    total = s.scalar(select(func.count(PRJournalist.id))) or 0
    by_status = dict(s.execute(select(PRJournalist.email_status, func.count()).where(PRJournalist.email != "").group_by(PRJournalist.email_status)).all())
    days = []
    for i in range(14, -1, -1):
        d0 = (prcrm.now() - timedelta(days=i)).replace(hour=0, minute=0, second=0, microsecond=0)
        days.append((d0.strftime("%d %b"), s.scalar(select(func.count(PRJournalist.id)).where(PRJournalist.created_at >= d0, PRJournalist.created_at < d0 + timedelta(days=1))) or 0))
    return {"total": total, "week": s.scalar(select(func.count(PRJournalist.id)).where(PRJournalist.created_at >= week)) or 0,
            "sendable": sum(n for st, n in by_status.items() if sendable(st)), "unverified": sum(n for st, n in by_status.items() if not sendable(st)),
            "patterns": sum(1 for o in s.scalars(select(PROutlet).where(PROutlet.data.is_not(None))) if (o.data or {}).get("email_pattern")),
            "days": days, "dmax": max([n for _, n in days] + [1])}


FOOTPRINTS = [
    ('Writers on a site', 'site:vogue.com inurl:contributor OR inurl:author'),
    ('Beat articles with bylines', '"wedding" "written by" -jobs'),
    ('Big lifestyle sites, any beat', 'site:apartmenttherapy.com OR site:housebeautiful.com "pest"'),
    ('Expert-quote articles', '"according to" "expert" "wedding DJ"'),
    ('Roundups that quote brands', 'intitle:"best" "t-shirt" "we asked"'),
    ('Author pages with email', 'inurl:author "email me" OR "reach me at" fashion'),
]


# ------------------------------------------------------------------ learning: outlets change, writers move
RECHECK_DAYS, PATTERN_FAILS = 60, 2


def add_evidence(outlet: PROutlet, pattern: str, source: str) -> None:
    """Every confirmed address is a vote for its outlet's pattern; the majority wins (outlets do change formats)."""
    if not outlet or not pattern:
        return
    d = dict(outlet.data or {})
    ev = dict(d.get("pattern_votes") or {})
    ev[pattern] = int(ev.get(pattern) or 0) + 1
    d["pattern_votes"] = ev
    best = max(ev, key=ev.get)
    if best != d.get("email_pattern"):
        hist = list(d.get("pattern_history") or [])
        if d.get("email_pattern"):
            hist.append({"pattern": d["email_pattern"], "until": prcrm.now().isoformat()[:10]})
        d.update(email_pattern=best, pattern_history=hist[-5:])
    d.update(pattern_trust=True, pattern_from=source, pattern_checked=prcrm.now().isoformat(), pattern_fails=0)
    outlet.data = d


def on_bounce(s: Session, j: PRJournalist) -> None:
    """A pattern-built address bounced: count it against the outlet's pattern; too many and we stop trusting it and
    downgrade every other pattern-built address there until it is re-learned."""
    if j.email_status not in ("pattern", "invalid") or not j.outlet_id:
        return
    o = s.get(PROutlet, j.outlet_id)
    d = dict(o.data or {})
    if not d.get("email_pattern"):
        return
    d["pattern_fails"] = int(d.get("pattern_fails") or 0) + 1
    if d["pattern_fails"] >= PATTERN_FAILS:
        votes = dict(d.get("pattern_votes") or {})
        votes.pop(d["email_pattern"], None)
        d.update(pattern_trust=False, pattern_votes=votes, pattern_note=f"stopped trusting {d['email_pattern']} after bounces")
        for other in s.scalars(select(PRJournalist).where(PRJournalist.outlet_id == o.id, PRJournalist.email_status == "pattern")):
            other.email_status = "unverified_guess"
    o.data = d


def recheck_patterns(s: Session, budget: Budget, n: int = 8) -> int:
    """Re-verify one address per trusted pattern older than RECHECK_DAYS (format changes get caught before a send)."""
    from app import pr
    done = 0
    cutoff = (prcrm.now() - timedelta(days=RECHECK_DAYS)).isoformat()
    for o in s.scalars(select(PROutlet).where(PROutlet.rank.is_not(None)).order_by(PROutlet.rank)):
        d = o.data or {}
        if not (d.get("email_pattern") and d.get("pattern_trust")) or (d.get("pattern_checked") or "") > cutoff or budget.n <= 0:
            continue
        j = s.scalar(select(PRJournalist).where(PRJournalist.outlet_id == o.id, PRJournalist.email_status == "pattern").limit(1))
        if not j:
            o.data = {**d, "pattern_checked": prcrm.now().isoformat()}
            continue
        st = pr.verify(j.email)
        if st == "not_verified":
            return done
        budget.n -= 1
        if st == "ok" or st == "catch_all":
            o.data = {**d, "pattern_checked": prcrm.now().isoformat()}
        elif st == "invalid":
            j.email_status = "invalid"
            d2 = {**d, "pattern_fails": PATTERN_FAILS - 1}
            o.data = d2
            on_bounce(s, j)  # second strike: distrust + downgrade
        done += 1
        if done >= n:
            break
    return done


def moved(s: Session, art: dict, outlet: PROutlet | None) -> PRJournalist | None:
    """Same person (same X / LinkedIn / Muck Rack profile) now writing for another outlet: move them, retire the old email."""
    soc = art.get("social") or {}
    j = None
    if soc.get("twitter"):
        j = s.scalar(select(PRJournalist).where(PRJournalist.twitter == soc["twitter"]))
    if j is None and soc.get("linkedin"):
        j = s.scalar(select(PRJournalist).where(PRJournalist.linkedin == soc["linkedin"]))
    if j is None or not outlet or j.outlet_id in (None, outlet.id):
        return None
    old = s.get(PROutlet, j.outlet_id)
    d = dict(j.data or {})
    d["history"] = (list(d.get("history") or []) + [{"outlet": old.domain if old else "", "until": prcrm.now().isoformat()[:10]}])[-6:]
    d["moved"] = prcrm.now().isoformat()[:10]
    j.data, j.outlet_id = d, outlet.id
    if j.email and old and j.email.endswith("@" + mail_domain(old, "https://" + old.domain)):
        j.emails = [{**e, "status": "old_outlet"} if e["email"] == j.email else e for e in j.emails or []]
        j.email, j.email_status = "", "unknown"
    return j


def touch(j: PRJournalist) -> None:
    j.data = {**(j.data or {}), "last_seen": prcrm.now().isoformat()[:10]}


def active(j: PRJournalist, days: int = 120) -> bool:
    ls = (j.data or {}).get("last_seen")
    return not ls or ls >= (prcrm.now() - timedelta(days=days)).isoformat()[:10]


def note_parse(s: Session, host: str, ok: bool) -> None:
    """Per-outlet byline success rate: a drop means the site changed its layout."""
    o = s.scalar(select(PROutlet).where(PROutlet.domain == host))
    if not o:
        return
    d = dict(o.data or {})
    h = (list(d.get("parse") or []) + [1 if ok else 0])[-30:]
    d["parse"] = h
    o.data = d


def feed_health(s: Session, results: dict[str, bool]) -> list[str]:
    """Track each watched feed; after 3 failed runs look for its new address on the site and switch to it."""
    from app import prradar, prsites
    fixed = []
    with httpx.Client(timeout=15, follow_redirects=True, headers=UA) as c:
        for url, ok in results.items():
            host = urlparse(url).netloc.lower().removeprefix("www.")
            o = prcrm.outlet_for(s, host)
            if not o:
                continue
            d = dict(o.data or {})
            d["feed_fails"] = 0 if ok else int(d.get("feed_fails") or 0) + 1
            d["feed_url"] = d.get("feed_url") or url
            if d["feed_fails"] >= 3 and not d.get("feed_fixed_at", "").startswith(prcrm.now().isoformat()[:10]):
                new = prsites.find_feed(c, host)
                d["feed_fixed_at"] = prcrm.now().isoformat()
                if new and new != url:
                    d.update(feed=new, watch=True, feed_url=new, feed_fails=0, feed_note=f"feed moved from {url}")
                    fixed.append(host)
            o.data = d
    return fixed


def health(s: Session) -> dict:
    """What changed out there: layouts that stopped yielding bylines, broken / moved feeds, patterns dropped, writers who moved."""
    layout, feeds, patterns, moved_feeds = [], [], [], []
    for o in s.scalars(select(PROutlet).where(PROutlet.rank.is_not(None)).order_by(PROutlet.rank).limit(3000)):
        d = o.data or {}
        p = d.get("parse") or []
        if len(p) >= 10 and sum(p[:-8]) > 0 and sum(p[-8:]) == 0:
            layout.append(o)  # used to work, last 8 failed
        if int(d.get("feed_fails") or 0) >= 3:
            feeds.append(o)
        if d.get("pattern_note"):
            patterns.append(o)
        if d.get("feed_note"):
            moved_feeds.append(o)
    week = (prcrm.now() - timedelta(days=30)).isoformat()[:10]
    movers = [j for j in s.scalars(select(PRJournalist).where(PRJournalist.source.in_(("harvest", "harvest_list"))).order_by(PRJournalist.id.desc()).limit(3000))
              if (j.data or {}).get("moved", "") >= week][:20]
    return {"layout": layout[:20], "feeds": feeds[:20], "patterns": patterns[:20], "moved_feeds": moved_feeds[:20], "movers": movers}
