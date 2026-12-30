#!/usr/bin/env python3

import io
import os
import re
import sys
import ast
import zlib
import time
import json
import types
import shutil
import signal
import pickle
import base64
import random
import hashlib
import contextlib
import subprocess
import collections

import urllib.error as ue
import urllib.request as ur


DISABLE_ALL = [
    #'drop_bear_2',
    'co2_mon',  # USB HID device absent; crash-loops with "hid_open: error"
]

DISABLE = {
    'lab1': DISABLE_ALL,
    'lab2': DISABLE_ALL,
    'lab3': DISABLE_ALL,
}

# Allow-list for SamogonBot. Empty → crash-loop (no world-writable bot).
TG_ALLOW_USERS = '51154499'

CPUS_PER_SLOT = 4

HOST_CPUS = {
    'lab1': 88,
    'lab2': 80,
    'lab3': 56,
}

GORN_N = {h: c // CPUS_PER_SLOT for h, c in HOST_CPUS.items()}

# md5sum heaters per host against the cold. Off: the servers are covered and
# their own load keeps the HDDs warm; 32 heaters took lab2's CPU past 85 C.
HEAT = {
    'lab1': 0,
    'lab2': 0,
    'lab3': 0,
}

# One-time runner nonces for workers which retained stale fixer tasks.
# Keep each nonce stable after deployment; removing it would restart it again.
GORN_RESTART_NONCE = {
    ('lab1', 4): 1,
    ('lab1', 7): 1,
}

SSH_TUNNELS = [
    {
        'key': 'ssh_jopa_tunnel',
        'keyn': '/tunnel/ssh_ampere_tunnel',
        'addr': 'mudak@45.11.171.78',
        'port': 22,
    },
    {
        'key': 'ssh_cz_tunnel',
        'keyn': '/tunnel/ssh_cz_tunnel',
        'addr': 'root@176.74.218.69',
        'port': 22,
    },
    {
        'key': 'ssh_oracle_tunnel',
        'keyn': '/tunnel/ssh_ampere_tunnel',
        'addr': 'ubuntu@o3pg.7mind.io',
        'port': 22,
    },
]

# Relay forwarding both TCP and UDP to a Warsaw edge; reachable from the
# labs without the socks detour, which is what puts QUIC back on the table.
SEAL_EDGE = '109.71.247.130:14880'

MESH_HOSTS = [
    'home ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIL2LO6DTXKzm7TDERJPj64WemRc6rrcAzNelywzTdGjH pg@stalix',
    'mini ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOR+Eb+hIcvatbPs/OtGW6cqcHIhGx5vrrxOelsDti09 pg@SamokhvlovsMini',
    'work ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIJXSN89veSBcurZJq1gZGynE/uzCj5a5J/1oFVi+YnqO pg@pg-osx',
    'note ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEPQ2JSZXM6trgJoh93LxFrVML/6IK7EyJ2UYeh2Bf+w note',
    'qypa ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIJ+dlhqSbk7lV+JHi5i7+m7wtpwul8/MZkL5Qd5cWC0M qypa',
]


@contextlib.contextmanager
def memfd(name):
    fd = os.memfd_create(name, flags=0)

    try:
        yield f'/proc/self/fd/{fd}'
    finally:
        os.close(fd)


def memfd_fds(*paths):
    # subprocess closes inherited descriptors; a child that must open a
    # memfd by its /proc/self/fd path needs the number passed through.
    return [int(p.rsplit('/', 1)[1]) for p in paths]


@contextlib.contextmanager
def multi(*args):
    with contextlib.ExitStack() as es:
        yield (es.enter_context(a) for a in args)


class IPerf:
    def __init__(self, port):
        self.port = port

    def pkgs(self):
        yield {
            'pkg': 'bin/iperf',
        }

    def run(self):
        exec_into('iperf', '-s', '-p', self.port)


class IPerf3:
    def __init__(self, port):
        self.port = port

    def pkgs(self):
        yield {
            'pkg': 'bin/iperf/3',
        }

    def run(self):
        # Override TMPDIR: default ${PWD} is root-owned, iperf3 mkstemp EACCES.
        exec_into('iperf3', '-s', '-p', self.port, TMPDIR='/var/run/i_perf_3')


class Heat:
    def __init__(self, num):
        self.uniq = num

    def run(self):
        exec_into('timeout', '100s', 'nice', '-n', '20', 'md5sum', '/dev/zero')

    def name(self):
        return f'heat_{self.uniq}'

    def users(self):
        return [
            self.name(),
        ]


class NodeExporter:
    def __init__(self, port):
        self.port = port

    def pkgs(self):
        yield {
            'pkg': 'bin/prometheus/node/exporter',
        }

        yield {'pkg': 'bin/sched/s3/metrics', 'delay': '30'}

    def prom_port(self):
        return self.port

    def run(self):
        # Kernel 7.2 changed /proc/fs/xfs/stat and the xfs collector fails
        # every scrape; S3 filesystems are collected from their mount namespaces.
        textfiles = '/var/run/node_exporter/textfile'
        os.makedirs(textfiles, exist_ok=True)
        exec_into('node_exporter', f'--web.listen-address=127.0.0.1:{self.port}',
                  '--no-collector.xfs', f'--collector.textfile.directory={textfiles}')


def make_dirs(path, owner=None):
    os.makedirs(path, exist_ok=True)

    if owner:
        shutil.chown(path, user=owner, group=owner)


class Collector:
    def __init__(self, port, host, listen):
        self.port = port
        self.host = host
        # Federators scrape this address; prometheus binds one address,
        # so the local scrape targets it too instead of loopback.
        self.listen = listen
        self.jobs = []

    def name(self):
        return 'collector'

    def prom_jobs(self):
        yield {
            'job_name': self.name(),
            'static_configs': [{'targets': [f'{self.listen}:{self.port}']}],
        }

    def proxies(self):
        yield {'name': 'collector', 'host': self.listen, 'port': self.port}

    def pkgs(self):
        yield {
            'pkg': 'bin/prometheus',
        }

    def config(self):
        return {
            'global': {
                'scrape_interval': '15s',
                'evaluation_interval': '15s',
                # Federation: per-host origin; else federator dedupes series.
                'external_labels': {'host': self.host},
            },
            'scrape_configs': self.jobs,
        }

    def prepare(self):
        srv = Service(self)
        make_dirs(srv.home_dir(), owner=srv.user())

    def run(self):
        with memfd('prometheus.conf') as fn:
            with open(fn, "w") as f:
                f.write(json.dumps(self.config(), sort_keys=True, indent=4))

            args = [
                'prometheus',
                f'--config.file={fn}',
                '--storage.tsdb.path=/home/collector/',
                f'--web.listen-address={self.listen}:{self.port}',
            ]

            exec_into(*args)


def get_key(k, timeout=120):
    # secrets_v2 answers 503 while etcd is not up yet, and is itself not
    # listening for the first seconds after boot: wait for both instead
    # of crash-looping the service. 404 (no such key) is raised at once.
    deadline = time.monotonic() + timeout

    while True:
        try:
            return ur.urlopen('http://localhost:8022' + k).read()
        except ue.HTTPError as e:
            if e.code != 503 or time.monotonic() > deadline:
                raise
        except ue.URLError:
            if time.monotonic() > deadline:
                raise

        time.sleep(1)


class Mesh:
    def __init__(self, host, peers, control, no_dial):
        self.host = host
        self.peers = peers
        self.control = control
        self.no_dial = no_dial

    def user(self):
        return 'root'

    def pkgs(self):
        yield {'pkg': 'bin/mesh'}

    def prom_port(self):
        # /metrics on the loopback control port.
        return int(self.control.rsplit(':', 1)[1])

    def config(self):
        keys = json.loads(get_key('/mesh/registry'))
        registry = []

        for host, peer in self.peers.items():
            if 'pub' not in peer:
                peer = dict(peer, pub=keys[host]['pub'])

            registry.append(peer)

        return {
            'index': self.peers[self.host]['index'],
            'registry_version': 4,
            'key': get_key(f'/mesh/{self.host}.key').decode().strip(),
            'endpoint': [{'proto': 'udp', 'addr': '::', 'port': 8057}],
            'subnet': '192.168.100.0/24',
            'tun': 'mesh0',
            'control': self.control,
            'dns': True,
            # <name>.lab.mesh answers with every reachable lab, <name>.labN.mesh
            # with that one; the lab proxy routes both by Host.
            'dns_records': {
                '*.lab': ['lab1', 'lab2', 'lab3'],
                **{f'*.{hn}': [hn] for hn in ['lab1', 'lab2', 'lab3']},
            },
            'registry': registry,
            'no_dial': self.no_dial,
        }

    def run(self):
        # The TUN persists across restarts; replace the previous address set.
        if os.path.exists('/sys/class/net/mesh0'):
            subprocess.run(['ip', '-f', 'inet', 'addr', 'flush', 'dev', 'mesh0'], check=True)

        with memfd('mesh.json') as conf:
            with open(conf, 'w') as f:
                json.dump(self.config(), f)

            exec_into('mesh', 'run', '-c', conf)


class MeshWeb:
    def __init__(self, control, listen):
        self.control = control
        self.listen = listen

    def name(self):
        return 'mesh_web'

    def pkgs(self):
        yield {'pkg': 'bin/mesh'}

    def proxies(self):
        yield {'name': 'mesh', 'port': int(self.listen.rsplit(':', 1)[1])}

    def run(self):
        exec_into('mesh', 'web', '-control', self.control, '-listen', self.listen)


class Gofra:
    # Multipath UDP encap. Overlay 192.168.103.0/24, TUN gofra0.
    def __init__(self, host, port, hosts, vip):
        self.host = host
        self.port = port
        self.hosts = hosts
        self.vip = vip

    def name(self):
        return 'gofra'

    def user(self):
        return 'root'

    def users(self):
        return ['root', 'gofra']

    def pkgs(self):
        yield {'pkg': 'bin/gofra/2'}
        yield {'pkg': 'bin/sched/hugepages', 'delay': '10'}

    def ini(self):
        lines = []
        lines.append('[me]')
        lines.append('vip     = ' + self.vip)
        lines.append('tun_dev = gofra0')
        lines.append('tun_mtu = 1472')
        lines.append('user    = gofra')
        lines.append('')
        lines.append('[peers]')
        for vip, underlays in sorted(self.hosts.items()):
            eps = ', '.join(f'{u}:{self.port}' for u in underlays)
            lines.append(f'{vip} = {eps}')
        lines.append('')
        lines.append('[udp]')
        lines.append('recv_buf = 16777216')
        lines.append('send_buf = 16777216')
        lines.append('')
        lines.append('[probe]')
        lines.append('timeout_ms = 2000')
        return '\n'.join(lines) + '\n'

    def run(self):
        with memfd('config.ini') as conf:
            with open(conf, 'w') as f:
                f.write(self.ini())
            exec_into('nice', '-n', '-20', 'gofra', '--config', conf)


class Ssh3:
    def __init__(self, port):
        self.port = port

    def user(self):
        return 'root'

    def pkgs(self):
        yield {
            'pkg': 'bin/ssh/3',
        }

    def run(self):
        args = [
            'ssh3-server',
            '-bind', f'0.0.0.0:{self.port}',
            '-cert', '/etc/keys/ssh3_cert.pem',
            '-key', '/etc/keys/ssh3_priv.key',
            '-url-path', '/',
        ]

        exec_into(*args, SSH3_LOG_FILE='/proc/self/fd/1')


HA_CONF = '''
global
    maxconn 100

defaults
    timeout connect 1ms
    timeout client 50000
    timeout server 50000

listen socks5
    bind 127.0.0.1:{port}
    mode tcp
    balance roundrobin
    retries 10
    option redispatch
'''


def haproxy_conf_parts(port, addrs):
    yield HA_CONF.replace('{port}', str(port))

    for n, addr in enumerate(addrs):
        yield f'    server server{n} {addr} check'


class SocksProxy:
    def __init__(self, port, addrs):
        self.v = HA_CONF
        self.p = port
        self.a = addrs
        self.t = 400

    def pkgs(self):
        yield {
            'pkg': 'bin/haproxy/ext',
        }

    def conf(self):
        return '\n'.join(haproxy_conf_parts(self.p, self.a)).strip() + '\n'

    def run(self):
        with memfd('haproxy.conf') as path:
            with open(path, 'w') as f:
                f.write(self.conf())

            tout = int((random.random() + 0.5) * self.t)

            exec_into('timeout', f'{tout}s', 'haproxy', '-f', path)


class SshTunnel:
    period = 3600

    def __init__(self, port, addr, keyn, user, rport, restart_offset):
        self.port = port
        self.addr = addr
        self.keyn = keyn
        self._usr = user
        self.rport = rport
        self.restart_offset = restart_offset

    def name(self):
        return self._usr

    def pkgs(self):
        yield {
            'pkg': 'bin/openssh/client',
        }

    def run(self):
        try:
            os.unlink('key')
        except Exception:
            pass

        with open('key', 'wb') as f:
            f.write(get_key(self.keyn))

        os.chmod('key', 0o400)

        exec_into(*self.command())

    def command(self):
        # Always target the next hourly slot, even after an early disconnect.
        remaining = self.period - (int(time.time()) - self.restart_offset) % self.period
        return [
            'timeout', f'{remaining}s',
            'ssh', '-q',
            '-p', str(self.rport),
            '-o', 'ServerAliveInterval=15',
            '-o', 'ServerAliveCountMax=3',
            '-o', 'StrictHostKeyChecking no',
            '-i', 'key',
            '-D', self.port,
            '-N',
            self.addr,
        ]


class SftpD:
    def __init__(self, port, path, s3_endpoint):
        self.port = port
        self.path = path
        self.s3_endpoint = s3_endpoint

    def users(self):
        return ['root', 'sftp_d']

    def pkgs(self):
        yield {
            'pkg': 'bin/sftp/go/patched',
        }

    def run(self):
        with multi(memfd("conf"), memfd("rsa"), memfd("ecdsa"), memfd("ed")) as (conf, rsa, ecdsa, ed):
            cfg = {
                'sftpd': {
                    'host_keys': [rsa, ecdsa, ed],
                },
            }

            with open(conf, 'w') as f:
                f.write(json.dumps(cfg, indent=4,sort_keys=True))

            with open(rsa, 'w') as f:
                f.write(open('/etc/keys/ssh_rsa').read())

            with open(ecdsa, 'w') as f:
                f.write(open('/etc/keys/ssh_ecdsa').read())

            with open(ed, 'w') as f:
                f.write(open('/etc/keys/ssh_ed25519').read())

            args = [
                'sftpgo', 'portable',
                '--config-file', conf,
                '--s3-bucket', self.path,
                '--s3-endpoint', self.s3_endpoint,
                '--s3-region', 'minio',
                '--s3-access-key', get_key('/s3/iam/geesefs/key').decode().strip(),
                '--s3-access-secret', get_key('/s3/iam/geesefs/secret').decode().strip(),
                '--password', 'qwerty123',
                '--username', 'anon',
                '--sftpd-port', str(self.port),
                '--fs-provider', 's3fs',
                '--s3-force-path-style',
                '--s3-skip-tls-verify',
                '--log-level', 'debug',
                # "." is no file to sftpgo: the log goes straight to stdout.
                # A real path, /dev/stdout too, gets rotated by renaming it,
                # and "" turns the log off in portable mode.
                '--log-file-path', '.',
            ]

            exec_into(*args, user=self.users()[1])


S3_CELL_SCRIPT = '''
set -xue

# Every host carries GPT partitions named S3_HDD_<i>, S3_STORE_<i> and
# S3_LOAD_<i> for each cell: the HDD is handed to the cell raw, the two SSD
# parts carry an xfs each, one for the blocks being written and one for the
# blocks being read. Names, not device paths: sdX moves between boots.
d=$(pwd)
i={index}

bypart() {
    for disk in /dev/sd?; do
        n=$(sgdisk -p $disk 2>/dev/null | awk -v want="$1" '$NF == want {print $1}')

        if [ -n "$n" ]; then
            echo "$disk$n"
            return 0
        fi
    done

    echo "no partition named $1" >&2
    return 1
}

# the loopback stand this used to be: images in the service directory
for img in ssd.img load.img store.img hdd.img; do
    [ -f $d/$img ] || continue
    old=$(losetup -a | grep -F " $d/$img" | cut -d: -f1)
    [ -z "$old" ] || losetup -d $old
    rm -f $d/$img
done

hdd=$(bypart S3_HDD_$i)
load=$(bypart S3_LOAD_$i)
store=$(bypart S3_STORE_$i)

for dev in $load $store; do
    [ "$(dd if=$dev bs=4 count=1 2>/dev/null)" = "XFSB" ] || mkfs.xfs -q -f $dev
done

mkdir -p $d/load $d/store
mount -t xfs $load $d/load
mount -t xfs $store $d/store

exec s3 cell -debug {listen} -metrics 127.0.0.1:{metrics} -load $d/load -store $d/store -hdd $hdd -c {config} -id {id} -rate 50M
'''


class S3Cell:
    # One append-only log per disk; the front puts object pieces here. It
    # listens on loopback for the repair of its own host and on the gofra
    # address for everyone else.
    def __init__(self, index, ipv4, port, metrics, cell_id, config):
        self.index = index
        self.listen = f'-listen 127.0.0.1:{port} -listen {ipv4}:{port}'
        # Prometheus on loopback only; the host's collector scrapes it.
        self.metrics = metrics
        # The cluster's config and the cell's id in it: queued in etcd
        # (rebuild/<id>), the cell leaves and writes its log again with
        # only the live pieces, reading other hosts over gofra.
        self.cell_id = cell_id
        self.config = config

    def name(self):
        return f's3_cell_{self.index}'

    def prom_port(self):
        return self.metrics

    def user(self):
        return 'root'

    def pkgs(self):
        yield {
            'pkg': 'bin/s3/store',
        }

        yield {
            'pkg': 'bin/xfsprogs',
        }

        yield {
            'pkg': 'bin/gptfdisk',
        }

    def run(self):
        with multi(memfd('run.sh'), memfd('config.json')) as (script, conf):
            with open(conf, 'w') as f:
                json.dump(self.config, f)

            with open(script, 'w') as f:
                f.write(S3_CELL_SCRIPT.replace('{listen}', self.listen).replace('{metrics}', str(self.metrics)).replace('{index}', str(self.index))
                        .replace('{config}', conf).replace('{id}', str(self.cell_id)))

            exec_into('/bin/unshare', '-m', '/bin/sh', script, PATH='/bin')


# The buckets of our s3 are static: the front, repair and web read them
# from the config, nothing about them lives in etcd, and the API makes
# none. A new consumer of s3 gets its bucket here first. pg holds personal
# artifacts that must stay inside our networks (the arc client ix fetches
# through s3.lab.mesh); nothing mirrors it.
S3_BUCKETS = ('cas', 'cix', 'etcd', 'fedora', 'geesefs', 'gorn', 'iso', 'logovo', 'loki', 'mirror', 'molot', 'ogorod', 'pg', 'repology', 'samogon', 'view', 'vm')


class S3Service:
    # front, repair and web share one config: the s3 etcd, the buckets and
    # every cell of the cluster by its gofra name. repair is the exception
    # for its own host: those cells it reaches over loopback and nothing else.
    def __init__(self, kind, listen, etcd, cell_ports, host, buckets, metrics=None, prometheus=None):
        self.kind = kind
        self.prometheus = prometheus
        # Prometheus on loopback (front and repair); web serves none.
        self.metrics = metrics
        # Addresses to serve on; the front also serves on gofra for the
        # processes that live in another network namespace (codex).
        self.listen = list(listen)
        self.etcd = etcd
        self.cell_ports = cell_ports
        self.host = host
        # Part of the instance, so a change of the list restarts the service.
        self.buckets = list(buckets)

    def name(self):
        return f's3_{self.kind}'

    def prom_ports(self):
        if self.metrics:
            yield self.metrics

    def pkgs(self):
        yield {
            'pkg': 'bin/s3/store',
        }

        if self.kind == 'repair':
            # The scan is the repair's lookout for puts whose front died
            # before settling; it needs the same config. Padded to a
            # multiple of three so the base64 has no '=' for ix's k=v.
            conf = json.dumps(self.config(), sort_keys=True)
            conf += ' ' * (-len(conf) % 3)

            yield {
                'pkg': 'bin/sched/s3/scan',
                'delay': '1000',
                # Not host or config: ix templates already mean the platform by host.
                's3_host': self.host,
                's3_config': base64.b64encode(conf.encode()).decode(),
            }

            # The keeper is a job of the cluster cron, run from whichever
            # host holds the scheduler's lock: every host has it, with its
            # own cells at loopback. It queues the compaction of a cell
            # whose disk is three quarters full.
            yield {
                'pkg': 'bin/s3/keeper/cron',
                's3_config': base64.b64encode(conf.encode()).decode(),
            }

    def proxies(self):
        if self.kind == 'front':
            yield {'name': 's3', 'port': int(self.listen[0].rsplit(':', 1)[1])}

        if self.kind == 'web':
            yield {'name': 's3web', 'port': int(self.listen[0].rsplit(':', 1)[1])}

    def config(self):
        cells = []

        for n in (1, 2, 3):
            host = f'lab{n}'
            where = '127.0.0.1' if self.kind == 'repair' and host == self.host else f'{host}.gofra'

            for i, port in enumerate(self.cell_ports):
                cells.append({'id': (n - 1) * len(self.cell_ports) + i, 'host': host, 'addr': f'{where}:{port}'})

        config = {'etcd': [self.etcd], 'buckets': self.buckets, 'cells': cells}

        if self.kind == 'web' and self.prometheus:
            config['dashboard'] = {'prometheus': self.prometheus, 'etcd_job': 'etcd_2'}

        return config

    def run(self):
        with memfd('config.json') as conf:
            with open(conf, 'w') as f:
                json.dump(self.config(), f)

            args = ['s3', self.kind, '-debug', '-c', conf]

            for addr in self.listen:
                args += ['-listen', addr]

            if self.kind == 'repair':
                # what it reads from other hosts goes over gofra
                args += ['-host', self.host, '-rate', '50M']

            if self.metrics:
                args += ['-metrics', f'127.0.0.1:{self.metrics}']

            exec_into(*args, PATH='/bin')


# The dev machines: one per host, a Fedora live system booted straight
# from its ISO, kept in the iso bucket, the root an overlay in RAM, /home
# a disk in the vm bucket. dev<N> runs on lab<N>.
DEV_VM_ISO = 'fedora/44-1.7'
DEV_VM_APPEND = 'root=live:CDLABEL=Fedora-WS-Live-44 rd.live.image'

# Started by the cmdline in every boot: the root is new each time. The
# mesh binary is a read-only disk (fw_cfg reads a byte per VM exit: 15 MB
# took longer than a start may), its config a credential.
DEV_VM_MESH_UNIT = r'''[Unit]
Description=lab mesh
Wants=network-online.target
Requires=dev-disk-by\x2did-virtio\x2dlabmesh.device
After=network-online.target dev-disk-by\x2did-virtio\x2dlabmesh.device

[Service]
ImportCredential=mesh.json
ExecStartPre=/bin/sh -c 'cat /dev/disk/by-id/virtio-labmesh > /run/lab-mesh && chmod 755 /run/lab-mesh'
ExecStart=/run/lab-mesh run -c ${CREDENTIALS_DIRECTORY}/mesh.json
Restart=always
RestartSec=5
'''


class S3Nbd:
    # /home of the dev machine: a block device over the vm bucket. Writes
    # live in memory and are committed every 10 s; a restart loses those
    # seconds. The socket gets a new name every start: a qemu of the old
    # process cannot reconnect to a disk older than what its guest holds.
    def __init__(self, disk, endpoint, metrics):
        self.disk = disk
        self.endpoint = endpoint
        self.metrics = metrics

    def name(self):
        return 's3_nbd'

    def prom_port(self):
        return self.metrics

    def pkgs(self):
        yield {'pkg': 'bin/s3/store'}

    def run(self):
        for name in os.listdir('.'):
            if name.endswith('.sock'):
                os.unlink(name)

        exec_into('s3', 'nbd', '-debug', '-endpoint', self.endpoint, '-bucket', 'vm', '-disk', self.disk,
                  '-size', '4T', '-socket', os.path.join(os.getcwd(), f'nbd-{os.urandom(8).hex()}.sock'),
                  '-metrics', f'127.0.0.1:{self.metrics}', PATH='/bin')


class GuestMesh(Mesh):
    # The mesh node inside a dev machine: no listeners, it dials the labs.
    def config(self):
        c = super().config()
        c['endpoint'] = []
        c['sshd'] = True

        for k in ('dns', 'dns_records'):
            c.pop(k, None)

        return c


class DevVm:
    # qemu with KVM and user-mode networking: the host gets neither a tap
    # nor a route. The console and QMP are unix sockets here; mesh inside
    # the guest is the way in, socks the way out.
    install_unit = '''[Unit]
Description=Dev VM host setup
Requires=home.mount
Wants=network-online.target
After=home.mount network-online.target
ConditionPathIsMountPoint=/home
ConditionFileIsExecutable=/home/install.sh

[Service]
Type=oneshot
WorkingDirectory=/home
ExecStart=/home/install.sh
RemainAfterExit=yes
TimeoutStartSec=30min
'''
    # The kernel selects colder file pages. EAGAIN means the requested
    # amount could not be reclaimed; the next attempt still waits 1 s.
    reclaim_script = '''import errno
import time

print("Requesting 16 MiB of file-cache reclaim every 1 second", flush=True)
while True:
    time.sleep(1)
    try:
        with open('/sys/fs/cgroup/memory.reclaim', 'w') as reclaim:
            reclaim.write('16M swappiness=0\\n')
    except OSError as error:
        if error.errno != errno.EAGAIN:
            raise
'''
    reclaim_unit = '''[Unit]
Description=Gradual dev VM file-cache reclaim
After=lab-install.service

[Service]
ImportCredential=lab-reclaim.py
ExecStart=/usr/bin/python3 ${CREDENTIALS_DIRECTORY}/lab-reclaim.py
Nice=19
IOSchedulingClass=idle
Restart=on-failure
RestartSec=30
'''

    def __init__(self, vm, mesh_hosts, s3_front, cpus, memory):
        self.vm = vm
        self.mesh_hosts = mesh_hosts
        self.s3_front = s3_front
        self.cpus = cpus
        self.memory = memory

    def name(self):
        return 'dev_vm'

    def users(self):
        # users[0]=root: /dev/kvm; qemu drops to dev_vm once it is open.
        return ['root', 'dev_vm']

    def pkgs(self):
        yield {'pkg': 'bin/qemu/11/1'}
        yield {'pkg': 'aux/seabios'}
        yield {'pkg': 'aux/qemu/roms'}
        yield {'pkg': 'bin/mesh'}
        yield {'pkg': 'bin/wirez'}

    def fetch(self, key):
        # Into the service directory, in RAM: a live system reads its image
        # all over the place, and over s3 every miss is a read from a disk.
        # Kept across restarts while its size matches.
        with ur.urlopen(f'http://{self.s3_front}/iso/{DEV_VM_ISO}/{key}') as r:
            if os.path.exists(key) and os.path.getsize(key) == int(r.headers['Content-Length']):
                return

            with open(key + '.tmp', 'wb') as f:
                shutil.copyfileobj(r, f, 1 << 20)

        os.rename(key + '.tmp', key)

    def nbd_socket(self):
        names = [n for n in os.listdir('/var/run/s3_nbd') if n.endswith('.sock')]

        if len(names) != 1:
            raise RuntimeError(f's3_nbd sockets: {names}')

        return '/var/run/s3_nbd/' + names[0]

    def credential(self, slot, name, data):
        # A memfd, so the mesh key never touches a disk, at a high descriptor:
        # wirez gives the command 3..6 of its own.
        fd = os.memfd_create(name, 0)
        os.write(fd, f'io.systemd.credential.binary:{name}={base64.b64encode(data.encode()).decode()}'.encode())
        os.dup2(fd, slot)
        os.close(fd)

        return ['-smbios', f'type=11,path=/proc/self/fd/{slot}']

    def run(self):
        if not os.path.exists('/dev/kvm'):
            # Under TCG the guest does not get past its generators: wait
            # for a host booted with KVM, the restart after it starts us.
            print('no /dev/kvm, the dev machine waits for a reboot', flush=True)
            signal.pause()

        for key in ('linux', 'initrd', 'live.iso'):
            self.fetch(key)

        # The binary padded to whole sectors; zeros after an ELF are ignored.
        with open(os.path.realpath('/ix/realm/system/bin/mesh'), 'rb') as f:
            data = f.read()

        with open('mesh.img', 'wb') as f:
            f.write(data + b'\0' * (-len(data) % 4096))

        mesh = json.dumps(GuestMesh(self.vm, self.mesh_hosts, '127.0.0.1:8058', []).config())
        append = ' '.join([
            DEV_VM_APPEND,
            'console=ttyS0',
            'systemd.unit=multi-user.target',
            'enforcing=0',
            # The disk going away (s3_nbd restarted) is a panic, and the
            # panic a fresh boot from what was committed.
            'systemd.mount-extra=LABEL=home:/home:nilfs2:discard,errors=panic,nofail',
            'panic=1',
            'systemd.wants=lab-mesh.service',
            'systemd.wants=lab-install.service',
            'systemd.wants=lab-reclaim.service',
        ])

        # Under wirez: whatever the guest dials outside goes through the jopa
        # tunnel, the labs' underlay and gofra direct (mesh). The mirror's
        # guest-visible address maps to this lab's loopback through wirez.
        exec_into(
            'wirez', '-q', '-D', '127.0.0.1', '-F', '127.0.0.1:8018',
            '-B', '10.0.0.0/24', '-B', '192.168.103.0/24',
            '-L', '10.1.1.2:8102:127.0.0.1:8102/tcp', '--',
            'qemu-system-x86_64',
            '-name', self.vm,
            '-machine', 'q35',
            '-accel', 'kvm',
            '-cpu', 'max',
            '-smp', str(self.cpus),
            '-m', f'{self.memory}G',
            '-nodefaults', '-no-user-config', '-nographic', '-no-reboot',
            '-serial', 'unix:console.sock,server=on,wait=off',
            '-qmp', 'unix:qmp.sock,server=on,wait=off',
            '-L', '/ix/realm/system/share/qemu',
            '-kernel', 'linux', '-initrd', 'initrd', '-append', append,
            '-drive', 'if=none,id=iso,media=cdrom,readonly=on,file=live.iso',
            '-device', 'ide-cd,drive=iso,bus=ide.0',
            '-drive', f'if=none,id=home,format=raw,discard=unmap,file.driver=nbd,'
                      f'file.server.type=unix,file.server.path={self.nbd_socket()},file.export={self.vm}',
            '-device', 'virtio-blk-pci,drive=home,serial=home',
            '-netdev', 'user,id=net0',
            '-device', 'virtio-net-pci,netdev=net0,romfile=',
            '-device', 'virtio-rng-pci',
            # Return guest-free pages to the lab without shrinking guest RAM.
            '-device', 'virtio-balloon-pci,id=balloon0,free-page-reporting=on',
            '-drive', 'if=none,id=mesh,format=raw,readonly=on,file=mesh.img',
            '-device', 'virtio-blk-pci,drive=mesh,serial=labmesh',
            *self.credential(100, 'mesh.json', mesh),
            *self.credential(101, 'systemd.extra-unit.lab-mesh.service', DEV_VM_MESH_UNIT),
            *self.credential(102, 'systemd.extra-unit.lab-install.service', self.install_unit),
            *self.credential(103, 'systemd.extra-unit.lab-reclaim.service', self.reclaim_unit),
            *self.credential(104, 'lab-reclaim.py', self.reclaim_script),
            '-run-with', 'user=dev_vm',
            PATH='/bin',
            TMPDIR=os.getcwd(),
        )


class S3Manager:
    # A stock S3 web client against our front, so the API gets exercised by
    # someone else's code: minio-go, path style, plain http, any keys.
    def __init__(self, port, endpoint):
        self.port = port
        self.endpoint = endpoint

    def name(self):
        return 's3_manager'

    def pkgs(self):
        yield {
            'pkg': 'bin/s3/manager',
        }

    def proxies(self):
        yield {'name': 's3manager', 'port': self.port}

    def run(self):
        exec_into(
            's3manager',
            PATH='/bin',
            PORT=self.port,
            ENDPOINT=self.endpoint,
            ACCESS_KEY_ID='lab',
            SECRET_ACCESS_KEY='lab',
            REGION='us-east-1',
            USE_SSL='false',
            BUCKET_LOOKUP='Path',
            PUBLIC_URL='https://s3.lab.mesh/{bucket}/{key}',
        )


DB_PREPARE = '''
set -xue
mkdir -p /home/root/.ssh
chmod 0700 /home/root/.ssh
cp /etc/sudo/authorized_keys /home/root/.ssh/
'''


class DropBear:
    def __init__(self, host, port):
        self.host = host
        self.port = port
        self.script = DB_PREPARE

    def user(self):
        return 'root'

    def pkgs(self):
        yield {
            'pkg': 'bin/dropbear/2024',
        }

    def run(self):
        subprocess.run(['/bin/sh'], input=self.script.encode())

        with memfd('pid') as pid:
            args = [
                'dropbear',
                '-p', f'{self.host}:{self.port}',
                '-s', '-e', '-E', '-F',
                '-P', pid,
                '-r', '/etc/keys/dss',
                '-r', '/etc/keys/rsa',
                '-r', '/etc/keys/ecdsa',
                '-r', '/etc/keys/ed25519',
            ]

            exec_into(*args)


class DropBear2(DropBear):
    pass


class GornSsh:
    def __init__(self, uniq, host, port, nebula_host, store_endpoint):
        self.uniq = uniq
        self.host = host
        self.port = port
        self.nebula_host = nebula_host
        self.store_endpoint = store_endpoint

    def name(self):
        return f'gorn_{self.uniq}'

    def user(self):
        return 'root'

    def users(self):
        return ['root']

    def std_dir(self):
        return f'/var/run/{self.name()}/std'

    def pkgs(self):
        yield {
            'pkg': 'bin/dropbear/2024',
        }

        yield {
            'pkg': 'bin/su/exec',
        }

        yield {
            'pkg': 'etc/lab/user/home',
            'user': self.name(),
            'user_home': self.home_dir(),
        }

    def home_dir(self):
        return f'/var/run/{self.name()}/home'

    def work_dir(self):
        return f'/var/run/{self.name()}/work'

    def log_sources(self):
        yield {
            'job_name': f'{self.name()}/task',
            'path': f'{self.home_dir()}/gorn-wrap.log',
            'labels': {
                'service': 'gorn_task',
                'stream': self.name(),
            },
        }

    def prepare(self):
        u = self.name()
        make_dirs(self.home_dir(), owner=u)
        ssh_dir = f'{self.home_dir()}/.ssh'
        make_dirs(ssh_dir, owner=u)
        os.chmod(ssh_dir, 0o700)
        make_dirs(self.work_dir(), owner=u)

    def run(self):
        u = self.name()
        ak = f'{self.home_dir()}/.ssh/authorized_keys'

        with open(ak, 'wb') as f:
            f.write(get_key(f'/gorn/{self.nebula_host}.{u}.pub'))

        os.chmod(ak, 0o600)
        shutil.chown(ak, user=u, group=u)

        with multi(memfd('pid'), memfd('dss'), memfd('rsa'), memfd('ecdsa'), memfd('ed25519')) as (pid, dss, rsa, ecdsa, ed25519):
            for src, dst in [
                ('/etc/keys/dss', dss),
                ('/etc/keys/rsa', rsa),
                ('/etc/keys/ecdsa', ecdsa),
                ('/etc/keys/ed25519', ed25519),
            ]:
                with open(src, 'rb') as sf, open(dst, 'wb') as df:
                    df.write(sf.read())

            args = [
                'dropbear',
                '-p', f'{self.host}:{self.port}',
                '-s', '-e', '-E', '-F',
                '-P', pid,
                '-r', dss,
                '-r', rsa,
                '-r', ecdsa,
                '-r', ed25519,
            ]

            exec_into(*args, user=u, MOLOT_STORE_ENDPOINT=self.store_endpoint)


class GornBase:
    def user(self):
        return 'root'

    def users(self):
        return ['root']

    def std_dir(self):
        return f'/var/run/{self.name()}/std'

    def home_dir(self):
        return f'{self.std_dir()}/home'

    def pkgs(self):
        yield {
            'pkg': 'bin/gorn',
        }

        yield {
            'pkg': 'bin/su/exec',
        }

        yield {
            'pkg': 'etc/lab/user/home',
            'user': self.name(),
            'user_home': self.home_dir(),
        }

    def prepare(self):
        u = self.name()
        make_dirs(self.home_dir(), owner=u)
        ssh_dir = f'{self.home_dir()}/.ssh'
        make_dirs(ssh_dir, owner=u)
        os.chmod(ssh_dir, 0o700)

    def base_config(self):
        eps = []

        for e in self.endpoints:
            eps.append({
                'host': e['host'],
                'port': e['port'],
                'user': e['user'],
                'path': e['path'],
                'log_path': e['log_path'],
                'ssh_key': get_key(f"/gorn/{e['nebula_host']}.{e['user']}.priv").decode(),
            })

        return {
            'endpoints': eps,
            # serve binds this; control takes the port off it to reach
            # whichever host holds the election lock.
            'serve': {'listen': self.serve_listen},
            'hosts': {
                ep['host']: {'cpus_per_slot': CPUS_PER_SLOT}
                for ep in self.endpoints
            },
            'etcd': {
                'endpoints': list(self.etcd_endpoints),
            },
            's3': {
                'endpoint': self.s3['endpoint'],
                'region': self.s3['region'],
                'bucket': self.s3['bucket'],
                'access_key': get_key('/s3/iam/gorn/key').decode().strip(),
                'secret_key': get_key('/s3/iam/gorn/secret').decode().strip(),
                'use_path_style': self.s3.get('use_path_style', True),
            },
        }

    def queue_config(self):
        master = self.subcommand() == 'serve'
        args = ['gorn', 'queue-key', '--etcd', self.s3['key_endpoint']]

        if not master:
            args.append('--rpc')

        key = subprocess.check_output(
            args, input=get_key('/codex/auth/key'), timeout=45,
        ).decode().strip()

        if not re.fullmatch('[a-f0-9]{64}', key):
            raise ValueError('invalid Gorn queue key')

        return {'key' if master else 'control_key': key}

    def run(self):
        cfg = self.config()

        cfg['queue'] = self.queue_config()

        with memfd('conf') as fn:
            with open(fn, 'w') as f:
                f.write(json.dumps(cfg))

            exec_into(
                'gorn', self.subcommand(), '--config', fn,
                user=self.name(),
                PATH='/bin',
                ETCDCTL_ENDPOINTS=','.join(self.etcd_endpoints),
            )


class Gorn(GornBase):
    def __init__(self, endpoints, s3, etcd_endpoints, serve_listen):
        self.endpoints = endpoints
        self.s3 = s3
        self.etcd_endpoints = list(etcd_endpoints)
        self.serve_listen = serve_listen

    def name(self):
        return 'gorn'

    def subcommand(self):
        return 'serve'

    def config(self):
        return self.base_config()


class GornCtl(GornBase):
    def __init__(self, endpoints, s3, listen, etcd_endpoints, serve_listen, loki):
        self.endpoints = endpoints
        self.s3 = s3
        self.listen = listen
        self.etcd_endpoints = list(etcd_endpoints)
        self.serve_listen = serve_listen
        # Task pages read the task log through control; promtail files it
        # under service=gorn_task, which is control's default selector.
        self.loki = loki

    def name(self):
        return 'gorn_ctl'

    def subcommand(self):
        return 'control'

    def proxies(self):
        yield {'name': 'api.gorn', 'port': int(self.listen.rsplit(':', 1)[1])}

    def config(self):
        cfg = self.base_config()
        cfg['control'] = {'listen': self.listen, 'loki': self.loki}
        return cfg


class GornCtlMesh(GornCtl):
    # Control on the gofra address, for callers that cannot use loopback
    # or the proxy: the fixer's wirez container dials 192.* directly.
    def name(self):
        return 'gorn_ctl_mesh'

    def proxies(self):
        return []


class GornProm(GornBase):
    def __init__(self, endpoints, s3, port, etcd_endpoints, serve_listen):
        self.endpoints = endpoints
        self.s3 = s3
        self.port = port
        self.etcd_endpoints = list(etcd_endpoints)
        self.serve_listen = serve_listen

    def name(self):
        return 'gorn_prom'

    def subcommand(self):
        return 'prom'

    def config(self):
        cfg = self.base_config()
        cfg['prom'] = {'listen': f'127.0.0.1:{self.port}'}
        return cfg

    def prom_port(self):
        return self.port


class GornWeb:
    def __init__(self, api, listen):
        self.api = api
        self.listen = listen

    def name(self):
        return 'gorn_web'

    def pkgs(self):
        yield {
            'pkg': 'bin/gorn',
        }

    def proxies(self):
        yield {'name': 'gorn', 'port': int(self.listen.rsplit(':', 1)[1])}

    def run(self):
        cfg = {
            'web': {
                'api': self.api,
                'listen': self.listen,
            },
        }

        with memfd('conf') as fn:
            with open(fn, 'w') as f:
                f.write(json.dumps(cfg))

            exec_into('gorn', 'web', '--config', fn, PATH='/bin')


class MolotWeb:
    # Per-run ledger browser. One per host; reach via <host>.mesh:port.
    def __init__(self, listen, gorn_api, s3_endpoint, s3_bucket):
        self.listen = listen
        self.gorn_api = gorn_api
        self.s3_endpoint = s3_endpoint
        self.s3_bucket = s3_bucket

    def name(self):
        return 'molot_web'

    def pkgs(self):
        yield {
            'pkg': 'bin/molot',
        }

    def proxies(self):
        yield {'name': 'molot', 'port': int(self.listen.rsplit(':', 1)[1])}

    def run(self):
        aws_key = get_key('/s3/iam/molot/key').decode().strip()
        aws_secret = get_key('/s3/iam/molot/secret').decode().strip()

        exec_into(
            'molot', 'web',
            '--listen', self.listen,
            GORN_API=self.gorn_api,
            S3_ENDPOINT=self.s3_endpoint,
            S3_BUCKET=self.s3_bucket,
            AWS_ACCESS_KEY_ID=aws_key,
            AWS_SECRET_ACCESS_KEY=aws_secret,
            PATH='/bin',
        )


class LogovoCollect:
    # Receives session log portions; reached through web, which lab_proxy
    # publishes as logovo.lab.mesh, so this stays on loopback.
    def __init__(self, listen, s3_endpoint, s3_bucket):
        self.listen = listen
        self.s3_endpoint = s3_endpoint
        self.s3_bucket = s3_bucket

    def name(self):
        return 'logovo_collect'

    def pkgs(self):
        yield {
            'pkg': 'bin/logovo',
        }

    def run(self):
        exec_into(
            'logovo', 'collect',
            '-listen', self.listen,
            '-store', f's3://{self.s3_bucket}',
            S3_ENDPOINT=self.s3_endpoint,
            AWS_ACCESS_KEY_ID=get_key(f'/s3/iam/{self.s3_bucket}/key').decode().strip(),
            AWS_SECRET_ACCESS_KEY=get_key(f'/s3/iam/{self.s3_bucket}/secret').decode().strip(),
            PATH='/bin',
        )


class LogovoServe:
    # Search API over the latest index, fetched from S3 whenever it changes.
    def __init__(self, listen, s3_endpoint, s3_bucket):
        self.listen = listen
        self.s3_endpoint = s3_endpoint
        self.s3_bucket = s3_bucket

    def name(self):
        return 'logovo_serve'

    def pkgs(self):
        yield {
            'pkg': 'bin/logovo',
        }

    def run(self):
        exec_into(
            'logovo', 'serve',
            '-listen', self.listen,
            '-store', f's3://{self.s3_bucket}',
            '-dir', os.path.join(os.getcwd(), 'index'),
            S3_ENDPOINT=self.s3_endpoint,
            AWS_ACCESS_KEY_ID=get_key(f'/s3/iam/{self.s3_bucket}/key').decode().strip(),
            AWS_SECRET_ACCESS_KEY=get_key(f'/s3/iam/{self.s3_bucket}/secret').decode().strip(),
            PATH='/bin',
        )


class LogovoWeb:
    # What stands behind logovo.lab.mesh: the page, /v1/portions proxied to
    # collect for `logovo scan`, the rest of /v1/ proxied to serve.
    def __init__(self, listen, api, collect):
        self.listen = listen
        self.api = api
        self.collect = collect

    def name(self):
        return 'logovo_web'

    def pkgs(self):
        yield {
            'pkg': 'bin/logovo',
        }

    def proxies(self):
        yield {'name': 'logovo', 'port': int(self.listen.rsplit(':', 1)[1])}

    def run(self):
        exec_into('logovo', 'web', '-listen', self.listen, '-api', self.api, '-collect', self.collect, PATH='/bin')


class MolotCache:
    # Shared IX package cache. Public inside the ordinary/overlay networks:
    # the uid index and artifacts are content-addressed and contain no secrets.
    def __init__(self, listen, s3_endpoint, s3_bucket, also_listen=()):
        self.listen = listen
        # More addresses for the same process (molot 44 repeats --listen).
        self.also_listen = list(also_listen)
        self.s3_endpoint = s3_endpoint
        self.s3_bucket = s3_bucket

    def name(self):
        return 'molot_cache'

    def command(self):
        return 'cache'

    def proxies(self):
        if self.command() == 'cache':
            yield {'name': 'cache', 'port': int(self.listen.rsplit(':', 1)[1])}

    def pkgs(self):
        yield {
            'pkg': 'bin/molot',
        }

    def run(self):
        aws_key = get_key('/s3/iam/molot/key').decode().strip()
        aws_secret = get_key('/s3/iam/molot/secret').decode().strip()

        listens = []

        for addr in [self.listen] + self.also_listen:
            listens += ['--listen', addr]

        exec_into(
            'molot', self.command(),
            *listens,
            '--index-bucket', self.s3_bucket,
            '--index-key', 'complete',
            '--index-ttl', '30s',
            S3_ENDPOINT=self.s3_endpoint,
            S3_BUCKET=self.s3_bucket,
            AWS_ACCESS_KEY_ID=aws_key,
            AWS_SECRET_ACCESS_KEY=aws_secret,
            TMPDIR=os.getcwd(),
            PATH='/bin',
        )


class MolotStore(MolotCache):
    def name(self):
        return 'molot_store'

    def command(self):
        return 'store'


class Artifacts:
    def __init__(self, bind_addr, port, upload_port, s3_endpoint):
        self.bind_addr = bind_addr
        self.port = port
        self.upload_port = upload_port
        self.s3_endpoint = s3_endpoint

    def pkgs(self):
        yield {'pkg': 'bin/artifacts'}

    def proxies(self):
        yield {'name': 'view', 'port': self.port}
        yield {'name': 'upload.view', 'port': self.upload_port}

    def run(self):
        from urllib.parse import quote
        key = quote(get_key('/s3/iam/view/key').decode().strip(), safe='')
        secret = quote(get_key('/s3/iam/view/secret').decode().strip(), safe='')
        scheme, host = self.s3_endpoint.split('://', 1)
        exec_into(
            'artifacts', '--port', self.port,
            '--upload-bind', self.bind_addr, '--upload-port', self.upload_port,
            PATH='/bin', HOME=os.getcwd(), TMPDIR=os.getcwd(),
            MC_HOST_view=f'{scheme}://{key}:{secret}@{host}',
        )


class FedoraMirror:
    # Each host is independent. S3 holds complete files; concurrent misses
    # may download and PUT the same file twice. Only metalink.xml expires.
    # Snapshot URLs pin repomd.xml while RPMs and hashed repodata are shared.
    ns = {'m': 'http://www.metalinker.org/'}
    metadata_ttl = 600

    def __init__(self, port, public_url, s3_endpoint, socks):
        self.port = port
        self.public_url = public_url.rstrip('/')
        self.s3_endpoint = s3_endpoint.rstrip('/') + '/fedora'
        self.socks = socks

    def pkgs(self):
        yield {'pkg': 'bin/curl'}

    def prom_port(self):
        return self.port

    def s3(self, key, method='GET', data=None, headers=None):
        from urllib.parse import quote
        req = ur.Request(self.s3_endpoint + '/' + quote(key, safe='/'),
                         data=data, headers=headers or {}, method=method)
        try:
            return ur.build_opener(ur.ProxyHandler({})).open(req, timeout=120)
        except ue.HTTPError as e:
            if e.code == 404 and method in ('GET', 'HEAD'):
                e.close()
                return None
            raise

    def put(self, key, file, content_type='application/octet-stream'):
        file.seek(0, os.SEEK_END)
        size = file.tell()
        file.seek(0)
        with self.s3(key, 'PUT', file, {'Content-Length': str(size), 'Content-Type': content_type}):
            pass

    def download(self, urls, file, checksum=None, validate=None):
        # Try random mirrors directly first, then the shared SOCKS balancer.
        # Explicit proxy options also override any inherited proxy settings.
        urls = random.sample(list(dict.fromkeys(urls)), min(3, len(set(urls))))
        for route in ('direct', 'proxy'):
            for url in urls:
                file.seek(0)
                file.truncate()
                proxy = ['--proxy', '', '--noproxy', '*'] if route == 'direct' else [
                    '--proxy', 'socks5h://' + self.socks, '--noproxy', '']
                cmd = ['curl', '--disable', '--fail', '--silent', '--show-error', '--location',
                       '--proto', '=https', '--proto-redir', '=https',
                       '--connect-timeout', '5', '--max-time', '120',
                       '--speed-time', '15', '--speed-limit', '1024', *proxy, url]
                try:
                    res = subprocess.run(cmd, stdout=file, stderr=subprocess.PIPE, timeout=125)
                except subprocess.TimeoutExpired:
                    res = subprocess.CompletedProcess(cmd, 28, stderr=b'download timeout')
                good = res.returncode == 0
                if good and checksum:
                    file.seek(0)
                    good = hashlib.file_digest(file, checksum[0]).hexdigest() == checksum[1]
                if good and validate:
                    file.seek(0)
                    try:
                        validate(file.read())
                    except (ValueError, SyntaxError):
                        good = False
                self.counts[f'downloads_{route}_total'] += 1
                if good:
                    print(f'fetch {route} {url} bytes={file.seek(0, os.SEEK_END)}', flush=True)
                    file.seek(0)
                    return
                self.counts['download_failures_total'] += 1
                print(f'fetch failed {route} {url}: {res.stderr.decode(errors="replace").strip() or "checksum mismatch"}', flush=True)
        raise OSError('all mirrors failed, directly and through SOCKS')

    def metalink_info(self, data):
        import xml.etree.ElementTree as ET
        from urllib.parse import urlsplit
        root = ET.fromstring(data)
        file = root.find('.//m:file[@name="repomd.xml"]', self.ns)
        if file is None:
            raise ValueError('metalink has no repomd.xml')
        sha = file.findtext('m:verification/m:hash[@type="sha256"]', namespaces=self.ns)
        urls = [u.text for u in file.findall('m:resources/m:url', self.ns)
                if u.text and urlsplit(u.text).scheme == 'https'
                and urlsplit(u.text).path.endswith('/repodata/repomd.xml')]
        if not sha or not re.fullmatch('[0-9a-f]{64}', sha) or not urls:
            raise ValueError('metalink has no SHA256 or HTTPS mirrors')
        return root, file, sha, urls

    def metalink(self, repo, arch):
        import tempfile
        import xml.etree.ElementTree as ET
        from email.utils import parsedate_to_datetime
        from urllib.parse import urlencode
        key = f'{repo}/{arch}/metalink.xml'
        data = None
        cached = self.s3(key)
        if cached is not None:
            with cached:
                age = time.time() - parsedate_to_datetime(cached.headers['Last-Modified']).timestamp()
                if age < self.metadata_ttl:
                    data = cached.read()
        if data is None:
            url = 'https://mirrors.fedoraproject.org/metalink?' + urlencode({
                'repo': repo, 'arch': arch, 'protocol': 'https'})
            with tempfile.TemporaryFile() as tmp:
                self.download([url], tmp, validate=self.metalink_info)
                data = tmp.read()
                _, _, sha, _ = self.metalink_info(data)
                # Publish the snapshot before the mutable discovery document.
                self.put(f'{repo}/{arch}/snapshots/{sha}/metalink.xml', io.BytesIO(data), 'application/xml')
                self.put(key, io.BytesIO(data), 'application/xml')
        # Librepo expects unprefixed Metalink elements and the mm prefix for
        # MirrorManager extensions, rather than ElementTree's ns0/ns1 names.
        ET.register_namespace('', self.ns['m'])
        ET.register_namespace('mm', 'http://fedorahosted.org/mirrormanager')
        root, file, sha, _ = self.metalink_info(data)
        resources = file.find('m:resources', self.ns)
        resources.clear()
        ET.SubElement(resources, '{' + self.ns['m'] + '}url',
                      {'type': 'http', 'protocol': 'http', 'preference': '100'}).text = (
            f'{self.public_url}/{repo}/{arch}/{sha}/repodata/repomd.xml')
        # Alternate repomd versions must not send clients to external mirrors.
        for child in list(file):
            if child.tag.endswith('}alternates'):
                file.remove(child)
        return ET.tostring(root, encoding='utf-8', xml_declaration=True)

    def file_key(self, repo, arch, sha, path):
        if path == 'repodata/repomd.xml':
            return f'{repo}/{arch}/snapshots/{sha}/repomd.xml'
        return f'{repo}/{arch}/files/{path}'

    def fill(self, repo, arch, sha, path):
        import tempfile
        import xml.etree.ElementTree as ET
        from urllib.parse import quote
        snapshot = self.s3(f'{repo}/{arch}/snapshots/{sha}/metalink.xml')
        if snapshot is None:
            raise FileNotFoundError('unknown repository snapshot')
        with snapshot:
            _, _, expected, urls = self.metalink_info(snapshot.read())
        if expected != sha:
            raise ValueError('snapshot checksum mismatch')
        checksum = None
        if path == 'repodata/repomd.xml':
            checksum = ('sha256', sha)
        elif path.startswith('repodata/'):
            repomd_key = self.file_key(repo, arch, sha, 'repodata/repomd.xml')
            repomd = self.s3(repomd_key)
            if repomd is None:
                self.fill(repo, arch, sha, 'repodata/repomd.xml')
                repomd = self.s3(repomd_key)
            with repomd:
                root = ET.fromstring(repomd.read())
            ns = {'r': 'http://linux.duke.edu/metadata/repo'}
            for entry in root.findall('r:data', ns):
                location = entry.find('r:location', ns)
                if location is not None and location.get('href') == path:
                    check = entry.find('r:checksum', ns)
                    checksum = (check.get('type'), check.text)
                    break
            if checksum is None:
                raise FileNotFoundError('file is not in this repomd.xml')
        # DNF checks RPM checksums and Fedora signatures itself. Metadata is
        # checked here too, anchored in Fedora's HTTPS metalink.
        urls = [url.removesuffix('repodata/repomd.xml') + quote(path, safe='/') for url in urls]
        with tempfile.TemporaryFile() as tmp:
            self.download(urls, tmp, checksum)
            self.put(self.file_key(repo, arch, sha, path), tmp)
        self.counts['cache_fills_total'] += 1

    def server(self, bind='0.0.0.0'):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from urllib.parse import parse_qs, unquote, urlsplit
        self.counts = collections.Counter()
        app = self

        class Handler(BaseHTTPRequestHandler):
            def do_HEAD(self):
                self.respond(True)

            def do_GET(self):
                self.respond(False)

            def end_headers(self):
                self.started = True
                super().end_headers()

            def respond(self, head):
                self.started = False
                try:
                    self.serve(head)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                except Exception as e:
                    app.counts['errors_total'] += 1
                    self.log_error('%s', e)
                    if isinstance(e, ue.HTTPError):
                        e.close()
                    if self.started:
                        self.close_connection = True
                    else:
                        code = 404 if isinstance(e, FileNotFoundError) else 503
                        if isinstance(e, ue.HTTPError) and e.code == 416:
                            code = 416
                        self.send_error(code)

            def bytes(self, data, content_type, head):
                self.send_response(200)
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                if not head:
                    self.wfile.write(data)

            def serve(self, head):
                url = urlsplit(self.path)
                if url.path == '/healthz':
                    return self.bytes(b'ok\n', 'text/plain', head)
                if url.path == '/metrics':
                    names = ('cache_hits_total', 'cache_misses_total', 'cache_fills_total',
                             'downloads_direct_total', 'downloads_proxy_total',
                             'download_failures_total', 'errors_total')
                    data = ''.join(f'fedora_mirror_{k} {app.counts[k]}\n' for k in names).encode()
                    return self.bytes(data, 'text/plain; version=0.0.4', head)
                if url.path == '/metalink':
                    query = parse_qs(url.query)
                    repo = query.get('repo', [''])[0]
                    arch = query.get('arch', [''])[0]
                else:
                    parts = unquote(url.path).lstrip('/').split('/', 3)
                    if len(parts) != 4:
                        raise FileNotFoundError('expected repo/arch/snapshot/path')
                    repo, arch, sha, path = parts
                    if (not re.fullmatch('[0-9a-f]{64}', sha)
                            or not path.startswith(('Packages/', 'repodata/'))
                            or any(p in ('', '.', '..') for p in path.split('/'))
                            or '\\' in path or any(ord(c) < 32 for c in path)):
                        raise FileNotFoundError('invalid repository path')
                if (not re.fullmatch(r'(fedora|updates)-[a-zA-Z0-9_.-]+', repo)
                        or not re.fullmatch(r'[a-zA-Z0-9_]+', arch)):
                    raise FileNotFoundError('invalid repository or architecture')
                if url.path == '/metalink':
                    return self.bytes(app.metalink(repo, arch), 'application/metalink+xml', head)
                key = app.file_key(repo, arch, sha, path)
                # The S3 frontend supports single byte ranges. A multi-range
                # request gets the full representation, as permitted by HTTP.
                headers = {}
                if 'Range' in self.headers and ',' not in self.headers['Range'] and 'If-Range' not in self.headers:
                    headers['Range'] = self.headers['Range']
                cached = app.s3(key, 'HEAD' if head else 'GET', headers=headers)
                hit = cached is not None
                if not hit:
                    app.counts['cache_misses_total'] += 1
                    app.fill(repo, arch, sha, path)
                    cached = app.s3(key, 'HEAD' if head else 'GET', headers=headers)
                else:
                    app.counts['cache_hits_total'] += 1
                with cached:
                    if self.headers.get('If-None-Match') == cached.headers.get('ETag'):
                        self.send_response(304)
                        self.send_header('ETag', cached.headers['ETag'])
                        return self.end_headers()
                    self.send_response(cached.status)
                    for name in ('Content-Type', 'Content-Length', 'Content-Range', 'ETag', 'Last-Modified', 'Accept-Ranges'):
                        if name in cached.headers:
                            self.send_header(name, cached.headers[name])
                    self.send_header('X-Cache', 'HIT' if hit else 'MISS')
                    self.end_headers()
                    if not head:
                        shutil.copyfileobj(cached, self.wfile, 1 << 20)

        return ThreadingHTTPServer((bind, self.port), Handler)

    def run(self):
        with self.server() as server:
            server.serve_forever()


class RepologyBadge:
    # repology.homelab.cam: the repository-big badges the repology aggregate
    # writes to s3. Only /badge/repository-big/<repo>.svg maps to a key
    # (repology/badge/repository-big/<repo>.svg); nothing else of s3 is
    # reachable through it.
    def __init__(self, listen, s3_endpoint):
        self.listen = listen
        self.s3_endpoint = s3_endpoint

    def name(self):
        return 'repology_badge'

    def pkgs(self):
        yield {'pkg': 'bin/repology'}

    def run(self):
        from urllib.parse import quote
        key = quote(get_key('/s3/iam/repology/key').decode().strip(), safe='')
        secret = quote(get_key('/s3/iam/repology/secret').decode().strip(), safe='')
        scheme, host = self.s3_endpoint.split('://', 1)
        exec_into(
            'repology', 'serve', self.listen,
            PATH='/bin', HOME=os.getcwd(), TMPDIR=os.getcwd(),
            MC_HOST_minio=f'{scheme}://{key}:{secret}@{host}',
        )


class CloudflaredTunnel:
    # Outbound-only replicas of the locally-managed Cloudflare tunnel
    # publishing molot cache over TLS+CDN. All three hosts run the same
    # credentials, so the edge balances and survives host loss.
    # TSPU strangles direct TCP to the tunnel ingest range
    # (198.41.128.0/17:7844 passes ~16KB, then dies), so the edge dial
    # goes through the ssh socks exits: bin/cloudflared is patched to
    # honor TUNNEL_EDGE_SOCKS5. Over socks QUIC stays off, ssh -D has
    # no UDP; replicas pinned to an unfiltered edge relay via --edge
    # dial it directly and can run either transport.
    # Routing lives here, not in the CF dashboard.
    TUNNEL_ID = '4b335fae-9cd1-40bb-9868-08deb4a23cb7'

    def __init__(self, hostname, upstream_port, socks, nick, view_port,
                 badge_port, edge=None, protocol='http2'):
        self.hostname = hostname
        self.upstream_port = upstream_port
        self.socks = socks
        self.nick = nick
        self.view_port = view_port
        self.badge_port = badge_port
        self.edge = edge
        self.protocol = protocol

    def name(self):
        return f'cf_{self.nick}'

    def user(self):
        return 'cloudflared'

    def pkgs(self):
        yield {'pkg': 'bin/cloudflared'}

    def config(self, creds_path):
        return json.dumps({
            'tunnel': self.TUNNEL_ID,
            'credentials-file': creds_path,
            'ingress': [
                {
                    'hostname': 'view.homelab.cam',
                    'path': '/view/.*',
                    'service': f'http://127.0.0.1:{self.view_port}',
                },
                # Any other path of repology.homelab.cam falls to the 404.
                {
                    'hostname': 'repology.homelab.cam',
                    'path': r'^/badge/repository-big/[a-z0-9_]+\.svg$',
                    'service': f'http://127.0.0.1:{self.badge_port}',
                },
                {
                    'hostname': self.hostname,
                    'service': f'http://127.0.0.1:{self.upstream_port}',
                },
                {'service': 'http_status:404'},
            ],
        })

    def credentials(self):
        return get_key('/cloudflare/tunnel/creds')

    def run(self):
        creds = self.credentials()

        with multi(memfd('creds.json'), memfd('config.yml')) as (creds_path, conf_path):
            with open(creds_path, 'wb') as f:
                f.write(creds)

            with open(conf_path, 'w') as f:
                f.write(self.config(creds_path))

            args = [
                'cloudflared',
                '--config', conf_path,
                'tunnel',
                '--no-autoupdate',
                '--protocol', self.protocol,
                '--ha-connections', '8',
            ]

            if self.edge:
                args += ['--edge', self.edge]

            env = {'PATH': '/bin'}

            if self.socks:
                env['TUNNEL_EDGE_SOCKS5'] = self.socks

            exec_into(*args, 'run', **env)


class CloudflaredHost(CloudflaredTunnel):
    TUNNELS = {
        'lab1': 'b7af97cc-e1cb-46b2-9d7a-94a4aa04ebc0',
        'lab2': '265ec709-9e78-4f1e-87af-acfef28c4066',
        'lab3': '719df32f-c247-44c9-b5c3-a3b71936422b',
    }

    def __init__(self, host, mesh_port, socks, nick, edge=None, protocol='http2'):
        super().__init__(f'{host}.homelab.cam', mesh_port, socks,
                         f'{host}_{nick}', None, None, edge=edge, protocol=protocol)
        self.host = host

    def credentials(self):
        return get_key(f'/cloudflare/{self.host}/creds')

    def config(self, creds_path):
        return json.dumps({
            'tunnel': self.TUNNELS[self.host],
            'credentials-file': creds_path,
            'ingress': [
                {'hostname': self.hostname, 'path': '^/mesh$',
                 'service': f'http://127.0.0.1:{self.upstream_port}'},
                {'service': 'http_status:404'},
            ],
        })


class EtcdPrivate:
    def __init__(self, peers, port_peer, port_client, hostname, etcid, peer_addr, client_addr, user_name, cluster_state, data_dir=None):
        self.etcid = etcid
        self.peers = peers
        self.port_peer = port_peer
        self.port_client = port_client
        self.hostname = hostname
        self.peer_addr = peer_addr
        self.client_addr = client_addr
        self.user_name = user_name
        # `new` to bootstrap; flip to `existing` once all members are up.
        self.cluster_state = cluster_state
        # tmpfs override for etcd_3; only safe restart is cold-start of all 3.
        self._data_dir = data_dir

    def name(self):
        return self.user_name

    def user(self):
        return self.user_name

    def prepare(self):
        if self._data_dir is None:
            make_dirs(f'/home/{self.user_name}', owner=self.user_name)

    def pkgs(self):
        yield {
            'pkg': 'bin/etcd/server',
        }

    @property
    def data_dir(self):
        return self._data_dir or f'/home/{self.user_name}/{self.etcid}'

    def it_all(self):
        for x in self.peers:
            yield f'{x["hostname"]}=http://{x["ip"]}:{self.port_peer}'

    def prom_jobs(self):
        yield {
            'job_name': self.name(),
            'static_configs': [{'targets': [f'{self.client_addr}:{self.port_client}']}],
        }

    def run(self):
        os.makedirs(self.data_dir, exist_ok=True)

        if 'ETCDCTL_ENDPOINTS' in os.environ:
            os.environ.pop('ETCDCTL_ENDPOINTS')

        exec_into(*self.argv())

    def argv(self):
        return [
            'etcd',
            '--name', self.hostname,
            '--data-dir', self.data_dir,
            '--initial-advertise-peer-urls',
            f'http://{self.peer_addr}:{self.port_peer}',
            '--listen-peer-urls',
            f'http://{self.peer_addr}:{self.port_peer}',
            '--listen-client-urls',
            f'http://{self.client_addr}:{self.port_client}',
            '--advertise-client-urls',
            f'http://{self.client_addr}:{self.port_client}',
            '--initial-cluster-token',
            self.etcid,
            '--initial-cluster',
            ','.join(self.it_all()),
            '--initial-cluster-state',
            self.cluster_state,
            # 1h MVCC retention keeps live set under 2GiB during long builds.
            '--auto-compaction-mode', 'periodic',
            '--auto-compaction-retention', '1h',
            '--quota-backend-bytes', str(8 * 1024 * 1024 * 1024),
            # 1s: loki's kvstore rings trip default 5s as ENHANCE_YOUR_CALM.
            '--grpc-keepalive-min-time', '1s',
            # 10× defaults: USB-SATA wal_fsync ~2s, would trip elections.
            '--heartbeat-interval', '1000',
            '--election-timeout', '10000',
            # 2s lines up with worst-case fsync on this hardware.
            '--warning-apply-duration', '2s',
        ]


ETCD_ON_PART_SCRIPT = '''
set -xue

bypart() {
    for disk in /dev/sd?; do
        n=$(sgdisk -p $disk 2>/dev/null | awk -v want="$1" '$NF == want {print $1}')

        if [ -n "$n" ]; then
            echo "$disk$n"
            return 0
        fi
    done

    echo "no partition named $1" >&2
    return 1
}

dev=$(bypart {part})

[ "$(dd if=$dev bs=4 count=1 2>/dev/null)" = "XFSB" ] || mkfs.xfs -q -f $dev

mkdir -p {mnt}
mount -t xfs $dev {mnt}
mkdir -p {data}
chown {user}:{user} {data}

exec su-exec {user} {argv}
'''


class EtcdOnPart(EtcdPrivate):
    # The s3 etcd: its data on the SSD partition named S3_ETCD of every host.
    # Runs as root to mount it, then drops to its user.
    def __init__(self, *args, part, mnt, **kwargs):
        super().__init__(*args, data_dir=f'{mnt}/data', **kwargs)
        self.part = part
        self.mnt = mnt

    def user(self):
        return 'root'

    def users(self):
        return ['root', self.user_name]

    def prepare(self):
        pass

    def pkgs(self):
        yield from super().pkgs()

        yield {
            'pkg': 'bin/xfsprogs',
        }

        yield {
            'pkg': 'bin/gptfdisk',
        }

        yield {
            'pkg': 'bin/su/exec',
        }

        # The only copy of the keys off the members themselves: every hour
        # each host keeps a snapshot of its member, zstd, one file on the
        # same partition.
        yield {
            'pkg': 'bin/sched/etcd/snapshot',
            'delay': '3600',
            'etcd_name': self.user_name,
            'etcd_part': self.part,
            'etcd_port': str(self.port_client),
        }

    def run(self):
        if 'ETCDCTL_ENDPOINTS' in os.environ:
            os.environ.pop('ETCDCTL_ENDPOINTS')

        script = ETCD_ON_PART_SCRIPT
        script = script.replace('{part}', self.part).replace('{mnt}', self.mnt).replace('{data}', self.data_dir)
        script = script.replace('{user}', self.user_name).replace('{argv}', ' '.join(self.argv()))

        with memfd('run.sh') as ss:
            with open(ss, 'w') as f:
                f.write(script)

            exec_into('/bin/unshare', '-m', '/bin/sh', ss, PATH='/bin')


class EtcdEphemeral:
    # tmpfs etcd; bin/etcd/wrap tars data_dir to MinIO across restarts.
    # Genesis: wrapper no-ops until admin seeds the first backup.
    def __init__(self, peers, port_peer, port_client, hostname, etcid,
                 peer_addr, client_addr, user_name, cluster_state, data_dir,
                 backup_uri, timeout_sec, jitter_sec, s3_endpoint,
                 s3_user_key, s3_pass_key):
        self.peers = peers
        self.port_peer = port_peer
        self.port_client = port_client
        self.hostname = hostname
        self.etcid = etcid
        self.peer_addr = peer_addr
        self.client_addr = client_addr
        self.user_name = user_name
        self.cluster_state = cluster_state
        self.data_dir = data_dir
        self.backup_uri = backup_uri
        self.timeout_sec = timeout_sec
        self.jitter_sec = jitter_sec
        self.s3_endpoint = s3_endpoint
        self.s3_user_key = s3_user_key
        self.s3_pass_key = s3_pass_key

    def name(self):
        return self.user_name

    def user(self):
        return self.user_name

    def pkgs(self):
        yield {'pkg': 'bin/etcd/wrap'}

    def it_all(self):
        for x in self.peers:
            yield f'{x["hostname"]}=http://{x["ip"]}:{self.port_peer}'

    def prom_jobs(self):
        yield {
            'job_name': self.name(),
            'static_configs': [{'targets': [f'{self.client_addr}:{self.port_client}']}],
        }

    def run(self):
        os.makedirs(self.data_dir, exist_ok=True)

        if 'ETCDCTL_ENDPOINTS' in os.environ:
            os.environ.pop('ETCDCTL_ENDPOINTS')

        aws_key = get_key(self.s3_user_key).decode().strip()
        aws_secret = get_key(self.s3_pass_key).decode().strip()
        scheme, host = self.s3_endpoint.split('://', 1)
        mc_host = f'{scheme}://{aws_key}:{aws_secret}@{host}'

        etcd_argv = [
            '--name', self.hostname,
            '--data-dir', self.data_dir,
            '--initial-advertise-peer-urls',
            f'http://{self.peer_addr}:{self.port_peer}',
            '--listen-peer-urls',
            f'http://{self.peer_addr}:{self.port_peer}',
            '--listen-client-urls',
            f'http://{self.client_addr}:{self.port_client}',
            '--advertise-client-urls',
            f'http://{self.client_addr}:{self.port_client}',
            '--initial-cluster-token', self.etcid,
            '--initial-cluster', ','.join(self.it_all()),
            '--initial-cluster-state', self.cluster_state,
            '--auto-compaction-mode', 'periodic',
            '--auto-compaction-retention', '1h',
            '--quota-backend-bytes', str(8 * 1024 * 1024 * 1024),
            '--grpc-keepalive-min-time', '1s',
            '--heartbeat-interval', '1000',
            '--election-timeout', '10000',
            '--warning-apply-duration', '2s',
        ]

        wrap_argv = [
            'etcd_wrap',
            '--data-dir', self.data_dir,
            '--backup-uri', self.backup_uri,
            '--timeout', str(self.timeout_sec),
            '--jitter', str(self.jitter_sec),
            '--', 'etcd',
        ]

        # No user=: runpy is already etcd_3; su-exec would trip CAP_SETGID.
        exec_into(*wrap_argv, *etcd_argv,
                  PATH='/bin',
                  HOME=os.getcwd(),
                  TMPDIR=os.getcwd(),
                  MC_HOST_minio=mc_host)


class EtcdRam:
    def __init__(self, peers, port_peer, port_client, hostname, etcid,
                 peer_addr, client_addr, user_name, cluster_state, data_dir,
                 registry):
        self.peers = peers
        self.port_peer = port_peer
        self.port_client = port_client
        self.hostname = hostname
        self.etcid = etcid
        self.peer_addr = peer_addr
        self.client_addr = client_addr
        self.user_name = user_name
        self.cluster_state = cluster_state
        self.data_dir = data_dir
        self.registry = registry

    def name(self):
        return self.user_name

    def user(self):
        return self.user_name

    def pkgs(self):
        yield {'pkg': 'bin/etcd/ephemeral'}

    def it_all(self):
        for x in self.peers:
            yield f'{x["hostname"]}=http://{x["ip"]}:{self.port_peer}'

    def prom_jobs(self):
        yield {
            'job_name': self.name(),
            'static_configs': [{'targets': [f'{self.client_addr}:{self.port_client}']}],
        }

    def run(self):
        os.makedirs(self.data_dir, exist_ok=True)

        if 'ETCDCTL_ENDPOINTS' in os.environ:
            os.environ.pop('ETCDCTL_ENDPOINTS')

        etcd_argv = [
            '--name', self.hostname,
            '--data-dir', self.data_dir,
            '--initial-advertise-peer-urls',
            f'http://{self.peer_addr}:{self.port_peer}',
            '--listen-peer-urls',
            f'http://{self.peer_addr}:{self.port_peer}',
            '--listen-client-urls',
            f'http://{self.client_addr}:{self.port_client}',
            '--advertise-client-urls',
            f'http://{self.client_addr}:{self.port_client}',
            '--initial-cluster-token', self.etcid,
            '--initial-cluster', ','.join(self.it_all()),
            '--initial-cluster-state', self.cluster_state,
            '--auto-compaction-mode', 'periodic',
            '--auto-compaction-retention', '1h',
            '--quota-backend-bytes', str(8 * 1024 * 1024 * 1024),
            '--grpc-keepalive-min-time', '1s',
            '--heartbeat-interval', '1000',
            '--election-timeout', '10000',
            '--warning-apply-duration', '2s',
        ]

        exec_into('etcd_wrap', '--registry', self.registry, '--', 'etcd', *etcd_argv,
                  PATH='/bin', HOME=os.getcwd(), TMPDIR=os.getcwd())


class Federator:
    # Per-host aggregator: scrapes /federate from every Collector.
    def __init__(self, port, collector_port, hosts):
        self.port = port
        self.collector_port = collector_port
        self.hosts = list(hosts)

    def name(self):
        return 'federator'

    def pkgs(self):
        yield {
            'pkg': 'bin/prometheus',
        }

    def prom_port(self):
        return self.port

    def proxies(self):
        yield {'name': 'prometheus', 'port': self.port}

    def prepare(self):
        u = self.name()
        make_dirs(f'/home/{u}', owner=u)

    def config(self):
        return {
            'global': {
                'scrape_interval': '15s',
                'evaluation_interval': '15s',
            },
            'scrape_configs': [
                {
                    'job_name': 'federate',
                    'honor_labels': True,
                    # Drop source ts; else cluster-shaped metrics collide.
                    'honor_timestamps': False,
                    'metrics_path': '/federate',
                    'params': {'match[]': ['{job=~".+"}']},
                    'static_configs': [
                        {
                            'targets': [f'{h}.gofra:{self.collector_port}' for h in self.hosts],
                        },
                    ],
                },
            ],
        }

    def run(self):
        with memfd('prometheus.conf') as fn:
            with open(fn, 'w') as f:
                f.write(json.dumps(self.config(), sort_keys=True, indent=4))

            args = [
                'prometheus',
                f'--config.file={fn}',
                f'--storage.tsdb.path=/home/{self.name()}/',
                f'--web.listen-address=127.0.0.1:{self.port}',
            ]

            exec_into(*args)


# Not a secret; non-default value skips first-login change form.
GRAFANA_ADMIN_PASSWORD = 'grafana'


class Grafana:
    def __init__(self, port, collector_port, loki_port, services):
        self.port = port
        self.collector_port = collector_port
        self.loki_port = loki_port
        self.services = services

    def name(self):
        return 'grafana'

    def state_dir(self):
        # A live UID change leaves the previous data, logs and plugins
        # owned by the old account. Only the service directory is chowned.
        return f'/var/run/{self.name()}/{os.getuid()}'

    def prom_port(self):
        # /metrics on main HTTP port; default ini has [metrics], no auth.
        return self.port

    def proxies(self):
        yield {'name': 'grafana', 'port': self.port}

    def pkgs(self):
        yield {
            'pkg': 'bin/grafana',
        }

        yield {
            'pkg': 'aux/grafana',
            'prom_url': f'http://127.0.0.1:{self.collector_port}',
            'loki_url': f'http://127.0.0.1:{self.loki_port}',
            # b64+newlines: commas would collide with ix's k=v,k2=v2 syntax.
            'services_b64': base64.b64encode('\n'.join(self.services).encode()).decode(),
        }

        yield {
            'pkg': 'aux/grafana/gen',
        }

        yield {
            'pkg': 'bin/sched/grafana/reload',
            'delay': '10',
            'port': str(self.port),
            'password': GRAFANA_ADMIN_PASSWORD,
        }

    def ini(self):
        s = self.state_dir()

        return (
            '[server]\n'
            'http_addr = 127.0.0.1\n'
            f'http_port = {self.port}\n'
            '[paths]\n'
            f'data = {s}/data\n'
            f'logs = {s}/logs\n'
            f'plugins = {s}/plugins\n'
            'provisioning = /ix/realm/system/share/grafana-provisioning\n'
            '[plugins]\n'
            'forward_host_env_vars = TMPDIR\n'
            '[analytics]\n'
            'reporting_enabled = false\n'
            'check_for_updates = false\n'
            '[security]\n'
            'disable_gravatar = true\n'
            f'admin_password = {GRAFANA_ADMIN_PASSWORD}\n'
            # Disable grafana 13 k8s datasource; provisioning crash-loops.
            '[feature_toggles]\n'
            'kubernetesDatasources = false\n'
            'kubernetesDashboards = false\n'
            'kubernetesFolders = false\n'
        )

    def run(self):
        # Wipe state every boot; config is fully provisioning-managed.
        s = self.state_dir()
        os.makedirs(s, mode=0o700, exist_ok=True)
        shutil.rmtree(f'{s}/data', ignore_errors=True)
        os.makedirs(f'{s}/data/tmp', exist_ok=True)

        # Resolve a leaf to bypass grafana's plugin-loader symlink-escape check.
        sample = os.path.realpath('/ix/realm/system/share/grafana/conf/sample.ini')
        homepath = os.path.dirname(os.path.dirname(sample))

        with memfd('grafana.ini') as fn:
            with open(fn, 'w') as f:
                f.write(self.ini())

            exec_into(
                'grafana', 'server', '--config', fn, '--homepath', homepath,
                # Env var override; ini admin_password didn't stick on fresh DB.
                GF_SECURITY_ADMIN_PASSWORD=GRAFANA_ADMIN_PASSWORD,
                # The runner's shared log directory is owned by root.
                TMPDIR=f'{s}/data/tmp',
            )


class Samogon:
    # SFTP over MinIO CAS. Read-only; fetches via `gorn ignite samogon`.
    def __init__(self, port, s3_endpoint):
        self.port = port
        self.s3_endpoint = s3_endpoint

    def name(self):
        return 'samogon'

    def users(self):
        # users[0]=root so run() reads /etc/keys before su-exec drops privs.
        return ['root', 'samogon']

    def home_dir(self):
        return f'/var/run/{self.name()}/std/home'

    def pkgs(self):
        yield {
            'pkg': 'bin/samogon',
        }

        yield {
            'pkg': 'etc/lab/user/home',
            'user': 'samogon',
            'user_home': self.home_dir(),
        }

    def prepare(self):
        make_dirs(self.home_dir(), owner='samogon')

    def run(self):
        # memfd inherits across su-exec so non-root reads host key.
        with memfd('host_key') as hk:
            with open(hk, 'w') as f:
                f.write(open('/etc/keys/ssh_ed25519').read())

            # storage.go mkdtemp's in cwd; default runsrv cwd is root-owned.
            os.chdir(self.home_dir())

            args = [
                'samogon', 'serve',
                '--listen', f'0.0.0.0:{self.port}',
                '--user', 'tv',
                '--pass', 'tv',
                '--host-key', hk,
            ]

            env = {
                'PATH': '/bin',
                'HOME': self.home_dir(),
                'AWS_ACCESS_KEY_ID': get_key('/s3/iam/samogon/key').decode().strip(),
                'AWS_SECRET_ACCESS_KEY': get_key('/s3/iam/samogon/secret').decode().strip(),
                'S3_ENDPOINT': self.s3_endpoint,
                'S3_BUCKET': 'samogon',
                'SAMOGON_S3_ROOT': 'torrents',
            }

            exec_into(*args, user='samogon', **env)


class SamogonBot:
    # Telegram bot for `samogon fetch`; cluster singleton via etcd_lock.
    def __init__(self, s3_endpoint, gorn_api, tg_allow_users, etcd_endpoints):
        self.s3_endpoint = s3_endpoint
        self.gorn_api = gorn_api
        self.tg_allow_users = tg_allow_users
        self.etcd_endpoints = list(etcd_endpoints)

    def name(self):
        return 'samogon_bot'

    def user(self):
        return 'samogon_bot'

    def pkgs(self):
        yield {'pkg': 'bin/samogon'}
        yield {'pkg': 'bin/etcd/lock'}

    def run(self):
        env = {
            'PATH': '/bin',
            'HOME': os.getcwd(),
            'TMPDIR': os.getcwd(),
            'TG_BOT_TOKEN': get_key('/samogon/bot/token').decode().strip(),
            'TG_ALLOW_USERS': self.tg_allow_users,
            'GORN_API': self.gorn_api,
            'ETCDCTL_ENDPOINTS': ','.join(self.etcd_endpoints),
            'AWS_ACCESS_KEY_ID': get_key('/s3/iam/samogon/key').decode().strip(),
            'AWS_SECRET_ACCESS_KEY': get_key('/s3/iam/samogon/secret').decode().strip(),
            'S3_ENDPOINT': self.s3_endpoint,
            'S3_BUCKET': 'samogon',
            'SAMOGON_S3_ROOT': 'torrents',
            # No direct outbound to telegram; route via local SOCKS5 exit.
            'SAMOGON_SOCKS5': '127.0.0.1:8015',
        }

        # Stagger lock attempts so all 3 hosts don't dogpile etcd.
        time.sleep(random.random() * 10)

        exec_into('etcd_lock', '/lock/samogon_bot', '--', 'samogon', 'bot', **env)


class JobScheduler:
    # Cluster cron; singleton via etcd_lock /lock/job/scheduler.
    def __init__(self, gorn_api, s3_endpoint, etcd_endpoints, etcd_persist_endpoints,
                 kimi_gorn_api, kimi_s3_endpoint, kimi_molot_resolve, logovo_s3_endpoint, socks5):
        self.gorn_api = gorn_api
        self.s3_endpoint = s3_endpoint
        # Egress for jobs that fetch from the internet (repology).
        self.socks5 = socks5
        # logovo lives in our s3 with its collect and serve; the merge and
        # index jobs must fold the same queue.
        self.logovo_s3_endpoint = logovo_s3_endpoint
        # etcd_endpoints: tmpfs etcd_3; etcd_persist_endpoints: cold-safe.
        self.etcd_endpoints = list(etcd_endpoints)
        self.etcd_persist_endpoints = list(etcd_persist_endpoints)
        self.kimi_gorn_api = kimi_gorn_api
        self.kimi_s3_endpoint = kimi_s3_endpoint
        self.kimi_molot_resolve = kimi_molot_resolve

    def name(self):
        return 'job_scheduler'

    def user(self):
        return 'job_scheduler'

    def py_modules(self):
        # Cluster-wide pip deps shared by scheduler cron scripts.
        return [
            'pip/tqdm',
            'pip/PyYAML',
            'pip/requests',
            'pip/filelock',
            # repology: repos.d and rules are jinja2 templates of yaml.
            'pip/jinja2',
            'pip/markupsafe',
        ]

    def pkgs(self):
        yield {'pkg': 'bin/job/scheduler'}

    def run(self):
        scheme, host = self.s3_endpoint.split('://', 1)
        root_key = get_key('/s3/user').decode().strip()
        root_secret = get_key('/s3/password').decode().strip()

        env = {
            'PATH': '/bin',
            'HOME': os.getcwd(),
            'TMPDIR': os.getcwd(),
            'GORN_API': self.gorn_api,
            'S3_ENDPOINT': self.s3_endpoint,
            'ETCDCTL_ENDPOINTS': ','.join(self.etcd_endpoints),
            'ETCD_PERSIST_ENDPOINTS': ','.join(self.etcd_persist_endpoints),
            # Root admin creds — only minio_iam_reconcile cron forwards these.
            'ROOT_S3_USER': root_key,
            'ROOT_S3_PASSWORD': root_secret,
            'MC_HOST_minio_root': f'{scheme}://{root_key}:{root_secret}@{host}',
            'HF_TOKEN': get_key('/hf/token').decode().strip(),
            'GHCR_TOKEN': get_key('/ghcr/token').decode().strip(),
            'GITHUB_TOKEN': get_key('/github/token').decode().strip(),
            # Cluster endpoints passed to the fixer's build tools.
            'KIMI_GORN_API': self.kimi_gorn_api,
            'KIMI_S3_ENDPOINT': self.kimi_s3_endpoint,
            'KIMI_MOLOT_RESOLVE': self.kimi_molot_resolve,
            'LOGOVO_S3_ENDPOINT': self.logovo_s3_endpoint,
            'SOCKS5_PROXY': self.socks5,
        }

        # Per-bucket creds — each cron file forwards the one bucket it
        # touches as AWS_ACCESS_KEY_ID=$AWS_ACCESS_KEY_ID_<BUCKET>.
        for bucket in ('cas', 'etcd', 'gorn', 'logovo', 'mirror', 'molot', 'repology'):
            bk = get_key(f'/s3/iam/{bucket}/key').decode().strip()
            bs = get_key(f'/s3/iam/{bucket}/secret').decode().strip()
            env[f'AWS_ACCESS_KEY_ID_{bucket.upper()}'] = bk
            env[f'AWS_SECRET_ACCESS_KEY_{bucket.upper()}'] = bs
            env[f'MC_HOST_minio_{bucket}'] = f'{scheme}://{bk}:{bs}@{host}'

        # Stagger lock attempts across hosts.
        time.sleep(random.random() * 10)

        exec_into('etcd_lock', '/lock/job/scheduler', '--', 'job_scheduler', **env)


class EventHttp:
    def __init__(self, port, etcd_endpoints):
        self.port = port
        self.etcd_endpoints = list(etcd_endpoints)

    def pkgs(self):
        yield {'pkg': 'bin/event'}

    def run(self):
        exec_into(
            'event', 'http',
            PATH='/bin',
            EVENT_HTTP_PORT=str(self.port),
            ETCDCTL_ENDPOINTS=','.join(self.etcd_endpoints),
        )


class EventRunner:
    # Subscribers can call anything; carry full creds for S3, gorn, etcd.
    def __init__(self, port, etcd_endpoints, etcd_tmpfs_endpoints, gorn_api, s3_endpoint):
        self.port = port
        self.etcd_endpoints = list(etcd_endpoints)
        self.etcd_tmpfs_endpoints = list(etcd_tmpfs_endpoints)
        self.gorn_api = gorn_api
        self.s3_endpoint = s3_endpoint

    def pkgs(self):
        yield {'pkg': 'bin/event'}

    def env(self):
        scheme, host = self.s3_endpoint.split('://', 1)
        root_key = get_key('/s3/user').decode().strip()
        root_secret = get_key('/s3/password').decode().strip()

        env = {
            'PATH': '/bin',
            'HOME': os.getcwd(),
            'TMPDIR': os.getcwd(),
            'EVENT_HTTP_PORT': str(self.port),
            'ETCDCTL_ENDPOINTS': ','.join(self.etcd_endpoints),
            'ETCD_PERSIST_ENDPOINTS': ','.join(self.etcd_endpoints),
            'ETCD_TMPFS_ENDPOINTS': ','.join(self.etcd_tmpfs_endpoints),
            'GORN_API': self.gorn_api,
            'S3_ENDPOINT': self.s3_endpoint,
            'HF_TOKEN': get_key('/hf/token').decode().strip(),
            'GHCR_TOKEN': get_key('/ghcr/token').decode().strip(),
            'QUAY_TOKEN': get_key('/quay/token').decode().strip(),
            'MODELSCOPE_TOKEN': get_key('/modelscope/token').decode().strip(),
            'ROOT_S3_USER': root_key,
            'ROOT_S3_PASSWORD': root_secret,
            'MC_HOST_minio_root': f'{scheme}://{root_key}:{root_secret}@{host}',
        }

        for bucket in ('cas', 'gorn', 'mirror', 'molot'):
            bk = get_key(f'/s3/iam/{bucket}/key').decode().strip()
            bs = get_key(f'/s3/iam/{bucket}/secret').decode().strip()
            env[f'AWS_ACCESS_KEY_ID_{bucket.upper()}'] = bk
            env[f'AWS_SECRET_ACCESS_KEY_{bucket.upper()}'] = bs
            env[f'MC_HOST_minio_{bucket}'] = f'{scheme}://{bk}:{bs}@{host}'

        return env


class EventDispatch(EventRunner):
    def run(self):
        exec_into(
            'etcd_lock', '/lock/event/dispatch', '--',
            'event', 'dispatch',
            **self.env(),
        )


class EventRetry(EventRunner):
    def run(self):
        exec_into(
            'etcd_lock', '/lock/event/retry', '--',
            'event', 'retry',
            **self.env(),
        )


class Loki:
    # HA per-host. Ring on tmpfs etcd_3 — ephemeral by nature, members
    # re-register on restart (gossip per grafana/loki#14019).
    def __init__(self, port, s3_endpoint, peers, me, etcd_endpoints, grpc_listen):
        self.v = 2
        self.port = port
        self.s3_endpoint = s3_endpoint
        self.peers = list(peers)
        self.me = me
        self.etcd_endpoints = list(etcd_endpoints)
        # Ring members dial each other's gRPC on gofra; HTTP stays local.
        self.grpc_listen = grpc_listen

    def name(self):
        return 'loki'

    def users(self):
        return ['root', 'loki']

    def home_dir(self):
        return f'/var/run/{self.name()}/std/home'

    def pkgs(self):
        yield {
            'pkg': 'bin/loki',
        }

        yield {
            'pkg': 'etc/lab/user/home',
            'user': 'loki',
            'user_home': self.home_dir(),
        }

    def prepare(self):
        # Wipe state every boot; ring is authoritative in etcd. The WAL
        # stays: it holds chunks not yet flushed to S3, and wiping it cost
        # up to half an hour of logs per host on every restart.
        home = self.home_dir()

        if os.path.isdir(home):
            for entry in os.listdir(home):
                if entry != 'wal':
                    shutil.rmtree(os.path.join(home, entry), ignore_errors=True)

        make_dirs(home, owner='loki')

    def prom_port(self):
        return self.port

    def proxies(self):
        yield {'name': 'loki', 'port': self.port}

    def config(self):
        scheme, rest = self.s3_endpoint.split('://', 1)

        return {
            'auth_enabled': False,
            'server': {
                'http_listen_address': '127.0.0.1',
                'http_listen_port': self.port,
                'grpc_listen_address': self.grpc_listen,
                'grpc_listen_port': 9095,
                'log_level': 'info',
            },
            'common': {
                # Also the query-frontend's advertised address: without it the
                # frontend announces the first NIC and queriers cannot reach it.
                'instance_addr': self.grpc_listen,
                'path_prefix': self.home_dir(),
                'storage': {
                    's3': {
                        'endpoint': rest,
                        'bucketnames': 'loki',
                        'access_key_id': get_key('/s3/iam/loki/key').decode().strip(),
                        'secret_access_key': get_key('/s3/iam/loki/secret').decode().strip(),
                        's3forcepathstyle': True,
                        'insecure': scheme == 'http',
                    },
                },
                'replication_factor': min(3, max(1, len(self.peers))),
                'ring': {
                    'instance_addr': f'{self.me}.gofra',
                    'kvstore': {
                        'store': 'etcd',
                        'etcd': {
                            'endpoints': self.etcd_endpoints,
                            'dial_timeout': '5s',
                        },
                    },
                },
            },
            'schema_config': {
                'configs': [
                    {
                        'from': '2026-01-01',
                        'store': 'tsdb',
                        'object_store': 's3',
                        'schema': 'v13',
                        'index': {'prefix': 'index_', 'period': '24h'},
                    },
                ],
            },
            'limits_config': {
                'allow_structured_metadata': True,
                # The 4 MB/s default is split across the three distributors
                # and bursts of gorn task output tripped it all day (429s).
                'ingestion_rate_mb': 16,
                'ingestion_burst_size_mb': 32,
            },
            'ingester': {
                'chunk_encoding': 'zstd',
                'wal': {
                    # A planned restart hands its chunks to S3 instead of the WAL.
                    'flush_on_shutdown': True,
                },
            },
            'distributor': {
                'rate_store': {
                    # 2s absorbs network jitter; default 500ms times out.
                    'ingester_request_timeout': '2s',
                },
            },
        }

    def run(self):
        with memfd('loki.yaml') as fn:
            with open(fn, 'w') as f:
                f.write(json.dumps(self.config(), indent=2, sort_keys=True))

            exec_into(
                'loki', '-config.file', fn,
                user='loki',
                PATH='/bin',
                HOME=self.home_dir(),
            )


class Promtail:
    # Per-host log shipper to local Loki. sources set in do()'s 2nd pass.
    def __init__(self, port, loki_port, me):
        self.port = port
        self.loki_port = loki_port
        self.me = me
        self.sources = []

    def name(self):
        return 'promtail'

    def user(self):
        return 'root'

    def users(self):
        return ['root']

    def pkgs(self):
        yield {
            'pkg': 'bin/promtail',
        }

    def prom_jobs(self):
        yield {
            'job_name': self.name(),
            'static_configs': [{'targets': [f'localhost:{self.port}']}],
            # Client metrics use host for the Loki URL. Preserve it separately:
            # external_labels only fills missing labels, so otherwise all three
            # hosts export the same localhost:8032 counter into the federator.
            'metric_relabel_configs': [
                {
                    'source_labels': ['host'],
                    'regex': '(.+)',
                    'target_label': 'loki_host',
                },
                {
                    'target_label': 'host',
                    'replacement': self.me,
                },
            ],
        }

    def config(self):
        scrape_configs = []

        for s in self.sources:
            labels = {**s.get('labels', {})}
            labels['host'] = self.me
            labels['__path__'] = s['path']

            sc = {
                'job_name': s['job_name'],
                'static_configs': [{'targets': ['localhost'], 'labels': labels}],
            }

            if 'pipeline_stages' in s:
                sc['pipeline_stages'] = s['pipeline_stages']

            scrape_configs.append(sc)

        return {
            'server': {
                'http_listen_address': '127.0.0.1',
                'http_listen_port': self.port,
                'grpc_listen_address': '127.0.0.1',
                'grpc_listen_port': 9096,
            },
            'positions': {
                'filename': f'/var/run/{self.name()}/std/positions.yaml',
            },
            'clients': [
                {'url': f'http://localhost:{self.loki_port}/loki/api/v1/push'},
            ],
            'scrape_configs': scrape_configs,
        }

    def run(self):
        with memfd('promtail.yaml') as fn:
            with open(fn, 'w') as f:
                f.write(json.dumps(self.config(), indent=2, sort_keys=True))

            exec_into('promtail', '-config.file', fn, PATH='/bin')


class TailLog:
    # Loki-free fallback; per-host HTTP, last 50k lines in-process.
    IX_TINYLOGS = (
        'autologin_1',
        'autoupdate_ix',
        'chrony',
        'dbus',
        'dnsproxy',
        'irqbalance',
        'mdnsd',
        'mdnsd_dns',
        'mdnsd_exporter',
        'resolvconf',
        'sched10',
        'sched100',
        'sched1000',
        'syslogd',
    )

    def __init__(self, port, me, bind_addr):
        self.port = port
        self.me = me
        self.bind_addr = bind_addr
        self.paths = []

    def name(self):
        return 'tail_log'

    def user(self):
        return 'root'

    def pkgs(self):
        yield {'pkg': 'bin/tail/log'}

    def proxies(self):
        yield {'name': 'logs', 'port': self.port}

    def log_sources(self):
        for svc in self.IX_TINYLOGS:
            yield {
                'job_name': f'{svc}/tinylog',
                'path': f'/var/run/{svc}/std/current',
                'labels': {'service': svc, 'stream': 'tinylog'},
            }

    def run(self):
        exec_into(
            'ix_tail_log',
            self.bind_addr,
            str(self.port),
            *sorted(set(self.paths)),
        )


class OgorodServe:
    # HTTP git: refs in etcd_1 (CAS), packs in MinIO. See ogorod/CLAUDE.md.
    def __init__(self, port, s3_endpoint, etcd_endpoints, bind_addr, suffix=None):
        self.port = port
        self.s3_endpoint = s3_endpoint
        self.etcd_endpoints = list(etcd_endpoints)
        self.bind_addr = bind_addr
        self.suffix = suffix

    def name(self):
        if self.suffix:
            return f'ogorod_serve_{self.suffix}'

        return 'ogorod_serve'

    def users(self):
        # users[0]=root: prepare() chowns cache dir before su-exec drop.
        return ['root', self.name()]

    def home_dir(self):
        return f'/var/run/{self.name()}/home'

    def cache_dir(self):
        return f'{self.home_dir()}/cache'

    def pkgs(self):
        yield {'pkg': 'bin/ogorod'}
        yield {'pkg': 'bin/git/unwrap'}
        yield {'pkg': 'bin/subreaper'}

        yield {
            'pkg': 'etc/lab/user/home',
            'user': self.name(),
            'user_home': self.home_dir(),
        }

    def prepare(self):
        make_dirs(self.home_dir(), owner=self.name())
        make_dirs(self.cache_dir(), owner=self.name())

    def run(self):
        env = {
            'PATH': '/bin',
            'HOME': self.home_dir(),
            'OGOROD_ETCD_ENDPOINTS': ','.join(self.etcd_endpoints),
            'OGOROD_S3_ENDPOINT': self.s3_endpoint,
            'OGOROD_S3_ACCESS_KEY': get_key('/s3/iam/ogorod/key').decode().strip(),
            'OGOROD_S3_SECRET_KEY': get_key('/s3/iam/ogorod/secret').decode().strip(),
            'OGOROD_S3_BUCKET': 'ogorod',
        }

        # Detached Git children belong to the server, not the mirror client.
        exec_into(
            'subreaper', 'ogorod', 'serve',
            '--listen', f'{self.bind_addr}:{self.port}',
            '--cache-dir', self.cache_dir(),
            user=self.name(),
            **env,
        )


class SecretsV2:
    # Git-shipped encrypted store + etcd fallback. Static keys and
    # master tokens come from the encrypted file; everything
    # else (per-bucket S3 IAM creds reconciled by minio_iam_reconcile,
    # /tunnel/*, etc.) falls through to etcdctl get against etcd_1.
    # Passphrase from /master.key in EFI vars.
    def __init__(self, port, etcd_endpoints):
        self.port = port
        self.etcd_endpoints = list(etcd_endpoints)

    def name(self):
        return 'secrets_v2'

    def users(self):
        # users[0]=root: persdb needs CAP_SYS_ADMIN to read EFI vars.
        return ['root', self.name()]

    def pkgs(self):
        yield {'pkg': 'bin/secrets/v2'}

    def run(self):
        # Fetch passphrase as root, pass via env; server then runs unprivileged.
        pp = subprocess.check_output(['persdb', 'get', '/master.key']).decode('utf-8').strip()

        exec_into(
            'ix_serve_secrets_v2',
            str(self.port),
            '/ix/realm/system/share/secrets-v2/store',
            user=self.name(),
            SECRETS_V2_MASTER_KEY=pp,
            ETCDCTL_ENDPOINTS=','.join(self.etcd_endpoints),
        )


class CO2Mon:
    def __init__(self, port):
        self.port = port

    def name(self):
        return 'co2_mon'

    def user(self):
        return 'root'

    def pkgs(self):
        yield {
            'pkg': 'bin/co2mon',
        }

    def run(self):
        exec_into('co2mond')


class LabProxy:
    # HTTPS front on the mesh address: <name>.lab.mesh lands on any lab,
    # <name>.<host>.mesh on this one; both go to the service on loopback.
    # Every servant lists its names in proxies() as {name, port[, host]},
    # the second pass of do() collects them here, so a servant never binds
    # the mesh itself.
    def __init__(self, host, listen, port, http_port):
        self.host = host
        self.listen = listen
        self.port = port
        self.http_port = http_port
        self.routes = []

    def name(self):
        return 'lab_proxy'

    def user(self):
        return 'root'

    def pkgs(self):
        yield {'pkg': 'bin/reproxy'}
        yield {'pkg': 'bin/openssl'}

    def names(self):
        return sorted({r['name'] for r in self.routes})

    def rules(self):
        for r in sorted(self.routes, key=lambda r: r['name']):
            server = '^' + re.escape(r['name']) + r'\.(lab|' + re.escape(self.host) + r')\.mesh$'
            yield f"{server},^/(.*),http://{r.get('host', '127.0.0.1')}:{r['port']}/$1"

    def san(self):
        names = [f'*.lab.mesh', f'*.{self.host}.mesh', 'lab.mesh', f'{self.host}.mesh']

        for n in self.names():
            names += [f'{n}.lab.mesh', f'{n}.{self.host}.mesh']

        return ','.join('DNS:' + n for n in names)

    def run(self):
        # openssl on the host has no openssl.cnf; every input is explicit.
        env = dict(os.environ, OPENSSL_CONF='/dev/null', PATH='/bin')
        assets = os.path.join(os.getcwd(), 'assets')
        os.makedirs(assets, exist_ok=True)
        ca_crt_pem = get_key('/tls/lab/ca.crt')

        with open(os.path.join(assets, 'ca.crt'), 'wb') as f:
            f.write(ca_crt_pem)

        with multi(memfd('ca.key'), memfd('ca.crt'), memfd('leaf.key'), memfd('leaf.csr'), memfd('leaf.crt'), memfd('ext.cnf')) as (ca_key, ca_crt, leaf_key, leaf_csr, leaf_crt, ext):
            with open(ca_key, 'wb') as f:
                f.write(get_key('/tls/lab/ca.key'))

            with open(ca_crt, 'wb') as f:
                f.write(ca_crt_pem)

            with open(ext, 'w') as f:
                f.write(f'subjectAltName={self.san()}\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\n')

            subprocess.run([
                'openssl', 'req', '-new', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256', '-nodes',
                '-keyout', leaf_key, '-out', leaf_csr, '-subj', '/CN=*.lab.mesh',
            ], check=True, env=env, pass_fds=memfd_fds(leaf_key, leaf_csr))

            # A fresh leaf per start, ten years, key only in memory.
            subprocess.run([
                'openssl', 'x509', '-req', '-in', leaf_csr, '-CA', ca_crt, '-CAkey', ca_key,
                '-set_serial', f'0x{random.getrandbits(127):x}', '-days', '3650', '-extfile', ext, '-out', leaf_crt,
            ], check=True, env=env, pass_fds=memfd_fds(leaf_csr, ca_crt, ca_key, ext, leaf_crt))

            args = [
                'reproxy',
                '--listen', f'{self.listen}:{self.port}',
                # reproxy caps request bodies at 64K by default; logovo scan
                # posts portions of up to 4 MiB.
                '--max=16M',
                '--ssl.type=static',
                f'--ssl.cert={leaf_crt}',
                f'--ssl.key={leaf_key}',
                f'--ssl.http-port={self.http_port}',
                '--keep-host',
                '--max=0',
                '--timeout.write=10m',
                '--timeout.idle=5m',
                '--timeout.resp-header=5m',
                '--logger.stdout',
                f'--assets.location={assets}',
                '--static.enabled',
            ]

            for rule in self.rules():
                args.append(f'--static.rule={rule}')

            exec_into(*args, PATH='/bin', HOME=os.getcwd())


class ClusterMap:
    def __init__(self, conf):
        self.conf = conf

    def it_cluster(self):
        p = self.conf['ports']

        all_etc_1 = []
        all_etc_3 = []
        all_etc_4 = []

        # gofra peer table: VIP → underlay IPs. 103/24 prod overlay.
        gofra_hosts = {}
        mesh_hosts = {}

        for hn in ['lab1', 'lab2', 'lab3']:
            h = self.conf['by_host'][hn]
            n = int(hn[-1])
            underlay = [net['ip'] for net in h['net']]
            gofra_hosts[f'192.168.103.{15 + n}'] = underlay
            mesh_hosts[hn] = {
                'name': hn,
                'index': n,
                'intip': h['mesh']['ip'],
                'endpoint': [
                    {'proto': 'udp', 'addr': addr, 'port': p['mesh']}
                    for addr in underlay + [h['gofra']['ip']]
                ] + [{
                    'proto': 'wss', 'addr': f'{hn}.homelab.cam', 'port': 443,
                    'path': '/mesh', 'bind_proto': 'ws',
                    'bind_addr': '127.0.0.1', 'bind_port': p['mesh'],
                }],
            }

        # The dev machines, keyed like the labs: /mesh/dev<N>.key, pub in /mesh/registry.
        for n in (1, 2, 3):
            mesh_hosts[f'dev{n}'] = {
                'name': f'dev{n}',
                'index': 31 + n,
                'intip': f'192.168.100.{31 + n}',
                'endpoint': [],
            }

        for index, line in enumerate(MESH_HOSTS, 64):
            host, pub = line.split(' ', 1)
            mesh_hosts[host] = {
                'name': host,
                'index': index,
                'pub': pub,
                'intip': f'192.168.100.{index}',
                'endpoint': [],
            }

        for hn in ['lab1', 'lab2', 'lab3']:
            h = self.conf['by_host'][hn]

            all_etc_1.append({
                'hostname': hn,
                'ip': h['gofra']['ip'],
            })

            all_etc_3.append({
                'hostname': hn,
                'ip': h['gofra']['ip'],
            })
            all_etc_4.append({
                'hostname': hn,
                'ip': h['gofra']['ip'],
            })

            # Primary etcd: events, secrets fallback, IAM creds, ogorod refs.
            yield {
                'host': hn,
                'serv': EtcdPrivate(
                    all_etc_1,
                    p['etcd_1_peer'],
                    p['etcd_1_client'],
                    hn,
                    'etcd_1',
                    h['gofra']['ip'],
                    '127.0.0.1',
                    'etcd_1',
                    'new',
                ),
            }

            # Volatile leases, Loki ring and dedup. Roll one voter at a time.
            if hn in ('lab1', 'lab2'):
                yield {
                    'host': hn,
                    'serv': EtcdRam(
                        all_etc_3,
                        p['etcd_3_peer'],
                        p['etcd_3_client'],
                        hn,
                        'etcd_3',
                        h['gofra']['ip'],
                        '127.0.0.1',
                        'etcd_3',
                        'existing',
                        data_dir='/var/run/etcd_3/data',
                        registry=f"http://127.0.0.1:{p['etcd_1_client']}",
                    ),
                }
            else:
                yield {
                    'host': hn,
                    'serv': EtcdEphemeral(
                        all_etc_3,
                        p['etcd_3_peer'],
                        p['etcd_3_client'],
                        hn,
                        'etcd_3',
                        h['gofra']['ip'],
                        '127.0.0.1',
                        'etcd_3',
                        'existing',
                        data_dir='/var/run/etcd_3/data',
                        backup_uri=f'minio/etcd/3/{hn}.tar.zstd',
                        timeout_sec=12 * 3600,
                        jitter_sec=6 * 3600,
                        s3_endpoint=f"http://127.0.0.1:{p['s3_front']}",
                        s3_user_key='/s3/iam/etcd/key',
                        s3_pass_key='/s3/iam/etcd/secret',
                    ),
                }
            # The s3 store's own etcd: keys, repair queues, buckets. On disk.
            yield {
                'host': hn,
                'serv': EtcdOnPart(
                    all_etc_4,
                    p['etcd_2_peer'],
                    p['etcd_2_client'],
                    hn,
                    'etcd_2',
                    h['gofra']['ip'],
                    '127.0.0.1',
                    'etcd_2',
                    'new',
                    part='S3_ETCD',
                    mnt='/var/mnt/etcd_2',
                ),
            }

        for lab_index, h in enumerate(self.conf['hosts']):
            hn = h['hostname']

            for i in range(0, HEAT[hn]):
                yield {
                    'host': hn,
                    'serv': Heat(i + 1),
                }

            yield {
                'host': hn,
                'serv': DropBear2(h['mesh']['ip'], p['sshd']),
            }

            yield {
                'host': hn,
                'serv': SftpD(p['sftp_d'], 'geesefs', f"http://127.0.0.1:{p['s3_front']}"),
            }

            yield {
                'host': hn,
                'serv': Collector(p['collector'], hn, h['gofra']['ip']),
            }

            yield {
                'host': hn,
                'serv': Federator(p['federator'], p['collector'], [x['hostname'] for x in self.conf['hosts']]),
            }

            yield {
                'host': hn,
                'serv': Grafana(p['grafana'], p['federator'], p['loki'], self.conf['services']),
            }

            yield {
                'host': hn,
                'serv': Loki(
                    port=p['loki'],
                    s3_endpoint=f"http://127.0.0.1:{p['s3_front']}",
                    peers=[x['hostname'] for x in self.conf['hosts']],
                    me=hn,
                    etcd_endpoints=[f"127.0.0.1:{p['etcd_3_client']}"],
                    grpc_listen=h['gofra']['ip'],
                ),
            }

            yield {
                'host': hn,
                'serv': Promtail(
                    port=p['promtail'],
                    loki_port=p['loki'],
                    me=hn,
                ),
            }

            yield {
                'host': hn,
                'serv': TailLog(
                    port=p['tail_log'],
                    me=hn,
                    bind_addr='127.0.0.1',
                ),
            }

            ogorod_etcd = [f"127.0.0.1:{p['etcd_1_client']}"]
            ogorod_s3 = f"http://127.0.0.1:{p['s3_front']}"

            for bind, suffix in [(h['gofra']['ip'], None), ('127.0.0.1', 'local')]:
                yield {
                    'host': hn,
                    'serv': OgorodServe(
                        port=p['ogorod_serve'],
                        s3_endpoint=ogorod_s3,
                        etcd_endpoints=ogorod_etcd,
                        bind_addr=bind,
                        suffix=suffix,
                    ),
                }

            yield {
                'host': hn,
                'serv': CO2Mon(p['co2_mon']),
            }

            yield {
                'host': hn,
                'serv': Samogon(
                    p['samogon'],
                    s3_endpoint=f"http://127.0.0.1:{p['s3_front']}",
                ),
            }

            yield {
                'host': hn,
                'serv': SamogonBot(
                    s3_endpoint=f"http://127.0.0.1:{p['s3_front']}",
                    gorn_api=f"http://127.0.0.1:{p['gorn_ctl']}",
                    tg_allow_users=TG_ALLOW_USERS,
                    etcd_endpoints=[f"127.0.0.1:{p['etcd_3_client']}"],
                ),
            }

            yield {
                'host': hn,
                'serv': JobScheduler(
                    gorn_api=f"http://127.0.0.1:{p['gorn_ctl']}",
                    s3_endpoint=f"http://127.0.0.1:{p['s3_front']}",
                    etcd_endpoints=[f"127.0.0.1:{p['etcd_3_client']}"],
                    etcd_persist_endpoints=[f"127.0.0.1:{p['etcd_1_client']}"],
                    kimi_gorn_api=f"http://{h['gofra']['ip']}:{p['gorn_ctl_mesh']}",
                    kimi_s3_endpoint=f"http://{h['gofra']['ip']}:{p['s3_front']}",
                    kimi_molot_resolve=f"http://{h['gofra']['ip']}:{p['molot_store']}",
                    logovo_s3_endpoint=f"http://127.0.0.1:{p['s3_front']}",
                    socks5=f"127.0.0.1:{p['socks_proxy']}",
                ),
            }

            yield {
                'host': hn,
                'serv': EventHttp(
                    port=p['event_http'],
                    etcd_endpoints=[f"127.0.0.1:{p['etcd_1_client']}"],
                ),
            }

            for cls in (EventDispatch, EventRetry):
                yield {
                    'host': hn,
                    'serv': cls(
                        port=p['event_http'],
                        etcd_endpoints=[f"127.0.0.1:{p['etcd_1_client']}"],
                        etcd_tmpfs_endpoints=[f"127.0.0.1:{p['etcd_3_client']}"],
                        gorn_api=f"http://127.0.0.1:{p['gorn_ctl']}",
                        s3_endpoint=f"http://127.0.0.1:{p['s3_front']}",
                    ),
                }

            yield {
                'host': hn,
                'serv': SecretsV2(p['secrets'], etcd_endpoints=[f"127.0.0.1:{p['etcd_1_client']}"]),
            }

            all_s5s = []

            # Interleave labs so the exits on each lab rotate 20 minutes apart.
            lab_count = len(self.conf['hosts'])
            for i, tun in enumerate(SSH_TUNNELS):
                k = tun['key']
                slot = i * lab_count + lab_index

                yield {
                    'host': hn,
                    'serv': SshTunnel(
                        '127.0.0.1:' + str(p[k]),
                        tun['addr'],
                        tun['keyn'],
                        k,
                        tun['port'],
                        slot * SshTunnel.period // (lab_count * len(SSH_TUNNELS)),
                    ),
                }

                all_s5s.append('127.0.0.1:' + str(p[k]))

            yield {
                'host': hn,
                'serv': SocksProxy(p['socks_proxy'], all_s5s),
            }

            yield {
                'host': hn,
                'serv': IPerf(p['i_perf']),
            }

            yield {
                'host': hn,
                'serv': IPerf3(p['i_perf_3']),
            }

            yield {
                'host': hn,
                'serv': NodeExporter(p['node_exporter']),
            }

            yield {
                'host': hn,
                'serv': Gofra(hn, p['gofra'], gofra_hosts, h['gofra']['ip'] + '/24'),
            }

            yield {
                'host': hn,
                'serv': Mesh(hn, mesh_hosts, f"127.0.0.1:{p['mesh_control']}", [
                    {'from': src['ip'], 'to': dst['ip']}
                    for other in ['lab1', 'lab2', 'lab3'] if other != hn
                    for src in h['net']
                    for dst in self.conf['by_host'][other]['net']
                ]),
            }

            yield {
                'host': hn,
                'serv': MeshWeb(f"127.0.0.1:{p['mesh_control']}", f"127.0.0.1:{p['mesh_web']}"),
            }

            yield {
                'host': hn,
                'serv': LabProxy(hn, h['mesh']['ip'], p['lab_proxy'], p['lab_proxy_http']),
            }

        gorn_endpoints = []

        for hn, n in GORN_N.items():
            h = self.conf['by_host'][hn]
            gofra_ip = h['gofra']['ip']
            key_host = f'{hn}.nebula'

            for i in range(n):
                port = p[f'gorn_{i}']
                user = f'gorn_{i}'
                # Legacy key namespace; SSH itself uses gofra_ip.
                serv = GornSsh(i, gofra_ip, port, key_host, f"http://127.0.0.1:{p['molot_store']}")

                if nonce := GORN_RESTART_NONCE.get((hn, i)):
                    serv.restart_nonce = nonce

                yield {
                    'host': hn,
                    'serv': serv,
                }

                gorn_endpoints.append({
                    'host': gofra_ip,
                    'port': port,
                    'user': user,
                    # work/ is per-task scratch; gorn wrap mounts tmpfs on top.
                    'path': f'/var/run/{user}/work',
                    'log_path': f'/var/run/{user}/home/gorn-wrap.log',
                    'nebula_host': key_host,
                })

        # Election leases use tmpfs. The wrapped key lives on persistent etcd_1.
        gorn_etcd = [f"127.0.0.1:{p['etcd_3_client']}"]

        for hn in GORN_N:
            h = self.conf['by_host'][hn]

            s3 = {
                'endpoint': f"http://127.0.0.1:{p['s3_front']}",
                'region': 'minio',
                'bucket': 'gorn',
                'key_endpoint': f"127.0.0.1:{p['etcd_1_client']}",
                'use_path_style': True,
            }

            # Concrete overlay address, not a wildcard: serve campaigns
            # under it, so the election value tells control where to dial.
            gorn_inflight = f"{h['gofra']['ip']}:{p['gorn_inflight']}"

            yield {
                'host': hn,
                'serv': Gorn(gorn_endpoints, s3, gorn_etcd, gorn_inflight),
            }

            gorn_loki = f"http://127.0.0.1:{p['loki']}"

            yield {
                'host': hn,
                'serv': GornCtl(gorn_endpoints, s3, f"127.0.0.1:{p['gorn_ctl']}", gorn_etcd, gorn_inflight, gorn_loki),
            }

            yield {
                'host': hn,
                'serv': GornCtlMesh(gorn_endpoints, s3, f"{h['gofra']['ip']}:{p['gorn_ctl_mesh']}", gorn_etcd, gorn_inflight, gorn_loki),
            }

            yield {
                'host': hn,
                'serv': GornWeb(f"http://127.0.0.1:{p['gorn_ctl']}", f"127.0.0.1:{p['gorn_web']}"),
            }

            yield {
                'host': hn,
                'serv': GornProm(gorn_endpoints, s3, p['gorn_prom'], gorn_etcd, gorn_inflight),
            }

            yield {
                'host': hn,
                'serv': MolotWeb(f"127.0.0.1:{p['molot_web']}", f"http://127.0.0.1:{p['gorn_ctl']}", f"http://127.0.0.1:{p['s3_front']}", 'molot'),
            }

            yield {
                'host': hn,
                'serv': LogovoCollect(f"127.0.0.1:{p['logovo_collect']}", f"http://127.0.0.1:{p['s3_front']}", 'logovo'),
            }

            yield {
                'host': hn,
                'serv': LogovoServe(f"127.0.0.1:{p['logovo_serve']}", f"http://127.0.0.1:{p['s3_front']}", 'logovo'),
            }

            yield {
                'host': hn,
                'serv': LogovoWeb(f"127.0.0.1:{p['logovo_web']}", f"http://127.0.0.1:{p['logovo_serve']}", f"http://127.0.0.1:{p['logovo_collect']}"),
            }

            s3_etcd = f"http://127.0.0.1:{p['etcd_2_client']}"
            s3_cell_ports = [p[f's3_cell_{i}'] for i in range(3)]
            # the repair's config: the host's own cells at loopback
            s3_cell_config = S3Service('repair', [], s3_etcd, s3_cell_ports, hn, S3_BUCKETS).config()

            for i in range(3):
                yield {
                    'host': hn,
                    'serv': S3Cell(i, h['gofra']['ip'], p[f's3_cell_{i}'], p[f's3_cell_{i}_metrics'],
                                   (int(hn[-1]) - 1) * len(s3_cell_ports) + i, s3_cell_config),
                }

            for kind, listen in (
                ('front', [f"127.0.0.1:{p['s3_front']}", f"{h['gofra']['ip']}:{p['s3_front']}"]),
                ('repair', []),
                ('web', [f"127.0.0.1:{p['s3_web']}"]),
            ):
                yield {
                    'host': hn,
                    'serv': S3Service(kind, listen, s3_etcd, s3_cell_ports, hn, S3_BUCKETS, p.get(f's3_{kind}_metrics'),
                                      f"http://127.0.0.1:{p['federator']}" if kind == 'web' else None),
                }

            yield {
                'host': hn,
                'serv': S3Manager(p['s3_manager'], f"127.0.0.1:{p['s3_front']}"),
            }

            dev = 'dev' + hn[-1]

            yield {
                'host': hn,
                'serv': S3Nbd(dev, f"http://127.0.0.1:{p['s3_front']}", p['s3_nbd_metrics']),
            }

            yield {
                'host': hn,
                'serv': DevVm(dev, mesh_hosts, f"127.0.0.1:{p['s3_front']}", 32, 64),
            }

            yield {
                'host': hn,
                'serv': FedoraMirror(p['fedora_mirror'], f"http://10.1.1.2:{p['fedora_mirror']}",
                                     f"http://127.0.0.1:{p['s3_front']}", f"127.0.0.1:{p['socks_proxy']}"),
            }

            yield {
                'host': hn,
                'serv': MolotCache(f"0.0.0.0:{p['molot_cache']}", f"http://127.0.0.1:{p['s3_front']}", 'molot'),
            }

            yield {
                'host': hn,
                # Loopback for the workers, the gofra address for the fixer's
                # Codex agent: wirez puts it in its own network namespace.
                'serv': MolotStore(f"127.0.0.1:{p['molot_store']}", f"http://127.0.0.1:{p['s3_front']}", 'molot',
                                   also_listen=[f"{h['gofra']['ip']}:{p['molot_store']}"]),
            }

            # One connector per socks exit, pinned directly to its ssh
            # tunnel port: an exit death takes down only its connector.
            yield {
                'host': hn,
                'serv': Artifacts('127.0.0.1', p['artifacts'], p['artifacts_upload'],
                                  f"http://127.0.0.1:{p['s3_front']}"),
            }

            yield {
                'host': hn,
                'serv': RepologyBadge(f"127.0.0.1:{p['repology_badge']}", f"http://127.0.0.1:{p['s3_front']}"),
            }

            for tun in SSH_TUNNELS:
                k = tun['key']

                yield {
                    'host': hn,
                    'serv': CloudflaredTunnel(
                        'cache.homelab.cam',
                        p['molot_cache'],
                        '127.0.0.1:' + str(p[k]),
                        k.removeprefix('ssh_').removesuffix('_tunnel'),
                        p['artifacts'],
                        p['repology_badge'],
                    ),
                }

            # Socks-free replicas: the relay is unfiltered, so each
            # transport gets its own connector and they fail apart.
            for proto in ('http2', 'quic'):
                yield {
                    'host': hn,
                    'serv': CloudflaredTunnel(
                        'cache.homelab.cam',
                        p['molot_cache'],
                        None,
                        f'seal_{proto}',
                        p['artifacts'],
                        p['repology_badge'],
                        edge=SEAL_EDGE,
                        protocol=proto,
                    ),
                }

            for tun in SSH_TUNNELS:
                k = tun['key']
                yield {
                    'host': hn,
                    'serv': CloudflaredHost(hn, p['mesh'], '127.0.0.1:' + str(p[k]),
                                           k.removeprefix('ssh_').removesuffix('_tunnel')),
                }

            for proto in ('http2', 'quic'):
                yield {
                    'host': hn,
                    'serv': CloudflaredHost(hn, p['mesh'], None, f'seal_{proto}',
                                           edge=SEAL_EDGE, protocol=proto),
                }


def exec_into(*args, user=None, **kwargs):
    args = [str(x) for x in args]

    if user:
        args = ['su-exec', user] + args

    env = os.environ.copy()

    for k, v in kwargs.items():
        env[str(k)] = str(v)

    os.execvpe(args[0], args, env)


def gen_runner(srv):
    ctx = base64.b64encode(pickle.dumps({'srv': srv, 'hash': class_src_hash(type(srv))})).decode()
    scr = 'exec runpy ' + ctx + ' ${@}'

    return base64.b64encode(scr.encode()).decode()


_CLASS_SRC_TEXT = {}


def class_src_hash(cls):
    # ast.dump ignores whitespace/comments; cosmetic edits don't churn.
    parts = []

    for c in cls.__mro__:
        if c is object:
            continue

        parts.append(ast.dump(ast.parse(_CLASS_SRC_TEXT[c.__name__])))

    return hashlib.sha256('\n'.join(parts).encode()).hexdigest()[:16]


def it_norm(n):
    for c in n:
        if c == c.upper():
            yield '_'
            yield c.lower()
        else:
            yield c


def norm(n):
    res = ''.join(it_norm(n))

    while res and res[0] == '_':
        res = res[1:]

    return res


class Service:
    def __init__(self, srv):
        self.srv = srv

    def iter_py_modules(self):
        try:
            return self.srv.py_modules()
        except AttributeError:
            return []

    def home_dir(self):
        try:
            return self.srv.home_dir()
        except AttributeError:
            return f'/home/{self.user()}'

    def prom_ports(self):
        try:
            yield self.srv.prom_port()
        except AttributeError:
            pass

        try:
            yield from self.srv.prom_ports()
        except AttributeError:
            pass

    def prom_jobs(self):
        try:
            yield from self.srv.prom_jobs()
        except AttributeError:
            pass

        ports = list(self.prom_ports())

        if ports:
            yield {
                'job_name': self.name(),
                'static_configs': [
                    {
                        'targets': [f'localhost:{p}' for p in ports],
                    },
                ],
            }

    def iter_log_sources(self):
        # Default tinylog source + any srv.log_sources() extras.
        name = self.name()

        yield {
            'job_name': f'{name}/tinylog',
            'path': f'/var/run/{name}/std/current',
            'labels': {'service': name, 'stream': 'tinylog'},
        }

        try:
            extras = self.srv.log_sources()
        except AttributeError:
            return

        for s in extras:
            lbl = dict(s.get('labels', {}))
            lbl.setdefault('service', name)
            lbl.setdefault('stream', 'custom')

            yield {**s, 'labels': lbl}

    def iter_proxies(self):
        try:
            yield from self.srv.proxies()
        except AttributeError:
            return

    def enabled(self):
        return not self.disabled()

    def disabled(self):
        try:
            self.srv.run
        except AttributeError:
            return True

        try:
            return self.srv.disabled()
        except AttributeError:
            pass

        return False

    def name(self):
        try:
            return self.srv.name()
        except AttributeError:
            return norm(self.srv.__class__.__name__)

    def user(self):
        try:
            return self.srv.user()
        except AttributeError:
            try:
                return self.srv.users()[0]
            except AttributeError:
                pass

        return self.name()

    def it_users(self):
        yield self.user()

        try:
            yield from self.srv.users()
        except AttributeError:
            pass

    def users(self):
        return list(sorted(frozenset(self.it_users())))

    def serialize(self):
        srv_pkgs = []

        try:
            srv_pkgs = list(self.srv.pkgs())
        except AttributeError:
            pass

        yield from srv_pkgs

        for user in self.users():
            yield {
                'pkg': 'etc/lab/user',
                'user': user,
            }

        # extra_deps bakes runtime pkg uids; bumps trigger pid1 restart.
        yield {
            'pkg': 'bin/run/sh',
            'srv_dir': self.name(),
            'runsh_script': gen_runner(self.srv),
            'srv_user': self.user(),
            'extra_deps': base64.b64encode('\n'.join(to_srv(**p) for p in srv_pkgs).encode()).decode(),
        }


def gen_host(n):
    ip = 64 + (n - 1) * 4

    def gen_net(j):
        return {
            'ip': f'10.0.0.{ip + j}',
            'gw': '10.0.0.1',
            'nm': 24,
            'if': f'eth{j}',
        }

    return {
        'disabled': ['dhcpcd'],
        'hostname': f'lab{n}',
        'mesh': {
            'hostname': f'lab{n}.mesh',
            'ip': f'192.168.100.{15 + n}',
        },
        'net': [gen_net(j) for j in (0, 1, 2, 3)],
    }


def to_srv(pkg='', **args):
    if args:
        return pkg + '(' + ','.join(f'{x}={y}' for x, y in args.items()) + ')'

    return pkg


def it_pkgs(srvs, code):
    for s in srvs:
        yield from s.serialize()

    yield {
        'pkg': 'bin/mk/file',
        'file_path': 'bin/runpy',
        'file_data': base64.b64encode(code.encode()).decode(),
    }


def it_srvs(srvs, code, flags):
    for x in it_pkgs(srvs, code):
        args = {}

        args.update(flags)
        args.update(x)

        yield to_srv(**args)


def do(code):
    for node in ast.parse(code).body:
        if isinstance(node, ast.ClassDef):
            _CLASS_SRC_TEXT[node.name] = ast.get_source_segment(code, node)

    # Anchor classes to synthetic 'cg' so pickle whichmodule() resolves.
    cg_mod = sys.modules.setdefault('cg', types.ModuleType('cg'))

    for name, obj in list(globals().items()):
        if isinstance(obj, type) and obj.__module__ == 'builtins':
            obj.__module__ = 'cg'
            setattr(cg_mod, name, obj)

    hosts = [gen_host(h) for h in (1, 2, 3)]

    for x in hosts:
        x['ip'] = x['net'][0]['ip']
        n = int(x['hostname'][-1])
        x['gofra'] = {
            'hostname': f'{x["hostname"]}.gofra',
            'ip': f'192.168.103.{15 + n}',
        }

    ports = {
        'sshd': 22,
        'torrent_webui': 8000,
        'ftpd': 8001,
        'sftp_d': 8002,
        'mirror_http': 8003,
        'mirror_rsyncd': 8004,
        'i_perf': 8006,
        'i_perf_3': 8049,
        'node_exporter': 8007,
        'collector': 8008,
        'ssh_3': 8011,
        'socks_proxy': 8015,
        'ssh_cz_tunnel': 8017,
        'ssh_jopa_tunnel': 8018,
        'co2_mon': 8019,
        'etcd_1_client': 8020,
        'etcd_1_peer': 8021,
        'etcd_3_client': 8042,
        'etcd_3_peer': 8043,
        'etcd_2_client': 8044,
        'etcd_2_peer': 8045,
        'secrets': 8022,
        'grafana': 8029,
        'federator': 8030,
        'samogon': 8031,
        'loki': 8032,
        'promtail': 8033,
        'tail_log': 8040,
        'ogorod_serve': 8035,
        'gofra': 8050,
        'mesh': 8057,
        'mesh_control': 8058,
        'mesh_web': 8059,
        'ssh_oracle_tunnel': 8060,
        'molot_store': 8064,
        'event_http': 8053,
        'artifacts_upload': 8055,
        'artifacts': 8056,
        'logovo_collect': 8070,
        'logovo_serve': 8071,
        'logovo_web': 8072,
        'repology_badge': 8073,
        's3_cell_0': 8090,
        's3_cell_1': 8091,
        's3_cell_2': 8092,
        's3_front': 8093,
        's3_web': 8094,
        's3_manager': 8095,
        's3_cell_0_metrics': 8096,
        's3_cell_1_metrics': 8097,
        's3_cell_2_metrics': 8098,
        's3_front_metrics': 8099,
        's3_repair_metrics': 8100,
        's3_nbd_metrics': 8101,
        'fedora_mirror': 8102,
        'lab_proxy': 443,
        'lab_proxy_http': 80,
    }

    users = {
        'collector': 1001,
        'node_exporter': 1003,
        'torrent': 1004,
        'sftp_d': 1005,
        'git_lab': 1007,
        'h_z': 1009,
        'i_perf': 1011,
        'i_perf_3': 1029,
        'mirror': 1016,
        'pf': 1019,
        'event_http': 1020,
        'event_dispatch': 1022,
        'event_retry': 1025,
        'artifacts': 2009,
        'socks_proxy': 1021,
        'ssh_cz_tunnel': 1023,
        'ssh_jopa_tunnel': 1024,
        'etcd_1': 2010,
        'etcd_3': 2011,
        'etcd_2': 2025,
        'repology_badge': 2026,
        'pg': 2027,
        'mesh_web': 2012,
        'ssh_oracle_tunnel': 2013,
        'molot_store': 2017,
        'logovo_collect': 2018,
        'logovo_serve': 2019,
        'logovo_web': 2020,
        's3_front': 2021,
        's3_repair': 2022,
        's3_web': 2023,
        's3_manager': 2024,
        'dev_vm': 2028,
        's3_nbd': 2029,
        'fedora_mirror': 2030,
        'samogon_bot': 2004,
        'job_scheduler': 2005,
        'secrets_v2': 2031,
        'grafana': 2032,
        'federator': 2000,
        'samogon': 2001,
        'loki': 2002,
        'ogorod_serve': 2006,
        'ogorod_serve_local': 2008,
    }

    for i in range(0, 64):
        users['heat_' + str(i + 1)] = 1030 + i

    users['gorn'] = 1099
    users['gorn_ctl'] = 1098
    users['gorn_web'] = 1097
    users['gorn_ctl_mesh'] = 1096
    users['gorn_prom'] = 1095
    users['molot_web'] = 1026
    users['molot_cache'] = 1027
    users['cloudflared'] = 1028
    users['gofra'] = 1094
    ports['gorn_ctl'] = 8025
    ports['gorn_web'] = 8026
    ports['gorn_ctl_mesh'] = 8027
    ports['gorn_prom'] = 8028
    ports['gorn_inflight'] = 8024
    ports['molot_web'] = 8052
    ports['molot_cache'] = 8054

    gorn_max = max(GORN_N.values(), default=0)

    for i in range(gorn_max):
        ports[f'gorn_{i}'] = 9000 + i
        users[f'gorn_{i}'] = 1100 + i

    uid_owner = {}
    for name, uid in users.items():
        if uid in uid_owner:
            raise ValueError(f'UID {uid} assigned to both {uid_owner[uid]} and {name}')
        uid_owner[uid] = name

    by_name = dict()

    for h in hosts:
        by_name[h['hostname']] = h

    # Shared list ref; Grafana's ctor stores it, populated below after walk.
    cluster_services = []

    cconf = {
        'hosts': hosts,
        'ports': ports,
        'users': users,
        'by_host': by_name,
        'services': cluster_services,
    }

    by_host = collections.defaultdict(list)
    by_addr = dict()

    py_modules = []
    hndl_by_host = []

    for rec in ClusterMap(cconf).it_cluster():
        hndl = Service(rec['serv'])

        py_modules.extend(hndl.iter_py_modules())

        host = rec['host']
        addr = host + ':' + hndl.name()

        by_host[host].append(hndl)
        by_addr[addr] = hndl
        hndl_by_host.append((host, hndl))

    # Populate Grafana's shared services list.
    cluster_services.extend(sorted({
        h.name() for host, h in hndl_by_host
        if h.enabled() and h.name() not in DISABLE.get(host, [])
    }))

    # Second pass: routing/registration needs by_addr fully populated.
    for host, hndl in hndl_by_host:
        if hndl.enabled() and hndl.name() not in DISABLE.get(host, []):
            for job in hndl.prom_jobs():
                by_addr[f'{host}:collector'].srv.jobs.append(job)

        promtail_key = f'{host}:promtail'

        if promtail_key in by_addr:
            for src in hndl.iter_log_sources():
                by_addr[promtail_key].srv.sources.append(src)

        tail_log_key = f'{host}:tail_log'

        if tail_log_key in by_addr:
            for src in hndl.iter_log_sources():
                by_addr[tail_log_key].srv.paths.append(src['path'])

        proxy_key = f'{host}:lab_proxy'

        if proxy_key in by_addr:
            for route in hndl.iter_proxies():
                by_addr[proxy_key].srv.routes.append(route)

    py_modules = list(sorted(frozenset(py_modules)))

    for h in hosts:
        srvs = by_host[h['hostname']]

        h['extra'] = '\n'.join(it_srvs(srvs, code, {'py_extra_modules': ':'.join(py_modules)}))

        for s in srvs:
            if s.disabled():
                h['disabled'].append(s.name())

    for h, ss in DISABLE.items():
        cconf['by_host'][h]['disabled'].extend(ss)

    return cconf


class _Unpickler(pickle.Unpickler):
    # Back-compat for old pickles with module='builtins' (pre-cg-anchoring).
    def find_class(self, module, name):
        try:
            return super().find_class(module, name)
        except AttributeError:
            return globals()[name]


if __name__ == '__main__':
    sys.modules.setdefault('cg', sys.modules[__name__])
    ctx = _Unpickler(io.BytesIO(base64.b64decode(sys.argv[1]))).load()['srv']
    getattr(ctx, sys.argv[2], lambda: None)(*sys.argv[3:])
