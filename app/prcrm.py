"""PR CRM: shared journalist/outlet database, per-project pipeline, lists, timeline, CSV import with dedupe."""
from __future__ import annotations

import csv
import io
import re
from datetime import datetime, timezone

from sqlalchemy import Select, Text, cast, delete, func, or_, select
from sqlalchemy.orm import Session

from app.models import (PR_STAGES, Contact, PRActivity, PRJournalist, PRList, PRListMember, PROutlet, PRRelation)

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[a-z]{2,}$", re.I)
FIELDS = ["name", "first_name", "last_name", "email", "outlet", "outlet_domain", "role", "beats", "country", "twitter",
          "linkedin", "website", "tags", "notes", "article_url"]
# header aliases for auto-mapping (lowercased, non-letters removed)
ALIASES = {
    "name": ["name", "fullname", "contactname", "journalist", "author"], "first_name": ["firstname", "first", "givenname"],
    "last_name": ["lastname", "last", "surname", "familyname"], "email": ["email", "emailaddress", "mail", "workemail"],
    "outlet": ["outlet", "publication", "company", "media", "medianame", "organization", "organisation"],
    "outlet_domain": ["domain", "outletdomain", "site", "publicationurl", "companywebsite", "outleturl"],
    "role": ["role", "title", "jobtitle", "position"], "beats": ["beat", "beats", "topics", "topic", "categories", "coverage"],
    "country": ["country", "location", "region"], "twitter": ["twitter", "x", "twitterhandle", "xhandle"],
    "linkedin": ["linkedin", "linkedinurl"], "website": ["website", "personalsite", "url", "portfolio"], "tags": ["tags", "tag", "labels"],
    "notes": ["notes", "note", "comments"], "article_url": ["articleurl", "recentarticle", "article", "lastarticle"],
}


def now() -> datetime:
    return datetime.now(timezone.utc)


def norm_domain(v: str) -> str:
    v = (v or "").strip().lower()
    v = re.sub(r"^https?://", "", v).split("/")[0].split("?")[0]
    return v.removeprefix("www.")


def split_list(v) -> list[str]:
    if isinstance(v, list):
        return [str(x).strip() for x in v if str(x).strip()]
    return [t.strip() for t in re.split(r"[;,|/]", str(v or "")) if t.strip()]


def guess_mapping(headers: list[str]) -> dict:
    out = {}
    for h in headers:
        k = re.sub(r"[^a-z]", "", h.lower())
        for field, al in ALIASES.items():
            if k in al and field not in out.values():
                out[h] = field
                break
    return out


def outlet_for(s: Session, domain: str, name: str = "") -> PROutlet | None:
    domain = norm_domain(domain)
    if not domain:
        return None
    o = s.scalar(select(PROutlet).where(PROutlet.domain == domain))
    if o is None:
        o = PROutlet(domain=domain, name=name or domain)
        s.add(o)
        s.flush()
    elif name and o.name == o.domain:
        o.name = name
    return o


def find_journalist(s: Session, email: str = "", name: str = "", outlet_id: int | None = None) -> PRJournalist | None:
    email = (email or "").strip().lower()
    if email:
        j = s.scalar(select(PRJournalist).where(PRJournalist.email == email))
        if j:
            return j
        # secondary emails live in the JSON list; text match is portable (sqlite + postgres)
        for j in s.scalars(select(PRJournalist).where(func.lower(cast(PRJournalist.emails, Text)).like(f'%"{email}"%')).limit(3)):
            return j
    if name and outlet_id:
        return s.scalar(select(PRJournalist).where(func.lower(PRJournalist.name) == name.strip().lower(), PRJournalist.outlet_id == outlet_id))
    return None


def upsert_journalist(s: Session, rec: dict, source: str = "import") -> tuple[PRJournalist | None, str]:
    """rec keys = FIELDS (+ email_status, articles). Returns (journalist, 'added'|'merged'|'skipped')."""
    name = (rec.get("name") or f"{rec.get('first_name', '')} {rec.get('last_name', '')}").strip()
    email = (rec.get("email") or "").strip().lower()
    if email and not EMAIL_RE.match(email):
        email = ""
    if not name and not email:
        return None, "skipped"
    odom = norm_domain(rec.get("outlet_domain") or "") or (email.split("@")[1] if email and not _freemail(email) else "")
    outlet = outlet_for(s, odom, (rec.get("outlet") or "").strip())
    j = find_journalist(s, email, name, outlet.id if outlet else None)
    state = "merged" if j else "added"
    if j is None:
        j = PRJournalist(name=name, source=source, emails=[], beats=[], tags=[], articles=[], data={})
        s.add(j)
    if name and not j.name:
        j.name = name
    if outlet and not j.outlet_id:
        j.outlet_id = outlet.id
    for f in ("role", "country", "twitter", "linkedin", "website"):
        v = (rec.get(f) or "").strip()
        if v and not getattr(j, f):
            setattr(j, f, v[:8].upper() if f == "country" else v)
    j.beats = sorted(set(j.beats or []) | {b.lower() for b in split_list(rec.get("beats"))})[:20]
    j.tags = sorted(set(j.tags or []) | set(split_list(rec.get("tags"))))[:20]
    if email:
        ems = list(j.emails or [])
        if email not in [e["email"] for e in ems]:
            ems.append({"email": email, "status": rec.get("email_status") or "unknown", "source": source})
        j.emails = ems
        if not j.email:
            j.email, j.email_status = email, rec.get("email_status") or "unknown"
    arts = list(rec.get("articles") or [])
    if rec.get("article_url"):
        arts.append({"url": rec["article_url"], "title": "", "date": ""})
    if arts:
        known = {a["url"] for a in j.articles or []}
        j.articles = ([a for a in arts if a["url"] not in known] + list(j.articles or []))[:12]
    if rec.get("notes"):
        j.data = {**(j.data or {}), "notes": ((j.data or {}).get("notes", "") + "\n" + rec["notes"]).strip()}
    s.flush()
    return j, state


FREEMAIL = {"gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "icloud.com", "aol.com", "proton.me", "protonmail.com", "live.com", "me.com"}


def _freemail(email: str) -> bool:
    return email.split("@")[-1] in FREEMAIL


def relation(s: Session, project_id: int, journalist_id: int) -> PRRelation:
    r = s.scalar(select(PRRelation).where(PRRelation.project_id == project_id, PRRelation.journalist_id == journalist_id))
    if r is None:
        r = PRRelation(project_id=project_id, journalist_id=journalist_id, data={})
        s.add(r)
        s.flush()
    return r


def log(s: Session, journalist_id: int, kind: str, summary: str, project_id: int | None = None, url: str = "",
        user_id: int | None = None, **data) -> PRActivity:
    a = PRActivity(journalist_id=journalist_id, project_id=project_id, kind=kind, summary=summary[:2000], url=url, user_id=user_id, data=data)
    s.add(a)
    if project_id:
        relation(s, project_id, journalist_id).last_activity = now()
    return a


def set_stage(s: Session, project_id: int, journalist_id: int, stage: str, user_id: int | None = None) -> None:
    if stage not in PR_STAGES:
        raise ValueError("bad stage")
    r = relation(s, project_id, journalist_id)
    if r.stage != stage:
        log(s, journalist_id, "stage", f"{r.stage} → {stage}", project_id, user_id=user_id)
        r.stage = stage


def import_csv(s: Session, text: str, mapping: dict | None = None, project_id: int | None = None, list_id: int | None = None,
               tags: list[str] | None = None, user_id: int | None = None, max_rows: int = 50000) -> dict:
    rows = list(csv.DictReader(io.StringIO(text.lstrip("﻿"))))[:max_rows]
    if not rows:
        return {"added": 0, "merged": 0, "skipped": 0, "mapping": {}}
    mapping = mapping or guess_mapping(list(rows[0].keys()))
    out = {"added": 0, "merged": 0, "skipped": 0, "mapping": mapping}
    for row in rows:
        rec = {field: (row.get(col) or "").strip() for col, field in mapping.items() if field in FIELDS}
        if tags:
            rec["tags"] = ",".join(split_list(rec.get("tags")) + tags)
        j, state = upsert_journalist(s, rec, "csv")
        out[state] += 1
        if not j:
            continue
        if project_id:
            relation(s, project_id, j.id)
        if list_id:
            add_to_list(s, list_id, [j.id])
        if state == "added":
            log(s, j.id, "import", "Imported from CSV", project_id, user_id=user_id)
    s.flush()
    return out


# ---------- search ----------
def query(s: Session, f: dict, project_id: int | None = None) -> Select:
    q = select(PRJournalist).outerjoin(PROutlet, PROutlet.id == PRJournalist.outlet_id)
    if project_id and (f.get("stage") or f.get("in_project")):
        q = q.join(PRRelation, (PRRelation.journalist_id == PRJournalist.id) & (PRRelation.project_id == project_id))
        if f.get("stage"):
            q = q.where(PRRelation.stage == f["stage"])
    if t := (f.get("q") or "").strip().lower():
        like = f"%{t}%"
        q = q.where(or_(func.lower(PRJournalist.name).like(like), PRJournalist.email.like(like), func.lower(PROutlet.name).like(like),
                        PROutlet.domain.like(like), func.lower(PRJournalist.role).like(like)))
    if b := (f.get("beat") or "").strip().lower():  # "a|b" = any of these beats
        q = q.where(or_(*[func.lower(cast(PRJournalist.beats, Text)).like(f"%{x.strip()}%") for x in b.split("|") if x.strip()]))
    if tg := (f.get("tag") or "").strip():
        q = q.where(cast(PRJournalist.tags, Text).like(f'%"{tg}"%'))
    if c := (f.get("country") or "").strip().upper():
        q = q.where(or_(PRJournalist.country.in_(split_list(c)), PROutlet.country.in_(split_list(c))))
    if f.get("dr_min"):
        q = q.where(PROutlet.dr >= float(f["dr_min"]))
    if f.get("dr_max"):
        q = q.where(PROutlet.dr <= float(f["dr_max"]))
    if es := f.get("email"):
        q = q.where(PRJournalist.email == "") if es == "none" else q.where(PRJournalist.email != "", PRJournalist.email_status == es) if es != "any" else q.where(PRJournalist.email != "")
    if f.get("list_id"):
        lst = s.get(PRList, int(f["list_id"]))
        if lst and lst.kind == "smart":
            return query(s, {**lst.filters, **{k: v for k, v in f.items() if k != "list_id"}}, project_id)
        q = q.where(PRJournalist.id.in_(select(PRListMember.journalist_id).where(PRListMember.list_id == int(f["list_id"]))))
    if f.get("dnc") == "only":
        q = q.where(PRJournalist.do_not_contact.is_(True))
    elif f.get("dnc") != "all":
        q = q.where(PRJournalist.do_not_contact.is_(False))
    sort = {"name": PRJournalist.name, "dr": PROutlet.dr.desc().nulls_last(), "recent": PRJournalist.id.desc(),
            "contacted": PRJournalist.last_contacted.desc().nulls_last()}.get(f.get("sort") or "recent", PRJournalist.id.desc())
    return q.order_by(sort, PRJournalist.id.desc())


def ids_for(s: Session, f: dict, project_id: int | None = None, cap: int = 20000) -> list[int]:
    return [j.id for j in s.scalars(query(s, f, project_id).limit(cap))]


# ---------- lists ----------
def add_to_list(s: Session, list_id: int, ids: list[int]) -> int:
    have = set(s.scalars(select(PRListMember.journalist_id).where(PRListMember.list_id == list_id)))
    new = [i for i in dict.fromkeys(ids) if i not in have]
    s.add_all(PRListMember(list_id=list_id, journalist_id=i) for i in new)
    return len(new)


def list_counts(s: Session, lists: list[PRList], project_id: int | None) -> dict:
    out = {}
    for lst in lists:
        q = query(s, {"list_id": lst.id}, project_id)
        out[lst.id] = s.scalar(select(func.count()).select_from(q.order_by(None).subquery())) or 0
    return out


# ---------- bulk ----------
def bulk(s: Session, ids: list[int], action: str, value: str = "", project_id: int | None = None, user_id: int | None = None) -> dict:
    ids = list(dict.fromkeys(int(i) for i in ids))[:20000]
    js = s.scalars(select(PRJournalist).where(PRJournalist.id.in_(ids))).all() if ids else []
    n = 0
    if action == "add_to_list":
        n = add_to_list(s, int(value), ids)
    elif action == "remove_from_list":
        n = s.execute(delete(PRListMember).where(PRListMember.list_id == int(value), PRListMember.journalist_id.in_(ids))).rowcount
    elif action in ("tag", "untag"):
        for j in js:
            t = set(j.tags or [])
            t = t | {value} if action == "tag" else t - {value}
            j.tags, n = sorted(t), n + 1
    elif action in ("dnc", "undnc"):
        for j in js:
            j.do_not_contact, n = action == "dnc", n + 1
            log(s, j.id, "note", "Marked do not contact" if action == "dnc" else "Do not contact removed", project_id, user_id=user_id)
    elif action == "add_to_campaign":
        from app import prcampaigns
        from app.models import PRCampaign
        camp = s.get(PRCampaign, int(value))
        r = prcampaigns.add_members(s, camp, ids) if camp else {"added": 0}
        return {"done": r["added"], "skipped": r.get("skipped", 0)}
    elif action == "add_to_project" and project_id:
        for j in js:
            relation(s, project_id, j.id)
            n += 1
    elif action == "remove_from_project" and project_id:
        n = s.execute(delete(PRRelation).where(PRRelation.project_id == project_id, PRRelation.journalist_id.in_(ids))).rowcount
    elif action == "stage" and project_id:
        for j in js:
            set_stage(s, project_id, j.id, value, user_id)
            n += 1
    elif action == "delete":  # only people never emailed; others keep their history
        emailed = set(s.scalars(select(PRActivity.journalist_id).where(PRActivity.journalist_id.in_(ids), PRActivity.kind.in_(("email_out", "reply", "coverage")))))
        for j in js:
            if j.id not in emailed:
                s.delete(j)
                n += 1
        return {"done": n, "kept": len(js) - n}
    else:
        raise ValueError("unknown action")
    return {"done": n}


# ---------- bridge from the old per-project journalist contacts ----------
def sync_contact(s: Session, c: Contact) -> PRJournalist | None:
    d = c.data or {}
    if d.get("kind") != "journalist":
        return None
    j, _ = upsert_journalist(s, {"name": c.name, "email": c.email, "email_status": d.get("email_status") or "unknown",
                                 "outlet": d.get("outlet") or "", "outlet_domain": c.domain, "articles": d.get("articles") or [],
                                 "website": d.get("author_url") or ""}, "finder")
    if j:
        r = relation(s, c.project_id, j.id)
        r.data = {**(r.data or {}), "contact_id": c.id}
        if c.status in ("contacted", "replied") and r.stage == "to_pitch":
            r.stage = "replied" if c.status == "replied" else "pitched"
        if c.status == "unsubscribed":
            j.do_not_contact = True
    return j


def backfill(s: Session) -> int:
    n = 0
    for c in s.scalars(select(Contact).where(Contact.data.isnot(None))):
        if (c.data or {}).get("kind") == "journalist" and sync_contact(s, c):
            n += 1
    return n
