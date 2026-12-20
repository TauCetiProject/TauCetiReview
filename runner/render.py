"""tauceti-review render — split from review.py (behaviour-preserving).

Run as a script (runner/ on sys.path), so imports are flat siblings, not package-relative."""

import datetime, hashlib, json, pathlib, re

import reviewers
from pricing import fmt_tok, usage_totals
from verdict import newest_reply_id, state_of


def rubrics_fingerprint(rubrics_dir):
    """Short hash of all rubric text — including the references/ documents, which are part of a
    rubric's prompt (reviewers.RUBRIC_REFERENCES) — recorded as `rubrics_version` provenance on
    every run and round record, in run ids and dedupe keys, and in the rendered meta blocks, so
    a rubric or reference edit is distinguishable in the archive. It does NOT feed approval
    staleness at a given head: verdict.state_of binds approvals to the PR head SHA only, by
    policy, so a rubric edit never forces re-review of open PRs. Carrying an approval to a new
    head with an unchanged patch (casefile.carry_forward) does require the same fingerprint."""
    d = pathlib.Path(rubrics_dir)
    for rubric, paths in reviewers.RUBRIC_REFERENCES.items():
        if not (d / f"{rubric}.md").is_file():
            continue  # rubric not in this dir, so nothing would be spliced from it
        for rel in paths:
            # Fail fast on a bad entry; also guarantees every spliced reference lies under
            # references/ and is therefore covered by the glob below.
            reviewers.resolve_reference(d, rel)
    h = hashlib.sha256()
    for p in sorted(d.glob("*.md")) + sorted(d.glob("references/*.md")):
        h.update(p.relative_to(d).as_posix().encode())
        h.update(p.read_bytes())
    return h.hexdigest()[:16]



def sanitize(text, limit=2000):
    """Model-derived text rendered into a comment body is untrusted: strip HTML comments so a
    prompt-injected reviewer cannot forge a `tauceti-meta`/`tauceti-rubric` marker, drop control
    characters, and cap the length. Applied at render time only — stored records keep the raw
    text."""
    if not text:
        return ""
    t = re.sub(r"<!--.*?(-->|$)", "", str(text), flags=re.S)
    t = "".join(ch for ch in t if ch == "\n" or ord(ch) >= 32)
    return t[:limit]



def meta_block(kind, **payload):
    """Hidden machine-readable provenance, the LAST line of every rendered body. Values come only
    from runner-verified inputs (sanitize() upstream keeps model text out of the comment-marker
    namespace); a scraper trusts the block only on the final line of a bot-authored comment."""
    obj = {"kind": kind}
    obj.update((k, v) for k, v in payload.items() if v not in (None, "", []))
    return "<!--tauceti-meta:v1 " + json.dumps(obj, separators=(",", ":"), sort_keys=True) + "-->"



def linkable_rubrics_sha(prov):
    """The rubrics commit to pin links to, or None when there is none or GitHub lacks it (a local
    commit would only produce dead links)."""
    prov = prov or {}
    return None if prov.get("rubrics_published") is False else prov.get("rubrics_sha")


DRIFT_WARNING = ("⚠️ This review ran from a rubrics checkout that differs from the published "
                 "rubrics (out of date, pinned, or locally edited), so its findings may reflect "
                 "different rules.")


def rubric_url(prov, rubric=None):
    """Link to the rubrics pinned at the exact commit reviewed from, falling back to main."""
    repo = (prov or {}).get("rubrics_repo", "TauCetiProject/TauCetiReview")
    sha = linkable_rubrics_sha(prov)
    if rubric:
        return f"https://github.com/{repo}/blob/{sha or 'main'}/rubrics/{rubric}.md"
    return f"https://github.com/{repo}/tree/{sha or 'main'}/rubrics"



def diff_url(prov):
    """The exact diff reviewed, as a three-dot compare (merge-base semantics, as runner/pr_diff.py
    builds it); both endpoint SHAs stay visible in the URL."""
    if not (prov and prov.get("base_sha") and prov.get("head_sha")):
        return ""
    repository_url = prov.get('repo_url') or f"https://github.com/{prov['repo']}"
    return (f"{repository_url}/compare/"
            f"{prov['base_sha']}...{prov['head_sha']}")



def run_meta(res):
    """The per-run slice of the meta block: runner-verified execution facts, no model text."""
    u = usage_totals(res.get("provider"), res.get("usage"))
    tok = {k: v for k, v in
           (("in", u.get("input_tokens")),
            ("cin", u.get("cached_input_tokens")),
            ("win", u.get("cache_creation_input_tokens")),
            ("out", u.get("output_tokens"))) if v}
    v = res.get("verdict_obj") or {}
    return {k: val for k, val in
            (("id", res.get("run_id")), ("rubric", res.get("rubric")),
             ("provider", res.get("provider")), ("model", res.get("model")),
             ("requested_effort", res.get("requested_effort")),
             ("verdict", v.get("verdict") or "error"), ("error_kind", res.get("error_kind")),
             ("secs", res.get("duration_s")),
             ("tok", tok or None), ("usd", res.get("cost_usd")),
             ("est", res.get("cost_estimated") or None)) if val is not None}



def judge_label(cf):
    """Who judged a rubric, as markdown: `provider/model`, then the reasoning effort the runner
    asked its CLI for, labelled as requested because it is not always the level applied
    (review.judge_fields). A case file written before the request was recorded, or by a reviewer
    whose CLI takes none, shows the model alone."""
    cf = cf or {}
    if not cf.get("provider"):
        return "`—`"
    label = f"`{cf['provider']}/{cf.get('model')}`"
    level = cf.get("requested_effort")
    return f"{label} (requested {level} effort)" if level else label



def render_thread(cf, prov=None):
    """A blocking rubric's review-thread body. The hidden marker lets a reply map back to the
    rubric (Stage 2); the meta block at the end carries machine-readable provenance."""
    emoji = {"block": "⛔", "request_changes": "🟡", "error": "⚠️"}
    v = cf.get("verdict", "error")
    lines = [f"<!--tauceti-rubric:{cf['rubric']}-->",
             f"### {emoji.get(v, '•')} {cf['rubric']} — {v}  {judge_label(cf)}",
             "", sanitize(cf.get("summary", "")), ""]
    for f in (cf.get("findings") or []):
        loc = sanitize((f.get("file") or "") + (f":{f['line']}" if f.get("line") else ""), 300)
        lines.append(f"- {('`' + loc + '` — ') if loc else ''}{sanitize(f.get('issue', ''))}"
                     + (f" _Fix:_ {sanitize(f['fix'])}" if f.get("fix") else ""))
    if not cf.get("findings"):
        lines.append("(no parseable verdict this round)")
    lines.append("\nReply in this thread to contest a finding; that re-runs **only** this rubric and "
                 "posts an answer here. (To fix it, just push a commit — that re-reviews on its own. "
                 "To contest again after an answer, post a NEW reply rather than editing an old one.)")
    sub = [judge_label(cf)]
    if cf.get("duration_s"):
        sub.append(f"{cf['duration_s']:.0f}s")
    u = usage_totals(cf.get("provider"), cf.get("usage"))
    if u.get("input_tokens") or u.get("output_tokens"):
        cache = []
        if u["cached_input_tokens"]:
            cache.append(f"{fmt_tok(u['cached_input_tokens'])} cache read")
        if u["cache_creation_input_tokens"]:
            cache.append(f"{fmt_tok(u['cache_creation_input_tokens'])} cache write")
        detail = f" ({', '.join(cache)})" if cache else ""
        sub.append(f"{fmt_tok(u['input_tokens'])} in{detail} / {fmt_tok(u['output_tokens'])} out tokens")
    if diff_url(prov):
        sub.append(f"reviewing [this diff]({diff_url(prov)})")
    # Linked to main when the commit that ran is not on GitHub, so say it is the published text.
    label = "published rubric" if (prov or {}).get("rubrics_published") is False else "rubric"
    sub.append(f"[{label}]({rubric_url(prov, cf['rubric'])})")
    if (prov or {}).get("rubrics_drift"):
        sub.append("⚠️ rubrics checkout differs from published main")
    lines += ["", f"<sub>{' · '.join(sub)}</sub>", "",
              meta_block("thread", rubric=cf["rubric"], **thread_meta(cf, prov))]
    return "\n".join(lines)



def render_contest_reply(cf, head_sha, prov=None, answered_id=None):
    """A direct in-thread reply answering the author's contest: whether their reply cleared the
    finding, else the one-line reason it stands. The hidden `tauceti-reply:RUBRIC:through:<id>`
    marker carries the newest reply id answered THROUGH, so the post step never answers the same
    contest twice (and a later reply, with a higher id, is answered as a fresh contest)."""
    rubric = cf.get("rubric", "")
    aid = answered_id if answered_id is not None else newest_reply_id(cf)
    if state_of(cf, head_sha) == "green":
        verdict = f"this clears the finding ✅ — approved on `{head_sha[:7]}`."
    else:
        why = sanitize((cf.get("summary") or "").replace("\n", " ")) or "the prior finding still holds"
        verdict = f"the finding stands — {why}"
    return (f"<!--tauceti-reply:{rubric}:through:{aid}-->\n"
            f"**Re: your reply on `{rubric}` —** re-reviewed on `{head_sha[:7]}`; {verdict}\n\n"
            f"<sub>{judge_label(cf)} · addresses your replies through comment {aid}.</sub>")



def thread_meta(cf, prov):
    """Provenance payload shared by a thread body and its 'now passing' close note."""
    return {**(prov or {}),
            "ts": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "runs": [run_meta({**cf, "verdict_obj": {"verdict": cf.get("verdict")}})]}



def render_scoreboard(candidates, state_map, head_sha, overall, budget_note, cost_line="",
                      prov=None, runs=None, published_board=None):
    states = {r: (state_of(state_map.get(r), head_sha)
                  if (state_map.get(r) or {}).get("verdict") or not published_board
                  else published_board["states"].get(r, "absent")) for r in candidates}
    icon = {"green": "✅", "stale": "♻️", "blocking_request": "🟡", "blocking_block": "⛔",
            "error": "⚠️", "absent": "▫️"}
    word = {"green": "approved", "stale": "stale (re-run pending)",
            "blocking_request": "changes requested", "blocking_block": "blocked",
            "error": "error", "absent": "not yet run"}
    lines = ["<!--tauceti-scoreboard-->", f"## AI review — {overall}", "",
             "Each rubric is judged independently by multiple review agents; the PR merges only once "
             "**every** rubric is green — any rubric that is not green (changes requested, blocked, "
             f"errored, stale, or not yet run) blocks the merge. See the [rubrics]({rubric_url(prov)}).", ""]
    if (prov or {}).get("rubrics_drift"):
        lines += [f"> {DRIFT_WARNING}", ""]
    lines += ["| | rubric | state | judge | summary |", "|---|---|---|---|---|"]
    for r in candidates:
        cf = state_map.get(r) or {}
        s = states[r]
        summ = sanitize(cf.get("summary") or "").replace("\n", " ").replace("|", "\\|")
        if not cf.get("verdict") and published_board:
            summ = "Retained from the published review of this head."
        name = f"[{r}]({rubric_url(prov, r)})" if linkable_rubrics_sha(prov) else r
        state = word[s]
        if s == "green" and cf.get("carried_from_sha"):
            state += f" (carried from `{cf['carried_from_sha'][:7]}`, patch unchanged)"
        elif s == "stale" and cf.get("imported_from"):
            src = cf["imported_from"]
            by = f"@{src['by']}'s" if src.get("by") else "another"
            at = f" of `{src['head_sha'][:7]}`" if src.get("head_sha") else ""
            state += f" (approved in {by} review{at})"
        lines.append(f"| {icon[s]} | {name} | {state} | {judge_label(cf)} | {summ} |")
    note = "♻️ = approved on an earlier commit, re-run before merge."
    lines += ["", f"{note}{(' ' + budget_note) if budget_note else ''}"]
    sub = []
    if diff_url(prov):
        sub.append(f"Reviewing [this diff]({diff_url(prov)}) at head `{head_sha[:7]}`")
    if linkable_rubrics_sha(prov):
        sub.append(f"rubrics @ [`{prov['rubrics_sha'][:7]}`]({rubric_url(prov)})")
    elif (prov or {}).get("rubrics_sha"):
        sub.append(f"rubrics @ `{prov['rubrics_sha'][:7]}` (not on GitHub)")
    if (prov or {}).get("cli_sha"):
        sub.append(f"CLI @ `{prov['cli_sha'][:7]}`" + (" (modified)" if prov.get("cli_dirty") else ""))
    if cost_line:
        sub.append(cost_line)
    if sub:
        lines += ["", f"<sub>{'. '.join(s.rstrip('.') for s in sub)}.</sub>"]
    lines += ["", meta_block(
        "scoreboard", **(prov or {}),
        ts=datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        # Full per-rubric state at this head (not just this round's runs), so a reader (the merge gate)
        # has the complete verdict without re-deriving it from the rendered table. green == approved
        # at head_sha; anything else is not mergeable.
        states=states,
        # The highest author-reply comment id adjudicated across all rubrics. GitHub comment ids are
        # monotonic, so the worker can trigger a contest re-review precisely on `newest_reply_id >
        # replies_through` — second-resolution timestamps would conflate two replies in one second.
        replies_through=max((state_map.get(r, {}).get("last_reply_seen") or 0
                             for r in candidates), default=0),
        # Why each `error` rubric crashed, as review.error_kind's closed vocabulary (never provider
        # output), so anyone can tell a broken reviewer setup from an outage without its logs.
        errors={r: (state_map.get(r) or {}).get("error_kind") or "unknown_error"
                for r in candidates if states[r] == "error"
                and (state_map.get(r) or {}).get("verdict")} or None,
        runs=[run_meta(r) for r in (runs or [])],
        # Per full target marker, whether a review compared it with its whole roadmap section, at
        # which head, by whom, and the result (runner/target_coverage.py).
        coverage=[c for r in candidates for c in ((state_map.get(r) or {}).get("coverage") or [])])]
    return "\n".join(lines)
