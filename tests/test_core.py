from datetime import date

import httpx
import pytest
from sqlalchemy import func, select

from app import pipeline
from app.classify import classify, score
from app.config import merged_settings
from app.db import session_scope
from app.limits import allow, daily_cap, record
from app.models import Competitor, Opportunity, Project, Task
from app.playbooks.launch import Launch72h
from app.providers.ahrefs import AhrefsProvider
from app.providers.base import BacklinkProvider, CompetitorInfo, DomainMetrics, RawBacklink
from app.registry import providers
from app.seasons import moments, upcoming
from app.security import decrypt, encrypt

Q = merged_settings({})["quality"]


# ---------------------------------------------------------------- classification
@pytest.mark.parametrize("url,acq,platform", [
    ("https://medium.com/@x/best-funny-shirts-123", "self_publish", "Medium"),
    ("https://someone.medium.com/post", "self_publish", "Medium"),
    ("https://www.quora.com/What-are-funny-shirts", "self_publish", "Quora"),
    ("https://www.pinterest.com/pin/123", "self_publish", "Pinterest"),
    ("https://www.knoji.com/questions/crazy-dog", "self_publish", "Knoji"),
    ("https://www.buzzfeed.com/funny-shirts", "pr", "BuzzFeed"),
    ("https://momblog.com/christmas-gift-guide-2025", "outreach", "momblog.com"),
    ("https://randomsite.com/write-for-us", "skip", ""),
    ("https://best-casino-wins.com/page", "skip", ""),
    ("https://craftforum.org/threads/shirt-printing.55", "self_publish", "craftforum.org"),
])
def test_classify(url, acq, platform):
    c = classify(url, quality=Q)
    assert c.acquisition == acq
    assert c.platform == platform


def test_classify_gift_guide_subtype():
    assert classify("https://momblog.com/christmas-gift-guide", quality=Q).subtype == "gift_guide"


def test_spam_flag_respected():
    assert classify("https://ok.com/a", is_spam=True, quality=Q).acquisition == "skip"


def test_score_bounds():
    w = Q["weights"]
    hi = score(dr=100, traffic=10**6, competitors_count=3, total_competitors=3, rel=1, dofollow_share=1, weights=w)
    lo = score(dr=0, traffic=0, competitors_count=0, total_competitors=3, rel=0, dofollow_share=0, weights=w)
    assert hi == 100 and lo == 0


# ---------------------------------------------------------------- settings / security / limits
def test_settings_merge_keeps_defaults():
    m = merged_settings({"limits": {"per_channel_per_day": {"reddit": 1}}})
    assert m["limits"]["per_channel_per_day"]["reddit"] == 1
    assert m["limits"]["per_channel_per_day"]["quora"] == 3  # untouched default survives
    assert m["quality"]["min_dr"] == 10


def test_encrypt_roundtrip():
    t = encrypt("hunter2")
    assert t != "hunter2" and decrypt(t) == "hunter2"


def test_email_ramp():
    cfg = merged_settings({})
    assert daily_cap(cfg, "email", 0) == 5
    assert daily_cap(cfg, "email", 14) == 17
    assert daily_cap(cfg, "email", 400) == 30


def test_rate_limit_blocks():
    cfg = merged_settings({"limits": {"per_channel_per_day": {"reddit": 2}}})
    with session_scope() as s:
        for _ in range(2):
            assert allow(s, cfg, 1, "reddit")[0]
            record(s, 1, "reddit")
        s.flush()
        ok, msg = allow(s, cfg, 1, "reddit")
        assert not ok and "2/2" in msg


# ---------------------------------------------------------------- seasons / playbooks
def test_thanksgiving_2026():
    tg = next(m for m in moments(2026) if m.key == "thanksgiving")
    assert tg.date == date(2026, 11, 26)


def test_launch_playbook_is_season_aware():
    p = Project(id=1, name="T-Shirt Crisis", domain="tshirtcrisis.com", stage="launch")
    tasks = Launch72h().tasks(p, date(2026, 11, 6))
    keys = [m.key for m in upcoming(date(2026, 11, 6))]
    assert "thanksgiving" in keys and "halloween" not in keys
    offer = next(t for t in tasks if "landing page" in t.title)
    assert "BFCM" in offer.detail  # BFCM within 28 days -> no %-off launch
    assert {t.module for t in tasks} >= {"measure", "links", "creators", "pr", "ads", "social"}


def test_playbook_apply_creates_tasks():
    with session_scope() as s:
        p = Project(name="X", domain="x.com")
        s.add(p)
        s.flush()
        n = Launch72h().apply(s, p, date(2026, 11, 6))
        s.flush()
        assert n == len(s.scalars(select(Task)).all()) > 15


# ---------------------------------------------------------------- pipeline end-to-end (fake provider)
@providers.register("fake")
class FakeProvider(BacklinkProvider):
    @classmethod
    def configured(cls):
        return True

    def competitors(self, domain, country="us", limit=20):
        return [] if domain == "tshirtcrisis.com" else [CompetitorInfo("other.com")]

    def metrics(self, domain, country="us"):
        return DomainMetrics(domain, 40, {"crazydogtshirts.com": 900, "teesrus.com": 300}.get(domain, 3))

    def backlinks(self, domain, limit=300, min_dr=0, include_traffic=False):
        if domain == "tshirtcrisis.com":
            return [RawBacklink("https://linktr.ee/tc", "linktr.ee")]
        common = [
            RawBacklink("https://medium.com/@a/funny-shirt-gifts", "medium.com", domain_rating=95, traffic=10**6, dofollow=False),
            RawBacklink("https://momblog.com/christmas-gift-guide", "momblog.com", title="Funny shirt gifts", domain_rating=45, traffic=20000),
            RawBacklink("https://cheap-casino.com/x", "cheap-casino.com", domain_rating=50),
        ]
        if domain == "crazydogtshirts.com":
            common.append(RawBacklink("https://www.quora.com/q/funny-tees", "quora.com", domain_rating=93, traffic=10**6))
        return common


def test_new_site_asks_for_competitor_then_runs():
    with session_scope() as s:
        p = Project(name="T-Shirt Crisis", domain="tshirtcrisis.com", settings={"discovery": {"providers": ["fake"]}})
        s.add(p)
        s.flush()
        r = pipeline.discover_competitors(s, p)
        assert r["status"] == "needs_input" and "competitor" in p.needs_input

        s.add(Competitor(project_id=p.id, domain="crazydogtshirts.com", source="manual", confirmed=True))
        s.add(Competitor(project_id=p.id, domain="teesrus.com", source="manual", confirmed=True))
        s.flush()
        s.refresh(p)
        assert pipeline.discover_competitors(s, p)["status"] == "ok" and not p.needs_input

        assert pipeline.pull_backlinks(s, p)["new_backlinks"] == 8  # 4 + 3 + ours 1 (spam filtered provider-side)
        s.flush()
        assert pipeline.pull_backlinks(s, p)["new_backlinks"] == 0  # competitors cached 30 days; ours deduped
        s.flush()
        out = pipeline.build_opportunities(s, p)
        s.flush()
        opps = {(o.kind, o.key): o for o in s.scalars(select(Opportunity))}
        assert ("self_publish", "medium") in opps and ("self_publish", "quora") in opps
        assert ("gift_guide", "momblog.com") in opps
        assert opps[("gift_guide", "momblog.com")].competitors_count == 2
        assert not any("casino" in k for _, k in opps)
        assert ("self_publish", "linktree") not in opps  # our own links are not opportunities
        assert out["self_publish"] == 2


# ---------------------------------------------------------------- provider parsing
def test_ahrefs_backlink_parsing():
    def handler(req):
        assert req.url.params["aggregation"] == "1_per_domain"
        assert "traffic_domain" not in req.url.params["select"] and "is_spam" in req.url.params["where"]
        return httpx.Response(200, json={"backlinks": [{
            "url_from": "https://blog.x.com/p", "url_to": "https://c.com/", "anchor": "tees", "title": "T",
            "is_dofollow": True, "domain_rating_source": 55.0, "traffic_domain": 1200, "root_name_source": "x.com",
            "page_type_source": "/Article", "is_spam": False, "first_seen_link": "2026-01-01T00:00:00Z"}]})
    p = AhrefsProvider(client=httpx.Client(base_url="https://api.ahrefs.com/v3", transport=httpx.MockTransport(handler)))
    [b] = p.backlinks("c.com")
    assert (b.source_domain, b.domain_rating, b.traffic, b.dofollow) == ("x.com", 55.0, 1200, True)


# ---------------------------------------------------------------- web smoke
def test_web_flow():
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as c:
        assert c.get("/", follow_redirects=False).status_code == 303
        c.post("/login", data={"email": "admin@test.com", "password": "pw"})
        r = c.post("/projects", data={"name": "T-Shirt Crisis", "domain": "https://www.tshirtcrisis.com/",
                                      "competitors": "crazydogtshirts.com"})
        assert r.status_code == 200 and "tshirtcrisis.com" in r.text
        pid = c.get("/api/projects").json()[0]["id"]
        assert c.post(f"/p/{pid}/playbooks/launch_72h").status_code == 200
        for path in ("", "/opportunities", "/queue", "/tasks", "/competitors", "/settings"):
            assert c.get(f"/p/{pid}{path}").status_code == 200, path
        assert "Gift-guide PR sprint" in c.get(f"/p/{pid}/tasks").text


def test_csv_import_and_new_kinds():
    csv_text = "\n".join([
        "url_from,domain_rating_source,traffic_domain,is_dofollow",
        "https://www.inksoft.com/customer-success-story-x/,83,4503,1",
        "https://www.sippycupmom.com/x-t-shirt-giveaway/,55,416,1",
        "https://blog.giftya.com/article/gift-ideas-for-teens,48,20209,1",
        "https://www.gofundme.com/f/team-x,92,1491124,1",
        "https://www.wethrift.com/codes/x.com,73,279675,0",
        "https://forum.example.pl/topic/123,60,5000,0",
        "https://x.myshopify.com/,95,1,1",
    ])
    with session_scope() as s:
        p = Project(name="T", domain="t.com", stage="launch")
        s.add(p)
        s.flush()
        assert pipeline.import_backlinks_csv(s, p, csv_text, "x.com")["imported"] == 7
        s.flush()
        pipeline.build_opportunities(s, p)
        s.flush()
        kinds = {o.key: o.kind for o in s.scalars(select(Opportunity))}
        assert kinds["inksoft.com"] == "vendor_case_study"
        assert kinds["sippycupmom.com"] == "blogger_review"
        assert kinds["giftya.com"] == "gift_guide"
        assert kinds["gofundme.com"] == "charity"
        assert kinds["wethrift"] == "self_publish"
        assert not any("example.pl" in k or "shopify" in k for k in kinds)


def test_marketplaces_are_not_competitors():
    from app.pipeline import is_platform_not_competitor

    cfg = merged_settings({})
    assert is_platform_not_competitor("amazon.com", cfg) and is_platform_not_competitor("etsy.com", cfg)
    assert not is_platform_not_competitor("threadheads.com", cfg)


def test_settings_form_roundtrip():
    from app.config import DEFAULTS
    from app.web import forms

    # Unchanged form -> no overrides stored
    flat = {}

    def walk(fs):
        for f in fs:
            if f["type"] == "group":
                walk(f["children"])
            elif f["type"] != "bool" or f["value"]:
                flat[f["path"]] = "on" if f["type"] == "bool" else str(f["value"])
    walk(forms.fields(merged_settings({})))
    assert forms.parse(flat) == {}
    flat["discovery.monthly_unit_budget"] = "5000"
    flat.pop("discovery.pull_own_backlinks")
    flat["quality.exclude_tlds"] = ""
    assert forms.parse(flat) == {"discovery": {"monthly_unit_budget": 5000, "pull_own_backlinks": False},
                                 "quality": {"exclude_tlds": []}}
    assert DEFAULTS["discovery"]["monthly_unit_budget"] == 10000


def test_global_settings_ui_overrides_env():
    from fastapi.testclient import TestClient

    from app.config import get_settings, invalidate_settings
    from app.main import app

    with TestClient(app) as c:
        c.post("/login", data={"email": "admin@test.com", "password": "pw"})
        assert c.get("/settings").status_code == 200
        c.post("/settings", data={"ahrefs_api_key": "ui-key-123", "model_default": "claude-haiku-5-5",
                                  "worker_poll_seconds": "7", "job_max_attempts": "1"})
        invalidate_settings()
        s = get_settings()
        assert (s.ahrefs_api_key, s.model_default, s.worker_poll_seconds) == ("ui-key-123", "claude-haiku-5-5", 7)
        assert "ui-key-123" not in c.get("/settings").text  # never echoed back
        r = c.post("/p/0/settings", data={})
        assert r.status_code == 404
    invalidate_settings()


def test_security_roles_csrf_2fa_lockout():
    from fastapi.testclient import TestClient

    from app import auth as authz
    from app.db import session_scope as ss
    from app.main import app
    from app.models import ProjectMember, User

    authz._fails.clear()
    with TestClient(app) as admin:
        assert admin.post("/login", data={"email": "boss@test.com", "password": "wrong"}).url.path == "/login"
        admin.post("/login", data={"email": "boss@test.com", "password": "pw"})  # first run -> admin
        r = admin.get("/")
        assert r.status_code == 200 and r.headers["x-frame-options"] == "DENY" and "frame-ancestors" in r.headers["content-security-policy"]
        admin.post("/projects", data={"name": "A", "domain": "a.com"})
        admin.post("/projects", data={"name": "B", "domain": "b.com"})
        # forged cross-site POST is blocked
        assert admin.post("/projects", data={"name": "X", "domain": "x.com"},
                          headers={"origin": "https://evil.example"}).status_code == 403
        # weak passwords rejected for new users
        assert "error" in str(admin.post("/team", data={"email": "w@test.com", "password": "short", "role": "builder"}).url)
        with ss() as s:
            pa = s.scalar(select(Project).where(Project.domain == "a.com")).id
            pb = s.scalar(select(Project).where(Project.domain == "b.com")).id
            u = User(email="b@test.com", name="Builder", role="builder", password_hash=authz.hash_password("builder-pass-123"))
            s.add(u)
            s.flush()
            s.add(ProjectMember(user_id=u.id, project_id=pa))
    with TestClient(app) as b:
        b.post("/login", data={"email": "b@test.com", "password": "builder-pass-123"})
        assert b.get(f"/p/{pa}").status_code == 200
        assert b.get(f"/p/{pb}").status_code == 403          # not a member
        assert b.get("/team").status_code == 403             # admin only
        assert b.get("/settings").status_code == 403
        assert b.post(f"/p/{pa}/settings", data={}).status_code == 403  # managers only
        assert b.post("/projects", data={"name": "Y", "domain": "y.com"}).status_code == 403
        # 2FA: enable, then login requires the code
        secret = authz.new_totp_secret()
        b.post("/account", data={"action": "2fa_enable", "secret": secret, "code": authz.totp_now(secret),
                                 "current": "builder-pass-123"})
    with TestClient(app) as b2:
        assert b2.post("/login", data={"email": "b@test.com", "password": "builder-pass-123"}).url.params.get("error") == "need_code"
        b2.post("/login", data={"email": "b@test.com", "password": "builder-pass-123", "code": authz.totp_now(secret)})
        assert b2.get(f"/p/{pa}").status_code == 200
    # lockout after 5 failures for an email
    with TestClient(app) as x:
        for _ in range(5):
            x.post("/login", data={"email": "b@test.com", "password": "nope"})
        assert x.post("/login", data={"email": "b@test.com", "password": "builder-pass-123"}).url.params.get("error") == "locked"
    authz._fails.clear()


def test_ssrf_guard_and_totp():
    from app import auth as authz

    for bad in ("http://127.0.0.1/", "http://169.254.169.254/latest", "file:///etc/passwd", "http://10.0.0.5/"):
        with pytest.raises(ValueError):
            authz.assert_public_url(bad)
    s = authz.new_totp_secret()
    assert authz.verify_totp(s, authz.totp_now(s)) and not authz.verify_totp(s, "000000" if authz.totp_now(s) != "000000" else "111111")


def test_types_hub_outreach_smoke(monkeypatch):
    from fastapi.testclient import TestClient

    from app import outreach
    from app.config import project_cfg
    from app.main import app
    from app.models import Contact, ContentItem

    # affiliate projects skip deal/affiliate-network links
    aff = Project(name="P", domain="p.com", type="affiliate", settings={})
    q = project_cfg(aff)["quality"]
    assert classify("https://www.wethrift.com/codes/x.com", quality=q).acquisition == "skip"
    assert classify("https://www.wethrift.com/codes/x.com", quality=project_cfg(Project(name="E", domain="e.com", settings={}))["quality"]).acquisition == "self_publish"
    # outreach compliance gates
    with session_scope() as s:
        p = Project(name="T", domain="t.com", settings={"sender": {"email": "a@t.com", "postal_address": ""}})
        s.add(p)
        s.flush()
        c = Contact(project_id=p.id, email="ed@site.com", unsub_token="x" * 30, status="unsubscribed")
        s.add(c)
        s.flush()
        it = ContentItem(project_id=p.id, channel="outreach_email", title="Hi", body="Body", contact_id=c.id)
        s.add(it)
        s.flush()
        ok, msg, _ = outreach.send_email(s, p, it)
        assert not ok and "unsubscribed" in msg
        c.status = "new"
        ok, msg, _ = outreach.send_email(s, p, it)
        assert not ok and ("engine" in msg or "postal" in msg or "paused" in msg)
    with TestClient(app) as cl:
        cl.post("/login", data={"email": "admin@test.com", "password": "pw"})
        cl.post("/projects", data={"name": "Aff", "domain": "aff.com", "type": "affiliate"})
        pid = [x for x in cl.get("/api/projects").json() if x["domain"] == "aff.com"][0]["id"]
        for path in ("/outreach", "/accounts", "/queue", ""):
            assert cl.get(f"/p/{pid}{path}").status_code == 200, path
        assert "Affiliate / content site launch" not in cl.get(f"/p/{pid}").text  # playbooks are parked by default
        cl.post(f"/p/{pid}/platform", data={"m_links": "on", "m_pr": "on", "focus": "links", "show_parked": "on"})
        assert "Affiliate / content site launch" in cl.get(f"/p/{pid}").text
        assert "72-hour launch sprint" not in cl.get(f"/p/{pid}").text
        assert cl.get("/u/" + "x" * 30).status_code == 200  # public unsubscribe works without login


def test_ai_and_worker_modules_import():
    import app.ai  # noqa: F401  (catches syntax/import errors the web tests don't touch)
    import app.outreach  # noqa: F401
    from app import worker

    assert {"draft_for_opportunity", "profile_kit", "send_email", "check_inbox", "check_links"} <= set(worker.HANDLERS)


def test_builder_sees_only_assigned_and_filters_survive():
    from fastapi.testclient import TestClient

    from app import auth as authz
    from app.main import app
    from app.models import ProjectMember, User

    authz._fails.clear()
    with session_scope() as s:
        p = Project(name="P", domain="p.com")
        s.add(p)
        s.flush()
        s.add(User(email="adm@test.com", name="A", role="admin", password_hash=authz.hash_password("admin-pass-1234")))
        b = User(email="bb@test.com", name="B", role="builder", password_hash=authz.hash_password("builder-pass-123"))
        s.add(b)
        s.flush()
        s.add(ProjectMember(user_id=b.id, project_id=p.id))
        s.add(Opportunity(project_id=p.id, kind="gift_guide", key="mine.com", title="MINE", assigned_to=b.id))
        s.add(Opportunity(project_id=p.id, kind="gift_guide", key="other.com", title="OTHER"))
        s.flush()
        pid, other = p.id, s.scalar(select(Opportunity).where(Opportunity.key == "other.com")).id
    with TestClient(app) as a:
        a.post("/login", data={"email": "adm@test.com", "password": "admin-pass-1234"})
        r = a.post(f"/p/{pid}/opportunities/{other}", data={"action": "assign", "user_id": ""},
                   headers={"referer": f"http://testserver/p/{pid}/opportunities?kind=gift_guide&status=new"})
        assert "kind=gift_guide" in str(r.url)  # filter preserved after assigning
    with TestClient(app) as c:
        c.post("/login", data={"email": "bb@test.com", "password": "builder-pass-123"})
        html = c.get(f"/p/{pid}/opportunities?module=pr").text  # gift guides are PR work
        assert "MINE" in html and "OTHER" not in html
        assert c.post(f"/p/{pid}/opportunities/{other}", data={"action": "draft"}).status_code == 403
    authz._fails.clear()


def test_masking_pagination_person_links():
    from fastapi.testclient import TestClient

    from app import auth as authz
    from app.main import app, mask_email
    from app.models import Contact, EarnedLink, ProjectMember, User

    assert mask_email("editor@site.com") == "ed" + chr(0x2022) * 3 + "@site.com"
    authz._fails.clear()
    with session_scope() as s:
        s.add(User(email="adm2@test.com", name="A", role="admin", password_hash=authz.hash_password("admin-pass-1234")))
        b = User(email="b2@test.com", name="B", role="builder", password_hash=authz.hash_password("builder-pass-123"))
        p = Project(name="P", domain="p.com")
        s.add_all([b, p])
        s.flush()
        s.add(ProjectMember(user_id=b.id, project_id=p.id))
        s.add(Contact(project_id=p.id, email="editor@site.com", unsub_token="t" * 30))
        for i in range(60):
            s.add(Opportunity(project_id=p.id, kind="link_gap", key=f"d{i}.com", title=f"Site {i}", score=i))
        s.add(EarnedLink(project_id=p.id, source_url="https://x.com/post", credited_to=b.id, score=80, status="live"))
        s.flush()
        pid, bid = p.id, b.id
    with TestClient(app) as c:
        c.post("/login", data={"email": "b2@test.com", "password": "builder-pass-123"})
        html = c.get(f"/p/{pid}/outreach").text
        assert mask_email("editor@site.com") in html and "editor@site.com</small>" not in html
    with TestClient(app) as a:
        a.post("/login", data={"email": "adm2@test.com", "password": "admin-pass-1234"})
        assert "editor@site.com</small>" in a.get(f"/p/{pid}/outreach").text
        o = a.get(f"/p/{pid}/opportunities?status=new&module=pr").text  # link gap = PR section
        assert "page 1 of 2" in o and "Site 59" in o and "Site 0<" not in o
        assert "Site 0" in a.get(f"/p/{pid}/opportunities?status=new&module=pr&page=2").text
        pl = a.get(f"/team/{bid}/links").text
        assert "https://x.com/post" in pl and "avg quality 80" in pl
    authz._fails.clear()


def test_opportunity_search_and_done_returns_to_queue():
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as c:
        c.post("/login", data={"email": "admin@test.com", "password": "pw"})
        c.post("/projects", data={"name": "S", "domain": "s.com"})
        pid = c.get("/api/projects").json()[0]["id"]
        with session_scope() as s:
            s.add(Opportunity(project_id=pid, kind="self_publish", key="birdeye", title="Birdeye: x", domain="birdeye.com"))
            s.add(Opportunity(project_id=pid, kind="self_publish", key="bbb", title="BBB: x", domain="bbb.org"))
            s.flush()
            oid = s.scalar(select(Opportunity).where(Opportunity.key == "birdeye")).id
        html = c.get(f"/p/{pid}/opportunities?search=bird&status=").text
        assert "Birdeye" in html and "BBB: x" not in html
        r = c.post(f"/p/{pid}/opportunities/{oid}", data={"action": "done"},
                   headers={"referer": f"http://testserver/p/{pid}/queue"})
        assert r.url.path == f"/p/{pid}/queue"
        assert "Undo" in c.get(f"/p/{pid}/opportunities?status=done").text


def test_best_contact_prefers_named_person():
    from types import SimpleNamespace as N

    from app.outreach import best_contact
    cs = [N(id=1, email="info@site.com", name="", status="new"),
          N(id=2, email="amy.j@site.com", name="", status="new"),
          N(id=3, email="bob@site.com", name="Bob", status="unsubscribed")]
    assert best_contact(cs).id == 2


def test_playbook_apply_is_idempotent():
    from sqlalchemy import func, select

    from app.db import SessionLocal, init_db
    from app.models import Project, Task
    from app.registry import playbooks
    import app.playbooks  # noqa: F401
    init_db()
    s = SessionLocal()
    p = Project(name="PB", domain="pb-idem.com", type="ecommerce")
    s.add(p)
    s.flush()
    pb = playbooks.get("launch_72h")()
    first = pb.apply(s, p)
    s.flush()
    assert first > 0 and pb.apply(s, p) == 0
    assert s.scalar(select(func.count()).select_from(Task).where(Task.project_id == p.id)) == first
    s.rollback()


def test_playbook_apply_collapses_existing_duplicates():
    from sqlalchemy import func, select

    from app.db import SessionLocal, init_db
    from app.models import Project, Task
    from app.registry import playbooks
    import app.playbooks  # noqa: F401
    init_db()
    s = SessionLocal()
    p = Project(name="PB2", domain="pb-dup.com", type="ecommerce")
    s.add(p)
    s.flush()
    pb = playbooks.get("launch_72h")()
    n = pb.apply(s, p)
    first = s.scalars(select(Task).where(Task.project_id == p.id)).first()
    s.add(Task(project_id=p.id, playbook=pb.name, module=first.module, day=first.day, title=first.title, status="done"))
    s.flush()
    assert pb.apply(s, p) == 0
    assert s.scalar(select(func.count()).select_from(Task).where(Task.project_id == p.id)) == n
    assert s.scalar(select(Task.status).where(Task.project_id == p.id, Task.title == first.title)) == "done"
    assert pb.reset(s, p) == n
    s.rollback()


def test_contact_csv_import_links_to_opportunities():
    from sqlalchemy import select

    from app.db import SessionLocal, init_db
    from app.models import Contact, Opportunity, Project
    from app.outreach import import_contacts_csv
    init_db()
    s = SessionLocal()
    p = Project(name="Imp", domain="imp-test.com", type="ecommerce")
    s.add(p)
    s.flush()
    s.add(Opportunity(project_id=p.id, kind="link_gap", key="mag", domain="www.coolmag.com", url="https://www.coolmag.com/x"))
    s.flush()
    csv_text = ("Email,Name,Website,Outlet\n"
                "amy@coolmag.com,Amy,https://coolmag.com,Cool Mag\n"
                "bob@newblog.net,Bob,newblog.net,New Blog\n"
                "AMY@coolmag.com,Dup,,\n"
                "not-an-email,X,,\n")
    r = import_contacts_csv(s, p, csv_text)
    assert r == {"added": 2, "linked": 2, "new_opportunities": 1, "duplicates": 1, "invalid": 1}
    amy = s.scalar(select(Contact).where(Contact.project_id == p.id, Contact.email == "amy@coolmag.com"))
    assert s.get(Opportunity, amy.opportunity_id).key == "mag"
    assert import_contacts_csv(s, p, "carl@solo.org\n")["added"] == 1
    s.rollback()


def test_outreach_filters_import_and_queue_pages():
    from fastapi.testclient import TestClient

    from app.main import app
    from app.models import Contact

    with TestClient(app) as c:
        c.post("/login", data={"email": "admin@test.com", "password": "pw"})
        c.post("/projects", data={"name": "F", "domain": "f-test.com"})
        pid = [x for x in c.get("/api/projects").json() if x["domain"] == "f-test.com"][0]["id"]
        r = c.post(f"/p/{pid}/contacts/import", data={"create_opps": "1"},
                   files={"file": ("c.csv", b"email,name,website\nzed@zmag.com,Zed,zmag.com\nyan@ymag.com,Yan,ymag.com\n")})
        assert r.status_code == 200
        with session_scope() as s:
            s.scalar(select(Contact).where(Contact.email == "zed@zmag.com")).status = "replied"
        html = c.get(f"/p/{pid}/outreach?status=replied").text
        assert "zmag.com" in html and "ymag.com" not in html
        assert "Draft pitch" in c.get(f"/p/{pid}/outreach?search=ymag").text
        assert c.get(f"/p/{pid}/queue?show=emails&page=2").status_code == 200


PAGE = """<html><body><header><nav><a href="https://brand.com/">Brand</a></nav></header>
<article><p>{words}</p><p>See <a href="https://www.brand.com/product/a">Tee A</a> and
<a href="https://brand.com/collection/b" rel="nofollow">Collection B</a> and <a href="/about">Self</a>
<a href="https://other.com/x">Other</a></p></article><footer><a href="https://brand.com/">Brand</a></footer></body></html>"""


def test_linkaudit_finds_every_link_and_scores_best(monkeypatch):
    import httpx

    from app import linkaudit

    class R:
        status_code = 200
        headers = {"content-type": "text/html"}
        url = "https://blog.example.org/post"
        text = PAGE.format(words="shirt " * 400)

    monkeypatch.setattr(linkaudit, "assert_public_url", lambda u: None)
    monkeypatch.setattr(httpx, "get", lambda *a, **k: R())
    a = linkaudit.analyse("https://blog.example.org/post", "brand.com", ["shirt"])
    urls = [x["url"] for x in a["links"]]
    assert a["link_count"] == 3 and "https://www.brand.com/product/a" in urls  # nav+footer homepage deduped
    assert a["in_content_count"] == 2 and a["dofollow_count"] == 2
    assert a["in_content"] and a["dofollow"] and a["anchor"] == "Tee A" and not a["internal"]
    assert a["score"] >= 90


def test_queue_views_restore_and_links_report():
    from fastapi.testclient import TestClient

    from app.main import app
    from app.models import ContentItem, EarnedLink

    with TestClient(app) as c:
        c.post("/login", data={"email": "admin@test.com", "password": "pw"})
        c.post("/projects", data={"name": "Q", "domain": "q-test.com"})
        pid = [x for x in c.get("/api/projects").json() if x["domain"] == "q-test.com"][0]["id"]
        with session_scope() as s:
            s.add(ContentItem(project_id=pid, channel="reddit", content_type="post", title="Post one", body="hi"))
            s.flush()
            cid = s.scalar(select(ContentItem).where(ContentItem.project_id == pid)).id
        assert "Post one" in c.get(f"/p/{pid}/queue").text  # defaults to To approve
        r = c.post(f"/p/{pid}/content/{cid}", data={"action": "published", "view": "approve",
                                                    "published_url": "https://www.reddit.com/r/x/1"})
        assert "view=approve" in str(r.url) and "moved=published" in str(r.url)
        assert "moved to" in r.text
        assert "Post one" in c.get(f"/p/{pid}/queue?view=published").text
        c.post(f"/p/{pid}/content/{cid}", data={"action": "reject", "view": "published"})
        assert "Restore" in c.get(f"/p/{pid}/queue?view=rejected").text
        c.post(f"/p/{pid}/content/{cid}", data={"action": "restore", "view": "rejected"})
        assert "Post one" in c.get(f"/p/{pid}/queue?view=approve").text
        assert c.post(f"/p/{pid}/content/{cid}", data={"action": "published", "published_url": ""}).status_code == 400
        # second paste of the same URL must not crash (unique constraint)
        c.post(f"/p/{pid}/content/{cid}", data={"action": "published", "published_url": "https://www.reddit.com/r/x/1"})
        c.post(f"/p/{pid}/links", data={"url": "https://mag.example.net/gifts", "kind": "outreach", "note": "editor"})
        with session_scope() as s:
            el = s.scalar(select(EarnedLink).where(EarnedLink.source_url == "https://mag.example.net/gifts"))
            el.status, el.score = "live", 88
            el.audit = {"link_count": 2, "dofollow_count": 2, "in_content_count": 2, "issues": [],
                        "links": [{"url": "https://q-test.com/p/1", "anchor": "Tee", "dofollow": True, "in_content": True},
                                  {"url": "https://q-test.com/c/2", "anchor": "Gifts", "dofollow": True, "in_content": True}]}
            assert s.scalar(select(func.count()).select_from(EarnedLink).where(EarnedLink.project_id == pid)) == 2
        html = c.get(f"/p/{pid}/links").text
        assert "example.net" in html and "2 link(s) to you" in html
        csv_text = c.get(f"/p/{pid}/links.csv").text
        assert csv_text.count("https://mag.example.net/gifts") == 2 and "referring_domain" in csv_text


def test_social_settings_map_to_engine_and_suggest_fills_only_empty(monkeypatch):
    from app import ai, social
    from app.worker import HANDLERS

    with session_scope() as s:
        p = Project(name="Soc", domain="soc-test.com", type="ecommerce",
                    settings={"social": {"persona": "my persona", "queries": [], "pages": ["/gifts/"]}})
        s.add(p)
        s.flush()
        conf = social.engine_config(p)
        assert conf["site"] == "https://soc-test.com" and conf["brand"]["persona"] == "my persona"
        assert conf["pages"] == [{"url": "/gifts/", "about": ""}] and conf["quora"] is True and conf["queries"] == []
        monkeypatch.setattr(ai, "social_targets", lambda **k: {
            "brand_offer": "funny tees", "relevant": "r", "looking_now": "l", "persona": "AI persona", "rules": "x",
            "link_line": "disclosure:", "queries": ["gift for dad"], "subreddits": ["gifts"], "avoid_subreddits": [],
            "reject_topics": ["wholesale"], "quora_queries": ["best gift"], "pages": ["/"]})
        import app.worker as w
        monkeypatch.setattr(w, "_site_pages", lambda d, limit=60: ["/", "/gifts/"])
        HANDLERS["suggest_social"](s, p, {})
        sc = p.settings["social"]
        assert sc["persona"] == "my persona" and sc["queries"] == ["gift for dad"] and sc["pages"] == ["/gifts/"]
        assert social.push(s, p) is None  # no engine connected -> nothing to push


def test_run_job_rejects_unknown_types():
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as c:
        c.post("/login", data={"email": "admin@test.com", "password": "pw"})
        c.post("/projects", data={"name": "J", "domain": "j-test.com"})
        pid = [x for x in c.get("/api/projects").json() if x["domain"] == "j-test.com"][0]["id"]
        assert c.post(f"/p/{pid}/jobs/rm_rf", follow_redirects=False).status_code == 404


def test_pinterest_build_approve_csv_flow(monkeypatch):
    from fastapi.testclient import TestClient

    from app import ai, pinterest
    from app.main import app
    from app.models import ContentItem
    from app.worker import HANDLERS

    monkeypatch.setattr(pinterest, "site_urls", lambda d, limit=400: ["https://pin-test.com/product/a", "https://pin-test.com/product/b"])
    monkeypatch.setattr(pinterest, "page_meta", lambda u: {"url": u, "image": u + ".jpg", "title": "T " + u[-1], "description": "d"})
    monkeypatch.setattr(ai, "pin_copy", lambda **k: {"boards": ["Funny Dad Shirts"], "pins": [
        {"url": p["url"], "title": "Pin " + p["url"][-1], "description": "desc", "board": "Funny Dad Shirts"} for p in k["pages"]]})
    with TestClient(app) as c:
        c.post("/login", data={"email": "admin@test.com", "password": "pw"})
        c.post("/projects", data={"name": "Pin", "domain": "pin-test.com"})
        pid = [x for x in c.get("/api/projects").json() if x["domain"] == "pin-test.com"][0]["id"]
        with session_scope() as s:
            p = s.get(Project, pid)
            assert pinterest.build_pins(s, p)["created"] == 2
            assert pinterest.build_pins(s, p)["created"] == 0  # already pinned pages are skipped
            assert p.settings["pinterest"]["boards"] == ["Funny Dad Shirts"]
        html = c.get(f"/p/{pid}/queue?view=approve&show=pins").text
        assert "Pin a" in html and "Approve all 2" in html
        assert "Pin a" not in c.get(f"/p/{pid}/queue?view=approve").text  # pins don't bury emails/posts
        c.post(f"/p/{pid}/pins/approve_all")
        with session_scope() as s:
            for it in s.scalars(select(ContentItem).where(ContentItem.project_id == pid, ContentItem.channel == "pinterest")):
                assert it.status == "approved"
                HANDLERS["publish_content"](s, s.get(Project, pid), {"content_id": it.id})
                assert it.status == "approved" and "bulk CSV" in it.data["note"]  # no account -> waits for CSV
        csv_text = c.get(f"/p/{pid}/pins.csv").text
        assert csv_text.startswith("Title,Media URL,Pinterest board") and "https://pin-test.com/product/a.jpg" in csv_text
        c.post(f"/p/{pid}/pins/uploaded")
        with session_scope() as s:
            assert {i.status for i in s.scalars(select(ContentItem).where(ContentItem.project_id == pid))} == {"published"}


def test_social_scan_route_exists():
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as c:
        c.post("/login", data={"email": "admin@test.com", "password": "pw"})
        c.post("/projects", data={"name": "SS", "domain": "ss-test.com"})
        pid = [x for x in c.get("/api/projects").json() if x["domain"] == "ss-test.com"][0]["id"]
        r = c.post(f"/p/{pid}/social/scan", follow_redirects=False)
        assert r.status_code == 303  # no engine connected -> back to overview, no "Unknown job"


def test_ai_teammate_guardrails_and_briefing(monkeypatch):
    from types import SimpleNamespace as N

    from app import agent, ai
    from app.models import ApiUsage, Contact, ContentItem, Event

    with session_scope() as s:
        p = Project(name="Agent Co", domain="agent-test.com", type="ecommerce",
                    settings={"sender": {"name": "", "email": "hi@mail.agent-test.com", "postal_address": "1 Main St"}})
        s.add(p)
        s.flush()
        c = Contact(project_id=p.id, email="ed@mag.com", name="Ed", unsub_token="t" * 24)
        s.add(c)
        s.flush()
        bad = ContentItem(project_id=p.id, channel="outreach_email", title="Hi [Name]", body="Hello [Name], ...", contact_id=c.id)
        good = ContentItem(project_id=p.id, channel="outreach_email", title="Gift guide idea", body="Hi Ed, loved your guide.", contact_id=c.id)
        reddit = ContentItem(project_id=p.id, channel="reddit", title="post", body="text")
        s.add_all([bad, good, reddit])
        s.flush()
        ids = (bad.id, good.id, reddit.id)
        script = [
            [("get_status", {})],
            [("approve_draft", {"item_id": ids[0]}), ("approve_draft", {"item_id": ids[1]}), ("approve_draft", {"item_id": ids[2]})],
            [("finish", {"briefing": "Reviewed 3 drafts. Fill in the sender name.", "needs_human": ["Set Settings > Sender name"]})],
        ]
        seen_results = []

        class FakeMessages:
            def create(self, **kw):
                if kw["messages"][-1]["role"] == "user" and isinstance(kw["messages"][-1]["content"], list):
                    seen_results.append(kw["messages"][-1]["content"])
                calls = script.pop(0)
                blocks = [N(type="tool_use", id=f"t{i}", name=n, input=a) for i, (n, a) in enumerate(calls)]
                return N(content=blocks, stop_reason="tool_use", usage=N(input_tokens=1000, output_tokens=200))

        monkeypatch.setattr(ai, "_client", lambda: N(messages=FakeMessages()))
        out = agent.run(s, p)
        results = [r["content"] for r in seen_results[1]]
        assert "placeholders" in results[0]          # [Name] refused
        assert "sender not ready" in results[1]       # no real sender name -> no sending
        assert "needs human approval" in results[2]   # reddit is never auto-approved
        assert {s.get(ContentItem, i).status for i in ids} == {"pending_approval"}
        brief = s.scalar(select(Event).where(Event.project_id == p.id, Event.level == "brief"))
        assert "sender name" in brief.message and brief.data["needs_human"] == ["Set Settings > Sender name"]
        assert out["spend_usd"] > 0 and agent.spent_today(s, p.id) == out["spend_usd"]
        # budget cap: a second run today with the cap already used stops before calling Claude
        s.add(ApiUsage(project_id=p.id, provider="claude_agent", units=5.0))
        s.flush()
        assert agent.run(s, p) == {"stopped": "budget"}
        assert agent.placeholders("Hi {first_name}, see <your name>") and not agent.placeholders("Hi Ed, thanks!")


def test_ai_teammate_approves_clean_email_when_sender_ready(monkeypatch):
    from types import SimpleNamespace as N

    from app import agent, ai
    from app.config import get_settings
    from app.models import Contact, ContentItem, Job

    monkeypatch.setattr(get_settings(), "engine_url", "http://engine", raising=False)
    monkeypatch.setattr(get_settings(), "engine_key", "ee_x", raising=False)
    with session_scope() as s:
        p = Project(name="Agent Two", domain="agent2-test.com", type="ecommerce",
                    settings={"sender": {"name": "Zayn Kye", "email": "hi@mail.agent2-test.com", "postal_address": "1 Main St"}})
        s.add(p)
        s.flush()
        c = Contact(project_id=p.id, email="ed@mag2.com", name="Ed", unsub_token="u" * 24)
        s.add(c)
        s.flush()
        it = ContentItem(project_id=p.id, channel="outreach_email", title="Gift guide idea", body="Hi Ed, loved your guide.", contact_id=c.id)
        s.add(it)
        s.flush()
        script = [[("approve_draft", {"item_id": it.id})], [("finish", {"briefing": "Approved 1 pitch."})]]

        class FakeMessages:
            def create(self, **kw):
                calls = script.pop(0)
                return N(content=[N(type="tool_use", id=f"t{i}", name=n, input=a) for i, (n, a) in enumerate(calls)],
                         stop_reason="tool_use", usage=N(input_tokens=10, output_tokens=10))

        monkeypatch.setattr(ai, "_client", lambda: N(messages=FakeMessages()))
        out = agent.run(s, p)
        assert out["approved"] == 1 and it.status == "approved" and it.approved_by is not None
        assert s.scalar(select(Job).where(Job.type == "publish_content", Job.project_id == p.id)) is not None


def test_import_link_profiles_between_projects():
    from fastapi.testclient import TestClient

    from app.db import SessionLocal
    from app.main import app
    from app.models import PlatformAccount, Project

    with SessionLocal() as s:
        a = Project(name="T-Shirt Crisis", domain="tshirtcrisis.com")
        b = Project(name="The Pest Help", domain="thepesthelp.com")
        s.add_all([a, b]); s.flush()
        s.add_all([
            PlatformAccount(project_id=a.id, platform="blogger", handle="Craxout", secret="enc", data={"host": "123"}),
            PlatformAccount(project_id=a.id, platform="tumblr", handle="tshirtcrisis"),  # brand-named
            PlatformAccount(project_id=a.id, platform="wordpress_hub", handle="store"),  # own site
            PlatformAccount(project_id=a.id, platform="medium", persona="founder", handle="Jane"),
            PlatformAccount(project_id=a.id, platform="devto", handle="neutral", data={"private": True}),
        ])
        s.commit()
        aid, bid = a.id, b.id
    with TestClient(app) as c:
        c.post("/login", data={"email": "admin@test.com", "password": "pw"})
        page = c.get(f"/p/{bid}/accounts").text
        assert "Craxout" in page and "tshirtcrisis" not in page.split("Import link-building")[1].split("Connect an")[0]
        ids = [x.id for x in SessionLocal().query(PlatformAccount).filter_by(project_id=aid)]
        c.post(f"/p/{bid}/accounts/import", data={"aid": [str(i) for i in ids]})
        c.post(f"/p/{bid}/accounts/import", data={"aid": [str(i) for i in ids]})  # idempotent
    with SessionLocal() as s:
        got = s.query(PlatformAccount).filter_by(project_id=bid).all()
        assert [(g.platform, g.handle, g.persona, g.secret, g.data["host"]) for g in got] == [
            ("blogger", "Craxout", "network", "enc", "123")]
        assert got[0].data["imported_from"]["project_id"] == aid


def test_sections_nav_progress_and_split():
    """Phase 2: sections in the nav, progress per section on the overview, PR vs Links opportunities."""
    from fastapi.testclient import TestClient

    from app.main import app
    from app.models import EarnedLink, Opportunity, Project
    with TestClient(app) as cl:
        cl.post("/login", data={"email": "admin@test.com", "password": "pw"})
        cl.post("/projects", data={"name": "Sec", "domain": "sec.com", "type": "ecommerce"})
        pid = [x for x in cl.get("/api/projects").json() if x["domain"] == "sec.com"][0]["id"]
        with session_scope() as s:
            s.add(Opportunity(project_id=pid, kind="pr_request", key="j1", title="JOURNO REQUEST"))
            s.add(Opportunity(project_id=pid, kind="directory", key="d1", title="DIRECTORY SPOT"))
            s.add(EarnedLink(project_id=pid, source_url="https://x.com/a", status="live", kind="directory"))
        home = cl.get(f"/p/{pid}").text
        for label in ("Links", "PR", "Traffic", "Live links", "Editorial links"):
            assert label in home, label
        assert "Playbook tasks" not in home and "Run AI teammate" not in home  # parked
        links = cl.get(f"/p/{pid}/opportunities?module=links&search=SPOT").text
        links_all = cl.get(f"/p/{pid}/opportunities?module=links&search=REQUEST").text
        pr = cl.get(f"/p/{pid}/opportunities?module=pr").text
        assert "DIRECTORY SPOT" in links and "JOURNO REQUEST" not in links_all
        assert "JOURNO REQUEST" in pr and "DIRECTORY SPOT" not in pr
        # sections setting: PR off, Content on as focus
        cl.post(f"/p/{pid}/platform", data={"m_links": "on", "m_content": "on", "focus": "content"})
        with session_scope() as s:
            assert s.get(Project, pid).settings["platform"] == {"modules": ["links", "content"], "focus": "content", "show_parked": False}
        page = cl.get(f"/p/{pid}").text
        assert "Editorial links" not in page and "Keywords doc is empty" in page  # Content section is live (Phase 4)
        assert cl.get("/").status_code == 200


def test_outbound_section_reads_app_promoter(monkeypatch):
    """Phase 3: Outbound card shows App Promoter's summary; not configured -> how to connect."""
    from fastapi.testclient import TestClient

    from app import modules
    from app.config import get_settings
    from app.main import app

    summary = {"health": "amber", "needs": [{"level": "amber", "text": "Autopilot is off: nothing moves."}], "autopilot": False,
               "scanner_secs": 120, "totals": {"installs": 2, "sent": 85, "followups_sent": 0, "human_readers": 1, "replied": 0},
               "campaigns": [{"name": "ImageFix", "installs": 2, "replied": 0, "human_readers": 1, "sent": 39, "followups_sent": 0,
                              "bounce_pct": 7.7, "status": "active"}]}
    with TestClient(app) as cl:
        cl.post("/login", data={"email": "admin@test.com", "password": "pw"})
        cl.post("/projects", data={"name": "Apps", "domain": "buzzscouts.com", "type": "saas"})
        pid = [x for x in cl.get("/api/projects").json() if x["domain"] == "buzzscouts.com"][0]["id"]
        cl.post(f"/p/{pid}/platform", data={"m_outbound": "on", "focus": "outbound"})
        monkeypatch.setattr(get_settings(), "outbound_token", "", raising=False)
        modules._OUT_CACHE.update(t=0.0, v=None)
        assert "Connect App Promoter" in cl.get(f"/p/{pid}").text
        monkeypatch.setattr(get_settings(), "outbound_token", "t" * 30, raising=False)
        monkeypatch.setattr(modules, "outbound_summary", lambda: summary)
        page = cl.get(f"/p/{pid}").text
        assert "Installs" in page and "Autopilot is off" in page and "7.7% bounced" in page


def test_content_section_loop(monkeypatch):
    """Phase 4: knowledge -> pitch -> approve/reject -> draft -> QA gate -> drafts page; rejects feed the next batch."""
    from fastapi.testclient import TestClient

    from app import ai, content
    from app.main import app
    from app.models import ContentItem, Headline, Project

    links = ["https://dj.com/a", "https://dj.com/b", "https://dj.com/c", "https://dj.com/d"]
    body = " ".join(["Powered speakers make small gigs easier to set up and carry between rooms."] * 12)
    good = ("---\ntitle: \"Best powered speakers\"\nslug: \"best-powered-speakers\"\nmeta_title: \"Best powered speakers\"\n"
            "meta_description: \"How to pick one\"\nprimary_kw: \"powered speakers\"\n---\n\n# Best powered speakers\n\n"
            f"{body} See [one]({links[0]}), [two]({links[1]}) and [three]({links[2]}).\n\n## Weight\n\n{body}\n\n## Power\n\n{body}\n")
    monkeypatch.setattr(ai, "complete_json", lambda *a, **k: {"headlines": [
        {"title": f"Headline {i}", "type": "new", "refresh_url": "", "primary_keyword": "powered speakers", "volume": "900",
         "difficulty": "12", "position": "", "cluster": "speakers", "intent": "commercial", "angle": "gap", "why_it_wins": "x",
         "evidence": "", "internal_links": [links[0], "https://not-allowed.com/x"], "words": "300", "confidence": "medium"}
        for i in range(5)]})
    monkeypatch.setattr(ai, "complete", lambda *a, **k: good)
    with TestClient(app) as cl:
        cl.post("/login", data={"email": "admin@test.com", "password": "pw"})
        cl.post("/projects", data={"name": "DJ", "domain": "dj.com", "type": "ecommerce"})
        pid = [x for x in cl.get("/api/projects").json() if x["domain"] == "dj.com"][0]["id"]
        cl.post(f"/p/{pid}/platform", data={"m_content": "on", "focus": "content"})
        assert "Keywords doc is empty" in cl.get(f"/p/{pid}").text
        r = cl.post(f"/p/{pid}/content/knowledge/save", follow_redirects=False, data={"doc_keywords": "powered speakers | 900 | 12", "doc_linkmap": "\n".join(links),
                                                     "doc_brand": "Plain, practical.", "settings": "1", "count": "2", "per": "week",
                                                     "wc_min": "100", "wc_max": "2000", "autopilot": "on", "il_enabled": "on",
                                                     "il_lo": "3", "il_hi": "6", "il_share": "30", "il_budget": "3", "delivery": "manual"})
        assert r.status_code == 303, (r.status_code, r.text[:300])
        with session_scope() as s:
            p = s.get(Project, pid)
            assert content.settings(p)["autopilot"] and content.due_count(s, p) == 2
            made = content.pitch_headlines(s, p)
            assert len(made) == 5 and made[0].data["internal_links"] == [links[0]]  # links outside the linkmap dropped
            s.flush()
            assert content.due_count(s, p) == 0  # one batch per window
            hid, rid = made[0].id, made[1].id
        page = cl.get(f"/p/{pid}/content").text
        assert "Headline 0" in page and "To pick (5)" in page
        cl.post(f"/p/{pid}/content/headlines/{hid}", data={"action": "approve"})
        cl.post(f"/p/{pid}/content/headlines/{rid}", data={"action": "reject", "reason": "too broad"})
        with session_scope() as s:
            assert "too broad" in content.docs(s, pid)["rejected"]
            p = s.get(Project, pid)
            content.tick(s, lambda *a, **k: None)  # autopilot picks the approved headline
            h = s.get(Headline, hid)
            assert h.status == "drafting"
            item = content.write_draft(s, h)
            assert item.status == "pending_approval", item.data["qa"]
            assert item.data["slug"] == "best-powered-speakers" and h.status == "drafted"
            html = content.to_html(content.parse_front(item.data["markdown"])[1])
            assert "<h2>Weight</h2>" in html
        drafts = cl.get(f"/p/{pid}/content/drafts").text
        assert "Best powered speakers" in drafts and "Download HTML" in drafts  # manual delivery
        with session_scope() as s:
            cid = s.scalar(select(ContentItem.id).where(ContentItem.project_id == pid, ContentItem.channel == "content"))
        html = cl.get(f"/p/{pid}/content/items/{cid}.html").text
        assert "<h2>Weight</h2>" in html and "---" not in html
        assert "Best powered speakers" not in cl.get(f"/p/{pid}/queue").text  # not in the Links publishing queue



def test_content_seo_rules():
    """Internal linking brain: page types, plan (hub, product share, budget, anchors), checks, link-backs."""
    import datetime as dt

    from app import content
    from app.content import seo

    cfg = content.settings(Project(name="S", domain="shop.com", settings={}))
    assert cfg["goal"] == "linkable_assets" and cfg["delivery"] == "draft" and cfg["cadence"]["count"] == 1
    assert seo._type_for("https://shop.com/product/funny-cat-tee/", "product-sitemap.xml") == "product"
    assert seo._type_for("https://shop.com/product-category/cat-shirts/", "product_cat-sitemap.xml") == "category"
    assert seo._type_for("https://shop.com/collections/cats") == "collection"
    lm = seo.linkmap_text("! pillar | https://shop.com/cat-gifts-guide/ | Cat gifts guide\n", [
        ("product", "https://shop.com/product/funny-cat-tee/", "Funny cat tee"),
        ("product", "https://shop.com/product/cat-mom-shirt/", "Cat mom shirt"),
        ("category", "https://shop.com/product-category/cat-shirts/", "Cat shirts"),
        ("post", "https://shop.com/how-to-wash-graphic-tees/", "How to wash graphic tees"),
        ("post", "https://shop.com/cat-lover-gift-ideas/", "Cat lover gift ideas"),
        ("product", "https://shop.com/product/dog-dad-tee/", "Dog dad tee")])
    assert "Cat gifts guide" in seo.linkmap_text(lm, []) and seo.SYNC_MARK in lm  # manual top kept on re-sync
    pages = seo.parse_pages(lm)
    assert pages[0]["type"] == "pillar" and pages[0]["priority"]
    plan = seo.plan_links(cfg, pages, "best cat shirts gift for cat lovers", 1500, [])
    assert seo.link_range(cfg, 1500) == (4, 9)
    assert plan[0]["type"] in seo.HUBS and any(p["type"] == "product" for p in plan)
    assert all("anchor_style" in p for p in plan) and len({p["url"] for p in plan}) == len(plan)
    now = dt.datetime.now(dt.timezone.utc)
    busy = [("https://shop.com/product/funny-cat-tee/", "funny cat tee", now)] * 3
    assert all(p["url"] != "https://shop.com/product/funny-cat-tee/" for p in seo.plan_links(cfg, pages, "funny cat tee", 1500, busy))
    md = ("---\ntitle: x\n---\n\n# X\n\nIntro with [a tee](https://shop.com/product/funny-cat-tee/).\n\n"
          "Body [guide](https://shop.com/cat-gifts-guide/) and [guide again](https://shop.com/cat-gifts-guide/).\n")
    codes = {c for _lv, c, _m in seo.check(md, cfg, pages, busy, 300, "shop.com")}  # 3 links in 300 words = too dense
    assert {"link_density", "same_page_twice", "money_link_intro", "page_over_budget"} <= codes, codes
    off = {**cfg, "internal_links": {**cfg["internal_links"], "enabled": False}}
    assert [c for _lv, c, _m in seo.check(md, off, pages, [], 1000, "shop.com")] == ["links_not_wanted"]
    backs = seo.link_backs(pages, "cat lover gift shirts", "https://shop.com/new-post/")
    assert backs and backs[0]["url"] == "https://shop.com/cat-lover-gift-ideas/"


def test_global_settings_refuses_autofilled_password():
    """A browser-autofilled password must never replace the Anthropic / engine key."""
    from fastapi.testclient import TestClient

    from app.main import app
    from app.models import AppSetting
    with TestClient(app) as cl:
        cl.post("/login", data={"email": "admin@test.com", "password": "pw"})
        r = cl.post("/settings", data={"anthropic_api_key": "HanzlaK12345"}, follow_redirects=False)
        assert r.status_code == 303 and "error=" in r.headers["location"]
        with session_scope() as s:
            row = s.get(AppSetting, "anthropic_api_key")
            assert row is None or not row.value
        assert "doesn" in cl.get(r.headers["location"]).text


def test_content_needs_notes_never_published():
    from app import content

    md = ("# T\n\n[NEEDS IMAGE: featured image of gifts]\n\nGood text [NEEDS SOURCE: real test notes] here.\n\n"
          "> [NEEDS IMAGE: alt text later]\n\nMore.\n")
    assert [k for k, _ in content.needs(md)] == ["image", "source", "image"]
    html = content.to_html(md)
    assert "NEEDS" not in html and "Good text here." in html and "More." in html


def test_content_stock_images(monkeypatch):
    """Image notes -> stock photos: first = featured, no repeats, instruction-notes ignored, upload used for WordPress."""
    from app.content import images

    assert images.parse_note("featured image showing a wrapped gift pile at a party. media.md is empty | gift pile at a party") == \
        ("a wrapped gift pile at a party", "gift pile at a party")
    assert images.parse_note("write alt text once the featured image is chosen") is None
    calls = []

    def fake_search(key, query, used, n=1):
        calls.append(query)
        pool = [{"id": str(i), "url": f"https://img/{i}.jpg", "photographer": "Ana", "page": ""} for i in range(1, 6)]
        return [p for p in pool if p["id"] not in used][:n]

    monkeypatch.setattr(images, "search_pexels", fake_search)
    md = ("# T\n\n[NEEDS IMAGE: gifts on a table | gifts on a table]\n\nText.\n\n[NEEDS IMAGE: office party laughing | coworkers laughing]\n\n"
          "[NEEDS IMAGE: write alt text once the featured image is chosen]\n")
    up = lambda url, fn, alt, cap: {"id": 99, "url": "https://site/wp-content/" + fn + ".jpg"}  # noqa: E731
    out, featured, ids = images.fill(md, key="k", used={"1"}, upload=up)
    assert featured == {"id": 99, "url": "https://site/wp-content/gifts-on-a-table.jpg", "alt": "gifts on a table"}
    assert ids == ["2", "3"] and "1" not in ids  # never reuses a photo
    assert "![coworkers laughing](https://site/wp-content/coworkers-laughing.jpg)" in out and "Photo: Ana / Pexels" in out
    assert "gifts on a table](" not in out  # featured image is not repeated in the body
    assert "write alt text" in out  # instruction note left for strip_needs()
    out2, f2, ids2 = images.fill(md, key="", used=set())
    assert out2 == md and f2 is None and ids2 == []  # no key: nothing changes



def test_traffic_native_scan_and_actions(monkeypatch):
    """Phase 5: native Traffic engine: collect -> prefilter -> triage -> draft; inbox actions; Banned here; link every Nth."""
    import datetime as dt

    from fastapi.testclient import TestClient

    from app import ai, traffic
    from app.main import app
    from app.models import ContentItem, TrafficItem

    now = dt.datetime.now(dt.timezone.utc)
    threads = [
        {"id": "reddit_a", "source": "reddit", "sub": "GiftIdeas", "title": "Need a funny gift for my coworker", "body": "under $25",
         "url": "https://reddit.com/a", "created": now, "comments": 2, "locked": False, "over18": False},
        {"id": "reddit_b", "source": "reddit", "sub": "GiftIdeas", "title": "Old thread", "body": "", "url": "https://reddit.com/b",
         "created": now - dt.timedelta(days=3), "comments": 0, "locked": False, "over18": False},
        {"id": "reddit_c", "source": "reddit", "sub": "Banned", "title": "blocked sub", "body": "", "url": "https://reddit.com/c",
         "created": now, "comments": 0, "locked": False, "over18": False},
        {"id": "reddit_d", "source": "reddit", "sub": "GiftIdeas", "title": "casino gift", "body": "", "url": "https://reddit.com/d",
         "created": now, "comments": 0, "locked": False, "over18": False}]
    monkeypatch.setattr(traffic, "reddit_search", lambda c, q: threads)
    monkeypatch.setattr(traffic, "reddit_new", lambda c, sub: [])
    monkeypatch.setattr(traffic, "quora_search", lambda c, q: [])
    monkeypatch.setattr(traffic, "subreddit_rules", lambda s, c, sub: "Be nice")
    monkeypatch.setattr(traffic.time, "sleep", lambda x: None)
    monkeypatch.setattr(ai, "complete_json", lambda *a, **k: {"relevant": True, "live_problem": True, "us_likely": True, "category": "gifts",
                                                              "reject_reason": "", "link_ok": True, "page": "/gifts", "why": "asks for gifts"})
    monkeypatch.setattr(ai, "complete", lambda prompt, system="", **k: "Try a funny mug." + (" link" if "utm_source" in system else ""))
    with TestClient(app) as cl:
        cl.post("/login", data={"email": "admin@test.com", "password": "pw"})
        cl.post("/projects", data={"name": "Tr", "domain": "tr-test.com"})
        pid = [x for x in cl.get("/api/projects").json() if x["domain"] == "tr-test.com"][0]["id"]
        with session_scope() as s:
            s.get(Project, pid).settings = {"social": {"queries": ["funny gift"], "blocked_subreddits": ["Banned"],
                                                       "reject_topics": ["casino"], "pages": ["/gifts"], "quora": False, "link_every_nth": 1}}
        with session_scope() as s:
            res = traffic.scan(s, s.get(Project, pid))
            assert (res["found"], res["fresh"], res["drafts"]) == (4, 1, 1), res
        with session_scope() as s:
            assert traffic.scan(s, s.get(Project, pid))["drafts"] == 0  # seen threads are never scored twice
            it = s.scalar(select(TrafficItem).where(TrafficItem.project_id == pid))
            iid = it.id
            assert it.with_link and "link" in it.draft and it.category == "gifts"
        page = cl.get(f"/p/{pid}/social").text
        assert "Need a funny gift for my coworker" in page and "Posted it" in page
        cl.post(f"/p/{pid}/social/items/{iid}/toggle", data={})
        cl.post(f"/p/{pid}/social/items/{iid}/posted", data={"draft": "Edited answer", "comment_url": "https://reddit.com/a/c1"})
        with session_scope() as s:
            it = s.get(TrafficItem, iid)
            assert it.status == "posted" and it.draft == "Edited answer" and not it.with_link
            ci = s.scalar(select(ContentItem).where(ContentItem.project_id == pid, ContentItem.content_type == "answer"))
            assert ci.published_url == "https://reddit.com/a/c1"
            it.status = "pending"
        cl.post(f"/p/{pid}/social/items/{iid}/banned", data={"subreddit": "GiftIdeas"})
        with session_scope() as s:
            assert "GiftIdeas" in s.get(Project, pid).settings["social"]["blocked_subreddits"]
            assert s.get(TrafficItem, iid).status == "skipped"
        assert "Answers to post" in cl.get(f"/p/{pid}").text


def test_traffic_reddit_via_google():
    from app import traffic

    items = traffic._reddit_items([
        {"type": "organic", "url": "https://www.reddit.com/r/GiftIdeas/comments/1abc2d/need_a_gag_gift/", "title": "Need a gag gift : r/GiftIdeas - Reddit",
         "description": "Looking for something under $25", "timestamp": "2026-11-28 10:00:00 +00:00"},
        {"type": "organic", "url": "https://www.reddit.com/r/GiftIdeas/", "title": "r/GiftIdeas"}])
    assert len(items) == 1 and items[0]["id"] == "reddit_1abc2d" and items[0]["sub"] == "GiftIdeas"
    assert items[0]["title"] == "Need a gag gift" and items[0]["via"] == "google" and items[0]["created"].year == 2026


def test_pr_section(monkeypatch):
    """Phase 6: author extraction, email guessing, journalist list, story, pitch draft, approve -> send job; pages render."""
    from fastapi.testclient import TestClient

    from app import ai, pr
    from app.main import app
    from app.models import Contact, ContentItem, Job, PRStory

    page = ('<html><head><meta property="og:site_name" content="Modern Retail"><script type="application/ld+json">'
            '{"@type":"NewsArticle","author":{"@type":"Person","name":"Jane Doe","url":"/author/jane"}}</script></head>'
            '<body>by Jane <a href="mailto:jane.doe@modernretail.co">mail</a></body></html>')
    a = pr.extract_author(page, "https://www.modernretail.co/x/article")
    assert a == {"name": "Jane Doe", "author_url": "https://www.modernretail.co/author/jane", "outlet": "Modern Retail",
                 "emails": ["jane.doe@modernretail.co"]}
    assert pr.guess_emails("Jane Q. Doe", "site.com")[0] == "jane.doe@site.com"
    monkeypatch.setattr(ai, "complete_json", lambda *a, **k: {"subject": "Data on pre-consent pixels", "body": "Hi Jane, ..."})
    with TestClient(app) as cl:
        cl.post("/login", data={"email": "admin@test.com", "password": "pw"})
        cl.post("/projects", data={"name": "Cleanload", "domain": "cleanload.app", "type": "saas"})
        pid = [x for x in cl.get("/api/projects").json() if x["domain"] == "cleanload.app"][0]["id"]
        cl.post(f"/p/{pid}/platform", data={"m_pr": "on", "focus": "pr"})
        cl.post(f"/p/{pid}/pr/do/settings", data={"topics": "CIPA lawsuit pixel\ncookie consent ecommerce", "news_watch": "on"})
        with session_scope() as s:
            p = s.get(Project, pid)
            assert pr.settings(p)["topics"] == ["CIPA lawsuit pixel", "cookie consent ecommerce"]
            c = pr.add_journalist(s, p, {"url": "https://www.modernretail.co/x/article", "title": "Pixels"}, a, "jane.doe@modernretail.co", "published")
            st = PRStory(project_id=pid, kind="data", title="61% of stores track before consent", facts="61% ...")
            s.add(st)
            s.flush()
            item = pr.draft_pitch(s, p, c, st)
            s.flush()
            assert item.content_type == "pitch" and item.status == "pending_approval" and item.data["story_id"] == st.id
            iid = item.id
        for path in ("pr", "pr/journalists", "pr/news"):
            assert cl.get(f"/p/{pid}/{path}").status_code == 200, path
        assert "Jane Doe" in cl.get(f"/p/{pid}/pr/journalists").text and "Pitches to approve (1)" in cl.get(f"/p/{pid}/pr/journalists").text
        cl.post(f"/p/{pid}/pr/do/approve", data={"content_id": iid, "title": "Data on pixels", "body": "Hi Jane"})
        with session_scope() as s:
            assert s.get(ContentItem, iid).status == "approved"
            assert s.scalar(select(Job).where(Job.type == "publish_content", Job.project_id == pid)) is not None
