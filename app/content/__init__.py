"""Content section: weekly SEO posts for a project's own site (ported from Content Agent, now fully automatic).

Loop:  schedule says a batch is due -> Claude pitches headlines (headline-research skill)
       -> human approves / rejects with a reason (one click) -> Claude writes the draft (draft-writer skill)
       -> QA gate (no invented links / images / first-person claims, word count, banned phrases, dedupe)
       -> pushed to the client's blog as a DRAFT. A human presses publish. Never live.

Knowledge per project (ContentDoc): brand, evidence, linkmap, keywords, media, formats, rejected.
Settings per project: settings["content"] (cadence, word count, banned phrases, autopilot, blog).
"""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import ContentDoc, ContentItem, Headline, Project, utcnow

SKILLS = Path(__file__).parent / "skills"
DOCS = ["brand", "evidence", "linkmap", "keywords", "media", "formats", "rejected"]
DOC_HELP = {
    "brand": "Voice profile: tone, audience, words to use and avoid. Derived from real posts, not guessed.",
    "evidence": "The ONLY source for specific or first-person claims (specs, staff quotes, customer stories).",
    "linkmap": "Every URL the writer may link to. Anything else fails the quality gate.",
    "keywords": "Target keyword clusters with volume / difficulty / position. Every headline must tie to a row.",
    "media": "Real product images (URL + description). No stock, no AI images.",
    "formats": "Post formats that work for this client (optional).",
    "rejected": "Why headlines were rejected. Read before every new batch (filled automatically).",
}
DEFAULTS = {
    "autopilot": False,  # True = batches are pitched and approved headlines drafted by themselves
    "cadence": {"count": 2, "per": "week"},
    "word_count": {"min": 1300, "max": 1800},
    "headlines": {"overpitch": 3},
    "internal_links": {"min": 3, "max": 6},
    "images": {"min": 3, "max": 10},
    "banned_phrases": [],
    "author": "",
    "blog_handle": "",  # Shopify blog handle for content posts (empty = project publishing setting)
}


def settings(project: Project) -> dict:
    out = json.loads(json.dumps(DEFAULTS))
    for k, v in ((project.settings or {}).get("content") or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k].update(v)
        else:
            out[k] = v
    return out


def skill(name: str) -> str:
    return (SKILLS / f"{name}.md").read_text(encoding="utf-8")


# ------------------------------------------------------------------ knowledge
def docs(s: Session, project_id: int) -> dict[str, str]:
    rows = {d.name: d.body for d in s.scalars(select(ContentDoc).where(ContentDoc.project_id == project_id))}
    return {n: rows.get(n, "") for n in DOCS}


def save_doc(s: Session, project_id: int, name: str, body: str) -> None:
    if name not in DOCS:
        raise ValueError(f"unknown doc {name}")
    d = s.scalar(select(ContentDoc).where(ContentDoc.project_id == project_id, ContentDoc.name == name))
    if d is None:
        d = ContentDoc(project_id=project_id, name=name)
        s.add(d)
    d.body = body


class Client:
    """What the QA gate (app/content/qa.py) expects from a client, backed by the database."""

    def __init__(self, s: Session, project: Project):
        self.s, self.project = s, project
        self.cfg = settings(project)
        self._docs = docs(s, project.id)

    @property
    def evidence(self) -> str:
        return self._docs["evidence"]

    def allowed_urls(self) -> set[str]:
        urls = set()
        for line in self._docs["linkmap"].splitlines():
            for token in line.replace("(", " ").replace(")", " ").split():
                if token.startswith(("http://", "https://", "/")):
                    urls.add(token.rstrip(".,;"))
        return urls

    def allowed_media(self) -> set[str]:
        urls = set()
        for line in self._docs["media"].splitlines():
            for token in line.replace("`", " ").split():
                if token.startswith("http"):
                    urls.add(token.split("&width=")[0].rstrip(".,;`"))
        return urls

    def published(self) -> list[dict]:
        """Posts already written for this client (dedupe / cannibalization memory)."""
        out = []
        for it in self.s.scalars(select(ContentItem).where(ContentItem.project_id == self.project.id, ContentItem.channel == "content")):
            d = it.data or {}
            out.append({"date": str((it.updated_at or it.created_at).date()), "title": it.title, "url": it.published_url or "",
                        "primary_kw": d.get("primary_kw", ""), "angle": d.get("angle", ""), "status": it.status})
        for row in (self.project.settings or {}).get("content", {}).get("imported_published", []):
            out.append(row)
        return out

    def recent_drafts(self) -> list[tuple[str, str]]:
        q = (select(ContentItem).where(ContentItem.project_id == self.project.id, ContentItem.channel == "content")
             .order_by(ContentItem.created_at.desc()).limit(6))
        return [((it.data or {}).get("slug", str(it.id)), (it.data or {}).get("markdown", "")) for it in self.s.scalars(q)]


# ------------------------------------------------------------------ schedule
def window_start(cfg: dict, today: dt.date) -> dt.date:
    return today.replace(day=1) if cfg["cadence"].get("per") == "month" else today - dt.timedelta(days=today.weekday())


def due_count(s: Session, project: Project, today: dt.date | None = None) -> int:
    """How many headlines still need pitching in this window (pitched or written this window both count)."""
    cfg = settings(project)
    start = window_start(cfg, today or dt.date.today())
    quota = int(cfg["cadence"]["count"])
    used = s.scalar(select(Headline.id).where(Headline.project_id == project.id, Headline.batch >= start.isoformat())
                    .limit(1)) is not None
    return 0 if used else quota


# ------------------------------------------------------------------ headlines
HEADLINE_FIELDS = {"headlines": {"title": "str", "type": "str", "refresh_url": "str", "primary_keyword": "str", "volume": "str",
                                 "difficulty": "str", "position": "str", "cluster": "str", "intent": "str", "angle": "str",
                                 "why_it_wins": "str", "evidence": "str", "internal_links": "list", "words": "str",
                                 "confidence": "str"}}


def pitch_headlines(s: Session, project: Project) -> list[Headline]:
    from app import ai

    cl = Client(s, project)
    d = cl._docs
    if not d["keywords"].strip():
        raise ValueError("keywords is empty: fill the Keywords doc first (every headline must tie to a keyword row)")
    n = int(cl.cfg["cadence"]["count"]) + int(cl.cfg["headlines"].get("overpitch", 3))
    recent = [f"- {p['title']} ({p.get('primary_kw', '')})" for p in cl.published()][-80:]
    rejected = [f"- {h.title}: {h.reason}" for h in s.scalars(select(Headline).where(Headline.project_id == project.id,
                                                                                     Headline.status == "rejected")
                                                               .order_by(Headline.updated_at.desc()).limit(40))]
    prompt = (f"Client: {project.name} ({project.domain}). Pitch exactly {n} headlines for this window "
              f"(quota {cl.cfg['cadence']['count']} per {cl.cfg['cadence']['per']}).\n\n"
              f"## keywords.md\n{d['keywords'][:12000]}\n\n## brand.md\n{d['brand'][:4000]}\n\n## evidence.md\n{d['evidence'][:6000]}\n\n"
              f"## linkmap.md (only these URLs may be suggested as internal links)\n{d['linkmap'][:8000]}\n\n"
              f"## Already published / written (do not repeat or cannibalize)\n" + "\n".join(recent) + "\n\n"
              f"## Rejected before, and why (avoid the same mistakes)\n" + ("\n".join(rejected) or "none") + "\n\n"
              "You cannot browse the web in this run: judge the SERP gap from the keyword data and your knowledge, and say "
              "so in confidence. Return the headlines as structured data. type is 'new' or 'refresh'; refresh_url only for refresh.")
    out = ai.complete_json(prompt, HEADLINE_FIELDS, system=skill("headline-research"))
    batch = dt.date.today().isoformat()
    made = []
    for h in (out.get("headlines") or [])[:n]:
        links = [u for u in (h.get("internal_links") or []) if u in cl.allowed_urls()]
        row = Headline(project_id=project.id, batch=batch, title=(h.get("title") or "").strip()[:300],
                       data={**h, "internal_links": links})
        s.add(row)
        made.append(row)
    return made


def decide(s: Session, h: Headline, approve: bool, reason: str = "") -> None:
    if approve:
        h.status, h.reason = "approved", ""
        return
    h.status, h.reason = "rejected", reason.strip()[:500]
    # rejected.md is the memory the next batch reads
    d = docs(s, h.project_id)["rejected"]
    line = f"- {dt.date.today().isoformat()} · {h.title} — {h.reason or 'no reason given'}"
    save_doc(s, h.project_id, "rejected", (d.rstrip() + "\n" + line).strip())


# ------------------------------------------------------------------ drafts
FRONT_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.S)


def parse_front(md: str) -> tuple[dict, str]:
    m = FRONT_RE.match(md.lstrip())
    if not m:
        return {}, md
    meta = {}
    for line in m.group(1).splitlines():
        if ":" in line and not line.strip().startswith("#"):
            k, v = line.split(":", 1)
            v = v.split(" #")[0].strip()
            if v.startswith("[") and v.endswith("]"):
                meta[k.strip()] = [x.strip().strip('"\'') for x in v[1:-1].split(",") if x.strip()]
            else:
                meta[k.strip()] = v.strip('"\'')
    return meta, md.lstrip()[m.end():]


def write_draft(s: Session, h: Headline) -> ContentItem:
    """Claude writes the draft, the QA gate checks it once and, if it fails, Claude gets one fix pass."""
    from app import ai
    from app.content import qa

    project = s.get(Project, h.project_id)
    cl = Client(s, project)
    d = cl._docs
    wc = cl.cfg["word_count"]
    base = (f"Client: {project.name} ({project.domain}). Write the draft for this approved headline.\n\n"
            f"## Approved headline spec\n{json.dumps({'title': h.title, **(h.data or {})}, indent=1)}\n\n"
            f"Word count: {wc['min']}-{wc['max']}. Author: {cl.cfg.get('author') or project.name}.\n"
            f"Banned phrases: {', '.join(cl.cfg.get('banned_phrases') or []) or 'none'}\n\n"
            f"## brand.md\n{d['brand'][:6000]}\n\n## evidence.md\n{d['evidence'][:10000]}\n\n"
            f"## linkmap.md (link ONLY to these, verbatim)\n{d['linkmap'][:10000]}\n\n## media.md (images ONLY from here)\n{d['media'][:8000]}\n\n"
            f"## formats.md\n{d['formats'][:3000]}\n\n"
            "Return ONLY the finished markdown file: the frontmatter block, then '# H1', then the body. No commentary.")
    md = ai.complete(base, system=skill("draft-writer"), premium=True, max_tokens=16000).strip()
    md = re.sub(r"^```(?:markdown)?\s*\n|\n```\s*$", "", md)
    meta, _ = parse_front(md)
    findings = qa.run(md, cl, meta)
    if qa.blocked(findings):
        fails = "\n".join(f"- {f.code}: {f.message}" for f in findings if f.level == "fail")
        md = ai.complete(base + f"\n\n## Your previous draft failed the quality gate\n{fails}\n\n## Previous draft\n{md}\n\n"
                         "Fix every failure and return the full corrected markdown file only.",
                         system=skill("draft-writer"), premium=True, max_tokens=16000).strip()
        md = re.sub(r"^```(?:markdown)?\s*\n|\n```\s*$", "", md)
        meta, _ = parse_front(md)
        findings = qa.run(md, cl, meta)
    failed = qa.blocked(findings)
    item = ContentItem(project_id=project.id, channel="content", content_type="article", title=meta.get("title") or h.title,
                       body="", status="failed" if failed else "pending_approval",
                       data={"markdown": md, "meta": meta, "slug": meta.get("slug", ""), "primary_kw": meta.get("primary_kw", ""),
                             "angle": (h.data or {}).get("angle", ""), "headline_id": h.id,
                             "qa": [{"level": f.level, "code": f.code, "message": f.message} for f in findings]})
    s.add(item)
    s.flush()
    h.content_item_id, h.status = item.id, ("failed" if failed else "drafted")
    return item


# ------------------------------------------------------------------ push to the client's blog (always a draft)
def to_html(markdown_body: str) -> str:
    import markdown as md_lib

    return md_lib.markdown(markdown_body, extensions=["tables", "sane_lists"])


def push_draft(s: Session, item: ContentItem) -> tuple[bool, str]:
    """Create the article on the client's Shopify / WordPress blog as an unpublished draft."""
    import httpx

    from app.auth import assert_public_url
    from app.models import PlatformAccount
    from app.security import decrypt

    project = s.get(Project, item.project_id)
    cfg = settings(project)
    acct = s.scalar(select(PlatformAccount).where(PlatformAccount.project_id == project.id,
                                                  PlatformAccount.platform.in_(("shopify_hub", "wordpress_hub")),
                                                  PlatformAccount.active.is_(True)))
    if acct is None:
        return False, "No blog connected (Accounts: shopify_hub or wordpress_hub)."
    meta, body = parse_front((item.data or {}).get("markdown", ""))
    body = re.sub(r"^#\s+.+\n", "", body.lstrip(), count=1)  # H1 = the article title on the blog
    html = to_html(body)
    creds = json.loads(decrypt(acct.secret) or "{}")
    site = (acct.data or {}).get("site_url", "").rstrip("/")
    try:
        assert_public_url(site)
    except ValueError as e:
        return False, str(e)
    with httpx.Client(timeout=60) as c:
        if acct.platform == "shopify_hub":
            from app.config import project_cfg

            pub = project_cfg(project).get("publishing", {})
            ver = pub.get("shopify_api_version", "2026-01")
            hdr = {"X-Shopify-Access-Token": creds.get("password", ""), "Content-Type": "application/json"}
            blogs = c.get(f"{site}/admin/api/{ver}/blogs.json", headers=hdr)
            if blogs.status_code >= 300 or not blogs.json().get("blogs"):
                return False, f"Shopify blogs {blogs.status_code}: {blogs.text[:160]}"
            want = cfg.get("blog_handle") or pub.get("shopify_blog_handle")
            blog = next((b for b in blogs.json()["blogs"] if b["handle"] == want), blogs.json()["blogs"][0])
            art = {"title": item.title, "body_html": html, "published": False, "author": cfg.get("author") or project.name,
                   "tags": ", ".join(meta.get("tags") or []) if isinstance(meta.get("tags"), list) else meta.get("tags", ""),
                   "summary_html": f"<p>{meta.get('excerpt', '')}</p>" if meta.get("excerpt") else None,
                   "handle": meta.get("slug") or None,
                   "metafields": [m for m in (
                       {"namespace": "global", "key": "title_tag", "type": "single_line_text_field", "value": meta.get("meta_title", "")[:60]},
                       {"namespace": "global", "key": "description_tag", "type": "single_line_text_field",
                        "value": meta.get("meta_description", "")[:160]}) if m["value"]]}
            if meta.get("image_url"):
                art["image"] = {"src": meta["image_url"], "alt": meta.get("image_alt", "")}
            r = c.post(f"{site}/admin/api/{ver}/blogs/{blog['id']}/articles.json", headers=hdr,
                       json={"article": {k: v for k, v in art.items() if v not in (None, "", [])}})
            if r.status_code >= 300:
                return False, f"Shopify {r.status_code}: {r.text[:200]}"
            a = r.json()["article"]
            item.published_url = f"{site}/admin/articles/{a['id']}"
            return True, f"Draft created on Shopify ({blog['handle']})"
        auth = (creds.get("username", ""), creds.get("password", ""))
        r = c.post(f"{site}/wp-json/wp/v2/posts", auth=auth, json={
            "title": item.title, "content": html, "status": "draft", "slug": meta.get("slug") or "", "excerpt": meta.get("excerpt", "")})
        if r.status_code >= 300:
            return False, f"WordPress {r.status_code}: {r.text[:200]}"
        item.published_url = r.json().get("link", "")
        return True, "Draft created on WordPress"


# ------------------------------------------------------------------ autopilot tick (worker, every few minutes)
def tick(s: Session, enqueue) -> int:
    """Queue headline batches for projects that are due, and drafts for approved headlines. Returns jobs queued."""
    from app.models import Job
    from app.modules import platform_cfg

    n = 0
    for p in s.scalars(select(Project)):
        if "content" not in platform_cfg(p)["modules"] or not settings(p)["autopilot"]:
            continue
        busy = s.scalar(select(Job.id).where(Job.project_id == p.id, Job.type.in_(("content_headlines", "content_draft")),
                                             Job.status.in_(("queued", "running"))).limit(1))
        if busy:
            continue
        if due_count(s, p) and docs(s, p.id)["keywords"].strip():
            enqueue(s, "content_headlines", p.id)
            n += 1
            continue
        h = s.scalar(select(Headline).where(Headline.project_id == p.id, Headline.status == "approved").order_by(Headline.id).limit(1))
        if h:
            h.status = "drafting"
            enqueue(s, "content_draft", p.id, headline_id=h.id)
            n += 1
    return n


def progress(s: Session, p: Project) -> dict:
    cfg = settings(p)
    d = docs(s, p.id)
    hs = s.scalars(select(Headline).where(Headline.project_id == p.id)).all()
    items = s.scalars(select(ContentItem).where(ContentItem.project_id == p.id, ContentItem.channel == "content")).all()
    start = window_start(cfg, dt.date.today())
    this_window = [i for i in items if i.status == "published" and (i.updated_at or i.created_at).date() >= start]
    to_pick = sum(1 for h in hs if h.status == "pitched")
    to_review = sum(1 for i in items if i.status == "pending_approval")
    failed = sum(1 for i in items if i.status == "failed")
    needs = []
    if not d["keywords"].strip():
        needs.append(("red", "Keywords doc is empty: headlines can't be pitched (Content > Knowledge)."))
    if not d["linkmap"].strip():
        needs.append(("red", "Link map is empty: every internal link would fail the quality gate."))
    if not d["evidence"].strip():
        needs.append(("amber", "Evidence doc is empty: drafts will stay generic."))
    if to_pick:
        needs.append(("amber", f"{to_pick} headlines to approve or reject (Content > This week)."))
    if to_review:
        needs.append(("amber", f"{to_review} drafts passed the quality gate: review and push to the site (Content > Drafts)."))
    if failed:
        needs.append(("red", f"{failed} drafts failed the quality gate (Content > Drafts)."))
    if not cfg["autopilot"]:
        needs.append(("amber", "Content autopilot is off: batches are only made when you click."))
    return {"needs": needs, "headline": ("Posts this " + cfg["cadence"]["per"], f"{len(this_window)}/{cfg['cadence']['count']}"),
            "stats": [("Headlines to pick", to_pick), ("Drafts to review", to_review), ("Failed QA", failed),
                      ("Written so far", len(items))]}
