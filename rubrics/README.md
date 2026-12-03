# Review rubrics

Each file here is the prompt for one review agent. A PR is reviewed by several independent
agents, each judging a single angle. An agent's full prompt is `_common.md` (the shared
protocol), then the pull request, then its angle file. The angle comes last so that every
rubric of a round shares the same context. A Claude reviewer receives that context as a first
turn of its own, which it acknowledges before the angle arrives, so every rubric's first request
is the same, and the rubrics after the first can read the pull request from the prompt cache
while that entry is live (see REVIEWING.md, "Claude prompt caching").

Agents run only after CI is green, so the mechanical layer (build, axiom audit, the Mathlib
linter set, the import boundary) is already satisfied and no agent re-checks it.

## The angles

The table is in review order: rubrics run one at a time and a `block` halts the round, so the
block-capable integrity angles run first (cheapest, most-likely-to-block earliest).

| Rubric | Question | Can block? |
| --- | --- | --- |
| [`correctness`](correctness.md) | Do the statements and definitions say what they should? | yes |
| [`reuse`](reuse.md) | Does it reuse Mathlib / TauCeti instead of reinventing? | yes (outright duplication) |
| [`scope`](scope.md) | Is this on the roadmap, and a single topic? | yes |
| [`attribution`](attribution.md) | Does it credit its formal and informal sources? | yes (clear missing credit) |
| [`api-design`](api-design.md) | Minimal public surface, complete characteristic API? | no |
| [`generality`](generality.md) | Weakest assumptions; natural level? | no |
| [`placement`](placement.md) | Canonical home; direct, minimal imports? | no |
| [`naming`](naming.md) | Conclusion-describing names; conventional notation? | no |
| [`documentation`](documentation.md) | Accurate module and declaration docstrings? | no |
| [`proof-quality`](proof-quality.md) | Automation-first, robust proofs? | no |
| [`quality-pass`](quality-pass.md) | Did the author complete the PR template's quality pass? | no |

Blocking angles are integrity checks. The rest use `request_changes` for fixable issues.

`quality-pass` judges the author's report rather than the code. The report may be in the PR
description or in a comment by anyone (many authors' agents cannot edit a PR description, and a
PR whose author has gone quiet can then still be fixed). The runner gives this angle alone the
comments that look like a report, leaving out the review engine's own output and the project's
App accounts (`runner/quality_pass_comments.py`), and it judges the newest. The checklist itself lives in Tau
Ceti's PR template (`.github/pull_request_template.md`), its source of truth: authors run it over
their own diff before review and report each check in the description. The angle checks that the
report is complete, kept current as the PR changes, and not contradicted by the diff, so a PR that
arrives with it done passes without a round trip. It adds to the other angles rather than replacing
them: in a pre-launch test on 16 merged PRs, the checklist and a plain review each caught defects
the other missed. It is run on, and required of, only PRs opened after the checklist reached the
template (TauCetiProject/TauCeti#33936), so PRs already open keep the scoreboards they have:
`PHASED_RUBRICS` in `runner/admission_policy.py` holds the cutoff PR number, and until that is set
the angle does not run. Tau Ceti has a cutoff on GitHub and another on Forgejo, because each forge
numbers its own PRs. The angle is added after the project's own list of rubrics, whether that list
is the default or comes from its configuration.
The review bot's own Mathlib bumps and lint repairs need no report, because no author runs the
checklist on them.

A new requirement within a rubric that already runs on every PR is phased in the same way, by
`PHASED_CLAUSES` in the same file: the engine names the clauses that apply to a PR in a
runner-verified block after the rubric text, and the rubric applies such a clause only when that
block names it. Correctness's `roadmap-report` clause, which asks a PR correcting a wrong roadmap
statement to carry a roadmap report in its description, is phased in this way; until its cutoffs
are set it applies to no PR. Where it applies, the block also gives the runner's check of the
form of the description's report markers (`runner/roadmap_reports.py`), read afresh on every run,
since neither the worker that writes a marker nor the job board that harvests it refuses a
malformed one. Whether the anchor occurs in the roadmap is left to the board, which checks it
against the roadmap's current main when it harvests the merged PR.
An author whose workspace cannot edit the description may instead post the report on the
library's `roadmap-reports` collecting issue, which the board also reads, and link it in a reply;
the block still reports on the description only. Nothing checks that link: the reviewer has
no network and the runner does not fetch it, so the exception rests on the author's word. That is
accepted. The cost of a false link is a merged PR whose correction, already judged by the
reviewer, does not reach the board; the board validates a real report when it reads the issue.
