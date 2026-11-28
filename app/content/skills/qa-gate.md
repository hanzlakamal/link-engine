---
name: qa-gate
description: Run quality and safety checks on a finished blog draft before it reaches the publishing adapter or the human. Use this after every draft is written, whenever someone asks to check or review a draft in the content agent, before any publish.py run, and whenever a draft is being resubmitted after a fix. Never publish a content-agent draft without running this first.
---

# QA Gate

Two layers. Run both.

## Layer 1 — automated

```cmd
python scripts\qa_check.py --client hollywood-dj --draft pipeline\drafts\my-post.md
```

`core/qa.py` checks word count, internal link count, every link against
`linkmap.md`, keyword placement, banned phrases, unsourced first-person claims,
and title similarity against `published.csv`.

Any `fail` blocks publishing. `warn` is reported and moves on.

## Layer 2 — read it

The script can't judge whether the post is any good. Read the draft and ask:

**Would this survive contact with an expert?** If a working DJ, or a production
potter, read this — would they nod, or would they spot the writer has never
done the thing? Vague ranges ("around 500-1000 watts, depending") are the tell.
Specifics from `evidence.md` are the fix.

**Does the angle actually get delivered?** The headline promised a specific gap
would be filled. Check that it was, in the body, not just gestured at in the
intro.

**Does the opening earn the second paragraph?** Most drafts spend 80 words
establishing that the topic exists. Cut to where the value starts.

**Does it sound like the client?** Compare against the calibration sample at
the bottom of `brand.md`. Not "is it well written" — is it *theirs*.

**Any claim you'd be uncomfortable defending?** Every number, price, spec, and
compatibility claim goes under the client's name. If you can't trace it to
`evidence.md` or a cited source, cut it. Especially anything about safety —
electrical load, rigging, kiln temperatures, weight limits. Wrong information
there hurts someone.

## On the unsourced-claim check

This one fires most often and gets waved through most often. Don't wave it
through. The check is looking for first-person experience language with no
backing in `evidence.md` — which means the draft invented a story and put it
under a real business's byline.

The fix is never to soften the phrasing so the regex stops matching. It's to
either source the claim or remove it.

## Output

Report findings grouped by level, then either publish or hand back the specific
list of what to fix. Don't hand the human a wall of warnings — resolve what you
can yourself and surface only what needs their input, usually a missing
evidence line.
