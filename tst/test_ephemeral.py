import copy
import importlib.util
import pathlib
import unittest
from unittest.mock import patch


path = pathlib.Path(__file__).resolve().parents[1] / 'bin/etcd/ephemeral/scripts/etcd_wrap.py'
spec = importlib.util.spec_from_file_location('etcd_wrap', path)
wrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wrap)


class Registry:
    def __init__(self):
        self.rev = 1
        self.nodes = {
            name: dict(peer='http://' + name, cluster='first', id=name, boot='old', phase='live')
            for name in 'abc'
        }

    def load(self):
        return self.rev, copy.deepcopy(self.nodes)

    def save(self, rev, nodes):
        assert rev == self.rev
        self.rev += 1
        self.nodes = copy.deepcopy(nodes)


class TestMembership(unittest.TestCase):
    def setUp(self):
        self.db = Registry()
        self.peers = {name: row['peer'] for name, row in self.db.nodes.items()}
        self.members = [dict(ID=name, peerURLs=[url], name=name) for name, url in self.peers.items()]
        self.calls = []
        mock = patch.object(wrap, 'post', self.post)
        mock.start()
        self.addCleanup(mock.stop)

    def post(self, url, method, **body):
        self.calls.append(method)
        header = dict(member_id='a', cluster_id='first')
        if method == 'maintenance/status':
            return dict(header=header, leader='a')
        if method == 'cluster/member/list':
            self.assertTrue(body['linearizable'])
            return dict(header=header, members=self.members)
        if method == 'cluster/member/remove':
            self.assertEqual(body['ID'], 'b')
            self.members.pop(1)
        elif method == 'cluster/member/add':
            self.assertTrue(body['isLearner'])
            self.members.append(dict(ID='d', **body))
            raise TimeoutError('lost add response')
        elif method == 'cluster/member/promote':
            self.assertEqual(body['ID'], 'd')
            self.members[-1]['isLearner'] = False
        else:
            self.fail(method)

    def node(self, name, boot='old'):
        return wrap.Coordinator(self.db, name, self.peers, 'local', boot)

    def test_registration_required(self):
        with self.assertRaises(RuntimeError):
            self.node('b').empty_start()
        del self.db.nodes['b']
        with self.assertRaises(RuntimeError):
            self.node('b', 'new').empty_start()
        self.assertFalse(self.calls)

    def test_resume_after_missing_learner_response(self):
        b = self.node('b', 'new')
        a = self.node('a')
        self.assertIsNone(b.empty_start())
        a.reconcile()
        with self.assertRaises(TimeoutError):
            a.reconcile()
        a.reconcile()
        self.assertEqual(b.empty_start(), ('existing', None))
        a.reconcile()
        self.assertNotIn('cluster/member/promote', self.calls)
        self.members[-1]['name'] = 'b'
        a.reconcile()
        a.reconcile()
        self.assertEqual(self.db.nodes['b']['phase'], 'live')
        self.assertEqual(self.db.nodes['b']['id'], 'd')
        for action in ['remove', 'add', 'promote']:
            self.assertEqual(self.calls.count('cluster/member/' + action), 1)

    def test_no_remove_with_bad_identity_or_missing_quorum(self):
        self.node('b', 'new').empty_start()
        self.members[2]['ID'] = 'unknown'
        self.node('a').reconcile()
        self.members[2]['ID'] = 'c'
        self.members[1]['ID'] = 'unknown'
        with self.assertRaises(RuntimeError):
            self.node('a').reconcile()
        self.assertNotIn('cluster/member/remove', self.calls)
        self.node('c', 'new').empty_start()
        self.node('a').reconcile()
        self.assertIsNone(self.node('b', 'new').empty_start())
        self.assertNotIn('cluster/member/remove', self.calls)

    def test_cold_start_requires_three_empty_reboots(self):
        for name in self.peers:
            self.assertIsNone(self.node(name, 'new').empty_start())
        self.node('a', 'new').empty_start()
        plans = {self.node(name, 'new').empty_start() for name in self.peers}
        self.assertEqual(len(plans), 1)
        mode, token = plans.pop()
        self.assertEqual(mode, 'new')
        self.assertTrue(token)


if __name__ == '__main__':
    unittest.main()
