"""The accounts whose scoreboards count toward merging.

TAUCETI_SCOREBOARD_SIGNERS is either `@org/team-slug`, naming an organization team whose members
are the signers, or a comma-separated list of logins. The review App always signs: an App cannot be
a team member. A failed or empty listing raises rather than returning a smaller set, because the
gate reads "no signed scoreboard" as unsafe and withdraws queued approvals.
"""
import functools
import json
import os
import re
import subprocess

import api_budget
from admission_policy import APP_SIGNERS

DEFAULT = "@TauCetiProject/reviewers"
TEAM_RE = re.compile(r"@([A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)/([A-Za-z0-9._-]+)")
LOGIN_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\[bot\])?")


def configured():
    return os.environ.get("TAUCETI_SCOREBOARD_SIGNERS", DEFAULT).strip()


def team_members(org, slug):
    try:
        r = api_budget.run(["gh", "api", "--paginate", "--slurp",
                            f"orgs/{org}/teams/{slug}/members?per_page=100"],
                           text=True, capture_output=True, timeout=30)
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"listing @{org}/{slug} timed out") from e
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
    if not all(isinstance(row, dict) and isinstance(row.get("login"), str) for row in rows):
        raise RuntimeError(f"invalid member entry for @{org}/{slug}")
    return [row["login"] for row in rows]


@functools.lru_cache(maxsize=None)
def resolve(spec=None):
    """The lowercased signer logins for `spec` (default: the configured setting)."""
    spec = configured() if spec is None else spec.strip()
    team = TEAM_RE.fullmatch(spec)
    if team:
        logins = team_members(*team.groups())
    elif spec.startswith("@"):
        raise RuntimeError(f"TAUCETI_SCOREBOARD_SIGNERS team is not `@org/slug`: {spec!r}")
    else:
        logins = [s.strip() for s in spec.split(",") if s.strip()]
        if not all(LOGIN_RE.fullmatch(s) for s in logins):
            raise RuntimeError(f"TAUCETI_SCOREBOARD_SIGNERS is not a login list: {spec!r}")
    if not logins:
        raise RuntimeError(f"no scoreboard signers in {spec!r}")
    return frozenset(s.lower() for s in logins) | APP_SIGNERS
