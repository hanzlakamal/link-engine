"""Search-demand studies for any website: Google search volume per US state + national seasonality -> dataset for the
data-story factory. Cost-guarded: checks the DataForSEO balance before spending."""
from __future__ import annotations

import httpx

from app.config import get_settings

BASE = "https://api.dataforseo.com/v3"
TASK_COST = 0.075  # Google Ads search_volume live, per task (one location, up to 1000 keywords)
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]


def _client() -> httpx.Client:
    s = get_settings()
    if not (s.dataforseo_login and s.dataforseo_password):
        raise RuntimeError("DataForSEO is not connected (Global settings)")
    return httpx.Client(base_url=BASE, timeout=90, auth=(s.dataforseo_login, s.dataforseo_password))


def balance(c: httpx.Client | None = None) -> float:
    c = c or _client()
    return float(c.get("/appendix/user_data").json()["tasks"][0]["result"][0]["money"]["balance"])


def us_states(c: httpx.Client) -> list[tuple[int, str]]:
    rows = c.get("/keywords_data/google_ads/locations/us").json()["tasks"][0]["result"]
    return [(x["location_code"], x["location_name"].split(",")[0]) for x in rows if x["location_type"] == "State"]


def estimate(n_states: int = 51) -> float:
    return round((n_states + 1) * TASK_COST, 2)


def _volumes(c: httpx.Client, keywords: list[str], location: int) -> list[dict]:
    r = c.post("/keywords_data/google_ads/search_volume/live", json=[{"keywords": keywords, "location_code": location, "language_code": "en"}])
    t = (r.json().get("tasks") or [{}])[0]
    if t.get("status_code") != 20000:
        raise RuntimeError(f"DataForSEO: {t.get('status_message') or r.text[:200]}")
    return t.get("result") or []


def study(keywords: list[str], c: httpx.Client | None = None) -> dict:
    """Returns a factory dataset: {'app': 'search', 'stores': n_states, 'text': fact table, 'raw': numbers}."""
    keywords = [k.strip().lower() for k in keywords if k.strip()][:20]
    if len(keywords) < 2:
        raise ValueError("Give at least 2 keywords")
    c = c or _client()
    states = us_states(c)
    need = estimate(len(states))
    have = balance(c)
    if have < need:
        raise RuntimeError(f"DataForSEO balance ${have:.2f} is below the ~${need:.2f} this study costs. Top up, then run it again.")
    national = {x["keyword"]: x for x in _volumes(c, keywords, 2840)}
    by_state = {}
    for code, name in states:
        by_state[name] = {x["keyword"]: int(x.get("search_volume") or 0) for x in _volumes(c, keywords, code)}
    return build_dataset(keywords, national, by_state)


def build_dataset(keywords: list[str], national: dict, by_state: dict) -> dict:
    lines = [f"Dataset: Google monthly search volume (average of the last 12 months) for {len(keywords)} searches, in each of "
             f"{len(by_state)} US states plus the US total. Source: Google Ads data via DataForSEO.",
             "Share = that search's slice of the state's searches across all the searches in this study (adjusts for population)."]
    raw = {"national": {}, "top_by_state": {}, "share": {}}
    lines.append("\nUS national monthly searches:")
    for k in keywords:
        n = national.get(k) or {}
        vol = int(n.get("search_volume") or 0)
        months = sorted(n.get("monthly_searches") or [], key=lambda m: (m["year"], m["month"]))[-12:]
        peak = max(months, key=lambda m: m.get("search_volume") or 0) if months else None
        low = min(months, key=lambda m: m.get("search_volume") or 0) if months else None
        rise = ""
        if peak and low and (low.get("search_volume") or 0) > 0:
            rise = f"; peak month {MONTHS[peak['month'] - 1]} ({peak['search_volume']}) is {round(peak['search_volume'] / low['search_volume'], 1)}x the lowest month {MONTHS[low['month'] - 1]} ({low['search_volume']})"
        lines.append(f"- {k}: {vol}{rise}")
        raw["national"][k] = vol
    lines.append("\nMost-searched (by share) in each state:")
    for st, vols in sorted(by_state.items()):
        tot = sum(vols.values())
        if not tot:
            continue
        shares = {k: round(100 * v / tot, 1) for k, v in vols.items()}
        top = max(shares, key=shares.get)
        raw["top_by_state"][st] = top
        raw["share"][st] = shares
        lines.append(f"- {st}: '{top}' {shares[top]}% share ({vols[top]} searches)")
    lines.append("\nStates where each search has its highest share:")
    for k in keywords:
        ranked = sorted(((raw["share"][st].get(k, 0), st) for st in raw["share"]), reverse=True)[:5]
        if ranked and ranked[0][0] > 0:
            lines.append(f"- {k}: " + ", ".join(f"{st} {sh}%" for sh, st in ranked))
    counts = {}
    for k in raw["top_by_state"].values():
        counts[k] = counts.get(k, 0) + 1
    lines.append("\nNumber of states where each search is the top one: " + ", ".join(f"{k} {n}" for k, n in sorted(counts.items(), key=lambda x: -x[1])))
    text = "\n".join(lines)
    return {"app": "search", "stores": len(by_state), "period": {"from": "last 12 months", "to": ""}, "text": text, "raw": raw,
            "sample_note": "Search volumes are Google's rounded monthly averages; states with no data are left out.", "metrics": [], "top_lists": {}}
