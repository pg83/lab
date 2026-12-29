#!/usr/bin/env python3
"""Warm the shareable parts of both set/pg profiles from the local pg83/ix mirror."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time


MIRROR = 'http://127.0.0.1:8035/mirror_ix.git'
WORK_LOCK = '/lock/molot/pg-warm/work'
SUCCESS = '/molot/pg-warm/success/v1'
REFRESH = 24 * 3600


def log(*args):
    print('molot_pg_warm', *args, file=sys.stderr, flush=True)


def fresh(value, revision, now):
    sha, _, stamp = value.partition(':')
    return sha == revision and stamp.isdigit() and 0 <= now - int(stamp) < REFRESH


def mark_success(revision):
    # A worker whose lease has expired must not overwrite a newer success.
    key = os.environ['ETCD_LOCK_KEY']
    if not key.startswith(WORK_LOCK + '/'):
        raise RuntimeError('missing pg warm work lock')
    txn = (
        f'version({json.dumps(key)}) > "0"\n\n'
        f'put {SUCCESS} {revision}:{int(time.time())}\n\n\n'
    )
    result = subprocess.check_output(['etcdctl', '--write-out=json', 'txn'], input=txn, text=True)
    if not json.loads(result).get('succeeded'):
        raise RuntimeError('lost pg warm work lock')


def render(repo, *flags):
    # IX only renders. Do not pass the coordinator's credentials into the checkout.
    env = dict(PATH=os.environ['PATH'], HOME=str(repo.parent), IX_EXEC_KIND='molot', IX_DUMP_GRAPH='1')
    data = subprocess.check_output(['./ix', 'build', 'set/pg', *flags], cwd=repo, env=env)
    return json.loads(data)


def index(graph):
    nodes = {node['uid']: node for node in graph['nodes']}
    if len(nodes) != len(graph['nodes']) or not graph['targets']:
        raise ValueError('duplicate UID or empty set/pg graph')
    return nodes


def merge(user, system, check):
    # Molot saves the whole graph to S3. Remove private nodes as well as targets.
    nodes = index(user)
    first, second = index(system), index(check)
    private = first.keys() - second.keys()
    if private & nodes.keys():
        raise ValueError('user graph includes a host-specific UID')
    for uid in first.keys() & second.keys():
        if first[uid] != second[uid] or (uid in nodes and nodes[uid] != first[uid]):
            raise ValueError(f'conflicting definitions for UID {uid}')
        nodes[uid] = first[uid]

    targets = set(user['targets']) | (set(system['targets']) & set(check['targets']))
    if not targets.difference(user['targets']):
        raise ValueError('no shareable system targets')
    by_path = {}
    for node in nodes.values():
        out, = node['out_dir']
        if out in by_path:
            raise ValueError(f'duplicate output {out}')
        by_path[out] = node

    # Keep the public tools needed to build host keys and accounts locally.
    required = set()

    def visit(path):
        if path not in required:
            required.add(path)
            for dep in by_path[path]['in_dir']:
                visit(dep)

    for target in targets:
        visit(target.removesuffix('/touch'))
    for uid in sorted(private):
        for dep in first[uid]['in_dir']:
            if dep in by_path and dep not in required:
                targets.add(dep + '/touch')
                visit(dep)

    return dict(user, targets=sorted(targets), nodes=[by_path[p] for p in sorted(required)],
                argv=['./ix', 'build', 'set/pg', '(user + shared system)'])


def warm(repo):
    user = render(repo)
    system = render(repo, '--system_realm=1', '--seed=warm1', '--hash=warm1', '--pg_hash=warm1')
    check = render(repo, '--system_realm=1', '--seed=warm2', '--hash=warm2', '--pg_hash=warm2')
    graph = merge(user, system, check)
    log('targets', len(graph['targets']), 'nodes', len(graph['nodes']))
    store = os.environ.get('MOLOT_STORE_ENDPOINT') or 'http://127.0.0.1:8064'
    env = dict(os.environ, MOLOT_STORE_ENDPOINT=store, MOLOT_RESOLVE=store, IX_KEEP_GOING='yes')
    subprocess.run(['molot'], input=json.dumps(graph).encode(), env=env, check=True)


def main():
    revision = subprocess.check_output(
        ['git', 'ls-remote', '--exit-code', MIRROR, 'refs/heads/main'], text=True,
    ).split()[0]
    value = subprocess.check_output(['etcdctl', 'get', '--print-value-only', SUCCESS], text=True)
    if fresh(value.strip(), revision, time.time()):
        log('already warm', revision)
        return

    with tempfile.TemporaryDirectory(dir='.') as tmp:
        repo = Path(tmp).resolve() / 'ix'
        subprocess.run(['git', 'clone', '--single-branch', '--no-tags', '--branch', 'main',
                        MIRROR, str(repo)], check=True)
        # main may have advanced since ls-remote. Record the actual checkout.
        revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip()
        log('warming', revision)
        warm(repo)
        mark_success(revision)
        log('success', revision)


if __name__ == '__main__':
    main()
