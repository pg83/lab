"""Check the launch commands and the rotation schedule across the labs."""

import pathlib
import sys
import unittest
from unittest.mock import patch


ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lab'))

import cg


class SshTunnelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        config = cg.do((ROOT / 'lab' / 'cg.py').read_text())
        cls.tunnels = [
            (entry['host'], entry['serv'])
            for entry in cg.ClusterMap(config).it_cluster()
            if isinstance(entry['serv'], cg.SshTunnel)
        ]

    def test_keepalives_on_all_dynamic_forwards(self):
        self.assertEqual(len(self.tunnels), 9)
        for host, tunnel in self.tunnels:
            with self.subTest(host=host, tunnel=tunnel.name()):
                cmd = tunnel.command()
                options = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == '-o']
                self.assertIn('ServerAliveInterval=15', options)
                self.assertIn('ServerAliveCountMax=3', options)
                self.assertEqual(cmd[cmd.index('-D') + 1], tunnel.port)

    def test_staggered_hourly_restarts_survive_early_disconnects(self):
        slots = {}
        for host, tunnel in self.tunnels:
            with patch('time.time', return_value=0):
                slot = int(tunnel.command()[1].removesuffix('s')) % 3600
            slots.setdefault(host, []).append(slot)
            for elapsed in (0, 1, 1234, 3599):
                with patch('time.time', return_value=slot + elapsed):
                    self.assertEqual(tunnel.command()[:3], ['timeout', f'{3600 - elapsed}s', 'ssh'])

        self.assertEqual(len({s for offsets in slots.values() for s in offsets}), len(self.tunnels))
        for offsets in slots.values():
            first = min(offsets)
            self.assertEqual(sorted(offsets), [first, first + 1200, first + 2400])
