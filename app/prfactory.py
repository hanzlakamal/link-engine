"""Data-story factory: App Promoter audit aggregates -> AI angles (numbers checked) -> press release + landing page -> campaign."""
from __future__ import annotations

import json
import re

import httpx
from sqlalchemy.orm import Session

from app.models import PRStory, Project


def _get(path: str):
    from app.config import get_settings
    st = get_settings()
    r = httpx.get(st.outbound_url.rstrip("/") + path, headers={"x-platform-token": st.outbound_token}, timeout=60)
    if r.status_code != 200:
        raise RuntimeError(f"App Promoter {path}: {r.status_code} {r.text[:150]}")
    return r.json()


def apps() -> list[dict]:
    return _get("/api/platform/datasets")


def dataset(app: str) -> dict:
    return _get(f"/api/platform/dataset/{app}")


def as_text(d: dict) -> str:
    """Compact fact table the AI may quote from (and nothing else)."""
    if d.get("text"):  # pre-rendered (search-demand studies)
        return d["text"]
    def st(x):
        return (f"{x['pct_true']}% yes" if "pct_true" in x else f"median {x['median']}, mean {x['mean']}, {x['pct_nonzero']}% above zero") + f" (n={x['n']})"
    out = [f"Dataset: {d['stores']} Shopify stores audited by the '{d['app']}' check, {d['period']['from']} to {d['period']['to']}.", d["sample_note"]]
    for m in d["metrics"]:
        if not m.get("overall"):
            continue
        out.append(f"\n{m['key']} ({m['kind']}): overall {st(m['overall'])}")
        for g, rows in m["by"].items():
            if rows:
                out.append(f"  by {g}: " + "; ".join(f"{r['group']} {st(r)}" for r in rows))
    for k, lst in (d.get("top_lists") or {}).items():
        out.append(f"\nMost common {k}: " + ", ".join(f"{x['name']} {x['pct_of_stores']}% of stores" for x in lst))
    return "\n".join(out)


NUM = re.compile(r"(?<![\w.])\d+(?:[.,]\d+)?")


def allowed_numbers(d: dict) -> set[str]:
    nums = set(NUM.findall(json.dumps(d)))
    out = set()
    for n in nums:
        n = n.replace(",", "")
        out.add(n)
        try:
            f = float(n)
            out.update({str(round(f)), f"{f:g}", str(round(f, 1))})
        except ValueError:
            pass
    return out


def fact_ok(fact: str, allowed: set[str]) -> bool:
    """Every number in a fact must come from the dataset (small counts 1-10 are allowed: 'one in three', 'top 5')."""
    for n in NUM.findall(fact):
        n = n.replace(",", "")
        if n in allowed or (n.isdigit() and int(n) <= 10) or re.fullmatch(r"20\d\d", n):
            continue
        return False
    return True


ANGLE_FIELDS = {"angles": {"headline": "str", "angle": "str", "facts": "list", "beats": "list", "why_now": "str"}}


def suggest_angles(s: Session, project: Project, app: str, n: int = 6, d: dict | None = None) -> list[PRStory]:
    from app import ai
    d = d or dataset(app)
    table = as_text(d)
    out = ai.complete_json(
        f"Brand pitching this: {project.name} ({project.domain}), niche: {project.niche or ''}.\n\nDATA (quote only these numbers):\n{table}\n\n"
        f"Suggest {n} different press angles.", ANGLE_FIELDS, max_tokens=6000,
        system="You are a digital PR strategist who gets data stories into national and trade press. Find the surprising, quotable "
               "contrasts in the data (one group vs another, a majority doing something risky, a big share missing something basic). "
               "headline: a headline a journalist would actually run, under 14 words. angle: why readers care, 2 sentences. facts: 3-6 "
               "one-line facts, each quoting numbers EXACTLY as they appear in the data, with the group and sample. Never invent numbers, "
               "never round differently, never generalise beyond 'Shopify stores in this dataset'. beats: 3-5 journalist beats that cover "
               "this (e.g. ecommerce, small business, privacy, accessibility, retail tech). why_now: one sentence on topical relevance.")
    allowed = allowed_numbers(d)
    made = []
    for a in out.get("angles", [])[:n]:
        facts = [f.strip() for f in a.get("facts", []) if f.strip() and fact_ok(f, allowed)]
        if len(facts) < 2:
            continue  # not enough verifiable facts: drop the angle rather than risk a wrong number in the press
        st = PRStory(project_id=project.id, kind="data", status="idea", title=(a.get("headline") or "")[:300], angle=a.get("angle", ""),
                     facts="\n".join(f"- {f}" for f in facts) + f"\nSample: {d['stores']} Shopify stores audited {d['period']['from']} to "
                     f"{d['period']['to']}. {d['sample_note']}" if d.get("app") not in ("search", "trends") else "\n".join(f"- {f}" for f in facts)
                     + (f"\nSource: Google Trends, last 12 months, {d['stores']} regions. " if d.get("app") == "trends" else f"\nSource: Google search volume via DataForSEO, {d['stores']} US states. ") + d["sample_note"],
                     data={"app": app, "table": as_text(d)[:20000], "beats": [b.lower() for b in a.get("beats", [])][:6], "why_now": a.get("why_now", ""),
                           "dropped_facts": len(a.get("facts", [])) - len(facts)})
        s.add(st)
        made.append(st)
    return made


BUILD_FIELDS = {"press_release": "str", "landing_title": "str", "landing_html": "str", "pitch_hook": "str"}


def build_story(s: Session, story: PRStory) -> PRStory:
    from app import ai, pr
    project = s.get(Project, story.project_id)
    prs = pr.settings(project)
    out = ai.complete_json(
        f"Brand: {project.name} ({project.domain}). Spokesperson: {prs.get('spokesperson') or ''}. Expertise: {prs.get('expertise') or ''}.\n"
        f"Headline: {story.title}\nAngle: {story.angle}\nFacts (use only these numbers):\n{story.facts}", BUILD_FIELDS, max_tokens=8000,
        system="Write (1) press_release: a 300-450 word press release, plain text: headline, dateline-free intro with the top number, 3-5 "
               "key findings as short paragraphs, one 2-3 sentence quote from the spokesperson, a 'Methodology' paragraph stating the "
               "sample honestly, and 'About' one line. (2) landing_title and landing_html: a clean embeddable HTML section (h2, p, ul, a "
               "simple table of the key numbers, methodology, 'Free to use with a link to this page' note) for the brand's site that "
               "journalists can cite; no scripts, no styles beyond basic tags. (3) pitch_hook: one sentence a pitch can open its data "
               "paragraph with. Use ONLY the given numbers.")
    story.data = {**(story.data or {}), **{k: out.get(k, "") for k in BUILD_FIELDS}}
    story.status = "active"
    return story
