---
name: brand-extract
description: Derive a client's brand voice profile from their existing published content and write it to clients/<slug>/brand.md. Use this whenever onboarding a new client into the content agent, whenever someone says a client's drafts "don't sound like them", or whenever brand.md is empty, stale, or was written from guesswork instead of real samples. Also use when a client rebrands or changes their blog's editorial direction.
---

# Brand Extract

Voice profiles written from adjectives are useless. "Friendly but professional"
describes ninety percent of the internet. This skill produces a profile by
reading what the client has actually published and reverse-engineering the
rules they're already following.

## Inputs

- 4–8 of the client's existing blog posts (URLs, or pasted text)
- Their homepage and 2 collection/category pages, for commercial voice
- Anything they've said about who they *don't* want to sound like

If fewer than 4 samples exist, say so and stop. A profile built on two posts
will overfit to one writer's mood that week.

## Method

Read every sample fully before writing anything. Then work through:

**1. Sentence-level mechanics.** Count. Actually count — don't eyeball it.
Median sentence length, longest, shortest. Do they use contractions? Em dashes?
Second person? How many sentences per paragraph, typically? These are the
fingerprints that make a draft feel like the client, and they're measurable.

**2. Lexical range.** Pull the 15–20 words and phrases that recur across
samples and would look odd in a competitor's post. Trade terms, product
nicknames, the specific way they refer to their customer. Also pull the
register: do they say "purchase" or "grab"? "Utilize" or "use"?

**3. Structural habits.** How do posts open — question, scenario, direct
claim? Do they use tables? FAQ sections? How long before the first subheading?
Where does the CTA land, and how hard is it?

**4. Stance.** What does this brand have opinions about? A voice without
opinions is a template. Find the places where the client takes a side and note
what side they take.

**5. Anti-patterns.** What is conspicuously absent? If eight posts contain
zero exclamation marks, that's a rule. If they never say "in conclusion", log
it. Absences are as diagnostic as presences.

## Output

Overwrite `clients/<slug>/brand.md` using the structure in
`clients/_template/brand.md`. Every claim in it must be traceable to a sample —
if you can't point at the post that taught you a rule, cut the rule.

Two hard requirements:

- **`banned_phrases` must be concrete strings**, because `core/qa.py` does
  literal substring matching on them. "Avoid hype" is not usable. "unleash",
  "game-changer", "look no further" are.
- **Include a 120-word voice sample** you've written yourself in the derived
  voice, on a topic the client hasn't covered. This is the calibration target
  the draft-writer skill compares against, and it communicates more than the
  rules above it do.

## After writing

Show the human a short diff-style summary: what you concluded, and which
sample taught you each thing. Ask them to correct it. A derived profile is a
strong first draft, not a finished artifact — the client knows things about
their voice that aren't visible in eight posts, and this is the moment to
capture those.

Do not proceed to headline research until the human has signed off on
`brand.md`. Everything downstream inherits its errors.
