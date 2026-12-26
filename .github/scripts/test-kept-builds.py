"""Exercise kept-builds.py with invented revisions, paths and caches: a temp
declaration, a fake `nix` that records its arguments, and a local cache."""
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


def store(letter, name='pkg'):
    return f'/nix/store/{letter * 32}-{name}'


class Cache(http.server.ThreadingHTTPServer):
    """A cache that has the digests in `there`, says 404 for the rest, answers
    `odd` digests with their own status, and — as the real one does — 403 to
    a request that does not name itself."""
    def __init__(self):
        self.there, self.odd, self.agents = set(), {}, []
        super().__init__(('127.0.0.1', 0), Handler)


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        cache = self.server
        agent = self.headers.get('User-Agent', '')
        cache.agents.append(agent)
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
        self.root = Path(self.directory.name)
        self.index = self.root / 'index'
        self.index.mkdir()
        self.kept = self.root / 'kept-builds.json'
        self.keep([REV])
        self.plugin = self.root / 'plugin.json'
        self.odu([ODU, 'github:example/other'])
        self.declare('https://cache.example/bucket')

    def tearDown(self):
        self.directory.cleanup()

    def keep(self, revisions):
        self.kept.write_text(json.dumps({'builds': [{'rev': rev, 'why': 'a test'} for rev in revisions]}))

    def odu(self, plugins):
        self.plugin.write_text(json.dumps({'extensions': {'asia.nixos.agent-distro': {'plugins': plugins}}}))

    def declare(self, cache):
        self.declaration = self.root / 'binary-cache.json'
        self.declaration.write_text(json.dumps({
            'substituters': [cache], 'trustedPublicKeys': [KEY, 'example-2:another='],
            'pusher': {'kind': 'odu'}, 'index': {'repo': 'example/distro', 'branch': 'list'}}))

    def entry(self, key, system, name, ia, ca=None, rev=None):
        """An entry; `rev=False` writes the first form, from before `rev`."""
        path = self.index / key / system / f'{name}.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        entry = {} if rev is False else {'rev': rev or (key if key != 'latest' else REV)}
        entry['ia'] = ia
        if ca:
            entry['ca'] = ca
        path.write_text(json.dumps(entry))
        return path

    def run_script(self, *args, env=None):
        command = [sys.executable, str(SCRIPT), *args, '--declaration', str(self.declaration),
                   '--kept', str(self.kept), '--plugin', str(self.plugin)]
        return subprocess.run(command, capture_output=True, text=True, env=env or dict(os.environ))

    # ── check ────────────────────────────────────────────────────────────

    def check(self, document):
        self.kept.write_text(json.dumps(document))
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
        self.entry(REV, 'x86_64-linux', 'default', store('1'), store('2'))
        self.entry(REV, 'aarch64-darwin', 'default', store('3'))
        self.entry(OTHER, 'x86_64-linux', 'default', store('4'), store('5'))
        result = self.run_script('plan', '--index', str(self.index))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ['matrix=' + json.dumps(
            [{'rev': REV, 'system': 'aarch64-darwin'}, {'rev': REV, 'system': 'x86_64-linux'}],
            separators=(',', ':'))])

    def test_plan_names_a_kept_revision_with_no_entry(self):
        self.keep([REV, OTHER])
        self.entry(REV, 'x86_64-linux', 'default', store('1'), store('2'))
        result = self.run_script('plan', '--index', str(self.index))
        self.assertEqual(result.returncode, 1)
        self.assertIn(OTHER, result.stderr)
        self.assertIn('no entry', result.stderr)
        self.assertNotIn(REV, result.stderr)

    # ── sweep ────────────────────────────────────────────────────────────

    def serve(self):
        cache = Cache()
        threading.Thread(target=cache.serve_forever, daemon=True).start()
        self.addCleanup(cache.server_close)
        self.addCleanup(cache.shutdown)
        self.declare(f'http://127.0.0.1:{cache.server_address[1]}/bucket')
        return cache

    def sweep(self, *flags):
        output = self.root / 'github-output'
        output.write_text('')
        result = self.run_script('sweep', '--index', str(self.index), *flags,
                                 env=dict(os.environ, GITHUB_OUTPUT=str(output)))
        return result, output.read_text()

    def test_sweep_removes_what_the_cache_lost(self):
        cache = self.serve()
        self.keep([])
        cache.there |= {'1' * 32, '2' * 32, '3' * 32, '5' * 32}
        stays = self.entry(OTHER, 'x86_64-linux', 'default', store('1'), store('2'))
        mac = self.entry(OTHER, 'aarch64-darwin', 'default', store('3'))
        gone = self.entry('d' * 40, 'x86_64-linux', 'default', store('6'), store('7'))
        half = self.entry('e' * 40, 'x86_64-linux', 'default', store('5'), store('8'))
        beside = self.entry('e' * 40, 'x86_64-linux', 'claude', store('1'), store('2'))
        latest = self.entry('latest', 'x86_64-linux', 'default', store('6'), store('7'))
        # The first form, from before entries carried `rev`: swept like the rest.
        old = self.entry('1' * 40, 'aarch64-darwin', 'vanilla', store('1'), store('2'), rev=False)
        old_gone = self.entry('2' * 40, 'x86_64-linux', 'vanilla', store('6'), rev=False)
        stray = [self.index / 'README.md', self.index / 'd' / 'x.json', self.index / '.git/x/y/z.json',
                 self.index / ('d' * 40) / 'notes.json', self.index / 'f' / 'g' / 'h' / 'deep.json']
        for path in stray:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('not an entry')
        result, output = self.sweep('--write')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(output, 'removed=4\n')
        for path in [stays, mac, beside, old] + stray:
            self.assertTrue(path.exists(), path)
        for path in [gone, half, latest, old_gone]:
            self.assertFalse(path.exists(), path)
        # The emptied directories go; one still holding something stays.
        self.assertFalse((self.index / 'latest').exists())
        self.assertFalse((self.index / ('d' * 40) / 'x86_64-linux').exists())
        self.assertTrue((self.index / ('d' * 40)).exists())
        self.assertIn(str(half.relative_to(self.index)), result.stdout)
        # Every request named itself; the fixture says 403 to any that does not.
        self.assertEqual(set(cache.agents), {'agent-distro-kept-builds'})
        # Each distinct path once, plus the cache's own nix-cache-info.
        self.assertEqual(len(cache.agents), 7 + 1)

    def test_sweep_without_write_deletes_nothing(self):
        cache = self.serve()
        self.keep([])
        cache.there.add('1' * 32)
        dead = self.entry(OTHER, 'x86_64-linux', 'default', store('1'), store('2'))
        result, output = self.sweep()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(output, 'removed=0\n')
        self.assertTrue(dead.exists())
        self.assertIn(str(dead.relative_to(self.index)), result.stdout)

    def test_sweep_that_cannot_tell_deletes_nothing(self):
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
                    cache.odd = odd
                self.keep([])
                dead = self.entry(OTHER, 'x86_64-linux', 'default', store('1'), store('2'))
                odd_one = self.entry('d' * 40, 'x86_64-linux', 'default', store('3'), store('4'))
                result, output = self.sweep('--write')
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(output, 'removed=0\n')
                self.assertTrue(dead.exists() and odd_one.exists())

    def test_sweep_refuses_an_entry_of_the_wrong_shape(self):
        self.serve()
        self.keep([])
        dead = self.entry(OTHER, 'x86_64-linux', 'default', store('1'), store('2'))
        odd = self.index / OTHER / 'x86_64-linux' / 'odd.json'
        odd.write_text(json.dumps({'rev': OTHER, 'ia': 'not-a-store-path'}))
        result, output = self.sweep('--write')
        self.assertEqual(result.returncode, 2)
        self.assertIn('odd.json', result.stderr)
        self.assertEqual(output, 'removed=0\n')
        self.assertTrue(dead.exists())

    def test_sweep_deletes_a_kept_revisions_dead_entry_and_fails(self):
        cache = self.serve()
        cache.there |= {'1' * 32, '2' * 32}
        alive = self.entry(REV, 'x86_64-linux', 'default', store('1'), store('2'))
        dead = self.entry(REV, 'x86_64-linux', 'claude', store('1'), store('3'))
        result, output = self.sweep('--write')
        self.assertEqual(result.returncode, 1)
        self.assertEqual(output, 'removed=1\n')
        self.assertTrue(alive.exists())
        self.assertFalse(dead.exists())
        self.assertIn(REV, result.stderr)

    def test_sweep_fails_for_a_kept_revision_with_no_entry(self):
        cache = self.serve()
        cache.there |= {'1' * 32, '2' * 32}
        self.entry(OTHER, 'x86_64-linux', 'default', store('1'), store('2'))
        result, output = self.sweep('--write')
        self.assertEqual(result.returncode, 1)
        self.assertEqual(output, 'removed=0\n')
        self.assertIn(REV, result.stderr)

    # ── hold ─────────────────────────────────────────────────────────────

    def fake_nix(self, copy_exit=0, answer=None, push_exit=0):
        """A `nix` that records each call as one JSON line, fails `copy` with
        `copy_exit` and answers `run` (the odu push) with `answer`."""
        tools = self.root / 'bin'
        tools.mkdir(exist_ok=True)
        calls = self.root / 'calls'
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
        self.entry(REV, 'x86_64-linux', 'default', store('1'), store('2'))
        self.entry(REV, 'x86_64-linux', 'claude', store('3'), store('4'))
        self.entry(REV, 'aarch64-darwin', 'default', store('5'))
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
        self.entry(REV, 'aarch64-darwin', 'default', store('5'))
        name = f'example/distro@{REV}/aarch64-darwin'
        env, calls = self.fake_nix(answer=self.pinned(name))
        result = self.hold(env, system='aarch64-darwin')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([call[-1] for call in self.calls(calls)], [store('5'), store('5')])

    def test_hold_refuses_before_any_command(self):
        self.entry(REV, 'x86_64-linux', 'default', store('1'), store('2'))
        stranger = self.index / REV / 'x86_64-linux' / 'claude.json'
        for name, arrange, said in [
            ('no token', lambda env: env.update(ODU_CACHE_TOKEN=''), 'ODU_CACHE_TOKEN'),
            ('no odu', lambda env: self.odu(['github:example/other']), 'not one'),
            ('two odus', lambda env: self.odu([ODU, 'github:juspay/odu/' + 'd' * 40]), 'not one'),
            ('other revision', lambda env: self.entry(REV, 'x86_64-linux', 'claude', store('3'),
                                                      store('4'), rev=OTHER), 'claude.json'),
            ('no revision', lambda env: self.entry(REV, 'x86_64-linux', 'claude', store('3'),
                                                   store('4'), rev=False), 'claude.json'),
            ('plain http', lambda env: self.declare('http://cache.example/bucket'), 'not https'),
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
                self.declare('https://cache.example/bucket')
                stranger.unlink(missing_ok=True)

    def test_hold_places_no_pin_after_a_failed_copy(self):
        self.entry(REV, 'x86_64-linux', 'default', store('1'), store('2'))
        env, calls = self.fake_nix(copy_exit=1, answer=self.pinned(f'example/distro@{REV}/x86_64-linux'))
        result = self.hold(env)
        self.assertEqual(result.returncode, 1)
        self.assertEqual([call[0] for call in self.calls(calls)], ['copy'])

    def test_hold_fails_on_an_answer_that_is_not_the_pin(self):
        self.entry(REV, 'x86_64-linux', 'default', store('1'), store('2'))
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
