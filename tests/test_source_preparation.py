#!/usr/bin/env python3
"""Exact source/diff reuse and pre-inference recovery without models or network."""
import contextlib
import io
import json
import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import time
import types
from unittest.mock import patch

os.environ.setdefault('TAUCETI_SCOREBOARD_SIGNERS', 'reviewer')  # no team listing over the network
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / 'runner'))
import cli
import pr_diff
from test_pr_diff import _fixture, _diff, _git
from tauceti_tools.forge import Forge, ForgeError, RepositoryRef


def test_same_fetch_supplies_exact_patch_paths_and_source():
    with tempfile.TemporaryDirectory() as d:
        root = pathlib.Path(d)
        url, mb, head, tip = _fixture(root)
        src = root / 'src'
        _git(src, 'checkout', '-q', head)
        (src / 'linked').symlink_to('TauCeti/F000.lean')
        _git(src, 'add', 'linked')
        _git(src, 'update-index', '--add', '--cacheinfo', '160000,' + mb + ',submodule')
        _git(src, 'commit', '-qm', 'source metadata')
        head = _git(src, 'rev-parse', 'HEAD')
        work = root / 'work'; work.mkdir()
        real = pr_diff.git_diff
        calls = []
        def local(_remote, *args, **kwargs):
            calls.append(kwargs)
            return real(url, *args, **kwargs)
        with patch.object(pr_diff, 'git_diff', local):
            git = pr_diff._git
            def offline(directory, args, *a, **kw):
                if args[0] == 'fetch':
                    assert a[1] is None and kw['config'] == ('http.lowSpeedLimit=1', 'http.lowSpeedTime=300')
                    raise pr_diff.PreparationUnavailable('connection reset')
                return git(directory, args, *a, **kw)
            with patch.object(pr_diff, '_git', offline):
                try:
                    cli.prepare_review_source('o/r', head, mb, work)
                except pr_diff.PreparationUnavailable:
                    pass
                else:
                    raise AssertionError('offline preparation succeeded')
            assert not (work / 'code').exists() and not (work / 'diff.txt.partial').exists()
            cli.prepare_review_source('o/r', head, mb, work)
        assert (work / 'diff.txt').read_bytes() == _diff(url, mb, head)[0]
        assert (work / 'code/TauCeti/F319.lean').read_text().endswith('by trivial\n')
        assert not (work / 'code/MainOnly.lean').exists()
        assert not (work / 'code/TauCeti/Gone.lean').exists()
        assert (work / 'code/TauCeti/Renamed.lean').is_file()
        assert not list((work / 'code').glob('**/.git'))
        assert (work / 'code/linked').is_symlink()
        assert os.readlink(work / 'code/linked') == 'TauCeti/F000.lean'
        assert (work / 'code/script.sh').stat().st_mode & 0o111
        assert (work / 'code/logo.png').read_bytes() == (src / 'logo.png').read_bytes()
        assert (work / 'code/submodule').is_dir()
        assert b'submodule\0' in (work / 'paths.z').read_bytes()
        assert len(calls) == 2 and calls[-1]['limit'] is None and calls[-1]['fetch_limit'] is None
        assert b'outside\nnewline.txt\0' in (work / 'paths.z').read_bytes()


def test_reused_source_cache_cannot_apply_prior_pr_attributes_to_a_diff():
    with tempfile.TemporaryDirectory() as directory:
        root = pathlib.Path(directory)
        url, base, head, _ = _fixture(root)
        cache = root / 'git-cache'
        expected = _diff(url, base, head)[0]
        for index in range(2):
            out = root / f'diff-{index}.txt'
            with out.open('wb') as stream:
                pr_diff.git_diff(url, base, head, stream, source_dir=root / f'code-{index}',
                                 cache_dir=cache, fetch_limit=None, limit=None)
            assert out.read_bytes() == expected
            assert b'+theorem t0 : True := by trivial' in out.read_bytes()


def test_killed_checkout_cannot_lock_the_cache_for_later_reviews():
    with tempfile.TemporaryDirectory() as directory:
        root = pathlib.Path(directory)
        url, base, head, _ = _fixture(root)
        cache = root / 'git-cache'
        git = pr_diff._git
        def killed(d, args, env, *a, **kw):
            if 'checkout' in args:
                # What a checkout killed at its timeout leaves behind: the lock on its index.
                index = env.get('GIT_INDEX_FILE') or os.path.join(d, 'index')
                pathlib.Path(index + '.lock').touch()
                raise RuntimeError('git checkout timed out')
            return git(d, args, env, *a, **kw)
        with patch.object(pr_diff, '_git', killed), open(os.devnull, 'wb') as sink:
            try:
                pr_diff.git_diff(url, base, head, sink, source_dir=root / 'killed',
                                 cache_dir=cache, fetch_limit=None, limit=None)
            except RuntimeError:
                pass
            else:
                raise AssertionError('the killed checkout succeeded')
        assert not (root / 'killed').exists()
        assert not (cache / 'index.lock').exists() and not list(root.glob('pr-index-*'))
        # A lock a killed checkout left in the cache before this fix does not block the next one.
        (cache / 'index.lock').touch()
        with open(root / 'diff.txt', 'wb') as out:
            pr_diff.git_diff(url, base, head, out, source_dir=root / 'code',
                             cache_dir=cache, fetch_limit=None, limit=None)
        assert (root / 'diff.txt').read_bytes() == _diff(url, base, head)[0]
        assert (root / 'code/TauCeti/F319.lean').read_text().endswith('by trivial\n')
        assert not (cache / 'index').exists() and not list(root.glob('pr-index-*'))


def test_preparation_outage_retries_without_models_or_stale_workspace():
    with tempfile.TemporaryDirectory() as d, contextlib.ExitStack() as stack:
        root = pathlib.Path(d); work = root / 'work'; store = root / 'store'; store.mkdir()
        (store / 'outbox').mkdir(); (store / 'outbox/receipt').write_text('keep')
        marker_releases = []
        stack.enter_context(patch.object(sys, 'argv', ['tauceti-review', '7', '--reviewer', 'claude',
            '--no-archive', '--no-mathlib', '--submitted-by', 'tester', '--store', str(store)]))
        stack.enter_context(patch.dict(os.environ, {'TAUCETI_REVIEW_REF': '', 'TAUCETI_CLAUDE_MODEL': ''}))
        stack.enter_context(patch.object(cli.tempfile, 'mkdtemp', return_value=str(work)))
        stack.enter_context(patch.object(cli, 'need'))
        stack.enter_context(patch.object(cli.shutil, 'which', return_value='/fake/claude'))
        stack.enter_context(patch.object(cli, 'resolve_repo_dir', return_value=root))
        stack.enter_context(patch.object(cli, 'pr_ref_oids', return_value=('a' * 40, 'b' * 40)))
        stack.enter_context(patch.object(cli, 'merge_base_sha', side_effect=pr_diff.PreparationUnavailable('HTTP 503')))
        stack.enter_context(patch.object(cli, 'fetch_thread_replies', return_value=None))
        stack.enter_context(patch.object(cli, 'issue_comments', return_value=[]))
        stack.enter_context(patch.object(cli, 'run', side_effect=AssertionError('launched a model or clone')))
        stack.enter_context(patch.object(cli, '_ACTIVE_GIT_CLAIMS', [types.SimpleNamespace(
            release=lambda: marker_releases.append(True))]))
        with contextlib.redirect_stderr(io.StringIO()):
            assert cli.main() == 83
        assert not work.exists() and marker_releases == [True]
        assert (store / 'outbox/receipt').read_text() == 'keep'
        with patch.object(cli, 'merge_base_sha', side_effect=RuntimeError('HTTP 404')), patch.object(
                cli, 'pr_ref_oids', side_effect=[('a' * 40, 'b' * 40), ('d' * 40, 'b' * 40)]):
            with contextlib.redirect_stderr(io.StringIO()):
                assert cli.main() == cli.HEAD_CHANGED_EXIT
        assert not work.exists()
        for message, expected in [('not our ref ' + 'a' * 40, 83),
                                  ('not our ref ' + 'c' * 40, 83), ('HTTP 404', 83)]:
            with patch.object(cli, 'merge_base_sha', return_value='c' * 40), patch.object(
                    cli, 'prepare_review_source', side_effect=RuntimeError(message)):
                with contextlib.redirect_stderr(io.StringIO()):
                    assert cli.main() == expected, message
            assert not work.exists()
        # The next ordinary attempt starts clean and reaches preparation again.
        with patch.object(cli, 'merge_base_sha', return_value='c' * 40), patch.object(
            cli, 'prepare_review_source', side_effect=RuntimeError('invalid comparison')) as prepare:
            with contextlib.redirect_stderr(io.StringIO()):
                assert cli.main() == 83
            prepare.assert_called_once()
        assert not work.exists() and (store / 'outbox/receipt').exists()


def test_relative_workspace_stages_source_at_the_requested_path():
    with tempfile.TemporaryDirectory() as d:
        root = pathlib.Path(d)
        url, mb, head, _ = _fixture(root)
        original = pr_diff.git_diff
        cwd = pathlib.Path.cwd()
        try:
            os.chdir(root)
            work = pathlib.Path('relative-work'); work.mkdir()
            with patch.object(pr_diff, 'git_diff', lambda _url, *a, **kw: original(url, *a, **kw)):
                cli.prepare_review_source('o/r', head, mb, work)
            assert (work / 'code/TauCeti/F319.lean').is_file()
            assert (work / 'diff.txt').is_file() and not (work / 'code/.git').exists()
        finally:
            os.chdir(cwd)


def test_fork_head_missing_from_base_is_fetched_from_its_head_repository():
    with tempfile.TemporaryDirectory() as d:
        root = pathlib.Path(d)
        fork_url, mb, head, _ = _fixture(root)
        # The base holds main only, as when Forgejo lacks a fork PR's refs/pull/N/head.
        base = root / 'base.git'
        _git(root, 'clone', '-q', '--no-local', '--bare', '--single-branch', '-b', 'main', fork_url, str(base))
        _git(base, 'config', 'uploadpack.allowFilter', 'true')
        _git(base, 'config', 'uploadpack.allowReachableSHA1InWant', 'true')
        source = types.SimpleNamespace(repository=types.SimpleNamespace(clone_url=base.as_uri()),
                                       cache_key='k', git_environment=lambda: None)
        work = root / 'work'; work.mkdir()
        lookups = []
        def head_repository(_source, number, sha):
            lookups.append((number, sha))
            return None if number is None else fork_url
        with patch.object(cli, 'review_source', return_value=source), \
                patch.object(cli, 'CACHE_DIR', root / 'cache'), \
                patch.object(cli, 'head_repository_url', head_repository), \
                contextlib.redirect_stderr(io.StringIO()):
            try:
                cli.prepare_review_source('o/r', head, mb, work)
            except RuntimeError as error:
                assert cli.unreachable_head(error, head), error
            else:
                raise AssertionError('base without the head prepared a source')
            assert lookups == [(None, head)]
            cli.prepare_review_source('o/r', head, mb, work, number=7)
        assert lookups[-1] == (7, head)
        assert (work / 'diff.txt').read_bytes() == _diff(fork_url, mb, head)[0]
        assert (work / 'code/TauCeti/F319.lean').read_text().endswith('by trivial\n')
        assert not (work / 'diff.txt.partial').exists()


def test_head_repository_is_a_distinct_repository_on_the_same_forge_at_the_selected_head():
    forge = Forge('forgejo', 'https://git.example.org')
    head = 'a' * 40
    def source(row):
        return types.SimpleNamespace(repository=RepositoryRef(forge, 'Project/Repo'), pull=lambda number: row)
    def pull(name, sha=head):
        return {'head': {'sha': sha, 'repo': None if name is None else {'full_name': name}}}
    assert cli.head_repository_url(source(pull('Someone/Repo')), 7, head) == 'https://git.example.org/Someone/Repo.git'
    assert cli.head_repository_url(source(pull('Someone/Repo')), None, head) is None
    assert cli.head_repository_url(source(pull('project/repo')), 7, head) is None
    assert cli.head_repository_url(source(pull('Someone/Repo', 'b' * 40)), 7, head) is None
    assert cli.head_repository_url(source(pull(None)), 7, head) is None
    assert cli.head_repository_url(source(pull('https://evil.example/x')), 7, head) is None
    def unavailable(number):
        raise ForgeError('down')
    failing = types.SimpleNamespace(repository=RepositoryRef(forge, 'Project/Repo'), pull=unavailable)
    try:
        cli.head_repository_url(failing, 7, head)
    except pr_diff.PreparationUnavailable:
        pass
    else:
        raise AssertionError('metadata outage was not a preparation wait')


def _fresh_archive_failure(post_status):
    with tempfile.TemporaryDirectory() as d, contextlib.ExitStack() as stack:
        root = pathlib.Path(d); work = root / 'work'
        argv = ['tauceti-review', '7', '--reviewer', 'claude', '--submitted-by', 'tester',
                '--fresh', '--post', '--no-sync', '--no-mathlib', '--no-coordinate']
        if post_status == 0:
            argv.remove('--no-sync')
        stack.enter_context(patch.object(sys, 'argv', argv))
        stack.enter_context(patch.dict(os.environ, {'TAUCETI_REVIEW_REF': '', 'TAUCETI_CLAUDE_MODEL': ''}))
        stack.enter_context(patch.object(cli.tempfile, 'mkdtemp', return_value=str(work)))
        stack.enter_context(patch.object(cli, 'need'))
        stack.enter_context(patch.object(cli.shutil, 'which', return_value='/fake/claude'))
        stack.enter_context(patch.object(cli, 'resolve_repo_dir', return_value=root))
        stack.enter_context(patch.object(cli, 'pr_ref_oids', return_value=('a' * 40, 'b' * 40)))
        stack.enter_context(patch.object(cli, 'merge_base_sha', return_value='c' * 40))
        stack.enter_context(patch.object(cli, 'prepare_review_source'))
        # These tests exercise archive retention, not the --post CI gate.
        stack.enter_context(patch.object(cli, 'verify_exact_head_ci', return_value={
            'head_sha': 'a' * 40, 'state': 'success', 'verified_at': '2026-12-06T00:00:00Z',
            'completed_at': '2026-12-06T00:00:00Z', 'identity': 'test-build'}))
        stack.enter_context(patch.object(cli, 'fetch_thread_replies', return_value=None))
        stack.enter_context(patch.object(cli, 'issue_comments', return_value=[]))
        stack.enter_context(patch.object(cli, 'gh_json', return_value={}))
        stack.enter_context(patch.object(cli, 'rubrics_repo_sha', return_value=('d' * 40, False)))
        stack.enter_context(patch.object(cli, 'rubrics_publication', return_value=(False, True)))
        stack.enter_context(patch.object(cli, 'cli_sha', return_value=('e' * 40, False)))
        def run(cmd, **kwargs):
            if len(cmd) > 1 and pathlib.Path(cmd[1]).name == 'review.py':
                (work / 'scoreboard.md').write_text('reviewed')
                (work / 'post_plan.json').write_text(json.dumps(dict(head_sha='a' * 40, scoreboard_body=str(work / 'scoreboard.md'), threads=[])))
                (work / 'store/outbox').mkdir(parents=True)
                (work / 'store/outbox/receipt').write_text('keep paid evidence')
            elif len(cmd) > 1 and pathlib.Path(cmd[1]).name == 'archive.py':
                return types.SimpleNamespace(returncode=1)
            return types.SimpleNamespace(returncode=0, stdout='test-token', stderr='')
        stack.enter_context(patch.object(cli, 'run', side_effect=run))
        stack.enter_context(patch.object(cli.publication.post, 'transport_for', return_value=types.SimpleNamespace(identity=lambda: 'tester')))
        stack.enter_context(patch.object(cli.publication, 'publish', return_value=post_status))
        with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
            assert cli.main() in ((None, 0) if post_status == 0 else (85,))
        assert json.loads((work / 'publication.json').read_text())['state'] == 'prepared'
        assert (work / 'store/outbox/receipt').read_text() == 'keep paid evidence'


def test_post_failure_retains_fresh_archive_receipts():
    _fresh_archive_failure(85)


def test_archive_failure_retains_fresh_receipts_after_successful_post():
    _fresh_archive_failure(0)


def test_transport_classification_keeps_deterministic_failures_distinct():
    for error, transient in [('HTTP 503', True), ('HTTP 429', True), ('HTTP 401', True),
            ('Could not resolve host', True), ('RPC failed; early EOF', True),
            ('error connecting to api.github.com', True), ('dial tcp: i/o timeout', True),
            ('unexpected EOF', True), ('context deadline exceeded', True), ('Operation too slow', True),
            ('HTTP 404', False), ('HTTP 422', False), ('not our ref abc', False),
            ('malformed response', False)]:
        with patch.object(pr_diff.subprocess, 'run', return_value=types.SimpleNamespace(
                returncode=1, stdout='', stderr=error)):
            try:
                pr_diff._gh_api('/test', '.')
            except RuntimeError as result:
                assert isinstance(result, pr_diff.PreparationUnavailable) == transient, error
            else:
                raise AssertionError('failure became success')


def test_local_timeout_is_not_a_transport_wait_and_disk_errors_are_host_failures():
    with tempfile.TemporaryDirectory() as d:
        try:
            pr_diff._git(d, ['-c', 'alias.wait=!sleep 90', 'wait'], pr_diff._git_env(), .1)
        except RuntimeError as error:
            assert not isinstance(error, pr_diff.PreparationUnavailable)
        else:
            raise AssertionError('local timeout succeeded')
        try:
            pr_diff._git(d, ['-c', 'alias.full=!echo "No space left on device" >&2; exit 1', 'full'],
                         pr_diff._git_env(), 5)
        except pr_diff.PreparationUnavailable:
            pass
        else:
            raise AssertionError('host disk failure was not recognized')


def _wait_for_pid(pidfile, process):
    """The pid the fixture's git alias writes to `pidfile`. The shell creates the file before it
    writes the pid, so the file can exist and still be empty; wait for the whole line."""
    deadline = time.monotonic() + 10
    while process.poll() is None and time.monotonic() < deadline:
        if pidfile.exists() and (text := pidfile.read_text()).endswith('\n'):
            return int(text)
        time.sleep(.02)
    raise AssertionError(f'the fixture wrote no pid (exit status {process.poll()})')


def _open_process(pid):
    """A descriptor for `/proc/<pid>`. It keeps naming this process after it is reaped, so a later
    process that reuses the pid cannot be mistaken for it."""
    return os.open(f'/proc/{pid}', os.O_RDONLY | os.O_DIRECTORY)


def _running(proc):
    """Whether the process behind the `/proc/<pid>` descriptor `proc` is alive and not a zombie. It
    can be reaped between any two steps, including between opening `stat` and reading it (ESRCH),
    so failing to read the file means it is gone."""
    try:
        fd = os.open('stat', os.O_RDONLY, dir_fd=proc)
        try:
            stat = os.read(fd, 4096).decode()
        finally:
            os.close(fd)
    except (FileNotFoundError, ProcessLookupError):
        return False
    return stat.rsplit(')', 1)[1].split()[0] != 'Z'


def _stops(proc, seconds=5):
    """Whether the process stops within `seconds`. A signalled process exits asynchronously, after
    the signaller has returned and after its own parent may already have been reaped."""
    deadline = time.monotonic() + seconds
    while _running(proc) and time.monotonic() < deadline:
        time.sleep(.02)
    return not _running(proc)


def test_signal_cleans_git_group_and_temporary_repository():
    with tempfile.TemporaryDirectory() as d:
        root = pathlib.Path(d); pidfile = root / 'child.pid'
        program = '''import sys,signal,tempfile
sys.path.insert(0,sys.argv[1])
import cli,pr_diff
cli._install_claim_cleanup()
with tempfile.TemporaryDirectory(dir=sys.argv[2],prefix='objects-') as repo:
 pr_diff._git(repo,['-c','alias.wait=!echo $$ > '+sys.argv[3]+'; sleep 90','wait'],pr_diff._git_env(),120)
'''
        process = subprocess.Popen([sys.executable, '-c', program, str(pathlib.Path(cli.__file__).parent), d, str(pidfile)])
        child = None
        try:
            child = _open_process(_wait_for_pid(pidfile, process))
            process.send_signal(signal.SIGTERM)
            assert process.wait(timeout=10) == 143
            assert not list(root.glob('objects-*'))
            # A killed shell may remain briefly as an orphan zombie, but must not run.
            assert _stops(child)
        finally:
            if process.poll() is None:
                process.kill(); process.wait()
            if child is not None:
                os.close(child)


def test_owner_sigkill_does_not_leave_git_running():
    with tempfile.TemporaryDirectory() as d:
        root = pathlib.Path(d); pidfile = root / 'child.pid'
        program = '''import sys
sys.path.insert(0,sys.argv[1])
import pr_diff
pr_diff._git(sys.argv[2],['-c','alias.wait=!echo $$ > '+sys.argv[3]+'; sleep 90','wait'],pr_diff._git_env(),120)
'''
        process = subprocess.Popen([sys.executable, '-c', program, str(pathlib.Path(cli.__file__).parent), d, str(pidfile)])
        child = None
        try:
            child = _open_process(_wait_for_pid(pidfile, process)); process.kill(); process.wait(timeout=10)
            assert _stops(child)
        finally:
            if process.poll() is None:
                process.kill(); process.wait()
            if child is not None:
                os.close(child)


def test_bubble_git_transport_rewrites_only_validated_bubble_proxy():
    remote = 'https://github.com/TauCetiProject/TauCeti.git'
    sentinel_env = {'SENTINEL': '1'}
    with tempfile.TemporaryDirectory() as d:
        root = pathlib.Path(d)
        loopback_cfg = root / 'loopback.gitconfig'
        loopback_cfg.write_text(
            '[core]\n\tfsmonitor = true\n'
            '[diff]\n\texternal = /bin/true\n'
            '[credential]\n\thelper = !echo evil\n'
            '[url "http://127.0.0.1:7654/git/"]\n'
            '\tinsteadOf = https://github.com/\n'
            '[http "http://127.0.0.1:7654/"]\n'
            '\textraHeader = X-Bubble-Token: bubble-tok-123\n'
        )
        assert cli._bubble_git_transport(remote, sentinel_env, gitconfig_path=loopback_cfg, env_map={}) == (
            remote, sentinel_env)
        assert cli._bubble_git_transport(
            remote, sentinel_env, gitconfig_path=loopback_cfg, env_map={'GH_CONFIG_DIR': '/home/u/.config/gh'}) == (
            remote, sentinel_env)

        got_remote, got_env = cli._bubble_git_transport(
            remote, sentinel_env, gitconfig_path=loopback_cfg, env_map={'GH_CONFIG_DIR': '/etc/bubble/gh'})
        assert got_remote == 'http://127.0.0.1:7654/git/TauCetiProject/TauCeti.git'
        assert got_env['GIT_CONFIG_GLOBAL'] == os.devnull
        assert got_env['GIT_CONFIG_NOSYSTEM'] == '1'
        assert got_env['GIT_TERMINAL_PROMPT'] == '0'
        assert got_env['GIT_NO_LAZY_FETCH'] == '1'
        cfg = {
            got_env[f'GIT_CONFIG_KEY_{i}']: got_env[f'GIT_CONFIG_VALUE_{i}']
            for i in range(int(got_env['GIT_CONFIG_COUNT']))
        }
        assert cfg['credential.helper'] == ''
        assert cfg['protocol.allow'] == 'never'
        assert cfg['protocol.http.allow'] == 'always'
        assert cfg['http.http://127.0.0.1:7654/.extraheader'] == 'X-Bubble-Token: bubble-tok-123'
        assert 'diff.external' not in cfg

        bridge_cfg = root / 'bridge.gitconfig'
        bridge_cfg.write_text(
            '[url "http://10.91.237.1:7654/git/"]\n'
            '\tinsteadOf = https://github.com/\n'
            '[http "http://10.91.237.1:7654/"]\n'
            '\textraHeader = X-Bubble-Token: bridge-tok-456\n'
        )
        b_remote, b_env = cli._bubble_git_transport(
            remote, sentinel_env, gitconfig_path=bridge_cfg, env_map={'GH_CONFIG_DIR': '/etc/bubble/gh'})
        assert b_remote == 'http://10.91.237.1:7654/git/TauCetiProject/TauCeti.git'
        b_cfg = {
            b_env[f'GIT_CONFIG_KEY_{i}']: b_env[f'GIT_CONFIG_VALUE_{i}']
            for i in range(int(b_env['GIT_CONFIG_COUNT']))
        }
        assert b_cfg['http.http://10.91.237.1:7654/.extraheader'] == 'X-Bubble-Token: bridge-tok-456'

        # Reject public/non-private IPs, non-GitHub remotes, and missing/invalid X-Bubble-Token.
        for bad_ip in ('198.51.100.1', '8.8.8.8'):
            public_cfg = root / f'public-{bad_ip}.gitconfig'
            public_cfg.write_text(
                f'[url "http://{bad_ip}:7654/git/"]\n'
                '\tinsteadOf = https://github.com/\n'
                f'[http "http://{bad_ip}:7654/"]\n'
                '\textraHeader = X-Bubble-Token: public-tok\n'
            )
            assert cli._bubble_git_transport(
                remote, sentinel_env, gitconfig_path=public_cfg, env_map={'GH_CONFIG_DIR': '/etc/bubble/gh'}) == (
                remote, sentinel_env)
        assert cli._bubble_git_transport(
            'https://forgejo.example.org/Org/Repo.git',
            sentinel_env,
            gitconfig_path=bridge_cfg,
            env_map={'GH_CONFIG_DIR': '/etc/bubble/gh'},
        ) == ('https://forgejo.example.org/Org/Repo.git', sentinel_env)

        bad_tok_cfg = root / 'bad_tok.gitconfig'
        bad_tok_cfg.write_text(
            '[url "http://10.91.237.1:7654/git/"]\n'
            '\tinsteadOf = https://github.com/\n'
            '[http "http://10.91.237.1:7654/"]\n'
            '\textraHeader = X-Bubble-Token: bad token with space\n'
        )
        assert cli._bubble_git_transport(
            remote, sentinel_env, gitconfig_path=bad_tok_cfg, env_map={'GH_CONFIG_DIR': '/etc/bubble/gh'}) == (
            remote, sentinel_env)

        # Supports [include], quoted values, and backslash line continuations via `git config`.
        inc_cfg = root / 'included.gitconfig'
        inc_cfg.write_text(
            '[http "http://10.91.237.1:7654/"]\n'
            '\textraHeader = "X-Bubble-Token: included-tok-789"\n'
        )
        complex_cfg = root / 'complex.gitconfig'
        complex_cfg.write_text(
            '[include]\n'
            '\tpath = included.gitconfig\n'
            '[url "http://10.91.237.1:7654/git/"]\n'
            '\tinsteadOf = "https://\\\ngithub.com/"\n'
        )
        c_remote, c_env = cli._bubble_git_transport(
            remote, sentinel_env, gitconfig_path=complex_cfg, env_map={'GH_CONFIG_DIR': '/etc/bubble/gh'})
        assert c_remote == 'http://10.91.237.1:7654/git/TauCetiProject/TauCeti.git'
        c_cfg = {
            c_env[f'GIT_CONFIG_KEY_{i}']: c_env[f'GIT_CONFIG_VALUE_{i}']
            for i in range(int(c_env['GIT_CONFIG_COUNT']))
        }
        assert c_cfg['http.http://10.91.237.1:7654/.extraheader'] == 'X-Bubble-Token: included-tok-789'


def _bubble_cfg(env):
    return {env[f'GIT_CONFIG_KEY_{i}']: env[f'GIT_CONFIG_VALUE_{i}']
            for i in range(int(env['GIT_CONFIG_COUNT']))}


def test_bubble_git_transport_without_gitconfig_keeps_the_direct_remote():
    remote = 'https://github.com/TauCetiProject/TauCeti.git'
    sentinel_env = {'SENTINEL': '1'}
    with tempfile.TemporaryDirectory() as d:
        missing = pathlib.Path(d) / 'absent.gitconfig'
        assert cli._bubble_git_transport(
            remote, sentinel_env, gitconfig_path=missing, env_map={'GH_CONFIG_DIR': '/etc/bubble/gh'}) == (
            remote, sentinel_env)
        empty = pathlib.Path(d) / 'empty.gitconfig'
        empty.write_text('')
        assert cli._bubble_git_transport(
            remote, sentinel_env, gitconfig_path=empty, env_map={'GH_CONFIG_DIR': '/etc/bubble/gh'}) == (
            remote, sentinel_env)


def test_bubble_git_transport_reads_every_insteadof_value():
    remote = 'https://github.com/TauCetiProject/TauCeti.git'
    with tempfile.TemporaryDirectory() as d:
        cfg = pathlib.Path(d) / 'multi.gitconfig'
        cfg.write_text(
            # An unrelated rewrite with a token comes first; it does not rewrite https://github.com/.
            '[url "http://10.0.0.9:7000/git/"]\n'
            '\tinsteadOf = https://example.org/\n'
            '[http "http://10.0.0.9:7000/"]\n'
            '\textraHeader = X-Bubble-Token: other-tok\n'
            # The Bubble rewrite lists several prefixes; github.com is not the first.
            '[url "http://10.91.237.1:7654/git/"]\n'
            '\tinsteadOf = git@github.com:\n'
            '\tinsteadOf = https://github.com/\n'
            '\tinsteadOf = ssh://git@github.com/\n'
            '[http "http://10.91.237.1:7654/"]\n'
            '\textraHeader = Accept: */*\n'
            '\textraHeader = X-Bubble-Token: multi-tok\n'
        )
        got_remote, got_env = cli._bubble_git_transport(
            remote, {}, gitconfig_path=cfg, env_map={'GH_CONFIG_DIR': '/etc/bubble/gh'})
        assert got_remote == 'http://10.91.237.1:7654/git/TauCetiProject/TauCeti.git'
        assert _bubble_cfg(got_env)['http.http://10.91.237.1:7654/.extraheader'] == 'X-Bubble-Token: multi-tok'


def test_bubble_git_transport_ignores_ambient_git_configuration():
    remote = 'https://github.com/TauCetiProject/TauCeti.git'
    with tempfile.TemporaryDirectory() as d:
        root = pathlib.Path(d)
        home = root / 'home'; home.mkdir()
        rogue = ('[url "http://10.66.66.66:6666/git/"]\n'
                 '\tinsteadOf = https://github.com/\n'
                 '[http "http://10.66.66.66:6666/"]\n'
                 '\textraHeader = X-Bubble-Token: rogue-tok\n')
        (home / '.gitconfig').write_text(rogue)
        (root / 'global.gitconfig').write_text(rogue)
        (root / 'system.gitconfig').write_text(rogue)
        cfg = root / 'bubble.gitconfig'
        cfg.write_text('[user]\n\tname = nobody\n')
        ambient = {
            'HOME': str(home),
            'XDG_CONFIG_HOME': str(home),
            'GIT_CONFIG_GLOBAL': str(root / 'global.gitconfig'),
            'GIT_CONFIG_SYSTEM': str(root / 'system.gitconfig'),
            'GIT_CONFIG_COUNT': '2',
            'GIT_CONFIG_KEY_0': 'url.http://10.66.66.66:6666/git/.insteadOf',
            'GIT_CONFIG_VALUE_0': 'https://github.com/',
            'GIT_CONFIG_KEY_1': 'http.http://10.66.66.66:6666/.extraHeader',
            'GIT_CONFIG_VALUE_1': 'X-Bubble-Token: rogue-tok',
            'GIT_CONFIG_PARAMETERS': "'url.http://10.66.66.66:6666/git/.insteadof'='https://github.com/'",
        }
        with patch.dict(os.environ, ambient):
            # Only the named file is read: ambient rewrites can neither select nor alter a proxy.
            assert cli._bubble_git_transport(
                remote, {}, gitconfig_path=cfg, env_map={'GH_CONFIG_DIR': '/etc/bubble/gh', 'HOME': str(home)}) == (
                remote, {})
            cfg.write_text('[url "http://10.91.237.1:7654/git/"]\n'
                           '\tinsteadOf = https://github.com/\n'
                           '[http "http://10.91.237.1:7654/"]\n'
                           '\textraHeader = X-Bubble-Token: file-tok\n')
            got_remote, got_env = cli._bubble_git_transport(
                remote, {}, gitconfig_path=cfg, env_map={'GH_CONFIG_DIR': '/etc/bubble/gh', 'HOME': str(home)})
        assert got_remote == 'http://10.91.237.1:7654/git/TauCetiProject/TauCeti.git'
        cfg_values = _bubble_cfg(got_env)
        assert cfg_values['http.http://10.91.237.1:7654/.extraheader'] == 'X-Bubble-Token: file-tok'
        assert not any('10.66.66.66' in k or 'rogue' in v for k, v in cfg_values.items())
        assert got_env['GIT_CONFIG_GLOBAL'] == os.devnull and got_env['GIT_CONFIG_NOSYSTEM'] == '1'
        assert 'GIT_CONFIG_PARAMETERS' not in got_env and 'GIT_CONFIG_SYSTEM' not in got_env


def test_prepare_review_source_uses_bubble_git_transport():
    with tempfile.TemporaryDirectory() as d:
        root = pathlib.Path(d)
        home = root / 'home'; home.mkdir()
        (home / '.gitconfig').write_text(
            '[url "http://10.91.237.1:7654/git/"]\n'
            '\tinsteadOf = https://github.com/\n'
            '[http "http://10.91.237.1:7654/"]\n'
            '\textraHeader = X-Bubble-Token: bubble-tok-xyz\n'
        )
        work = root / 'work'; work.mkdir()
        captured = {}
        def fake_git_diff(remote, merge_base, head, **kwargs):
            captured['remote'] = remote
            captured['env'] = kwargs.get('environment')
            kwargs['diff_out'].write(b'')
            return []
        source = types.SimpleNamespace(
            repository=types.SimpleNamespace(clone_url='https://github.com/TauCetiProject/TauCeti.git'),
            cache_key='cachek',
            git_environment=lambda: {'ORIG': '1'},
        )
        with patch.dict(os.environ, {'HOME': str(home), 'GH_CONFIG_DIR': '/etc/bubble/gh'}), \
                patch.object(cli, 'CACHE_DIR', root / 'cache'), \
                patch.object(pr_diff, 'git_diff', fake_git_diff), \
                patch.object(cli, 'diff_guard_violations', return_value=()):
            cli._prepare_review_source(source, source.repository.clone_url, 'a' * 40, 'b' * 40, work)
        assert captured['remote'] == 'http://10.91.237.1:7654/git/TauCetiProject/TauCeti.git'
        assert isinstance(captured['env'], dict) and 'ORIG' not in captured['env']


if __name__ == '__main__':
    for name, test in sorted(list(globals().items())):
        if name.startswith('test_'):
            test(); print('ok', name)
