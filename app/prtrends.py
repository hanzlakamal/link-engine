"""Free search-demand studies from Google Trends (relative interest, up to 5 searches compared), same dataset shape as prsearch."""
from __future__ import annotations

import json
import time

import httpx

BASE = "https://trends.google.com/trends/api"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]
GEOS = {"US": "US state", "GB": "UK nation/region", "CA": "Canadian province", "AU": "Australian state"}


def _client() -> httpx.Client:
    c = httpx.Client(timeout=30, follow_redirects=True, headers={"User-Agent": UA, "Accept-Language": "en-US"})
    c.get("https://trends.google.com/trends/?geo=US")  # cookies
    return c


def _json(text: str) -> dict:
    return json.loads(text[text.index("{"):])


def _get(c: httpx.Client, path: str, params: dict, tries: int = 4) -> dict:
    for i in range(tries):
        r = c.get(BASE + path, params={"hl": "en-US", "tz": "0", **params})
        if r.status_code == 200:
            return _json(r.text)
        if r.status_code == 429 and i < tries - 1:
            time.sleep(4 * (i + 1))
            continue
        raise RuntimeError(f"Google Trends {path}: {r.status_code} (rate limited, try again in a few minutes)" if r.status_code == 429 else f"Google Trends {path}: {r.status_code}")
    raise RuntimeError("Google Trends unavailable")


def fetch(keywords: list[str], geo: str = "US", c: httpx.Client | None = None) -> tuple[list[dict], list[dict]]:
    c = c or _client()
    req = {"comparisonItem": [{"keyword": k, "geo": geo, "time": "today 12-m"} for k in keywords], "category": 0, "property": ""}
    widgets = _get(c, "/explore", {"req": json.dumps(req)})["widgets"]
    w = {x["id"]: x for x in widgets}
    geo_rows = _get(c, "/widgetdata/comparedgeo", {"req": json.dumps(w["GEO_MAP"]["request"]), "token": w["GEO_MAP"]["token"]})["default"]["geoMapData"]
    ts = _get(c, "/widgetdata/multiline", {"req": json.dumps(w["TIMESERIES"]["request"]), "token": w["TIMESERIES"]["token"]})["default"]["timelineData"]
    return geo_rows, ts


def study(keywords: list[str], geo: str = "US", c: httpx.Client | None = None) -> dict:
    keywords = [k.strip().lower() for k in keywords if k.strip()][:5]
    if len(keywords) < 2:
        raise ValueError("Give 2 to 5 searches to compare")
    geo_rows, ts = fetch(keywords, geo, c)
    return build_dataset(keywords, geo, geo_rows, ts)


def build_dataset(keywords: list[str], geo: str, geo_rows: list[dict], ts: list[dict]) -> dict:
    unit = GEOS.get(geo, "region")
    lines = [f"Dataset: Google Trends, last 12 months, comparing {len(keywords)} searches across each {unit} ({geo}).",
             "Share = that search's share of interest among these searches in the region (Google Trends relative data, not search counts)."]
    raw = {"top_by_region": {}, "share": {}}
    lines.append(f"\nTop search in each {unit}:")
    for g in geo_rows:
        vals = g.get("value") or []
        has = g.get("hasData") or [True] * len(vals)
        if not vals or not any(has) or sum(vals) == 0:
            continue
        shares = {k: v for k, v, h in zip(keywords, vals, has) if h}
        if len(shares) < 2:
            continue  # only one search had data: no fair comparison
        top = max(shares, key=shares.get)
        raw["top_by_region"][g["geoName"]] = top
        raw["share"][g["geoName"]] = shares
        lines.append(f"- {g['geoName']}: '{top}' {shares[top]}%")
    lines.append(f"\n{unit.capitalize()}s where each search has its highest share:")
    for k in keywords:
        ranked = sorted(((sh.get(k, 0), r) for r, sh in raw["share"].items()), reverse=True)[:5]
        if ranked and ranked[0][0] > 0:
            lines.append(f"- {k}: " + ", ".join(f"{r} {v}%" for v, r in ranked))
    counts = {}
    for k in raw["top_by_region"].values():
        counts[k] = counts.get(k, 0) + 1
    if counts:
        lines.append(f"\nNumber of {unit}s where each search is the top one: " + ", ".join(f"{k} {n}" for k, n in sorted(counts.items(), key=lambda x: -x[1])))
    # seasonality: average weekly interest per calendar month
    if ts:
        lines.append("\nSeasonality (average Google Trends interest per month, 0-100 scale):")
        for i, k in enumerate(keywords):
            by_m = {}
            for p in ts:
                v = (p.get("value") or [None] * len(keywords))[i]
                if v is None:
                    continue
                m = time.gmtime(int(p["time"])).tm_mon
                by_m.setdefault(m, []).append(v)
            avg = {m: round(sum(v) / len(v)) for m, v in by_m.items() if v}
            if avg and max(avg.values()) > 0:
                peak, low = max(avg, key=avg.get), min(avg, key=avg.get)
                ratio = f", {round(avg[peak] / avg[low], 1)}x the lowest month {MONTHS[low - 1]} ({avg[low]})" if avg[low] else ""
                lines.append(f"- {k}: peaks in {MONTHS[peak - 1]} ({avg[peak]}){ratio}")
    return {"app": "trends", "stores": len(raw["share"]), "period": {"from": "last 12 months", "to": ""}, "text": "\n".join(lines), "raw": raw,
            "sample_note": "Google Trends shows relative interest, not search counts; regions with too little data are left out.", "metrics": [], "top_lists": {}}
