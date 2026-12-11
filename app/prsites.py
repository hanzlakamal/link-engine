"""Site size + outlet discovery. Size = Tranco top-1M rank (free, research-grade, refreshed weekly, cached on disk).
Every site the radar meets is saved as an outlet; big ones seen repeatedly get their RSS feed watched automatically."""
from __future__ import annotations

import io
import json
import os
import re
import time
import zipfile
from datetime import datetime, timezone
from urllib.parse import urljoin

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import PROutlet

CACHE = os.environ.get("TRANCO_CACHE", "/tmp/tranco_top300k.json")
KEEP = 300_000
_ranks: dict[str, int] | None = None
TIERS = [(1_000, "Mega"), (10_000, "Major"), (50_000, "Large"), (300_000, "Mid")]
WATCH_RANK, WATCH_HITS, MAX_WATCHED = 50_000, 2, 80


def tier(rank: int | None) -> str:
    return next((t for lim, t in TIERS if rank and rank <= lim), "")


def ranks(refresh: bool = False) -> dict[str, int]:
    global _ranks
    if _ranks is not None and not refresh:
        return _ranks
    if not refresh and os.path.exists(CACHE) and time.time() - os.path.getmtime(CACHE) < 7 * 86400:
        with open(CACHE, encoding="utf-8") as f:
            _ranks = json.load(f)
        return _ranks
    try:
        r = httpx.get("https://tranco-list.eu/top-1m.csv.zip", timeout=120, follow_redirects=True)
        r.raise_for_status()
        z = zipfile.ZipFile(io.BytesIO(r.content))
        out = {}
        for line in z.read(z.namelist()[0]).decode().splitlines()[:KEEP]:
            n, d = line.split(",", 1)
            out[d.strip().lower()] = int(n)
        with open(CACHE, "w", encoding="utf-8") as f:
            json.dump(out, f)
        _ranks = out
    except (httpx.HTTPError, OSError, ValueError, zipfile.BadZipFile):
        _ranks = _ranks or {}
    return _ranks


def rank(domain: str) -> int | None:
    d = (domain or "").lower().removeprefix("www.")
    rk = ranks()
    while d.count(".") >= 1:
        if d in rk:
            return rk[d]
        d = d.split(".", 1)[1]  # news.bbc.co.uk -> bbc.co.uk
    return None


def note_outlet(s: Session, domain: str, channel: str = "", kind: str = "") -> PROutlet | None:
    """Save/refresh a discovered site in the outlets database."""
    from app import prcrm
    o = prcrm.outlet_for(s, domain)
    if not o:
        return None
    d = dict(o.data or {})
    d["hits"] = int(d.get("hits") or 0) + 1
    d["last_seen"] = datetime.now(timezone.utc).isoformat()
    d.setdefault("first_seen", d["last_seen"])
    d.setdefault("found_via", channel or "radar")
    o.data = d
    if o.rank is None:
        o.rank = rank(o.domain)
    if kind and not o.kind:
        o.kind = kind
    return o


FEED_LINK = re.compile(r'<link[^>]+type="application/(?:rss|atom)\+xml"[^>]*>', re.I)


def find_feed(c: httpx.Client, domain: str) -> str:
    base = f"https://{domain}/"
    try:
        r = c.get(base, timeout=15)
        for tag in FEED_LINK.findall(r.text[:200_000]):
            if m := re.search(r'href="([^"]+)"', tag):
                return urljoin(str(r.url), m.group(1))
    except httpx.HTTPError:
        pass
    for path in ("feed/", "rss", "feed", "rss.xml", "index.xml"):
        try:
            r = c.get(base + path, timeout=10)
            if r.status_code == 200 and re.search(r"<(rss|feed)[ >]", r.text[:2000]):
                return str(r.url)
        except httpx.HTTPError:
            continue
    return ""


def auto_watch(s: Session, c: httpx.Client, limit: int = 5) -> list[str]:
    """Big sites seen repeatedly and not yet tried: discover + watch their feed."""
    watched = sum(1 for o in s.scalars(select(PROutlet).where(PROutlet.rank.is_not(None), PROutlet.rank <= WATCH_RANK)) if (o.data or {}).get("watch"))
    if watched >= MAX_WATCHED:
        return []
    added = []
    for o in s.scalars(select(PROutlet).where(PROutlet.rank.is_not(None), PROutlet.rank <= WATCH_RANK).order_by(PROutlet.rank)):
        d = o.data or {}
        if d.get("feed_tried") or int(d.get("hits") or 0) < WATCH_HITS:
            continue
        feed = find_feed(c, o.domain)
        o.data = {**d, "feed_tried": True, "feed": feed, "watch": bool(feed)}
        if feed:
            added.append(o.domain)
        limit -= 1
        if limit <= 0:
            break
    return added


def watched_feeds(s: Session) -> dict[str, str]:
    out = {}
    for o in s.scalars(select(PROutlet).where(PROutlet.rank.is_not(None), PROutlet.rank <= WATCH_RANK).order_by(PROutlet.rank)):
        d = o.data or {}
        if d.get("watch") and d.get("feed"):
            out[o.name or o.domain] = d["feed"]
        if len(out) >= MAX_WATCHED:
            break
    return out
