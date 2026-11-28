"""Images for Content posts: the writer leaves [NEEDS IMAGE: what the photo shows | alt text] where a picture helps;
on delivery each one is filled from free stock (Pexels) and, for WordPress, uploaded into the site's media library
(SEO filename + alt text, first image = featured image). Clients set images.source: stock | media_only | none.
Final picture choices are made in WordPress / Shopify, not here.
"""
from __future__ import annotations

import re

import httpx

NOTE_RE = re.compile(r"\[NEEDS IMAGE:\s*([^\]]*)\]")
NOISE = re.compile(r"^(a |an |the )?(featured |hero |inline |header )?(image|photo|picture)( showing| of| with)?\s*", re.I)


def parse_note(text: str) -> tuple[str, str] | None:
    """'what it shows | alt text' -> (search query, alt). Notes that are instructions, not pictures, return None."""
    desc, _, alt = text.partition("|")
    desc = desc.strip()
    if not desc or re.search(r"\balt text\b|media\.md|once the", desc, re.I) and "|" not in text:
        return None
    query = NOISE.sub("", desc.split(".")[0]).strip(" ,;:")
    query = " ".join(query.split()[:8])
    if len(query) < 3:
        return None
    return query, (alt.strip() or desc.split(".")[0].strip())[:150]


def search_pexels(key: str, query: str, used: set[str], n: int = 1) -> list[dict]:
    r = httpx.get("https://api.pexels.com/v1/search", params={"query": query, "per_page": 15, "orientation": "landscape"},
                  headers={"Authorization": key}, timeout=20)
    if r.status_code != 200:
        raise RuntimeError(f"Pexels {r.status_code}: {r.text[:120]}")
    out = []
    for ph in r.json().get("photos", []):
        if str(ph["id"]) in used:
            continue
        out.append({"id": str(ph["id"]), "url": ph["src"].get("large2x") or ph["src"]["large"], "photographer": ph.get("photographer", ""),
                    "page": ph.get("url", "")})
        if len(out) >= n:
            break
    return out


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:60] or "image"


def wp_upload(client: httpx.Client, site: str, auth: tuple, img_url: str, filename: str, alt: str, caption: str) -> dict:
    """Download a stock photo and upload it into the WordPress media library. -> {id, url}"""
    data = httpx.get(img_url, timeout=40, follow_redirects=True).content
    r = client.post(f"{site}/wp-json/wp/v2/media", auth=auth, content=data,
                    headers={"Content-Disposition": f'attachment; filename="{filename}.jpg"', "Content-Type": "image/jpeg"})
    if r.status_code >= 300:
        raise RuntimeError(f"WordPress media {r.status_code}: {r.text[:150]}")
    m = r.json()
    client.post(f"{site}/wp-json/wp/v2/media/{m['id']}", auth=auth, json={"alt_text": alt, "caption": caption, "title": alt[:80]})
    return {"id": m["id"], "url": m.get("source_url", "")}


def fill(md: str, *, key: str, used: set[str], upload=None, max_images: int = 4) -> tuple[str, dict | None, list[str]]:
    """Replace image notes with real photos. upload(img_url, filename, alt, caption) -> {id, url} (WordPress) or None.
    Returns (markdown, featured {id?, url, alt} or None, photo ids used). Notes it can't fill are left for strip_needs()."""
    featured, ids, count = None, [], 0

    def one(m):
        nonlocal featured, count
        parsed = parse_note(m.group(1))
        if not parsed or count >= max_images or not key:
            return m.group(0)
        query, alt = parsed
        try:
            photos = search_pexels(key, query, used | set(ids))
        except Exception:  # noqa: BLE001  stock search down: leave the note, post still goes out
            return m.group(0)
        if not photos:
            return m.group(0)
        ph = photos[0]
        caption = f"Photo: {ph['photographer']} / Pexels" if ph["photographer"] else "Photo: Pexels"
        url = ph["url"]
        media = None
        if upload:
            try:
                media = upload(ph["url"], slugify(alt), alt, caption)
                url = media["url"] or url
            except Exception:  # noqa: BLE001  upload failed: hotlink is allowed by Pexels
                media = None
        ids.append(ph["id"])
        count += 1
        if featured is None:
            featured = {"id": (media or {}).get("id"), "url": url, "alt": alt}
            return ""  # first image = featured image (shown by the theme), not repeated in the body
        return f"![{alt}]({url})\n*{caption}*"

    out = NOTE_RE.sub(one, md)
    return out, featured, ids
