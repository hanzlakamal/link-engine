"""PR section pages (Stories, Journalists, News watch). Registered from app/main.py via register(app)."""
from __future__ import annotations

import json

from fastapi import Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session


def register(app, *, templates, get_db, _project, me, enqueue, platform_modules):
    from app.models import Contact, ContentItem, Event, Job, Opportunity, PRStory

    def ctx(db: Session, pid: int, view: str) -> dict:
        from app import pr

        p = _project(db, pid)
        journalists = [c for c in db.scalars(select(Contact).where(Contact.project_id == pid).order_by(Contact.id.desc()).limit(300))
                       if (c.data or {}).get("kind") == "journalist"]
        return {"p": p, "tab": "pr" if view == "stories" else f"pr/{view}", "view": view, "ps": pr.settings(p),
                "stories": db.scalars(select(PRStory).where(PRStory.project_id == pid, PRStory.status == "active").order_by(PRStory.id.desc())).all(),
                "journalists": journalists, "names": {c.id: c.name for c in journalists},
                "pitches": db.scalars(select(ContentItem).where(ContentItem.project_id == pid, ContentItem.content_type == "pitch")
                                      .order_by(ContentItem.created_at.desc()).limit(60)).all(),
                "news": db.scalars(select(Opportunity).where(Opportunity.project_id == pid, Opportunity.kind == "pr_news")
                                   .order_by(Opportunity.created_at.desc()).limit(60)).all(),
                "busy": db.scalars(select(Job).where(Job.project_id == pid, Job.type.like("pr_%"), Job.status.in_(("queued", "running")))).all(),
                "g": platform_modules.progress(db, p, "pr")}

    @app.get("/p/{pid}/pr", response_class=HTMLResponse)
    def pr_stories(pid: int, request: Request, db: Session = Depends(get_db)):
        return templates.TemplateResponse(request, "pr.html", ctx(db, pid, "stories"))

    @app.get("/p/{pid}/pr/journalists", response_class=HTMLResponse)
    def pr_journalists(pid: int, request: Request, db: Session = Depends(get_db)):
        return templates.TemplateResponse(request, "pr.html", ctx(db, pid, "journalists"))

    @app.get("/p/{pid}/pr/news", response_class=HTMLResponse)
    def pr_news(pid: int, request: Request, db: Session = Depends(get_db)):
        return templates.TemplateResponse(request, "pr.html", ctx(db, pid, "news"))

    @app.post("/p/{pid}/pr/do/{action}")
    async def pr_action(pid: int, action: str, request: Request, db: Session = Depends(get_db)):
        p = _project(db, pid)
        f = await request.form()
        back, u = str(f.get("back") or f"/p/{pid}/pr"), me(request)
        lines = lambda k, n: [t.strip() for t in str(f.get(k) or "").splitlines() if t.strip()][:n]  # noqa: E731
        if action == "settings":
            st = json.loads(json.dumps(p.settings or {}))
            st["pr"] = {**st.get("pr", {}), "topics": lines("topics", 30), "news_watch": bool(f.get("news_watch")),
                        "research_app": str(f.get("research_app") or "").strip()[:40], "expertise": str(f.get("expertise") or "")[:2000],
                        "spokesperson": str(f.get("spokesperson") or "")[:120]}
            p.settings = st
        elif action == "find":
            enqueue(db, "pr_find_journalists", pid, topics=lines("topics", 10))
        elif action == "research":
            enqueue(db, "pr_research_story", pid)
        elif action == "story":
            db.add(PRStory(project_id=pid, kind=str(f.get("kind") or "announcement"), title=str(f.get("title") or "")[:300],
                           angle=str(f.get("angle") or ""), facts=str(f.get("facts") or ""), asset_url=str(f.get("asset_url") or "")))
        elif action == "archive":
            st = db.get(PRStory, int(f.get("story_id") or 0))
            if st and st.project_id == pid:
                st.status = "archived"
        elif action == "pitch":
            for cid in f.getlist("contact_id")[:30]:
                enqueue(db, "pr_pitch", pid, contact_id=int(cid), story_id=int(f.get("story_id") or 0))
        elif action == "news_scan":
            enqueue(db, "pr_news_watch", pid)
        elif action == "news_pitch":
            enqueue(db, "pr_news_pitch", pid, opportunity_id=int(f.get("opportunity_id") or 0))
        elif action in ("approve", "reject", "save"):
            it = db.get(ContentItem, int(f.get("content_id") or 0))
            if not it or it.project_id != pid or it.content_type != "pitch":
                raise HTTPException(404)
            it.title, it.body = str(f.get("title") or it.title), str(f.get("body") or it.body)
            if action == "approve":
                it.status, it.approved_by = "approved", u.id
                enqueue(db, "publish_content", pid, content_id=it.id, user_id=u.id)  # email engine, pr pool
            elif action == "reject":
                it.status = "rejected"
        else:
            raise HTTPException(400)
        db.add(Event(project_id=pid, user_id=u.id, message=f"PR: {action}"))
        db.commit()
        return RedirectResponse(back if back.startswith(f"/p/{pid}/") else f"/p/{pid}/pr", status_code=303)
