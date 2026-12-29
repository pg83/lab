"""Exercise the scheduled shell script without real disks or a live etcd."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


RECIPE = Path(__file__).resolve().parents[1] / 'bin/sched/etcd/snapshot/scripts/ix.sh'


class SnapshotTests(unittest.TestCase):
    def run_snapshot(self, fail=''):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            dst = root / 'etcd_2'
            dst.mkdir()
            archive = dst / 'snapshot.db.zst'
            archive.write_text('old')
            script = RECIPE.read_text().split('\n#!/bin/sh\n', 1)[1].split('\nEOF\n', 1)[0]
            script = script.replace('/var/mnt/', directory + '/').replace('/dev/sd?', '/dev/sda')
            for key, value in dict(etcd_name='etcd_2', etcd_part='S3_ETCD', etcd_port='8044').items():
                script = script.replace('{{' + key + '}}', value)

            commands = {
                'sgdisk': 'echo "7 S3_ETCD"',
                'unshare': 'shift; exec "$@"',
                'mount': '''
                    case "$*" in
                        "-t xfs /dev/sda7 $root/etcd_2") ;;
                        "-t tmpfs -o mode=0700 tmpfs $root/etcd_2-snapshot")
                            test "$fail" != mount && touch "$root/etcd_2-snapshot/mounted" ;;
                        *) exit 1 ;;
                    esac''',
                'etcdctl': '''
                    test "$ETCDCTL_ENDPOINTS" = http://127.0.0.1:8044
                    test -f mounted
                    printf raw > "$3"
                    test "$fail" != save''',
                'zstd': '''
                    test -f mounted
                    test "$(cat snapshot.db)" = raw
                    printf compressed > snapshot.db.zst
                    test "$fail" != compress''',
                'cp': '''
                    test "$PWD" = "$root/etcd_2"
                    test "$(cat "$1")" = compressed
                    cat "$1" > "$2"
                    test "$fail" != copy''',
                'sync': '''
                    if test "$1" = .; then
                        test "$(cat snapshot.db.zst)" = compressed
                    else
                        test "$(cat snapshot.db.zst)" = old
                        test "$(cat "$1")" = compressed
                        test "$fail" != sync
                    fi''',
            }
            for command, body in commands.items():
                path = root / command
                path.write_text('#!/bin/sh\nset -eu\n' + body + '\n')
                path.chmod(0o700)
            env = dict(os.environ, PATH=directory + ':' + os.environ['PATH'], root=directory, fail=fail)
            result = subprocess.run(['sh', '-c', script], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode == 0, not fail, result.stderr)
            self.assertEqual(archive.read_text(), 'old' if fail else 'compressed')
            self.assertEqual(list(dst.iterdir()), [archive])

    def test_publish(self):
        self.run_snapshot()

    def test_preserve_last_archive(self):
        for fail in ('mount', 'save', 'compress', 'copy', 'sync'):
            with self.subTest(fail=fail):
                self.run_snapshot(fail)
