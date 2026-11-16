"""Backlink indexer: multiple optional providers, dedup per provider, refresh/report, web tab."""
from app import indexers
from app.config import invalidate_settings
from app.db import SessionLocal
from app.models import ContentItem, EarnedLink, IndexTask, Project


class FakeProv(indexers.Indexer):
    def __init__(self, name):
        self.name, self.label, self.key_setting = name, name.title(), ""
        self.sent = []

    @property
    def key(self):
        return "k"

    def submit(self, urls, title, cfg):
        self.sent.append(list(urls))
        return f"{self.name}-{len(self.sent)}"

    def status(self, task_id):
        return {"submitted": 2, "indexed": 1, "done": True}

    def report(self, task_id):
        return {"indexed": ["https://telegra.ph/a"], "unindexed": ["https://x.com/b"]}


def _setup(s, providers):
    p = Project(name="TSC", domain="tshirtcrisis.com", settings={"indexer": {"providers": providers}})
    s.add(p)
    s.flush()
    s.add(ContentItem(project_id=p.id, channel="telegraph", content_type="parasite_article", title="a",
                      status="published", published_url="https://telegra.ph/a", data={}))
    s.add(ContentItem(project_id=p.id, channel="own_blog", content_type="blog", title="own",
                      status="published", published_url="https://tshirtcrisis.com/blog/x", data={}))
    s.add(EarnedLink(project_id=p.id, source_url="https://x.com/b", status="live"))
    s.flush()
    return p


def test_none_one_or_several_providers(monkeypatch):
    a, b = FakeProv("aaa"), FakeProv("bbb")
    monkeypatch.setattr(indexers, "PROVIDERS", {"aaa": a, "bbb": b})
    with SessionLocal() as s:
        off = _setup(s, [])
        assert "error" in indexers.submit(s, off)  # optional: nothing ticked = nothing sent

        p = _setup(s, ["aaa", "bbb"])
        r = indexers.submit(s, p)
        s.flush()
        assert r["submitted"] == 4 and sorted(a.sent[0]) == ["https://telegra.ph/a", "https://x.com/b"] == sorted(b.sent[0])
        assert indexers.submit(s, p)["submitted"] == 0  # never re-sent to the same provider

        s.add(EarnedLink(project_id=p.id, source_url="https://new.org/c", status="live"))
        s.flush()
        assert indexers.submit(s, p, only="bbb")["submitted"] == 1 and b.sent[-1] == ["https://new.org/c"]
        assert indexers.pending_for(s, p, a) == ["https://new.org/c"]

        r = indexers.refresh(s, p)
        s.flush()
        assert r["refreshed"] == 3
        st = indexers.url_status(s, p.id)
        assert st["https://telegra.ph/a"] == "indexed" and st["https://x.com/b"] == "not indexed"
        item = s.query(ContentItem).filter_by(project_id=p.id, channel="telegraph").one()
        assert item.data["indexed"] is True
        assert "https://telegra.ph/a" not in indexers.known_urls(s, p)  # indexed URLs drop out of the queue


def test_failed_submit_is_recorded_and_retryable(monkeypatch):
    a = FakeProv("aaa")

    def boom(*_):
        raise indexers.IndexerError("balance too low")
    a.submit = boom
    monkeypatch.setattr(indexers, "PROVIDERS", {"aaa": a})
    with SessionLocal() as s:
        p = _setup(s, ["aaa"])
        r = indexers.submit(s, p)
        s.flush()
        assert "balance too low" in r["error"] and s.query(IndexTask).one().status == "failed"
        assert len(indexers.pending_for(s, p, a)) == 2  # failed batches don't count as sent


def test_indexer_tab_and_multi_select():
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as c:
        c.post("/login", data={"email": "admin@test.com", "password": "pw"})
        c.post("/projects", data={"name": "TSC", "domain": "tshirtcrisis.com"})
        pid = c.get("/api/projects").json()[0]["id"]
        r = c.get(f"/p/{pid}/indexer")
        assert r.status_code == 200 and "SpeedyIndex" in r.text and "Rapid URL Indexer" in r.text
        c.post(f"/p/{pid}/indexer/providers", data={"providers": ["speedyindex", "rapid_url_indexer"],
                                                    "key_speedyindex": "sk1", "key_rapid_url_indexer": "rk1"})
        invalidate_settings()
        with SessionLocal() as s:
            assert s.get(Project, pid).settings["indexer"]["providers"] == ["speedyindex", "rapid_url_indexer"]
        assert "Index new backlinks" in c.get(f"/p/{pid}/indexer").text
        assert c.post(f"/p/{pid}/indexer/run/submit").status_code == 200
        assert c.post(f"/p/{pid}/indexer/run/refresh").status_code == 200
        assert c.post(f"/p/{pid}/indexer/run/manual", data={"urls": "https://a.com/x\nhttps://b.com/y"}).status_code == 200
        assert c.post(f"/p/{pid}/indexer/run/nope").status_code == 404
        c.post(f"/p/{pid}/indexer/providers", data={"providers": ["rapid_url_indexer"]})  # untick one
        with SessionLocal() as s:
            assert s.get(Project, pid).settings["indexer"]["providers"] == ["rapid_url_indexer"]
        assert "Backlink indexer" in c.get(f"/p/{pid}/settings").text
