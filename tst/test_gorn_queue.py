"""Role separation for the encrypted Gorn queue."""

import pathlib
import sys
import unittest
from unittest.mock import patch


ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lab'))

import cg


class QueueKeys(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        config = cg.do((ROOT / 'lab' / 'cg.py').read_text())
        cls.services = [row['serv'] for row in cg.ClusterMap(config).it_cluster()
                        if isinstance(row['serv'], cg.GornBase)]

    def test_role_specific_key(self):
        self.assertEqual(len(self.services), 12)
        for service in self.services:
            master = service.subcommand() == 'serve'
            with self.subTest(role=service.name()), \
                    patch.object(cg, 'get_key', return_value=b'host secret'), \
                    patch.object(cg.subprocess, 'check_output', return_value=b'aa' * 32) as run:
                self.assertEqual(service.queue_config(), {'key' if master else 'control_key': 'aa' * 32})
                self.assertEqual(run.call_args.kwargs['input'], b'host secret')
                self.assertEqual(run.call_args.args[0], ['gorn', 'queue-key', '--etcd', '127.0.0.1:8020']
                                 + ([] if master else ['--rpc']))
                cfg = service.config()
                self.assertEqual(cfg['etcd']['endpoints'], ['127.0.0.1:8042'])
                self.assertEqual(cfg['s3']['bucket'], 'gorn')
                self.assertNotIn('key_endpoint', cfg['s3'])
                self.assertNotIn('queue', cfg['s3'])

    def test_invalid_key_prevents_startup(self):
        with patch.object(cg, 'get_key', return_value=b'host secret'), \
                patch.object(cg.subprocess, 'check_output', return_value=b'bad'), \
                patch.object(cg, 'exec_into') as start:
            with self.assertRaises(ValueError):
                self.services[0].run()
            start.assert_not_called()


if __name__ == '__main__':
    unittest.main()
