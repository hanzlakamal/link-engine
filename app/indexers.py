"""Backlink indexer: sends new backlink URLs to a paid indexing service and tracks which got indexed.

Providers (turn on none, one or several per project on the Indexer tab; each new URL goes to every enabled one):
  speedyindex       - api.speedyindex.com v2, pay-per-indexed (100 tokens/URL, refunded if not indexed in 7 days)
  rapid_url_indexer - rapidurlindexer.com, 1 credit/URL, credits refunded for URLs not indexed after 14 days

Everything runs only when you click (or, if `indexer.auto_submit_new` is on, ~30 min after a link goes live).
Add a provider by subclassing Indexer and registering it in PROVIDERS.
"""
from __future__ import annotations

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings, project_cfg
from app.models import ApiUsage, ContentItem, EarnedLink, IndexTask, Project, utcnow

UA = {"User-Agent": "BuzzScoutsEngine/1.0"}


class IndexerError(Exception):
    pass


def _request(label: str, method: str, url: str, headers: dict, body: dict | None) -> httpx.Response:
    """HTTP call that retries brief provider outages (5xx / timeouts) 3x with backoff, then gives a readable error."""
    import time

    last = ""
    for attempt in range(3):
        if attempt:
            time.sleep(3 * attempt)
        try:
            with httpx.Client(timeout=60, headers=headers) as c:
                r = c.request(method, url, json=body)
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:  # request never sent: safe to retry
            last = f"could not reach the service ({type(e).__name__})"
            continue
        if r.status_code < 500:
            return r
        last = f"server error {r.status_code}"
    raise IndexerError(f"{label} is down or overloaded right now ({last}). The URLs stay "
                       "pending, so just submit again later.")


class Indexer:
    name = ""
    label = ""
    key_setting = ""
    signup = ""

    @property
    def key(self) -> str:
        return getattr(get_settings(), self.key_setting, "") or ""

    def submit(self, urls: list[str], title: str, cfg: dict) -> str: ...
    def status(self, task_id: str) -> dict: ...   # {"submitted", "indexed", "done": bool}
    def report(self, task_id: str) -> dict | None: ...  # {"indexed": [...], "unindexed": [...]} or None if not ready
    def balance(self) -> str: ...


class SpeedyIndex(Indexer):
    name, label, key_setting = "speedyindex", "SpeedyIndex", "speedyindex_api_key"
    signup = "https://speedyindex.com"
    base = "https://api.speedyindex.com/v2"

    def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        r = _request(self.label, method, self.base + path, {**UA, "Authorization": self.key}, body)
        if r.status_code == 401:
            raise IndexerError("SpeedyIndex rejected the API key (Global settings).")
        if r.status_code == 402:
            raise IndexerError("SpeedyIndex: not enough tokens, top up your account.")
        if r.status_code == 413:
            raise IndexerError("SpeedyIndex: too many URLs in one batch (max 10,000).")
        if r.status_code == 429:
            raise IndexerError("SpeedyIndex rate limit hit (120 requests/min), try again in a minute.")
        try:
            d = r.json()
        except ValueError:
            r.raise_for_status()
            raise IndexerError(f"SpeedyIndex returned an unreadable response (HTTP {r.status_code}).")
        code, msg = d.get("code"), d.get("message") or ""
        if code == 1:
            raise IndexerError(f"SpeedyIndex: {msg or 'not enough tokens / not found'}.")
        if code == 2:
            raise IndexerError(f"SpeedyIndex rejected the request: {msg or 'validation error'}.")
        if code == 3:
            raise IndexerError(f"SpeedyIndex is rate limiting or overloaded ({msg or 'try again later'}).")
        if code not in (0, None):
            raise IndexerError(f"SpeedyIndex error {code}: {msg}")
        r.raise_for_status()
        return d

    def submit(self, urls, title, cfg):
        # Standard Google indexing is currently disabled by SpeedyIndex; only Pay-per-Indexed works
        # (100 tokens/URL, 100% refund for URLs not indexed after 7 days).
        return self._call("POST", "/task/google/indexer/create",
                          {"title": title[:100], "urls": urls, "pay_per_indexed": True})["task_id"]

    def status(self, task_id):
        res = self._call("POST", "/task/google/indexer/status", {"task_id": task_id}).get("result") or {}
        if isinstance(res, list):
            res = res[0] if res else {}
        out = {"submitted": res.get("size", 0), "indexed": res.get("indexed_count", 0),
               "done": bool(res.get("is_completed"))}
        if res.get("pay_per_indexed"):
            out["done"] = res.get("status") == "completed"  # wait for the 7-day refund check
            out["provider_status"] = (f"{res.get('status', '')}; charged {res.get('tokens_charged', 0)}, "
                                      f"refunded {res.get('tokens_refunded', 0)} tokens")
        return out

    def report(self, task_id):
        res = self._call("POST", "/task/google/indexer/fullreport", {"task_id": task_id}).get("result") or {}
        return {"indexed": [x["url"] for x in res.get("indexed_links", [])],
                "unindexed": [x["url"] for x in res.get("unindexed_links", [])]}

    def balance(self):
        b = self._call("GET", "/account").get("balance") or {}
        return f"{b.get('tokens', 0):,} tokens (indexing uses 100/URL, refunded if not indexed)"


class RapidUrlIndexer(Indexer):
    name, label, key_setting = "rapid_url_indexer", "Rapid URL Indexer", "rapid_indexer_api_key"
    signup = "https://rapidurlindexer.com"
    base = "https://rapidurlindexer.com/wp-json/api/v1"

    def _call(self, method: str, path: str, body: dict | None = None) -> httpx.Response:
        r = _request(self.label, method, self.base + path,
                     {**UA, "X-API-Key": self.key, "Accept": "application/json"}, body)
        if r.status_code == 401:
            raise IndexerError("Rapid URL Indexer rejected the API key (Global settings).")
        if r.status_code == 403:
            raise IndexerError("Rapid URL Indexer: not enough credits (or account suspended).")
        if r.status_code == 429:
            raise IndexerError("Rapid URL Indexer rate limit hit, try again in a minute.")
        return r

    def submit(self, urls, title, cfg):
        r = self._call("POST", "/projects", {"project_name": title[:100], "urls": urls,
                                             "bing_mode_enabled": bool(cfg.get("bing_mode")),
                                             "notify_on_status_change": False})
        r.raise_for_status()
        return str(r.json()["project_id"])

    def status(self, task_id):
        r = self._call("GET", f"/projects/{task_id}")
        r.raise_for_status()
        d = r.json()
        return {"submitted": d.get("submitted_links", 0), "indexed": d.get("indexed_links", 0),
                "done": d.get("status") in ("completed", "refunded", "failed"), "provider_status": d.get("status")}

    def report(self, task_id):
        r = self._call("GET", f"/projects/{task_id}/report")
        if r.status_code in (404, 425):  # reports appear ~96h after submission
            return None
        r.raise_for_status()
        urls = r.json().get("urls", [])
        return {"indexed": [u["url"] for u in urls if u.get("status") == "indexed"],
                "unindexed": [u["url"] for u in urls if u.get("status") != "indexed"]}

    def balance(self):
        r = self._call("GET", "/credits/balance")
        r.raise_for_status()
        return f"{r.json().get('credits', 0):,} credits"


PROVIDERS: dict[str, Indexer] = {p.name: p for p in (SpeedyIndex(), RapidUrlIndexer())}


def enabled(project: Project) -> list[Indexer]:
    """Providers switched on for this project that also have an API key."""
    names = project_cfg(project)["indexer"]["providers"] or []
    return [PROVIDERS[n] for n in names if n in PROVIDERS and PROVIDERS[n].key]


# ------------------------------------------------------------------ which URLs need indexing
def sent_urls(s: Session, project_id: int, provider: str | None = None) -> set[str]:
    q = select(IndexTask.urls).where(IndexTask.project_id == project_id, IndexTask.status != "failed")
    if provider:
        q = q.where(IndexTask.provider == provider)
    out: set[str] = set()
    for urls in s.scalars(q):
        out.update(urls or [])
    return out


def known_urls(s: Session, project: Project) -> list[str]:
    """Every live backlink URL we know about (newest first), minus ones already confirmed indexed."""
    cfg = project_cfg(project)["indexer"]
    seen: set[str] = set()
    out: list[str] = []

    def add(u: str | None):
        u = (u or "").strip()
        if u.startswith(("http://", "https://")) and u not in seen and project.domain not in u.split("/")[2]:
            seen.add(u)
            out.append(u)

    for it in s.scalars(select(ContentItem).where(ContentItem.project_id == project.id, ContentItem.status == "published",
                                                  ContentItem.published_url != "").order_by(ContentItem.id.desc())):
        if it.channel == "own_blog" or (it.data or {}).get("indexed"):
            continue
        if (it.data or {}).get("tier") == 2 and not cfg["include_tier2"]:
            continue
        add(it.published_url)
    for el in s.scalars(select(EarnedLink).where(EarnedLink.project_id == project.id, EarnedLink.status != "lost")
                        .order_by(EarnedLink.id.desc())):
        add(el.source_url)
    indexed = {u for u, st in url_status(s, project.id).items() if st == "indexed"}
    return [u for u in out if u not in indexed]


def pending_for(s: Session, project: Project, prov: Indexer, urls: list[str] | None = None) -> list[str]:
    sent = sent_urls(s, project.id, prov.name)
    return [u for u in (urls if urls is not None else known_urls(s, project)) if u not in sent]


# ------------------------------------------------------------------ jobs
def submit(s: Session, project: Project, urls: list[str] | None = None, only: str | None = None) -> dict:
    """Send not-yet-sent URLs to every enabled provider (or just `only`). Manual `urls` bypass the known list."""
    provs = [p for p in enabled(project) if not only or p.name == only]
    if not provs:
        return {"error": "No indexer switched on: open the Indexer tab, add an API key and tick at least one provider."}
    cfg = project_cfg(project)["indexer"]
    manual = urls is not None
    if manual:
        urls = list(dict.fromkeys(u.strip() for u in urls if u.strip().startswith(("http://", "https://"))))
    cap = max(1, int(cfg["max_urls_per_run"]))
    out: dict = {"submitted": 0, "per_provider": {}}
    errors = []
    for prov in provs:
        todo = (urls if manual else pending_for(s, project, prov))[:cap]
        if not todo:
            out["per_provider"][prov.label] = 0
            continue
        t = IndexTask(project_id=project.id, provider=prov.name, urls=todo, submitted=len(todo), status="submitted",
                      data={"manual": manual})
        try:
            t.task_id = prov.submit(todo, f"{project.name} {utcnow():%Y-%m-%d %H:%M}", cfg)
        except (IndexerError, httpx.HTTPError, KeyError, ValueError) as e:
            t.status, t.error = "failed", str(e)[:500]
            errors.append(f"{prov.label}: {t.error}")
        s.add(t)
        if t.status != "failed":
            s.add(ApiUsage(project_id=project.id, provider=prov.name, endpoint="index_submit", units=len(todo)))
            out["per_provider"][prov.label] = len(todo)
            out["submitted"] += len(todo)
    if errors:
        out["error"] = "; ".join(errors)
    return out


def refresh(s: Session, project: Project) -> dict:
    """Pull status + per-URL report for open tasks on every provider (free API calls) and mark indexed items."""
    open_tasks = s.scalars(select(IndexTask).where(IndexTask.project_id == project.id,
                                                   IndexTask.status.in_(("submitted", "processing")))).all()
    n = 0
    errors = []
    for t in open_tasks:
        prov = PROVIDERS.get(t.provider)
        if prov is None or not prov.key:
            continue
        try:
            st = prov.status(t.task_id)
            rep = prov.report(t.task_id)
        except (IndexerError, httpx.HTTPError, KeyError, ValueError) as e:
            errors.append(f"{prov.label}: {str(e)[:200]}")
            continue
        t.indexed = st.get("indexed", t.indexed)
        t.data = {**(t.data or {}), "provider_status": st.get("provider_status", ""), "checked": utcnow().isoformat()}
        if rep is not None:
            t.report = rep
            t.indexed = len(rep["indexed"])
            _mark_indexed(s, project.id, set(rep["indexed"]))
        t.status = "done" if st.get("done") else "processing"
        n += 1
    out = {"refreshed": n, "indexed": sum(1 for v in url_status(s, project.id).values() if v == "indexed")}
    if errors:
        out["error"] = "; ".join(errors)
    return out


def _mark_indexed(s: Session, project_id: int, urls: set[str]) -> None:
    if not urls:
        return
    for it in s.scalars(select(ContentItem).where(ContentItem.project_id == project_id,
                                                  ContentItem.published_url.in_(urls))):
        it.data = {**(it.data or {}), "indexed": True, "index_checked": utcnow().isoformat()}


def url_status(s: Session, project_id: int) -> dict[str, str]:
    """url -> indexed | not indexed | waiting. Indexed by ANY provider counts as indexed."""
    rank = {"waiting": 0, "not indexed": 1, "indexed": 2}
    out: dict[str, str] = {}
    for t in s.scalars(select(IndexTask).where(IndexTask.project_id == project_id, IndexTask.status != "failed")):
        rep = t.report or {}
        ok, bad = set(rep.get("indexed", [])), set(rep.get("unindexed", []))
        for u in t.urls or []:
            st = "indexed" if u in ok else ("not indexed" if u in bad else "waiting")
            if rank[st] >= rank.get(out.get(u, "waiting"), 0):
                out[u] = st
    return out
