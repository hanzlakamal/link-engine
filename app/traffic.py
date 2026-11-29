"""Traffic section engine (ported from social_engine/, now native, no Telegram): finds Reddit threads (through Google,
since Reddit closed its free feeds) and Quora questions where
people ask for what the project offers, Claude triages them and drafts a genuinely helpful answer. A human posts it
(Reddit and Quora ban automated posting) and clicks "Posted it".

Settings per project: Settings > Social & Community (settings["social"]); mapped by app/social.py engine_config().
"""
from __future__ import annotations

import datetime as dt
import html
import json
import re
import time
from urllib.parse import quote

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import AppSetting, Project, TrafficItem, TrafficSeen, utcnow

UA = "buzzscouts-traffic/1.0 (community answers; contact via site)"


# ------------------------------------------------------------------ sources
def _decode(s: str) -> str:
    return html.unescape(html.unescape(s or ""))


def _strip(h: str) -> str:
    t = re.sub(r"<[^>]+>", " ", _decode(h))
    return re.sub(r"submitted by .*$", "", re.sub(r"\s+", " ", t), flags=re.I).strip()


def parse_atom(xml: str) -> list[dict]:
    out = []
    for e in re.findall(r"<entry>([\s\S]*?)</entry>", xml):
        g = lambda rx: (re.search(rx, e) or [None, ""])[1] or ""  # noqa: E731
        tid = g(r"<id>t3_([^<]+)</id>")
        if not tid:
            continue
        when = g(r"<published>([^<]+)</published>") or g(r"<updated>([^<]+)</updated>")
        try:
            created = dt.datetime.fromisoformat(when.replace("Z", "+00:00"))
        except ValueError:
            created = dt.datetime.now(dt.timezone.utc)
        out.append({"id": f"reddit_{tid}", "source": "reddit", "sub": g(r'<category term="([^"]+)"'),
                    "title": _decode(g(r"<title>([\s\S]*?)</title>")), "body": _strip(g(r"<content[^>]*>([\s\S]*?)</content>"))[:3000],
                    "url": g(r'<link href="([^"]+)"'), "created": created, "comments": 0, "locked": False, "over18": False})
    return out


def _rss(c: httpx.Client, path: str) -> list[dict]:
    time.sleep(2.5)  # public feeds rate-limit hard: be polite
    r = c.get("https://www.reddit.com" + path, headers={"User-Agent": UA, "Accept": "application/atom+xml"})
    if r.status_code == 429:
        return []
    if r.status_code >= 300:
        raise RuntimeError(f"Reddit RSS {r.status_code} {path}")
    return parse_atom(r.text)


def _serp(c: httpx.Client, keyword: str, recency: str = "w") -> list[dict]:
    """Google-style web results for a site: query. DataForSEO first (~$0.002/query), Brave Search as fallback.
    recency: d = past day, w = past week. Returns [{url, title, description, timestamp}]. Raises a readable error."""
    from app.config import get_settings

    st = get_settings()
    problems = []
    if st.dataforseo_login and st.dataforseo_password:
        r = c.post("https://api.dataforseo.com/v3/serp/google/organic/live/regular", auth=(st.dataforseo_login, st.dataforseo_password),
                   json=[{"keyword": keyword, "location_code": 2840, "language_code": "en", "depth": 20,
                          **({"search_param": f"&tbs=qdr:{recency}"} if recency else {})}])
        task = ((r.json().get("tasks") or [{}])[0]) if r.status_code < 300 else {}
        if r.status_code < 300 and task.get("status_code") == 20000:
            items = ((task.get("result") or [{}])[0] or {}).get("items") or []
            return [{"url": it.get("url"), "title": it.get("title"), "description": it.get("description"), "timestamp": it.get("timestamp")}
                    for it in items if it.get("type") == "organic"]
        problems.append(f"DataForSEO: {task.get('status_message') or r.status_code}"[:160])
    if st.brave_api_key:
        r = c.get("https://api.search.brave.com/res/v1/web/search", headers={"X-Subscription-Token": st.brave_api_key, "Accept": "application/json"},
                  params={"q": keyword, "count": 20, **({"freshness": f"p{recency}"} if recency else {})})
        if r.status_code == 200:
            return [{"url": x.get("url"), "title": x.get("title"), "description": re.sub(r"<[^>]+>", "", x.get("description") or ""),
                     "timestamp": x.get("page_age")} for x in r.json().get("web", {}).get("results", [])]
        problems.append(f"Brave: HTTP {r.status_code}")
    raise RuntimeError("; ".join(problems) or "No search provider: add a DataForSEO login or a Brave Search key (Global settings)")


REDDIT_POST = re.compile(r"reddit\.com/r/([A-Za-z0-9_]+)/comments/([a-z0-9]+)", re.I)


def _reddit_items(results: list[dict]) -> list[dict]:
    """Reddit has closed its free public feeds, so threads are found through Google (title + snippet)."""
    out = {}
    for it in results:
        m = REDDIT_POST.search(it.get("url") or "")
        if not m:
            continue
        sub, pid = m.group(1), m.group(2)
        created = dt.datetime.now(dt.timezone.utc)
        if it.get("timestamp"):
            try:
                created = dt.datetime.fromisoformat(str(it["timestamp"]).replace(" +00:00", "+00:00").replace(" ", "T").replace("Z", "+00:00"))
                created = created if created.tzinfo else created.replace(tzinfo=dt.timezone.utc)
            except ValueError:
                pass
        out[pid] = {"id": f"reddit_{pid}", "source": "reddit", "sub": sub, "url": f"https://www.reddit.com/r/{sub}/comments/{pid}/",
                    "title": re.sub(r"\s*[:|-]\s*r/\w+\s*-?\s*Reddit$|\s*-\s*Reddit$", "", it.get("title") or "").strip(),
                    "body": (it.get("description") or "")[:1000], "created": created, "comments": 0, "locked": False, "over18": False,
                    "via": "google"}
    return list(out.values())


def reddit_search(c, q):
    return _reddit_items(_serp(c, f"site:reddit.com {q}", "w"))


def reddit_new(c, sub):
    return _reddit_items(_serp(c, f"site:reddit.com/r/{sub}", "d"))


def subreddit_rules(s: Session, c: httpx.Client, sub: str) -> str:
    """Each community's rules (cached 7 days), so drafts never break them."""
    key = f"reddit_rules_{sub.lower()}"[:60]
    row = s.get(AppSetting, key)
    if row and row.value:
        d = json.loads(row.value)
        if time.time() - d.get("at", 0) < 7 * 86400:
            return d.get("text", "")
    text = ""
    try:
        time.sleep(1.5)
        r = c.get(f"https://www.reddit.com/r/{quote(sub)}/about/rules.json", headers={"User-Agent": UA})
        if r.status_code == 200:
            text = "\n".join(f"{x.get('short_name', '')}: {re.sub(r'\s+', ' ', x.get('description') or '')[:300]}"
                             for x in r.json().get("rules", []))[:3000]
    except Exception:  # noqa: BLE001
        pass
    if row is None:
        row = AppSetting(key=key)
        s.add(row)
    row.value = json.dumps({"text": text, "at": time.time()})
    return text


def quora_question_url(url: str) -> str | None:
    from urllib.parse import urlparse

    u = urlparse(url)
    if not re.search(r"(^|\.)quora\.com$", u.hostname or ""):
        return None
    parts = [p for p in u.path.split("/") if p]
    if not parts or parts[0].lower() in ("profile", "topic", "spaces", "q", "search", "unanswered"):
        return None
    return f"https://www.quora.com/{parts[0]}"


def quora_search(c: httpx.Client, q: str) -> list[dict]:
    """Quora has no API: find quora.com questions through web search."""
    out = {}
    for it in _serp(c, f"site:quora.com {q}", ""):
        url = quora_question_url(it.get("url") or "")
        if not url or url in out:
            continue
        slug = url.rsplit("/", 1)[-1]
        out[url] = {"id": f"quora_{slug[:80]}", "source": "quora", "sub": "Quora", "url": url,
                    "title": re.sub(r" - Quora$", "", it.get("title") or slug.replace("-", " ")), "body": (it.get("description") or "")[:1000],
                    "created": dt.datetime.now(dt.timezone.utc), "comments": 0, "locked": False, "over18": False}
    return list(out.values())


# ------------------------------------------------------------------ triage + drafting (same prompts as the old engine)
SCORE_FIELDS = {"relevant": "bool", "live_problem": "bool", "us_likely": "bool", "category": "str", "reject_reason": "str",
                "link_ok": "bool", "page": "str", "why": "str"}


def _where(t: dict) -> str:
    return "Quora question" if t["source"] == "quora" else f"Subreddit: r/{t['sub']}"


def score(cfg: dict, t: dict) -> dict:
    from app import ai

    b = cfg["brand"]
    pages = "; ".join(p["url"] + (f" ({p['about']})" if p.get("about") else "") for p in cfg["pages"]) or "none"
    system = (f"You triage {'Quora questions' if t['source'] == 'quora' else 'Reddit posts'} for {b.get('name')}: {b.get('offer', '')}.\n"
              f"relevant = {b.get('relevant') or 'the poster is asking about something ' + b.get('name', 'we') + ' genuinely helps with'}.\n"
              f"live_problem = {b.get('live_problem') or 'they are actively looking for help, ideas or recommendations now (not news, not a vendor promoting, not a meme)'}.\n"
              "us_likely = likely in the US or Canada (true if unclear).\ncategory = a 1-3 word topic label.\n"
              f"Reject if about: {', '.join(cfg['rejectTopics']) or 'nothing specific'}; or if answering with a brand mention would be unwelcome "
              "(reject_reason = short reason, else empty string).\n"
              f"page = the single best matching path from this list, or empty string: {pages}\n"
              "Community rules: if the rules forbid self-promotion, brand/shop mentions, affiliate links or vendor recommendations, set "
              "reject_reason (we'd risk a ban). If they only forbid links, set link_ok=false. Otherwise link_ok=true.")
    rules = f"\nSubreddit rules:\n{t['rules']}" if t.get("rules") else ""
    return ai.complete_json(f"{_where(t)}\nTitle: {t['title']}\nBody: {t.get('body') or '(none)'}{rules}", SCORE_FIELDS,
                            system=system, max_tokens=4000, model="claude-haiku-5-5")


def draft(cfg: dict, t: dict, page: str, with_link: bool) -> str:
    from app import ai

    b, quora = cfg["brand"], t["source"] == "quora"
    link = None
    if with_link and page:
        sep = "&" if "?" in page else "?"
        link = f"{cfg['site']}{page}{sep}utm_source={t['source']}&utm_medium=answer&utm_campaign={quote(t['id'])}"
    system = (f"You write a {'Quora answer' if quora else 'Reddit comment'} as {b.get('persona') or 'someone who knows this topic well'}.\nRules:\n"
              "- Genuinely answer THEIR question first: specific, practical, honest. Give real options, not just one product.\n"
              f"- {'120-250 words. Can use a short list if it helps.' if quora else '80-180 words.'} Plain, friendly, no headings, no emojis, "
              "no marketing tone, no \"Great question\".\n"
              "- Never invent personal anecdotes with fake details. Never claim to be someone you're not.\n"
              f"- Follow the community's rules{' (below)' if t.get('rules') else ''}; when unsure, leave the brand out entirely and just help.\n"
              + (f"- {b['rules']}\n" if b.get("rules") else "")
              + (f"- End with ONE natural line that includes this link and discloses the connection, e.g. \"{b.get('link_line') or 'Full disclosure, I am involved with this shop, but it might help:'} {link}\". Use the link exactly once."
                 if link else "- Do NOT include any links or mention any website or brand.")
              + f"\nReturn only the {'answer' if quora else 'comment'} text.")
    rules = f"\nSubreddit rules:\n{t['rules']}" if t.get("rules") else ""
    return ai.complete(f"{_where(t)}\nTitle: {t['title']}\nBody: {t.get('body') or '(none)'}{rules}", system=system, max_tokens=1200).strip()


# ------------------------------------------------------------------ scan
def _seen(s: Session, pid: int, tid: str) -> bool:
    return s.scalar(select(TrafficSeen.id).where(TrafficSeen.project_id == pid, TrafficSeen.thread_id == tid)) is not None


def scan(s: Session, project: Project) -> dict:
    """Collect -> prefilter -> triage -> draft. Returns counts."""
    from app.social import engine_config

    cfg = engine_config(project)
    sc = (project.settings or {}).get("social") or {}
    cfg["maxComments"] = int(sc.get("max_comments") or 40)
    blocked = {b.lower() for b in cfg["blockedSubreddits"]}
    reject = re.compile("|".join(map(re.escape, cfg["rejectTopics"])), re.I) if cfg["rejectTopics"] else None
    found: dict[str, dict] = {}
    errors = []
    with httpx.Client(timeout=30, follow_redirects=True) as c:
        for q in cfg["queries"]:
            try:
                found.update({t["id"]: t for t in reddit_search(c, q)})
            except Exception as e:  # noqa: BLE001
                errors.append(str(e)[:80])
        for sub in cfg["subreddits"]:
            try:
                found.update({t["id"]: t for t in reddit_new(c, sub)})
            except Exception as e:  # noqa: BLE001
                errors.append(str(e)[:80])
        if cfg["quora"]:
            for q in (cfg["quoraQueries"] or cfg["queries"][:6]):
                try:
                    found.update({t["id"]: t for t in quora_search(c, q)})
                except Exception as e:  # noqa: BLE001
                    errors.append(str(e)[:80])
        now = dt.datetime.now(dt.timezone.utc)
        fresh = []
        for t in found.values():
            if t["source"] == "reddit" and t["sub"].lower() in blocked:
                continue
            if _seen(s, project.id, t["id"]):
                continue
            s.add(TrafficSeen(project_id=project.id, thread_id=t["id"]))
            if t["locked"] or t["over18"] or t["comments"] > cfg["maxComments"]:
                continue
            max_age = cfg["maxAgeHours"] * 3600 if t.get("via") != "google" else 7 * 86400  # Google finds threads a little later
            if t["source"] != "quora" and (now - t["created"]).total_seconds() > max_age:
                continue
            if reject and reject.search(t["title"] + " " + t.get("body", "")):
                continue
            fresh.append(t)
        s.flush()
        posted = s.scalar(select(func.count()).select_from(TrafficItem).where(TrafficItem.project_id == project.id,
                                                                            TrafficItem.status == "posted")) or 0
        made = 0
        for t in sorted(fresh, key=lambda x: x["comments"]):
            if made >= cfg["maxDraftsPerScan"]:
                break
            try:
                if t["source"] == "reddit":
                    t["rules"] = subreddit_rules(s, c, t["sub"])
                sc_ = score(cfg, t)
                if not (sc_.get("relevant") and sc_.get("live_problem") and sc_.get("us_likely")) or sc_.get("reject_reason"):
                    continue
                page = sc_.get("page") or ""
                link_ok = sc_.get("link_ok") is not False and (t["source"] == "quora" or t["sub"] not in cfg["avoidSubreddits"])
                with_link = bool(link_ok and page and (posted + made) % max(1, cfg["linkEveryNth"]) == 0)
                s.add(TrafficItem(project_id=project.id, thread_id=t["id"], source=t["source"], sub=t["sub"], title=t["title"][:500],
                                  body=t.get("body", ""), url=t["url"], category=(sc_.get("category") or "")[:60], page=page,
                                  why=sc_.get("why") or "", with_link=with_link, draft=draft(cfg, t, page, with_link)))
                made += 1
            except Exception as e:  # noqa: BLE001
                errors.append(str(e)[:80])
    s.query(TrafficSeen).filter(TrafficSeen.project_id == project.id,
                                TrafficSeen.seen_at < utcnow() - dt.timedelta(days=14)).delete(synchronize_session=False)
    return {"found": len(found), "fresh": len(fresh), "drafts": made, "errors": errors[:5]}


def redraft(s: Session, project: Project, it: TrafficItem) -> None:
    from app.social import engine_config

    cfg = engine_config(project)
    t = {"id": it.thread_id, "source": it.source, "sub": it.sub, "title": it.title, "body": it.body}
    if it.source == "reddit":
        with httpx.Client(timeout=30) as c:
            t["rules"] = subreddit_rules(s, c, it.sub)
    it.draft = draft(cfg, t, it.page, it.with_link)


def stats(s: Session, pid: int) -> dict:
    rows = dict(s.execute(select(TrafficItem.status, func.count()).where(TrafficItem.project_id == pid)
                          .group_by(TrafficItem.status)).all())
    seen = s.scalar(select(func.count()).select_from(TrafficSeen).where(TrafficSeen.project_id == pid)) or 0
    return {"byStatus": rows, "approved": rows.get("posted", 0), "seen": seen}


def import_from_engine(s: Session, project: Project) -> int:
    """One-time: copy drafts from the old separate social engine service (if connected) so nothing is lost."""
    from app import social

    acct = social.engine_account(s, project.id)
    if not acct:
        return 0
    data = social.call(acct, "GET", "/api/items?status=all&limit=500&offset=0")
    n = 0
    for it in data.get("items") or []:
        tid = it.get("id")
        if not tid or s.scalar(select(TrafficItem.id).where(TrafficItem.project_id == project.id, TrafficItem.thread_id == tid)):
            continue
        s.add(TrafficItem(project_id=project.id, thread_id=tid, source=it.get("source", "reddit"), sub=it.get("sub") or "",
                          title=(it.get("title") or "")[:500], body=it.get("body") or "", url=it.get("url") or "",
                          category=(it.get("category") or "")[:60], page=it.get("page") or "", why=it.get("why") or "",
                          with_link=bool(it.get("withLink")), draft=it.get("draft") or "", status=it.get("status") or "pending",
                          by=it.get("by") or ""))
        s.add(TrafficSeen(project_id=project.id, thread_id=tid))
        n += 1
    return n
