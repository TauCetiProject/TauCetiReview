"""The accounts whose scoreboards count toward merging.

TAUCETI_SCOREBOARD_SIGNERS is `@org/team-slug`, naming an organization team whose members are the
signers; a comma-separated list of logins; or `*`, which counts every account's board. Unset or
empty, Tau Ceti uses DEFAULT (`@TauCetiProject/reviewers` from a set instant) and any other
project `*`. On GitHub the review Apps (APP_SIGNERS) sign under every setting: an App cannot be a
team member. A failed or empty listing raises rather than returning a smaller set, because the gate
reads "no signed scoreboard" as unsafe and withdraws queued approvals.

A team or a login list may end in ` since <instant>`, an ISO-8601 timestamp with its offset, as in
`@org/team since 2026-12-15T00:00:00Z`: the rule begins then, and a board last edited before that
instant counts whoever posted it. Until the instant every account's board therefore counts, and
no team is listed.

`resolve` lists a team through `gh`; `resolve_forgejo` lists it on a Forgejo instance, where a
login is that instance's own and no App signs. TAUCETI_SIGNERS_TOKEN, when set, is the token for
that one `gh` listing, so a job whose own token has no organization permission can still gate.
"""
import json
import os
import re
import sys
import time
import urllib.parse

try:
    from . import api_budget
    from .admission_policy import ANYONE, APP_SIGNERS, SINCE, instant
except ImportError:  # the engine's flat sibling imports, with runner/ on sys.path
    import api_budget
    from admission_policy import ANYONE, APP_SIGNERS, SINCE, instant

# Tau Ceti's rule began at this instant: the boards that stood then keep the PRs they approved.
DEFAULT = "@TauCetiProject/reviewers since 2026-12-17T17:00:00Z"
TEAM_RE = re.compile(r"@([A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)/([A-Za-z0-9._-]+)")
LOGIN_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?(?:\[bot\])?")
SINCE_RE = re.compile(r"(.*\S)\s+since\s+(\S+)")


def configured(repository=None):
    """The setting, or the project's default: `repository` is `owner/name`, by default TAUCETI_REPO."""
    spec = os.environ.get("TAUCETI_SCOREBOARD_SIGNERS", "").strip()
    if spec:
        return spec
    repository = repository or os.environ.get("TAUCETI_REPO") or "TauCetiProject/TauCeti"
    return DEFAULT if "/".join(repository.lower().split("/")[-2:]) == "taucetiproject/tauceti" else ANYONE


def since(spec):
    """`(signers, entry)`: the setting without its `since` clause, and the clause as the member it
    adds to the signer set (see admission_policy.SINCE), empty when there is none."""
    clause = SINCE_RE.fullmatch(spec.strip())
    if not clause:
        return spec.strip(), frozenset()
    start = instant(clause[2])
    if start is None or clause[1] == ANYONE:
        raise RuntimeError("TAUCETI_SCOREBOARD_SIGNERS `since` takes a team or logins and an ISO-8601 "
                           f"instant with its offset: {spec!r}")
    return clause[1], frozenset({f"{SINCE}{int(start)}"})


def pending(spec):
    """Is the `since` instant of `spec` still ahead? Every board then predates it."""
    return any(time.time() < int(entry[len(SINCE):]) for entry in since(spec)[1])


def parse(spec):
    """`("team", org, slug)`, `("logins", [...])` or `("anyone",)`, whatever `since` clause follows;
    RuntimeError for anything else."""
    spec = since(spec)[0]
    if spec == ANYONE:
        return ("anyone",)
    team = TEAM_RE.fullmatch(spec)
    if team:
        return ("team", *team.groups())
    if spec.startswith("@"):
        raise RuntimeError(f"TAUCETI_SCOREBOARD_SIGNERS team is not `@org/slug`: {spec!r}")
    logins = [s.strip() for s in spec.split(",") if s.strip()]
    if not logins or not all(LOGIN_RE.fullmatch(s) for s in logins):
        raise RuntimeError(f"TAUCETI_SCOREBOARD_SIGNERS is not a login list: {spec!r}")
    return ("logins", logins)


def named(logins, spec):
    if not all(isinstance(s, str) and s for s in logins):
        raise RuntimeError(f"invalid member entry for {spec}")
    if not logins:
        raise RuntimeError(f"no scoreboard signers in {spec!r}")
    return frozenset(s.lower() for s in logins)


def team_members(org, slug):
    token = os.environ.get("TAUCETI_SIGNERS_TOKEN", "").strip()
    r = api_budget.run(["gh", "api", "--paginate", "--slurp",
                        f"orgs/{org}/teams/{slug}/members?per_page=100"],
                       text=True, capture_output=True, timeout=30,
                       env={**os.environ, "GH_TOKEN": token} if token else None)
    if r.returncode:
        raise RuntimeError(f"cannot list @{org}/{slug} (the token needs organization Members: read): "
                           f"{r.stderr.strip()}")
    try:
        pages = json.loads(r.stdout or "null")
    except json.JSONDecodeError as e:
        raise RuntimeError(f"listing @{org}/{slug} returned invalid JSON") from e
    if not isinstance(pages, list) or not all(isinstance(p, list) for p in pages):
        raise RuntimeError(f"invalid member listing for @{org}/{slug}")
    rows = [row for page in pages for row in page]
    if not all(isinstance(row, dict) for row in rows):
        raise RuntimeError(f"invalid member entry for @{org}/{slug}")
    return [row.get("login") for row in rows]


_resolved = {}


def resolve(spec=None):
    """The lowercased signer logins for `spec` (default: the configured setting).

    The answer is kept for the process, a failure included: a gate that judges many PRs asks once
    and fails each of them the same way, with api_budget.Exhausted when the listing was rate
    limited."""
    spec = configured() if spec is None else spec.strip()
    if spec not in _resolved:
        try:
            kind, *rest = parse(spec)
            if pending(spec):  # not kept: the process may outlive the instant
                return frozenset({ANYONE})
            if kind == "anyone":
                _resolved[spec] = frozenset({ANYONE})
            else:
                logins = team_members(*rest) if kind == "team" else rest[0]
                _resolved[spec] = named(logins, spec) | APP_SIGNERS | since(spec)[1]
        except (RuntimeError, api_budget.Exhausted) as error:
            _resolved[spec] = error
    kept = _resolved[spec]
    if isinstance(kept, Exception):
        raise type(kept)(*kept.args)
    return kept


resolve.cache_clear = _resolved.clear


def names_team(repository=None):
    """Does the setting for `repository` name a team, so that resolving it needs Members: read?"""
    return parse(configured(repository))[0] == "team"


def resolve_forgejo(api, spec):
    """The lowercased signer logins on a Forgejo instance; `api` is its tauceti_tools.forge client."""
    kind, *rest = parse(spec)
    if kind == "anyone" or pending(spec):
        return frozenset({ANYONE})
    if kind == "logins":
        return named(rest[0], spec) | since(spec)[1]
    org, slug = rest
    quote = urllib.parse.quote
    found = api.request("GET", f"orgs/{quote(org)}/teams/search?" + urllib.parse.urlencode({"q": slug}))
    rows = found.get("data") if isinstance(found, dict) else None
    ids = [row.get("id") for row in rows or () if isinstance(row, dict) and row.get("name") == slug]
    if len(ids) != 1:
        raise RuntimeError(f"no single Forgejo team {org}/{slug}")
    members = api.collection(f"teams/{ids[0]}/members")
    if not all(isinstance(row, dict) for row in members):
        raise RuntimeError(f"invalid member entry for @{org}/{slug}")
    return named([row.get("login") for row in members], spec) | since(spec)[1]


if __name__ == "__main__":  # `signers.py owner/name` prints the step output `team=true|false`
    print(f"team={str(names_team(sys.argv[1])).lower()}")
