# Merge-sweep permissions

The App registration and installation need **Workflows: Read and write** to
incorporate workflow changes from main. Only the merge-sweep token requests that
permission; other tokens list their required permissions explicitly. Use the
pinned create-github-app-token v2.2.1: v1 silently ignores permission inputs and
inherits every App permission.

Callers pin the reusable-workflow reference to a reviewed TauCetiReview commit.
The workflow checks out its runner at that same commit (`job.workflow_sha`), so
callers should not pass `review_ref`; it exists only to test a different policy
commit. The sweep runs trusted pinned code and never executes a PR. Permission
changes do not bypass build or review gates.

## Scoreboard signers

The merge gate counts only scoreboards posted by members of the team named in
`TAUCETI_SCOREBOARD_SIGNERS` (`runner/signers.py`). When the setting names a team,
the merge-only and merge-sweep workflows request **Organization permissions →
Members: Read** to list it; under a login list or `*` they do not, and the App need
not hold it. Any other token that runs the gate against a team needs the same
permission, such as those of TauCeti's `pr-status` and `pr-labels` workflows and the
readiness audit in its `pages` workflow. A job that should keep its own token for every other read sets
`TAUCETI_SIGNERS_TOKEN` to a token with that permission; it is used for the listing
alone. If the listing fails, merge-only fails before deciding and the sweep stops
before reading any PR; neither admits nor withdraws on a guess.

A project sets `signers` under `[review]` in its `tauceti.toml`, which reaches both
workflows as `TAUCETI_SCOREBOARD_SIGNERS` with the rest of the project configuration.
Unset or empty, Tau Ceti uses `@TauCetiProject/reviewers since 2026-12-15T17:00:00Z`
(the `since` clause is described below) and every other project counts every account's
board. Set it to `@org/team`, to a comma-separated login list (no team to list, so no
Members permission), or to `*` to count every board explicitly. The two review Apps
sign under every setting.

A team or a login list may end in `since <instant>`, as in
`@org/team since 2026-12-15T00:00:00Z` (ISO-8601 with its offset). The rule begins
at that instant: a board last edited before it counts whoever posted it, so the
reviews that stood when the rule began keep the PRs they approved, and every board
posted or edited from then on needs a signer. Until the instant the setting changes
no decision and lists no team, so it can reach every caller ahead of time.

Grant and accept the permission (One-time settings, below) before a caller picks up
a revision that requests it: a token request naming a permission the installation
lacks is refused, so neither workflow gets as far as the gate. The signer set is
that of the repository being judged (`--repo`, or the sweep's `REPO`), whichever
project the rest of the environment names.

## Fork branches

An upstream installation token does not confer write access to contributor
forks. GitHub requires the App to have contents write access to the head
repository for `update-branch`; bringing workflow changes into that fork also
requires workflow access there. Granting Workflows on the upstream installation
alone is insufficient. Fork recovery should be performed by the fork owner's
worker, or a maintainer with existing authorized access. Do not add a personal
access token to CI as an automatic fallback.

A live sweep on 2026-09-17 failed to update #7077 and #6778 in
`sqrt-of-2/TauCeti` despite the upstream Workflows grant. A maintainer's normal
GitHub login successfully requested the #7077 update. These are separate from
#7077's duplicate Lean declarations, which still require a code fix.

## One-time settings

1. Open https://github.com/organizations/TauCetiProject/settings/apps/tauceti-review-bot/permissions
2. Set **Repository permissions → Workflows → Read and write** and **Organization
   permissions → Members → Read-only**, then **Save changes**.
3. Open https://github.com/organizations/TauCetiProject/settings/installations/143500674
4. Click **Review request → Accept new permissions**, if pending.

## Verification

Confirm both the App and installation report `workflows: write`. A successful
sweep dry run confirms token creation and planning only. Verify an actual
`update-branch` response and the new head's CI before claiming fork recovery works.

- [GitHub update-branch requirements](https://docs.github.com/en/rest/pulls/pulls#update-a-pull-request-branch)
- [Permission-input bug confirmed upstream](https://github.com/actions/create-github-app-token/issues/248#issuecomment-2855170775)
