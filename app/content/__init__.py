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
    "autopilot": False,  # True = batches are pitched and approved headlines drafted (and delivered) by themselves
    # How finished posts reach the site: manual = copy HTML yourself; draft = unpublished draft on the site;
    # publish = published automatically after passing QA (only for sites you own / fully trust).
    "delivery": "draft",
    # What the content is for. linkable_assets = few, genuinely valuable pieces people cite and link to.
    "goal": "linkable_assets",  # linkable_assets | rankings | mixed
    "cadence": {"count": 1, "per": "week"},  # quality over quantity
    "word_count": {"min": 1300, "max": 2200},
    "headlines": {"overpitch": 3},
    "max_outbound": 3,  # links to trusted outside sources (studies, official data); more reads as a link farm
    "images": {"source": "stock", "min": 1, "max": 4},  # stock = free Pexels photos; media_only = media doc; none
    "internal_links": {"enabled": True, "per_1000": [3, 6], "product_share": 30, "max_per_page_30d": 3,
                       "anchor_mix": {"descriptive": 55, "partial": 25, "exact": 5, "branded": 15},
                       "money_in_first_paragraph": False, "min": 3, "max": 6},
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


GOALS = {
    "linkable_assets": (
        "GOAL: linkable assets, quality over quantity. Every pitch must be something other sites would cite or link to: "
        "original data or a mini-study from the client's own evidence, a definitive guide that beats page one, a free "
        "tool / template / checklist, an honest tested comparison, or expert insight only this business can give. "
        "No thin listicles, no rewrites of what already ranks. For each pitch, name the asset type and WHO would link "
        "to it (types of sites / journalists / communities) and why."),
    "rankings": ("GOAL: rankings and buyers. Pitch posts that win specific commercial and informational queries from "
                 "keywords.md where page one has a real gap, with clear paths to the products."),
    "mixed": ("GOAL: mix. Roughly one linkable asset (original data, definitive guide, tool, tested comparison) for every "
              "two ranking posts. Label each pitch's asset type and who would link to it."),
}
DRAFT_GOALS = {
    "linkable_assets": ("This is a LINKABLE ASSET. Make it the best page on the internet for this topic: original angle, "
                        "concrete numbers and examples from evidence.md, clear structure people can quote (definitions, "
                        "tables, steps, a summary box), cite trusted outside sources where facts need support. Earn the link."),
    "rankings": "Write to rank and convert: answer the query fast, then go deeper than page one, with clear product paths.",
    "mixed": "Follow the headline spec's asset type: linkable asset pieces must be citable; ranking pieces must answer fast.",
}


IMAGE_RULES = {
    "stock": ("## Images\nThis client uses free stock photos, picked automatically on delivery. Where a picture genuinely helps "
              "the reader (the FIRST one becomes the featured image), put a line on its own: "
              "[NEEDS IMAGE: what the photo shows, 3-8 plain words | alt text that describes it for screen readers]. "
              "{n} images at most. Describe scenes stock libraries have (people, objects, settings), never brand products. "
              "Do not write image URLs or frontmatter image_url."),
    "media_only": ("## Images\nUse ONLY images from media.md (real photos of this client). If the right one doesn't exist, write "
                   "[NEEDS IMAGE: what is needed] and a human adds it."),
    "none": "## Images\nThis client doesn't want images in posts. Use none.",
}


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

    def pages(self) -> list[dict]:
        from app.content import seo

        return seo.parse_pages(self._docs["linkmap"])

    def recent_links(self) -> list[tuple[str, str, dt.datetime]]:
        """(url, anchor, when) for internal links placed by earlier posts (90 days): link budgets and anchor reuse."""
        cut = utcnow() - dt.timedelta(days=90)
        out = []
        for it in self.s.scalars(select(ContentItem).where(ContentItem.project_id == self.project.id, ContentItem.channel == "content",
                                                           ContentItem.created_at >= cut, ContentItem.status != "rejected")):
            for link in (it.data or {}).get("links", []):
                out.append((link.get("url", ""), link.get("anchor", ""), it.created_at))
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
                                 "confidence": "str", "asset_type": "str", "who_links": "str"}}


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
    prompt = (GOALS.get(cl.cfg.get("goal"), GOALS["linkable_assets"]) + "\n\n"
              f"Client: {project.name} ({project.domain}). Pitch exactly {n} headlines for this window "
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

    from app.content import seo

    project = s.get(Project, h.project_id)
    cl = Client(s, project)
    d = cl._docs
    wc = cl.cfg["word_count"]
    target_words = (int(wc["min"]) + int(wc["max"])) // 2
    lo, hi = seo.link_range(cl.cfg, target_words)
    cl.cfg["internal_links"]["min"], cl.cfg["internal_links"]["max"] = lo, hi  # the ported QA gate reads these
    pages, recent = cl.pages(), cl.recent_links()
    topic = " ".join(str((h.data or {}).get(k, "")) for k in ("primary_keyword", "cluster", "angle")) + " " + h.title
    plan = seo.plan_links(cl.cfg, pages, topic, target_words, recent, exclude=(h.data or {}).get("refresh_url", ""))
    base = (DRAFT_GOALS.get(cl.cfg.get("goal"), DRAFT_GOALS["linkable_assets"]) + "\n\n"
            + seo.plan_prompt(plan, cl.cfg, target_words) + "\n\n"
            + IMAGE_RULES.get(cl.cfg["images"].get("source", "stock"), "").format(n=cl.cfg["images"].get("max", 4)) + "\n\n"
            f"Outbound links to trusted outside sources: at most {cl.cfg.get('max_outbound', 3)}, only where a fact needs support.\n\n"
            f"Client: {project.name} ({project.domain}). Write the draft for this approved headline.\n\n"
            f"## Approved headline spec\n{json.dumps({'title': h.title, **(h.data or {})}, indent=1)}\n\n"
            f"Word count: {wc['min']}-{wc['max']}. Author: {cl.cfg.get('author') or project.name}.\n"
            f"Banned phrases: {', '.join(cl.cfg.get('banned_phrases') or []) or 'none'}\n\n"
            f"## brand.md\n{d['brand'][:6000]}\n\n## evidence.md\n{d['evidence'][:10000]}\n\n"
            f"## linkmap.md (link ONLY to these, verbatim)\n{d['linkmap'][:10000]}\n\n## media.md (images ONLY from here)\n{d['media'][:8000]}\n\n"
            f"## formats.md\n{d['formats'][:3000]}\n\n"
            "Return ONLY the finished markdown file: the frontmatter block, then '# H1', then the body. No commentary.")
    md = ai.complete(base, system=skill("draft-writer"), premium=True, max_tokens=16000).strip()
    md = re.sub(r"^```(?:markdown)?\s*\n|\n```\s*$", "", md)
    def gate(md: str):
        meta, body = parse_front(md)
        found = qa.run(md, cl, meta)
        words = qa.word_count(body)
        found += [qa.Finding(lv, code, msg) for lv, code, msg in seo.check(md, cl.cfg, pages, recent, words, project.domain)]
        return meta, found

    meta, findings = gate(md)
    if qa.blocked(findings):
        fails = "\n".join(f"- {f.code}: {f.message}" for f in findings if f.level == "fail")
        md = ai.complete(base + f"\n\n## Your previous draft failed the quality gate\n{fails}\n\n## Previous draft\n{md}\n\n"
                         "Fix every failure and return the full corrected markdown file only.",
                         system=skill("draft-writer"), premium=True, max_tokens=16000).strip()
        md = re.sub(r"^```(?:markdown)?\s*\n|\n```\s*$", "", md)
        meta, findings = gate(md)
    failed = qa.blocked(findings)
    host = project.domain.lower().removeprefix("www.")
    placed = [{"url": u, "anchor": a} for a, u in seo.links_in(md) if u.startswith("/") or host in u.lower()]
    item = ContentItem(project_id=project.id, channel="content", content_type="article", title=meta.get("title") or h.title,
                       body="", status="failed" if failed else "pending_approval",
                       data={"markdown": md, "meta": meta, "slug": meta.get("slug", ""), "primary_kw": meta.get("primary_kw", ""),
                             "angle": (h.data or {}).get("angle", ""), "headline_id": h.id, "links": placed,
                             "link_plan": [{k: p[k] for k in ("url", "type", "role", "anchor_style")} for p in plan],
                             "asset_type": (h.data or {}).get("asset_type", ""), "who_links": (h.data or {}).get("who_links", ""),
                             "qa": [{"level": f.level, "code": f.code, "message": f.message} for f in findings]})
    s.add(item)
    s.flush()
    h.content_item_id, h.status = item.id, ("failed" if failed else "drafted")
    return item


# ------------------------------------------------------------------ push to the client's blog (always a draft)
NEEDS_RE = re.compile(r"\[NEEDS (IMAGE|SOURCE)[^\]]*\]")


def needs(md: str) -> list[tuple[str, str]]:
    """Notes the writer left for a human: [NEEDS IMAGE: ...] / [NEEDS SOURCE: ...]."""
    return [(m.group(1).lower(), m.group(0)[1:-1]) for m in NEEDS_RE.finditer(md or "")]


def strip_needs(md: str) -> str:
    """Notes for humans never reach the site: drop lines that are only a note, remove inline notes."""
    lines = [ln for ln in md.splitlines() if not re.fullmatch(r"\s*[*_>]*\s*\[NEEDS [^\]]*\]\s*[*_]*\s*", ln)]
    return re.sub(r"\s*\[NEEDS (IMAGE|SOURCE)[^\]]*\]", "", "\n".join(lines))


def to_html(markdown_body: str) -> str:
    import markdown as md_lib

    return md_lib.markdown(strip_needs(markdown_body), extensions=["tables", "sane_lists"])


def _used_photos(project: Project) -> set[str]:
    return set(((project.settings or {}).get("content") or {}).get("used_photos", []))


def _remember_photos(project: Project, ids: list[str]) -> None:
    if not ids:
        return
    st = json.loads(json.dumps(project.settings or {}))
    cs = st.setdefault("content", {})
    cs["used_photos"] = (cs.get("used_photos", []) + ids)[-1000:]
    project.settings = st


def _filled(s: Session | None, item: ContentItem, project: Project, upload=None) -> tuple[str, dict | None]:
    """Markdown with stock photos filled in (once per item: the result is remembered on the item)."""
    from app.config import get_settings
    from app.content import images

    d = item.data or {}
    md = d.get("markdown", "")
    if d.get("filled_md") and not upload:
        return d["filled_md"], d.get("featured")
    if settings(project)["images"].get("source", "stock") != "stock" or not get_settings().pexels_api_key:
        return md, None
    out, featured, ids = images.fill(md, key=get_settings().pexels_api_key, used=_used_photos(project), upload=upload,
                                     max_images=int(settings(project)["images"].get("max", 4)))
    _remember_photos(project, ids)
    item.data = {**d, "filled_md": out, "featured": featured, "photos": ids}
    return out, featured


def html_for(item: ContentItem, s: Session | None = None) -> str:
    """Finished post as HTML for manual delivery (stock photos inline, featured image on top)."""
    project = s.get(Project, item.project_id) if s else None
    md, featured = _filled(s, item, project) if project else ((item.data or {}).get("markdown", ""), None)
    meta, body = parse_front(md)
    top = f'<p><img src="{featured["url"]}" alt="{featured["alt"]}"></p>\n' if featured else ""
    return top + to_html(body)


def push_draft(s: Session, item: ContentItem, live: bool | None = None, auto: bool = False) -> tuple[bool, str]:
    """Create the article on the client's Shopify / WordPress blog: unpublished draft, or published when the client's
    delivery mode is 'publish' (live=None reads it from settings)."""
    import httpx

    from app.auth import assert_public_url
    from app.models import PlatformAccount
    from app.security import decrypt

    project = s.get(Project, item.project_id)
    cfg = settings(project)
    if live is None:
        live = cfg.get("delivery") == "publish"
    held = ""
    if live and auto and any(kind == "source" for kind, _n in needs((item.data or {}).get("markdown", ""))):
        live, held = False, " (held as draft: it still has NEEDS SOURCE notes for you)"
    acct = s.scalar(select(PlatformAccount).where(PlatformAccount.project_id == project.id,
                                                  PlatformAccount.platform.in_(("shopify_hub", "wordpress_hub")),
                                                  PlatformAccount.active.is_(True)))
    if acct is None:
        return False, "No blog connected (Accounts: shopify_hub or wordpress_hub)."
    creds = json.loads(decrypt(acct.secret) or "{}")
    site = (acct.data or {}).get("site_url", "").rstrip("/")
    try:
        assert_public_url(site)
    except ValueError as e:
        return False, str(e)
    with httpx.Client(timeout=60) as c:
        upload = None
        if acct.platform == "wordpress_hub":
            from app.content import images

            wp_auth = (creds.get("username", ""), creds.get("password", ""))
            upload = lambda url, fn, alt, cap: images.wp_upload(c, site, wp_auth, url, fn, alt, cap)  # noqa: E731
        md, featured = _filled(s, item, project, upload=upload)
        meta, body = parse_front(md)
        body = re.sub(r"^#\s+.+\n", "", body.lstrip(), count=1)  # H1 = the article title on the blog
        html = to_html(body)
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
            art = {"title": item.title, "body_html": html, "published": bool(live), "author": cfg.get("author") or project.name,
                   "tags": ", ".join(meta.get("tags") or []) if isinstance(meta.get("tags"), list) else meta.get("tags", ""),
                   "summary_html": f"<p>{meta.get('excerpt', '')}</p>" if meta.get("excerpt") else None,
                   "handle": meta.get("slug") or None,
                   "metafields": [m for m in (
                       {"namespace": "global", "key": "title_tag", "type": "single_line_text_field", "value": meta.get("meta_title", "")[:60]},
                       {"namespace": "global", "key": "description_tag", "type": "single_line_text_field",
                        "value": meta.get("meta_description", "")[:160]}) if m["value"]]}
            if meta.get("image_url"):
                art["image"] = {"src": meta["image_url"], "alt": meta.get("image_alt", "")}
            elif featured:
                art["image"] = {"src": featured["url"], "alt": featured["alt"]}
            r = c.post(f"{site}/admin/api/{ver}/blogs/{blog['id']}/articles.json", headers=hdr,
                       json={"article": {k: v for k, v in art.items() if v not in (None, "", [])}})
            if r.status_code >= 300:
                return False, f"Shopify {r.status_code}: {r.text[:200]}"
            a = r.json()["article"]
            public = (acct.data or {}).get("public_url", "").rstrip("/") or f"https://{project.domain}"
            item.published_url = f"{public}/blogs/{blog['handle']}/{a['handle']}" if live else f"{site}/admin/articles/{a['id']}"
            _after_push(s, project, item, live)
            return True, f"{'Published' if live else 'Draft created'} on Shopify ({blog['handle']}){held}"
        auth = (creds.get("username", ""), creds.get("password", ""))
        post = {"title": item.title, "content": html, "status": "publish" if live else "draft", "slug": meta.get("slug") or "",
                "excerpt": meta.get("excerpt", "")}
        if featured and featured.get("id"):
            post["featured_media"] = featured["id"]
        r = c.post(f"{site}/wp-json/wp/v2/posts", auth=auth, json=post)
        if r.status_code >= 300:
            return False, f"WordPress {r.status_code}: {r.text[:200]}"
        item.published_url = r.json().get("link", "")
        _after_push(s, project, item, live)
        return True, f"{'Published' if live else 'Draft created'} on WordPress{held}"


def _after_push(s: Session, project: Project, item: ContentItem, live: bool) -> None:
    """A published post joins the link map (future posts can link to it) and gets link-back suggestions."""
    from app.content import seo

    d = docs(s, project.id)
    pages = seo.parse_pages(d["linkmap"])
    topic = item.title + " " + (item.data or {}).get("primary_kw", "")
    backs = seo.link_backs(pages, topic, item.published_url)
    item.data = {**(item.data or {}), "link_backs": [{"url": p["url"], "title": p["title"]} for p in backs], "live": bool(live)}
    if live and item.published_url and item.published_url not in d["linkmap"]:
        top, sep, rest = d["linkmap"].partition(seo.SYNC_MARK)
        save_doc(s, project.id, "linkmap", f"{top.rstrip()}\npost | {item.published_url} | {item.title}\n\n{sep}{rest}".strip() + "\n")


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
