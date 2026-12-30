#!/usr/bin/env python3
"""Supervise tmpfs etcd. Only a rebooted, empty node can request replacement."""

import argparse
import base64
import json
import os
import signal
import subprocess
import sys
import time
import urllib.request
import uuid


def log(*args):
    print('ephemeral etcd:', *args, file=sys.stderr, flush=True)


def encode(data):
    return base64.b64encode(data).decode()


def post(endpoint, path, **body):
    url = endpoint + '/v3/' + path
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=5) as reply:
        result = json.load(reply)
    if 'error' in result:
        raise RuntimeError(result['error'])
    return result


class Registry:
    """One CAS-protected record on persistent etcd, only updated on transitions."""
    def __init__(self, endpoint, cluster):
        self.endpoint = endpoint
        self.key = encode(f'/lab/{cluster}/members-v1'.encode())

    def load(self):
        resp = post(self.endpoint, 'kv/range', key=self.key)
        if not resp.get('kvs'):
            return '0', {}
        kv = resp['kvs'][0]
        return kv['mod_revision'], json.loads(base64.b64decode(kv['value']))

    def save(self, rev, nodes):
        condition = dict(key=self.key, target='MOD', result='EQUAL', mod_revision=rev)
        put = dict(key=self.key, value=encode(json.dumps(nodes, sort_keys=True).encode()))
        reply = post(self.endpoint, 'kv/txn', compare=[condition], success=[{'request_put': put}])
        if not reply.get('succeeded'):
            raise RuntimeError('concurrent membership update, retrying')


class Coordinator:
    def __init__(self, registry, name, peers, endpoint, boot):
        if len(peers) != 3 or len(set(peers.values())) != 3 or name not in peers or not boot:
            raise ValueError('expected three distinct peers and a local boot ID')
        self.registry = registry
        self.name = name
        self.peers = peers
        self.endpoint = endpoint
        self.boot = boot
        self.registered = False

    def load(self):
        rev, nodes = self.registry.load()
        for name, row in nodes.items():
            if row['peer'] != self.peers[name]:
                raise RuntimeError('peer configuration changed')
        return rev, nodes

    def empty_start(self):
        rev, nodes = self.load()
        row = nodes.get(self.name)
        if not row:
            raise RuntimeError('missing registration, refusing automatic bootstrap')
        if row['boot'] != self.boot:
            row.update(phase='replace', boot=self.boot)
            self.registry.save(rev, nodes)
            log(self.name, 'requested replacement for', row['id'])
            return None
        if row['phase'] == 'joining':
            return 'existing', None
        if row['phase'] == 'new':
            return 'new', row['token']
        if row['phase'] != 'replace':
            raise RuntimeError('empty data on the same boot, inspect manually')
        # No quorum remains only when all three registered members have
        # independently reported new boots AND empty local storage. Publish
        # the same new cluster token for all three in one atomic change.
        if (set(nodes) == set(self.peers)
                and all(x['phase'] == 'replace' and x['cluster'] == row['cluster']
                        for x in nodes.values())):
            token = uuid.uuid4().hex
            for entry in nodes.values():
                entry.update(phase='new', token=token)
            self.registry.save(rev, nodes)
            log('all three peers rebooted empty, starting a fresh cluster')
        return None

    def reconcile(self):
        rev, nodes = self.load()
        if self.registered and all(x['phase'] == 'live' for x in nodes.values()):
            return
        status = post(self.endpoint, 'maintenance/status')
        local = status['header']['member_id']
        cluster = status['header']['cluster_id']
        if not status.get('leader'):
            return
        listing = post(self.endpoint, 'cluster/member/list', linearizable=True)
        if listing['header']['cluster_id'] != cluster:
            raise RuntimeError('cluster changed')
        by_peer = {}
        for member in listing['members']:
            peer, = member['peerURLs']
            if peer in by_peer or peer not in self.peers.values():
                raise RuntimeError('unexpected member list')
            by_peer[peer] = member
        own = by_peer[self.peers[self.name]]
        if own.get('name') != self.name or own['ID'] != local or own.get('isLearner'):
            return
        row = nodes.get(self.name)
        expected = dict(phase='live', boot=self.boot, id=local, cluster=cluster,
                        peer=self.peers[self.name])
        if row != expected:
            if row and row['phase'] != 'new' and (
                    row['phase'] == 'replace' or row['cluster'] != cluster or row['id'] != local):
                raise RuntimeError('refusing to overwrite an unexpected member identity')
            nodes[self.name] = expected
            self.registry.save(rev, nodes)
            log(self.name, 'registered', local)
            return
        self.registered = True
        if status['leader'] != local or set(nodes) != set(self.peers):
            return
        for name, row in nodes.items():
            if row['phase'] not in ('replace', 'joining') or row['cluster'] != cluster:
                continue
            # A matching pair of registered voters and a linearizable
            # member list are required before every membership operation.
            for other, entry in nodes.items():
                if other == name:
                    continue
                actual = by_peer.get(entry['peer'], {})
                if (entry['phase'] != 'live' or entry['cluster'] != cluster
                        or actual.get('ID') != entry['id'] or actual.get('name') != other
                        or actual.get('isLearner')):
                    return
            self.advance(rev, nodes, name, by_peer.get(row['peer']))
            return

    def advance(self, rev, nodes, name, member):
        row = nodes[name]
        if row['phase'] == 'replace':
            if member and member['ID'] == row['id']:
                if member.get('name') not in (name, '', None):
                    raise RuntimeError('unexpected member name')
                post(self.endpoint, 'cluster/member/remove', ID=row['id'])
                log(name, 'removed', row['id'])
                return
            if not member:
                member = post(self.endpoint, 'cluster/member/add',
                              peerURLs=[row['peer']], isLearner=True)['member']
            # Also resumes after loss of the add response or coordinator.
            if not member.get('isLearner') or member.get('name'):
                raise RuntimeError('unexpected replacement member')
            row.update(phase='joining', id=member['ID'])
            self.registry.save(rev, nodes)
            log(name, 'admitted learner', row['id'])
            return
        if not member or member['ID'] != row['id'] or member.get('name') != name:
            return
        if member.get('isLearner'):
            # etcd refuses promotion until the follower has caught up.
            post(self.endpoint, 'cluster/member/promote', ID=row['id'])
            log(name, 'promoted', row['id'])
            return
        row.update(phase='live')
        self.registry.save(rev, nodes)


def supervise(args, boot, interval=5):
    cmd = args.cmd
    if cmd[:1] == ['--']:
        cmd = cmd[1:]

    def option(key):
        return cmd[cmd.index('--' + key) + 1]

    peers = dict(s.split('=', 1) for s in option('initial-cluster').split(','))
    registry = Registry(args.registry, option('initial-cluster-token'))
    coordinator = Coordinator(registry, option('name'), peers, option('listen-client-urls'), boot)
    child = None
    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True
        if child is not None and child.poll() is None:
            child.terminate()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    data = option('data-dir')
    while not stopping and not os.path.isdir(os.path.join(data, 'member')):
        try:
            if os.listdir(data):
                raise RuntimeError('nonempty directory without member data')
            plan = coordinator.empty_start()
            if plan:
                mode, token = plan
                cmd[cmd.index('--initial-cluster-state') + 1] = mode
                if token:
                    cmd[cmd.index('--initial-cluster-token') + 1] = token
                break
        except Exception as exc:
            log('waiting for registration:', exc)
        time.sleep(interval)
    if stopping:
        return 0
    child = subprocess.Popen(cmd)
    if stopping:
        child.terminate()
    while child.poll() is None:
        try:
            child.wait(timeout=interval)
        except subprocess.TimeoutExpired:
            if not stopping:
                try:
                    coordinator.reconcile()
                except Exception as exc:
                    # An unavailable registry must never stop a working voter.
                    log('membership retry:', exc)
    return child.wait()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--registry', required=True)
    parser.add_argument('cmd', nargs=argparse.REMAINDER)
    with open('/proc/sys/kernel/random/boot_id') as f:
        boot = f.read().strip()
    return supervise(parser.parse_args(), boot)


if __name__ == '__main__':
    sys.exit(main())
