# Reviewing a PR as a member of the reviewers team

Tau Ceti has a CI path that reviews with the metered Anthropic and OpenAI **APIs**, but production
review generation is currently disabled there to conserve that budget. Reviews instead come from
the operator-run workers and from command-line runs by members of `@TauCetiProject/reviewers`.
`tauceti-review` lets a member run the same review on their **own Claude / Codex / Kiro
subscription**: the inference runs through the locally logged-in provider CLI, so there is no
per-token bill. It is the same engine, same rubrics, same scoreboard and per-rubric threads — only
the inference auth and who posts change.

This is for members of `@TauCetiProject/reviewers`. The merge gate counts a scoreboard only when a
member of that team, or one of the two review Apps, posted it; a board from anyone else is ignored,
so a contributor outside the team should not post one. Membership is by invitation from the
maintainers. A dry run (the default) posts nothing, and anyone may use it as private feedback on
their own PR. The tool is read-only and posts under *your* GitHub identity, and a member's board is
trusted as posted: nothing technical stops a member from rubber-stamping. See
[SECURITY.md](SECURITY.md) for the threat model the CI harness defends, which parts a local run
deliberately drops, and what trusting a signer covers (R7).

## Prerequisites

On your `PATH`, all logged in:

- `git`
- [`gh`](https://cli.github.com/) — run `gh auth login` (this identity posts the review and reads
  the PR).
- `claude` ([Claude Code](https://www.npmjs.com/package/@anthropic-ai/claude-code)) signed into a
  Claude subscription, and/or `codex` ([Codex](https://www.npmjs.com/package/@openai/codex)) signed
  into a ChatGPT subscription. The default reviewer pool needs **at least one**; each rubric is
  judged by whichever you have. With both, the reviewer is drawn per rubric, like CI. For a dedicated Claude
  agent login, set `CLAUDE_CONFIG_DIR` to the directory containing its `.credentials.json`;
  the reviewer copies its current access credential into a private config directory, leaving
  the refresh token with the source owner. If expiry metadata is supplied it must be valid and
  unexpired; setup-token files without expiry metadata are supported. Refresh the source before
  long reviews: an access-only snapshot cannot renew itself during an arbitrarily long call.
  `--require-claude-config-file` also requires a file when the directory is unset (using
  `~/.claude`), refusing native login fallback. This explicit compatibility flag is forwarded to
  the engine, so older CLIs or pinned engines reject it before any model inference.
- For explicit Kiro reviews, `kiro-cli` signed in with `kiro-cli login` (or a
  headless `KIRO_API_KEY`). Kiro is never auto-drawn.
- For explicit Antigravity reviews, `agy` signed in to its subscription (`--auth subscription`
  only). For explicit native Grok Build reviews, `grok` signed in with `grok login` (or
  `XAI_API_KEY` with `--auth api`). Neither is auto-drawn, and either can run alone.
- Python ≥ 3.10.

## Install

With [uv](https://docs.astral.sh/uv/):

```bash
# one-off, no install:
uvx --from git+https://github.com/TauCetiProject/TauCetiReview tauceti-review 42

# or install the command:
uv tool install git+https://github.com/TauCetiProject/TauCetiReview
tauceti-review 42
```

An installed command stays at the version you installed (`uv tool upgrade tauceti-review` to update).
Scoreboards you post show its commit as `CLI @ abc1234` in the footer, so you can check it. This
needs a `git+https` install or a git checkout (where uncommitted changes to tracked files add
`(modified)`); a `pip install .` copy has no commit to show.

Before each review the CLI also compares the rubrics it will use with the published `main`. If they
differ (a stale `--repo-dir` or `$TAUCETI_REVIEW_DIR` checkout, a `--rubrics-sha` pin, or local
edits) it warns, and the posted scoreboard and review threads say so, so PR authors know a finding
may rest on rules that have since changed. That is expected while you test a rubric change;
otherwise, update the checkout.

Or from a checkout (also how to hack on it):

```bash
git clone https://github.com/TauCetiProject/TauCetiReview
cd TauCetiReview
uv run tauceti-review 42          # or: pipx install . / pip install .
```

The rubrics and the review engine always come from a TauCetiReview checkout — the one you ran from
if it is one, otherwise a cached shallow clone under `~/.cache/tauceti-review` that refreshes each
run — so the rubrics never drift from the engine.

## Use

```bash
tauceti-review 42                       # review PR #42, PRINT the verdicts — posts nothing
tauceti-review 42 --post                # also post the scoreboard + threads, as you
tauceti-review 42 --rubrics scope,correctness,reuse
tauceti-review 42 --reviewer claude     # use only Claude even if both are installed
tauceti-review 42 --reviewer claude --claude-model claude-fable-5-1
tauceti-review 42 --reviewer kiro --kiro-model gpt-5.6-sol
tauceti-review 42 --reviewer kiro --kiro-model claude-opus-5
tauceti-review 42 --reviewer deepseek   # use DeepSeek via OpenRouter + the `pi` agent
tauceti-review 42 --no-mathlib          # skip the Mathlib clone (faster; weaker reuse checks)
```

In normal commit mode, a completed review at this head with no unhandled author
contest or local publication repair returns unchanged before preparing the source,
roadmap, and Mathlib checkouts. The selected engine checks the existing scoreboard,
replies, and local ledger after peer coordination. An older engine, unavailable
evidence, or a failed optional check continues through ordinary review; it never
waits for shared-history hydration. Fresh, manual, and shadow reviews keep their
existing behaviour. The early check has a two-second local execution budget and
makes no network requests of its own.

It **defaults to a dry run**: it prints the scoreboard and each rubric's thread and posts nothing.
Add `--post` to publish. Useful flags:

| flag | effect |
|---|---|
| `--post` | post the scoreboard comment + per-rubric review threads to the PR, under your GitHub login |
| `--rubrics a,b,c` | review only these rubrics (default: all of them) |
| `--reviewer claude\|codex\|agy\|kiro\|grok\|sonnet\|deepseek\|minimax\|grok-openrouter` | restrict to these reviewers (default: every auto-drawn one you have — `claude` and `codex`). Direct `claude` defaults to exact `claude-opus-5-5`; override with `--claude-model`. `agy` is Antigravity on your subscription, explicit-only, with the exact `--agy-model` (default `gemini-pro-orchestrator-neon`). `kiro` is explicit-only and always uses the exact `--kiro-model`. `sonnet` is the `claude` CLI pinned to Sonnet. `grok` is native Grok Build: needs the `grok` CLI on PATH plus `grok login` (or `XAI_API_KEY` with `--auth api`), uses `--grok-model` / `TAUCETI_GROK_MODEL` (default `grok-4.7`), and is explicit-only. It runs with read tools only (`read_file,grep,list_dir`) and an explicit denylist that includes the `use_tool` MCP meta-tool (which `--tools` alone leaves exposed); the run fails closed if Grok lists or calls any tool outside the read set, or never lists its tools. Telemetry and trace uploads are disabled via env. Subscription mode copies only `~/.grok/auth.json` into a throwaway HOME. Grok's self-reported cost is about 0.34x our list-price estimate on subscription. **Renamed:** `--reviewer grok` used to mean the OpenRouter model; that is now `grok-openrouter` (`TAUCETI_GROK_OPENROUTER_MODEL`, then `GROK_MODEL`, default `x-ai/grok-4.3`). A rubric pinned to provider `grok` in an old ledger now re-runs on Grok Build when `grok` is listed. `deepseek`/`minimax`/`grok-openrouter` run an OpenRouter model through the [`pi`](https://github.com/badlogic/pi-mono) agent and need `pi` on PATH + `OPENROUTER_API_KEY`. All but `claude`/`codex` are explicit-only (never auto-drawn) |
| `--claude-model MODEL` | exact direct-Claude model ID, also configurable through `TAUCETI_CLAUDE_MODEL` for managed workers. The flag takes precedence. Unset: use the selected engine's default. A model with no entry in `runner/prices.json` still runs, billed at the newest rate on its own model line; its exact ID is recorded in review provenance |
| `--kiro-model MODEL` | exact Kiro model ID; defaults to `gpt-5.6-sol`. Use `claude-opus-5` for Kiro's current Opus |
| `--grok-model MODEL` | exact native Grok Build model ID, also configurable through `TAUCETI_GROK_MODEL`. The flag takes precedence. Unset: `grok-4.7`. Used only with `--reviewer grok`: an OpenRouter id (`x-ai/...`) is rejected then, and ignored for every other reviewer (`TAUCETI_GROK_MODEL` used to pin the OpenRouter grok, so a stale value does not break a claude/codex review). A model with no entry in `runner/prices.json` still runs, billed at the newest rate on its own model line |
| `--claude-effort LEVEL`, `--codex-effort LEVEL`, `--kiro-effort LEVEL` | reasoning effort that reviewer's CLI is launched with, as the CLI spells it (`low`, `medium`, `high`, …); each defaults to `high`. `--claude-effort` also applies to `sonnet`. The scoreboard's judge column and every review thread show the level beside the model as requested (`(requested high effort)`): a CLI may apply a lower level when the model lacks the one asked for, without saying so — Claude Code 2.1.332 sends `high` for `claude-sonnet-4-6` asked for `xhigh` |
| `--mode manual` | re-run every rubric. The default, `commit`, reuses a completed published review of the current head across workers. A new unanswered author contest reopens its rubric while retaining the other published decisions. Missing history still permits ordinary investigation. Incomplete or different-head reviews retain the existing stale-approval and review rules |
| `--no-mathlib` | skip fetching pinned Mathlib source; `reuse`/`naming` can't grep Mathlib |
| `--repo owner/name` | review a different repo (default `TauCetiProject/TauCeti`) |
| `--auth api` | use the matching `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `KIRO_API_KEY`, or (for `--reviewer grok`) `XAI_API_KEY` instead of a browser login. `TAUCETI_REVIEW_AUTH=api` makes this the default; the flag takes precedence |
| `--keep` | keep the temporary workspace for inspection |

## What it does

1. Reads the PR head/base, comparison merge base, and description via `gh`.
2. Fetches the head and merge-base commits shallowly once, generating the canonical patch and
   exact-head source from those objects. Builds the read-only reviewer workspace: the source, roadmap
   repo, and (unless `--no-mathlib`) the pinned Mathlib source for `reuse`/`naming` to grep.
3. Runs each rubric through `claude -p`, `codex exec`, exact-model `kiro-cli chat`, headless
   Grok Build (`grok --prompt-file`), or the `pi` agent against OpenRouter, **read-only**
   (`Read`/`Grep`/`Glob`, Grok's `read_file`/`grep`/`list_dir`, or pi's `read`/`grep`/`ls` —
   no shell, no writes). In `--auth subscription` mode Claude, Codex, Kiro, and Grok use the
   logged-in subscription (`grok login`); the OpenRouter reviewers are pay-per-token and use
   `OPENROUTER_API_KEY`. Each reviewer runs in a **clean room**: a throwaway HOME seeded with only
   its own credential, so it ignores your personal `CLAUDE.md` / `AGENTS.md`, skills, plugins, and
   settings (and those are disabled outright). The review depends on the rubrics and the PR, not
   on who runs it.
4. Reads each verdict from a fresh one-time marker token, so nothing in the PR text can forge an
   `approve` (this anti-forgery channel is kept even though you are trusted).
5. Prints the scoreboard + threads, and with `--post`, publishes them via `gh` as you.

A PR description whose target marker (`tauceti-target:v1`) has no `"partial":true` claims the PR
completes a roadmap section. For each such marker that records its `roadmap_sha`, preparation reads
the roadmap's README and `Suggested.lean` at that commit, provided the commit is on the canonical
roadmap's main, and puts them in the workspace under `target-roadmap/`. Membership is decided only
by that main, never by the branch a staged checkout has checked out: when `--roadmap-dir` is a Git
checkout with a remote whose URL names `--roadmap-repo`, the commit and files are read locally if
that remote's last-fetched `main` has the commit; otherwise (no such remote, a stale or shallow
fetch, a checkout of another branch such as a lists snapshot, or no `--roadmap-dir`) they are read
from a commits-only clone of the canonical roadmap's default branch. A commit absent from that
clone is `commit-not-on-main`. When the clone cannot be made, the marker is recorded with reason
`no-roadmap-history` if a staged main was read but lacks the commit, else `roadmap-unavailable`. The
correctness reviewer is given the unit's own text as its obligation and asked whether the PR covers
all of it; an answer that something is outstanding becomes a finding that the marker should be
partial. The own text is bounded as the goal generator bounds a unit (TauCetiRoadmap's
`gen_umbrella.py` `Roadmap.units`, the text its fingerprint hashes): a heading that starts with the
id it defines runs to the next heading of its level or a higher one, a bold label that starts with
an id inside such a unit runs to the next heading or label of its level, and each unit owns only
the lines no unit nested in it owns. A layer's obligation is therefore its introduction, its
`*Needs:*` lines and its `Dependencies` subsection, never its sections or nested layers, which are
items of their own and may be excluded from a goal. Each nested unit is replaced by a line naming
it; the README and `Suggested.lean` stay in the workspace as context. A bold label or labelled
paragraph (`2.2.3. Prove ...`) that is no unit of a heading is located as the generator finds it
through a citation. A unit the generator names otherwise (an item of a numbered list, an id in a
parenthesis, a heading that opens with a range of ids, a repeated heading named by its place) is
not located, and its marker is recorded as `not-compared` with reason `section-not-found`. The
correctness case file and the scoreboard's hidden metadata carry a `coverage` list with one record
per full marker: the marker's fields, the head, run, model and publishing account (`reviewer`) of
the review, the PR's author as the forge reports it (`author`), `independent` (true only when both
logins are known and differ, ignoring case), and `verdict` `covers`, `outstanding` (with a count) or
`not-compared` (with a `reason`). The reviewer answers each compared marker by a key the runner
gives it (`T1`, `T2`, ...), since two markers can name the same id under different foci. Only the
first three full markers are reviewed; those past them share one `too-many-markers` record giving
their number, and a focus or id longer than 100 characters is not read as a marker, so the record
stays small enough to publish. `independent` is recorded only; it changes no verdict. A marker
without a recorded commit, a commit not on main, a section the runner cannot find, a roadmap whose
main cannot be read, or a reviewer that gave no valid answer is recorded as `not-compared`; it never
fails the review. The fingerprint is recorded as the marker states it, with `fp_checked: false`.
Partial markers and descriptions without a marker are reviewed as before.

The `review` and `shadow-review` workflows run the same preparation as a step of its own before
the review, `python3 runner/target_coverage.py`, which clones the public roadmap's default branch
without a token, as the canonical main a marker's commit must be on, and writes into the reviewer workspace. The step is best-effort and the review runs
whatever it does: a roadmap the step cannot read is recorded with reason `roadmap-unavailable`,
and a step that fails or times out before writing its index leaves its markers `not-prepared`.
The review step is given no publishing identity. `reviewer` and `independent` are set when the
records are published: `runner/post.py`, in the trusted phase, writes the identity its token is
attested as into the coverage records of the published head in the scoreboard it posts and in the
case files it persists, and names it as `publisher` in its archive record; the same happens for a
CLI review. An App installation token cannot read its own login, so in Actions the identity is
the App the comment token was minted for, `<app-slug>[bot]` as the minting step reports it
(`--publisher`); without that, or when it disagrees with a login the token can read, the records
name no reviewer. A record of an earlier head keeps the reviewer it was published with, or none. The
archive records written by the review step keep the engine's value. A shadow review publishes
nothing, so its records name no reviewer and record `independent: false`.

Preparation transport or host failures stop before inference with status 83. Current fleet
workers treat that as an uncharged backoff and retry through normal scheduling; the standalone
command reports the error and exits. Invalid comparisons keep ordinary failure handling.
Temporary Git data and held review claims are cleaned on failure and cancellation.

The reviewer's structured verdict supplies the review decision. Narrative summaries and
tool output are never reinterpreted as approval or veto conditions. The prompt includes
the PR diff, so a review may need no tool calls. Tool outcomes are recorded for diagnostics.
An unsuccessful reviewer process or an unparseable verdict uses the ordinary retry path;
provider outages retain the existing automatic provider selection and retry handling.

Codex tool commands inherit no provider credentials or personal environment. The runner
restores `PATH`, which the Linux sandbox helper also uses to find the system `bwrap`.
Without it, Codex always falls back to its bundled helper: an installation without that
resource fails even if `bwrap` is installed, and the bundled executable may not have the
system executable's AppArmor permissions. The runner also creates a private per-attempt
`TMPDIR` for the launcher's writable bookkeeping; a read-only system `/tmp` otherwise
prevents it from starting. These are the only forwarded runtime variables. The model's
tools remain read-only, including inside that temporary directory.

To diagnose a failing Codex host, run the following **inside the same container or worker
environment** that runs reviews, from a writable review workspace:

```sh
uvx --refresh --from git+https://github.com/TauCetiProject/TauCetiReview tauceti-review-check-sandbox
```

This calls the native Codex sandbox directly in the reviewer's clean environment, without
credentials, model inference, or GitHub access. It checks that a known file can be read and
workspace writes are denied, then removes its scratch files. The JSON report includes the
CLI version, relevant Linux kernel settings, and the actual launcher/sandbox error. A failed
report does not relax the sandbox. Linux namespace or AppArmor restrictions, missing runtime
helpers, and macOS Seatbelt errors must be investigated on the affected host; a successful
probe on another host does not diagnose them.

Add `--compare-path` to run an empty-PATH probe as well. If the current probe succeeds
and `without_path` fails, the report sets `path_restoration_fixed_sandbox: true`. Both probes
check read access and write denial, and neither calls a model or falls back to unrestricted
execution. Add `--compare-tmpdir` to test the system temporary directory as well; the report
sets `private_tmpdir_fixed_sandbox: true` if only the private temporary directory works.
A system-level denial of namespace creation can still require a host-specific fix;
compare the actual stderr before changing container or AppArmor policy. Nested sandboxing
can work when the outer policy permits it; launching from another agent alone does not
establish the cause.

Comment publication keeps two-second spacing. GitHub's specific HTTP 422
`was submitted too quickly` rejection retries the same comment after 60, 120, and 240 seconds,
with up to five seconds of jitter and any longer `Retry-After` delay. Other validation errors
are not retried. If publication still fails, the saved plan and confirmed comment IDs remain
available for automatic publication repair without running the models again.

The posted scoreboard is the live verdict consumed by the merge gate: it reads the newest marked
scoreboard posted by a signer and requires it to name the current head. The engine also writes
detailed records for the TauCetiData analytics/provenance archive, but archive publication is not
part of the merge gate and a reviewer needs no TauCetiData write access for a posted review to count.

## Notes

- **Cost line.** For Claude/Codex, the scoreboard's `Review spend: $X` is a *notional*
  API-equivalent estimate from token usage. Kiro 2.x exposes no per-turn token telemetry, so Kiro
  subscription runs are recorded at $0 rather than assigned a fictional API price.
- **Who it posts as.** With `--post`, comments are created under your `gh` identity, not the review
  bot's, and as a fresh scoreboard comment (a local run keeps no state shared with CI, so it won't
  edit the bot's comment in place). It does read the PR's newest scoreboard, to show the approvals
  there as ♻️ rather than re-run them while other rubrics are still blocking. The authenticated login is also recorded as `submitted_by` in
  the scoreboard's hidden provenance so cooperating workers can give that reviewer first refusal on
  the next head.
- **Subscription terms.** Driving a personal Claude/ChatGPT/Kiro subscription as an automated reviewer
  is fine for occasional, interactive, human-initiated runs like this. Standing it up as a 24/7
  self-hosted auto-reviewer is closer to API-tier usage and likely outside subscription terms — for
  always-on review, enable Tau Ceti's CI path and use `--auth api` with API keys.
- **Reproducibility.** The clean room means your personal `~/.claude/CLAUDE.md`, `~/.codex/`
  config/`AGENTS.md`, skills, and MCP servers do **not** influence the review — two people running
  the same rubrics on the same PR get reviews that differ only by the model, not by their local
  setup. (The repo's own in-tree `CLAUDE.md` is still visible, as part of the code under review.)
  An explicit `CLAUDE_CONFIG_DIR` selects its credential file on every platform. A missing or
  unreadable explicit file stops preparation before any provider runs, rather than selecting the
  operator's login. Explicit directories therefore select the file route even on macOS; if you
  previously used such a directory only for a Keychain login, unset it for the legacy login route
  or provide a dedicated agent file. This file route does not implement the separate exported-token
  route proposed in PR #234. The
  separate `TAUCETI_CLAUDE_USAGE_CREDENTIALS` login is never copied or passed to a reviewer.
  With no configured directory or credential file, macOS falls back to
  your real HOME and prints a note; pass `--auth api` with a key for a guaranteed clean room there.
- **Determinism.** With both CLIs installed the reviewer is random per rubric, so two runs can
  differ on borderline rubrics — the same property the CI review has.
- **Crashed rubrics.** A rubric that produces no verdict (a refused tool call, an unreadable CLI
  stream, an answer with no parseable verdict) is a crash, not a review. When crashes would decide
  the scoreboard, because no rubric holds a `request_changes` or `block` made on this head, nothing
  is posted: the run exits with status 4, its last line `review withheld: ...` names each crash
  kind, the round is recorded as `withheld` (not a full review pass), and the next run re-runs the
  crashed rubrics. A scoreboard published beside a genuine adverse verdict lists each errored
  rubric's kind under `errors` in its hidden metadata. The engine log shows
  `[<rubric>] no verdict: <kind>` for every crash.
- **Concurrent reviewers.** Before spending inference, a contributing run acquires a renewable
  Git lease for the repository, PR and exact head. Another holder makes the run yield without
  inference (exit status 81), regardless of model. Leases release on exit and expire after crashes.
  Set `CLAIM_REPO` to an accessible claims repository; otherwise existing shared access or a direct
  personal fork is used. No repository is created automatically. Git outages allow work to proceed
  with a warning about possible duplicates. `--no-coordinate` opts out; shadow runs opt out automatically.
  Old review-in-progress comments are ignored and no longer published or deleted.

## Shadow reviews (A/B arms)

A shadow review runs the same PR through alternative rubrics and/or models, archives the
results to [TauCetiData](https://github.com/TauCetiProject/TauCetiData), and posts **nothing**
— the PR thread and the production review state are untouched. This is how review variants are
evaluated against each other before being adopted.

    tauceti-review 139 --shadow --label deepseek-arm --reviewer deepseek
    tauceti-review 139 --shadow --label rubrics-v2 --rubrics-sha <TauCetiReview commit>

`--rubrics-sha` pins the rubrics *and* the engine to that commit (a cached per-SHA checkout),
so an arm reruns exactly the code that existed then. Arms always run every requested rubric
fresh (`--mode manual` semantics, scratch store, no carried-forward case files) so that two
arms over the same `(PR, head, rubric)` are comparable; records land with `arm: shadow:<label>`
and pair up with the production run in TauCetiData's `ab_pairs` view. In CI, the
`shadow-review` workflow (manual dispatch) does the same with API keys and a per-run budget.

### Publication traffic

All rubric results, findings, contest answers and scoreboard metadata remain.
For example, a publication repair that already set a finding's closed body used
to PATCH that identical body again; it now skips that PATCH, while still resolving
the thread if needed. Existing exact-root adoption, reply deduplication and
scoreboard reuse remain in place. No per-rubric detail is removed.

Standalone clients space comment sends and retry the specific captured
422 anti-abuse responses with bounded exponential delay. Under an updated Worker
transport, shared account-wide pacing and retry handling replace that local loop,
so delays do not multiply. Newly created findings are still published individually;
batched reviews are deferred because partial-response reconciliation would add a
second publication protocol. Blocker roots still land before the scoreboard.

The shared lease implementation is packaged in TauCetiTools. Operators using an
explicit claim repository keep using `CLAIM_REPO`; otherwise the helper checks
existing shared access and an existing direct fork. The worker passes its already
resolved namespace, avoiding repeated access discovery in review subprocesses.

Fleet host reviews can set `TAUCETI_REVIEW_MATHLIB_CACHE` (or
`--mathlib-cache-dir`) to an absolute shared directory. Review caches clean source
at the exact Mathlib commit in the fetched PR manifest, then hard-links its
read-only files into the workspace. Cache misses and busy or unavailable entries
use the existing private Git fetch. `--mathlib-dir` and `--no-mathlib` keep their
existing precedence.

Review inputs share read-only files instead of copying them. A staged input tree
(`--roadmap-dir`, `--mathlib-dir`, a cached Mathlib source) whose root directory
grants no write permission is a publication: each of its files whose mode grants
no write permission is hard-linked into the workspace; other files are
copied as before (reflinks where available) and made writable. Directories are
always private. The same cache directory holds `tree-snapshots-v1`: read-only
checkouts of recent merge bases of the reviewed repository, each with the
`git ls-tree -r -l` listing it came from. A review links every head file whose path,
mode and blob id match a snapshot's and checks out only the rest from Git; it
publishes its merge base's snapshot first when every snapshot would leave Git more
than 5% (and 500) of the head's files. A head whose `.gitattributes` differ from the
snapshot's, a snapshot file no longer read-only or of its blob's size, a link
refused because the workspace is on another mount (a container bind mount), a busy
snapshot, or any Git failure on the shared path gets the whole private checkout.
A publisher's flock is inherited by its Git children, and each attempt stages
under a fresh name, so a killed publisher's checkout cannot write into a later one. A linked file is
the shared inode: nothing in the engine writes or changes the mode of an input,
and reviewers reach inputs only through read-only tools and sandboxes (Codex's
mounts the filesystem read-only, so chmod fails too), as they
already reach the shared caches themselves. Snapshots are collected with the
Mathlib sources: after a day, or beyond the newest eight after ten minutes, never
the newest; a workspace's links survive their snapshot's removal.

The `exact-sources-v1` subdirectory has an ownership record and stable per-commit
file locks. A reader holds its lock only while staging; publication and cleanup
require exclusive ownership. Published trees are never edited in place. Later
acquisitions, or the Fleet cleanup command using the same collector, remove
unleased publications after the existing repository-cache publication age of one
day, and recover interrupted publication/deletion. No cache size or worker-count
limit is introduced. Removing the environment setting restores private preparation.

Native installations can supply a trusted scoreboard backend through the operator
process environment: `TAUCETI_NATIVE_REVIEW_PUBLISHER=module:factory`. The factory
receives the native publication transport and returns an object with `publish(body)`.
An optional `preflight()` validates configuration and publisher access before
inference. An optional `reserve()` returns an opaque JSON reservation, saved in the
common paid receipt and supplied to later transports as `plan['backend_run']`.
This reserves verdict order before inference without publishing an early board or
changing unchanged-review decisions. A backend can supply `comments()` to select
receipt-verified prior scoreboards instead of mutable discussion. Optional `scope()`
serializes all finding/scoreboard writes; `superseded(body)` stops obsolete runs
before any finding mutation. `--publication-protocol` reports the supported
backend protocol without accessing a repository or running inference.
It must durably reconcile retries and return a confirmed positive comment `id`, or
`{"superseded": true}` when a newer intent supersedes this one. Temporary failures
raise `tauceti_tools.forge.Incomplete`; the existing rendered-output recovery retries
publication without new inference. Required findings still publish before the
scoreboard, using the same posting flow as GitHub. A backend owns its immutable
scoreboard history, so ordinary comment editing and duplicate cleanup do not run
for its records. PR/project configuration never selects this executable factory.
Policy/identity errors raise `PermissionError` and become a blocked publication
requiring operator repair. Supersession uses exit 87, separately from a changed
head before inference (82). Ordinary native posting also refuses to edit or delete
receipt-bound scoreboard comments when the trusted backend is unavailable.
A backend with `historical = True` publishes retained commit-bound verdicts after a
PR closes or its head moves. Native findings then use the existing head-bound
conversation fallback, preserving required-finding ordering and contestability.

### Claude prompt caching

Review leaves cache-breakpoint allocation to Claude Code and adds no
`cache_control` of its own, so the CLI's tool-turn markers can never take a
request past the API's limit of four. It sends each rubric's prompt as two user
turns of one session: first the shared protocol and pull request, with a fixed
request to reply `READY`, then the rubric. Claude Code sends the first turn as a
request of its own and puts its last-message breakpoint on it. That request is
the same for every rubric of a round, so the first rubric writes the pull request
to the prompt cache and the others read it. Each rubric still runs in its own
session: no rubric sees another's acknowledgement, thinking or review.

The saving is conditional. A later rubric reads the entry only if it starts within
the cache lifetime (five minutes since a Claude rubric of the round last started),
and only if the CLI builds the same first request, so a round with one Claude
rubric pays the acknowledgement turn (about $0.0025) for nothing. Each run's
`tool_trace_meta.acknowledgement` records how the session handled the READY
request: `ready`, `deviated` (it said more), `used_tools`, `failed` or `missing`
(no separate turn). The model's words are not recorded.

The transport relies on Claude Code sending queued stdin turns as separate
requests, which is CLI behaviour, not a documented contract. So:
- The workflows pin Claude Code (`npm install -g @anthropic-ai/claude-code@2.1.332`),
  and so does TauCetiWorker's Docker image. Move a pin only after
  `tests/claude_release_check.sh /path/to/new/claude` passes on that version. The
  `claude-native` CI job runs that check on the pinned version and fails if the review
  workflows pin a different one.
- If a session ends at the acknowledgement (the CLI dropped the second turn, or a
  failed acknowledgement request left a merged turn the model answered with READY),
  `run_claude` repeats that rubric at once as a single turn, keeps both runs' cost,
  records `tool_trace_meta.transport_fallback: acknowledgement_only` and says so on
  stderr. A CLI change then costs the saving, not every Claude verdict. Whatever the
  exit status, an acknowledgement reply's text is dropped (`tool_trace_meta.acknowledgement_text:
  dropped`), keeping the run's cost and error fields, so it reaches neither the store
  nor the transcript archive; a failed run is left to the round's ordinary retry.
- `TAUCETI_REVIEW_CLAUDE_TRANSPORT=single-turn` in the runner's environment switches
  back to sending the whole prompt as one turn, with no cross-rubric sharing. The
  default is `two-turn`; any other value is refused.

`tests/claude_release_check.sh` runs `tests/native_cache_breakpoints.py` against a
local fake API for both transports, with the CLI's tool-turn breakpoint flag off and
on, and with a fake API that acknowledges as asked, adds prose, calls a tool first, or
refuses the acknowledgement request. The fixture models the API's prompt cache to check that the rubrics after the
first read the pull request instead of writing it again, that no request carries
more than four breakpoints, and that a run's cost covers all of its requests. The
model checks the transport, not dollars: it has no TTL or minimum length. It uses
synthetic credentials and makes no paid provider calls.
