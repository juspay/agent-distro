/**
 * Translate one plugin description into a Claude Code plugin directory, at
 * launch: src/plugin/launch.ts uses `adapter` to write that root into the
 * cache of a plugin on AGENT_DISTRO_PLUGINS.
 *
 * Each part reads the validated description, never the plugin's own JSON, so a
 * Claude Code format change touches this file and a spec change none. Skills are
 * only the discovered ones, with only their in-root files, materialized: Claude
 * rejects component symlinks outside its root.
 *
 * Claude Code runs a plugin's stdio server in its own launch directory and
 * applies its own variable expansion, neither of which is the Agent Plugins
 * contract. So each stdio server gets a launcher script that sets up the spec's
 * environment, working directory and placeholders itself, and Claude Code is
 * handed only that script. Remote servers cannot be wrapped and are mapped to
 * Claude Code's transport names.
 *
 * The launcher (harnesses/claude/default.nix) also runs this module as
 * `claude.ts settings`, with the launch's arguments, for the arguments Claude
 * Code should get: `SESSION_DEFAULTS` fill whatever the user's settings files
 * and the launch's own `--settings` have left open, and the launcher never
 * sends a second `--settings` of its own.
 */
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { log } from '../log.ts';
import { cacheRootIfAny, writeAddressed } from '../plugin/launch.ts';
import type { Adapter, Report } from '../plugin/launch.ts';
import type { ModelSource } from '../models.ts';
import { launcher, shellQuote } from '../plugin/launcher.ts';
import type { Description } from '../plugin/read.ts';
import { copySkills, fileName, launchable } from '../plugin/resources.ts';
import { workingDirectory } from '../profile/resolve.ts';
import { decodeUtf8 } from '../util.ts';

const MANIFEST_FIELDS = ['name', 'version', 'description', 'author', 'homepage', 'repository', 'license', 'keywords'] as const;
const TRANSPORTS = { 'streamable-http': 'http', sse: 'sse' } as const;

type ClaudeServer =
  | { type: 'http' | 'sse'; url: string; headers?: Record<string, string> }
  | { type: 'stdio'; command: string };

type Inputs = { bash: string; env: string };

/** Write `description` as a Claude Code plugin root at `out`. */
export function writePlugin(description: Description, out: string, { bash, env }: Inputs, report: Report) {
  mkdirSync(join(out, '.claude-plugin'), { recursive: true });
  const manifest: Record<string, unknown> = {};
  for (const key of MANIFEST_FIELDS) {
    if (description.manifest[key] != null) manifest[key] = description.manifest[key];
  }
  writeFileSync(join(out, '.claude-plugin/plugin.json'), JSON.stringify(manifest, null, 2));
  mkdirSync(join(out, 'skills'));
  copySkills(description, join(out, 'skills'));
  const servers: Record<string, ClaudeServer> = {};
  Object.entries(description.mcpServers).forEach(([name, server], index) => {
    if (server.type !== 'stdio') {
      const headers = Object.keys(server.headers).length ? { headers: server.headers } : {};
      servers[name] = { type: TRANSPORTS[server.type], url: server.url, ...headers };
      return;
    }
    if (!launchable(description, server)) {
      report(`mcp.json: server ${JSON.stringify(name)} skipped, `
        + 'Claude Code adapter cannot launch a command containing "="');
      return;
    }
    const script = join(out, 'mcp-launchers', `${index}-${fileName(name)}`);
    mkdirSync(join(out, 'mcp-launchers'), { recursive: true });
    // Owner bits suffice: Nix canonicalizes store files to 0555/0444 on
    // registration, so the launcher is executable by every user.
    writeFileSync(script, launcher(description, name, server, bash, env, 'CLAUDE_PLUGIN_DATA'),
      { flag: 'wx', mode: 0o700 });
    servers[name] = { type: 'stdio', command: script };
  });
  if (Object.keys(servers).length) {
    writeFileSync(join(out, '.mcp.json'), JSON.stringify({ mcpServers: servers }, null, 2));
  }
}

/** One setting this launch asks for, and what means the user has decided it. */
type SessionDefault = {
  /** What it is called in a log line. */
  name: string;
  /** The settings fragment, merged into the flag when it stands. */
  settings: Record<string, unknown>;
  /** Settings keys of the user's that leave the decision to them. */
  decidedBy: string[];
};

/**
 * What a session of ours settles that the user has not: one row per setting,
 * so the next one is a row rather than another flag.
 */
const SESSION_DEFAULTS: SessionDefault[] = [
  // Claude Code ends the commit messages it writes with a `Co-Authored-By:
  // Claude …` trailer and pull request descriptions with a line of its own.
  // Empty text is how it is told to write neither. `includeCoAuthoredBy` is
  // what said this before Claude Code 2.1.319's `attribution` replaced it.
  {
    name: 'attribution',
    settings: { attribution: { commit: '', pr: '' } },
    decidedBy: ['attribution', 'includeCoAuthoredBy'],
  },
  // After a turn Claude Code asks the session's model, over the whole
  // conversation, for a guess at the next prompt and shows it greyed out in the
  // input box — one more billed request; the same key hides the example a fresh
  // session shows. The `/config` toggle cannot keep it on across launches:
  // turning it on deletes the key rather than writing `true`, so a user who
  // wants suggestions writes `true` themselves (or sets
  // `CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION`, which outranks every settings file).
  {
    name: 'prompt suggestions',
    settings: { promptSuggestionEnabled: false },
    decidedBy: ['promptSuggestionEnabled'],
  },
];

/**
 * The settings files Claude Code reads for this launch that are the user's:
 * their own, and the launch directory's project and local ones. A managed
 * policy is not among them, since it outranks the flag in any case.
 */
function userSettings(env: NodeJS.ProcessEnv, cwd: string | undefined): string[] {
  const config = env.CLAUDE_CONFIG_DIR || (env.HOME ? join(env.HOME, '.claude') : undefined);
  return [
    ...(config ? [join(config, 'settings.json')] : []),
    ...(cwd ? [join(cwd, '.claude', 'settings.json'), join(cwd, '.claude', 'settings.local.json')] : []),
  ];
}

/**
 * Every settings key the user has set, and the first file that set it. A file
 * Claude Code cannot read sets nothing, there as here.
 */
function decidedKeys(env: NodeJS.ProcessEnv, cwd: string | undefined): Map<string, string> {
  const owners = new Map<string, string>();
  for (const path of userSettings(env, cwd)) {
    let settings: unknown;
    try {
      settings = JSON.parse(decodeUtf8(readFileSync(path)));
    } catch {
      continue;
    }
    if (typeof settings !== 'object' || settings === null) continue;
    for (const key of Object.keys(settings)) if (!owners.has(key)) owners.set(key, path);
  }
  return owners;
}

/**
 * The defaults this launch still stands for: the table, minus every row the
 * user's files or the caller's own `--settings` decide. A row stands down when
 * any of its keys is named, so a caller that names `attribution` decides the
 * whole attribution row. The caller's keys always win: only rows it has left
 * open are added.
 */
function standingDefaults(
  env: NodeJS.ProcessEnv,
  cwd: string | undefined,
  defaults: SessionDefault[],
  caller: Record<string, unknown>,
): Record<string, unknown> {
  const owners = decidedKeys(env, cwd);
  const settings: Record<string, unknown> = {};
  for (const { name, settings: fragment, decidedBy } of defaults) {
    const decided = decidedBy.map((key) => (Object.hasOwn(caller, key) ? 'the caller' : owners.get(key)))
      .find((by) => by !== undefined);
    if (decided) {
      log.claude.debug(`${name} is ${decided}'s to decide`);
      continue;
    }
    log.claude.debug(`${name}: this session's default`);
    Object.assign(settings, fragment);
  }
  return settings;
}

/**
 * The `--settings` words for this session: every default the user has left
 * absent, in one flag, and no words at all when they have decided them all.
 *
 * A launch given its own `--settings` does not get these words: launchStatement
 * adds the standing defaults to that one instead, since Claude Code keeps only
 * the last `--settings` and a second flag would replace it whole.
 */
export function settingsArguments(
  env: NodeJS.ProcessEnv = process.env,
  cwd: string | undefined = workingDirectory(),
  defaults: SessionDefault[] = SESSION_DEFAULTS,
): string[] {
  const settings = standingDefaults(env, cwd, defaults, {});
  if (!Object.keys(settings).length) return [];
  return ['--settings', shellQuote(JSON.stringify(settings))];
}

/**
 * The caller's `--settings`, as the launch spelled it: the last one before a
 * `--`, which is the one Claude Code obeys. A pair keeps its value at `index +
 * 1`; a joined one carries it in the same word.
 */
type CallerSettings = { index: number; value: string | undefined; joined: boolean };

function callerSettings(args: string[]): CallerSettings | undefined {
  let found: CallerSettings | undefined;
  for (let index = 0; index < args.length; index++) {
    const arg = args[index]!;
    if (arg === '--') break;
    if (arg === '--settings') {
      found = { index, value: args[index + 1], joined: false };
      // Its value is the next word, whatever it looks like: a `--settings`
      // there is the value of this one, not another flag.
      index++;
    } else if (arg.startsWith('--settings=')) {
      found = { index, value: arg.slice('--settings='.length), joined: true };
    }
  }
  return found;
}

/** Whether `value` is a settings object: a JSON object, not an array. */
function isSettings(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function parseSettings(text: string): Record<string, unknown> | undefined {
  try {
    const parsed: unknown = JSON.parse(text);
    return isSettings(parsed) ? parsed : undefined;
  } catch {
    return undefined;
  }
}

/** A caller's readable settings, and whether they came from a file. */
type CallerValue = { settings: Record<string, unknown>; file: boolean };

/**
 * The settings object a caller's `--settings` value names: inline JSON, or a
 * file holding one found from the launch directory. What Claude Code refuses —
 * bad JSON, an array, a missing file, no value — is not readable here either,
 * and is passed through untouched for Claude Code to refuse in its own words.
 */
function callerValue(value: string | undefined, cwd: string | undefined): CallerValue | undefined {
  if (value === undefined) return undefined;
  const inline = parseSettings(value);
  if (inline) return { settings: inline, file: false };
  try {
    const fromFile = parseSettings(decodeUtf8(readFileSync(resolve(cwd ?? '.', value))));
    return fromFile ? { settings: fromFile, file: true } : undefined;
  } catch {
    return undefined;
  }
}

/** The plugin words the launcher parses for this session, named in the statement. */
const PLUGIN_WORDS = '"${launch_plugins[@]}"';

/** The caller's arguments `[from, to)`, as the positions they still hold. */
function argumentSlice(from: number, to: number): string {
  if (from >= to) return '';
  return '"${@:' + String(from + 1) + ':' + String(to - from) + '}"';
}

/**
 * The settings value Claude Code is given: inline JSON as it was, or the path
 * of the composed copy when the caller's settings came from a file. A launch
 * with nowhere to keep that copy gives no value, and says so.
 */
function settingsValue(
  caller: CallerValue,
  standing: Record<string, unknown>,
  env: NodeJS.ProcessEnv,
): string | undefined {
  // The caller's keys always win, whatever a row's `decidedBy` names.
  const merged = { ...standing, ...caller.settings };
  if (!caller.file) return JSON.stringify(merged);
  // A file stays a file: the composed settings are kept by content under the
  // cache, so a secret the file holds never reaches the command line and a
  // file too large for one argument still starts. The label names what needs
  // the cache, so a bad XDG_CACHE_HOME is not reported under the plugins
  // variable this launch never set.
  const cache = cacheRootIfAny(env, 'claude --settings');
  if (cache === null) {
    log.claude.warn('no cache for the composed settings: XDG_CACHE_HOME and HOME are unset; '
      + "passing the launch's --settings as given, without this session's defaults");
    return undefined;
  }
  return writeAddressed(join(cache, 'claude', 'settings'), merged);
}

/**
 * One shell statement for this launch's arguments: the plugin words, then the
 * caller's arguments with its `--settings` value replaced when this session
 * still stands for a default the caller left open. The caller's arguments are
 * named by position and not quoted again; only the one settings value is. With
 * no caller flag the statement is the launcher's own flag first, as before, and
 * with nothing to add it is the caller's arguments untouched.
 *
 * The launcher parses its plugin words into an array named `launch_plugins` and
 * evaluates this statement.
 */
export function launchStatement(
  args: string[],
  env: NodeJS.ProcessEnv = process.env,
  cwd: string | undefined = workingDirectory(),
  defaults: SessionDefault[] = SESSION_DEFAULTS,
): string {
  const untouched = `set -- ${PLUGIN_WORDS} "$@"`;
  const flag = callerSettings(args);
  if (!flag) {
    const words = settingsArguments(env, cwd, defaults);
    return words.length ? `set -- ${words.join(' ')} ${PLUGIN_WORDS} "$@"` : untouched;
  }
  const caller = callerValue(flag.value, cwd);
  if (!caller) return untouched;
  const standing = standingDefaults(env, cwd, defaults, caller.settings);
  if (!Object.keys(standing).length) return untouched;
  const value = settingsValue(caller, standing, env);
  if (value === undefined) return untouched;
  // The caller's value stays where it was, in the spelling it used.
  const replaced = flag.joined
    ? shellQuote(`--settings=${value}`)
    : `--settings ${shellQuote(value)}`;
  return [
    'set --',
    PLUGIN_WORDS,
    argumentSlice(0, flag.index),
    replaced,
    argumentSlice(flag.index + (flag.joined ? 1 : 2), args.length),
  ].filter(Boolean).join(' ');
}

/** Claude Code has no command that lists its models: one is named with `--model`. */
export const models: ModelSource = { launch: { kind: 'flag', flag: '--model' }, list: null };

/**
 * At launch: the `--plugin-dir` arguments for every plugin, as shell words. A
 * plugin of a profile, or of the variable, is one more session-only plugin
 * directory.
 */
export const adapter: Adapter<Inputs, Inputs> = {
  translationInputs: ({ bash, env }) => ({ bash, env }),
  translate: (description, out, inputs, report) => writePlugin(description, out, inputs, report),
  launch: ({ plugins }) => plugins.map((plugin) => plugin.translation)
    .flatMap((dir) => ['--plugin-dir', shellQuote(dir)]).join(' '),
};

if (import.meta.main) {
  const [mode, ...args] = process.argv.slice(2);
  if (mode !== 'settings') throw new Error(`usage: claude.ts settings (not ${JSON.stringify(mode)})`);
  process.stdout.write(launchStatement(args) + '\n');
}
