"""Outreach & PR: contact finding, sending through the email engine, inbox processing.

Every send passes: contact not unsubscribed/bounced -> daily cap (email warm-up ramp) ->
business hours -> unsubscribe link + postal address + List-Unsubscribe header.
"""
from __future__ import annotations

import email
import imaplib
import json
import re
import secrets
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth import assert_public_url
from app.classify import domain_of, root_domain
from app.config import get_settings, project_cfg
from app.models import ActionLog, Contact, ContentItem, Opportunity, PlatformAccount, Project, utcnow
from app.security import decrypt

EMAIL_RX = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
JUNK = ("example.", "sentry", "wixpress", ".png", ".jpg", ".gif", "noreply", "no-reply", "privacy@", "abuse@", "u003e")
PREFER = ("editor", "hello", "contact", "press", "pr@", "media", "partnership", "info", "team")


# ------------------------------------------------------------------ contacts
def find_emails_on_site(url: str) -> list[str]:
    base = f"https://{domain_of(url)}"
    found: list[str] = []
    with httpx.Client(timeout=15, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0 BuzzScoutsEngine"}) as c:
        for u in (url, base + "/contact", base + "/contact-us", base + "/about", base + "/about-us"):
            try:
                assert_public_url(u)
                r = c.get(u)
            except (ValueError, httpx.HTTPError):
                continue
            if r.status_code != 200:
                continue
            soup = BeautifulSoup(r.text, "html.parser")
            cands = [a["href"][7:].split("?")[0] for a in soup.find_all("a", href=True) if a["href"].startswith("mailto:")]
            cands += EMAIL_RX.findall(soup.get_text(" "))
            for e in cands:
                e = e.strip().lower().rstrip(".")
                if EMAIL_RX.fullmatch(e) and not any(j in e for j in JUNK) and e not in found:
                    found.append(e)
    dom = root_domain(domain_of(url))
    found.sort(key=lambda e: (dom not in e, not any(p in e for p in PREFER)))
    return found


def hunter_emails(domain: str) -> list[tuple[str, str]]:
    key = get_settings().hunter_api_key
    if not key:
        return []
    r = httpx.get("https://api.hunter.io/v2/domain-search", params={"domain": domain, "limit": 5, "api_key": key}, timeout=20)
    if r.status_code != 200:
        return []
    return [(e["value"], " ".join(x for x in (e.get("first_name"), e.get("last_name")) if x))
            for e in r.json().get("data", {}).get("emails", []) if e.get("value")]


def find_contacts(s: Session, project: Project, opp: Opportunity) -> int:
    cfg = project_cfg(project)
    limit = cfg["outreach"]["max_contacts_per_site"]
    found = [(e, "", "page") for e in find_emails_on_site(opp.url or f"https://{opp.domain}")]
    if not found:
        found = [(e, n, "hunter") for e, n in hunter_emails(opp.domain)]
    n = 0
    for e, name, src in found[:limit]:
        if s.scalar(select(Contact).where(Contact.project_id == project.id, Contact.email == e)):
            continue
        s.add(Contact(project_id=project.id, opportunity_id=opp.id, email=e, name=name, domain=opp.domain, source=src,
                      unsub_token=secrets.token_urlsafe(24)))
        n += 1
    opp.data = {**(opp.data or {}), "contacts_found": n}
    return n


# ------------------------------------------------------------------ sending
def _ramp_age_days(s: Session, project_id: int) -> int:
    first = s.scalar(select(func.min(ActionLog.created_at)).where(ActionLog.project_id == project_id, ActionLog.channel == "email"))
    if first is None:
        return 0
    if first.tzinfo is None:
        from datetime import timezone

        first = first.replace(tzinfo=timezone.utc)
    return (utcnow() - first).days


def in_business_hours(cfg: dict) -> bool:
    start, end = cfg["limits"]["business_hours"]
    now = datetime.now(ZoneInfo(cfg["outreach"]["timezone"]))
    return now.weekday() < 5 and start <= now.hour < end


GENERIC_LOCALS = {"info", "hello", "contact", "contacts", "admin", "support", "sales", "office", "team", "mail",
                  "enquiries", "inquiries", "help", "webmaster", "press", "media", "editor", "editors", "news",
                  "marketing", "advertising", "ads", "partnerships", "hi", "general", "service", "noreply", "no-reply"}


def is_generic(email: str) -> bool:
    return (email or "").split("@")[0].lower() in GENERIC_LOCALS


def best_contact(contacts):
    """Pick who to email: a named person beats a role inbox; never unsubscribed/bounced."""
    ok = [c for c in contacts if c.status not in ("unsubscribed", "bounced")]
    return sorted(ok, key=lambda c: (is_generic(c.email), not c.name, c.id))[0] if ok else None


class Deferred(Exception):
    """Email can't go out right now (engine switch off, warm-up cap, no mailbox, engine down). It stays approved."""


def _engine(method: str, path: str, **kw) -> dict:
    st = get_settings()
    r = httpx.request(method, st.engine_url.rstrip("/") + path, headers={"Authorization": f"Bearer {st.engine_key}"}, timeout=60, **kw)
    if r.status_code >= 300:
        raise RuntimeError(f"email engine {r.status_code}: {r.text[:200]}")
    return r.json()


def _slug(v: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (v or "").lower()).strip("-")[:60]


def send_email(s: Session, project: Project, item: ContentItem, test_to: str = "") -> tuple[bool, str, str]:
    """Send through the email engine. Returns (ok, message, message_id); raises Deferred when it should wait.

    The engine picks the mailbox (pool `links`, or `pr` for journalist pitches), warms it up, applies the shared
    do-not-contact list + cooldowns, adds the footer/unsubscribe and reads replies. Brand = this project.
    """
    cfg = project_cfg(project)
    st = get_settings()
    snd, biz = cfg["sender"], cfg["business"]
    contact = s.get(Contact, item.contact_id) if item.contact_id else None
    if test_to:  # preview copy to a teammate; never touches the real contact
        from types import SimpleNamespace

        contact = SimpleNamespace(id=0, email=test_to, name="", status="new")
    if contact is None:
        return False, "No contact on this email. Click 'Find contact' on the opportunity first.", ""
    if contact.status in ("unsubscribed", "bounced"):
        return False, f"Contact is {contact.status}; not sending.", ""
    if st.email_paused and not test_to:
        return False, "Email sending is paused (Global settings). Nothing was sent.", ""
    if not (st.engine_url and st.engine_key):
        return False, "Connect the email engine (Global settings: Email engine URL + key).", ""
    if not snd.get("postal_address"):
        return False, "Set sender postal address in project Settings (legally required in commercial email).", ""
    opp = s.get(Opportunity, item.opportunity_id) if item.opportunity_id else None
    is_pr = bool(opp and (opp.kind or "").startswith("pr")) or bool((item.data or {}).get("pr"))
    company = biz.get("business_name") or project.name
    payload = {
        "client_ref": f"ci{item.id}" + (f"-test-{secrets.token_hex(4)}" if test_to else ""),
        "thread_key": None if test_to else f"contact{contact.id}",
        "pool": cfg["outreach"].get("engine_pr_pool" if is_pr else "engine_pool") or ("pr" if is_pr else "links"),
        "brand": _slug(project.domain) or _slug(project.name), "company": _slug(biz.get("legal_name") or company),
        "to": contact.email, "subject": item.title, "text": item.body.strip(),
        "site": opp.domain if opp else None, "footer": {"company": company, "address": snd["postal_address"]},
        "test": bool(test_to),
    }
    try:
        r = _engine("POST", "/v1/send", json=payload)
    except Exception as e:  # noqa: BLE001  engine down: wait, don't fail the email
        raise Deferred(f"email engine unreachable ({e})") from e
    if r.get("status") == "sent":
        if not test_to:
            contact.status, contact.last_contacted = "contacted", utcnow()
            from app import prcampaigns  # PR CRM timeline + campaign board
            prcampaigns.on_sent(s, item, contact)
        return True, f"Sent to {contact.email}" + (f" (from {r['from']})" if r.get("from") else ""), r.get("message_id", "")
    reason = r.get("reason", "")
    if r.get("status") == "deferred" or reason in ("no_mailbox_in_pool", "daily_limit"):
        raise Deferred(f"email engine: {reason}")
    if not test_to and reason.startswith("do_not_contact:"):
        contact.status = "bounced" if reason.endswith(":bounced") else "unsubscribed"
    return False, f"Blocked by email engine: {reason}" + (f" ({r['error']})" if r.get("error") else ""), ""


def apply_engine_events(s: Session) -> dict:
    """Replies / bounces / unsubscribes from the email engine -> contacts, reply labels and reply drafts."""
    from app import ai
    from app.models import AppSetting

    st = get_settings()
    out = {"replies": 0, "bounces": 0, "unsubscribes": 0}
    if not (st.engine_url and st.engine_key):
        return out
    row = s.get(AppSetting, "engine_cursor")
    if row is None:
        row = AppSetting(key="engine_cursor", value="0")
        s.add(row)
    after = int(row.value or 0)
    while True:
        d = _engine("GET", "/v1/events", params={"after": after, "limit": 200})
        from app import prcampaigns
        for ev in d["events"]:
            m = re.match(r"ci(\d+)$", ev.get("client_ref") or "")
            it = s.get(ContentItem, int(m.group(1))) if m else None
            c = s.get(Contact, it.contact_id) if it and it.contact_id else None
            if c is None:
                continue
            data = ev.get("data") or {}
            if ev["type"] == "bounce":
                if data.get("hard", True):
                    c.status = "bounced"
                    prcampaigns.on_event(s, it, c, "bounce")
                out["bounces"] += 1
            elif ev["type"] in ("unsubscribe", "complaint"):
                c.status = "unsubscribed"
                prcampaigns.on_event(s, it, c, "unsubscribe")
                out["unsubscribes"] += 1
            elif ev["type"] == "reply":
                project = s.get(Project, it.project_id)
                c.status = "replied"
                sender = project_cfg(project)["sender"].get("name") or project.name
                subject = data.get("subject") or ""
                res = ai.classify_reply(project.name, project.domain, subject, data.get("snippet") or "", sender)
                c.data = {**(c.data or {}), "last_reply": res.get("summary", ""), "label": res.get("label", "")}
                prcampaigns.on_event(s, it, c, "reply", res.get("summary", ""), res.get("label", ""),
                                     snippet=(data.get("snippet") or "")[:1000], subject=subject)
                if res.get("label") == "link_placed" and c.opportunity_id:
                    s.get(Opportunity, c.opportunity_id).status = "done"
                if res.get("draft_reply"):
                    s.add(ContentItem(project_id=project.id, opportunity_id=c.opportunity_id, contact_id=c.id,
                                      channel="outreach_email", content_type="reply", title="Re: " + subject.removeprefix("Re: "),
                                      body=res["draft_reply"], data={"notes": f"{res.get('label')}: {res.get('summary')}"}))
                out["replies"] += 1
        after = d["next"]
        row.value = str(after)
        if len(d["events"]) < 200:
            break
    return out


def due_followups(s: Session, project: Project) -> list[ContentItem]:
    cfg = project_cfg(project)
    ramp = cfg["limits"]["email_ramp"]
    from app.models import PRCampaign
    camps = {c.id: c for c in s.scalars(select(PRCampaign).where(PRCampaign.project_id == project.id))}
    if not ramp.get("followups") and not camps:
        return []
    cutoff = utcnow() - timedelta(days=min([ramp.get("followup_days", 5)] + [(c.settings or {}).get("followup_days", 4) for c in camps.values()]))
    out = []
    for it in s.scalars(select(ContentItem).where(ContentItem.project_id == project.id, ContentItem.channel.in_(("email", "outreach_email")),
                        ContentItem.status == "published", ContentItem.updated_at <= cutoff)):
        d = it.data or {}
        camp = camps.get(d.get("campaign_id"))
        if camp:  # PR campaigns carry their own sequence; paused/done campaigns stop following up
            cs = camp.settings or {}
            upd = it.updated_at if it.updated_at.tzinfo else it.updated_at.replace(tzinfo=timezone.utc)
            if camp.status != "active" or upd > utcnow() - timedelta(days=cs.get("followup_days", 4)):
                continue
            max_steps = cs.get("followups", 2)
        else:
            max_steps = ramp.get("followups", 0)
        if d.get("step", 1) > max_steps or d.get("followed_up"):
            continue
        c = s.get(Contact, it.contact_id) if it.contact_id else None
        if c and c.status == "contacted":
            out.append(it)
    return out


# ------------------------------------------------------------------ inbox
def _body(msg) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                return (part.get_payload(decode=True) or b"").decode(errors="replace")
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                return BeautifulSoup((part.get_payload(decode=True) or b"").decode(errors="replace"), "html.parser").get_text(" ")
        return ""
    return (msg.get_payload(decode=True) or b"").decode(errors="replace")


def read_inbox(account: PlatformAccount, wanted, days: int = 14, skip_ids: set | None = None) -> list[dict]:
    """Read-only: never changes read/unread flags (it may be a person's real inbox).

    Headers are peeked first; full bodies are fetched only for senders `wanted(from_addr)` accepts
    (known contacts, journalist-request services). `skip_ids` = Message-IDs already processed.
    """
    creds = json.loads(decrypt(account.secret) or "{}")
    host = (account.data or {}).get("host") or "imap.gmail.com"
    m = imaplib.IMAP4_SSL(host, 993, timeout=30)
    m.login(creds.get("username", ""), creds.get("password", ""))
    m.select("INBOX", readonly=True)
    since = (utcnow() - timedelta(days=days)).strftime("%d-%b-%Y")
    _, ids = m.search(None, f'(SINCE "{since}")')
    out = []
    for i in (ids[0].split() if ids and ids[0] else [])[-300:]:
        _, data = m.fetch(i, "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT MESSAGE-ID)])")
        head = email.message_from_bytes(data[0][1])
        sender, mid = parseaddr(head.get("From", ""))[1].lower(), head.get("Message-ID", "").strip()
        if (skip_ids and mid in skip_ids) or not wanted(sender):
            continue
        _, data = m.fetch(i, "(BODY.PEEK[])")
        msg = email.message_from_bytes(data[0][1])
        out.append({"from": sender, "subject": str(msg.get("Subject", "")), "body": _body(msg)[:6000],
                    "message_id": mid})
    m.logout()
    return out


EMAIL_RE = re.compile(r"[^@\s,;<>]+@[^@\s,;<>]+\.[a-z]{2,}", re.I)


def import_contacts_csv(s: Session, project: Project, text: str, create_opps: bool = True, max_rows: int = 20000) -> dict:
    """Bulk-add contacts from a CSV (or one email per line).

    Columns (any subset, any order, case-insensitive): email, name / first_name + last_name, website / url / domain,
    outlet / publication, notes. Each contact is linked to the opportunity for the same site (matched by root domain)
    so Opportunities and Outreach stay in sync. Sites with no opportunity get one (kind 'outreach_list') when
    create_opps is on, so you can Draft from either tab.
    """
    import csv
    import io
    import secrets as _s

    from app.classify import domain_of, root_domain
    from app.models import Opportunity

    text = text.lstrip("\ufeff")
    first = text.splitlines()[0] if text.strip() else ""
    has_header = "@" not in first
    rows = csv.DictReader(io.StringIO(text)) if has_header else ({"email": ln} for ln in text.splitlines())
    opps = {}
    for o in s.scalars(select(Opportunity).where(Opportunity.project_id == project.id,
                                                 Opportunity.status != "rejected").order_by(Opportunity.score)):
        if o.domain:
            opps[root_domain(domain_of(o.domain))] = o  # highest score wins (ordered ascending)
    existing = {e.lower() for e in s.scalars(select(Contact.email).where(Contact.project_id == project.id))}
    out = {"added": 0, "linked": 0, "new_opportunities": 0, "duplicates": 0, "invalid": 0}
    for i, row in enumerate(rows):
        if i >= max_rows:
            break
        low = {(k or "").strip().lower().replace(" ", "_"): (v or "").strip() for k, v in row.items() if k}
        m = EMAIL_RE.search(low.get("email") or low.get("email_address") or low.get("e-mail") or "")
        if not m:
            out["invalid"] += 1
            continue
        e = m.group(0).lower()
        if e in existing:
            out["duplicates"] += 1
            continue
        existing.add(e)
        name = low.get("name") or " ".join(x for x in (low.get("first_name", ""), low.get("last_name", "")) if x)
        site = low.get("website") or low.get("url") or low.get("domain") or low.get("site") or ""
        host = domain_of(site) if site else e.split("@")[1]
        rd = root_domain(host)
        opp = opps.get(rd)
        if opp is None and create_opps and site:
            opp = Opportunity(project_id=project.id, kind="outreach_list", key=rd, domain=host,
                              url=site if "://" in site else f"https://{host}", score=50,
                              title=low.get("outlet") or low.get("publication") or host,
                              reason=low.get("notes", "")[:500] or "Imported contact list", data={"source": "import"})
            s.add(opp)
            s.flush()
            opps[rd] = opp
            out["new_opportunities"] += 1
        s.add(Contact(project_id=project.id, email=e, name=name[:200], domain=host, source="import",
                      opportunity_id=opp.id if opp else None, unsub_token=_s.token_urlsafe(24),
                      data={"outlet": low.get("outlet") or low.get("publication", ""), "notes": low.get("notes", "")[:500]}))
        out["added"] += 1
        out["linked"] += 1 if opp else 0
    return out
