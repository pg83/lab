#!/usr/bin/env python3

"""
One autonomous IX CI repair cycle.

The cluster scheduler starts this command asynchronously through gorn and
holds /lock/updater/fixer/work around the complete process.  The worker:

  1. clones pg83/ix at main from the local Ogorod mirror;
  2. runs ``./ix build --seed=1 set/ci/tier/0 set/ci/tier/1`` through Molot, deliberately
     without a keep-going flag, and stops its process group at the first
     direct ``node failed:`` marker;
  3. exits when the build is green;
  4. on a real target failure, invokes one batcher/Kimi agent and
     gives it the checkout plus the complete log.

Infrastructure failures do not spend an agent run.  The next cron cycle will
retry them. Batcher runs directly and receives the task on stdin. Authentication
is loaded from encrypted persistent etcd using the host-only wrapping key and
materialized as auth.json inside this worker's private temporary directory.
The supervisor relays batcher's JSONL journal and saves auth.json to etcd
on each successful refresh. It also checks the file at exit in case the
journal was interrupted after a rotation.
Repository credentials are not present while the agent runs: the supervisor
fetches /github/token only after Kimi exits, validates the agent's local
commit, rebases it onto a concurrently advanced main when necessary,
regenerates repository metadata, forces batcher-bot authorship, and publishes it
atomically.
"""

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import signal
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path


IX_GIT_READ_URL = 'http://127.0.0.1:8035/mirror_ix.git'
IX_GIT_PUSH_URL = 'https://github.com/pg83/ix.git'
IX_BRANCH = 'main'
FIXER_AUTHOR_NAME = 'Batcher'
FIXER_AUTHOR_EMAIL = '351180121+batcher-bot[bot]@users.noreply.github.com'
IX_TARGETS = ('set/ci/tier/0', 'set/ci/tier/1')
REGENERATED_PATHS = (
    'pkgs/die/scripts/dump.json',
    'pkgs/die/scripts/urls.txt',
)
FIXER_GENERATION = '10'
KIMI_MODEL = 'k3.1-pro'
KIMI_REASONING_EFFORT = 'max'
GIT_TOKEN_URL = 'http://127.0.0.1:8022/github/token'
# Reuse the deployed wrapping key with a separate Kimi HKDF domain and etcd key.
KIMI_AUTH_KEY_URL = 'http://127.0.0.1:8022/codex/auth/key'
KIMI_AUTH_MAX_BYTES = 1024 * 1024
KIMI_AUTH_ETCD_KEY = '/updater/fixer/kimi-auth'
KIMI_AUTH_ENVELOPE_VERSION = 1
KIMI_AUTH_ENVELOPE_ALGORITHM = 'aes-256-cbc+hmac-sha256'
KIMI_AUTH_HKDF_INFO = b'ix-updater-fixer/kimi-auth/v1'
KIMI_AUTH_AES = '-aes-256-cbc'
GIT_PUSH_ATTEMPTS = 10
GIT_PUSH_RETRY_DELAY_S = 15

ANSI_RE = re.compile(rb'\x1b\[[0-9;?]*[ -/]*[@-~]')
DIRECT_FAIL_MARKER = b'node failed: '
BUILD_STOP_TIMEOUT_S = 10
TARGET_FAIL_MARKERS = (
    b'ERROR ',
    b'node failed: ',
    b'---- stdout of failed node ',
    b'---- stderr of failed node ',
    b'failed via gorn ignite',
)


class InfrastructureFailure(Exception):
    """The build did not reach a package failure; retry without Kimi."""


def log(*args):
    print('+', *args, file=sys.stderr, flush=True)


def require_env(env):
    required = (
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
    missing = [name for name in required if not env.get(name)]

    if missing:
        raise InfrastructureFailure('missing required environment: ' + ', '.join(missing))

    if env['IX_FIXER_GENERATION'] != FIXER_GENERATION:
        raise InfrastructureFailure('obsolete fixer generation')


def clone_ix(dst, env):
    read_url = env.get('IX_FIXER_GIT_READ_URL', IX_GIT_READ_URL)
    push_url = env.get('IX_FIXER_GIT_PUSH_URL', IX_GIT_PUSH_URL)
    branch = env.get('IX_FIXER_BRANCH', IX_BRANCH)
    log(f'clone {read_url} branch={branch}; push={push_url}')

    subprocess.run(
        ('git', 'clone', '--single-branch', '--branch', branch, read_url, str(dst)),
        env=git_read_env(env),
        check=True,
    )
    subprocess.run(
        ('git', 'remote', 'set-url', '--push', 'origin', push_url),
        cwd=dst,
        check=True,
    )
    subprocess.run(('git', 'config', 'user.name', FIXER_AUTHOR_NAME), cwd=dst, check=True)
    subprocess.run(
        (
            'git', 'config', 'user.email',
            FIXER_AUTHOR_EMAIL,
        ),
        cwd=dst,
        check=True,
    )

    # The agent must be able to inspect the complete log without ever
    # adding the scratch file to a commit.
    exclude = dst / '.git' / 'info' / 'exclude'

    with exclude.open('a') as out:
        out.write('\n/.fixer-build.log\n')

    return branch


def git_read_env(base_env):
    """Return an environment which cannot authenticate writes to GitHub."""
    env = dict(base_env)

    for name in (
        'GIT_USER',
        'GIT_PASS',
        'GIT_ASKPASS',
        'SSH_ASKPASS',
        'SSH_AUTH_SOCK',
        'GH_TOKEN',
        'GITHUB_TOKEN',
    ):
        env.pop(name, None)

    env['GIT_TERMINAL_PROMPT'] = '0'
    return env


def git_push_env(base_env, token):
    env = dict(base_env)
    env['GIT_PASS'] = token
    env['GIT_ASKPASS'] = 'passenv'
    env['GIT_TERMINAL_PROMPT'] = '0'
    return env


def load_repo_token(env):
    url = env.get('IX_FIXER_GIT_TOKEN_URL', GIT_TOKEN_URL)
    log(f'load repository token from {url}')

    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            token = resp.read().decode().strip()
    except Exception as exc:
        raise InfrastructureFailure('cannot load repository token') from exc

    if not token:
        raise InfrastructureFailure('repository token is empty')

    return token


def fetch_secret(url, description, limit=KIMI_AUTH_MAX_BYTES):
    log(f'load {description} from {url}')

    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            value = resp.read(limit + 1)
    except Exception as exc:
        raise InfrastructureFailure(f'cannot load {description}') from exc

    if not value:
        raise InfrastructureFailure(f'{description} is empty')

    if len(value) > limit:
        raise InfrastructureFailure(f'{description} is too large')

    return value


def validate_kimi_auth(auth):
    if len(auth) > KIMI_AUTH_MAX_BYTES:
        raise InfrastructureFailure('KIMI auth is too large')

    try:
        parsed = json.loads(auth)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise InfrastructureFailure('invalid KIMI auth') from exc

    if not isinstance(parsed, dict):
        raise InfrastructureFailure('KIMI auth is not a JSON object')

    credential = parsed.get('kimi-coding')

    if not isinstance(credential, dict) or credential.get('type') != 'oauth':
        raise InfrastructureFailure('KIMI auth must contain kimi-coding OAuth credentials')

    for name in ('access', 'refresh'):
        if not isinstance(credential.get(name), str) or not credential[name]:
            raise InfrastructureFailure(f'KIMI auth is missing {name}')

    if not isinstance(credential.get('expires'), (int, float)):
        raise InfrastructureFailure('KIMI auth is missing token expiry')

    if set(parsed) != {'kimi-coding'}:
        raise InfrastructureFailure('KIMI auth must not contain other providers')

    return auth


def load_kimi_wrapping_key(env):
    url = env.get('IX_FIXER_KIMI_AUTH_KEY_URL', KIMI_AUTH_KEY_URL)
    raw = fetch_secret(url, 'KIMI auth wrapping key', limit=256).strip()

    try:
        key = bytes.fromhex(raw.decode())
    except (UnicodeDecodeError, ValueError) as exc:
        raise InfrastructureFailure(
            'KIMI auth wrapping key must be 64 hexadecimal characters'
        ) from exc

    if len(key) != 32:
        raise InfrastructureFailure(
            'KIMI auth wrapping key must be 64 hexadecimal characters'
        )

    return key


def hkdf_sha256(secret, salt, info, length):
    """RFC 5869 HKDF-SHA256 extract+expand."""
    prk = hmac.new(salt, secret, hashlib.sha256).digest()
    out = b''
    block = b''
    counter = 1

    while len(out) < length:
        block = hmac.new(
            prk,
            block + info + bytes((counter,)),
            hashlib.sha256,
        ).digest()
        out += block
        counter += 1

    return out[:length]


def kimi_auth_keys(wrapping_key, salt):
    material = hkdf_sha256(
        wrapping_key,
        salt,
        KIMI_AUTH_HKDF_INFO,
        64,
    )
    return material[:32], material[32:]


def kimi_auth_mac_input(seed_hash, salt, iv, ciphertext):
    return (
        b'ix-updater-fixer-kimi-auth-v1\0'
        + seed_hash.encode()
        + salt
        + iv
        + ciphertext
    )


def encrypt_kimi_auth(auth, wrapping_key, seed_hash):
    validate_kimi_auth(auth)
    salt = os.urandom(32)
    iv = os.urandom(16)
    encryption_key, mac_key = kimi_auth_keys(wrapping_key, salt)
    ciphertext = subprocess.check_output(
        (
            'openssl', 'enc', KIMI_AUTH_AES,
            '-K', encryption_key.hex(),
            '-iv', iv.hex(),
        ),
        input=auth,
    )
    tag = hmac.new(
        mac_key,
        kimi_auth_mac_input(seed_hash, salt, iv, ciphertext),
        hashlib.sha256,
    ).digest()
    envelope = {
        'alg': KIMI_AUTH_ENVELOPE_ALGORITHM,
        'ct': base64.b64encode(ciphertext).decode(),
        'iv': base64.b64encode(iv).decode(),
        'key': hashlib.sha256(wrapping_key).hexdigest(),
        'salt': base64.b64encode(salt).decode(),
        'seed': seed_hash,
        'tag': base64.b64encode(tag).decode(),
        'v': KIMI_AUTH_ENVELOPE_VERSION,
    }
    return (json.dumps(envelope, separators=(',', ':'), sort_keys=True) + '\n').encode()


def decrypt_kimi_auth(raw, wrapping_key):
    try:
        envelope = json.loads(raw)

        if envelope['v'] != KIMI_AUTH_ENVELOPE_VERSION:
            raise ValueError('unsupported version')

        if envelope['alg'] != KIMI_AUTH_ENVELOPE_ALGORITHM:
            raise ValueError('unsupported algorithm')

        seed_hash = envelope['seed']

        if not re.fullmatch(r'[0-9a-f]{64}', seed_hash):
            raise ValueError('invalid seed fingerprint')

        if envelope['key'] != hashlib.sha256(wrapping_key).hexdigest():
            return None, None

        salt = base64.b64decode(envelope['salt'], validate=True)
        iv = base64.b64decode(envelope['iv'], validate=True)
        ciphertext = base64.b64decode(envelope['ct'], validate=True)
        tag = base64.b64decode(envelope['tag'], validate=True)
    except (KeyError, TypeError, binascii.Error, json.JSONDecodeError, ValueError) as exc:
        raise InfrastructureFailure('invalid encrypted KIMI auth in etcd') from exc

    if len(salt) != 32 or len(iv) != 16 or len(tag) != hashlib.sha256().digest_size:
        raise InfrastructureFailure('invalid encrypted KIMI auth sizes in etcd')

    encryption_key, mac_key = kimi_auth_keys(wrapping_key, salt)
    expected = hmac.new(
        mac_key,
        kimi_auth_mac_input(seed_hash, salt, iv, ciphertext),
        hashlib.sha256,
    ).digest()

    if not hmac.compare_digest(tag, expected):
        raise InfrastructureFailure('encrypted KIMI auth authentication failed')

    try:
        auth = subprocess.check_output(
            (
                'openssl', 'enc', KIMI_AUTH_AES,
                '-K', encryption_key.hex(),
                '-iv', iv.hex(),
                '-d',
            ),
            input=ciphertext,
            stderr=subprocess.PIPE,
        )
    except subprocess.CalledProcessError as exc:
        raise InfrastructureFailure('cannot decrypt KIMI auth from etcd') from exc

    return validate_kimi_auth(auth), seed_hash


def read_kimi_auth_etcd(env):
    etcd_env = dict(env)
    etcd_env['ETCDCTL_ENDPOINTS'] = env['ETCD_PERSIST_ENDPOINTS']
    result = subprocess.run(
        ('etcdctl', 'get', '--print-value-only', KIMI_AUTH_ETCD_KEY),
        env=etcd_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )

    if result.returncode != 0:
        sys.stderr.buffer.write(result.stderr)
        raise InfrastructureFailure('cannot load encrypted KIMI auth from etcd')

    return result.stdout


def load_kimi_auth(env):
    wrapping_key = load_kimi_wrapping_key(env)
    encrypted = read_kimi_auth_etcd(env)

    if not encrypted:
        raise InfrastructureFailure('KIMI auth is not provisioned in persistent etcd')

    auth, seed_hash = decrypt_kimi_auth(encrypted, wrapping_key)

    if auth is None:
        raise InfrastructureFailure('KIMI wrapping key changed; re-provision auth in etcd')

    return auth, wrapping_key, seed_hash


def save_kimi_auth(auth, wrapping_key, seed_hash, env):
    encrypted = encrypt_kimi_auth(auth, wrapping_key, seed_hash)
    etcd_env = dict(env)
    etcd_env['ETCDCTL_ENDPOINTS'] = env['ETCD_PERSIST_ENDPOINTS']
    result = subprocess.run(
        ('etcdctl', 'put', KIMI_AUTH_ETCD_KEY),
        env=etcd_env,
        input=encrypted,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )

    if result.returncode != 0:
        sys.stderr.buffer.write(result.stderr)
        raise InfrastructureFailure('cannot save encrypted KIMI auth to etcd')

    log(f'saved refreshed KIMI auth to etcd {KIMI_AUTH_ETCD_KEY}')


def molot_env(base_env):
    env = dict(base_env)
    # OAuth tokens never cross the task environment.
    env.pop('CODEX_AUTH_B64', None)
    env.pop('KIMI_AUTH_B64', None)  # Do not leak payloads from obsolete tasks.
    env['IX_EXEC_KIND'] = 'molot'
    env['S3_BUCKET'] = 'molot'
    return env


def materialize_kimi_home(work, auth):
    auth = validate_kimi_auth(auth)
    home = work / 'kimi-home'
    home.mkdir(mode=0o700)
    (home / 'tmp').mkdir(mode=0o700)
    auth_path = home / 'auth.json'
    auth_path.write_bytes(auth)
    auth_path.chmod(0o600)

    return home


def kimi_agent_env(base_env, kimi_home):
    env = molot_env(base_env)
    # The supervisor needs persistent etcd for auth state.  The repair agent
    # only needs Molot/Gorn and must not receive the durable etcd endpoint.
    env.pop('ETCD_PERSIST_ENDPOINTS', None)
    # Keep the cluster endpoints used by distributed builds.
    env['GORN_API'] = base_env['IX_FIXER_KIMI_GORN_API']
    env['S3_ENDPOINT'] = base_env['IX_FIXER_KIMI_S3_ENDPOINT']
    # The client resolves against the store's gofra listener. The workers
    # keep MOLOT_STORE_ENDPOINT, their own loopback, which the client
    # forwards into every task: it must not be overridden here.
    env['MOLOT_RESOLVE'] = base_env['IX_FIXER_KIMI_MOLOT_RESOLVE']
    env['HOME'] = str(kimi_home)
    env['TMPDIR'] = str(kimi_home / 'tmp')
    return git_read_env(env)


def stream_file(path, out):
    with path.open('rb') as src:
        shutil.copyfileobj(src, out, length=1024 * 1024)


def has_target_failure(path):
    with path.open('rb') as src:
        for line in src:
            clean = ANSI_RE.sub(b'', line)

            if any(marker in clean for marker in TARGET_FAIL_MARKERS):
                return True

    return False


def failure_summary(path, limit=12):
    lines = []

    with path.open('rb') as src:
        for line in src:
            clean = ANSI_RE.sub(b'', line).strip()

            if any(marker in clean for marker in TARGET_FAIL_MARKERS):
                lines.append(clean.decode(errors='replace'))

                if len(lines) == limit:
                    break

    return '\n'.join(lines)


def stop_process_group(proc):
    """Stop an isolated build or repair process group and return its status."""
    if proc.poll() is not None:
        return proc.returncode

    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass

    try:
        return proc.wait(timeout=BUILD_STOP_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        log(f'process group {proc.pid} ignored SIGTERM; sending SIGKILL')

        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

        return proc.wait()


def run_build(repo, env):
    build_log = repo / '.fixer-build.log'
    # Flags before the first package apply to the realm, hence every target.
    cmd = ('./ix', 'build', '--seed=1', *IX_TARGETS)
    log('run', *cmd, '(molot, no -k)')

    proc = subprocess.Popen(
        cmd,
        cwd=repo,
        env=molot_env(env),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )

    returncode = None

    try:
        with build_log.open('wb') as out:
            for line in proc.stdout:
                out.write(line)
                out.flush()

                clean = ANSI_RE.sub(b'', line)

                if DIRECT_FAIL_MARKER in clean:
                    log(f'stop build process group {proc.pid} after first direct failure')
                    returncode = stop_process_group(proc)
                    break

        if returncode is None:
            returncode = proc.wait()
    except BaseException:
        stop_process_group(proc)
        raise
    finally:
        proc.stdout.close()

    stream_file(build_log, sys.stderr.buffer)
    sys.stderr.flush()
    return returncode, build_log


def path_tools(env, cwd):
    names = set()

    for directory in os.get_exec_path(env):
        path = Path(directory or '.')

        if not path.is_absolute():
            path = cwd / path

        try:
            with os.scandir(path) as entries:
                for entry in entries:
                    if entry.is_file() and os.access(entry.path, os.X_OK):
                        names.add(entry.name)
        except OSError:
            continue

    return ' '.join(sorted(names))


def kimi_prompt(target, summary, *, env=None, cwd=None):
    tools = path_tools(env, Path(cwd) if cwd is not None else Path.cwd())
    return f"""Repair the failed IX package build.

Environment: IX, with static linking by default. Standard shell utilities are
BusyBox applets, with BusyBox options. Available commands in PATH: {tools}
Use $TMPDIR for temporary files; /tmp is unavailable.
Molot builds on remote workers, so paths in build logs may not exist locally.

Reproduce it with:

    ./ix build --seed=1 {target}

The build log is in `.fixer-build.log`.  Initial failure markers are:

{summary or '(inspect .fixer-build.log)'}

Inspect the log, recipes, and dependencies.  Find the first direct failure and
its root cause; ignore nodes reported only as `BROKEN BY DEP`.  Fix the affected
package or dependency.

Build the affected package directly with `./ix build <package> --seed=1` as
often as needed.  Continue through related errors until that build exits zero.

If an updated dependency caused the failure, prefer fixing that dependency so
all of its consumers benefit.  If the dependency is correct and only one
consumer is incompatible, fix the consumer.  Revert the dependency update only
as a last resort; in that case add the `noauto` marker so the updater does not
immediately apply the same broken update again.

If the original failure is genuinely transient infrastructure trouble and no
repository repair is needed, leave the tree clean and stop.  Otherwise create
one local commit with a concise factual message and leave the working tree
clean.
"""


def kimi_command(repo, auth_path):
    return (
        'timeout', '7200', 'batcher',
        '-auth', str(auth_path),
        '-model', KIMI_MODEL,
        '-effort', KIMI_REASONING_EFFORT,
        '-C', str(repo),
    )


def is_auth_refresh(line):
    # Avoid decoding large chat requests containing the entire conversation.
    if b'"auth"' not in line:
        return False
    try:
        event = json.loads(line)
    except (ValueError, RecursionError):
        return False

    return (
        isinstance(event, dict)
        and event.get('kind') == 'auth'
        and event.get('direction') == 'response'
        and event.get('status') == 200
    )


def run_kimi(repo, build_log, env):
    target = ' '.join(IX_TARGETS)
    revision = subprocess.check_output(
        ('git', 'rev-parse', 'HEAD'), cwd=repo, text=True,
    ).strip()
    auth, wrapping_key, seed_hash = load_kimi_auth(env)
    kimi_home = materialize_kimi_home(repo.parent, auth)
    agent_env = kimi_agent_env(env, kimi_home)
    prompt = kimi_prompt(
        target, failure_summary(build_log), env=agent_env, cwd=repo,
    )
    auth_path = kimi_home / 'auth.json'
    cmd = kimi_command(repo, auth_path)
    log(f'run batcher model={KIMI_MODEL} target={target}')
    saved_auth = auth

    def persist_auth():
        nonlocal saved_auth
        current = auth_path.read_bytes()
        if current != saved_auth:
            save_kimi_auth(current, wrapping_key, seed_hash, env)
            saved_auth = current

    with subprocess.Popen(
        cmd, cwd=repo, env=agent_env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        start_new_session=True,
    ) as proc:
        try:
            # Batcher reads the complete prompt before starting its journal.
            with proc.stdin:
                proc.stdin.write(prompt.encode())

            for line in proc.stdout:
                try:
                    # The auth event follows the atomic rename of auth.json.
                    if is_auth_refresh(line):
                        persist_auth()
                finally:
                    sys.stdout.buffer.write(line)
                    sys.stdout.buffer.flush()

            returncode = proc.wait()
        except BaseException:
            stop_process_group(proc)
            raise
        finally:
            persist_auth()

    if returncode:
        raise subprocess.CalledProcessError(returncode, cmd)

    return revision


def git_output(repo, *args):
    return subprocess.check_output(
        ('git', *args),
        cwd=repo,
        text=True,
    ).strip()


def regenerate_repository_metadata(repo, env):
    log(f'regenerate {", ".join(REGENERATED_PATHS)}')

    try:
        subprocess.run(
            ('ix_regen',),
            cwd=repo,
            env=env,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise InfrastructureFailure('cannot regenerate repository metadata') from exc


def amend_repository_metadata(repo, env):
    regenerate_repository_metadata(repo, env)
    subprocess.run(
        ('git', 'add', '--', *REGENERATED_PATHS),
        cwd=repo,
        check=True,
    )
    subprocess.run(
        ('git', 'commit', '--amend', '--no-edit', '--reset-author'),
        cwd=repo,
        env={
            **env,
            'GIT_AUTHOR_NAME': FIXER_AUTHOR_NAME,
            'GIT_AUTHOR_EMAIL': FIXER_AUTHOR_EMAIL,
            'GIT_COMMITTER_NAME': FIXER_AUTHOR_NAME,
            'GIT_COMMITTER_EMAIL': FIXER_AUTHOR_EMAIL,
        },
        check=True,
    )
    return git_output(repo, 'rev-parse', 'HEAD')


def remove_repository_metadata_from_commit(repo):
    subprocess.run(
        (
            'git', 'restore', '--source=HEAD^', '--staged', '--worktree',
            '--', *REGENERATED_PATHS,
        ),
        cwd=repo,
        check=True,
    )
    subprocess.run(
        ('git', 'commit', '--amend', '--no-edit'),
        cwd=repo,
        check=True,
    )


def validate_agent_commit(repo, revision):
    """Return the one clean agent commit, or None for a clean no-op."""
    head = git_output(repo, 'rev-parse', 'HEAD')
    status = git_output(repo, 'status', '--porcelain=v1', '--untracked-files=all')

    if head == revision:
        if status:
            raise InfrastructureFailure(
                'Kimi left uncommitted repository changes; refusing to publish'
            )

        log('Kimi left no repository change; nothing to publish')
        return None

    if status:
        raise InfrastructureFailure(
            'Kimi committed with a dirty working tree; refusing to publish'
        )

    commit_line = git_output(repo, 'rev-list', '--parents', '-n', '1', head).split()

    if len(commit_line) != 2 or commit_line[1] != revision:
        raise InfrastructureFailure(
            'Kimi did not leave exactly one commit on the original HEAD'
        )

    subject = git_output(repo, 'log', '-1', '--format=%s', head)

    if not subject or len(subject) > 120:
        raise InfrastructureFailure('Kimi left an invalid commit subject')

    changed = git_output(
        repo,
        'diff-tree', '--no-commit-id', '--name-only', '-r', head,
    ).splitlines()
    forbidden = {'.fixer-build.log'}

    if not changed:
        raise InfrastructureFailure('Kimi left an empty repair commit')

    if forbidden.intersection(changed):
        raise InfrastructureFailure('Kimi committed fixer scratch files')

    log(f'validated Kimi commit {head[:12]}: {subject}')
    return head


def publish_fix(repo, revision, branch, env):
    """Validate, rebase if needed, and push under supervisor auth."""
    head = validate_agent_commit(repo, revision)

    if head is None:
        return False

    token = load_repo_token(env)
    push_url = env.get('IX_FIXER_GIT_PUSH_URL', IX_GIT_PUSH_URL)

    for attempt in range(1, GIT_PUSH_ATTEMPTS + 1):
        # Publication must use the destination's current head: the local
        # Ogorod mirror can still lag after a rejected push.
        fetched = subprocess.run(
            ('git', 'fetch', push_url, branch),
            cwd=repo,
            env=git_read_env(env),
            check=False,
        )

        if fetched.returncode != 0:
            log(f'git fetch failed; attempt {attempt}/{GIT_PUSH_ATTEMPTS}')

            if attempt < GIT_PUSH_ATTEMPTS:
                time.sleep(GIT_PUSH_RETRY_DELAY_S)

            continue

        remote_head = git_output(repo, 'rev-parse', 'FETCH_HEAD')
        parent = git_output(repo, 'rev-parse', 'HEAD^')

        if remote_head != parent:
            log(
                f'publication {branch} moved from {parent[:12]} to '
                f'{remote_head[:12]}; rebase Kimi fix'
            )
            subprocess.run(
                ('git', 'rebase', 'FETCH_HEAD'),
                cwd=repo,
                check=True,
            )

        head = amend_repository_metadata(repo, env)
        pushed = subprocess.run(
            (
                'git',
                '-c', 'core.hooksPath=/dev/null',
                '-c', 'credential.helper=',
                'push', 'origin', f'{head}:refs/heads/{branch}',
            ),
            cwd=repo,
            env=git_push_env(env, token),
            check=False,
        )

        if pushed.returncode == 0:
            log(f'published Kimi commit {head[:12]} to {branch}')
            return True

        log(f'git push failed; attempt {attempt}/{GIT_PUSH_ATTEMPTS}')

        if attempt < GIT_PUSH_ATTEMPTS:
            remove_repository_metadata_from_commit(repo)
            time.sleep(GIT_PUSH_RETRY_DELAY_S)

    raise InfrastructureFailure(
        f'publication failed after {GIT_PUSH_ATTEMPTS} attempts'
    )


def run_fixer(env):
    require_env(env)

    with tempfile.TemporaryDirectory(prefix='updater-fixer.', dir=os.getcwd()) as work:
        work = Path(work).resolve()
        repo = work / 'ix'
        branch = clone_ix(repo, env)

        returncode, build_log = run_build(repo, env)

        if returncode == 0:
            log('IX CI build is green; no agent needed')
            return

        if not has_target_failure(build_log):
            raise InfrastructureFailure(
                f'ix build exited {returncode} without a target-failure marker'
            )

        log(f'IX CI target failed (exit {returncode}); starting one Kimi repair')
        revision = run_kimi(repo, build_log, env)
        publish_fix(repo, revision, branch, env)


def usage():
    print('usage: updater_fixer run', file=sys.stderr)
    raise SystemExit(2)


def main():
    if sys.argv[1:] != ['run']:
        usage()

    run_fixer(os.environ.copy())


if __name__ == '__main__':
    main()
