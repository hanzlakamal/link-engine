from app import prcrm
from app.db import SessionLocal
from app.models import Contact, PRJournalist, PRList, Project

CSV = """Full Name,Email Address,Publication,Domain,Beat,Country
Jane Doe,jane@techdaily.com,Tech Daily,techdaily.com,ecommerce; retail,us
Jane Doe,JANE.DOE@gmail.com,Tech Daily,techdaily.com,startups,US
Bob Ray,bob@shopnews.io,Shop News,https://www.shopnews.io/about,shopify,GB
,not-an-email,,,,
"""


def test_import_dedupe_search_lists_bulk():
    with SessionLocal() as s:
        p = Project(name="P", domain="p.com")
        s.add(p)
        s.flush()
        r = prcrm.import_csv(s, CSV, project_id=p.id, tags=["batch1"])
        assert r["mapping"]["Email Address"] == "email" and r["mapping"]["Beat"] == "beats"
        assert (r["added"], r["merged"], r["skipped"]) == (2, 1, 1)
        jane = s.query(PRJournalist).filter_by(email="jane@techdaily.com").one()
        assert {e["email"] for e in jane.emails} == {"jane@techdaily.com", "jane.doe@gmail.com"}
        assert set(jane.beats) == {"ecommerce", "retail", "startups"} and jane.outlet.domain == "techdaily.com"
        # secondary email finds the same person
        assert prcrm.find_journalist(s, "jane.doe@gmail.com").id == jane.id
        bob = s.query(PRJournalist).filter_by(email="bob@shopnews.io").one()
        assert bob.outlet.domain == "shopnews.io"
        assert [j.id for j in s.scalars(prcrm.query(s, {"beat": "retail"}))] == [jane.id]
        assert [j.id for j in s.scalars(prcrm.query(s, {"country": "GB"}))] == [bob.id]
        assert len(s.scalars(prcrm.query(s, {"tag": "batch1"})).all()) == 2
        # lists: static + smart
        st = PRList(name="Static", kind="static", filters={})
        sm = PRList(name="Shopify writers", kind="smart", filters={"beat": "shopify"})
        s.add_all([st, sm])
        s.flush()
        prcrm.bulk(s, [jane.id], "add_to_list", str(st.id))
        assert prcrm.list_counts(s, [st, sm], None) == {st.id: 1, sm.id: 1}
        # pipeline + dnc
        prcrm.bulk(s, [jane.id, bob.id], "stage", "pitched", project_id=p.id)
        assert len(s.scalars(prcrm.query(s, {"stage": "pitched"}, p.id)).all()) == 2
        prcrm.bulk(s, [bob.id], "dnc")
        assert [j.id for j in s.scalars(prcrm.query(s, {}))] == [jane.id]
        prcrm.log(s, jane.id, "email_out", "Pitch sent", p.id)
        res = prcrm.bulk(s, [jane.id, bob.id], "delete")
        assert res == {"done": 1, "kept": 1}


def test_backfill_from_old_contacts():
    with SessionLocal() as s:
        p = Project(name="P", domain="p.com")
        s.add(p)
        s.flush()
        s.add(Contact(project_id=p.id, email="amy@mag.com", name="Amy", domain="mag.com", status="contacted",
                      data={"kind": "journalist", "outlet": "Mag", "email_status": "valid", "articles": [{"url": "https://mag.com/a", "title": "A"}]}))
        s.flush()
        assert prcrm.backfill(s) == 1
        j = s.query(PRJournalist).one()
        assert j.email_status == "valid" and j.articles[0]["url"] == "https://mag.com/a"
        assert len(s.scalars(prcrm.query(s, {"stage": "pitched"}, p.id)).all()) == 1


def test_media_screens():
    from fastapi.testclient import TestClient

    from app.main import app
    with TestClient(app) as c:
        c.post("/login", data={"email": "admin@test.com", "password": "pw"})
        r = c.post("/media/import", data={"text": CSV})
        assert r.status_code == 200 and "Check the columns" in r.text
        r = c.post("/media/import", data={"text": CSV, "step": "run", "map_0": "name", "map_1": "email", "map_2": "outlet", "map_3": "outlet_domain", "map_4": "beats", "map_5": "country"})
        assert "2 new, 1 merged" in r.text
        r = c.get("/media?beat=shopify")
        assert r.status_code == 200 and "Bob Ray" in r.text and "Jane Doe" not in r.text
        with SessionLocal() as s:
            bob = s.query(PRJournalist).filter_by(email="bob@shopnews.io").one()
        r = c.post("/media/bulk", data={"filters": "beat=shopify", "all": "1", "action": "new_list", "value": "Shopify"}, follow_redirects=False)
        assert r.status_code == 303 and "1%20updated" in r.headers["location"]
        r = c.post("/media/lists", data={"filters": "country=GB", "name": "UK", "kind": "smart"}, follow_redirects=False)
        assert c.get(r.headers["location"]).status_code == 200
        c.post(f"/media/j/{bob.id}", data={"act": "note", "text": "Met at conference"})
        r = c.get(f"/media/j/{bob.id}")
        assert "Met at conference" in r.text and "shopnews.io" in r.text
        assert c.get("/media/outlets").status_code == 200
        assert "bob@shopnews.io" in c.get("/media/export.csv").text


def test_crm_shell_pages():
    from fastapi.testclient import TestClient

    from app.main import app
    with TestClient(app) as c:
        c.post("/login", data={"email": "admin@test.com", "password": "pw"})
        c.post("/media/import", data={"text": CSV, "step": "run", "map_0": "name", "map_1": "email", "map_2": "outlet", "map_3": "outlet_domain"})
        with SessionLocal() as s:
            p = Project(name="Cleanload", domain="cleanload.app")
            s.add(p)
            s.commit()
            j = s.query(PRJournalist).filter_by(email="bob@shopnews.io").one()
            prcrm.relation(s, p.id, j.id)
            prcrm.log(s, j.id, "email_out", "Pitch", p.id)
            prcrm.set_stage(s, p.id, j.id, "replied")
            s.commit()
            pid, jid = p.id, j.id
        r = c.get("/crm")
        assert r.status_code == 200 and "Pitches sent" in r.text and "Bob Ray" in r.text
        r = c.get(f"/crm/project?pid={pid}&back=/media", follow_redirects=False)
        assert r.headers["location"] == "/media"
        r = c.get("/media")
        assert "Replied" in r.text and "Cleanload" in r.text
        r = c.get(f"/media/j/{jid}?partial=1")
        assert r.status_code == 200 and "<html" not in r.text and "Timeline" in r.text
        assert c.get("/crm/requests").status_code == 200


def test_campaign_flow_hooks():
    from app import prcampaigns
    from app.models import ContentItem, PRActivity, PRCampaignMember
    with SessionLocal() as s:
        p = Project(name="P", domain="p.com")
        s.add(p)
        s.flush()
        prcrm.import_csv(s, CSV)
        js = s.query(PRJournalist).all()
        camp = prcampaigns.create(s, p.id, "Launch", None)
        r = prcampaigns.add_members(s, camp, [j.id for j in js])
        assert r == {"added": 2, "skipped": 0}
        m = s.query(PRCampaignMember).filter_by(campaign_id=camp.id).first()
        it = ContentItem(project_id=p.id, contact_id=m.contact_id, channel="outreach_email", content_type="pitch", title="Hi", body="x",
                         status="published", data={"pr": True, "campaign_id": camp.id, "step": 1})
        s.add(it)
        s.flush()
        from app.models import Contact
        c = s.get(Contact, m.contact_id)
        prcampaigns.on_sent(s, it, c)
        assert m.stage == "pitched" and m.sent_at is not None
        prcampaigns.on_event(s, it, c, "reply", "Out until Monday", "out_of_office")
        assert m.stage == "pitched", "auto-replies are not replies"
        prcampaigns.on_event(s, it, c, "reply", "Sounds great, send data", "interested")
        assert m.stage == "interested"
        st = prcampaigns.stats(s, [camp.id])[camp.id]
        assert st["sent"] == 1 and st["reply_rate"] == 100 and st["total"] == 2
        kinds = [a.kind for a in s.query(PRActivity).filter_by(journalist_id=m.journalist_id)]
        assert "email_out" in kinds and "reply" in kinds
        prcampaigns.on_event(s, it, c, "unsubscribe")
        assert s.get(PRJournalist, m.journalist_id).do_not_contact


def test_campaign_screens():
    from fastapi.testclient import TestClient

    from app.main import app
    from app.models import Job, PRCampaignMember
    with TestClient(app) as c:
        c.post("/login", data={"email": "admin@test.com", "password": "pw"})
        c.post("/media/import", data={"text": CSV, "step": "run", "map_0": "name", "map_1": "email", "map_2": "outlet", "map_3": "outlet_domain", "map_4": "beats"})
        with SessionLocal() as s:
            p = Project(name="Cleanload", domain="cleanload.app")
            s.add(p)
            s.commit()
            pid = p.id
        r = c.post("/crm/campaigns/new", data={"project_id": pid, "name": "Privacy study", "story_title": "74% load trackers early",
                                               "story_facts": "242 stores audited", "source": "filter", "f_beat": "shopify", "score": "1",
                                               "followups": "2", "followup_days": "4"}, follow_redirects=False)
        assert r.status_code == 303
        loc = r.headers["location"]
        cid = int(loc.split("/")[3].split("?")[0])
        board = c.get(loc)
        assert board.status_code == 200 and "Bob Ray" in board.text and "Draft 1 pitches" in board.text
        with SessionLocal() as s:
            m = s.query(PRCampaignMember).filter_by(campaign_id=cid).one()
            assert s.query(Job).filter_by(type="pr_score").count() == 1
            mid = m.id
        r = c.post(f"/crm/campaigns/{cid}/do/draft", data={}, follow_redirects=False)
        assert r.status_code == 303
        with SessionLocal() as s:
            job = s.query(Job).filter_by(type="pr_pitch").one()
            assert job.payload["campaign_id"] == cid
        assert c.post(f"/crm/campaigns/{cid}/do/stage", data={"member_id": mid, "stage": "interested"}).json() == {"ok": True}
        for tab in ("table", "drafts", "settings"):
            assert c.get(f"/crm/campaigns/{cid}?tab={tab}").status_code == 200
        assert "Privacy study" in c.get("/crm/campaigns").text
        assert c.get("/crm/campaigns/new").status_code == 200


def test_campaign_followups_respect_settings():
    from datetime import datetime, timedelta, timezone

    from app import outreach, prcampaigns
    from app.models import ContentItem, PRCampaignMember
    with SessionLocal() as s:
        p = Project(name="P", domain="p.com")
        s.add(p)
        s.flush()
        prcrm.import_csv(s, CSV)
        camp = prcampaigns.create(s, p.id, "C", None, {"followups": 1, "followup_days": 3})
        prcampaigns.add_members(s, camp, [j.id for j in s.query(PRJournalist)])
        m = s.query(PRCampaignMember).first()
        from app.models import Contact
        s.get(Contact, m.contact_id).status = "contacted"
        old = datetime.now(timezone.utc) - timedelta(days=4)
        it = ContentItem(project_id=p.id, contact_id=m.contact_id, channel="outreach_email", content_type="pitch", title="t", body="b",
                         status="published", data={"pr": True, "campaign_id": camp.id, "step": 1}, updated_at=old)
        s.add(it)
        s.flush()
        assert outreach.due_followups(s, p) == [it]
        camp.status = "paused"
        assert outreach.due_followups(s, p) == []


def test_inbox_flow():
    from fastapi.testclient import TestClient

    from app import prcampaigns
    from app.main import app
    from app.models import Contact, ContentItem, Job, PRActivity, PRCampaignMember
    with TestClient(app) as c:
        c.post("/login", data={"email": "admin@test.com", "password": "pw"})
        with SessionLocal() as s:
            p = Project(name="P", domain="p.com")
            s.add(p)
            s.flush()
            prcrm.import_csv(s, CSV)
            camp = prcampaigns.create(s, p.id, "C", None)
            prcampaigns.add_members(s, camp, [j.id for j in s.query(PRJournalist)])
            m = s.query(PRCampaignMember).first()
            ct = s.get(Contact, m.contact_id)
            it = ContentItem(project_id=p.id, contact_id=ct.id, channel="outreach_email", content_type="pitch", title="Data on trackers",
                             body="Hi", status="published", data={"pr": True, "campaign_id": camp.id, "step": 1})
            s.add(it)
            s.flush()
            prcampaigns.on_sent(s, it, ct)
            prcampaigns.on_event(s, it, ct, "reply", "Wants the data", "interested", snippet="Can you send the full dataset?", subject="Re: Data on trackers")
            s.commit()
            aid = s.query(PRActivity).filter_by(kind="reply").one().id
            mid = m.id
        r = c.get("/crm/inbox")
        assert "Can you send the full dataset?" in r.text and "Needs reply" in r.text
        r = c.post(f"/crm/inbox/{aid}/suggest", follow_redirects=False)  # no AI key in tests: fails gracefully
        assert r.status_code == 303 and "AI%20suggestion%20failed" in r.headers["location"].replace(" ", "%20")
        r = c.post(f"/crm/inbox/{aid}/send", data={"subject": "Re: Data", "body": "Here it is: link"}, follow_redirects=False)
        assert r.status_code == 303
        with SessionLocal() as s:
            rep = s.query(ContentItem).filter_by(content_type="reply").one()
            assert rep.status == "approved" and rep.data["followed_up"] and rep.data["campaign_id"]
            assert s.query(Job).filter_by(type="publish_content").count() == 1
            assert s.get(PRActivity, aid).data["handled"]
        assert "Inbox zero" in c.get("/crm/inbox").text
        c.post(f"/crm/inbox/{aid}/stage", data={"stage": "covered"})
        with SessionLocal() as s:
            assert s.get(PRCampaignMember, mid).stage == "covered"


DS = {"app": "imagefix", "stores": 418, "period": {"from": "2026-11-01", "to": "2026-12-10"}, "sample_note": "Crawler sample.",
      "metrics": [{"key": "missing_pct", "kind": "number", "overall": {"n": 418, "mean": 41.3, "median": 38.5, "pct_nonzero": 87.2},
                   "by": {"country": [{"group": "US", "n": 200, "mean": 44.1, "median": 40, "pct_nonzero": 90.5}]}}],
      "top_lists": {"examples": [{"name": "hero", "pct_of_stores": 12.4}]}}


def test_factory_angles_drop_invented_numbers(monkeypatch):
    from app import ai, prfactory
    monkeypatch.setattr(prfactory, "dataset", lambda app: DS)
    monkeypatch.setattr(ai, "complete_json", lambda *a, **k: {"angles": [
        {"headline": "87% of Shopify stores miss alt text", "angle": "a", "beats": ["Ecommerce", "Accessibility"], "why_now": "w",
         "facts": ["87.2% of 418 stores have images without alt text", "US stores: median 40% of images missing alt text", "Half of all stores lose 3,000 sales"]},
        {"headline": "Made up", "angle": "b", "beats": [], "why_now": "", "facts": ["93% of stores are invisible", "77.7% fail"]}]})
    assert "median 38.5" in prfactory.as_text(DS)
    with SessionLocal() as s:
        p = Project(name="P", domain="p.com")
        s.add(p)
        s.flush()
        made = prfactory.suggest_angles(s, p, "imagefix")
        assert len(made) == 1, "angle with invented numbers dropped"
        st = made[0]
        assert st.status == "idea" and st.data["dropped_facts"] == 1 and "3,000" not in st.facts and st.data["beats"] == ["ecommerce", "accessibility"]


def test_factory_screens(monkeypatch):
    from fastapi.testclient import TestClient

    from app import prfactory
    from app.main import app
    from app.models import Job, PRCampaign, PRStory
    monkeypatch.setattr(prfactory, "apps", lambda: [{"app": "imagefix", "stores": 418}])
    with TestClient(app) as c:
        c.post("/login", data={"email": "admin@test.com", "password": "pw"})
        c.post("/media/import", data={"text": CSV, "step": "run", "map_0": "name", "map_1": "email", "map_2": "outlet", "map_3": "outlet_domain", "map_4": "beats"})
        with SessionLocal() as s:
            p = Project(name="P", domain="p.com")
            s.add(p)
            s.flush()
            st = PRStory(project_id=p.id, kind="data", status="idea", title="Alt text study", angle="a", facts="- f", data={"beats": ["shopify", "retail"]})
            s.add(st)
            s.commit()
            pid, sid = p.id, st.id
        r = c.get("/crm/stories")
        assert "Alt text study" in r.text and "imagefix · 418 stores" in r.text
        c.post("/crm/stories/do/angles", data={"project_id": pid, "app": "imagefix"})
        r = c.get(f"/crm/stories/{sid}")
        assert "journalists in the database match" in r.text
        r = c.post("/crm/stories/do/launch", data={"story_id": sid, "beats": "shopify, retail", "find": "1"}, follow_redirects=False)
        assert r.status_code == 303 and "2%20matching" in r.headers["location"].replace(" ", "%20")
        with SessionLocal() as s:
            assert s.query(PRCampaign).one().story_id == sid
            assert {j.type for j in s.query(Job)} >= {"pr_factory_angles", "pr_find_journalists", "pr_score"}


def test_search_study_dataset_and_cost_guard(monkeypatch):
    from app import prfactory, prsearch
    nat = {"first dance songs": {"search_volume": 49500, "monthly_searches": [{"year": 2026, "month": m, "search_volume": 30000 + m * 3000} for m in range(1, 13)]},
           "wedding entrance songs": {"search_volume": 14800, "monthly_searches": []}}
    by_state = {"Texas": {"first dance songs": 4000, "wedding entrance songs": 1000}, "Ohio": {"first dance songs": 300, "wedding entrance songs": 700}}
    d = prsearch.build_dataset(["first dance songs", "wedding entrance songs"], nat, by_state)
    assert "Texas: 'first dance songs' 80.0% share" in d["text"] and "Ohio: 'wedding entrance songs' 70.0%" in d["text"]
    assert "peak month December (66000) is 2.0x the lowest month January (33000)" in d["text"]
    allowed = prfactory.allowed_numbers(d)
    assert prfactory.fact_ok("In Texas, first dance songs take 80% of searches", allowed)
    assert not prfactory.fact_ok("Searches jumped 340% in Ohio", allowed)

    class FakeClient:
        def get(self, path):
            class R:
                def json(_s):
                    if "user_data" in path:
                        return {"tasks": [{"result": [{"money": {"balance": 0.07}}]}]}
                    return {"tasks": [{"result": [{"location_code": 1, "location_name": "Texas,United States", "location_type": "State"}]}]}
            return R()
    import pytest
    with pytest.raises(RuntimeError, match="balance"):
        prsearch.study(["a", "b"], FakeClient())


def test_search_study_route_low_balance(monkeypatch):
    from fastapi.testclient import TestClient

    from app import prsearch
    from app.main import app
    from app.models import Job
    monkeypatch.setattr(prsearch, "balance", lambda c=None: 0.07)
    with TestClient(app) as c:
        c.post("/login", data={"email": "admin@test.com", "password": "pw"})
        with SessionLocal() as s:
            p = Project(name="Hollywood DJ", domain="hollywooddj.com")
            s.add(p)
            s.commit()
            pid = p.id
        r = c.post("/crm/stories/search", data={"project_id": pid, "keywords": "first dance songs\nwedding dj", "source": "dataforseo"}, follow_redirects=False)
        assert "balance" in r.headers["location"]
        with SessionLocal() as s:
            assert s.query(Job).filter_by(type="pr_search_study").count() == 0
        monkeypatch.setattr(prsearch, "balance", lambda c=None: 10.0)
        c.post("/crm/stories/search", data={"project_id": pid, "keywords": "first dance songs\nwedding dj", "source": "dataforseo"})
        with SessionLocal() as s:
            assert s.query(Job).filter_by(type="pr_search_study").one().payload["source"] == "dataforseo"
        monkeypatch.setattr(prsearch, "balance", lambda c=None: 0.0)
        r = c.post("/crm/stories/search", data={"project_id": pid, "keywords": "a\nb\nc\nd\ne\nf"}, follow_redirects=False)
        assert "free" in r.headers["location"]
        with SessionLocal() as s:
            j = s.query(Job).filter_by(type="pr_search_study").order_by(Job.id.desc()).first()
            assert j.payload["source"] == "trends" and len(j.payload["keywords"]) == 5


def test_requests_autopilot():
    from datetime import datetime, timezone

    from fastapi.testclient import TestClient

    from app import prrequests
    from app.main import app
    from app.models import ContentItem, Job, Opportunity
    now = datetime(2026, 12, 11, tzinfo=timezone.utc)
    assert prrequests.parse_deadline("Dec 14, 5pm ET", now).day == 14
    assert prrequests.parse_deadline("14th December", now).month == 12
    assert prrequests.parse_deadline("Jan 3", now).year == 2027
    assert prrequests.parse_deadline("ASAP", now) is None
    with TestClient(app) as c:
        c.post("/login", data={"email": "admin@test.com", "password": "pw"})
        with SessionLocal() as s:
            p = Project(name="Pest Help", domain="thepesthelp.com")
            s.add(p)
            s.flush()
            a = Opportunity(project_id=p.id, kind="pr_request", key="a", title="Tips to keep mice out in winter", domain="homes.com",
                            data={"deadline": "2026-12-30", "how_to_respond": "Email jo@homes.com with tips", "source": "helpareporter.com", "outlet": "Homes"})
            b = Opportunity(project_id=p.id, kind="pr_request", key="b", title="Bed bug myths", data={"deadline": "2026-12-13", "how_to_respond": "Answer on Qwoted"})
            s.add_all([a, b])
            s.commit()
            aid, bid = a.id, b.id
        r = c.get("/crm/requests")
        assert r.text.index("Bed bug myths") < r.text.index("Tips to keep mice"), "nearest deadline first"
        r = c.get(f"/crm/requests?open={bid}")
        assert "web form" in r.text and "Copy answer" in r.text
        r = c.post(f"/crm/requests/{aid}/send", data={"subject": "Re: mice", "answer": "Seal gaps under 6mm..."}, follow_redirects=False)
        assert r.status_code == 303
        with SessionLocal() as s:
            it = s.query(ContentItem).filter_by(content_type="pr_answer").one()
            assert it.status == "approved" and s.get(Opportunity, aid).status == "done"
            assert s.query(Job).filter_by(type="publish_content").count() == 1
            assert s.query(PRJournalist).filter_by(email="jo@homes.com").one()
        c.post(f"/crm/requests/{bid}/skip")
        c.post("/crm/requests-quotes", data={"project_id": p.id, "quote_bank": "Mice fit through a 6mm gap.", "spokesperson": "Dan, pest expert"})
        with SessionLocal() as s:
            assert s.get(Project, p.id).settings["pr"]["quote_bank"].startswith("Mice")
            assert s.get(Opportunity, bid).status == "rejected"



def test_trends_dataset():
    from app import prfactory, prtrends
    geo = [{"geoName": "Texas", "value": [70, 30], "hasData": [True, True]}, {"geoName": "Ohio", "value": [20, 80], "hasData": [True, True]},
           {"geoName": "Wyoming", "value": [100, 0], "hasData": [True, False]}]
    ts = [{"time": "1735689600", "value": [20, 10]}, {"time": "1749168000", "value": [80, 10]}]  # Jan 1 2025, Jun 6 2025
    d = prtrends.build_dataset(["first dance songs", "wedding entrance songs"], "US", geo, ts)
    assert "Texas: 'first dance songs' 70%" in d["text"] and "Wyoming" not in d["text"] and d["stores"] == 2
    assert "first dance songs: peaks in June (80), 4.0x the lowest month January (20)" in d["text"]
    assert prfactory.fact_ok("In Ohio, wedding entrance songs win with 80% of interest", prfactory.allowed_numbers(d))


def test_worker_main_is_last_so_all_jobs_register():
    """The worker runs as a script: any @job defined after the __main__ block is never registered in production."""
    src = open("app/worker.py", encoding="utf-8").read()
    assert src.rstrip().endswith('if __name__ == "__main__":\n    main()')


def test_news_radar(monkeypatch):
    from datetime import datetime, timedelta, timezone

    from fastapi.testclient import TestClient

    from app import ai, prradar, prsites
    from app.main import app
    from app.models import Job, Opportunity, PROutlet
    now = datetime.now(timezone.utc)
    rss = f"""<rss><channel><item><title>Wedding music trends for 2027</title><link>https://www.vogue.com/a/wedding-music</link>
    <pubDate>{(now - timedelta(hours=3)).strftime('%a, %d %b %Y %H:%M:%S GMT')}</pubDate><description>DJs say...</description></item>
    <item><title>Old wedding story</title><link>https://smallblog.net/x</link><pubDate>Mon, 01 Jan 2024 00:00:00 GMT</pubDate></item></channel></rss>"""
    items = prradar.parse_rss(rss, "Vogue")
    assert items[0]["source"] == "vogue.com" and prradar.matches(items[0], "wedding music") and not prradar.matches(items[0], "pest control")
    assert len(prradar.dedupe(items, "wedding music")) == 1, "stale item dropped"
    monkeypatch.setattr(prsites, "_ranks", {"vogue.com": 900, "bbc.co.uk": 80})
    assert prsites.rank("news.bbc.co.uk") == 80 and prsites.tier(900) == "Mega" and prsites.tier(None) == ""
    monkeypatch.setattr(prradar, "fetch_news", lambda c, t, country="US": [])
    monkeypatch.setattr(prradar, "outlet_items", lambda c, feeds: [{**i, "channel": "Vogue"} for i in items])
    monkeypatch.setattr(prradar, "trending", lambda c, geo="US": [])
    monkeypatch.setattr(prsites, "auto_watch", lambda s, c, limit=5: [])
    monkeypatch.setattr(ai, "complete_json", lambda prompt, fields, **k: {"items": [{"id": prompt.split("id=")[1].split(":")[0], "score": "85", "urgency": "today",
                                                                                   "angle": "DJ view", "quote": "Couples now...", "beats": ["Weddings"]}]})
    with SessionLocal() as s:
        p = Project(name="Hollywood DJ", domain="hollywooddj.com", settings={"pr": {"topics": ["wedding music"], "news_watch": True}})
        s.add(p)
        s.flush()
        made, tr = prradar.scan(s, p, ["wedding music"], use_gdelt=False)
        assert len(made) == 1 and made[0].data["tier"] == "Mega"
        prradar.triage(s, p, made, tr)
        assert made[0].score == 85 and made[0].data["quote"]
        ol = s.query(PROutlet).filter_by(domain="vogue.com").one()
        assert ol.rank == 900 and ol.data["hits"] == 1
        again, _ = prradar.scan(s, p, ["wedding music"], use_gdelt=False)
        assert again == [], "no duplicates on rescan"
        s.commit()
        pid, oid = p.id, made[0].id
    with TestClient(app) as c:
        c.post("/login", data={"email": "admin@test.com", "password": "pw"})
        c.cookies.set("crm_pid", str(pid))
        r = c.get("/crm/radar")
        assert r.status_code == 200 and "Wedding music trends" in r.text and "Couples now" in r.text
        assert "Mega" in c.get("/media/outlets?size=mega").text
        c.post(f"/crm/radar/{oid}/pitch")
        c.post("/crm/radar-settings", data={"project_id": pid, "topics": "wedding music\nfirst dance", "news_watch": "on", "scan": "1"})
        with SessionLocal() as s:
            assert s.query(Job).filter_by(type="pr_news_pitch").count() == 1 and s.query(Job).filter_by(type="pr_news_watch").count() == 1
            assert s.get(Project, pid).settings["pr"]["topics"] == ["wedding music", "first dance"]
            assert s.get(Opportunity, oid).status == "in_progress"


def test_coverage_and_relationships(monkeypatch):
    from fastapi.testclient import TestClient

    from app import ai, prcoverage
    from app.main import app
    from app.models import ContentItem, EarnedLink, Job, PRRelation, PRStory
    monkeypatch.setattr(ai, "complete_json", lambda *a, **k: {"subject": "Thank you!", "body": "Hi Ana, loved the piece..."})
    with SessionLocal() as s:
        p = Project(name="Hollywood DJ", domain="hollywooddj.com")
        s.add(p)
        s.flush()
        j, _ = prcrm.upsert_journalist(s, {"name": "Ana Reyes", "email": "ana@vogue.com", "outlet": "Vogue", "beats": "weddings"}, "import")
        prcrm.set_stage(s, p.id, j.id, "pitched")
        art = {"url": "https://www.vogue.com/article/wedding-djs", "linked": False, "author": "Ana Reyes", "outlet": "Vogue"}
        assert prcoverage.match_journalist(s, p, art).id == j.id
        prcoverage.record(s, p, j, art, "Best wedding DJs")
        rel = s.query(PRRelation).filter_by(project_id=p.id, journalist_id=j.id).one()
        assert rel.stage == "covered" and rel.warm
        types = [t["type"] for t in rel.data["tasks"]]
        assert {"thank_you", "share", "reclaim", "check_in"} <= set(types)
        assert s.query(EarnedLink).filter_by(kind="pr_coverage").one().status == "pending"
        st = PRStory(project_id=p.id, kind="data", title="Most-searched first dance songs", status="active", data={"beats": ["weddings"]})
        s.add(st)
        s.flush()
        assert prcoverage.offer_first_looks(s, st) == 1
        s.commit()
        pid, rid = p.id, rel.id
        tid = next(t["id"] for t in rel.data["tasks"] if t["type"] == "thank_you")
    with TestClient(app) as c:
        c.post("/login", data={"email": "admin@test.com", "password": "pw"})
        c.cookies.set("crm_pid", str(pid))
        r = c.get(f"/crm/relationships?open={rid}&t={tid}")
        assert r.status_code == 200 and "Ana Reyes" in r.text and "Say thanks" in r.text and "Offer a first look" in r.text
        c.post(f"/crm/relationships/{rid}/{tid}/draft")
        with SessionLocal() as s:
            assert prcoverage.task(s.get(PRRelation, rid), tid)["body"].startswith("Hi Ana")
        c.post(f"/crm/relationships/{rid}/{tid}/send", data={"subject": "Thank you!", "body": "Hi Ana, loved it."})
        with SessionLocal() as s:
            it = s.query(ContentItem).filter_by(content_type="pr_nurture").one()
            assert it.status == "approved" and it.data["pr"] and prcoverage.task(s.get(PRRelation, rid), tid)["done"]
            assert s.query(Job).filter_by(type="publish_content").count() == 1
        r = c.get("/crm/coverage")
        assert "Best wedding DJs" in r.text and "no link yet" in r.text
        c.post("/crm/coverage/scan")
        with SessionLocal() as s:
            assert s.query(Job).filter_by(type="pr_coverage_watch").count() == 1


def test_reports():
    from datetime import timedelta

    from fastapi.testclient import TestClient

    from app import prcoverage, prreports
    from app.main import app
    with SessionLocal() as s:
        p = Project(name="Pest Report", domain="pestreport.com")
        s.add(p)
        s.flush()
        j, _ = prcrm.upsert_journalist(s, {"name": "Bo Li", "email": "bo@homes.com", "outlet": "Homes"}, "import")
        prcrm.log(s, j.id, "email_out", "Pitch", p.id)
        prcrm.log(s, j.id, "reply", "Sounds good", p.id)
        prcoverage.record(s, p, j, {"url": "https://www.homes.com/mice-tips", "linked": True, "dofollow": True}, "Mice tips")
        s.commit()
        r = prreports.build(s, p.id, prcrm.now() - timedelta(days=30), prcrm.now() + timedelta(minutes=1))
        assert r["cur"]["coverage"] == 1 and r["cur"]["links"] == 1 and r["cur"]["reply_rate"] == 100 and r["delta"]["coverage"] == "new"
        assert r["funnel"][2][1] == 1 and sum(b["n"] for b in r["buckets"]) == 1
        pid = p.id
    with TestClient(app) as c:
        c.post("/login", data={"email": "admin@test.com", "password": "pw"})
        assert "Pick a website" in c.get("/crm/reports").text
        c.cookies.set("crm_pid", str(pid))
        for q in ("", "?days=365", "?start=2026-01-01&end=2026-12-31", "?start=bad"):
            r = c.get("/crm/reports" + q)
            assert r.status_code == 200 and "Pest Report" in r.text
        assert "Mice tips" in c.get("/crm/reports").text


def test_harvester(monkeypatch):
    from fastapi.testclient import TestClient

    from app import pr, prcampaigns, prharvest
    from app.main import app
    from app.models import Job, PRCampaign
    assert prharvest.learn_pattern("jane.doe@vogue.com", "Jane Doe") == "first.last"
    assert prharvest.apply_pattern("flast", "Bo Li", "vogue.com") == "bli@vogue.com"
    assert prharvest.mail_domain(None, "https://news.bbc.co.uk/x") == "bbc.co.uk"
    urls, em = prharvest.parse_paste("jane@vogue.com, https://www.vogue.com/a/1\nhttps://www.vogue.com/a/2\nnot a link")
    assert urls == ["https://www.vogue.com/a/1", "https://www.vogue.com/a/2"] and em["https://www.vogue.com/a/1"] == ["jane@vogue.com"]
    arts = {"https://www.vogue.com/a/1": {"url": "https://www.vogue.com/a/1", "name": "Jane Doe", "author_url": "", "outlet": "Vogue", "emails": ["jane.doe@vogue.com"],
                                          "title": "Wedding songs", "date": "2026-12-01", "social": {"twitter": "https://x.com/janedoe"}},
            "https://www.vogue.com/a/2": {"url": "https://www.vogue.com/a/2", "name": "Bo Li", "author_url": "", "outlet": "Vogue", "emails": [],
                                          "title": "Gowns", "date": "", "social": {}}}
    monkeypatch.setattr(prharvest, "fetch_many", lambda urls, threads=8: [arts[u] for u in urls if u in arts])
    monkeypatch.setattr(pr, "verify", lambda e: "ok")
    with SessionLocal() as s:
        r = prharvest.harvest_urls(s, [(u, "weddings") for u in urls])
        assert r["writers"] == 2 and r["added"] == 2
        jane = s.query(PRJournalist).filter_by(name="Jane Doe").one()
        assert jane.email == "jane.doe@vogue.com" and jane.email_status == "published" and "weddings" in jane.beats and jane.twitter
        bo = s.query(PRJournalist).filter_by(name="Bo Li").one()
        assert bo.email and prharvest.sendable(bo.email_status)
        assert prharvest.harvest_urls(s, [(urls[0], "")])["articles"] == 0, "seen URLs are skipped"
        # unverified guesses are never added to campaigns
        g, _ = prcrm.upsert_journalist(s, {"name": "Guess Who", "email": "g.who@x.com", "email_status": "unverified_guess"}, "t")
        p = Project(name="H", domain="h.com")
        s.add(p)
        s.flush()
        camp = PRCampaign(project_id=p.id, name="c", settings={})
        s.add(camp)
        s.flush()
        assert prcampaigns.add_members(s, camp, [g.id, jane.id]) == {"added": 1, "skipped": 1}
        s.commit()
    with TestClient(app) as c:
        c.post("/login", data={"email": "admin@test.com", "password": "pw"})
        assert "Journalist harvester" in c.get("/media/harvest").text
        c.post("/media/harvest", data={"text": "\n".join(f"https://site{i}.com/a" for i in range(450)), "beat": "music"})
        c.post("/media/harvest", data={"run": "1"})
        with SessionLocal() as s:
            jobs = s.query(Job).filter_by(type="pr_harvest").all()
            assert len(jobs) == 4 and sum(len(j.payload.get("urls", [])) for j in jobs) == 450


def test_harvester_learns(monkeypatch):
    from app import prharvest
    with SessionLocal() as s:
        o = prcrm.outlet_for(s, "elle.com")
        o.rank = 900
        for _ in range(2):
            prharvest.add_evidence(o, "flast", "verified")
        prharvest.add_evidence(o, "first.last", "published")
        assert o.data["email_pattern"] == "flast"
        for _ in range(3):
            prharvest.add_evidence(o, "first.last", "verified")
        assert o.data["email_pattern"] == "first.last" and o.data["pattern_history"][-1]["pattern"] == "flast", "format change learned"
        a, _ = prcrm.upsert_journalist(s, {"name": "Amy Ng", "email": "amy.ng@elle.com", "email_status": "pattern", "outlet_domain": "elle.com"}, "harvest")
        b, _ = prcrm.upsert_journalist(s, {"name": "Cy Dee", "email": "cy.dee@elle.com", "email_status": "pattern", "outlet_domain": "elle.com"}, "harvest")
        prharvest.on_bounce(s, a)
        assert o.data["pattern_trust"]
        prharvest.on_bounce(s, a)
        assert not o.data["pattern_trust"] and b.email_status == "unverified_guess", "two bounces: pattern paused"
        # writer moves outlet (same X profile)
        w, _ = prcrm.upsert_journalist(s, {"name": "Max Roe", "email": "max.roe@elle.com", "email_status": "verified", "outlet_domain": "elle.com",
                                           "twitter": "https://x.com/maxroe"}, "harvest")
        new = prcrm.outlet_for(s, "vogue.com")
        prharvest.moved(s, {"social": {"twitter": "https://x.com/maxroe"}}, new)
        assert w.outlet_id == new.id and w.email == "" and w.data["history"][-1]["outlet"] == "elle.com"
        # layout change detection
        for ok in [True] * 5 + [False] * 8:
            prharvest.note_parse(s, "elle.com", ok)
        assert o in prharvest.health(s)["layout"]



def test_byline_names():
    from app.prharvest import byline_names
    assert byline_names("Alexandra Alter and Ronda Kaysen") == ["Alexandra Alter", "Ronda Kaysen"]
    assert byline_names("Paul Tassi, Senior Contributor") == ["Paul Tassi"]
    assert byline_names("Staff Reporter") == [] and byline_names("Madonna") == []



def test_section_beat():
    from app.prharvest import section_beat
    assert section_beat("https://www.nytimes.com/2026/12/10/style/granta.html") == "fashion and style"
    assert section_beat("https://www.dailymail.com/sciencetech/article-16360841/x.html") == "science and tech"
    assert section_beat("https://www.vogue.com/article/wedding-djs") == ""
    assert section_beat("https://www.billboard.com/music/pop/x") == "music"
