"""Automated checks between draft and publish (ported from Content Agent core/qa.py; recent drafts come from the DB).

A draft that fails hard checks never reaches the platform or the human.
Soft warnings are reported but don't block.
"""

import difflib
import re


class Finding:
    def __init__(self, level, code, message):
        self.level = level  # "fail" or "warn"
        self.code = code
        self.message = message

    def __repr__(self):
        return f"[{self.level.upper()}] {self.code}: {self.message}"


LINK_RE = re.compile(r"(?<!!)\[([^\]]*)\]\(([^)\s]+)")
IMG_RE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)")
H1_RE = re.compile(r"^#\s+(.+)$", re.MULTILINE)
HEADING_RE = re.compile(r"^#{1,6}\s+", re.MULTILINE)
H2_RE = re.compile(r"^##\s+(.+)$", re.MULTILINE)

# Headings that announce themselves as the end. Fine occasionally; a tell
# when every post on the blog has one.
CLOSER_RE = re.compile(
    r"^##\s*(close|closing|conclusion|final thoughts|wrapping up|in summary|"
    r"to sum up|the bottom line|last word)\b", re.I | re.MULTILINE)

# Phrases that mark a first-person experience claim. Any of these must be
# backed by a line in evidence.md — otherwise the agent has invented a story
# and put it under the client's byline.
EXPERIENCE_MARKERS = [
    "i remember", "last week i", "in my experience", "i've found",
    "i once", "we had a client", "a customer told me", "last time we",
    "i learned this the hard way", "years ago i", "i used to",
]

# Tells that survive every "write like a human" prompt ever written.
AI_TELLS = [
    "delve into", "it's important to note", "in today's fast-paced",
    "in the ever-evolving", "navigate the landscape", "unlock the power",
    "when it comes to", "at the end of the day", "look no further",
    "game-changer", "testament to", "dive deep into", "elevate your",
]


def word_count(markdown):
    text = re.sub(r"```.*?```", "", markdown, flags=re.DOTALL)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = HEADING_RE.sub("", text)
    return len(text.split())


def run(draft_md, project, meta=None):
    """Return a list of Findings. Empty (or warn-only) means ship it."""
    meta = meta or {}
    findings = []
    cfg = project.cfg

    # --- word count ---
    wc = word_count(draft_md)
    lo, hi = cfg["word_count"]["min"], cfg["word_count"]["max"]
    if not lo <= wc <= hi:
        findings.append(
            Finding("fail", "word_count", f"{wc} words, target {lo}-{hi}")
        )

    # --- internal links: count and allowlist ---
    links = [url for _, url in LINK_RE.findall(draft_md)]
    allowed = project.allowed_urls()
    internal = [u for u in links if u.startswith("/") or any(
        u.startswith(a) for a in allowed if a.startswith("http")
    )]
    lmin, lmax = cfg["internal_links"]["min"], cfg["internal_links"]["max"]
    if not lmin <= len(internal) <= lmax:
        findings.append(
            Finding("fail", "link_count",
                    f"{len(internal)} internal links, want {lmin}-{lmax}")
        )
    for url in internal:
        if url not in allowed:
            findings.append(
                Finding("fail", "link_not_in_map",
                        f"{url} is not in linkmap.md — could be a 404")
            )

    # --- primary keyword placement ---
    kw = (meta.get("primary_kw") or "").lower().strip()
    if kw:
        h1 = H1_RE.search(draft_md)
        if not h1:
            findings.append(Finding("fail", "no_h1", "Draft has no H1"))
        elif kw not in h1.group(1).lower():
            findings.append(
                Finding("warn", "kw_not_in_h1",
                        f"'{kw}' not in H1 — fine if the H1 reads better without it")
            )
        body = " ".join(draft_md.split())[:800].lower()
        if kw not in body:
            findings.append(
                Finding("fail", "kw_not_early",
                        f"'{kw}' missing from the first ~100 words")
            )

    # --- images ---
    # Same principle as links: the writer may only use images that exist.
    # An invented CDN URL renders as a broken image in a live post, and
    # stock or AI-generated imagery is off-brand and legally murky.
    images = IMG_RE.findall(draft_md)
    allowed_media = project.allowed_media()

    if allowed_media:
        for alt, url in images:
            base = url.split("&width=")[0]
            if base not in allowed_media:
                findings.append(
                    Finding("fail", "image_not_in_map",
                            f"{url[:80]} is not in media.md — could be invented, "
                            f"stock, or AI-generated")
                )
            if not alt.strip():
                findings.append(
                    Finding("fail", "image_no_alt",
                            f"image has empty alt text: {url[:60]}")
                )
            elif len(alt.strip()) < 15:
                findings.append(
                    Finding("warn", "image_thin_alt",
                            f"alt text is very short ({alt!r}) — describe the "
                            f"image, don't just name the product")
                )

    # Image count is deliberately lenient at the low end. A minimum that
    # can't be met from the media map forces the writer to pad with
    # irrelevant or repeated shots, which is worse than having fewer images.
    # [NEEDS IMAGE: ...] markers are the correct answer to a gap, so they
    # count toward the minimum.
    needs_image = len(re.findall(r"\[NEEDS IMAGE:", draft_md))
    img_min = cfg.get("images", {}).get("min", 0)
    img_max = cfg.get("images", {}).get("max", 12)
    if len(images) > img_max:
        findings.append(
            Finding("fail", "image_count", f"{len(images)} images, max {img_max}")
        )
    elif img_min and (len(images) + needs_image) < img_min:
        findings.append(
            Finding("warn", "image_count",
                    f"{len(images)} images ({needs_image} gaps flagged), "
                    f"target {img_min}")
        )

    seen = {}
    for _, url in images:
        base = url.split("&width=")[0]
        seen[base] = seen.get(base, 0) + 1
    for url, count in seen.items():
        if count > 1:
            findings.append(
                Finding("fail", "image_repeated",
                        f"same image used {count} times — use a different shot "
                        f"or flag [NEEDS IMAGE: ...] instead of repeating")
            )

    if needs_image:
        findings.append(
            Finding("warn", "needs_image",
                    f"{needs_image} image gap(s) flagged for a human — correct "
                    f"behaviour, but the post ships incomplete until filled")
        )

    if meta.get("image_url"):
        base = meta["image_url"].split("&width=")[0]
        if allowed_media and base not in allowed_media:
            findings.append(
                Finding("fail", "featured_image_not_in_map",
                        "frontmatter image_url is not in media.md")
            )
        if not (meta.get("image_alt") or "").strip():
            findings.append(
                Finding("fail", "featured_image_no_alt",
                        "featured image has no image_alt")
            )
    elif allowed_media:
        findings.append(
            Finding("warn", "no_featured_image",
                    "no image_url in frontmatter — the blog index card will "
                    "render without a thumbnail")
        )

    # --- structural sameness against this client's recent posts ---
    # A blog where every post has identical architecture reads as generated
    # however good the sentences are. Voice should be constant; bones
    # shouldn't be.
    # Platform: recent drafts come from the database as (slug, markdown), newest first.
    recent = [(sl, md) for sl, md in project.recent_drafts() if sl != (meta.get("slug") or "")][:4]

    own_h2 = [h.strip().lower() for h in H2_RE.findall(draft_md)]
    if own_h2 and recent:
        for name, other in recent:
            other_h2 = [h.strip().lower() for h in H2_RE.findall(other)]
            if not other_h2:
                continue
            shape = difflib.SequenceMatcher(
                None, " | ".join(own_h2), " | ".join(other_h2)
            ).ratio()
            overlap = len(set(own_h2) & set(other_h2))
            if shape > 0.55 or overlap >= 3:
                findings.append(
                    Finding("warn", "same_skeleton",
                            f"section structure closely mirrors {name} "
                            f"({overlap} shared headings) — vary the shape, "
                            f"not the voice")
                )
                break

    # Closing-heading habit: fine once, a tell every time.
    if CLOSER_RE.search(draft_md):
        closers = sum(
            1 for _, other in recent
            if CLOSER_RE.search(other)
        )
        if closers >= 2:
            findings.append(
                Finding("warn", "always_closes_same",
                        f"{closers} of the last {len(recent)} posts also end on a "
                        f"summary heading — try ending on the last real point")
            )

    # Links bunched at the end = added after writing, not written in.
    if len(links) >= 3:
        positions = []
        for _, url in LINK_RE.findall(draft_md):
            idx = draft_md.find("](" + url)
            if idx >= 0:
                positions.append(idx / max(len(draft_md), 1))
        if positions and min(positions) > 0.66:
            findings.append(
                Finding("warn", "links_all_at_end",
                        "every internal link sits in the last third — place "
                        "them where the argument touches the product")
            )

    lowered = draft_md.lower()

    # --- banned phrases (per client) + universal AI tells ---
    for phrase in cfg.get("banned_phrases", []):
        if phrase.lower() in lowered:
            findings.append(
                Finding("fail", "banned_phrase", f"client banned: {phrase!r}")
            )
    for tell in AI_TELLS:
        if tell in lowered:
            findings.append(Finding("warn", "ai_tell", f"{tell!r}"))

    # --- unsourced first-person claims ---
    # This is the check that matters most. If the draft says "I remember one
    # time...", there had better be a real story in evidence.md behind it.
    #
    # Matching is whole-word only. Substring matching produced false negatives:
    # "check" matched "checking" in a boilerplate evidence line and waved a
    # fully invented anecdote straight through.
    evidence = project.evidence.lower()
    evidence_words = set(re.findall(r"[a-z]{4,}", evidence))

    GENERIC = {
        "about", "after", "again", "being", "before", "check", "could",
        "every", "first", "going", "great", "might", "never",
        "other", "right", "still", "their", "there", "these", "thing",
        "think", "those", "under", "where", "which", "while", "would",
        "really", "actually", "something", "someone", "people", "little",
    }

    for marker in EXPERIENCE_MARKERS:
        for match in re.finditer(re.escape(marker), lowered):
            snippet = lowered[match.start():match.start() + 200]
            words = [
                w for w in re.findall(r"[a-z]{5,}", snippet)
                if w not in marker and w not in GENERIC
            ]
            hits = sum(1 for w in words[:15] if w in evidence_words)
            if hits < 2:
                findings.append(
                    Finding("fail", "unsourced_claim",
                            f"'{marker}...' has no backing in evidence.md — "
                            f"either source it or cut it")
                )
                break

    # --- angle cannibalization against what's already live ---
    title = meta.get("title", "")
    own_slug = (meta.get("slug") or "").strip("/")
    for row in project.published():
        prior = row.get("title", "")
        if not prior:
            continue
        # Skip this draft's own row. Once publish.py logs a draft, re-running
        # QA on it would otherwise trip a 100% self-match — which every
        # refresh and every re-check would hit.
        row_url = row.get("url", "")
        if own_slug and row_url.rstrip("/").endswith("/" + own_slug):
            continue
        ratio = difflib.SequenceMatcher(
            None, title.lower(), prior.lower()
        ).ratio()
        if ratio > 0.72:
            findings.append(
                Finding("fail", "cannibalization",
                        f"Too close to live post {prior!r} ({row.get('url','')})")
            )
        elif row.get("primary_kw", "").lower() == kw and kw:
            findings.append(
                Finding("warn", "shared_keyword",
                        f"Same primary keyword as {prior!r} — consider a refresh instead")
            )

    return findings


def blocked(findings):
    return any(f.level == "fail" for f in findings)
