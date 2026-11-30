#!/usr/bin/env python3
"""Write the PR description every rubric reads: the PR body, or the author's replacement for it.

Some contributors' agents run where `gh pr edit --body` is refused, so they cannot change the PR
body. They post the corrected text in a comment instead. The rubrics judge the description, so
without this the PR waits on a maintainer to paste the text in. This module accepts the comment.

Only comments by the PR's author count: the same GitHub account, compared by numeric account ID
(by login, ignoring case, where an ID is missing). An App named after the author is a different
account. Review output posted under the author's login, which carries the engine's hidden
markers, is skipped. A comment supplies a description in one of three ways, written in either an
issue comment or a review-thread reply:

- The explicit command: a comment whose first line is exactly `<!--tauceti-description:v1-->`
  supplies the rest of the comment as the whole description. It is the command TauCeti's
  `description-from-comment` workflow applies to the PR body, and the one TauCetiWorker's prompt
  tells agents to post; until the workflow has applied it (or where it never runs), the rubrics
  read it from here.

- A fenced block whose first line is `Quality pass:` replaces the PR body's `Quality pass:`
  section (or is appended when the body has none). The same block written unfenced, a
  `Quality pass:` line followed directly by `- Q` lines, counts too: some agents post it so.
- A fenced block that is a whole description replaces the body. It is recognised by the
  author's words just before it (since any earlier block) offering a replacement for the
  description or body ("Please replace the PR body with", "Suggested PR description:"), and
  the block must look like a description: a `Roadmap:` line, or a first line opening "This PR"
  or a heading.

A fenced block counts only with info string `markdown`, `md`, `text` or none. When a whole
description has no `Quality pass:` section, the newest section supplied in a comment is kept,
else the body's: most replacements answer another rubric and leave the report out.

A section runs from its `Quality pass:` line through its list items, their indented
continuations, and blank lines only between `- Q` items. An unfenced whole description is not
recognised: nothing marks where it ends.

The newest such comment by creation time wins, and its current (possibly edited) text is used.
A whole replacement is the base; a section replacement newer than it is spliced in. A comment
counts only when posted after the PR body was last edited, so a later edit to the body itself,
by the author or a maintainer, takes over again. A block written for an older head is accepted:
every rubric judges it against the current diff anyway.

The text is the author's, exactly like the PR body: the engine gives it the same untrusted-input
framing and the same size cap. Beside the description file this writes `<stem>.source.json`,
whose runner-written provenance the engine states before the description, so reviewers and
humans see where it came from. An engine pinned to a commit before this one ignores the sidecar:
its reviewers get the effective description without being told its source.

    pr_description.py --repo TauCetiProject/TauCeti --pr 123 --out pr_desc.txt

GitHub only: GitHub's REST API gives no time for a PR body edit, so the body metadata comes from
GraphQL. Flat imports only, like `pr_diff.py`; it needs `gh` and nothing else.
"""
import argparse
import json
import pathlib
import re
import subprocess
import sys

COMMAND = "<!--tauceti-description:v1-->"
FENCE_INFOS = {"", "markdown", "md", "text"}
# The engine's own comments (scoreboards, findings, contest replies, receipts, queue notes), which a
# fleet may post under the same login as the PRs it authors. Never an author's description.
ENGINE_MARKER_RE = re.compile(r"<!--tauceti-(?:scoreboard|rubric:|reply:|meta:|source|rebase:|merge-stalled:)")
QUALITY_PASS_RE = re.compile(r"^[ \t]*Quality pass:[ \t]*$")
# What an author writes just before a whole replacement: a word offering a replacement, and the
# description or body it replaces ("Please replace the PR body with", "Suggested PR description:").
OFFER_RE = re.compile(r"\b(?:replac\w*|updated|corrected|revised|refreshed|suggested|proposed|"
                      r"new|paste|drop-in|ready-to-paste|accurate|verified|apply|update)\b", re.I)
DESCRIPTION_WORD_RE = re.compile(r"\b(?:description|body)\b", re.I)
OFFER_WINDOW = 600
# And what a description looks like, so a log or command quoted after such words is not taken: a
# `Roadmap:` line (the template's mandatory line), or a first line of prose opening "This PR"
# (the project's convention) or a heading.
ROADMAP_RE = re.compile(r"^[ \t]*Roadmap:[ \t]*\S", re.M)
OPENING_RE = re.compile(r"^[ \t]*(?:This PR\b|#{1,6} )")


def looks_like_description(content):
    prose = re.sub(r"<!--.*?-->", "", content, flags=re.S)
    return bool(ROADMAP_RE.search(prose) or OPENING_RE.match(_first_line(prose)))
FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*([^\s`]*)[^`\n]*$")


def same_principal(author, user):
    """Whether a comment's REST `user` is the PR's GraphQL `author`: by numeric account ID when
    both carry one, else by login (GitHub logins are case-insensitive). `alice` and `alice[bot]`
    are different accounts."""
    if not author or not isinstance(user, dict):
        return False
    if type(author.get("id")) is int and type(user.get("id")) is int:
        return author["id"] == user["id"]
    login = (author.get("login") or "").casefold()
    return bool(login) and login == (user.get("login") or "").casefold()


def fenced_blocks(text):
    """[(info, content, start, end)] for each CommonMark fenced code block, by line index.

    A fence closes on a line of the same character, at least as long, with nothing after it but
    spaces. An unclosed fence runs to the end, as CommonMark renders it."""
    lines = text.split("\n")
    blocks, i = [], 0
    while i < len(lines):
        m = FENCE_OPEN_RE.match(lines[i])
        if not m:
            i += 1
            continue
        fence, info = m.group(1), m.group(2).casefold()
        close = re.compile(r"^ {0,3}" + re.escape(fence[0]) + "{" + str(len(fence)) + r",}[ \t]*$")
        j = i + 1
        while j < len(lines) and not close.match(lines[j]):
            j += 1
        blocks.append((info, "\n".join(lines[i + 1:j]), i, j))
        i = j + 1
    return blocks


def _first_line(text):
    return next((line for line in text.split("\n") if line.strip()), "")


def _unfenced_section(lines):
    """(line index, text) of the last unfenced `Quality pass:` line with `- Q` lines directly
    under it, bounded as in the body (`_section_end`); or None."""
    found = None
    for i, line in enumerate(lines):
        if QUALITY_PASS_RE.match(line) and i + 1 < len(lines) and re.match(r"^[ \t]*- Q\d", lines[i + 1]):
            found = (i, "\n".join(lines[i:_section_end(lines, i)]))
    return found


def supplied(body):
    """What one comment supplies: ('description' | 'section', text), or None.

    The comment's last qualifying block counts, so a comment that gives a draft and then its
    correction supplies the correction."""
    if not isinstance(body, str) or ENGINE_MARKER_RE.search(body):
        return None
    first, _, rest = body.replace("\r\n", "\n").partition("\n")
    if first.strip() == COMMAND:
        return ("description", rest.strip("\n")) if rest.strip() else None
    blocks = fenced_blocks(body)
    lines = body.split("\n")
    fenced_lines = {k for _, _, start, end in blocks for k in range(start, end + 1)}
    found, previous_end = None, -1
    for info, content, start, end in blocks:
        # The author's own words just before this block, since the previous one.
        lead = "\n".join(lines[previous_end + 1:start])[-OFFER_WINDOW:]
        previous_end = end
        if info not in FENCE_INFOS:
            continue
        content = content.strip("\n")
        if QUALITY_PASS_RE.match(_first_line(content)):
            found = (start, ("section", content))
        elif looks_like_description(content) and OFFER_RE.search(lead) and DESCRIPTION_WORD_RE.search(lead):
            found = (start, ("description", content))
    loose = _unfenced_section([line if k not in fenced_lines else "" for k, line in enumerate(lines)])
    if loose is not None and (found is None or loose[0] > found[0]):
        found = (loose[0], ("section", loose[1]))
    return found[1] if found else None


def _section_end(lines, i):
    """The line after the `Quality pass:` section starting at `i`: its list items and their
    indented continuations, across blank lines only where the next line is another `- Q` item."""
    j = i + 1
    while j < len(lines):
        line = lines[j]
        if re.match(r"^[ \t]*[-*+] ", line) or (line.strip() and line[:1] in " \t"):
            j += 1
        elif not line.strip():
            k = j
            while k < len(lines) and not lines[k].strip():
                k += 1
            if k < len(lines) and re.match(r"^[ \t]*- Q\d", lines[k]):
                j = k
            else:
                break
        else:
            break
    return j


def section_span(body):
    """(start, end) line indices of the body's first `Quality pass:` section outside HTML
    comments and code fences, or None."""
    lines = body.split("\n")
    fenced = {k for _, _, start, end in fenced_blocks(body) for k in range(start, end + 1)}
    in_comment = False
    for i, line in enumerate(lines):
        if i in fenced:
            continue
        if not in_comment and QUALITY_PASS_RE.match(line):
            return i, _section_end(lines, i)
        # Track `<!-- ... -->` across lines, so the template's own comments are skipped.
        rest = line
        while True:
            if in_comment:
                end = rest.find("-->")
                if end < 0:
                    break
                in_comment, rest = False, rest[end + 3:]
            else:
                start = rest.find("<!--")
                if start < 0:
                    break
                in_comment, rest = True, rest[start + 4:]
    return None


def splice_section(body, section):
    """Replace the body's `Quality pass:` section with `section`; append it when there is none."""
    span = section_span(body)
    if span is None:
        return body.rstrip("\n") + ("\n\n" if body.strip() else "") + section
    lines = body.split("\n")
    return "\n".join(lines[:span[0]] + section.split("\n") + lines[span[1]:])


def body_section(body):
    """The body's `Quality pass:` section text, or None."""
    span = section_span(body)
    return None if span is None else "\n".join(body.split("\n")[span[0]:span[1]])


def _when(comment):
    return (comment.get("created_at") or "", comment.get("id") or 0)


def effective_description(pr, issue_comments, review_comments):
    """(body, source) for a PR given as {title, body, author, body_edited_at}.

    `source` is None for the PR body itself, else a dict naming the comment(s) used:
    {"description": {...}} and/or {"section": {...}}, each {id, url, created_at, updated_at}."""
    author = pr.get("author")
    author = {"login": author} if isinstance(author, str) else author
    body = pr.get("body") or ""
    if not author:
        return body, None
    since = pr.get("body_edited_at") or ""
    latest = {}
    for comment in [*(issue_comments or []), *(review_comments or [])]:
        if not isinstance(comment, dict) or not same_principal(author, comment.get("user")):
            continue
        if since and (comment.get("created_at") or "") <= since:
            continue
        found = supplied(comment.get("body"))
        if found is None:
            continue
        kind, text = found
        if kind not in latest or _when(comment) > _when(latest[kind][0]):
            latest[kind] = (comment, text)
    if not latest:
        return body, None
    source = {}
    description = latest.get("description")
    section = latest.get("section")
    if description:
        source["description"] = description[0]
        if section_span(description[1]) is not None:
            body = description[1]
        elif section:
            # Most replacements answer `scope` or `documentation` and omit the report: keep the
            # newest one supplied, even one posted before the replacement.
            body = splice_section(description[1], section[1])
            source["section"] = section[0]
        else:
            kept = body_section(body)
            body = description[1] if kept is None else splice_section(description[1], kept)
    if section and (not description or _when(section[0]) > _when(description[0])):
        body = splice_section(body, section[1])
        source["section"] = section[0]
    return body, {kind: {"id": c.get("id"), "url": c.get("html_url") or "", "created_at": c.get("created_at") or "",
                         "updated_at": c.get("updated_at") or ""} for kind, c in source.items()}


def render(title, body):
    """The description file's text, as the workflows have always written it."""
    return f"# {title or ''}\n\n{body or ''}\n"


def source_path(description_file):
    path = pathlib.Path(description_file)
    return path.with_name(path.stem + ".source.json")


def write(description_file, title, body, source):
    """Write the description file and its provenance sidecar (removed when the body is used)."""
    pathlib.Path(description_file).write_text(render(title, body))
    sidecar = source_path(description_file)
    if source:
        sidecar.write_text(json.dumps(source, sort_keys=True))
    else:
        sidecar.unlink(missing_ok=True)


def provenance_note(source):
    """Runner-written text naming where the description came from, or ''."""
    if not isinstance(source, dict):
        return ""
    url = lambda kind: str((source.get(kind) or {}).get("url") or "a comment")
    if source.get("description") and source.get("section"):
        return (f" The PR author could not or did not edit the PR body: this description was supplied in author "
                f"comment {url('description')}, with its `Quality pass:` section from the later author "
                f"comment {url('section')}. Judge it as the PR description.")
    if source.get("description"):
        return (f" The PR author could not or did not edit the PR body: this description was supplied in author "
                f"comment {url('description')}. Judge it as the PR description.")
    if source.get("section"):
        return (f" Its `Quality pass:` section was supplied in author comment {url('section')}, because the PR "
                "author could not or did not edit the PR body; the rest is the PR body. Judge it as the PR "
                "description.")
    return ""


def read_source(description_file):
    """The sidecar's provenance, or None when absent or unreadable."""
    try:
        data = json.loads(source_path(description_file).read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


GRAPHQL = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    title body createdAt lastEditedAt author { login ... on User { databaseId } ... on Bot { databaseId } } } } }"""


def _gh(args, run):
    result = (run or subprocess.run)(["gh", *args], capture_output=True, text=True, timeout=300)
    if result.returncode:
        raise RuntimeError(f"gh {args[0]} failed: {(result.stderr or '').strip()[:200]}")
    return result.stdout


def _collection(endpoint, run):
    rows = [json.loads(line) for line in _gh(["api", "--paginate", endpoint, "--jq", ".[]"], run).splitlines()
            if line.strip()]
    if not all(isinstance(row, dict) for row in rows):
        raise ValueError(f"{endpoint}: malformed comments")
    return rows


def fetch_github(repo, number, run=None):
    """The PR metadata and comments effective_description reads, from GitHub."""
    owner, name = repo.split("/", 1)
    data = json.loads(_gh(["api", "graphql", "-f", f"query={GRAPHQL}", "-f", f"owner={owner}",
                           "-f", f"name={name}", "-F", f"number={int(number)}"], run))
    node = ((data.get("data") or {}).get("repository") or {}).get("pullRequest")
    if not isinstance(node, dict):
        raise ValueError("pull request metadata unavailable")
    pr = {"title": node.get("title") or "", "body": node.get("body") or "",
          "author": {"login": (node.get("author") or {}).get("login") or "",
                     "id": (node.get("author") or {}).get("databaseId")},
          "body_edited_at": node.get("lastEditedAt") or node.get("createdAt") or ""}
    return (pr, _collection(f"repos/{repo}/issues/{int(number)}/comments", run),
            _collection(f"repos/{repo}/pulls/{int(number)}/comments", run))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--repo", required=True)
    ap.add_argument("--pr", required=True, type=int)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    pr, issue_comments, review_comments = fetch_github(a.repo, a.pr)
    body, source = effective_description(pr, issue_comments, review_comments)
    write(a.out, pr["title"], body, source)
    note = provenance_note(source)
    print("pr_desc: " + (note.strip() if note else "the PR body"), file=sys.stderr)


if __name__ == "__main__":
    main()
