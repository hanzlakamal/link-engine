"""PR CRM screens: /media (journalists), /media/outlets, /media/j/{id}, import, export, bulk, lists."""
from __future__ import annotations

import csv
import io
from urllib.parse import urlencode

from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import prcrm
from app.models import PR_STAGES, PRActivity, PRCampaign, PRJournalist, PRList, PROutlet, PRRelation, Project

FILTERS = ("q", "beat", "tag", "country", "dr_min", "dr_max", "email", "list_id", "dnc", "sort", "stage", "project")


def register(app, *, templates, get_db, me, paginate):
    def filters(request: Request) -> dict:
        f = {k: request.query_params.get(k, "") for k in FILTERS if request.query_params.get(k)}
        if "project" not in f and request.cookies.get("crm_pid", "").isdigit():
            f["project"] = request.cookies["crm_pid"]
        return f

    from app.worker import enqueue as _enq
    register_shell(app, templates=templates, get_db=get_db, enqueue_fn=_enq)
    register_radar(app, templates=templates, get_db=get_db, enqueue_fn=_enq)
    register_relations(app, templates=templates, get_db=get_db, enqueue_fn=_enq)
    register_reports(app, templates=templates, get_db=get_db)
    register_harvest(app, templates=templates, get_db=get_db, enqueue_fn=_enq)

    def pid_of(f: dict) -> int | None:
        return int(f["project"]) if str(f.get("project") or "").isdigit() else None

    @app.get("/media", response_class=HTMLResponse)
    def media(request: Request, page: int = 1, db: Session = Depends(get_db)):
        f = filters(request)
        pid = pid_of(f)
        rows, pg = paginate(prcrm.query(db, f, pid), page, db)
        rel = {}
        if pid and rows:
            rel = {r.journalist_id: r for r in db.scalars(select(PRRelation).where(PRRelation.project_id == pid,
                                                                                    PRRelation.journalist_id.in_([j.id for j in rows])))}
        lists = db.scalars(select(PRList).order_by(PRList.name)).all()
        qs = urlencode({k: v for k, v in f.items()})
        return templates.TemplateResponse(request, "media.html", {
            "shell": shell(db, request), "view": "people", "rows": rows, "pg": pg, "f": f, "qs": qs, "extra": "&" + qs if qs else "", "rel": rel, "pid": pid,
            "lists": lists, "counts": prcrm.list_counts(db, lists, pid), "stages": PR_STAGES,
            "campaigns": db.scalars(select(PRCampaign).where(PRCampaign.status != "done")).all(),
            "projects": db.scalars(select(Project).order_by(Project.name)).all(),
            "total_all": db.scalar(select(func.count(PRJournalist.id))) or 0,
            "n_outlets": db.scalar(select(func.count(PROutlet.id))) or 0})

    @app.get("/media/outlets", response_class=HTMLResponse)
    def outlets(request: Request, page: int = 1, q: str = "", size: str = "", db: Session = Depends(get_db)):
        n = (select(PRJournalist.outlet_id, func.count(PRJournalist.id).label("n")).group_by(PRJournalist.outlet_id).subquery())
        stmt = select(PROutlet).outerjoin(n, n.c.outlet_id == PROutlet.id).order_by(PROutlet.rank.asc().nulls_last(), PROutlet.dr.desc().nulls_last(), n.c.n.desc().nulls_last())
        lim = {"mega": 1_000, "major": 10_000, "large": 50_000, "ranked": 300_000}.get(size)
        if lim:
            stmt = stmt.where(PROutlet.rank.is_not(None), PROutlet.rank <= lim)
        if q:
            stmt = stmt.where(PROutlet.domain.like(f"%{q.lower()}%") | func.lower(PROutlet.name).like(f"%{q.lower()}%"))
        rows, pg = paginate(stmt, page, db)
        people = dict(db.execute(select(PRJournalist.outlet_id, func.count()).where(PRJournalist.outlet_id.in_([o.id for o in rows])).group_by(PRJournalist.outlet_id)).all()) if rows else {}
        return templates.TemplateResponse(request, "media.html", {"shell": shell(db, request), "view": "outlets", "rows": rows, "pg": pg, "people": people,
                                                                  "f": {"q": q, "size": size}, "extra": (f"&q={q}" if q else "") + (f"&size={size}" if size else ""),
                                                                  "tier": __import__("app.prsites", fromlist=["tier"]).tier})

    @app.post("/media/outlets/{oid}")
    async def outlet_save(oid: int, request: Request, db: Session = Depends(get_db)):
        o = db.get(PROutlet, oid) or (_ for _ in ()).throw(HTTPException(404))
        fm = await request.form()
        o.name = str(fm.get("name") or o.name)[:200]
        o.kind, o.country = str(fm.get("kind") or "")[:30], str(fm.get("country") or "").upper()[:8]
        o.dr = float(fm["dr"]) if str(fm.get("dr") or "").replace(".", "", 1).isdigit() else o.dr
        o.beats = [b.lower() for b in prcrm.split_list(fm.get("beats"))][:20]
        db.commit()
        return RedirectResponse(str(fm.get("back") or "/media/outlets"), status_code=303)

    @app.get("/media/j/{jid}", response_class=HTMLResponse)
    def person(jid: int, request: Request, db: Session = Depends(get_db)):
        j = db.get(PRJournalist, jid) or (_ for _ in ()).throw(HTTPException(404))
        rels = db.execute(select(PRRelation, Project).join(Project, Project.id == PRRelation.project_id).where(PRRelation.journalist_id == jid)).all()
        acts = db.scalars(select(PRActivity).where(PRActivity.journalist_id == jid).order_by(PRActivity.created_at.desc()).limit(200)).all()
        names = {p.id: p.name for p in db.scalars(select(Project))}
        mlists = db.scalars(select(PRList).where(PRList.kind == "static")).all()
        tpl = "_person.html" if request.query_params.get("partial") else "media.html"
        return templates.TemplateResponse(request, tpl, {"shell": shell(db, request), "partial": bool(request.query_params.get("partial")), "view": "person", "j": j, "rels": rels, "acts": acts, "names": names,
                                                                  "stages": PR_STAGES, "lists": mlists,
                                                                  "projects": db.scalars(select(Project).order_by(Project.name)).all()})

    @app.post("/media/j/{jid}")
    async def person_save(jid: int, request: Request, db: Session = Depends(get_db)):
        j = db.get(PRJournalist, jid) or (_ for _ in ()).throw(HTTPException(404))
        fm, u = await request.form(), me(request)
        act = str(fm.get("act") or "")
        pid = int(fm["project_id"]) if str(fm.get("project_id") or "").isdigit() else None
        if act == "edit":
            for k in ("name", "role", "twitter", "linkedin", "website"):
                setattr(j, k, str(fm.get(k) or "").strip()[:300])
            j.country = str(fm.get("country") or "").strip().upper()[:8]
            j.beats = [b.lower() for b in prcrm.split_list(fm.get("beats"))][:20]
            j.tags = prcrm.split_list(fm.get("tags"))[:20]
            if dom := prcrm.norm_domain(str(fm.get("outlet_domain") or "")):
                j.outlet_id = prcrm.outlet_for(db, dom, str(fm.get("outlet") or "")).id
        elif act == "email":
            e = str(fm.get("email") or "").strip().lower()
            if prcrm.EMAIL_RE.match(e):
                ems = [x for x in (j.emails or []) if x["email"] != e]
                ems.insert(0, {"email": e, "status": "unknown", "source": "manual"})
                j.emails, j.email, j.email_status = ems, e, next((x["status"] for x in j.emails if x["email"] == e), "unknown")
        elif act == "primary":
            e = str(fm.get("email") or "")
            x = next((x for x in j.emails or [] if x["email"] == e), None)
            if x:
                j.email, j.email_status = x["email"], x["status"]
        elif act == "note":
            prcrm.log(db, j.id, "note", str(fm.get("text") or "")[:2000], pid, user_id=u.id)
        elif act == "coverage":
            from app import prcoverage
            if pid and str(fm.get("url") or "").startswith("http"):
                prcoverage.record(db, db.get(Project, pid), j, {"url": str(fm["url"]), "linked": None}, str(fm.get("text") or ""), "manual", u.id)
            else:
                prcrm.log(db, j.id, "coverage", str(fm.get("text") or "Coverage"), pid, url=str(fm.get("url") or ""), user_id=u.id)
                if pid:
                    prcrm.set_stage(db, pid, j.id, "covered", u.id)
        elif act == "stage" and pid:
            prcrm.set_stage(db, pid, j.id, str(fm.get("stage")), u.id)
        elif act == "add_project" and pid:
            prcrm.relation(db, pid, j.id)
        elif act == "list":
            prcrm.add_to_list(db, int(fm.get("list_id") or 0), [j.id])
        elif act in ("dnc", "undnc"):
            prcrm.bulk(db, [j.id], act, user_id=u.id)
        else:
            raise HTTPException(400)
        db.commit()
        ref = request.headers.get("referer", "")
        from urllib.parse import urlparse
        back = urlparse(ref).path + ("?" + urlparse(ref).query if urlparse(ref).query else "") if ref else ""
        return RedirectResponse(back if back.startswith(("/media", "/crm")) else f"/media/j/{jid}", status_code=303)

    @app.post("/media/bulk")
    async def media_bulk(request: Request, db: Session = Depends(get_db)):
        fm, u = await request.form(), me(request)
        back = str(fm.get("back") or "/media")
        f = dict(item.split("=", 1) for item in str(fm.get("filters") or "").split("&") if "=" in item)
        from urllib.parse import unquote_plus
        f = {k: unquote_plus(v) for k, v in f.items()}
        pid = pid_of(f) or (int(fm["project_id"]) if str(fm.get("project_id") or "").isdigit() else None)
        ids = prcrm.ids_for(db, f, pid_of(f)) if fm.get("all") == "1" else [int(i) for i in fm.getlist("id")]
        action = str(fm.get("action") or "")
        if action == "delete" and u.role != "admin":
            raise HTTPException(403, "admins only")
        if action == "new_list":
            lst = PRList(name=str(fm.get("value") or "New list")[:200], kind="static", filters={})
            db.add(lst)
            db.flush()
            action, fm_value = "add_to_list", str(lst.id)
        else:
            fm_value = str(fm.get("value") or "")
        res = prcrm.bulk(db, ids, action, fm_value, pid, u.id)
        db.commit()
        sep = "&" if "?" in back else "?"
        return RedirectResponse(f"{back}{sep}msg={res['done']} updated" + (f", {res['kept']} kept (already emailed)" if res.get("kept") else "") + (f", {res['skipped']} skipped (no email / do not contact)" if res.get("skipped") else ""), status_code=303)

    @app.post("/media/lists")
    async def list_save(request: Request, db: Session = Depends(get_db)):
        fm = await request.form()
        if fm.get("delete"):
            lst = db.get(PRList, int(fm["delete"]))
            if lst:
                db.delete(lst)
            db.commit()
            return RedirectResponse("/media", status_code=303)
        from urllib.parse import parse_qsl
        f = {k: v for k, v in parse_qsl(str(fm.get("filters") or "")) if k in FILTERS and k not in ("sort", "list_id", "project")}
        lst = PRList(name=str(fm.get("name") or "Smart list")[:200], kind="smart" if fm.get("kind") == "smart" else "static", filters=f)
        db.add(lst)
        db.commit()
        return RedirectResponse(f"/media?list_id={lst.id}", status_code=303)

    @app.get("/media/import", response_class=HTMLResponse)
    def import_page(request: Request, db: Session = Depends(get_db)):
        return templates.TemplateResponse(request, "media.html", {"shell": shell(db, request), "view": "import", "fields": prcrm.FIELDS, "res": None,
                                                                  "projects": db.scalars(select(Project).order_by(Project.name)).all(),
                                                                  "lists": db.scalars(select(PRList).where(PRList.kind == "static")).all()})

    @app.post("/media/import", response_class=HTMLResponse)
    async def import_run(request: Request, db: Session = Depends(get_db)):
        fm, u = await request.form(), me(request)
        up = fm.get("file")
        text = (await up.read()).decode("utf-8", "replace") if getattr(up, "filename", "") else str(fm.get("text") or "")
        heads = next(csv.reader(io.StringIO(text.lstrip("﻿"))), [])
        mapping = {h: str(fm.get(f"map_{i}")) for i, h in enumerate(heads) if fm.get(f"map_{i}")} or None
        ctx = {"shell": shell(db, request), "view": "import", "fields": prcrm.FIELDS, "projects": db.scalars(select(Project).order_by(Project.name)).all(),
               "lists": db.scalars(select(PRList).where(PRList.kind == "static")).all(), "text": text}
        if fm.get("step") != "run":  # preview: show the guessed column mapping first
            ctx.update(res=None, heads=heads, guess=prcrm.guess_mapping(heads), sample=list(csv.reader(io.StringIO(text.lstrip("﻿"))))[1:4])
            return templates.TemplateResponse(request, "media.html", ctx)
        pid = int(fm["project_id"]) if str(fm.get("project_id") or "").isdigit() else None
        lid = int(fm["list_id"]) if str(fm.get("list_id") or "").isdigit() else None
        res = prcrm.import_csv(db, text, mapping, pid, lid, prcrm.split_list(fm.get("tags")), u.id)
        db.commit()
        ctx.update(res=res)
        return templates.TemplateResponse(request, "media.html", ctx)

    @app.get("/media/export.csv")
    def export(request: Request, db: Session = Depends(get_db)):
        f = filters(request)
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["name", "email", "email_status", "outlet", "outlet_domain", "outlet_dr", "role", "beats", "country", "twitter", "linkedin", "tags", "last_contacted"])
        for j in db.scalars(prcrm.query(db, f, pid_of(f)).limit(50000)):
            o = j.outlet
            w.writerow([j.name, j.email, j.email_status, o.name if o else "", o.domain if o else "", o.dr if o else "", j.role,
                        "; ".join(j.beats or []), j.country, j.twitter, j.linkedin, "; ".join(j.tags or []), j.last_contacted or ""])
        return Response(out.getvalue(), media_type="text/csv", headers={"Content-Disposition": "attachment; filename=journalists.csv"})


# ---------------- app shell, dashboard, requests ----------------
def prinbox_count(db, pid):
    from app import prinbox
    return prinbox.open_count(db, pid)


def _nurture_due(db: Session, pid: int | None) -> int:
    from app import prcoverage
    return sum(len(x["due"]) for x in prcoverage.warm(db, pid))


def shell(db: Session, request: Request) -> dict:
    from app.models import Opportunity
    c = request.cookies.get("crm_pid", "")
    pid = int(c) if c.isdigit() else None
    from datetime import timedelta
    rq = select(func.count(Opportunity.id)).where(Opportunity.kind == "pr_request", Opportunity.status.in_(("new", "approved")))
    rd = select(func.count(Opportunity.id)).where(Opportunity.kind == "pr_news", Opportunity.status == "new", Opportunity.score >= 70,
                                                  Opportunity.created_at >= prcrm.now() - timedelta(hours=72))
    if pid:
        rq, rd = rq.where(Opportunity.project_id == pid), rd.where(Opportunity.project_id == pid)
    return {"projects": db.scalars(select(Project).order_by(Project.name)).all(), "pid": pid,
            "counts": {"people": db.scalar(select(func.count(PRJournalist.id)).where(PRJournalist.do_not_contact.is_(False))) or 0,
                       "outlets": db.scalar(select(func.count(PROutlet.id))) or 0, "requests": db.scalar(rq) or 0, "radar": db.scalar(rd) or 0, "nurture": _nurture_due(db, pid),
                       "inbox": prinbox_count(db, pid)}}


def dashboard_data(db: Session, pid: int | None) -> dict:
    from datetime import timedelta

    from app.models import ContentItem, Opportunity
    since = prcrm.now() - timedelta(days=56)
    aq = select(PRActivity.kind, PRActivity.created_at).where(PRActivity.created_at >= since, PRActivity.kind.in_(("email_out", "reply", "coverage")))
    if pid:
        aq = aq.where(PRActivity.project_id == pid)
    acts = db.execute(aq).all()
    weeks = [{"label": (since + timedelta(days=7 * i)).strftime("%d %b"), "email_out": 0, "reply": 0, "coverage": 0} for i in range(8)]
    last30 = {"email_out": 0, "reply": 0, "coverage": 0}
    for kind, at in acts:
        at = at if at.tzinfo else at.replace(tzinfo=since.tzinfo)
        weeks[min(7, max(0, (at - since).days // 7))][kind] += 1
        if at >= prcrm.now() - timedelta(days=30):
            last30[kind] += 1
    rq = select(PRRelation.stage, func.count()).group_by(PRRelation.stage)
    if pid:
        rq = rq.where(PRRelation.project_id == pid)
    stages = dict(db.execute(rq).all())
    rel = select(PRRelation, PRJournalist).join(PRJournalist, PRJournalist.id == PRRelation.journalist_id).where(PRRelation.stage == "replied")
    if pid:
        rel = rel.where(PRRelation.project_id == pid)
    reqs = select(Opportunity).where(Opportunity.kind == "pr_request", Opportunity.status.in_(("new", "approved"))).order_by(Opportunity.created_at.desc()).limit(6)
    cov = select(PRActivity, PRJournalist).join(PRJournalist, PRJournalist.id == PRActivity.journalist_id).where(PRActivity.kind == "coverage").order_by(PRActivity.created_at.desc()).limit(6)
    pq = select(func.count(ContentItem.id)).where(ContentItem.content_type == "pitch", ContentItem.status == "pending_approval")
    if pid:
        reqs, cov, pq = reqs.where(Opportunity.project_id == pid), cov.where(PRActivity.project_id == pid), pq.where(ContentItem.project_id == pid)
    sent = last30["email_out"]
    return {"k": {"sent": sent, "replies": last30["reply"], "rate": round(100 * last30["reply"] / sent) if sent else 0, "coverage": last30["coverage"],
                  "pipeline": sum(stages.values())},
            "weeks": weeks, "wmax": max([max(w["email_out"], w["reply"], w["coverage"]) for w in weeks] + [1]),
            "stages_n": stages, "smax": max(list(stages.values()) + [1]), "to_answer": db.execute(rel.limit(8)).all(),
            "reqs": db.scalars(reqs).all(), "coverage": db.execute(cov).all(), "pitches_waiting": db.scalar(pq) or 0}


def register_shell(app, *, templates, get_db, enqueue_fn=None):
    @app.get("/crm/project")
    def crm_project(pid: str = "", back: str = "/crm"):
        r = RedirectResponse(back if back.startswith(("/crm", "/media")) else "/crm", status_code=303)
        if pid.isdigit():
            r.set_cookie("crm_pid", pid, max_age=365 * 86400, samesite="lax")
        else:
            r.delete_cookie("crm_pid")
        return r

    @app.get("/crm", response_class=HTMLResponse)
    def crm_dashboard(request: Request, db: Session = Depends(get_db)):
        sh = shell(db, request)
        return templates.TemplateResponse(request, "crm_dashboard.html", {"shell": sh, "stages": PR_STAGES, **dashboard_data(db, sh["pid"])})

    @app.get("/crm/requests", response_class=HTMLResponse)
    def crm_requests(request: Request, status: str = "open", open: int = 0, db: Session = Depends(get_db)):
        from app import prrequests
        from app.models import Opportunity
        sh = shell(db, request)
        rows = prrequests.open_requests(db, sh["pid"], status)
        cur = db.get(Opportunity, open) if open else None
        p = db.get(Project, cur.project_id if cur else (sh["pid"] or 0))
        return templates.TemplateResponse(request, "crm_requests.html", {
            "shell": sh, "rows": rows, "status": status, "cur": cur, "names": {x.id: x.name for x in sh["projects"]},
            "deadline": lambda o: prrequests.parse_deadline((o.data or {}).get("deadline", "")), "now": prcrm.now(),
            "reply_to": prrequests.reply_to, "qp": p, "quote_bank": ((p.settings or {}).get("pr", {}) if p else {}).get("quote_bank", "")})

    @app.post("/crm/requests/{oid}/{action}")
    async def crm_request_do(oid: int, action: str, request: Request, db: Session = Depends(get_db)):
        from app import prrequests
        from app.models import Opportunity
        o = db.get(Opportunity, oid)
        if not o or o.kind != "pr_request":
            raise HTTPException(404)
        fm, u = await request.form(), request.state.user
        back, msg = f"/crm/requests?open={oid}", ""
        if action == "draft":
            try:
                prrequests.draft_answer(db, o)
                msg = "Answer drafted"
            except Exception as e:  # noqa: BLE001
                msg = f"AI draft failed: {str(e)[:120]}"
        elif action == "save":
            o.data = {**(o.data or {}), "answer": str(fm.get("answer") or ""), "answer_subject": str(fm.get("subject") or "")}
            msg = "Saved"
        elif action == "send":
            try:
                it = prrequests.send_answer(db, o, str(fm.get("subject") or ""), str(fm.get("answer") or ""), u.id)
            except ValueError as e:
                return RedirectResponse(f"{back}&msg={e}", status_code=303)
            enqueue_fn(db, "publish_content", o.project_id, content_id=it.id, user_id=u.id)
            back, msg = "/crm/requests", "Answer queued: it goes out from the PR mailbox in the next sending window"
        elif action == "submitted":  # answered on a web-form platform by hand
            o.status, msg, back = "done", "Marked as answered", "/crm/requests"
        elif action == "skip":
            o.status, msg, back = "rejected", "Skipped", "/crm/requests"
        else:
            raise HTTPException(400)
        db.commit()
        return RedirectResponse(f"{back}{'&' if '?' in back else '?'}msg={msg}", status_code=303)

    @app.post("/crm/requests-quotes")
    async def crm_quotes(request: Request, db: Session = Depends(get_db)):
        import json as _json
        fm = await request.form()
        p = db.get(Project, int(fm.get("project_id") or 0)) or (_ for _ in ()).throw(HTTPException(404))
        st = _json.loads(_json.dumps(p.settings or {}))
        st["pr"] = {**st.get("pr", {}), "quote_bank": str(fm.get("quote_bank") or "")[:8000], "expertise": str(fm.get("expertise") or st.get("pr", {}).get("expertise", ""))[:2000],
                    "spokesperson": str(fm.get("spokesperson") or st.get("pr", {}).get("spokesperson", ""))[:120]}
        p.settings = st
        db.commit()
        return RedirectResponse("/crm/requests?msg=Quote bank saved", status_code=303)


# ---------------- campaigns ----------------
def register_campaigns(app, *, templates, get_db, me, enqueue):
    from app import prcampaigns
    from app.models import ContentItem, PRCampaign, PRCampaignMember, PRStory

    def camp_or_404(db, cid):
        c = db.get(PRCampaign, cid)
        if not c:
            raise HTTPException(404)
        return c

    @app.get("/crm/campaigns", response_class=HTMLResponse)
    def campaigns(request: Request, db: Session = Depends(get_db)):
        sh = shell(db, request)
        q = select(PRCampaign).order_by(PRCampaign.status == "done", PRCampaign.id.desc())
        if sh["pid"]:
            q = q.where(PRCampaign.project_id == sh["pid"])
        rows = db.scalars(q).all()
        return templates.TemplateResponse(request, "crm_campaigns.html", {"shell": sh, "view": "list", "rows": rows, "stages": PR_STAGES,
                                                                          "st": prcampaigns.stats(db, [c.id for c in rows]),
                                                                          "names": {p.id: p.name for p in sh["projects"]}})

    @app.get("/crm/campaigns/new", response_class=HTMLResponse)
    def campaign_new(request: Request, db: Session = Depends(get_db)):
        sh = shell(db, request)
        stories = db.scalars(select(PRStory).where(PRStory.status == "active").order_by(PRStory.id.desc())).all()
        lists = db.scalars(select(PRList).order_by(PRList.name)).all()
        return templates.TemplateResponse(request, "crm_campaigns.html", {"shell": sh, "view": "new", "stories": stories, "lists": lists,
                                                                          "counts": prcrm.list_counts(db, lists, None)})

    @app.post("/crm/campaigns/new")
    async def campaign_create(request: Request, db: Session = Depends(get_db)):
        fm, u = await request.form(), me(request)
        pid = int(fm.get("project_id") or 0)
        if not db.get(Project, pid):
            raise HTTPException(400, "pick a project")
        story_id = int(fm["story_id"]) if str(fm.get("story_id") or "").isdigit() else None
        if not story_id and str(fm.get("story_title") or "").strip():
            st = PRStory(project_id=pid, kind=str(fm.get("story_kind") or "announcement"), title=str(fm["story_title"])[:300],
                         angle=str(fm.get("story_angle") or ""), facts=str(fm.get("story_facts") or ""), asset_url=str(fm.get("story_asset") or ""))
            db.add(st)
            db.flush()
            story_id = st.id
        camp = prcampaigns.create(db, pid, str(fm.get("name") or ""), story_id, {
            "followups": max(0, min(3, int(fm.get("followups") or 2))), "followup_days": max(2, min(14, int(fm.get("followup_days") or 4))),
            "auto_approve": bool(fm.get("auto_approve")), "goal": str(fm.get("goal") or "")[:500]}, u.id)
        src = str(fm.get("source") or "")
        ids = []
        if src.startswith("list:"):
            ids = prcrm.ids_for(db, {"list_id": src[5:]})
        elif src == "filter":
            ids = prcrm.ids_for(db, {k: str(fm.get("f_" + k) or "") for k in ("beat", "country", "dr_min", "tag") if fm.get("f_" + k)})
        res = prcampaigns.add_members(db, camp, ids[:2000])
        topics = [t.strip() for t in str(fm.get("find_topics") or "").splitlines() if t.strip()][:10]
        if topics:
            enqueue(db, "pr_find_journalists", pid, topics=topics)
        if res["added"] and fm.get("score"):
            enqueue(db, "pr_score", pid, campaign_id=camp.id)
        db.commit()
        msg = f"Campaign created with {res['added']} journalists" + (f" ({res['skipped']} skipped: no email or do not contact)" if res["skipped"] else "")
        return RedirectResponse(f"/crm/campaigns/{camp.id}?msg={msg}", status_code=303)

    @app.get("/crm/campaigns/{cid}", response_class=HTMLResponse)
    def campaign_view(cid: int, request: Request, tab: str = "board", db: Session = Depends(get_db)):
        camp = camp_or_404(db, cid)
        members = db.scalars(select(PRCampaignMember).where(PRCampaignMember.campaign_id == cid)
                             .order_by(PRCampaignMember.score.desc().nulls_last(), PRCampaignMember.id)).all()
        items = {i.id: i for i in db.scalars(select(ContentItem).where(ContentItem.id.in_([m.content_id for m in members if m.content_id])))} if members else {}
        lists = db.scalars(select(PRList).order_by(PRList.name)).all()
        from app.models import Job
        busy = db.scalars(select(Job).where(Job.project_id == camp.project_id, Job.type.in_(("pr_pitch", "pr_score", "pr_find_journalists")),
                                            Job.status.in_(("queued", "running")))).all()
        return templates.TemplateResponse(request, "crm_campaigns.html", {
            "shell": shell(db, request), "view": "camp", "tab": tab, "c": camp, "members": members, "items": items, "stages": PR_STAGES,
            "story": db.get(PRStory, camp.story_id) if camp.story_id else None, "st": prcampaigns.stats(db, [cid])[cid],
            "drafts": prcampaigns.drafts(db, camp), "n_to_draft": len(prcampaigns.to_draft(db, camp)), "lists": lists,
            "contacts": {m.contact_id: m.journalist.name + " <" + (m.journalist.email or "") + ">" for m in members}, "busy": busy, "project": db.get(Project, camp.project_id)})

    @app.post("/crm/campaigns/{cid}/do/{action}")
    async def campaign_do(cid: int, action: str, request: Request, db: Session = Depends(get_db)):
        camp, fm, u = camp_or_404(db, cid), await request.form(), me(request)
        tab, msg = str(fm.get("tab") or "board"), ""
        if action == "stage":  # drag & drop on the board
            m = db.get(PRCampaignMember, int(fm.get("member_id") or 0))
            if not m or m.campaign_id != cid:
                raise HTTPException(404)
            prcampaigns.set_stage(db, m, str(fm.get("stage")), u.id)
            db.commit()
            return {"ok": True}
        if action == "draft":
            if not camp.story_id:
                raise HTTPException(400, "This campaign has no story; add one first")
            todo = prcampaigns.to_draft(db, camp)[: int(fm.get("limit") or 25)]
            for m in todo:
                enqueue(db, "pr_pitch", camp.project_id, contact_id=m.contact_id, story_id=camp.story_id, campaign_id=cid)
            msg = f"Drafting {len(todo)} personalised pitches. They appear under Drafts in a minute or two."
        elif action == "score":
            enqueue(db, "pr_score", camp.project_id, campaign_id=cid, all=bool(fm.get("all")))
            msg = "Scoring fit with AI. Refresh in a minute."
        elif action == "add":
            src = str(fm.get("source") or "")
            ids = prcrm.ids_for(db, {"list_id": src[5:]}) if src.startswith("list:") else [int(i) for i in fm.getlist("id")]
            r = prcampaigns.add_members(db, camp, ids)
            msg = f"{r['added']} added" + (f", {r['skipped']} skipped (no email / do not contact)" if r["skipped"] else "")
        elif action in ("approve", "reject", "save", "approve_all"):
            todo = prcampaigns.drafts(db, camp) if action == "approve_all" else [db.get(ContentItem, int(fm.get("content_id") or 0))]
            for it in todo:
                if not it or (it.data or {}).get("campaign_id") != cid:
                    raise HTTPException(404)
                if action != "approve_all":
                    it.title, it.body = str(fm.get("title") or it.title)[:300], str(fm.get("body") or it.body)
                if action in ("approve", "approve_all"):
                    it.status, it.approved_by = "approved", u.id
                    enqueue(db, "publish_content", camp.project_id, content_id=it.id, user_id=u.id)
                elif action == "reject":
                    it.status = "rejected"
            msg = {"approve": "Approved: it sends in the next sending window", "approve_all": f"{len(todo)} approved: they send in the next sending window",
                   "reject": "Rejected", "save": "Saved"}[action]
        elif action == "remove":
            ids = [int(i) for i in fm.getlist("member_id")]
            for m in db.scalars(select(PRCampaignMember).where(PRCampaignMember.campaign_id == cid, PRCampaignMember.id.in_(ids))):
                if not m.sent_at:
                    db.delete(m)
            msg = "Removed (anyone already pitched stays)"
        elif action == "status":
            camp.status = str(fm.get("status") or "active") if fm.get("status") in ("active", "paused", "done") else camp.status
        elif action == "settings":
            camp.name = str(fm.get("name") or camp.name)[:200]
            camp.settings = {**(camp.settings or {}), "followups": max(0, min(3, int(fm.get("followups") or 0))),
                             "followup_days": max(2, min(14, int(fm.get("followup_days") or 4))), "auto_approve": bool(fm.get("auto_approve"))}
            msg = "Saved"
        else:
            raise HTTPException(400)
        db.commit()
        return RedirectResponse(f"/crm/campaigns/{cid}?tab={tab}" + (f"&msg={msg}" if msg else ""), status_code=303)


# ---------------- unified inbox ----------------
def register_inbox(app, *, templates, get_db, me, enqueue):
    from app import prcampaigns, prinbox
    from app.models import PRCampaignMember

    def act_or_404(db, aid):
        a = db.get(PRActivity, aid)
        if not a or a.kind != "reply":
            raise HTTPException(404)
        return a

    @app.get("/crm/inbox", response_class=HTMLResponse)
    def inbox(request: Request, status: str = "open", open: int = 0, db: Session = Depends(get_db)):
        sh = shell(db, request)
        rows = prinbox.threads(db, sh["pid"], status)
        js = {j.id: j for j in db.scalars(select(PRJournalist).where(PRJournalist.id.in_({a.journalist_id for a in rows})))} if rows else {}
        cur = db.get(PRActivity, open) if open else (rows[0] if rows else None)
        ctx = prinbox.context(db, cur) if cur and cur.kind == "reply" else None
        sug = request.query_params.get("sug")
        return templates.TemplateResponse(request, "crm_inbox.html", {
            "shell": sh, "rows": rows, "js": js, "cur": cur, "ctx": ctx, "status": status, "stages": PR_STAGES,
            "names": {p.id: p.name for p in sh["projects"]}, "sug": None if not sug else {"subject": request.query_params.get("sub", ""), "body": sug,
                                                                                            "next_stage": request.query_params.get("ns", "")}})

    @app.post("/crm/inbox/{aid}/{action}")
    async def inbox_do(aid: int, action: str, request: Request, db: Session = Depends(get_db)):
        from urllib.parse import urlencode
        a, fm, u = act_or_404(db, aid), await request.form(), me(request)
        status = str(fm.get("status") or "open")
        base = f"/crm/inbox?status={status}&open={aid}"
        if action == "suggest":
            try:
                out = prinbox.suggest(db, a)
            except Exception as e:  # noqa: BLE001  AI down / key invalid: say so plainly
                return RedirectResponse(f"{base}&msg=AI suggestion failed: {str(e)[:120]}", status_code=303)
            return RedirectResponse(f"{base}&" + urlencode({"sug": out["body"], "sub": out["subject"], "ns": out["next_stage"]}), status_code=303)
        if action == "send":
            body = str(fm.get("body") or "").strip()
            if not body:
                return RedirectResponse(f"{base}&msg=Write a reply first", status_code=303)
            it = prinbox.send(db, a, str(fm.get("subject") or ""), body, u.id)
            enqueue(db, "publish_content", it.project_id, content_id=it.id, user_id=u.id)
            msg = "Reply queued: it goes out from the same mailbox, in the same thread"
        elif action == "stage":
            stage = str(fm.get("stage") or "")
            cid = (a.data or {}).get("campaign_id")
            m = db.scalar(select(PRCampaignMember).where(PRCampaignMember.campaign_id == cid, PRCampaignMember.journalist_id == a.journalist_id)) if cid else None
            if m:
                prcampaigns.set_stage(db, m, stage, u.id)
            elif a.project_id:
                prcrm.set_stage(db, a.project_id, a.journalist_id, stage, u.id)
            msg = f"Moved to {stage.replace('_', ' ')}"
        elif action in ("done", "undone"):
            prinbox.set_handled(a, action == "done")
            msg = "Marked done" if action == "done" else "Back in inbox"
        else:
            raise HTTPException(400)
        db.commit()
        nxt = "" if action in ("send", "done") else f"&open={aid}"
        return RedirectResponse(f"/crm/inbox?status={status}{nxt}&msg={msg}", status_code=303)


# ---------------- data-story factory ----------------
def register_stories(app, *, templates, get_db, me, enqueue):
    from app import prcampaigns, prfactory
    from app.models import Job, PRStory

    @app.get("/crm/stories", response_class=HTMLResponse)
    def stories(request: Request, db: Session = Depends(get_db)):
        sh = shell(db, request)
        q = select(PRStory).where(PRStory.status.in_(("idea", "active"))).order_by(PRStory.id.desc()).limit(200)
        if sh["pid"]:
            q = q.where(PRStory.project_id == sh["pid"])
        try:
            apps, apps_err = prfactory.apps(), ""
        except Exception as e:  # noqa: BLE001  App Promoter unreachable: page still works
            apps, apps_err = [], str(e)[:160]
        busy = db.scalars(select(Job).where(Job.type.in_(("pr_factory_angles", "pr_factory_build")), Job.status.in_(("queued", "running")))).all()
        return templates.TemplateResponse(request, "crm_stories.html", {"shell": sh, "view": "list", "rows": db.scalars(q).all(), "apps": apps,
                                                                        "apps_err": apps_err, "busy": busy, "names": {p.id: p.name for p in sh["projects"]}})

    @app.get("/crm/stories/{sid}", response_class=HTMLResponse)
    def story(sid: int, request: Request, db: Session = Depends(get_db)):
        st = db.get(PRStory, sid) or (_ for _ in ()).throw(HTTPException(404))
        busy = db.scalars(select(Job).where(Job.type == "pr_factory_build", Job.status.in_(("queued", "running")))).all()
        n_match = 0
        if (st.data or {}).get("beats"):
            n_match = len(prcrm.ids_for(db, {"beat": "|".join(st.data["beats"])}))
        return templates.TemplateResponse(request, "crm_stories.html", {"shell": shell(db, request), "view": "story", "st": st, "busy": busy,
                                                                        "n_match": n_match, "project": db.get(Project, st.project_id)})

    @app.post("/crm/stories/do/{action}")
    async def stories_do(action: str, request: Request, db: Session = Depends(get_db)):
        fm, u = await request.form(), me(request)
        if action == "angles":
            pid = int(fm.get("project_id") or 0)
            if not db.get(Project, pid):
                raise HTTPException(400, "pick a project")
            enqueue(db, "pr_factory_angles", pid, app=str(fm.get("app") or ""), n=int(fm.get("n") or 6))
            db.commit()
            return RedirectResponse("/crm/stories?msg=Finding story angles in the data. They appear here in about a minute.", status_code=303)
        st = db.get(PRStory, int(fm.get("story_id") or 0)) or (_ for _ in ()).throw(HTTPException(404))
        back, msg = f"/crm/stories/{st.id}", ""
        if action == "build":
            enqueue(db, "pr_factory_build", st.project_id, story_id=st.id)
            msg = "Writing the press release and data page. Refresh in a minute."
        elif action == "save":
            st.title, st.angle, st.facts = str(fm.get("title") or st.title)[:300], str(fm.get("angle") or ""), str(fm.get("facts") or st.facts)
            st.data = {**(st.data or {}), "press_release": str(fm.get("press_release") or ""), "landing_html": str(fm.get("landing_html") or ""),
                       "asset_url": str(fm.get("asset_url") or "")}
            st.asset_url = str(fm.get("asset_url") or st.asset_url or "")
            msg = "Saved"
        elif action == "archive":
            st.status, back, msg = "archived", "/crm/stories", "Archived"
        elif action == "launch":
            from app import prcoverage
            st.status = "active"
            prcoverage.offer_first_looks(db, st)
            camp = prcampaigns.create(db, st.project_id, str(fm.get("name") or st.title)[:200], st.id,
                                      {"followups": 2, "followup_days": 4, "auto_approve": False}, u.id)
            beats = [b.strip().lower() for b in str(fm.get("beats") or "").split(",") if b.strip()]
            ids = prcrm.ids_for(db, {"beat": "|".join(beats), **({"dr_min": fm["dr_min"]} if fm.get("dr_min") else {})}) if beats else []
            r = prcampaigns.add_members(db, camp, ids[:500])
            if beats and fm.get("find"):
                enqueue(db, "pr_find_journalists", st.project_id, topics=[f"{b} {st.title[:60]}" for b in beats[:5]])
            if r["added"]:
                enqueue(db, "pr_score", st.project_id, campaign_id=camp.id)
            db.commit()
            return RedirectResponse(f"/crm/campaigns/{camp.id}?msg=Campaign launched with {r['added']} matching journalists. Fit scoring is running; "
                                    f"new writers are being searched. Then click Draft pitches.", status_code=303)
        else:
            raise HTTPException(400)
        db.commit()
        return RedirectResponse(f"{back}?msg={msg}", status_code=303)


def register_search_study(app, *, get_db, enqueue):
    @app.post("/crm/stories/search")
    async def search_study(request: Request, db: Session = Depends(get_db)):
        from app import prsearch
        fm = await request.form()
        pid = int(fm.get("project_id") or 0)
        kws = [k.strip() for k in str(fm.get("keywords") or "").replace(",", "\n").splitlines() if k.strip()][:20]
        src = "dataforseo" if fm.get("source") == "dataforseo" else "trends"
        if not db.get(Project, pid) or len(kws) < 2:
            return RedirectResponse("/crm/stories?msg=Pick a project and give at least 2 searches", status_code=303)
        if src == "trends":
            enqueue(db, "pr_search_study", pid, keywords=kws[:5], source="trends", geo=str(fm.get("geo") or "US")[:2], n=int(fm.get("n") or 6))
            db.commit()
            extra = f" (Google Trends compares up to 5; used the first 5 of {len(kws)})" if len(kws) > 5 else ""
            return RedirectResponse(f"/crm/stories?msg=Google Trends study running (free){extra}. Angles appear here in a minute or two.", status_code=303)
        try:
            have = prsearch.balance()
        except Exception as e:  # noqa: BLE001
            return RedirectResponse(f"/crm/stories?msg=DataForSEO not reachable: {str(e)[:100]}", status_code=303)
        need = prsearch.estimate()
        if have < need:
            return RedirectResponse(f"/crm/stories?msg=DataForSEO balance is ${have:.2f}; this study costs about ${need:.2f}. Top up DataForSEO, then run it.", status_code=303)
        enqueue(db, "pr_search_study", pid, keywords=kws, source="dataforseo", n=int(fm.get("n") or 6))
        db.commit()
        return RedirectResponse(f"/crm/stories?msg=Search study running (about ${need:.2f} of DataForSEO credit). Angles appear here in a few minutes.", status_code=303)


def register_radar(app, *, templates, get_db, enqueue_fn):
    """/crm/radar: newsjacking desk. Fresh articles on the project's topics from news + big sites, AI-scored with a ready quote."""
    from datetime import timedelta

    from app import pr, prsites
    from app.models import Opportunity

    @app.get("/crm/radar", response_class=HTMLResponse)
    def radar(request: Request, view: str = "strong", topic: str = "", db: Session = Depends(get_db)):
        sh = shell(db, request)
        since = prcrm.now() - timedelta(hours=72)
        q = select(Opportunity).where(Opportunity.kind == "pr_news", Opportunity.created_at >= since, Opportunity.status.in_(("new", "approved", "in_progress")))
        if sh["pid"]:
            q = q.where(Opportunity.project_id == sh["pid"])
        allrows = db.scalars(q.order_by(Opportunity.created_at.desc()).limit(1500)).all()
        big = lambda o: ((o.data or {}).get("rank") or 10**9) <= 10_000  # noqa: E731
        rows = [o for o in allrows if (not topic or (o.data or {}).get("topic") == topic)]
        rows = {"strong": [o for o in rows if (o.score or 0) >= 70], "big": [o for o in rows if big(o)],
                "trending": [o for o in rows if (o.data or {}).get("trending")], "all": rows}.get(view, rows)
        rows = sorted(rows, key=lambda o: (-(o.score or 0), (o.data or {}).get("rank") or 10**9))[:200]
        by_ch, by_tier = {}, {}
        for o in allrows:
            d = o.data or {}
            by_ch[d.get("channel") or d.get("source") or "other"] = by_ch.get(d.get("channel") or d.get("source") or "other", 0) + 1
            by_tier[d.get("tier") or "Small / unranked"] = by_tier.get(d.get("tier") or "Small / unranked", 0) + 1
        week = prcrm.now() - timedelta(days=7)
        found = [o for o in db.scalars(select(PROutlet).where(PROutlet.created_at >= week))]
        p = db.get(Project, sh["pid"]) if sh["pid"] else None
        return templates.TemplateResponse(request, "crm_radar.html", {
            "shell": sh, "rows": rows, "view": view, "topic": topic, "names": {x.id: x.name for x in sh["projects"]},
            "kpi": {"fresh": len(allrows), "strong": sum(1 for o in allrows if (o.score or 0) >= 70), "big": sum(1 for o in allrows if big(o)),
                    "found": len(found), "found_big": sum(1 for o in found if o.rank and o.rank <= 50_000), "watched": len(prsites.watched_feeds(db))},
            "by_ch": sorted(by_ch.items(), key=lambda x: -x[1])[:10], "by_tier": [(t, by_tier.get(t, 0)) for t in ["Mega", "Major", "Large", "Mid", "Small / unranked"]],
            "topics": sorted({(o.data or {}).get("topic") for o in allrows if (o.data or {}).get("topic")}), "now": prcrm.now(),
            "qp": p, "ps": pr.settings(p) if p else {}})

    @app.post("/crm/radar/{oid}/{action}")
    def radar_do(oid: int, action: str, request: Request, db: Session = Depends(get_db)):
        o = db.get(Opportunity, oid)
        if not o or o.kind != "pr_news":
            raise HTTPException(404)
        if action == "pitch":
            enqueue_fn(db, "pr_news_pitch", o.project_id, opportunity_id=o.id)
            o.status, msg = "in_progress", "Finding the writer and drafting the pitch: it lands in Campaign drafts / approvals"
        elif action == "dismiss":
            o.status, msg = "rejected", "Dismissed"
        else:
            raise HTTPException(400)
        db.commit()
        return RedirectResponse(f"/crm/radar?msg={msg}", status_code=303)

    @app.post("/crm/radar-settings")
    async def radar_settings(request: Request, db: Session = Depends(get_db)):
        import json as _json
        fm = await request.form()
        p = db.get(Project, int(fm.get("project_id") or 0)) or (_ for _ in ()).throw(HTTPException(404))
        st = _json.loads(_json.dumps(p.settings or {}))
        st["pr"] = {**st.get("pr", {}), "topics": [t.strip() for t in str(fm.get("topics") or "").replace(",", "\n").splitlines() if t.strip()][:15],
                    "news_watch": fm.get("news_watch") == "on",
                    "radar_feeds": [u.strip() for u in str(fm.get("feeds") or "").splitlines() if u.strip().startswith("http")][:50]}
        p.settings = st
        if fm.get("scan"):
            enqueue_fn(db, "pr_news_watch", p.id)
        db.commit()
        return RedirectResponse(f"/crm/radar?msg={'Scanning now: results in a few minutes' if fm.get('scan') else 'Saved'}", status_code=303)


def register_relations(app, *, templates, get_db, enqueue_fn):
    """/crm/relationships (warm journalists + nurture tasks) and /crm/coverage (every piece that mentions us)."""
    from app import prcoverage
    from app.models import EarnedLink

    def counts(db, pid):
        return sum(len(x["due"]) for x in prcoverage.warm(db, pid))

    @app.get("/crm/relationships", response_class=HTMLResponse)
    def relationships(request: Request, open: int = 0, t: int = 0, db: Session = Depends(get_db)):
        sh = shell(db, request)
        rows = prcoverage.warm(db, sh["pid"])
        cur = next((x for x in rows if x["rel"].id == open), None)
        task = prcoverage.task(cur["rel"], t) if cur and t else None
        return templates.TemplateResponse(request, "crm_relations.html", {
            "shell": sh, "rows": rows, "cur": cur, "task": task, "labels": prcoverage.TASKS, "now_iso": prcrm.now().isoformat(), "email_tasks": prcoverage.EMAIL_TASKS,
            "names": {x.id: x.name for x in sh["projects"]},
            "kpi": {"warm": len(rows), "due": sum(len(x["due"]) for x in rows), "strong": sum(1 for x in rows if x["health"] == "strong"),
                    "cooling": sum(1 for x in rows if x["health"] != "strong")}})

    @app.post("/crm/relationships/{rid}/{tid}/{action}")
    async def rel_task(rid: int, tid: int, action: str, request: Request, db: Session = Depends(get_db)):
        rel = db.get(PRRelation, rid) or (_ for _ in ()).throw(HTTPException(404))
        t = prcoverage.task(rel, tid) or (_ for _ in ()).throw(HTTPException(404))
        fm, u = await request.form(), request.state.user
        back, msg = f"/crm/relationships?open={rid}&t={tid}", ""
        if action == "draft":
            try:
                prcoverage.draft(db, rel, t)
                msg = "Draft ready"
            except Exception as e:  # noqa: BLE001
                msg = f"AI draft failed: {str(e)[:100]}"
        elif action in ("send", "done"):
            try:
                it = prcoverage.complete(db, rel, t, u.id, str(fm.get("subject") or ""), str(fm.get("body") or "") if action == "send" else "")
            except ValueError as e:
                return RedirectResponse(f"{back}&msg={e}", status_code=303)
            if it:
                enqueue_fn(db, "publish_content", rel.project_id, content_id=it.id, user_id=u.id)
            back, msg = f"/crm/relationships?open={rid}", "Sent: it goes out from the PR mailbox in the next window" if it else "Marked done"
        elif action == "skip":
            t.update(done=True, skipped=True)
            prcoverage._save(rel, t)
            back, msg = f"/crm/relationships?open={rid}", "Skipped"
        else:
            raise HTTPException(400)
        db.commit()
        return RedirectResponse(f"{back}&msg={msg}", status_code=303)

    @app.get("/crm/coverage", response_class=HTMLResponse)
    def coverage(request: Request, db: Session = Depends(get_db)):
        from datetime import timedelta
        sh = shell(db, request)
        q = select(EarnedLink).where(EarnedLink.kind == "pr_coverage")
        if sh["pid"]:
            q = q.where(EarnedLink.project_id == sh["pid"])
        rows = db.scalars(q.order_by(EarnedLink.created_at.desc()).limit(500)).all()
        acts = {a.url: a for a in db.scalars(select(PRActivity).where(PRActivity.kind == "coverage", PRActivity.url.in_([r.source_url for r in rows])))} if rows else {}
        js = {j.id: j for j in db.scalars(select(PRJournalist).where(PRJournalist.id.in_([a.journalist_id for a in acts.values()])))} if acts else {}
        hosts = {r.id: r.source_url.split("/")[2].removeprefix("www.") for r in rows}
        outl = {o.domain: o for o in db.scalars(select(PROutlet).where(PROutlet.domain.in_(set(hosts.values()))))} if rows else {}
        start = prcrm.now() - timedelta(weeks=12)
        weeks = [0] * 12
        for r in rows:
            ca = r.created_at if r.created_at.tzinfo else r.created_at.replace(tzinfo=start.tzinfo)
            if ca >= start:
                weeks[min(11, (ca - start).days // 7)] += 1
        return templates.TemplateResponse(request, "crm_coverage.html", {
            "shell": sh, "rows": rows, "acts": acts, "js": js, "hosts": hosts, "outl": outl, "weeks": weeks, "wmax": max(weeks + [1]),
            "wlabels": [(start + timedelta(weeks=i)).strftime("%d %b") for i in range(12)], "names": {x.id: x.name for x in sh["projects"]},
            "tier": __import__("app.prsites", fromlist=["tier"]).tier,
            "kpi": {"total": len(rows), "linked": sum(1 for r in rows if r.status == "live"), "dofollow": sum(1 for r in rows if r.status == "live" and r.dofollow),
                    "unlinked": sum(1 for r in rows if r.status == "pending"), "big": sum(1 for h in hosts.values() if outl.get(h) and outl[h].rank and outl[h].rank <= 10_000)}})

    @app.post("/crm/coverage/add")
    async def coverage_add(request: Request, db: Session = Depends(get_db)):
        import httpx
        fm = await request.form()
        sh = shell(db, request)
        p = db.get(Project, int(fm.get("project_id") or sh["pid"] or 0))
        url = str(fm.get("url") or "").strip()
        if not p or not url.startswith("http"):
            return RedirectResponse("/crm/coverage?msg=Pick a project and paste the article link", status_code=303)
        with httpx.Client(timeout=20, follow_redirects=True) as c:
            art = prcoverage.check_article(c, p, url) or {"url": url, "linked": None}
        j = prcoverage.match_journalist(db, p, art) if art.get("author") or art.get("outlet") else None
        prcoverage.record(db, p, j, art, str(fm.get("title") or ""), "manual", request.state.user.id)
        db.commit()
        return RedirectResponse(f"/crm/coverage?msg=Coverage saved{' and ' + j.name + ' moved to warm' if j else ''}", status_code=303)

    @app.post("/crm/coverage/scan")
    def coverage_scan(request: Request, db: Session = Depends(get_db)):
        sh = shell(db, request)
        for p in ([db.get(Project, sh["pid"])] if sh["pid"] else sh["projects"]):
            enqueue_fn(db, "pr_coverage_watch", p.id)
        db.commit()
        return RedirectResponse("/crm/coverage?msg=Searching the news for mentions: results in a few minutes", status_code=303)


def register_reports(app, *, templates, get_db):
    """/crm/reports: one website, one period, print-ready (browser 'Save as PDF')."""
    from datetime import datetime, timedelta, timezone

    from app import prreports

    @app.get("/crm/reports", response_class=HTMLResponse)
    def reports(request: Request, days: int = 30, start: str = "", end: str = "", db: Session = Depends(get_db)):
        sh = shell(db, request)
        p = db.get(Project, sh["pid"]) if sh["pid"] else None
        if not p:
            return templates.TemplateResponse(request, "crm_report.html", {"shell": sh, "p": None})
        try:
            e = datetime.fromisoformat(end).replace(tzinfo=timezone.utc) + timedelta(days=1) if end else prcrm.now()
            st = datetime.fromisoformat(start).replace(tzinfo=timezone.utc) if start else e - timedelta(days=max(7, min(days, 730)))
        except ValueError:
            e, st = prcrm.now(), prcrm.now() - timedelta(days=30)
        if st >= e:
            st = e - timedelta(days=30)
        r = prreports.build(db, p.id, st, e)
        return templates.TemplateResponse(request, "crm_report.html", {"shell": sh, "p": p, "r": r, "start": st, "end": e - timedelta(seconds=1),
                                                                        "days": days if not start else 0})



def register_harvest(app, *, templates, get_db, enqueue_fn):
    from app import prharvest

    @app.get("/media/harvest", response_class=HTMLResponse)
    def harvest_page(request: Request, db: Session = Depends(get_db)):
        from app.models import Job
        jobs = db.scalars(select(Job).where(Job.type == "pr_harvest").order_by(Job.id.desc()).limit(8)).all()
        return templates.TemplateResponse(request, "crm_harvest.html", {"shell": shell(db, request), "st": prharvest.stats(db), "jobs": jobs, "hl": prharvest.health(db),
                                                                         "footprints": prharvest.FOOTPRINTS, "beats": prharvest.BEATS})

    @app.post("/media/harvest")
    async def harvest_go(request: Request, db: Session = Depends(get_db)):
        fm = await request.form()
        if fm.get("run"):
            enqueue_fn(db, "pr_harvest", None)
            db.commit()
            return RedirectResponse("/media/harvest?msg=Harvest running: new writers appear in a few minutes", status_code=303)
        up = fm.get("file")
        text = (await up.read()).decode("utf-8", "replace") if getattr(up, "filename", "") else str(fm.get("text") or "")
        urls, emails = prharvest.parse_paste(text)
        urls = urls[:5000]
        if not urls:
            return RedirectResponse("/media/harvest?msg=No links found in what you pasted", status_code=303)
        beat = str(fm.get("beat") or "").strip().lower()[:60]
        for i in range(0, len(urls), 200):
            chunk = urls[i:i + 200]
            enqueue_fn(db, "pr_harvest", None, delay_s=i // 200 * 60, urls=chunk, beat=beat, emails={u: emails[u] for u in chunk if u in emails})
        db.commit()
        return RedirectResponse(f"/media/harvest?msg={len(urls)} links queued in {(len(urls) + 199) // 200} batches", status_code=303)
