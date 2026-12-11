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
