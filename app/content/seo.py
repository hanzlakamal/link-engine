"""SEO brain for the Content section: site pages from the sitemap, internal link planning and pro link checks.

Principles (all tunable per client in settings["content"]["internal_links"]):
- Links are planned BEFORE writing (relevance + quotas + budgets), the writer places them naturally, QA verifies.
- Density scales with length (links per 1,000 words), not a flat count.
- Hub and spoke: each post links up to its most relevant hub (category / collection / pillar).
- Product share: a set share of links goes to money pages (products / collections); the rest to guides and hubs.
- No over-linking: a page gets at most N new internal links from new posts per 30 days; never twice in one post.
- Anchor mix: mostly descriptive, some partial match, rare exact match, some branded/natural; exact anchors are not
  reused for the same page across posts.
- Money links stay out of the first paragraph unless allowed (it reads as an ad and dilutes the intro).
- After publishing, older relevant posts are suggested to link back to the new one (link equity flows both ways).
"""
from __future__ import annotations

import datetime as dt
import re
from xml.etree import ElementTree as ET

import httpx

PAGE_TYPES = ("pillar", "category", "collection", "product", "post", "page")
MONEY = ("product", "collection")
HUBS = ("pillar", "category", "collection")
SYNC_MARK = "# --- synced from sitemap (Sync pages replaces everything below this line) ---"
STOP = set("a an and are as at be best by for from how in is it of on or the to vs what when why with your you our this that".split())
LINK_RE = re.compile(r"(?<!!)\[([^\]]+)\]\(([^)\s]+)\)")


# ------------------------------------------------------------------ pages
def _type_for(url: str, source: str = "") -> str:
    u, src = url.lower(), source.lower()
    if "product_cat" in src or "/product-category/" in u or "category" in src and "product" in src:
        return "category"
    if "product" in src and "collection" not in src or "/product/" in u or "/products/" in u:
        return "product"
    if "collection" in src or "/collections/" in u:
        return "collection"
    if "category" in src or "/category/" in u:
        return "category"
    if "post" in src or "blog" in src or "/blogs/" in u or re.search(r"/\d{4}/\d{2}/", u):
        return "post"
    return "page"


def _title_from(url: str) -> str:
    slug = url.rstrip("/").rsplit("/", 1)[-1]
    return re.sub(r"[-_]+", " ", slug).strip().capitalize() or url


def sync_pages(domain: str, limit: int = 3000, max_products: int = 1500) -> list[tuple[str, str, str]]:
    """Read the site's sitemap(s) and classify every URL. Returns [(type, url, title)]."""
    from app.auth import assert_public_url

    base = f"https://{domain.strip().removeprefix('https://').removeprefix('http://').strip('/')}"
    assert_public_url(base)
    out: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    with httpx.Client(timeout=30, follow_redirects=True, headers={"User-Agent": "BuzzScoutsEngine/2.0"}) as c:
        queue = []
        for path in ("/sitemap_index.xml", "/sitemap.xml", "/wp-sitemap.xml"):
            r = c.get(base + path)
            if r.status_code == 200 and "<" in r.text[:200]:
                queue.append((base + path, r.text))
                break
        while queue and len(out) < limit:
            src, xml = queue.pop(0)
            try:
                root = ET.fromstring(xml.encode())
            except ET.ParseError:
                continue
            locs = [e.text.strip() for e in root.iter() if e.tag.endswith("loc") and e.text]
            if root.tag.endswith("sitemapindex"):
                # hubs first, then posts and pages, products last (they can number in the thousands)
                rank = lambda u: (0 if any(x in u for x in ("product_cat", "category", "collection")) else
                                  2 if "product" in u else 1)  # noqa: E731
                children = sorted((u for u in locs[:60] if not any(x in u for x in ("author", "tag-sitemap", "post_tag", "image"))), key=rank)
                for loc in children:
                    r = c.get(loc)
                    if r.status_code == 200:
                        queue.append((loc, r.text))
                continue
            for loc in locs:
                if loc in seen or len(out) >= limit:
                    continue
                t = _type_for(loc, src)
                if t == "product" and sum(1 for x in out if x[0] == "product") >= max_products:
                    continue
                seen.add(loc)
                out.append((t, loc, _title_from(loc)))
    return out


def linkmap_text(existing: str, pages: list[tuple[str, str, str]]) -> str:
    """Keep the hand-written top part (pillars, priorities, notes), replace the synced part."""
    manual = existing.split(SYNC_MARK)[0].rstrip()
    synced = "\n".join(f"{t} | {u} | {title}" for t, u, title in pages)
    return (manual + "\n\n" if manual else "# type | url | title   (start a line with ! to mark a priority page; type 'pillar' for hub pages)\n\n") \
        + SYNC_MARK + "\n" + synced + "\n"


def parse_pages(linkmap: str) -> list[dict]:
    pages, seen = [], set()
    for line in linkmap.splitlines():
        raw = line.strip()
        if not raw or raw.startswith("#"):
            continue
        prio = raw.startswith("!")
        raw = raw.lstrip("!").strip()
        url = next((t.rstrip(".,;)") for t in raw.replace("(", " ").split() if t.startswith(("http://", "https://", "/"))), "")
        if not url or url in seen:
            continue
        seen.add(url)
        parts = [p.strip() for p in raw.split("|")]
        ptype = parts[0].lower() if len(parts) >= 2 and parts[0].lower() in PAGE_TYPES else _type_for(url)
        title = parts[2] if len(parts) >= 3 and parts[2] else (re.sub(r"https?://\S+", "", raw).strip(" -|:") or _title_from(url))
        pages.append({"url": url, "type": ptype, "title": title, "priority": prio or ptype == "pillar"})
    return pages


# ------------------------------------------------------------------ planning
def _tokens(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(w) > 2 and w not in STOP}


def _usage(recent_links: list[tuple[str, str, dt.datetime]], days: int = 30) -> dict[str, int]:
    cut = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    n: dict[str, int] = {}
    for url, _a, when in recent_links:
        if when and (when if when.tzinfo else when.replace(tzinfo=dt.timezone.utc)) >= cut:
            n[url] = n.get(url, 0) + 1
    return n


def link_range(cfg: dict, words: int) -> tuple[int, int]:
    il = cfg["internal_links"]
    if not il.get("enabled", True):
        return 0, 0
    lo, hi = il.get("per_1000", [3, 6])
    k = max(words, 300) / 1000
    return max(1, int(lo * k)), max(2, round(hi * k + 0.49))


def plan_links(cfg: dict, pages: list[dict], topic: str, words: int, recent_links: list, exclude: str = "") -> list[dict]:
    """Pick internal link targets for a new post: relevance, hub first, product share, 30-day budget, anchor styles."""
    il = cfg["internal_links"]
    if not il.get("enabled", True) or not pages:
        return []
    lo, hi = link_range(cfg, words)
    n = max(lo, min(hi, round((lo + hi) / 2)))
    used = _usage(recent_links, 30)
    budget = int(il.get("max_per_page_30d", 3))
    want = _tokens(topic)

    def score(p):
        s = len(want & _tokens(p["title"] + " " + p["url"])) * 3
        return s + (2 if p["priority"] else 0) + (1 if p["type"] in HUBS else 0)

    pool = [p for p in pages if p["url"] != exclude and used.get(p["url"], 0) < budget]
    ranked = sorted(pool, key=score, reverse=True)
    relevant = [p for p in ranked if score(p) >= 3] or ranked[: n * 2]
    picked: list[dict] = []
    hub = next((p for p in relevant if p["type"] in HUBS), None)
    if hub:
        picked.append({**hub, "role": "hub (link up to the topic's main page)"})
    n_money = round(n * float(il.get("product_share", 30)) / 100)
    for p in relevant:
        if sum(1 for x in picked if x["type"] in MONEY) >= n_money:
            break
        if p["type"] in MONEY and p not in picked:
            picked.append({**p, "role": "money page (where it genuinely helps the reader decide)"})
    for p in relevant:
        if len(picked) >= n:
            break
        if p["type"] not in MONEY and all(p["url"] != x["url"] for x in picked):
            picked.append({**p, "role": "supporting guide / page"})
    mix = il.get("anchor_mix", {"descriptive": 55, "partial": 25, "exact": 5, "branded": 15})
    styles = [k for k, v in sorted(mix.items(), key=lambda kv: -kv[1]) for _ in range(max(0, round(v / 100 * len(picked) + 0.25)))]
    styles = (styles + ["descriptive"] * len(picked))[: len(picked)]
    for p, st in zip(picked, styles):
        p["anchor_style"] = st
    return picked[:hi]


def plan_prompt(plan: list[dict], cfg: dict, words: int) -> str:
    il = cfg["internal_links"]
    if not il.get("enabled", True):
        return "## Internal links\nThis client does NOT want internal links in posts. Use none."
    lo, hi = link_range(cfg, words)
    lines = "\n".join(f"- {p['url']} ({p['type']}: {p['title']}) · role: {p['role']} · anchor style: {p['anchor_style']}" for p in plan)
    return (f"## Internal link plan (use these, placed where they genuinely help the reader)\n{lines or '- no suitable pages'}\n"
            f"Rules: {lo}-{hi} internal links in total; never link the same URL twice; anchors must read naturally in the "
            f"sentence (descriptive = says what the reader gets; partial = includes part of the target's topic; exact = the "
            f"target's main keyword, use at most once; branded = brand/product name). "
            + ("" if il.get("money_in_first_paragraph") else "No product/collection links in the first paragraph. ")
            + "Spread links through the body, not bunched at the end. Only use URLs from the plan or the link map.")


# ------------------------------------------------------------------ checks (on top of the ported QA gate)
def links_in(md: str) -> list[tuple[str, str]]:
    return [(a.strip(), u) for a, u in LINK_RE.findall(md)]


def check(md: str, cfg: dict, pages: list[dict], recent_links: list, words: int, domain: str) -> list[tuple[str, str, str]]:
    """Returns [(level, code, message)]."""
    il, out = cfg["internal_links"], []
    by_url = {p["url"]: p for p in pages}
    host = domain.lower().removeprefix("www.")
    internal = [(a, u) for a, u in links_in(md) if u.startswith("/") or host in u.lower()]
    external = [(a, u) for a, u in links_in(md) if (a, u) not in internal]
    lo, hi = link_range(cfg, words)
    if not il.get("enabled", True):
        if internal:
            out.append(("fail", "links_not_wanted", f"{len(internal)} internal links, but this client wants none"))
        return out
    if not lo <= len(internal) <= hi:
        out.append(("fail", "link_density", f"{len(internal)} internal links for {words} words, target {lo}-{hi}"))
    urls = [u for _, u in internal]
    dupes = {u for u in urls if urls.count(u) > 1}
    if dupes:
        out.append(("fail", "same_page_twice", "linked more than once: " + ", ".join(sorted(dupes))[:200]))
    used = _usage(recent_links, 30)
    over = [u for u in set(urls) if used.get(u, 0) >= int(il.get("max_per_page_30d", 3))]
    if over:
        out.append(("warn", "page_over_budget", "already linked a lot in the last 30 days: " + ", ".join(over)[:200]))
    if internal:
        money = sum(1 for _, u in internal if by_url.get(u, {}).get("type") in MONEY)
        share = round(100 * money / len(internal))
        target = int(il.get("product_share", 30))
        if abs(share - target) > 25:
            out.append(("warn", "product_share", f"{share}% of internal links go to products/collections, target ~{target}%"))
    first = next((blk for blk in re.split(r"\n\s*\n", re.sub(r"^---.*?---\s*", "", md, flags=re.S)) if blk.strip() and not blk.lstrip().startswith("#")), "")
    if not il.get("money_in_first_paragraph") and any(by_url.get(u, {}).get("type") in MONEY for _, u in links_in(first)):
        out.append(("warn", "money_link_intro", "product/collection link in the first paragraph"))
    past = {(a.lower(), u) for u, a, when in recent_links}
    reused = [a for a, u in internal if (a.lower(), u) in past and len(a.split()) <= 4]
    if reused:
        out.append(("warn", "anchor_reused", "same short anchor already used for the same page: " + ", ".join(reused)[:160]))
    if len(external) > int(cfg.get("max_outbound", 3)):
        out.append(("warn", "too_many_outbound", f"{len(external)} outbound links (max {cfg.get('max_outbound', 3)})"))
    return out


def link_backs(pages: list[dict], topic: str, new_url: str, n: int = 3) -> list[dict]:
    """Older posts/guides that should link TO the new post (pass equity to fresh content)."""
    want = _tokens(topic)
    cands = [(len(want & _tokens(p["title"] + " " + p["url"])), p) for p in pages
             if p["type"] in ("post", "pillar", "page") and p["url"] != new_url]
    return [p for s, p in sorted(cands, key=lambda x: -x[0]) if s >= 2][:n]
