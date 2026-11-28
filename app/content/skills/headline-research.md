---
name: headline-research
description: Research and pitch a batch of blog headlines for a content-agent client, complete with keyword, intent, angle, and planned internal links. Use this whenever a client is due for their cadence batch, whenever someone asks "what should we write for <client> this week/month", when run_headlines.py flags a client as due, or when a previous batch was rejected and needs replacing. Always use this instead of brainstorming titles freehand — the batch must be checked against published.csv and linkmap.md first.
---

# Headline Research

Brainstorming isn't research. A headline earns its place in the batch by
surviving four checks against real data, not by sounding good.

## keywords.md is required

**If `keywords.md` is empty or still the template, stop and run
`keyword-research` first.** Headlines picked without it come from inspecting
SERPs, which is guessing — you will pick plausible topics that nobody searches
and miss low-difficulty commercial terms sitting in plain sight.

The one exception is an explicit instruction from the human to proceed without
it. Say clearly in the batch that the pitches are unresearched.

## Every pitch names its keyword row

Each headline must map to a specific row in `keywords.md` — keyword, volume,
difficulty, current position. If you cannot point at the row, the headline
does not go in the batch. "This seems like a good topic" is not a reason.

Order the batch by the priority score in `keywords.md`, not by what is
interesting to write.

## Load first, always

Before generating anything, read:

| File | What you're looking for |
|---|---|
| `keywords.md` | **the ranked target list — pitches come from here** |
| `brand.md` | voice, audience, stance, banned phrases |
| `keywords.md` | target clusters and their priority |
| `published.csv` | everything already live — the dedupe set |
| `linkmap.md` | which collections need internal links |
| `evidence.md` | what you can actually say with authority |
| `pipeline/rejected.md` | what the human killed, and why |

That last file is the one people skip. Read it every time. If the human killed
three "beginner guide" angles in a row, stop pitching beginner guides.

## Research

Search for each candidate topic. You're establishing three things:

1. **What already ranks** — and whether the client can realistically beat it.
   If page one is Sweetwater, Reddit, and two manufacturers, a thin 1,500-word
   post is not going to move. Say so and pick a different angle.
2. **Where the gap is** — the question everyone in the SERP answers badly or
   not at all. That gap *is* the angle. If there's no gap, there's no post.
3. **Intent** — informational, commercial investigation, or transactional.
   Match it honestly. Wrapping a buying-guide intent in a how-to headline
   just means the post satisfies nobody.

## The refresh check

Before pitching a new post, check `published.csv` for anything on an adjacent
keyword. Updating a post that already has authority usually beats publishing a
new one, and a new post on an overlapping term actively hurts the old one.

Per `config.yml`, roughly one slot in four should be a refresh proposal rather
than a new piece. Mark these clearly — they route differently downstream
(update_draft, not create_draft).

## Output

Pitch `cadence.count + overpitch` candidates. Over-delivering is the point:
a batch of exactly two isn't a choice, it's an assignment.

Write to `clients/<slug>/pipeline/headlines-YYYY-MM-DD.md`:

```markdown
# <Client> — headline batch, <date>
Quota this window: 2 · Pitched: 5

## 1. <Headline as it would publish>
- **Type:** new | refresh of <url>
- **Primary keyword:** <kw> — vol <n>, KD <n>, CPC <n>, currently <pos or unranked>
- **Cluster:** <which cluster in keywords.md, and its priority>
- **Intent:** informational | commercial | transactional
- **Angle:** one sentence — the gap in the SERP this fills
- **Why it wins:** what page one is missing, specifically
- **Evidence available:** which lines in evidence.md support this
- **Internal links:** 3–5 URLs from linkmap.md
- **Words:** <n>
- **Confidence:** high | medium | speculative

## 2. ...
```

Then stop and wait. Do not write drafts.

## When the human responds

They'll approve some and kill others. For every kill, append to
`pipeline/rejected.md`:

```markdown
- 2026-07-27 · "<headline>" · reason: <their words, or your best read of them>
```

Log the reason even when they don't give one — write your inference and mark
it as such. This file is the only mechanism by which batch six is better than
batch one. Without it the agent pitches the same rejected angle forever.

Move approved items to `pipeline/approved/<slug>.md` with the full spec block
intact. `run_drafts.py` picks them up from there.

## Quality bar

Every headline must clear all of these. If it doesn't, don't pitch it and
don't pad the batch to hit the number — a short honest batch beats a padded one.

- It maps to a row in `keywords.md` with real volume
- Difficulty is achievable — KD over 60 needs links, not a blog post
- A real person would type something close to this into Google
- The client can speak to it with actual authority (check `evidence.md`)
- It isn't already covered in `published.csv`
- It has somewhere to link internally
- It sounds like the client, not like a content agency
