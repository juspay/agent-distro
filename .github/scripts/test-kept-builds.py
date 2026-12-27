"""Exercise kept-builds.py with invented revisions, paths and caches: a temp
repository whose `origin` is a local bare one holding the list's branch, a
fake `nix` that records its arguments, and a local cache."""
import http.server
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import unittest

SCRIPT = Path(__file__).resolve().parent / 'kept-builds.py'
REV = 'a' * 40
OTHER = 'b' * 40
TOKEN = 'invented-write-token'
ODU = 'github:juspay/odu/' + 'c' * 40
KEY = 'example-1:invented-public-key='
BRANCH = 'list'


def store(letter, name='pkg'):
    return f'/nix/store/{letter * 32}-{name}'


def entry(key, system, name, ia, ca=None, rev=None):
    """(path, text) of an entry; `rev=False` writes the first form, from before `rev`."""
    data = {} if rev is False else {'rev': rev or (key if key != 'latest' else REV)}
    data['ia'] = ia
    if ca:
        data['ca'] = ca
    return f'{key}/{system}/{name}.json', json.dumps(data)


def git(*args, cwd=None):
    return subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


class Cache(http.server.ThreadingHTTPServer):
    """A cache that has the digests in `there`, says 404 for the rest, answers
    `odd` digests with their own status, and — as the real one does — 403 to
    a request that does not name itself. `on_first_probe` runs once, before
    the first narinfo is answered."""
    def __init__(self):
        self.there, self.odd, self.agents, self.paths = set(), {}, [], []
        self.on_first_probe, self.lock = None, threading.Lock()
        super().__init__(('127.0.0.1', 0), Handler)


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        cache = self.server
        agent = self.headers.get('User-Agent', '')
        with cache.lock:
            cache.agents.append(agent)
            cache.paths.append(self.path)
            if self.path.endswith('.narinfo') and cache.on_first_probe:
                hook, cache.on_first_probe = cache.on_first_probe, None
                hook()
        digest = self.path.rsplit('/', 1)[-1].removesuffix('.narinfo')
        if agent != 'agent-distro-kept-builds':
            status = 403
        elif self.path == '/bucket/nix-cache-info':
            status = cache.odd.get('nix-cache-info', 200)
        elif digest in cache.odd:
            status = cache.odd[digest]
        else:
            status = 200 if digest in cache.there else 404
        self.send_response(status)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def log_message(self, *args):
        pass


class KeptBuilds(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        top = Path(self.directory.name)
        self.top = top
        self.root = top / 'repo'
        self.root.mkdir()
        self.index = top / 'index'
        self.index.mkdir()
        self.keep([REV])
        self.odu([ODU, 'github:example/other'])
        self.declare('https://cache.example/bucket')

    def keep(self, revisions):
        (self.root / 'kept-builds.json').write_text(
            json.dumps({'builds': [{'rev': rev, 'why': 'a test'} for rev in revisions]}))

    def odu(self, plugins):
        (self.root / 'plugin.json').write_text(
            json.dumps({'extensions': {'asia.nixos.agent-distro': {'plugins': plugins}}}))

    def declare(self, cache):
        (self.root / 'binary-cache.json').write_text(json.dumps({
            'substituters': [cache], 'trustedPublicKeys': [KEY, 'example-2:another='],
            'pusher': {'kind': 'odu'}, 'index': {'repo': 'example/distro', 'branch': BRANCH}}))

    def lay(self, *files):
        """Write entries (or any file) into the tree `--index` reads."""
        for path, text in files:
            (self.index / path).parent.mkdir(parents=True, exist_ok=True)
            (self.index / path).write_text(text)

    def run_script(self, *args, env=None):
        command = [sys.executable, str(SCRIPT), *args, '--root', str(self.root)]
        return subprocess.run(command, capture_output=True, text=True, env=env or dict(os.environ))

    # ── the list's branch, on a local `origin` ───────────────────────────

    def origin(self):
        """A bare `origin` for the repository, and a publisher's clone that
        writes the list's branch into it."""
        self.bare = self.top / 'origin.git'
        git('init', '-q', '--bare', str(self.bare))
        git('init', '-q', cwd=self.root)
        git('remote', 'add', 'origin', f'file://{self.bare}', cwd=self.root)
        self.writer = self.top / 'writer'
        git('init', '-q', str(self.writer))
        git('checkout', '-q', '-b', BRANCH, cwd=self.writer)
        git('remote', 'add', 'origin', f'file://{self.bare}', cwd=self.writer)

    def publish(self, *files):
        for path, text in files:
            (self.writer / path).parent.mkdir(parents=True, exist_ok=True)
            (self.writer / path).write_text(text)
        git('add', '-A', cwd=self.writer)
        git('-c', 'user.name=publisher', '-c', 'user.email=publisher@example.invalid',
            'commit', '-q', '-m', 'publish', cwd=self.writer)
        git('push', '-q', 'origin', f'{BRANCH}:{BRANCH}', cwd=self.writer)

    def tip(self):
        return git('rev-parse', BRANCH, cwd=self.bare).strip()

    def tree(self):
        return set(git('ls-tree', '-r', '--name-only', BRANCH, cwd=self.bare).split())

    def shown(self, path):
        return git('show', f'{BRANCH}:{path}', cwd=self.bare)

    # ── check ────────────────────────────────────────────────────────────

    def check(self, document):
        (self.root / 'kept-builds.json').write_text(json.dumps(document))
        return self.run_script('check')

    def test_check_takes_a_good_list(self):
        result = self.check({'builds': [{'rev': REV, 'why': 'proven'}, {'rev': OTHER, 'why': 'also'}]})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_check_refuses_each_fault_by_name(self):
        for document, said in [
            ({'builds': [{'rev': 'a' * 39, 'why': 'short'}]}, 'not a full revision'),
            ({'builds': [{'rev': 'A' * 40, 'why': 'upper'}]}, 'not a full revision'),
            ({'builds': [{'rev': REV, 'why': 'one'}, {'rev': REV, 'why': 'two'}]}, 'kept twice'),
            ({'builds': [{'rev': REV, 'why': ' '}]}, 'must say why'),
            ({'builds': [{'rev': REV, 'why': 'x', 'until': 'never'}]}, 'exactly `rev` and `why`'),
            ({'builds': [], 'extra': 1}, 'one key'),
        ]:
            with self.subTest(document=document):
                result = self.check(document)
                self.assertEqual(result.returncode, 1)
                self.assertIn(said, result.stderr)

    # ── plan ─────────────────────────────────────────────────────────────

    def test_plan_lists_every_system_of_a_kept_revision(self):
        self.lay(entry(REV, 'x86_64-linux', 'default', store('1'), store('2')),
                 entry(REV, 'aarch64-darwin', 'default', store('3')),
                 entry(OTHER, 'x86_64-linux', 'default', store('4'), store('5')))
        output = self.top / 'github-output'
        result = self.run_script('plan', '--index', str(self.index),
                                 env=dict(os.environ, GITHUB_OUTPUT=str(output)))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(output.read_text().splitlines(), ['matrix=' + json.dumps(
            [{'rev': REV, 'system': 'aarch64-darwin'}, {'rev': REV, 'system': 'x86_64-linux'}],
            separators=(',', ':'))])

    def test_plan_reads_the_branch_from_origin(self):
        self.origin()
        self.publish(entry(REV, 'x86_64-linux', 'default', store('1'), store('2')))
        result = self.run_script('plan')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('"system":"x86_64-linux"', result.stdout)

    def test_plan_names_a_kept_revision_with_no_entry(self):
        self.keep([REV, OTHER])
        self.lay(entry(REV, 'x86_64-linux', 'default', store('1'), store('2')))
        result = self.run_script('plan', '--index', str(self.index))
        self.assertEqual(result.returncode, 1)
        self.assertIn(OTHER, result.stderr)
        self.assertIn('no entry', result.stderr)
        self.assertNotIn(REV, result.stderr)

    # ── sweep: the report ────────────────────────────────────────────────

    def serve(self):
        cache = Cache()
        threading.Thread(target=cache.serve_forever, daemon=True).start()
        self.addCleanup(cache.server_close)
        self.addCleanup(cache.shutdown)
        self.declare(f'http://127.0.0.1:{cache.server_address[1]}/bucket')
        return cache

    def sweep(self, *flags):
        return self.run_script('sweep', *flags)

    def mixed(self, cache):
        """Entries that stay, entries that are dead, and files that are not
        entries; returns (staying, dead, other) paths."""
        cache.there |= {'1' * 32, '2' * 32, '3' * 32, '5' * 32}
        stays = [entry(REV, 'x86_64-linux', 'default', store('1'), store('2')),
                 entry(REV, 'aarch64-darwin', 'default', store('3')),
                 entry('e' * 40, 'x86_64-linux', 'claude', store('1'), store('2')),
                 # The first form, from before entries carried `rev`.
                 entry('1' * 40, 'aarch64-darwin', 'vanilla', store('1'), store('2'), rev=False)]
        dead = [entry('d' * 40, 'x86_64-linux', 'default', store('6'), store('7')),
                entry('e' * 40, 'x86_64-linux', 'default', store('5'), store('8')),
                entry('latest', 'x86_64-linux', 'default', store('6'), store('7')),
                entry('2' * 40, 'x86_64-linux', 'vanilla', store('6'), rev=False)]
        other = [('README.md', 'not an entry'), ('d/x.json', 'not an entry'),
                 (f'{"d" * 40}/notes.json', 'not an entry'), ('f/g/h/deep.json', 'not an entry')]
        return stays, dead, other

    def test_sweep_reports_and_touches_nothing(self):
        cache = self.serve()
        stays, dead, other = self.mixed(cache)
        self.lay(*stays, *dead, *other)
        result = self.sweep('--index', str(self.index))
        self.assertEqual(result.returncode, 0, result.stderr)
        reported = {line.split()[2] for line in result.stdout.splitlines() if ' dead: ' in line}
        self.assertEqual(reported, {path for path, _ in dead})
        for path, _ in stays + dead + other:
            self.assertTrue((self.index / path).exists(), path)
        # Every request named itself; the fixture says 403 to any that does not.
        self.assertEqual(set(cache.agents), {'agent-distro-kept-builds'})
        # Each distinct path once, plus the cache's own nix-cache-info.
        self.assertEqual(len(cache.agents), 7 + 1)

    def test_sweep_that_cannot_tell_exits_2(self):
        for odd in [{'3' * 32: 403}, {'3' * 32: 500}, {'nix-cache-info': 404}, None]:
            with self.subTest(odd=odd):
                if odd is None:
                    # A port nothing listens on: the connection is refused.
                    with socket.socket() as probe:
                        probe.bind(('127.0.0.1', 0))
                        port = probe.getsockname()[1]
                    self.declare(f'http://127.0.0.1:{port}/bucket')
                else:
                    cache = self.serve()
                    cache.there.add('1' * 32)
                    cache.odd = odd
                self.keep([])
                self.lay(entry(OTHER, 'x86_64-linux', 'default', store('1'), store('2')),
                         entry('d' * 40, 'x86_64-linux', 'default', store('3'), store('4')))
                result = self.sweep('--index', str(self.index))
                self.assertEqual(result.returncode, 2, result.stderr)

    def test_sweep_refuses_an_entry_of_the_wrong_shape(self):
        self.serve()
        self.lay(entry(REV, 'x86_64-linux', 'default', store('1'), store('2')),
                 (f'{OTHER}/x86_64-linux/odd.json', json.dumps({'rev': OTHER, 'ia': 'not-a-store-path'})))
        result = self.sweep('--index', str(self.index))
        self.assertEqual(result.returncode, 2)
        self.assertIn('odd.json', result.stderr)

    def test_sweep_fails_for_a_kept_revision_with_no_entry(self):
        cache = self.serve()
        cache.there |= {'1' * 32, '2' * 32}
        self.lay(entry(OTHER, 'x86_64-linux', 'default', store('1'), store('2')))
        result = self.sweep('--index', str(self.index))
        self.assertEqual(result.returncode, 1)
        self.assertIn(REV, result.stderr)

    # ── sweep --push: the one write ──────────────────────────────────────

    def test_push_removes_exactly_the_dead_entries(self):
        cache = self.serve()
        self.origin()
        stays, dead, other = self.mixed(cache)
        self.publish(*stays, *dead, *other)
        before, tree = self.tip(), self.tree()
        result = self.sweep('--push')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.tree(), tree - {path for path, _ in dead})
        # One commit on the tip it swept, never forced, by the publisher's bot.
        self.assertEqual(git('rev-parse', f'{BRANCH}^', cwd=self.bare).strip(), before)
        self.assertEqual(git('log', '-1', '--format=%an', BRANCH, cwd=self.bare).strip(),
                         'github-actions[bot]')
        for path, text in stays + other:
            self.assertEqual(self.shown(path), text)

    def test_push_starts_over_when_the_branch_moved(self):
        cache = self.serve()
        self.origin()
        cache.there |= {'1' * 32, '2' * 32, '3' * 32, '4' * 32}
        self.publish(entry(REV, 'x86_64-linux', 'default', store('1'), store('2')),
                     entry('d' * 40, 'x86_64-linux', 'default', store('6'), store('7')),
                     entry('latest', 'x86_64-linux', 'default', store('6'), store('7')))
        # Between the sweep's read and its push, the publisher writes a new
        # revision and moves `latest/` onto it.
        fresh = entry(OTHER, 'x86_64-linux', 'default', store('3'), store('4'))
        latest = entry('latest', 'x86_64-linux', 'default', store('3'), store('4'), rev=OTHER)
        cache.on_first_probe = lambda: self.publish(fresh, latest)
        result = self.sweep('--push')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('moved', result.stdout)
        self.assertEqual(self.tree(), {f'{REV}/x86_64-linux/default.json', fresh[0], latest[0]})
        self.assertEqual(self.shown(latest[0]), latest[1])

    def test_push_refused_on_an_unmoved_branch_fails_without_a_second_sweep(self):
        cache = self.serve()
        self.origin()
        cache.there |= {'1' * 32, '2' * 32}
        self.publish(entry(REV, 'x86_64-linux', 'default', store('1'), store('2')),
                     entry('d' * 40, 'x86_64-linux', 'default', store('6'), store('7')))
        hook = self.bare / 'hooks' / 'pre-receive'
        hook.write_text('#!/bin/sh\necho "refused by the fixture" >&2\nexit 1\n')
        hook.chmod(0o755)
        before = self.tip()
        result = self.sweep('--push')
        self.assertEqual(result.returncode, 1)
        self.assertIn('refused by the fixture', result.stderr)
        self.assertEqual(self.tip(), before)
        self.assertEqual(cache.paths.count('/bucket/nix-cache-info'), 1)

    def assert_push_moves_nothing(self, files, code, said):
        self.origin()
        self.publish(*files)
        before = self.tip()
        result = self.sweep('--push')
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertIn(said, result.stderr + result.stdout)
        self.assertEqual(self.tip(), before)

    def test_push_removes_nothing_when_a_kept_revision_is_not_whole(self):
        # A kept revision's dead entry beside an unrelated one: the 404
        # contradicts the pin, so neither goes.
        cache = self.serve()
        cache.there |= {'1' * 32, '2' * 32}
        self.assert_push_moves_nothing([
            entry(REV, 'x86_64-linux', 'default', store('1'), store('2')),
            entry(REV, 'x86_64-linux', 'claude', store('1'), store('3')),
            entry('d' * 40, 'x86_64-linux', 'default', store('6'), store('7'))], 1, REV)

    def test_push_removes_nothing_when_every_entry_would_go(self):
        cache = self.serve()
        self.keep([])
        self.assert_push_moves_nothing([
            entry(OTHER, 'x86_64-linux', 'default', store('1'), store('2')),
            entry('latest', 'x86_64-linux', 'default', store('1'), store('2'))], 2, 'every one')

    def test_push_removes_nothing_when_it_cannot_tell(self):
        cache = self.serve()
        self.keep([])
        cache.there |= {'1' * 32, '2' * 32}
        cache.odd = {'7' * 32: 500}
        self.assert_push_moves_nothing([
            entry(OTHER, 'x86_64-linux', 'default', store('1'), store('2')),
            entry('d' * 40, 'x86_64-linux', 'default', store('6'), store('7'))], 2, '500')

    def test_push_pushes_nothing_when_nothing_is_dead(self):
        cache = self.serve()
        self.keep([])
        cache.there |= {'1' * 32, '2' * 32}
        self.assert_push_moves_nothing([
            entry(OTHER, 'x86_64-linux', 'default', store('1'), store('2'))], 0, 'no dead')

    # ── hold ─────────────────────────────────────────────────────────────

    def fake_nix(self, copy_exit=0, answer=None, push_exit=0):
        """A `nix` that records each call as one JSON line, fails `copy` with
        `copy_exit` and answers `run` (the odu push) with `answer`."""
        tools = self.top / 'bin'
        tools.mkdir(exist_ok=True)
        calls = self.top / 'calls'
        nix = tools / 'nix'
        nix.write_text(
            f'#!{sys.executable}\n'
            'import json, sys\n'
            f'with open({str(calls)!r}, "a") as f: f.write(json.dumps(sys.argv[1:]) + "\\n")\n'
            f'if sys.argv[1] == "copy": sys.exit({copy_exit})\n'
            f'print({json.dumps(json.dumps(answer))})\n'
            f'sys.exit({push_exit})\n')
        nix.chmod(0o755)
        return dict(os.environ, PATH=f'{tools}:{os.environ["PATH"]}', ODU_CACHE_TOKEN=TOKEN), calls

    def calls(self, calls):
        return [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []

    def hold(self, env, *flags, rev=REV, system='x86_64-linux'):
        return self.run_script('hold', '--index', str(self.index), '--rev', rev, '--system', system,
                               *flags, env=env)

    def pinned(self, name, failed=0):
        return {'pushed': 0, 'alreadyPresent': 4, 'failed': failed,
                'pinned': None if name is None else {'name': name, 'rootPaths': 4}}

    def test_hold_fetches_then_pins(self):
        self.lay(entry(REV, 'x86_64-linux', 'default', store('1'), store('2')),
                 entry(REV, 'x86_64-linux', 'claude', store('3'), store('4')),
                 entry(REV, 'aarch64-darwin', 'default', store('5')))
        paths = [store('3'), store('4'), store('1'), store('2')]
        for flags, name in [((), f'example/distro@{REV}/x86_64-linux'),
                            (('--latest',), 'example/distro@latest/x86_64-linux')]:
            with self.subTest(name=name):
                env, calls = self.fake_nix(answer=self.pinned(name))
                result = self.hold(env, *flags)
                self.assertEqual(result.returncode, 0, result.stderr)
                copy, push = self.calls(calls)
                calls.unlink()
                self.assertEqual(copy, ['copy', '--from', 'https://cache.example/bucket', '--option',
                                        'extra-trusted-public-keys', f'{KEY} example-2:another=', *paths])
                self.assertEqual(push, ['run', '--accept-flake-config', ODU, '--', 'cache', 'push',
                                        '--cache', 'https://cache.example/bucket', '--pin', name,
                                        '--output', 'json', *paths])
                for said in [*copy, *push, result.stdout, result.stderr]:
                    self.assertNotIn(TOKEN, said)

    def test_hold_holds_a_mac_entry_without_ca(self):
        self.lay(entry(REV, 'aarch64-darwin', 'default', store('5')))
        name = f'example/distro@{REV}/aarch64-darwin'
        env, calls = self.fake_nix(answer=self.pinned(name))
        result = self.hold(env, system='aarch64-darwin')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([call[-1] for call in self.calls(calls)], [store('5'), store('5')])

    def test_hold_refuses_before_any_command(self):
        self.lay(entry(REV, 'x86_64-linux', 'default', store('1'), store('2')))
        stranger = self.index / REV / 'x86_64-linux' / 'claude.json'
        for name, arrange, said in [
            ('no token', lambda env: env.update(ODU_CACHE_TOKEN=''), 'ODU_CACHE_TOKEN'),
            ('no odu', lambda env: self.odu(['github:example/other']), 'not one'),
            ('two odus', lambda env: self.odu([ODU, 'github:juspay/odu/' + 'd' * 40]), 'not one'),
            ('other revision', lambda env: self.lay(entry(REV, 'x86_64-linux', 'claude', store('3'),
                                                          store('4'), rev=OTHER)), 'claude.json'),
            ('no revision', lambda env: self.lay(entry(REV, 'x86_64-linux', 'claude', store('3'),
                                                       store('4'), rev=False)), 'claude.json'),
        ]:
            with self.subTest(name):
                env, calls = self.fake_nix(answer=self.pinned(f'example/distro@{REV}/x86_64-linux'))
                arrange(env)
                result = self.hold(env)
                self.assertEqual(result.returncode, 1)
                self.assertIn(said, result.stderr)
                self.assertEqual(self.calls(calls), [])
                # Back to a hold that would go ahead, for the next case.
                self.odu([ODU])
                stranger.unlink(missing_ok=True)

    def test_hold_places_no_pin_after_a_failed_copy(self):
        self.lay(entry(REV, 'x86_64-linux', 'default', store('1'), store('2')))
        env, calls = self.fake_nix(copy_exit=1, answer=self.pinned(f'example/distro@{REV}/x86_64-linux'))
        result = self.hold(env)
        self.assertEqual(result.returncode, 1)
        self.assertEqual([call[0] for call in self.calls(calls)], ['copy'])

    def test_hold_fails_on_an_answer_that_is_not_the_pin(self):
        self.lay(entry(REV, 'x86_64-linux', 'default', store('1'), store('2')))
        name = f'example/distro@{REV}/x86_64-linux'
        for answer, push_exit in [(self.pinned(name, failed=1), 0), (self.pinned(None), 0),
                                  (self.pinned('example/distro@main/x86_64-linux'), 0),
                                  (self.pinned(name), 1)]:
            with self.subTest(answer=answer, push_exit=push_exit):
                env, calls = self.fake_nix(answer=answer, push_exit=push_exit)
                result = self.hold(env)
                self.assertEqual(result.returncode, 1, result.stdout)
                calls.unlink()


if __name__ == '__main__':
    unittest.main()
