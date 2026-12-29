#!/usr/bin/env python3

import importlib.util
import base64
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


SPEC = importlib.util.spec_from_file_location('fixer', Path(__file__).with_name('fixer.py'))
fixer = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = fixer
SPEC.loader.exec_module(fixer)


def kimi_auth(access='secret'):
    return (json.dumps({'kimi-coding': {
        'type': 'oauth', 'access': access, 'refresh': 'refresh-secret',
        'expires': 1900000000000,
    }}) + '\n').encode()


class FixerTests(unittest.TestCase):
    def run_env(self):
        env = {
            name: name.lower()
            for name in (
                'GORN_API',
                'S3_ENDPOINT',
                'AWS_ACCESS_KEY_ID',
                'AWS_SECRET_ACCESS_KEY',
                'ETCD_PERSIST_ENDPOINTS',
                'GIT_USER',
                'IX_FIXER_KIMI_GORN_API',
                'IX_FIXER_KIMI_S3_ENDPOINT',
                'IX_FIXER_KIMI_MOLOT_RESOLVE',
                'IX_FIXER_GENERATION',
            )
        }
        env['IX_FIXER_GENERATION'] = fixer.FIXER_GENERATION
        return env

    def init_git_repo(self, root):
        repo = Path(root) / 'repo'
        subprocess.run(('git', 'init', '-q', str(repo)), check=True)
        subprocess.run(('git', 'config', 'user.name', 'test'), cwd=repo, check=True)
        subprocess.run(('git', 'config', 'user.email', 'test@example.invalid'), cwd=repo, check=True)
        (repo / 'README').write_text('base\n')
        subprocess.run(('git', 'add', 'README'), cwd=repo, check=True)
        subprocess.run(
            ('git', '-c', 'commit.gpgsign=false', 'commit', '-q', '-m', 'base'),
            cwd=repo,
            check=True,
        )
        base = subprocess.check_output(
            ('git', 'rev-parse', 'HEAD'), cwd=repo, text=True,
        ).strip()
        return repo, base

    def commit_file(self, repo, path, contents, message):
        (repo / path).write_text(contents)
        subprocess.run(('git', 'add', path), cwd=repo, check=True)
        subprocess.run(
            ('git', '-c', 'commit.gpgsign=false', 'commit', '-q', '-m', message),
            cwd=repo,
            check=True,
        )
        return subprocess.check_output(
            ('git', 'rev-parse', 'HEAD'), cwd=repo, text=True,
        ).strip()

    def test_target_failure_recognizes_colored_molot_marker(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'log'
            path.write_bytes(b'\x1b[91mnode failed: package exploded\x1b[0m\n')
            self.assertTrue(fixer.has_target_failure(path))

    def test_infrastructure_failure_does_not_spend_agent(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'log'
            path.write_text('abort: S3 is unavailable\n')
            self.assertFalse(fixer.has_target_failure(path))

    def test_summary_keeps_only_direct_failure_markers(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'log'
            path.write_text(
                '{1/3} BROKEN BY DEP deadbeef /ix/store/dependent\n'
                '---- stderr of failed node /ix/store/root ----\n'
                'node failed: root cause\n'
            )
            self.assertEqual(
                fixer.failure_summary(path),
                '---- stderr of failed node /ix/store/root ----\n'
                'node failed: root cause',
            )

    def test_molot_env_keeps_molot_credentials(self):
        env = {
            'AWS_ACCESS_KEY_ID': 'molot-key',
            'AWS_SECRET_ACCESS_KEY': 'molot-secret',
            'KIMI_AUTH_B64': 'must-not-leak',
        }

        got = fixer.molot_env(env)

        self.assertEqual(got['IX_EXEC_KIND'], 'molot')
        self.assertEqual(got['AWS_ACCESS_KEY_ID'], 'molot-key')
        self.assertEqual(got['AWS_SECRET_ACCESS_KEY'], 'molot-secret')
        self.assertEqual(got['S3_BUCKET'], 'molot')
        self.assertNotIn('MOLOT_CACHE', got)
        self.assertNotIn('KIMI_AUTH_B64', got)

    def test_prompt_asks_for_one_local_commit_without_publication(self):
        prompt = fixer.kimi_prompt(' '.join(fixer.IX_TARGETS), 'node failed: root')
        compact = ' '.join(prompt.split())
        self.assertIn('./ix build --seed=1 set/ci/tier/0 set/ci/tier/1', compact)
        self.assertIn('./ix build <package> --seed=1', compact)
        self.assertIn('as often as needed', compact)
        self.assertIn('until that build exits zero', compact)
        self.assertIn('one local commit with a concise factual message', compact)
        self.assertIn('prefer fixing that dependency', compact)
        self.assertIn('only one consumer is incompatible', compact)
        self.assertIn('Revert the dependency update only', compact)
        self.assertIn('add the `noauto` marker', compact)
        self.assertNotIn('Repository HEAD', prompt)
        self.assertNotIn('without -k', prompt)
        self.assertNotIn('supervisor', prompt)
        self.assertNotIn('credentials', prompt)
        self.assertNotIn('Do not fetch', prompt)
        self.assertNotIn('IX_EXEC_KIND', prompt)
        self.assertNotIn('build <package> -k', prompt)

    def test_fixer_targets_include_tiers_zero_and_one(self):
        self.assertEqual(fixer.IX_TARGETS, ('set/ci/tier/0', 'set/ci/tier/1'))

        proc = mock.Mock()
        proc.stdout = io.BytesIO(b'green\n')
        proc.wait.return_value = 0

        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(fixer.subprocess, 'Popen', return_value=proc) as popen, \
             mock.patch.object(fixer, 'stream_file'):
            repo = Path(td)
            env = self.run_env()
            env['IX_FIXER_TARGET'] = 'set/ci'
            fixer.run_build(repo, env)

        self.assertEqual(
            popen.call_args.args[0],
            ('./ix', 'build', '--seed=1', 'set/ci/tier/0', 'set/ci/tier/1'),
        )

    def test_build_stops_at_first_direct_failure(self):
        proc = mock.Mock()
        proc.stdout = io.BytesIO(
            b'ready\n'
            b'\x1b[91mnode failed: direct root cause\x1b[0m\n'
            b'must not be consumed\n'
        )

        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(fixer.subprocess, 'Popen', return_value=proc), \
             mock.patch.object(fixer, 'stop_process_group', return_value=-15) as stop, \
             mock.patch.object(fixer, 'stream_file'):
            repo = Path(td)
            returncode, build_log = fixer.run_build(repo, self.run_env())
            build_log_bytes = build_log.read_bytes()

        self.assertEqual(returncode, -15)
        self.assertEqual(
            build_log_bytes,
            b'ready\n\x1b[91mnode failed: direct root cause\x1b[0m\n',
        )
        stop.assert_called_once_with(proc)

    def test_stop_process_group_terminates_the_session(self):
        proc = mock.Mock(pid=1234, returncode=None)
        proc.poll.return_value = None
        proc.wait.return_value = -signal.SIGTERM

        with mock.patch.object(fixer.os, 'killpg') as killpg:
            returncode = fixer.stop_process_group(proc)

        self.assertEqual(returncode, -signal.SIGTERM)
        killpg.assert_called_once_with(1234, signal.SIGTERM)
        proc.wait.assert_called_once_with(timeout=fixer.BUILD_STOP_TIMEOUT_S)

    def test_kimi_runs_noninteractively_without_external_profile(self):
        cmd = fixer.kimi_command(Path('/work/ix'), Path('/work/auth.json'))
        self.assertEqual(cmd, (
            'timeout', '7200', 'batcher', '-auth', '/work/auth.json',
            '-model', 'k3.1-pro', '-effort', 'max', '-C', '/work/ix',
        ))
        self.assertNotIn('wirez', cmd)

    def test_kimi_auth_is_materialized_privately(self):
        auth = kimi_auth()

        with tempfile.TemporaryDirectory() as td:
            home = fixer.materialize_kimi_home(
                Path(td),
                auth,
            )
            auth_path = home / 'auth.json'
            config_path = home / 'config.toml'
            self.assertEqual(auth_path.read_bytes(), auth)
            self.assertFalse(config_path.exists())
            self.assertEqual(home.stat().st_mode & 0o777, 0o700)
            self.assertEqual(auth_path.stat().st_mode & 0o777, 0o600)

    def test_kimi_auth_etcd_envelope_is_authenticated(self):
        auth = kimi_auth()
        key = bytes(range(32))
        seed_hash = '1' * 64
        encrypted = fixer.encrypt_kimi_auth(auth, key, seed_hash)
        decrypted, got_seed_hash = fixer.decrypt_kimi_auth(encrypted, key)
        self.assertEqual(decrypted, auth)
        self.assertEqual(got_seed_hash, seed_hash)

        envelope = json.loads(encrypted)
        tag = bytearray(base64.b64decode(envelope['tag']))
        tag[0] ^= 1
        envelope['tag'] = base64.b64encode(tag).decode()

        with self.assertRaisesRegex(
            fixer.InfrastructureFailure,
            'authentication failed',
        ):
            fixer.decrypt_kimi_auth(json.dumps(envelope).encode(), key)

    def test_kimi_auth_key_rotation_uses_bootstrap(self):
        auth = kimi_auth('old')
        encrypted = fixer.encrypt_kimi_auth(auth, bytes(range(32)), '1' * 64)
        self.assertEqual(
            fixer.decrypt_kimi_auth(encrypted, bytes(range(1, 33))),
            (None, None),
        )

    def test_kimi_auth_loads_rotated_runtime_from_etcd(self):
        new_auth = kimi_auth('new')
        key = bytes(range(32))
        encrypted = fixer.encrypt_kimi_auth(
            new_auth,
            key,
            '1' * 64,
        )

        with mock.patch.object(fixer, 'load_kimi_wrapping_key', return_value=key), \
             mock.patch.object(fixer, 'read_kimi_auth_etcd', return_value=encrypted):
            got, got_key, seed_hash = fixer.load_kimi_auth(self.run_env())

        self.assertEqual(got, new_auth)
        self.assertEqual(got_key, key)
        self.assertEqual(seed_hash, '1' * 64)

    def test_kimi_auth_missing_or_wrong_provider_fails(self):
        with mock.patch.object(fixer, 'load_kimi_wrapping_key', return_value=bytes(range(32))), \
             mock.patch.object(fixer, 'read_kimi_auth_etcd', return_value=b''):
            with self.assertRaisesRegex(fixer.InfrastructureFailure, 'not provisioned'):
                fixer.load_kimi_auth(self.run_env())

        with self.assertRaisesRegex(fixer.InfrastructureFailure, 'kimi-coding OAuth'):
            fixer.validate_kimi_auth(b'{"tokens":{"access_token":"secret"}}')

        mixed = json.loads(kimi_auth())
        mixed['openai-codex'] = {'access': 'unrelated'}

        with self.assertRaisesRegex(fixer.InfrastructureFailure, 'other providers'):
            fixer.validate_kimi_auth(json.dumps(mixed).encode())

    def test_kimi_auth_uses_persistent_etcd(self):
        env = self.run_env()
        env['ETCDCTL_ENDPOINTS'] = 'tmpfs:2379'
        env['ETCD_PERSIST_ENDPOINTS'] = 'persist:2379'
        result = mock.Mock(returncode=0, stdout=b'', stderr=b'')

        with mock.patch.object(fixer.subprocess, 'run', return_value=result) as run:
            self.assertEqual(fixer.read_kimi_auth_etcd(env), b'')

        self.assertEqual(
            run.call_args.kwargs['env']['ETCDCTL_ENDPOINTS'],
            'persist:2379',
        )

    def test_only_successful_auth_responses_trigger_a_save(self):
        for line in (
            b'{"kind":"auth","direction":"request","status":200}',
            b'{"kind":"auth","direction":"response","status":400}',
            b'{"kind":"chat","direction":"response","status":200,"body":{"kind":"auth"}}',
            b'["auth"]', b'{"kind":"auth",', b'\xff"auth"',
        ):
            self.assertFalse(fixer.is_auth_refresh(line), line)

    def run_fake_batcher(self, repo, script, save, journal):
        repo.mkdir()
        build_log = repo / '.fixer-build.log'
        build_log.write_text('node failed: root\n')
        initial = (kimi_auth(), bytes(range(32)), '1' * 64)
        cmd = (sys.executable, '-c', script)
        with mock.patch.object(fixer.subprocess, 'check_output', return_value='abc123\n'), \
             mock.patch.object(fixer, 'load_kimi_auth', return_value=initial), \
             mock.patch.object(fixer, 'save_kimi_auth', save), \
             mock.patch.object(fixer, 'kimi_command', return_value=cmd), \
             mock.patch.object(fixer.sys, 'stdout', buffer=journal):
            return fixer.run_kimi(repo, build_log, self.run_env())

    def test_each_rotation_is_saved_before_exit_and_journal_is_forwarded(self):
        event = b'{"kind":"auth","direction":"response","status":200}\n'
        noise = b'{"kind":"chat","body":"' + b'x' * 150000 + b'"}\ninvalid\xff\n'
        journal = io.BytesIO()
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / 'ix'
            saved = []

            def save(auth, key, seed, env):
                saved.append(auth)
                (repo / str(len(saved))).touch()

            script = f"""
import sys, time
from pathlib import Path
assert 'Repair the failed IX package build.' in sys.stdin.read()
path = Path.home() / 'auth.json'
for i, data in enumerate(({kimi_auth('first')!r}, {kimi_auth('second')!r}), 1):
    sys.stdout.buffer.write(b'{{"kind":"chat","body":"' + b'x' * 150000 + b'"}}\\ninvalid\\xff\\n')
    path.write_bytes(data)
    sys.stdout.buffer.write({event!r} * 2)
    sys.stdout.buffer.flush()
    deadline = time.monotonic() + 5
    while not Path(str(i)).exists():
        assert time.monotonic() < deadline, 'rotation was not saved while running'
        time.sleep(0.01)
"""
            self.assertEqual(self.run_fake_batcher(repo, script, save, journal), 'abc123')
            self.assertEqual(saved, [kimi_auth('first'), kimi_auth('second')])
            self.assertEqual(journal.getvalue(), (noise + event * 2) * 2)

    def test_refreshed_auth_is_saved_even_when_kimi_fails_before_logging(self):
        script = f"""
import sys
from pathlib import Path
sys.stdin.read()
(Path.home() / 'auth.json').write_bytes({kimi_auth('rotated')!r})
sys.stdout.write('{{"kind":"auth",')
sys.exit(7)
"""
        save = mock.Mock()
        journal = io.BytesIO()
        with tempfile.TemporaryDirectory() as td, self.assertRaises(subprocess.CalledProcessError) as err:
            self.run_fake_batcher(Path(td) / 'ix', script, save, journal)
        self.assertEqual(err.exception.returncode, 7)
        self.assertEqual(journal.getvalue(), b'{"kind":"auth",')
        save.assert_called_once()
        self.assertEqual(save.call_args.args[0], kimi_auth('rotated'))

    def test_failed_live_save_is_retried_at_shutdown_and_blocks_publication(self):
        event = b'{"kind":"auth","direction":"response","status":200}\n'
        script = f"""
import sys, time
from pathlib import Path
sys.stdin.read()
(Path.home() / 'auth.json').write_bytes({kimi_auth('rotated')!r})
sys.stdout.buffer.write({event!r})
sys.stdout.buffer.flush()
time.sleep(10)
"""
        save = mock.Mock(side_effect=[fixer.InfrastructureFailure('etcd unavailable'), None])
        journal = io.BytesIO()
        with tempfile.TemporaryDirectory() as td, self.assertRaisesRegex(
            fixer.InfrastructureFailure, 'etcd unavailable',
        ):
            self.run_fake_batcher(Path(td) / 'ix', script, save, journal)
        self.assertEqual(journal.getvalue(), event)
        self.assertEqual([c.args[0] for c in save.call_args_list], [kimi_auth('rotated')] * 2)

    def test_kimi_agent_keeps_cluster_build_endpoints(self):
        env = self.run_env()
        env['GORN_API'] = 'http://127.0.0.1:8025'
        env['S3_ENDPOINT'] = 'http://127.0.0.1:8012'
        env['IX_FIXER_KIMI_GORN_API'] = 'http://192.168.100.16:8027'
        env['IX_FIXER_KIMI_S3_ENDPOINT'] = 'http://192.168.103.16:8012'
        env['IX_FIXER_KIMI_MOLOT_RESOLVE'] = 'http://192.168.103.16:8064'
        env['MOLOT_STORE_ENDPOINT'] = 'http://127.0.0.1:8064'

        with tempfile.TemporaryDirectory() as td:
            got = fixer.kimi_agent_env(env, Path(td) / 'kimi-home')

        self.assertEqual(got['GORN_API'], 'http://192.168.100.16:8027')
        self.assertEqual(got['S3_ENDPOINT'], 'http://192.168.103.16:8012')
        self.assertEqual(got['MOLOT_RESOLVE'], 'http://192.168.103.16:8064')
        # Forwarded into every task: the workers' loopback store stays.
        self.assertEqual(got['MOLOT_STORE_ENDPOINT'], 'http://127.0.0.1:8064')
        self.assertEqual(got['IX_EXEC_KIND'], 'molot')
        self.assertNotIn('ETCD_PERSIST_ENDPOINTS', got)
        self.assertNotIn('GIT_USER', got)
        self.assertNotIn('GIT_PASS', got)
        self.assertNotIn('GIT_ASKPASS', got)
        self.assertEqual(got['GIT_TERMINAL_PROMPT'], '0')
        self.assertNotIn('KIMI_AUTH_B64', got)

    def test_clone_does_not_receive_repository_credentials(self):
        env = self.run_env()

        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(fixer.subprocess, 'run') as run:
            repo = Path(td) / 'ix'
            (repo / '.git' / 'info').mkdir(parents=True)
            fixer.clone_ix(repo, env)

        clone_env = run.call_args_list[0].kwargs['env']
        self.assertNotIn('GIT_USER', clone_env)
        self.assertNotIn('GIT_PASS', clone_env)
        self.assertNotIn('GIT_ASKPASS', clone_env)
        self.assertEqual(clone_env['GIT_TERMINAL_PROMPT'], '0')
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(
            commands[0],
            (
                'git', 'clone', '--single-branch', '--branch', 'main',
                fixer.IX_GIT_READ_URL, str(repo),
            ),
        )
        self.assertIn(
            (
                'git', 'remote', 'set-url', '--push', 'origin',
                fixer.IX_GIT_PUSH_URL,
            ),
            commands,
        )

    def test_publish_uses_supervisor_credentials_after_agent(self):
        env = self.run_env()
        ok = mock.Mock(returncode=0)

        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(fixer, 'validate_agent_commit', return_value='fix123'), \
             mock.patch.object(
                 fixer, 'git_output', side_effect=('abc123', 'abc123'),
             ), \
             mock.patch.object(
                 fixer, 'amend_repository_metadata', return_value='amended123',
             ) as amend, \
             mock.patch.object(fixer, 'load_repo_token', return_value='repo-token'):
            repo = Path(td)

            with mock.patch.object(fixer.subprocess, 'run', return_value=ok) as run:
                self.assertTrue(fixer.publish_fix(repo, 'abc123', 'main', env))

        calls = run.call_args_list
        push = next(call for call in calls if 'push' in call.args[0])
        fetch = next(call for call in calls if call.args[0][:2] == ('git', 'fetch'))
        self.assertEqual(
            fetch.args[0], ('git', 'fetch', fixer.IX_GIT_PUSH_URL, 'main'),
        )
        self.assertIn('origin', push.args[0])
        self.assertIn('amended123:refs/heads/main', push.args[0])
        self.assertNotIn('--force', push.args[0])
        self.assertEqual(push.kwargs['env']['GIT_ASKPASS'], 'passenv')
        self.assertEqual(push.kwargs['env']['GIT_PASS'], 'repo-token')
        self.assertNotIn('GIT_PASS', fetch.kwargs['env'])
        self.assertFalse(any('commit' in call.args[0] for call in calls))
        self.assertFalse(any('rebase' in call.args[0] for call in calls))
        amend.assert_called_once_with(repo, env)

    def test_publish_rebases_and_pushes_when_remote_moved(self):
        env = self.run_env()
        ok = mock.Mock(returncode=0)

        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(fixer, 'validate_agent_commit', return_value='fix123'), \
             mock.patch.object(
                 fixer, 'git_output', side_effect=('moved', 'original'),
             ), \
             mock.patch.object(
                 fixer, 'amend_repository_metadata', return_value='rebased',
             ), \
             mock.patch.object(fixer, 'load_repo_token', return_value='repo-token'), \
             mock.patch.object(fixer.subprocess, 'run', return_value=ok) as run:
            self.assertTrue(fixer.publish_fix(Path(td), 'original', 'main', env))

        commands = [call.args[0] for call in run.call_args_list]
        self.assertIn(('git', 'rebase', 'FETCH_HEAD'), commands)
        push = next(command for command in commands if 'push' in command)
        self.assertIn('rebased:refs/heads/main', push)
        self.assertNotIn('--force', push)

    def test_publish_rebuilds_stats_after_push_race(self):
        env = self.run_env()
        pushes = 0

        def run_result(command, **kwargs):
            nonlocal pushes

            if 'push' in command:
                pushes += 1
                return mock.Mock(returncode=1 if pushes == 1 else 0)

            return mock.Mock(returncode=0)

        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(fixer, 'validate_agent_commit', return_value='fix123'), \
             mock.patch.object(
                 fixer,
                 'git_output',
                 side_effect=('base', 'base', 'moved', 'base'),
             ), \
             mock.patch.object(
                 fixer,
                 'amend_repository_metadata',
                 side_effect=('first-amended', 'second-amended'),
             ) as amend, \
             mock.patch.object(fixer, 'remove_repository_metadata_from_commit') as remove, \
             mock.patch.object(fixer, 'load_repo_token', return_value='repo-token'), \
             mock.patch.object(fixer.time, 'sleep') as sleep, \
             mock.patch.object(fixer.subprocess, 'run', side_effect=run_result) as run:
            repo = Path(td)
            self.assertTrue(fixer.publish_fix(repo, 'base', 'main', env))

        self.assertEqual(amend.call_count, 2)
        remove.assert_called_once_with(repo)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(sum('push' in command for command in commands), 2)
        self.assertIn(('git', 'rebase', 'FETCH_HEAD'), commands)
        sleep.assert_called_once_with(fixer.GIT_PUSH_RETRY_DELAY_S)

    def test_amend_repository_metadata_rebuilds_generated_files(self):
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(fixer, 'regenerate_repository_metadata') as regenerate, \
             mock.patch.object(fixer.subprocess, 'run') as run, \
             mock.patch.object(fixer, 'git_output', return_value='amended'):
            repo = Path(td)
            self.assertEqual(
                fixer.amend_repository_metadata(repo, self.run_env()),
                'amended',
            )

        regenerate.assert_called_once_with(repo, self.run_env())
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(
            commands,
            [
                ('git', 'add', '--', *fixer.REGENERATED_PATHS),
                ('git', 'commit', '--amend', '--no-edit', '--reset-author'),
            ],
        )

    def test_publish_ignores_stale_mirror_and_survives_two_push_races(self):
        real_run = subprocess.run

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            seed, _ = self.init_git_repo(td)
            real_run(('git', 'branch', '-M', 'main'), cwd=seed, check=True)
            base = self.commit_file(seed, 'metadata', 'original\n', 'initial metadata')
            remote, mirror, writer, repo = (root / name for name in (
                'remote.git', 'mirror.git', 'writer', 'repair',
            ))
            real_run(('git', 'clone', '-q', '--bare', str(seed), str(remote)), check=True)
            real_run(('git', 'clone', '-q', '--bare', str(remote), str(mirror)), check=True)
            real_run(('git', 'clone', '-q', str(remote), str(writer)), check=True)
            real_run(('git', 'config', 'user.name', 'writer'), cwd=writer, check=True)
            real_run(('git', 'config', 'user.email', 'writer@example.invalid'), cwd=writer, check=True)
            env = {
                **os.environ,
                **self.run_env(),
                'IX_FIXER_GIT_READ_URL': str(mirror),
                'IX_FIXER_GIT_PUSH_URL': str(remote),
            }
            fixer.clone_ix(repo, env)
            self.commit_file(
                repo, 'repair.patch',
                '--- a/source\n+++ b/source\n@@ -1,2 +1,3 @@\n context\n \n+fixed\n',
                'fix package',
            )

            def advance_remote(number):
                self.commit_file(writer, f'upstream-{number}', f'{number}\n', f'update {number}')
                real_run(('git', 'push', '-q', 'origin', 'main'), cwd=writer, check=True)

            # The read mirror stays at base for the entire publication.
            advance_remote(0)
            pushes = 0

            def run(command, **kwargs):
                nonlocal pushes

                if 'push' in command and kwargs.get('cwd') == repo:
                    pushes += 1

                    if pushes <= 2:
                        advance_remote(pushes)

                return real_run(command, **kwargs)

            def regenerate(repo, env):
                (repo / 'metadata').write_text(fixer.git_output(repo, 'ls-files') + '\n')

            with mock.patch.object(fixer, 'REGENERATED_PATHS', ('metadata',)), \
                 mock.patch.object(fixer, 'regenerate_repository_metadata', side_effect=regenerate), \
                 mock.patch.object(fixer, 'load_repo_token', return_value='repo-token'), \
                 mock.patch.object(fixer.time, 'sleep') as sleep, \
                 mock.patch.object(fixer.subprocess, 'run', side_effect=run):
                self.assertTrue(fixer.publish_fix(repo, base, 'main', env))

            self.assertEqual(pushes, 3)
            self.assertEqual(sleep.call_count, 2)
            self.assertEqual(fixer.git_output(mirror, 'rev-parse', 'main'), base)
            self.assertEqual(
                fixer.git_output(remote, 'rev-parse', 'main^'),
                fixer.git_output(writer, 'rev-parse', 'HEAD'),
            )
            self.assertIn('upstream-2', fixer.git_output(remote, 'show', 'main:metadata'))
            self.assertIn('context', fixer.git_output(remote, 'show', 'main:repair.patch'))

    def test_publication_attempts_are_bounded_on_fetch_or_push_failure(self):
        for failing_command in ('fetch', 'push'):
            with self.subTest(failing_command=failing_command), \
                 tempfile.TemporaryDirectory() as td, \
                 mock.patch.object(fixer, 'GIT_PUSH_ATTEMPTS', 3), \
                 mock.patch.object(fixer, 'validate_agent_commit', return_value='fix'), \
                 mock.patch.object(fixer, 'load_repo_token', return_value='repo-token'), \
                 mock.patch.object(fixer, 'git_output', return_value='base'), \
                 mock.patch.object(fixer, 'amend_repository_metadata', return_value='fix'), \
                 mock.patch.object(fixer, 'remove_repository_metadata_from_commit') as remove, \
                 mock.patch.object(fixer.time, 'sleep') as sleep, \
                 mock.patch.object(
                     fixer.subprocess, 'run',
                     side_effect=lambda command, **kwargs: mock.Mock(
                         returncode=1 if failing_command in command else 0,
                     ),
                 ) as run:
                with self.assertRaisesRegex(fixer.InfrastructureFailure, 'after 3 attempts'):
                    fixer.publish_fix(Path(td), 'base', 'main', self.run_env())

                commands = [call.args[0] for call in run.call_args_list]
                self.assertEqual(sum(failing_command in c for c in commands), 3)
                self.assertEqual(sleep.call_count, 2)
                self.assertEqual(remove.call_count, 2 if failing_command == 'push' else 0)

    def test_validate_accepts_one_clean_agent_commit(self):
        with tempfile.TemporaryDirectory() as td:
            repo, base = self.init_git_repo(td)
            head = self.commit_file(
                repo,
                'recipe',
                'fixed\n',
                'fix exfat-progs configure flags',
            )
            self.assertEqual(fixer.validate_agent_commit(repo, base), head)

    def test_validate_accepts_clean_noop(self):
        with tempfile.TemporaryDirectory() as td:
            repo, base = self.init_git_repo(td)
            self.assertIsNone(fixer.validate_agent_commit(repo, base))

    def test_validate_rejects_uncommitted_changes(self):
        with tempfile.TemporaryDirectory() as td:
            repo, base = self.init_git_repo(td)
            (repo / 'recipe').write_text('dirty\n')

            with self.assertRaisesRegex(
                fixer.InfrastructureFailure,
                'uncommitted repository changes',
            ):
                fixer.validate_agent_commit(repo, base)

    def test_validate_rejects_multiple_agent_commits(self):
        with tempfile.TemporaryDirectory() as td:
            repo, base = self.init_git_repo(td)
            self.commit_file(repo, 'one', 'one\n', 'first fix')
            self.commit_file(repo, 'two', 'two\n', 'second fix')

            with self.assertRaisesRegex(
                fixer.InfrastructureFailure,
                'exactly one commit',
            ):
                fixer.validate_agent_commit(repo, base)

    def test_validate_rejects_empty_agent_commit(self):
        with tempfile.TemporaryDirectory() as td:
            repo, base = self.init_git_repo(td)
            subprocess.run(
                (
                    'git', '-c', 'commit.gpgsign=false',
                    'commit', '-q', '--allow-empty', '-m', 'pretend fix',
                ),
                cwd=repo,
                check=True,
            )

            with self.assertRaisesRegex(
                fixer.InfrastructureFailure,
                'empty repair commit',
            ):
                fixer.validate_agent_commit(repo, base)

    def test_required_environment_does_not_require_kimi_package_variable(self):
        env = self.run_env()
        fixer.require_env(env)
        self.assertNotIn('KIMI_HOME', env)

    def test_obsolete_generation_exits_before_work(self):
        env = self.run_env()
        env['IX_FIXER_GENERATION'] = '1'

        with self.assertRaisesRegex(fixer.InfrastructureFailure, 'obsolete fixer generation'):
            fixer.require_env(env)

    def test_green_cycle_skips_agent(self):
        def clone(repo, env):
            repo.mkdir()
            return 'main'

        def build(repo, env):
            path = repo / '.fixer-build.log'
            path.write_text('green\n')
            return 0, path

        with mock.patch.object(fixer, 'clone_ix', side_effect=clone), \
             mock.patch.object(fixer, 'run_build', side_effect=build), \
             mock.patch.object(fixer, 'run_kimi') as kimi:
            fixer.run_fixer(self.run_env())

        kimi.assert_not_called()

    def test_target_failure_starts_one_agent(self):
        def clone(repo, env):
            repo.mkdir()
            return 'main'

        def build(repo, env):
            path = repo / '.fixer-build.log'
            path.write_text('node failed: root cause\n')
            return 2, path

        with mock.patch.object(fixer, 'clone_ix', side_effect=clone), \
             mock.patch.object(fixer, 'run_build', side_effect=build), \
             mock.patch.object(fixer, 'run_kimi', return_value='abc123') as kimi, \
             mock.patch.object(fixer, 'publish_fix') as publish:
            fixer.run_fixer(self.run_env())

        kimi.assert_called_once()
        publish.assert_called_once()


if __name__ == '__main__':
    unittest.main()
