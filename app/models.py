"""Data model.

Design notes (for upgrades):
- Everything hangs off Project -> multi-client / multi-brand isolation.
- Opportunity is deliberately generic: `kind` covers links (self_publish, link_gap,
  broken, mention, resource), PR (pr_request, gift_guide) and marketing (creator,
  community, directory, marketplace). New kinds need no schema change; extra fields go
  in `data` (JSON).
- `data`/`settings` JSON columns are the escape hatch for new features before they
  deserve real columns.
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class User(TimestampMixin, Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(200), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    role: Mapped[str] = mapped_column(String(20), default="builder")  # client | builder | manager | admin
    password_hash: Mapped[str] = mapped_column(String(200), default="")
    totp_secret: Mapped[str] = mapped_column(Text, default="")  # encrypted; empty = 2FA off
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_login: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    memberships: Mapped[list[ProjectMember]] = relationship(back_populates="user", cascade="all, delete-orphan",
                                                            lazy="selectin")


class ProjectMember(Base):
    """Which projects a builder/client can see. Managers and admins see all projects."""

    __tablename__ = "project_members"
    __table_args__ = (UniqueConstraint("user_id", "project_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)

    user: Mapped[User] = relationship(back_populates="memberships")


class Project(TimestampMixin, Base):
    __tablename__ = "projects"
    id: Mapped[int] = mapped_column(primary_key=True)
    client: Mapped[str] = mapped_column(String(200), default="")
    name: Mapped[str] = mapped_column(String(200))
    domain: Mapped[str] = mapped_column(String(255), index=True)
    # launch = new site (self-publish + creators + launch playbook first)
    # growth = established (link gap, PR, broken links, scale)
    stage: Mapped[str] = mapped_column(String(20), default="launch")
    type: Mapped[str] = mapped_column(String(20), default="ecommerce")  # ecommerce | affiliate | local | saas
    niche: Mapped[str] = mapped_column(String(200), default="")
    shop_platform: Mapped[str] = mapped_column(String(50), default="")  # shopify, woocommerce, ...
    brand_voice: Mapped[dict] = mapped_column(JSON, default=dict)
    settings: Mapped[dict] = mapped_column(JSON, default=dict)  # overrides on top of config.DEFAULTS
    # Set when discovery needs a human (e.g. new site with no competitor data).
    needs_input: Mapped[str] = mapped_column(Text, default="")

    competitors: Mapped[list[Competitor]] = relationship(back_populates="project", cascade="all, delete-orphan")


class Competitor(TimestampMixin, Base):
    __tablename__ = "competitors"
    __table_args__ = (UniqueConstraint("project_id", "domain"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    domain: Mapped[str] = mapped_column(String(255))
    source: Mapped[str] = mapped_column(String(30), default="manual")  # manual | ahrefs | dataforseo | serp
    confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    domain_rating: Mapped[float | None] = mapped_column(Float, nullable=True)
    refdomains: Mapped[int | None] = mapped_column(Integer, nullable=True)
    traffic: Mapped[int | None] = mapped_column(Integer, nullable=True)
    backlinks_pulled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)

    project: Mapped[Project] = relationship(back_populates="competitors")


class Backlink(TimestampMixin, Base):
    """A raw link pointing at a competitor (or at us), as reported by a provider."""

    __tablename__ = "backlinks"
    __table_args__ = (UniqueConstraint("competitor_id", "source_url", "target_url"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    competitor_id: Mapped[int | None] = mapped_column(ForeignKey("competitors.id", ondelete="CASCADE"), index=True)
    source_url: Mapped[str] = mapped_column(Text)
    source_domain: Mapped[str] = mapped_column(String(255), index=True)
    target_url: Mapped[str] = mapped_column(Text, default="")
    anchor: Mapped[str] = mapped_column(Text, default="")
    title: Mapped[str] = mapped_column(Text, default="")
    dofollow: Mapped[bool] = mapped_column(Boolean, default=True)
    domain_rating: Mapped[float] = mapped_column(Float, default=0)
    traffic: Mapped[int] = mapped_column(Integer, default=0)
    page_type: Mapped[str] = mapped_column(String(255), default="")
    is_spam: Mapped[bool] = mapped_column(Boolean, default=False)
    first_seen: Mapped[str] = mapped_column(String(40), default="")
    # classification (app/classify.py)
    platform: Mapped[str] = mapped_column(String(80), default="")
    category: Mapped[str] = mapped_column(String(40), default="")  # blog_platform, qa, social, ...
    subtype: Mapped[str] = mapped_column(String(40), default="")  # gift_guide, review_giveaway, charity, ...
    acquisition: Mapped[str] = mapped_column(String(30), default="")  # self_publish | outreach | pr | skip
    provider: Mapped[str] = mapped_column(String(30), default="")


class Opportunity(TimestampMixin, Base):
    __tablename__ = "opportunities"
    __table_args__ = (UniqueConstraint("project_id", "kind", "key"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(40), index=True)
    key: Mapped[str] = mapped_column(String(255))  # dedupe key, e.g. platform name or domain
    title: Mapped[str] = mapped_column(Text, default="")
    domain: Mapped[str] = mapped_column(String(255), default="")
    url: Mapped[str] = mapped_column(Text, default="")
    platform: Mapped[str] = mapped_column(String(80), default="")
    score: Mapped[float] = mapped_column(Float, default=0, index=True)
    competitors_count: Mapped[int] = mapped_column(Integer, default=0)
    # new -> approved -> in_progress -> done | rejected | snoozed
    status: Mapped[str] = mapped_column(String(20), default="new", index=True)
    reason: Mapped[str] = mapped_column(Text, default="")  # why it scored / why rejected
    assigned_to: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)


class ContentItem(TimestampMixin, Base):
    """Anything we publish or send: article, answer, pin, social post, pitch email."""

    __tablename__ = "content_items"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    opportunity_id: Mapped[int | None] = mapped_column(ForeignKey("opportunities.id", ondelete="SET NULL"))
    task_id: Mapped[int | None] = mapped_column(ForeignKey("tasks.id", ondelete="SET NULL"))
    contact_id: Mapped[int | None] = mapped_column(ForeignKey("contacts.id", ondelete="SET NULL"), nullable=True)
    channel: Mapped[str] = mapped_column(String(50), index=True)
    content_type: Mapped[str] = mapped_column(String(40), default="post")
    title: Mapped[str] = mapped_column(Text, default="")
    body: Mapped[str] = mapped_column(Text, default="")
    target_url: Mapped[str] = mapped_column(Text, default="")  # page on our site we link to
    # draft -> pending_approval -> approved -> scheduled -> published | rejected | failed
    status: Mapped[str] = mapped_column(String(20), default="pending_approval", index=True)
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    published_url: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    approved_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    published_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)


class Contact(TimestampMixin, Base):
    """Editor / blogger / journalist we may email. Status gates every send (unsubscribed = never again)."""

    __tablename__ = "contacts"
    __table_args__ = (UniqueConstraint("project_id", "email"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    opportunity_id: Mapped[int | None] = mapped_column(ForeignKey("opportunities.id", ondelete="SET NULL"), nullable=True)
    email: Mapped[str] = mapped_column(String(255))
    name: Mapped[str] = mapped_column(String(200), default="")
    domain: Mapped[str] = mapped_column(String(255), default="", index=True)
    source: Mapped[str] = mapped_column(String(30), default="page")  # page | hunter | manual | inbox
    # new | contacted | replied | bounced | unsubscribed
    status: Mapped[str] = mapped_column(String(20), default="new", index=True)
    unsub_token: Mapped[str] = mapped_column(String(64), default="", index=True)
    last_contacted: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)


class PlatformAccount(TimestampMixin, Base):
    __tablename__ = "platform_accounts"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    platform: Mapped[str] = mapped_column(String(50))
    persona: Mapped[str] = mapped_column(String(30), default="brand")  # brand | founder | network (shareable link profile)
    handle: Mapped[str] = mapped_column(String(200), default="")
    secret: Mapped[str] = mapped_column(Text, default="")  # encrypted JSON (tokens / passwords)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)


class Task(TimestampMixin, Base):
    """A playbook step. owner: auto (tool does it), approve (tool drafts, human OKs), human."""

    __tablename__ = "tasks"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    playbook: Mapped[str] = mapped_column(String(60), index=True)
    module: Mapped[str] = mapped_column(String(40), default="")  # links, social, creators, pr, store, ads, email
    day: Mapped[int] = mapped_column(Integer, default=0)
    title: Mapped[str] = mapped_column(Text)
    detail: Mapped[str] = mapped_column(Text, default="")
    owner: Mapped[str] = mapped_column(String(20), default="approve")
    status: Mapped[str] = mapped_column(String(20), default="todo", index=True)  # todo | doing | done | skipped
    assigned_to: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)


class EarnedLink(TimestampMixin, Base):
    __tablename__ = "earned_links"
    __table_args__ = (UniqueConstraint("project_id", "source_url"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    source_url: Mapped[str] = mapped_column(Text)
    target_url: Mapped[str] = mapped_column(Text, default="")
    kind: Mapped[str] = mapped_column(String(40), default="")  # mirrors Opportunity.kind
    dofollow: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="live")  # live | lost | pending
    last_checked: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    content_item_id: Mapped[int | None] = mapped_column(ForeignKey("content_items.id", ondelete="SET NULL"))
    credited_to: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    score: Mapped[float | None] = mapped_column(Float, nullable=True)  # 0-100 link quality (app/linkaudit.py)
    anchor: Mapped[str | None] = mapped_column(Text, nullable=True)
    audit: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class Job(TimestampMixin, Base):
    """DB-backed job queue. TODO(upgrade): swap for Redis/arq if volume demands it."""

    __tablename__ = "jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    type: Mapped[str] = mapped_column(String(60), index=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)  # queued|running|done|failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    error: Mapped[str] = mapped_column(Text, default="")
    result: Mapped[dict] = mapped_column(JSON, default=dict)


class Event(Base):
    """Activity feed + alerts for the dashboard and digests."""

    __tablename__ = "events"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    level: Mapped[str] = mapped_column(String(10), default="info")  # info | win | warn | action | audit
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    message: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)


class ApiUsage(Base):
    __tablename__ = "api_usage"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    provider: Mapped[str] = mapped_column(String(30), index=True)
    endpoint: Mapped[str] = mapped_column(String(120), default="")
    units: Mapped[float] = mapped_column(Float, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class AppSetting(Base):
    """Global settings edited in the UI. Secrets are encrypted (app/security.py)."""

    __tablename__ = "app_settings"
    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class ActionLog(Base):
    """One row per rate-limited action (post, email, comment) -> app/limits.py counts these."""

    __tablename__ = "action_log"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(Integer, index=True)
    channel: Mapped[str] = mapped_column(String(50), index=True)
    account_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class LearnedSite(TimestampMixin, Base):
    """Cross-project launch-site knowledge (app/learning.py). Domain-level stats only: never content or accounts,
    so what one client's project proves (live link, dofollow, niche fit) can seed the next similar project."""

    __tablename__ = "learned_sites"
    domain: Mapped[str] = mapped_column(String(255), primary_key=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    url: Mapped[str] = mapped_column(Text, default="")
    tier: Mapped[str] = mapped_column(String(30), default="niche")  # launch tier or niche
    kind: Mapped[str] = mapped_column(String(30), default="")  # profile | forum | ugc_blog | directory | ...
    types: Mapped[list] = mapped_column(JSON, default=list)  # project types it worked for
    niche_terms: Mapped[list] = mapped_column(JSON, default=list)  # niche words of the projects that used it
    projects: Mapped[int] = mapped_column(Integer, default=0)  # projects that had it as an opportunity
    wins: Mapped[int] = mapped_column(Integer, default=0)  # projects that completed it / got a live link
    rejects: Mapped[int] = mapped_column(Integer, default=0)
    live_links: Mapped[int] = mapped_column(Integer, default=0)
    dofollow_links: Mapped[int] = mapped_column(Integer, default=0)
    avg_link_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    score: Mapped[float] = mapped_column(Float, default=0, index=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)


class IndexTask(TimestampMixin, Base):
    """One batch of URLs sent to one indexing service (app/indexers.py)."""

    __tablename__ = "index_tasks"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    provider: Mapped[str] = mapped_column(String(40), index=True)
    task_id: Mapped[str] = mapped_column(String(80), default="")
    urls: Mapped[list] = mapped_column(JSON, default=list)
    submitted: Mapped[int] = mapped_column(Integer, default=0)
    indexed: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20), default="submitted", index=True)  # submitted|processing|done|failed
    error: Mapped[str] = mapped_column(Text, default="")
    report: Mapped[dict] = mapped_column(JSON, default=dict)  # {"indexed": [...], "unindexed": [...]}
    data: Mapped[dict] = mapped_column(JSON, default=dict)


class ContentDoc(Base):
    """Content section knowledge per project (from Content Agent): brand, evidence, linkmap, keywords, media, formats,
    rejected. These are the ONLY sources the writer may use for voice, claims, links and images."""

    __tablename__ = "content_docs"
    __table_args__ = (UniqueConstraint("project_id", "name"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(40))  # brand | evidence | linkmap | keywords | media | formats | rejected
    body: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Headline(Base):
    """A pitched article idea. Human approves/rejects (with a reason that feeds the next batch); approved -> drafted."""

    __tablename__ = "content_headlines"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    batch: Mapped[str] = mapped_column(String(10), index=True)  # YYYY-MM-DD the batch was pitched
    title: Mapped[str] = mapped_column(Text, default="")
    # pitched | approved | drafting | drafted | failed | rejected
    status: Mapped[str] = mapped_column(String(20), default="pitched", index=True)
    reason: Mapped[str] = mapped_column(Text, default="")  # why rejected (fed back into the next batch)
    data: Mapped[dict] = mapped_column(JSON, default=dict)  # type, refresh_url, keyword, volume, kd, cluster, angle, ...
    content_item_id: Mapped[int | None] = mapped_column(ForeignKey("content_items.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class TrafficItem(Base):
    """A Reddit thread / Quora question worth answering, with a drafted reply (Traffic section)."""

    __tablename__ = "traffic_items"
    __table_args__ = (UniqueConstraint("project_id", "thread_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    thread_id: Mapped[str] = mapped_column(String(120))  # reddit_<id> | quora_<slug>
    source: Mapped[str] = mapped_column(String(20), default="reddit")
    sub: Mapped[str] = mapped_column(String(80), default="")
    title: Mapped[str] = mapped_column(Text, default="")
    body: Mapped[str] = mapped_column(Text, default="")
    url: Mapped[str] = mapped_column(Text, default="")
    category: Mapped[str] = mapped_column(String(60), default="")
    page: Mapped[str] = mapped_column(Text, default="")  # our page to link (path)
    why: Mapped[str] = mapped_column(Text, default="")
    with_link: Mapped[bool] = mapped_column(Boolean, default=False)
    draft: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)  # pending | posted | skipped
    by: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class TrafficSeen(Base):
    """Threads already looked at per project (never scored twice). Pruned after 14 days."""

    __tablename__ = "traffic_seen"
    __table_args__ = (UniqueConstraint("project_id", "thread_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    thread_id: Mapped[str] = mapped_column(String(120))
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class PRStory(Base):
    """Something worth telling journalists: data study, linkable asset, reactive comment, announcement."""

    __tablename__ = "pr_stories"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(20), default="data")  # data | asset | reactive | announcement
    title: Mapped[str] = mapped_column(Text, default="")
    angle: Mapped[str] = mapped_column(Text, default="")
    facts: Mapped[str] = mapped_column(Text, default="")
    asset_url: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="active", index=True)  # idea | active | archived
    data: Mapped[dict] = mapped_column(JSON, default=dict)  # factory: app, beats, why_now, press_release, landing_html
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ---------------- PR CRM (shared media database + per-project relationships) ----------------
class PROutlet(TimestampMixin, Base):
    __tablename__ = "pr_outlets"
    id: Mapped[int] = mapped_column(primary_key=True)
    domain: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(200), default="")
    kind: Mapped[str] = mapped_column(String(30), default="")  # news | magazine | blog | trade | podcast | tv
    country: Mapped[str] = mapped_column(String(8), default="", index=True)
    dr: Mapped[float | None] = mapped_column(Float, nullable=True, index=True)
    rank: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)  # Tranco global rank (1 = biggest site)
    traffic: Mapped[int | None] = mapped_column(Integer, nullable=True)
    beats: Mapped[list] = mapped_column(JSON, default=list)
    data: Mapped[dict] = mapped_column(JSON, default=dict)


class PRJournalist(TimestampMixin, Base):
    """One person across all projects. emails = [{email, status, source}], first valid one is primary."""

    __tablename__ = "pr_journalists"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200), default="", index=True)
    email: Mapped[str] = mapped_column(String(255), default="", index=True)  # primary
    email_status: Mapped[str] = mapped_column(String(20), default="unknown")  # valid | risky | invalid | unknown
    emails: Mapped[list] = mapped_column(JSON, default=list)
    outlet_id: Mapped[int | None] = mapped_column(ForeignKey("pr_outlets.id", ondelete="SET NULL"), nullable=True, index=True)
    role: Mapped[str] = mapped_column(String(120), default="")
    beats: Mapped[list] = mapped_column(JSON, default=list)
    tags: Mapped[list] = mapped_column(JSON, default=list)
    country: Mapped[str] = mapped_column(String(8), default="", index=True)
    twitter: Mapped[str] = mapped_column(String(200), default="")
    linkedin: Mapped[str] = mapped_column(String(300), default="")
    website: Mapped[str] = mapped_column(String(300), default="")
    articles: Mapped[list] = mapped_column(JSON, default=list)  # [{title, url, date}] newest first
    do_not_contact: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    last_contacted: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    source: Mapped[str] = mapped_column(String(40), default="")
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    outlet = relationship("PROutlet", lazy="joined")


PR_STAGES = ["to_pitch", "pitched", "opened", "replied", "interested", "covered", "declined"]


class PRRelation(TimestampMixin, Base):
    """A journalist inside one project: pipeline stage, fit score, owner, notes."""

    __tablename__ = "pr_relations"
    __table_args__ = (UniqueConstraint("project_id", "journalist_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    journalist_id: Mapped[int] = mapped_column(ForeignKey("pr_journalists.id", ondelete="CASCADE"), index=True)
    stage: Mapped[str] = mapped_column(String(20), default="to_pitch", index=True)
    score: Mapped[float | None] = mapped_column(Float, nullable=True)  # AI fit 0-100
    score_reason: Mapped[str] = mapped_column(Text, default="")
    owner_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    last_activity: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    warm: Mapped[bool] = mapped_column(Boolean, default=False, index=True)  # has covered us: nurture tier
    data: Mapped[dict] = mapped_column(JSON, default=dict)


class PRActivity(Base):
    """Timeline: email_out | reply | note | coverage | stage | import."""

    __tablename__ = "pr_activity"
    id: Mapped[int] = mapped_column(primary_key=True)
    journalist_id: Mapped[int] = mapped_column(ForeignKey("pr_journalists.id", ondelete="CASCADE"), index=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=True, index=True)
    kind: Mapped[str] = mapped_column(String(20), index=True)
    summary: Mapped[str] = mapped_column(Text, default="")
    url: Mapped[str] = mapped_column(Text, default="")
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class PRList(TimestampMixin, Base):
    """static = hand-picked members; smart = saved filter, members computed live."""

    __tablename__ = "pr_lists"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=True, index=True)
    name: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(10), default="static")
    filters: Mapped[dict] = mapped_column(JSON, default=dict)


class PRListMember(Base):
    __tablename__ = "pr_list_members"
    __table_args__ = (UniqueConstraint("list_id", "journalist_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    list_id: Mapped[int] = mapped_column(ForeignKey("pr_lists.id", ondelete="CASCADE"), index=True)
    journalist_id: Mapped[int] = mapped_column(ForeignKey("pr_journalists.id", ondelete="CASCADE"), index=True)


class PRCampaign(TimestampMixin, Base):
    __tablename__ = "pr_campaigns"
    id: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[int] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    story_id: Mapped[int | None] = mapped_column(ForeignKey("pr_stories.id", ondelete="SET NULL"), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="active", index=True)  # active | paused | done
    settings: Mapped[dict] = mapped_column(JSON, default=dict)  # followups, followup_days, auto_approve, goal
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), nullable=True)


class PRCampaignMember(TimestampMixin, Base):
    __tablename__ = "pr_campaign_members"
    __table_args__ = (UniqueConstraint("campaign_id", "journalist_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    campaign_id: Mapped[int] = mapped_column(ForeignKey("pr_campaigns.id", ondelete="CASCADE"), index=True)
    journalist_id: Mapped[int] = mapped_column(ForeignKey("pr_journalists.id", ondelete="CASCADE"), index=True)
    contact_id: Mapped[int | None] = mapped_column(ForeignKey("contacts.id", ondelete="SET NULL"), nullable=True)
    stage: Mapped[str] = mapped_column(String(20), default="to_pitch", index=True)
    score: Mapped[float | None] = mapped_column(Float, nullable=True)
    score_reason: Mapped[str] = mapped_column(Text, default="")
    content_id: Mapped[int | None] = mapped_column(ForeignKey("content_items.id", ondelete="SET NULL"), nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    journalist = relationship("PRJournalist", lazy="joined")


class PRHarvestSeen(Base):
    """Article URLs the journalist harvester already opened (sha1 of the URL), so each is fetched once."""

    __tablename__ = "pr_harvest_seen"
    key: Mapped[str] = mapped_column(String(40), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
