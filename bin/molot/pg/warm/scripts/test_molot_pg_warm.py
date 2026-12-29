import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

import molot_pg_warm as warm


def node(uid, *deps):
    return {'uid': uid, 'in_dir': list(deps), 'out_dir': [uid]}


def graph(targets, *nodes):
    return {'targets': [p + '/touch' for p in targets], 'nodes': list(nodes)}


def system(marker):
    return graph(['kernel', 'keys-' + marker, 'user-' + marker],
                 node('kernel', 'cc'), node('cc'), node('keygen', 'cc'),
                 node('keys-' + marker, 'entropy-' + marker, 'keygen'),
                 node('entropy-' + marker), node('user-' + marker))


USER = graph(['editor'], node('cc'), node('editor', 'cc'))


class WarmTests(unittest.TestCase):
    def test_graph_includes_both_profiles_and_no_private_inputs(self):
        combined = warm.merge(USER, system('first'), system('second'))
        self.assertEqual(combined['targets'], ['editor/touch', 'kernel/touch', 'keygen/touch'])
        self.assertEqual([n['uid'] for n in combined['nodes']], ['cc', 'editor', 'kernel', 'keygen'])
        self.assertNotIn('first', json.dumps(combined))
        self.assertNotIn('second', json.dumps(combined))

    def test_uid_collision_is_an_error(self):
        other = system('second')
        other['nodes'][0]['cmd'] = ['different']
        with self.assertRaisesRegex(ValueError, 'conflicting'):
            warm.merge(USER, system('first'), other)

    def test_unresolved_private_input_cannot_be_submitted(self):
        a, b = system('a'), system('b')
        for g in (a, b):
            g['nodes'][0]['in_dir'].append('keys-a')
        with self.assertRaises(KeyError):
            warm.merge(USER, a, b)

    def test_refresh_on_new_revision_or_after_one_day(self):
        self.assertTrue(warm.fresh('abc:1', 'abc', 86400))
        self.assertFalse(warm.fresh('abc:1', 'abc', 86401))
        self.assertFalse(warm.fresh('abc:1', 'new', 2))
        self.assertFalse(warm.fresh('', 'abc', 2))

    def test_render_receives_no_credentials(self):
        with patch.dict(os.environ, AWS_SECRET_ACCESS_KEY='private'), \
                patch.object(subprocess, 'check_output', return_value=b'{}') as run:
            warm.render(Path('/tmp/ix'))
        self.assertEqual(run.call_args.args[0], ['./ix', 'build', 'set/pg'])
        env = run.call_args.kwargs['env']
        self.assertEqual(env['IX_DUMP_GRAPH'], '1')
        self.assertEqual(env['IX_EXEC_KIND'], 'molot')
        self.assertNotIn('AWS_SECRET_ACCESS_KEY', env)

    def test_failed_molot_does_not_mark_revision(self):
        with patch.object(subprocess, 'check_output', side_effect=['old refs/heads/main', '', 'new']), \
                patch.object(subprocess, 'run', side_effect=[None, subprocess.CalledProcessError(2, 'molot')]) as run, \
                patch.object(warm, 'render', side_effect=[USER, system('a'), system('b')]), \
                patch.object(warm, 'mark_success') as mark:
            with self.assertRaises(subprocess.CalledProcessError):
                warm.main()
        mark.assert_not_called()
        self.assertEqual(run.call_args.args[0], ['molot'])
        self.assertEqual(run.call_args.kwargs['env']['IX_KEEP_GOING'], 'yes')

    def test_mark_only_actual_checkout_and_skip_fresh(self):
        with patch.object(subprocess, 'check_output', side_effect=[
                'old refs/heads/main', '', 'new', 'new refs/heads/main', 'new:123']), \
                patch.object(subprocess, 'run') as clone, patch.object(warm, 'warm') as build, \
                patch.object(warm, 'mark_success') as mark, patch('time.time', return_value=124):
            warm.main()
            warm.main()
        clone.assert_called_once()
        build.assert_called_once()
        mark.assert_called_once_with('new')

    def test_lost_lease_blocks_success_record(self):
        with patch.dict(os.environ, ETCD_LOCK_KEY=warm.WORK_LOCK + '/ab'), \
                patch.object(subprocess, 'check_output', return_value='{}') as run:
            with self.assertRaisesRegex(RuntimeError, 'lost'):
                warm.mark_success('new')
        self.assertIn(warm.WORK_LOCK + '/ab', run.call_args.kwargs['input'])

    def test_cron_uses_own_queue_and_work_lock(self):
        template = (Path(__file__).resolve().parents[1] / 'cron/ix.sh').read_text()
        cmd = json.loads(template.split('900-molot-pg-warm.json\n')[1].split('\nEOF')[0])['cmd']
        self.assertIn('900-molot-pg-warm.json', template)
        self.assertEqual(cmd[cmd.index('--root') + 1], 'molot_pg_warm')
        self.assertEqual(cmd[-4:], ['etcd_lock', warm.WORK_LOCK, '--', 'molot_pg_warm'])
        self.assertNotIn('--wait', cmd)
        self.assertNotIn('GITHUB_TOKEN', str(cmd))
