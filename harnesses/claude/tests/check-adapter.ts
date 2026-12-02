/**
 * The settings the Claude launcher asks this module for, without a running
 * harness: how a table of defaults answers the settings files of the user's,
 * what the shipped table settles, and the shell words the launcher evaluates.
 *
 * Usage: node check-adapter.ts SRC HARNESS_DIR
 */
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { closeSync, fstatSync, mkdirSync, mkdtempSync, openSync, readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';

// The module under test is named by argv, as every check-adapter.ts is.
const src = process.argv[2]!;
const { launchStatement, settingsArguments } = await import(join(src, 'harness/claude.ts'));
const { shellQuote } = await import(join(src, 'plugin/launcher.ts'));

/** Two defaults, so what one of them answers cannot stand for the other. */
const TABLE = [
  { name: 'first', settings: { alpha: { on: true } }, decidedBy: ['alpha', 'alphaLegacy'] },
  { name: 'second', settings: { beta: 1 }, decidedBy: ['beta'] },
];
const flag = (settings: unknown) => ['--settings', `'${JSON.stringify(settings)}'`];
const temporary = () => mkdtempSync(join(tmpdir(), 'claude-adapter-'));

/** A home and a launch directory, each with a `.claude` to put settings in. */
function places() {
  const home = temporary();
  const cwd = temporary();
  mkdirSync(join(home, '.claude'));
  mkdirSync(join(cwd, '.claude'));
  return { home, cwd };
}

test('every default the user has left absent goes in one flag', () => {
  const { home, cwd } = places();
  const whole = flag({ alpha: { on: true }, beta: 1 });
  assert.deepEqual(settingsArguments({ HOME: home }, cwd, TABLE), whole);
  // Settings that name none of the keys leave the whole table standing.
  writeFileSync(join(home, '.claude/settings.json'), '{"model":"sonnet"}');
  writeFileSync(join(cwd, '.claude/settings.json'), '{"permissions":{"allow":[]}}');
  writeFileSync(join(cwd, '.claude/settings.local.json'), '{}');
  assert.deepEqual(settingsArguments({ HOME: home }, cwd, TABLE), whole);
  // A file Claude Code cannot read decides nothing, there as here.
  writeFileSync(join(home, '.claude/settings.json'), '{"alpha"');
  assert.deepEqual(settingsArguments({ HOME: home }, cwd, TABLE), whole);
  // Neither a home nor a working directory: nothing of the user's to read.
  assert.deepEqual(settingsArguments({}, undefined, TABLE), whole);
});

test('a default the user has decided stands down, and only that one', () => {
  for (const [file, key] of [
    ['.claude/settings.json', 'alpha'],
    ['.claude/settings.local.json', 'alpha'],
    ['.claude/settings.json', 'alphaLegacy'],
  ]) {
    const { home, cwd } = places();
    writeFileSync(join(cwd, file), `{"${key}":"theirs"}`);
    assert.deepEqual(settingsArguments({ HOME: home }, cwd, TABLE), flag({ beta: 1 }), `${file}: ${key}`);
  }
  // The user's own settings file counts the same as the launch directory's.
  const { home, cwd } = places();
  writeFileSync(join(home, '.claude/settings.json'), '{"beta":0}');
  assert.deepEqual(settingsArguments({ HOME: home }, cwd, TABLE), flag({ alpha: { on: true } }));
  // Every default decided is no flag at all, rather than an empty one.
  writeFileSync(join(cwd, '.claude/settings.json'), '{"alpha":"theirs"}');
  assert.deepEqual(settingsArguments({ HOME: home }, cwd, TABLE), []);
  // CLAUDE_CONFIG_DIR is where Claude Code keeps the user's settings when it
  // is set, so that is the file read, and the home's is not.
  const config = temporary();
  assert.deepEqual(settingsArguments({ HOME: home, CLAUDE_CONFIG_DIR: config }, cwd, TABLE), flag({ beta: 1 }));
  writeFileSync(join(config, 'settings.json'), '{"beta":0}');
  assert.deepEqual(settingsArguments({ HOME: home, CLAUDE_CONFIG_DIR: config }, cwd, TABLE), []);
});

/** What the shipped table settles when the user has decided none of it. */
const ATTRIBUTION = { attribution: { commit: '', pr: '' } };
const SUGGESTIONS = { promptSuggestionEnabled: false };

test('the shipped table leaves out attribution of Claude Code\'s own and prompt suggestions', () => {
  const { home, cwd } = places();
  assert.deepEqual(settingsArguments({ HOME: home }, cwd), flag({ ...ATTRIBUTION, ...SUGGESTIONS }));
  // Either spelling of the attribution decision — the current one and the
  // deprecated one — leaves the other row standing, and so does the user's
  // own say on suggestions.
  for (const [settings, rest] of [
    ['{"attribution":{"pr":"Ours"}}', SUGGESTIONS],
    ['{"includeCoAuthoredBy":true}', SUGGESTIONS],
    ['{"promptSuggestionEnabled":true}', ATTRIBUTION],
  ] as const) {
    const launch = places();
    writeFileSync(join(launch.cwd, '.claude/settings.json'), settings);
    assert.deepEqual(settingsArguments({ HOME: launch.home }, launch.cwd), flag(rest), settings);
  }
});

/** The plugin words a launcher parses before it evaluates the statement. */
const PLUGINS = '"${launch_plugins[@]}"';
const untouched = `set -- ${PLUGINS} "$@"`;

test('the launcher prints the statement it evaluates, for the arguments it was given', () => {
  const { home, cwd } = places();
  const words = (...args: string[]) => {
    const result = spawnSync(process.execPath, [join(src, 'harness/claude.ts'), 'settings', ...args],
      { cwd, encoding: 'utf8', env: { PATH: process.env.PATH, HOME: home } });
    assert.equal(result.status, 0, result.stderr);
    return result.stdout;
  };
  // No flag of the caller's: ours leads, as it always has.
  assert.equal(words(), `set -- --settings '${JSON.stringify({ ...ATTRIBUTION, ...SUGGESTIONS })}' ${PLUGINS} "$@"\n`);
  // A caller's flag is composed in place, from the arguments the launch passed.
  assert.equal(words('--settings', '{"promptSuggestionEnabled":true}'),
    `set -- ${PLUGINS} --settings '${JSON.stringify({ ...ATTRIBUTION, promptSuggestionEnabled: true })}'\n`);
  // Every row decided is the caller's arguments untouched and nothing added.
  writeFileSync(join(cwd, '.claude/settings.json'), '{"includeCoAuthoredBy":false,"promptSuggestionEnabled":true}');
  assert.equal(words(), `${untouched}\n`);
  // Any other usage is a launcher that no longer matches this module.
  const wrong = spawnSync(process.execPath, [join(src, 'harness/claude.ts')], { encoding: 'utf8' });
  assert.equal(wrong.status, 1);
  assert.match(wrong.stderr, /usage: claude\.ts settings/);
});

test('a caller\'s --settings keeps its place, gains what still stands, and wins its keys', () => {
  const ALPHA = { alpha: { on: true } };
  const BETA = { beta: 1 };
  const merged = (caller: object, rest: object) => ({ ...rest, ...caller });
  const pair = (caller: object, rest: object) => `set -- ${PLUGINS} --settings '${JSON.stringify(merged(caller, rest))}'`;
  const joined = (caller: object, rest: object) => `set -- ${PLUGINS} '--settings=${JSON.stringify(merged(caller, rest))}'`;
  /** A fresh home and launch directory, with `settings` as the user's file. */
  const launch = (args: string[], settings?: string) => {
    const { home, cwd } = places();
    if (settings !== undefined) writeFileSync(join(cwd, '.claude/settings.json'), settings);
    return { statement: launchStatement(args, { HOME: home }, cwd, TABLE), cwd };
  };

  // Inline JSON, as two words and as one.
  assert.equal(launch(['--settings', '{"gamma":1}']).statement, pair({ gamma: 1 }, { ...ALPHA, ...BETA }));
  assert.equal(launch(['--settings={"gamma":1}']).statement, joined({ gamma: 1 }, { ...ALPHA, ...BETA }));
  // A caller's key decides its whole row, and the other row still stands.
  assert.equal(launch(['--settings', '{"alpha":"ours"}']).statement, pair({ alpha: 'ours' }, BETA));
  assert.equal(launch(['--settings', '{"alphaLegacy":true}']).statement, pair({ alphaLegacy: true }, BETA));
  assert.equal(launch(['--settings', '{"beta":0}']).statement, pair({ beta: 0 }, ALPHA));
  // Every row decided by the caller is the arguments untouched, not reserialized.
  assert.equal(launch(['--settings', '{"alpha":1,"beta":2}']).statement, untouched);
  // The value keeps its place, and the caller's other arguments keep theirs.
  assert.equal(launch(['a', 'b', '--settings', '{"gamma":1}', 'c', 'd']).statement,
    `set -- ${PLUGINS} "\${@:1:2}" --settings '${JSON.stringify(merged({ gamma: 1 }, { ...ALPHA, ...BETA }))}' "\${@:5:2}"`);
  assert.equal(launch(['a', '--settings={"gamma":1}', 'c']).statement,
    `set -- ${PLUGINS} "\${@:1:1}" '--settings=${JSON.stringify(merged({ gamma: 1 }, { ...ALPHA, ...BETA }))}' "\${@:3:1}"`);
  // Two flags: the last counts, and an earlier one stays where it is.
  assert.equal(launch(['--settings', '{"alpha":"one"}', '--settings', '{"beta":0}']).statement,
    `set -- ${PLUGINS} "\${@:1:2}" --settings '${JSON.stringify(merged({ beta: 0 }, ALPHA))}'`);
  // A `--settings` after `--` is not a flag: nothing is composed from it.
  assert.equal(launch(['--', '--settings', '{"beta":0}']).statement,
    `set -- --settings '${JSON.stringify({ ...ALPHA, ...BETA })}' ${PLUGINS} "$@"`);
  assert.equal(launch(['--settings', '{"beta":0}', '--', '--settings', '{"gamma":1}']).statement,
    `set -- ${PLUGINS} --settings '${JSON.stringify(merged({ beta: 0 }, ALPHA))}' "\${@:3:3}"`);
  // What Claude Code refuses is passed through untouched: nothing is added.
  const bad = join(temporary(), 'bad.json');
  writeFileSync(bad, '{bad');
  const array = join(temporary(), 'array.json');
  writeFileSync(array, '[]');
  for (const value of ['{bad', '[]', 'missing.json', bad, array, '']) {
    assert.equal(launch(['--settings', value]).statement, untouched, value);
    assert.equal(launch([`--settings=${value}`]).statement, untouched, value);
  }
  assert.equal(launch(['--settings']).statement, untouched);
  // Every row decided by the files is untouched too.
  assert.equal(launch(['--settings', '{"gamma":1}'], '{"alpha":1,"beta":2}').statement, untouched);
  // A person's file and a caller's flag each decide their own keys.
  assert.equal(launch(['--settings', '{"gamma":1}'], '{"alpha":"theirs"}').statement, pair({ gamma: 1 }, BETA));
});

test('a caller\'s settings file stays a file, copied under the cache', () => {
  const { home, cwd } = places();
  const cache = temporary();
  const env = { HOME: home, XDG_CACHE_HOME: cache };
  const mine = join(temporary(), 'mine.json');
  writeFileSync(mine, '{"gamma":"from-file"}');
  const statement = launchStatement(['--settings', mine], env, cwd, TABLE);
  const prefix = `set -- ${PLUGINS} --settings `;
  assert.ok(statement.startsWith(prefix), statement);
  const path = statement.slice(prefix.length);
  assert.ok(!path.includes("'"), statement);
  // The copy is the launcher's own, under the cache, readable only by its owner.
  assert.ok(path.startsWith(join(cache, 'agent-distro', 'claude', 'settings') + '/'), path);
  // Mode and content come from one open handle, so the file is never checked
  // by its path and then used by it.
  const copy = openSync(path, 'r');
  try {
    assert.equal(fstatSync(copy).mode & 0o777, 0o600);
    assert.deepEqual(JSON.parse(readFileSync(copy, 'utf8')),
      { alpha: { on: true }, beta: 1, gamma: 'from-file' });
  } finally {
    closeSync(copy);
  }
  // The same content gives the same file, and the file is read once, at launch.
  assert.equal(launchStatement(['--settings', mine], env, cwd, TABLE), statement);
  writeFileSync(join(cwd, 'mine.json'), '{"gamma":"from-file"}');
  assert.equal(launchStatement(['--settings', 'mine.json'], env, cwd, TABLE), statement);
  // The one-word spelling keeps its spelling, with the copy's path.
  assert.equal(launchStatement([`--settings=${mine}`], env, cwd, TABLE),
    `set -- ${PLUGINS} ${shellQuote(`--settings=${path}`)}`);
  // No cache to keep the copy: the caller's arguments, untouched.
  assert.equal(launchStatement(['--settings', mine], {}, cwd, TABLE), untouched);
});

test('a caller\'s key wins even when a default names the same key', () => {
  const { home, cwd } = places();
  const table = [{ name: 'overlap', settings: { x: 'launcher' }, decidedBy: ['y'] }];
  assert.equal(launchStatement(['--settings', '{"x":"caller"}'], { HOME: home }, cwd, table),
    `set -- ${PLUGINS} --settings '{"x":"caller"}'`);
});

test('a flag\'s value is never read as another flag', () => {
  const { home, cwd } = places();
  // The second word is the first flag's value, not a flag of its own.
  assert.equal(launchStatement(['--settings', '--settings={"a":1}', 'tail'], { HOME: home }, cwd, TABLE),
    untouched);
});

test('a cache that cannot be used names the settings, not the plugin variable', () => {
  const { home, cwd } = places();
  const mine = join(temporary(), 'mine.json');
  writeFileSync(mine, '{"gamma":"from-file"}');
  assert.throws(
    () => launchStatement(['--settings', mine], { HOME: home, XDG_CACHE_HOME: 'relative' }, cwd, TABLE),
    (error: Error) => {
      assert.equal(error.message,
        'claude --settings: XDG_CACHE_HOME must be an absolute path, not "relative"');
      return true;
    },
  );
});
