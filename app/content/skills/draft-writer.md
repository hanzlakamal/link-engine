---
name: draft-writer
description: Write a full blog draft from an approved headline spec, in a specific client's voice, sourced from their evidence file. Use this whenever an approved headline needs turning into a post, when run_drafts.py picks up an item from pipeline/approved/, when someone asks to write or rewrite a blog post for a content-agent client, or when a draft failed the QA gate and needs regenerating. Always use this rather than writing a post freehand — the voice profile, evidence file, and link map are non-negotiable inputs.
---

# Draft Writer

## Load before writing a word

- `pipeline/approved/<slug>.md` — the spec: headline, keyword, angle, links, length
- `brand.md` — voice rules and the calibration sample at the bottom
- `evidence.md` — **the only source for anything specific or first-person**
- `linkmap.md` — the only URLs you may link to
- `published.csv` — for "we covered this in <post>" cross-references

## On sounding human

There's a whole genre of prompt that tries to beat AI detectors by bolting on
fake texture: invented anecdotes, manufactured typos, "here's the thing"
sprinkled every third paragraph. Don't do that, for two reasons.

The first is practical — it doesn't work for long. Detectors change monthly and
the tells they look for are exactly the ones those prompts produce.

The second matters more. This content publishes under a client's byline. A
sentence like "I remember one time a bride's father unplugged the subwoofer
mid-set" is a **fabricated claim about a real business**. Nobody at Hollywood DJ
said that. If a customer asks about it, the client is caught inventing stories.
That's a real liability, and the QA gate will block it.

What actually makes writing read as human is **specificity that a generalist
couldn't produce**. Real wattage figures. The actual price gap between two
models. The question the client's support inbox gets four times a week. That
material lives in `evidence.md`, and drawing on it produces human-sounding
prose as a side effect — because it *is* human-sourced.

So the rule is simple:

> **Any concrete claim, number, story, or first-person experience must trace to
> a line in `evidence.md`.** If it isn't there, either write around it or flag
> it in the output as `[NEEDS SOURCE: ...]` for the human to fill.

Flagging is not failure. A draft with three honest gaps is worth more than a
draft with three convincing inventions.

## Voice mechanics

Match the measured mechanics in `brand.md` — sentence length distribution,
contraction rate, paragraph length, opener style. These are what carry voice.
Vary rhythm genuinely: some one-sentence paragraphs, some dense ones. Fragments
where they land. Start a sentence with "But" when it reads better.

Do this because good prose does it, not to hit a texture quota. Applied as a
checklist it produces writing that sounds like someone performing casualness,
which reads worse than plain competent prose.

Never use: `delve into`, `it's important to note`, `in today's fast-paced`,
`unlock`, `elevate your`, `game-changer`, `look no further`, `testament to`,
`when it comes to` as an opener, or `in conclusion`. Plus everything in the
client's own `banned_phrases`.

## Structure

**`formats.md` is a reference, not a recipe.** It records shapes that have
worked. It is not a running order to fill in.

Before writing, read the last 3-4 posts published for this client (in
`pipeline/drafts/`, `output/`, or fetched live). **Your draft must not have
the same skeleton as any of them.** Same voice, different bones. If the last
three all opened with a direct answer and closed with a "Close" heading, this
one does something else — because a blog where every post has identical
architecture reads as machine-made no matter how good the sentences are.

### What actually varies between good posts

- **The opening.** A scene. A flat contradiction of something commonly said. A
  number. A question a customer actually asked. The direct answer. Somebody
  else's sentence worth arguing with. Pick what this specific piece needs.
- **Whether there's a summary block at all.** A quick answer up front suits a
  question with one answer. It's redundant on a styling piece.
- **Where the FAQ sits, or whether there is one.** Only include one when the
  topic has genuine recurring questions. Three real ones beat six invented to
  fill a section. It can also sit mid-post, right after the section that
  raises the questions, instead of being bolted to the end.
- **How it ends.** Not every post needs a heading called "Close" or
  "Conclusion" or "Final thoughts". Some should end on the last real point —
  no summary, no recap, no send-off. A good last paragraph doesn't announce
  itself as a last paragraph.
- **Section length.** Real writing has uneven sections. A two-sentence section
  that makes one sharp point is fine next to a six-paragraph one.
- **Whether there's a table.** Tables suit comparisons and spec lookups. On a
  piece about how a print came about, a table is furniture.

### The uniformity tells to avoid

These are what make a blog feel generated, and they're all structural rather
than sentence-level:

- Every post ending with the same heading
- Every post's links clustered in the final section
- Every FAQ having the same number of questions in the same slot
- Every section being roughly the same length
- Every post opening with the same move
- Every H2 phrased the same way ("What is X", "Why X matters", "How to X")

### What stays constant

Voice. Always. Second person, contractions, the client's lexicon, their stance,
their specificity bar, safety notes where relevant. **Structure varies, voice
does not.** A reader should recognise the same writer across two structurally
different posts.

Also constant: accuracy, sourced claims, and real internal links. Those aren't
stylistic.

## Internal links

3–6 of them, every URL taken verbatim from `linkmap.md`.

**Place each one where a reader would actually reach for it.** That means the
sentence where the product is being discussed, mid-explanation — not gathered
into a block at the end. If you mention the Datura Deco throw while explaining
why cotton velvet doesn't flatten, the link belongs in that sentence.

Don't distribute them evenly either, and don't randomise them — both read as
arbitrary. Links land where the argument touches a product. Sometimes that's
three in one section and none for the next four.

The QA gate warns if every link sits in the last third of the post. That's the
signature of links added after the fact rather than written in.

Anchor text describes the destination. Never "click here", never the bare
product name repeated identically each time.

Never invent a URL. The QA gate checks every link against the map and a miss
is a hard fail.

## Images

**You cannot generate images, and shouldn't try to source them.** Use only
URLs from the client's `media.md`, which is built from their own product and
lifestyle photography.

Why this is a hard rule, not a preference:

- An invented CDN URL renders as a broken image in a live post
- Stock photography is generic, off-brand, and a licensing question nobody
  wants to answer later
- AI-generated product imagery would depict products that don't exist. For a
  print-led brand this is the same class of error as a fabricated anecdote:
  a false claim about a real product, published under the client's name.

The QA gate rejects any image URL not in `media.md`.

**Placement.** Images sit next to the text they illustrate, not clustered at
the top. A comparison table benefits from a shot of both items. A styling
section needs the room, not the product on white. If you can't think of what
an image would add at a given point, don't put one there.

**Featured image** goes in frontmatter as `image_url` + `image_alt`. Without
it the blog index card renders blank, which is the most visible failure a post
can have.

**Alt text is writing, not a label.** Describe what someone who can't see the
image would need to know. "Black Velvet Bats Curtains" is the product name,
not alt text. "Black velvet curtains with a scattered bat print, hung floor to
ceiling beside a bay window" is alt text. It serves accessibility first and
image search second — in that order.

If the right image doesn't exist in `media.md`, say so in the draft with
`[NEEDS IMAGE: what it should show]` rather than substituting something
approximate. A missing image the client can fill beats a wrong one they won't
notice.

## Output format

Write to `pipeline/drafts/<slug>.md`:

```markdown
---
title: "..."
slug: "..."
meta_title: "..."          # <= 60 chars, enforced in code
meta_description: "..."    # <= 160 chars
excerpt: "..."
tags: [...]
author: "..."
primary_kw: "..."
image_url: "..."          # featured image, must be in media.md
image_alt: "..."          # real description, not the product name
---

# <H1>

<body>
```

Then run the QA gate. If it fails, fix and re-run — don't hand the human a
failing draft and don't explain the failure to them unless it's something only
they can resolve, like a missing evidence line.

## Word count

Hit the spec ±100. If the topic genuinely needs more, go over and say why.
Never pad. Padding is the single most detectable thing in this entire pipeline.
