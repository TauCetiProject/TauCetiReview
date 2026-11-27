"""The same publication/recovery scenarios run against both native transports."""
import json
import pathlib
import sys
import types

import contextlib
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from runner import post, publication, publication_transport
from tauceti_tools.ci_candidate import RepositoryIdentity
from tauceti_tools.forge import AmbiguousWrite, Forge, RepositoryRef
from tauceti_tools.review_source import review_comments


HEAD = 'a' * 40


class API:
    def __init__(self):
        self.actor = dict(id=3, login='author')
        self.head = HEAD
        self.conversation = []
        self.findings = []
        self.groups = []
        self.writes = []
        self.lose_response = None
        self.move_after_root = False
        self.sequence = 10

    def _row(self, body, **other):
        self.sequence += 1
        return dict(id=self.sequence, body=body, user=dict(self.actor),
                    created_at='2026-11-11T00:00:00Z', updated_at=f'2026-11-11T00:00:{self.sequence:02}Z', **other)

    def request(self, method, endpoint, data=None):
        endpoint = endpoint.lstrip('/')
        self.writes.append((method, endpoint))
        if method == 'POST' and endpoint.endswith('/reviews'):
            result = dict(id=self.sequence + 1, commit_id=data['commit_id'])
            self.sequence += 1
            rows = [self._row(row['body'], commit_id=data['commit_id'], path=row['path'],
                              position=row['new_position'], original_position=row['old_position'])
                    for row in data['comments']]
            self.groups.append(dict(**result, comments=rows))
        elif method == 'POST' and '/pulls/' in endpoint and endpoint.endswith('/comments'):
            result = self._row(data['body'], commit_id=data['commit_id'], path=data['path'])
            self.findings.append(result)
        elif method == 'POST' and endpoint.endswith('/replies'):
            result = self._row(data['body'], in_reply_to_id=int(endpoint.split('/')[-2]))
            self.findings.append(result)
        elif method == 'POST' and endpoint.endswith('/comments'):
            result = self._row(data['body'])
            self.conversation.append(result)
        elif method == 'PATCH':
            identifier = int(endpoint.rsplit('/', 1)[-1])
            rows = [*self.conversation, *self.findings, *(row for group in self.groups for row in group['comments'])]
            result = next(row for row in rows if row['id'] == identifier)
            result['body'] = data['body']
        elif method == 'DELETE':
            identifier = int(endpoint.rsplit('/', 1)[-1])
            self.conversation[:] = [row for row in self.conversation if row['id'] != identifier]
            result = {}
        else:
            raise AssertionError((method, endpoint, data))
        if method == 'POST' and '/pulls/' in endpoint and self.move_after_root:
            self.head = 'b' * 40
        if self.lose_response and self.lose_response in endpoint:
            self.lose_response = None
            raise AmbiguousWrite('accepted write response lost')
        return result

    def comments(self, repository, number):
        return self.conversation

    def reviews(self, repository, number):
        return self.groups

    def review_comments(self, repository, number, identifier):
        return next(group['comments'] for group in self.groups if group['id'] == identifier)


class Source:
    def __init__(self, api, repository):
        self.client, self.repository, self.key = api, repository, repository.name

    def pull(self, number):
        return dict(state='open', head=dict(sha=self.client.head))

    def publisher_key(self):
        return self.client.actor['login']

    def comments(self, number):
        return self.client.conversation

    def findings(self, number):
        return self.client.findings

    def contest(self, body):
        root = self.client._row('<!--tauceti-rubric:style--> Original style finding.',
                                path='Proof.lean', commit_id=self.client.head)
        reply = self.client._row(body, in_reply_to_id=root['id'])
        self.client.findings.extend([root, reply])
        return root['id'], reply['id']


class NativeSource(Source):
    def __init__(self, api, repository):
        super().__init__(api, repository)
        self.api, self.key, self.identity = api, repository.key, RepositoryIdentity(repository, 1)

    def publisher_key(self):
        return self.repository.forge.key + '/users/' + str(self.client.actor['id'])

    def findings(self, number):
        # The real normalizer supplies containing-review heads and native replies.
        return review_comments(self.api, self.repository, number, conversation=self.comments(number))

    def contest(self, body):
        root = self.client._row(f'<!--tauceti-source-head:{self.client.head}-->\n'
                                '<!--tauceti-rubric:style--> Original style finding.')
        reply = self.client._row(f"<!--tauceti-source-reply:root:{root['id']}-->\n" + body)
        self.client.conversation.extend([root, reply])
        return root['id'], reply['id']


def workflow(kind, tmp_path, stack):
    store = tmp_path
    tmp_path = tmp_path / "review-work" / "one"
    tmp_path.mkdir(parents=True)
    api = API()
    forge = Forge(kind, 'https://github.com' if kind == 'github' else 'https://git.example.org')
    source = (Source if kind == 'github' else NativeSource)(api, RepositoryRef(forge, 'team/project'))
    stack.enter_context(patch.object(publication, 'source_for', lambda repo: source))
    stack.enter_context(patch.object(publication_transport, 'source_for', lambda repo: source))
    stack.enter_context(patch.object(post, 'current_login', source.publisher_key))
    stack.enter_context(patch.object(post, 'find_review_roots', lambda repo, pr: post.normalize_roots(source.findings(pr))))
    stack.enter_context(patch.object(post, 'find_scoreboard_comments', lambda repo, pr: [
        dict(row, login=row['user']['login']) for row in reversed(api.conversation)
        if '<!--tauceti-scoreboard-->' in row['body']]))
    def gh_api(method, endpoint, fields=None, body_file=None, failures=None, action=''):
        if method == 'GET':
            return source.pull(int(endpoint.rsplit('/', 1)[-1]))
        data = dict(fields or {})
        if body_file:
            data['body'] = pathlib.Path(body_file).read_text()
        try:
            return api.request(method, endpoint, data)
        except AmbiguousWrite:
            if failures is not None:
                failures.append(dict(action=action, error='response lost'))
            return None
    stack.enter_context(patch.object(post, 'gh_api', gh_api))
    stack.enter_context(patch.object(post, 'already_replied', lambda repo, pr, rubric, through, me:
        post.reply_seen(source.findings(pr), rubric, through, me)))
    stack.enter_context(patch.object(post, 'resolve_thread'))
    stack.enter_context(patch.object(post, 'review_thread_states', lambda repo, pr: {
        root['id']: dict(thread_id=f"T{root['id']}", resolved=False, outdated=False)
        for root in post.normalize_roots(source.findings(pr))}))
    ledger = store / 'ledger.json'
    ledger.write_text(json.dumps(dict(days={}, prs={'7': dict(state={}, pending_publication_head_sha=HEAD)})))
    meta = json.dumps(dict(head_sha=HEAD, runs=[dict(id='run-1')]))
    body = tmp_path / 'finding.md'
    body.write_text('<!--tauceti-rubric:correctness-->\nFinding\n<!--tauceti-meta:v1 ' + meta + '-->')
    board = tmp_path / 'scoreboard.md'; board.write_text('<!--tauceti-scoreboard-->\nBlocked')
    (tmp_path / 'diff.txt').write_text('diff --git a/TauCeti/A.lean b/TauCeti/A.lean\n--- a/TauCeti/A.lean\n+++ b/TauCeti/A.lean\n@@ -1 +1 @@\n-old\n+new\n')
    plan = tmp_path / 'post_plan.json'
    plan.write_text(json.dumps(dict(head_sha=HEAD, round=1, scoreboard_body=str(board), threads=[
        dict(action='upsert', required=True, rubric='correctness', run_id='run-1',
             path='TauCeti/A.lean', body=str(body))])))
    receipt = publication.retain(source.key, 7, plan, ledger)
    return types.SimpleNamespace(api=api, source=source, ledger=ledger, receipt=receipt)


def publish(w):
    return publication.publish(w.source.key, w.receipt, w.ledger)


class SharedPublication(unittest.TestCase):

    def test_operator_backend_reuses_common_retention_and_recovery(self):
        from tauceti_tools.forge import Incomplete

        with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
            w = workflow('forgejo', pathlib.Path(directory), stack)
            calls = []
            class Publisher:
                def publish(self, body):
                    calls.append(body)
                    if len(calls) == 1:
                        raise Incomplete('temporary receipt outage')
                    return {'id': 900}
            stack.enter_context(patch.object(publication_transport.NativePublication,
                                            'scoreboard_publisher', lambda self: Publisher()))
            assert publish(w) == 85
            assert json.loads(w.receipt.read_text())['state'] == 'prepared'
            assert len(w.source.findings(7)) == 1
            assert publication.recover(w.source.key, w.receipt.parent.parent, w.ledger)
            assert len(w.source.findings(7)) == 1
            assert json.loads(w.receipt.read_text())['state'] == 'published'
            assert json.loads(w.ledger.read_text())['prs']['7']['scoreboard_comment_id'] == 900
            assert calls[0] == calls[1]
            assert not w.api.conversation  # Backend owns immutable scoreboard history.

    def test_backend_supersession_finishes_without_republishing_old_output(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
            w = workflow('forgejo', pathlib.Path(directory), stack)
            publisher = types.SimpleNamespace(publish=lambda body: {'superseded': True})
            stack.enter_context(patch.object(publication_transport.NativePublication,
                                            'scoreboard_publisher', lambda self: publisher))
            assert publish(w) == 87
            assert json.loads(w.receipt.read_text())['state'] == 'superseded'
            assert not w.api.conversation

    def test_superseded_backend_stops_before_required_thread_mutations(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
            w = workflow('forgejo', pathlib.Path(directory), stack)
            publisher = types.SimpleNamespace(superseded=lambda body: True,
                publish=lambda body: self.fail('obsolete scoreboard posted'))
            stack.enter_context(patch.object(publication_transport.NativePublication,
                                            'scoreboard_publisher', lambda self: publisher))
            writes = list(w.api.writes)
            assert publish(w) == 87
            assert w.api.writes == writes
            assert not w.source.findings(7)

    def test_backend_lease_failures_preserve_paid_output(self):
        for error in (PermissionError('invalid authority'), OSError('lease unavailable')):
            with self.subTest(error=type(error).__name__), tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
                w = workflow('forgejo', pathlib.Path(directory), stack)
                @contextlib.contextmanager
                def lease():
                    raise error
                    yield
                backend = publication_transport.ConfiguredPublisher(types.SimpleNamespace(scope=lease))
                stack.enter_context(patch.object(publication_transport.NativePublication,
                                                'scoreboard_publisher', lambda self: backend))
                if isinstance(error, PermissionError):
                    with self.assertRaises(publication.PublicationBlocked):
                        publish(w)
                else:
                    assert publish(w) == 85
                assert json.loads(w.receipt.read_text())['state'] == 'prepared'
                assert not w.source.findings(7)

    def test_ordinary_native_path_cannot_edit_or_delete_receipt_history(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
            w = workflow('forgejo', pathlib.Path(directory), stack)
            row = w.api.request('POST', 'repos/o/r/issues/7/comments',
                                {'body': '<!--tauceti-scoreboard-->\n<!--tauceti-source:v2 {}-->'})
            transport = publication_transport.NativePublication(w.source.key, 7, HEAD, {}, post, source=w.source)
            writes = list(w.api.writes)
            with self.assertRaises(publication.PublicationBlocked):
                transport.comment('PATCH', row['id'], w.receipt.parent / 'scoreboard.md')
            assert transport.comment('DELETE', row['id']) is None
            assert w.api.writes == writes

    def test_new_board_is_posted_beside_our_receipt_backed_board(self):
        """Without the retired receipt publisher, our legacy receipt-backed board is not edited
        (the native transport refuses, which ended rounds with exit 86): a new board is posted
        beside it, and admission and the worker's reader both select the new board."""
        from tauceti_tools import survey_facts

        from runner import admission_policy

        with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
            w = workflow('forgejo', pathlib.Path(directory), stack)
            def meta(round):
                return '<!--tauceti-meta:v1 ' + json.dumps(dict(head_sha=HEAD, mode='full', round=round)) + '-->'
            legacy_body = '<!--tauceti-scoreboard-->\nOld\n' + meta(1) + '\n<!--tauceti-source:v2 {}-->'
            legacy = w.api.request('POST', 'repos/o/r/issues/7/comments', {'body': legacy_body})
            # The ledger still names the legacy board as this PR's scoreboard.
            ledger = json.loads(w.ledger.read_text())
            ledger['prs']['7']['scoreboard_comment_id'] = legacy['id']
            w.ledger.write_text(json.dumps(ledger))
            receipt = json.loads(w.receipt.read_text())
            w.receipt.write_text(json.dumps(dict(receipt, scoreboard='<!--tauceti-scoreboard-->\nNew\n' + meta(2))))
            assert publish(w) == 0
            assert legacy['body'] == legacy_body
            assert ('PATCH', f"repos/team/project/issues/comments/{legacy['id']}") not in w.api.writes
            boards = [row for row in w.api.conversation if '<!--tauceti-scoreboard-->' in row['body']]
            assert len(boards) == 2
            new = next(row for row in boards if row['id'] != legacy['id'])
            state = json.loads(w.ledger.read_text())['prs']['7']
            assert state['scoreboard_comment_id'] == new['id']
            # A same-second tie still selects the new board (the larger comment id).
            new['updated_at'] = legacy['updated_at']
            for rows in (boards, boards[::-1]):
                comment, _ = admission_policy.latest_current_scoreboard(rows, HEAD)
                assert comment['id'] == new['id']
                assert survey_facts.scoreboard(rows)['round'] == 2
            # The next round edits the new board in place and still leaves the legacy one alone.
            transport = publication_transport.NativePublication(w.source.key, 7, HEAD, {}, post, source=w.source)
            board = w.receipt.parent / 'scoreboard.md'
            assert post.upsert_scoreboard(w.source.key, 7, board, None, {}, [], transport=transport) == (new['id'], True)
            assert legacy['body'] == legacy_body
            assert all(not endpoint.endswith(f"/comments/{legacy['id']}") for _, endpoint in w.api.writes)

    def test_native_factory_is_selected_only_by_operator_environment(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
            w = workflow('forgejo', pathlib.Path(directory), stack)
            factory = types.SimpleNamespace(make=lambda transport: types.SimpleNamespace(
                preflight=lambda: True, publish=lambda body: {'id': 900}))
            stack.enter_context(patch.dict('os.environ', TAUCETI_NATIVE_REVIEW_PUBLISHER='test_publisher:make'))
            stack.enter_context(patch.dict(sys.modules, test_publisher=factory))
            transport = publication_transport.NativePublication(w.source.key, 7, HEAD, {}, post, source=w.source)
            assert transport.scoreboard_publisher().preflight() is True
            assert transport.scoreboard_publisher().publish('board') == {'id': 900}
            github = publication_transport.GitHubPublication('o/r', 7, HEAD, {}, post, source=w.source)
            assert github.scoreboard_publisher() is None
            with patch.dict('os.environ', TAUCETI_NATIVE_REVIEW_PUBLISHER='missing_publisher:make'):
                with self.assertRaises(publication.PublicationBlocked):
                    transport.scoreboard_publisher()

    def test_preflight_reserves_order_without_posting_an_early_board(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
            root = pathlib.Path(directory)
            w = workflow('forgejo', root, stack)
            code = root / 'code'; code.mkdir(); (code / 'paid-input.lean').write_text('input')
            plan = w.receipt.parent / 'post_plan.json'
            transport = publication_transport.NativePublication(w.source.key, 7, HEAD, {}, post, source=w.source)
            events = []
            publisher = types.SimpleNamespace(preflight=lambda: events.append('preflight'),
                                               reserve=lambda: events.append('reserve') or 'a' * 32)
            stack.enter_context(patch.object(transport, 'scoreboard_publisher', lambda: publisher))
            publication.prepare_review(transport, plan)
            assert events == ['preflight', 'reserve']
            assert not w.api.writes and (code / 'paid-input.lean').exists()
            receipt = publication.retain(w.source.key, 7, plan, w.ledger)
            assert json.loads(receipt.read_text())['backend_run'] == 'a' * 32

    def test_historical_receipt_finding_uses_head_bound_conversation(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
            w = workflow('forgejo', pathlib.Path(directory), stack)
            w.api.head = 'b' * 40
            captured = []
            publisher = types.SimpleNamespace(historical=True, publish=lambda body: captured.append(body) or {'id':900})
            stack.enter_context(patch.object(publication_transport.NativePublication,
                                            'scoreboard_publisher', lambda self: publisher))
            assert publish(w) == 0
            assert captured
            assert len(w.api.conversation) == 1
            assert '<!--tauceti-source-head:' + HEAD + '-->' in w.api.conversation[0]['body']


    def test_backend_requires_a_confirmed_positive_comment_id(self):
        for answer in (None, {}, {'id': True}, {'id': -1}):
            with self.subTest(answer=answer), tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
                w = workflow('forgejo', pathlib.Path(directory), stack)
                publisher = types.SimpleNamespace(publish=lambda body: answer)
                stack.enter_context(patch.object(publication_transport.NativePublication,
                                                'scoreboard_publisher', lambda self: publisher))
                assert publish(w) == 85
                assert json.loads(w.receipt.read_text())['state'] == 'prepared'

    def test_forgejo_keeps_close_notes_and_clearing_answers(self):
        # Forgejo has no thread resolution and no comment-write limit: a cleared finding is
        # still marked by editing its root, and a clearing contest answer is still posted.
        self.assertFalse(publication_transport.NativePublication.closes_by_resolving)
        self.assertTrue(publication_transport.NativePublication.posts_clearing_replies)
        self.assertTrue(publication_transport.GitHubPublication.closes_by_resolving)
        self.assertFalse(publication_transport.GitHubPublication.posts_clearing_replies)

    def test_required_root_then_board_and_idempotent_replay(self):
        for kind in ("github", "forgejo"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
                tmp_path = pathlib.Path(directory)
                w = workflow(kind, tmp_path, stack)
                assert publish(w) == 0
                assert len(w.source.findings(7)) == 1 and len(w.api.conversation) == 1
                state = json.loads(w.ledger.read_text())['prs']['7']
                assert state['published_head_sha'] == HEAD and 'pending_publication_head_sha' not in state
                assert state['state']['correctness']['thread']['comment_id'] == w.source.findings(7)[0]['id']
                writes = list(w.api.writes)
                assert publish(w) == 0 and w.api.writes == writes

    def test_lost_accepted_write_recovers_without_new_finding(self):
        for kind in ("github", "forgejo"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
                tmp_path = pathlib.Path(directory)
                w = workflow(kind, tmp_path, stack)
                w.api.lose_response = '/pulls/'
                assert publish(w) == 85
                assert len(w.source.findings(7)) == 1 and not w.api.conversation
                assert publication.recover(w.source.key, w.receipt.parent.parent, w.ledger)
                assert len(w.source.findings(7)) == 1 and len(w.api.conversation) == 1

    def test_stale_before_or_during_publication_withholds_board(self):
        for kind in ("github", "forgejo"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
                tmp_path = pathlib.Path(directory)
                w = workflow(kind, tmp_path, stack)
                w.api.move_after_root = True
                assert publish(w) == 82
                assert not w.api.conversation
                assert json.loads(w.receipt.read_text())['state'] == 'superseded'

    def test_actor_and_store_binding_survive_retention(self):
        for kind in ("github", "forgejo"):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
                tmp_path = pathlib.Path(directory)
                w = workflow(kind, tmp_path, stack)
                w.api.actor = dict(id=4, login='other')
                with self.assertRaisesRegex(ValueError, 'original publisher'):
                    publish(w)
                assert not w.api.writes
                with self.assertRaisesRegex(ValueError, 'source/store'):
                    publication.publish(w.source.key, w.receipt, tmp_path / 'foreign.json')

    def test_recovery_skips_a_live_producer_or_host_lease(self):
        for kind in ('github', 'forgejo'):
            for lease in ('live.lock', 'runner.lock'):
                with self.subTest(kind=kind, lease=lease), tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
                    w = workflow(kind, pathlib.Path(directory), stack)
                    with publication.workspace_lock(w.receipt.parent, lease):
                        assert not publication.recover(w.source.key, w.receipt.parent.parent, w.ledger)
                    assert not w.api.writes
                    assert publication.recover(w.source.key, w.receipt.parent.parent, w.ledger)

    def test_crash_before_retention_keeps_original_publisher(self):
        for kind in ('github', 'forgejo'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
                w = workflow(kind, pathlib.Path(directory), stack)
                w.receipt.unlink()
                (w.receipt.parent / 'review-context.json').write_text(json.dumps(dict(
                    source=publication.source_record(w.source), pr=7, head=HEAD, store=str(w.ledger),
                    publisher=w.source.publisher_key(), lifecycle=2)))
                w.api.actor = dict(id=4, login='other')
                with self.assertRaisesRegex(publication.PublicationBlocked, 'original identity'):
                    publication.recover(w.source.key, w.receipt.parent.parent, w.ledger)
                assert not w.api.writes
                assert json.loads(w.receipt.read_text())['actor'].endswith('3' if kind == 'forgejo' else 'author')

    def test_bad_retained_workspace_does_not_starve_other_paid_reviews(self):
        for kind in ('github', 'forgejo'):
            for problem in ('foreign-actor', 'malformed', 'threads-null', 'root-list'):
                with self.subTest(kind=kind, problem=problem), tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
                    w = workflow(kind, pathlib.Path(directory), stack)
                    good = w.receipt.parent.with_name('z-good')
                    w.receipt.parent.rename(good)
                    w.receipt = good / 'publication.json'
                    bad = good.with_name('a-blocked'); bad.mkdir()
                    value = json.loads(w.receipt.read_text())
                    value['actor'] = 'another-actor'
                    original = {'foreign-actor': json.dumps(value), 'malformed': '{not-json',
                                'threads-null': json.dumps(dict(value, actor=w.source.publisher_key(), threads=None)),
                                'root-list': '[]'}[problem]
                    (bad / 'publication.json').write_text(original)
                    assert publication.recover(w.source.key, good.parent, w.ledger)
                    assert json.loads(w.receipt.read_text())['state'] == 'published'
                    assert (bad / 'publication.json').read_text() == original
                    with self.assertRaises(publication.PublicationBlocked):
                        publication.recover(w.source.key, good.parent, w.ledger)

    def test_stale_paid_receipt_can_retire_without_its_former_publisher(self):
        for kind in ('github', 'forgejo'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
                w = workflow(kind, pathlib.Path(directory), stack)
                w.api.actor = dict(id=4, login='other')
                w.api.head = 'b' * 40
                assert publish(w) == 82
                assert json.loads(w.receipt.read_text())['state'] == 'superseded'
                assert not w.api.writes

    def test_unavailable_or_malformed_freshness_keeps_paid_output_pending(self):
        for kind in ('github', 'forgejo'):
            for row in (None, {}, {'state': 'open', 'head': {}}, {'state': 'unknown'}):
                with self.subTest(kind=kind, row=row), tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
                    w = workflow(kind, pathlib.Path(directory), stack)
                    cls = (publication_transport.GitHubPublication if kind == 'github'
                           else publication_transport.NativePublication)
                    with patch.object(cls, 'current_pull', return_value=row):
                        assert publish(w) == 85
                    assert json.loads(w.receipt.read_text())['state'] == 'prepared'
                    assert not w.api.writes

    def test_publisher_capture_never_guesses_bot_on_user_transport_failure(self):
        for token, message, known_installation in (
            ('ghp_fixture', 'HTTP 502: unavailable', False),
            ('ghp_fixture', 'Resource not accessible by integration (HTTP 403)', False),
            ('ghs_fixture', 'API rate limit exceeded (HTTP 403)', False),
            ('ghs_fixture', 'Resource not accessible by integration (HTTP 403)', True),
        ):
            with self.subTest(token=token, message=message), patch.dict('os.environ', {'GH_TOKEN': token}), patch.object(
                    post.subprocess, 'run', return_value=types.SimpleNamespace(returncode=1, stdout='', stderr=message)):
                if known_installation:
                    assert post.current_login() == post.REVIEW_BOT
                else:
                    from tauceti_tools.forge import Incomplete
                    with self.assertRaises(Incomplete):
                        post.current_login()

    def test_current_login_uses_bubble_publisher_only_for_bubble_user_route_refusal(self):
        from tauceti_tools.forge import Incomplete

        with patch.object(post.subprocess, 'run',
                          return_value=types.SimpleNamespace(returncode=0, stdout='{"login": "ericastor"}\n', stderr='')):
            assert post.current_login() == 'ericastor'

        for gh_config_dir, bubble_login, stdout, stderr, expected in (
            ('/etc/bubble/gh', 'ericastor', 'Path not recognized\n', 'gh: HTTP 403\n', 'ericastor'),
            ('/etc/bubble/gh', 'ericastor', '', 'HTTP 403: Path not recognized', 'ericastor'),
            ('/etc/bubble/gh', 'ericastor', 'Bad Gateway\n', 'gh: HTTP 502\n', None),
            ('/etc/bubble/gh', 'ericastor', '{"message":"API rate limit exceeded"}\n',
             'gh: API rate limit exceeded (HTTP 403)\n', None),
            ('/home/u/.config/gh', 'ericastor', 'Path not recognized\n', 'gh: HTTP 403\n', None),
            ('', 'ericastor', 'Path not recognized\n', 'gh: HTTP 403\n', None),
            ('/etc/bubble/gh', '', 'Path not recognized\n', 'gh: HTTP 403\n', None),
            ('/etc/bubble/gh', 'bad/login with space', 'Path not recognized\n', 'gh: HTTP 403\n', None),
        ):
            env = {'TAUCETI_BUBBLE_PUBLISHER_LOGIN': bubble_login}
            if gh_config_dir:
                env['GH_CONFIG_DIR'] = gh_config_dir
            else:
                env['GH_CONFIG_DIR'] = ''
            with self.subTest(gh_config_dir=gh_config_dir, bubble_login=bubble_login, stdout=stdout, stderr=stderr), \
                    patch.dict('os.environ', env), \
                    patch.object(post.subprocess, 'run',
                                 return_value=types.SimpleNamespace(returncode=1, stdout=stdout, stderr=stderr)):
                if expected is not None:
                    assert post.current_login() == expected
                else:
                    with self.assertRaises(Incomplete):
                        post.current_login()

    def test_obsolete_board_cleanup_cannot_undo_successful_publication(self):
        from tauceti_tools.forge import Incomplete

        for kind in ('github', 'forgejo'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
                w = workflow(kind, pathlib.Path(directory), stack)
                for _ in range(2):
                    w.api.conversation.append(w.api._row('<!--tauceti-scoreboard-->\nOld scoreboard'))
                plan = json.loads((w.receipt.parent / 'post_plan.json').read_text())
                transport = post.transport_for(w.source.key, 7, HEAD, plan, post)
                comment = transport.comment
                def mutate(method, *args, **kwargs):
                    if method == 'DELETE':
                        raise Incomplete('cleanup unavailable')
                    return comment(method, *args, **kwargs)
                with patch.object(transport, 'comment', side_effect=mutate):
                    assert post.execute_post(w.source.key, 7, plan, w.ledger, transport=transport) == 0
                assert json.loads(w.ledger.read_text())['prs']['7']['published_head_sha'] == HEAD

    def test_legacy_native_paid_receipt_recovers_without_new_inference(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
            w = workflow('forgejo', pathlib.Path(directory), stack)
            row = json.loads(w.receipt.read_text())
            for key in ('version', 'actor', 'repo'):
                row.pop(key)
            row['actor_id'] = 3
            row['threads'][0].update(new_position=1, old_position=0)
            w.receipt.write_text(json.dumps(row))
            (w.receipt.parent / 'diff.txt').unlink()
            assert publication.recover(w.source.key, w.receipt.parent.parent, w.ledger)
            assert len(w.source.findings(7)) == 1
            assert json.loads(w.ledger.read_text())['prs']['7']['published_head_sha'] == HEAD

    def test_native_conversation_edit_preserves_head_and_reply_identity(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
            w = workflow('forgejo', pathlib.Path(directory), stack)
            (w.receipt.parent / 'diff.txt').unlink()
            assert publish(w) == 0
            root = w.source.findings(7)[0]
            row = json.loads(w.receipt.read_text())
            row['state'] = 'prepared'
            row['threads'][0]['run_id'] = 'run-2'
            row['threads'][0]['body'] = row['threads'][0]['body'].replace('run-1', 'run-2')
            w.receipt.write_text(json.dumps(row))
            assert publish(w) == 0
            roots = w.source.findings(7)
            assert len(roots) == 1 and roots[0]['id'] == root['id']
            assert roots[0]['commit_id'] == HEAD and roots[0]['thread_kind'] == 'issue-comment'

    def test_failed_recovery_keeps_output_and_requests_publication_retry(self):
        for kind in ('github', 'forgejo'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
                w = workflow(kind, pathlib.Path(directory), stack)
                w.api.lose_response = '/pulls/'
                with self.assertRaises(publication.PublicationPending):
                    publication.recover(w.source.key, w.receipt.parent.parent, w.ledger)
                assert json.loads(w.receipt.read_text())['state'] == 'prepared'
                assert publication.recover(w.source.key, w.receipt.parent.parent, w.ledger)
                assert len(w.source.findings(7)) == 1

    def test_disabled_archive_survives_retention_and_recovery(self):
        for kind in ('github', 'forgejo'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
                w = workflow(kind, pathlib.Path(directory), stack)
                value = json.loads(w.receipt.read_text())
                value['archive_dir'] = ''
                w.receipt.write_text(json.dumps(value))
                assert publication.recover(w.source.key, w.receipt.parent.parent, w.ledger)
                assert not (w.ledger.parent / 'outbox').exists()

    def test_native_review_commit_is_authoritative_over_edited_body_metadata(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as stack:
            w = workflow('forgejo', pathlib.Path(directory), stack)
            assert publish(w) == 0
            next_head = 'b' * 40
            row = w.api.groups[0]['comments'][0]
            row['body'] = row['body'].replace(HEAD, next_head)
            transport = publication_transport.NativePublication(w.source.key, 7, next_head,
                {}, post, source=w.source)
            root = transport.roots()[0]
            assert root['head_sha'] == HEAD
            assert not transport.editable(root)


if __name__ == "__main__":
    unittest.main()
