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
from app.models import PR_STAGES, PRActivity, PRJournalist, PRList, PROutlet, PRRelation, Project

FILTERS = ("q", "beat", "tag", "country", "dr_min", "dr_max", "email", "list_id", "dnc", "sort", "stage", "project")


def register(app, *, templates, get_db, me, paginate):
    def filters(request: Request) -> dict:
        return {k: request.query_params.get(k, "") for k in FILTERS if request.query_params.get(k)}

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
            "view": "people", "rows": rows, "pg": pg, "f": f, "qs": qs, "extra": "&" + qs if qs else "", "rel": rel, "pid": pid,
            "lists": lists, "counts": prcrm.list_counts(db, lists, pid), "stages": PR_STAGES,
            "projects": db.scalars(select(Project).order_by(Project.name)).all(),
            "total_all": db.scalar(select(func.count(PRJournalist.id))) or 0,
            "n_outlets": db.scalar(select(func.count(PROutlet.id))) or 0})

    @app.get("/media/outlets", response_class=HTMLResponse)
    def outlets(request: Request, page: int = 1, q: str = "", db: Session = Depends(get_db)):
        n = (select(PRJournalist.outlet_id, func.count(PRJournalist.id).label("n")).group_by(PRJournalist.outlet_id).subquery())
        stmt = select(PROutlet).outerjoin(n, n.c.outlet_id == PROutlet.id).order_by(PROutlet.dr.desc().nulls_last(), n.c.n.desc().nulls_last())
        if q:
            stmt = stmt.where(PROutlet.domain.like(f"%{q.lower()}%") | func.lower(PROutlet.name).like(f"%{q.lower()}%"))
        rows, pg = paginate(stmt, page, db)
        people = dict(db.execute(select(PRJournalist.outlet_id, func.count()).where(PRJournalist.outlet_id.in_([o.id for o in rows])).group_by(PRJournalist.outlet_id)).all()) if rows else {}
        return templates.TemplateResponse(request, "media.html", {"view": "outlets", "rows": rows, "pg": pg, "people": people,
                                                                  "f": {"q": q}, "extra": f"&q={q}" if q else ""})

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
        return templates.TemplateResponse(request, "media.html", {"view": "person", "j": j, "rels": rels, "acts": acts, "names": names,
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
        return RedirectResponse(f"/media/j/{jid}", status_code=303)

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
        return RedirectResponse(f"{back}{sep}msg={res['done']} updated" + (f", {res['kept']} kept (already emailed)" if res.get("kept") else ""), status_code=303)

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
        return templates.TemplateResponse(request, "media.html", {"view": "import", "fields": prcrm.FIELDS, "res": None,
                                                                  "projects": db.scalars(select(Project).order_by(Project.name)).all(),
                                                                  "lists": db.scalars(select(PRList).where(PRList.kind == "static")).all()})

    @app.post("/media/import", response_class=HTMLResponse)
    async def import_run(request: Request, db: Session = Depends(get_db)):
        fm, u = await request.form(), me(request)
        up = fm.get("file")
        text = (await up.read()).decode("utf-8", "replace") if getattr(up, "filename", "") else str(fm.get("text") or "")
        heads = next(csv.reader(io.StringIO(text.lstrip("﻿"))), [])
        mapping = {h: str(fm.get(f"map_{i}")) for i, h in enumerate(heads) if fm.get(f"map_{i}")} or None
        ctx = {"view": "import", "fields": prcrm.FIELDS, "projects": db.scalars(select(Project).order_by(Project.name)).all(),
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
