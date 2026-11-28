---
name: keyword-research
description: Build or refresh a client's ranked keyword map from Ahrefs data — volume, difficulty, intent, and current position — and write it to keywords.md. Use this when onboarding a client, when keywords.md is empty or a template, when a quarter has passed since the last refresh, or whenever someone asks what a client should target. Always run this before headline-research on a client whose keywords.md is unfilled; headlines picked without it are guesses.
---

# Keyword Research

`keywords.md` is the spine of a client's content programme. Headlines come from
it, refresh priorities come from it, and reporting is measured against it.
Without it the agent is choosing topics by inspecting SERPs, which is informed
guessing dressed as strategy.

## Ahrefs costs real units

Roughly 24 units per row returned. A 40-row pull is ~960 units. Be deliberate:
pull once, filter server-side with `where`, and write the results to disk so
nobody re-queries the same thing next week. Never loop a query to explore.

## Method

### 1. What do they already rank for?

```
site-explorer-organic-keywords
  target: <domain>          mode: subdomains
  date: <first of this month>
  select: keyword,volume,keyword_difficulty,best_position,best_position_url,cpc
  where: best_position between 4 and 30
  order_by: volume:desc
```

Positions 4–30 is the striking distance band — real demand already reaching
the site, not yet converting. Top 3 are already won; below 30 needs more than
content.

**Read the `best_position_url` column carefully.** If most keywords resolve to
one URL, that site has a single-page dependency, and it's usually an accident
rather than a strategy. Say so plainly — it's the most important thing you can
tell the client.

### 2. Separate traffic from revenue

Volume is not value. For each cluster ask: **would someone searching this buy
what the client sells?**

- High volume, no purchase intent → informational. Might build authority.
  Might just be a vanity number. Don't build a content programme on it.
- Any volume, clear purchase intent → this is the programme.
- `cpc` is the honest signal. Advertisers bid on terms that convert. A $65 CPC
  on a 6,700-volume keyword is worth more than a $2 CPC on 575,000.

### 3. Find the low-difficulty commercial terms

This is where the wins are. Take the client's product attributes — colours,
materials, sizes, use cases — and cross them with category nouns:

```
keywords-explorer-overview
  keywords: "black sheets, emerald green sheets, velvet duvet cover, ..."
  select: keyword,volume,difficulty,cpc
```

Look for **difficulty under 20 with meaningful CPC**. Those are pages that can
rank quickly and bring buyers. A KD 0 term at 6,700/month is worth more than a
KD 77 term at 575,000 that will never convert.

Expand the pattern with `keywords-explorer-matching-terms` on the ones that
land, so the cluster is complete rather than a handful of guesses.

### 4. Check the competitors

```
site-explorer-organic-competitors → who actually competes
site-explorer-organic-keywords on each → what they rank for
```

The gap — terms competitors rank for and the client doesn't — is the content
plan. Filter to commercial intent before presenting it; a competitor's junk
traffic is not an opportunity.

### 5. Cannibalisation

Group by `best_position_url`. Two URLs on the same keyword split their own
authority. Flag every pair — that's refresh-and-consolidate work, and it's
usually higher return than anything new.

## Output

Write `clients/<slug>/keywords.md`:

```markdown
# Keyword Map — <Client>
Built <date> from Ahrefs. Refresh quarterly.

## The picture
2-3 sentences. What the site actually ranks for, where the revenue terms are,
and the single biggest structural problem. No hedging.

## Cluster 1: <name>
**Priority:** high | medium | low
**Intent:** commercial | informational
**Target URL:** <collection or page this should drive>
**Status:** owned | partial | gap

| Keyword | Vol | KD | CPC | Pos | Ranking URL |
|---|---:|---:|---:|---:|---|

**Why this cluster:** one line
**What's missing:** the specific page or post that doesn't exist yet

## Cannibalisation
| Keyword | URL A | URL B | Recommendation |

## Deliberately not targeting
Terms with volume that won't convert. Name them and say why, so this doesn't
get re-litigated every quarter.
```

## Priority scoring

Rank clusters by opportunity, not volume:

```
priority = commercial_intent × achievability × reach
```

- **commercial intent** — would this searcher buy? CPC is the proxy.
- **achievability** — KD under 20 is fast, 20–40 is a real project,
  over 60 needs links not content.
- **reach** — volume, but capped. 5,000 buyers beats 500,000 browsers.

A KD 0 commercial term always outranks a KD 75 informational one, whatever the
volume gap. Say that explicitly in the file so the next person doesn't reorder
by volume out of habit.

## Then

Tell the human what changed and what it means for the plan. If the research
contradicts what they've been writing, say so directly — that's the whole
value of doing it.

`headline-research` reads this file. Until it exists, that skill is guessing.
