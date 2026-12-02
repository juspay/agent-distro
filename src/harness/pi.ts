/**
 * Pi's plugin protocol: resources go into its user JSON files, never global CLI
 * options, because Pi's subcommands reject prepended flags.
 *
 * Usage: node pi.ts write-config OUT
 *        node pi.ts merge-state --check|--merge AGENT_DIR FRAGMENT_JSON
 *
 * write-config writes the config a launch merges into. merge-state runs at
 * launch: ours replace ours, user entries stay untouched, and invalid JSON
 * aborts before any write. --check stages every write without replacing a file
 * and exits 2 when the directory cannot be written.
 *
 * AGENT_DISTRO_PLUGINS reaches Pi the same way: src/plugin/launch.ts uses
 * `adapter` to write a fragment with the variable's plugins, and merge-state
 * records what that launch added in RECORD, beside Pi's files. The next merge
 * removes whatever is still as recorded, so they last one launch.
 */
import { chmodSync, existsSync, mkdirSync, readFileSync, renameSync, rmSync, statSync, writeFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { isDeepStrictEqual } from 'node:util';
import { log } from '../log.ts';
import { LaunchError, readCached, writeAddressed, VARIABLE, type Adapter, type Report } from '../plugin/launch.ts';
import type { ModelSource } from '../models.ts';
import type { Description } from '../plugin/read.ts';
import { copySkills, launchable, writeLauncher } from '../plugin/resources.ts';
import { argument, isSystemError, realpath, writeTemporary } from '../util.ts';

type Servers = Record<string, Record<string, unknown>>;
/**
 * What merge-state applies. `launch` names the parts that come from
 * AGENT_DISTRO_PLUGINS, so the next merge can take them back.
 */
type Fragment = {
  skills: string[];
  mcpServers: Servers;
  launch?: { skills: string[]; mcpServers: string[] };
};
type JsonObject = Record<string, any>;
type Inputs = { bash: string; env: string };
/** What the last launch-time merge added, so the next one can take it back. */
type LaunchRecord = { skills: string[]; mcpServers: Servers };

export const RECORD = '.agent-distro-launch.json';

class Invalid extends Error {}

const isObject = (value: unknown): value is JsonObject =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

/** One plugin's skill directory and servers, materialized under `out`. */
export function pluginFragment(description: Description, out: string, { bash, env }: Inputs, report: Report) {
  const skills = copySkills(description, join(out, 'skills', description.manifest.name));
  const servers: Servers = {};
  Object.entries(description.mcpServers).forEach(([name, server], index) => {
    let reason: string | null = null;
    if (server.type === 'sse') {
      reason = 'Pi does not support SSE';
    } else if (server.type === 'stdio') {
      if (!launchable(description, server)) {
        reason = 'Pi adapter cannot launch a command containing "="';
      } else {
        servers[name] = { command: writeLauncher(description, name, server, out, index, bash, env) };
      }
    } else {
      servers[name] = { url: server.url, headers: server.headers };
    }
    if (reason) report(`mcp.json: server ${JSON.stringify(name)} skipped, ${reason}`);
  });
  return { skills: skills ? [skills] : [], mcpServers: servers };
}

const isFragment = (value: unknown): value is Fragment => isObject(value)
  && Array.isArray(value.skills) && value.skills.every((s: unknown) => typeof s === 'string') && isObject(value.mcpServers);

/** Fail on a server name two plugins declare. */
function claim(owners: Record<string, string>, description: Description, Failure: new (message: string) => Error) {
  const plugin = description.manifest.name;
  for (const name of Object.keys(description.mcpServers)) {
    if (Object.hasOwn(owners, name)) {
      throw new Failure(`MCP server ${JSON.stringify(name)} is declared by both `
        + `plugins ${JSON.stringify(owners[name])} and ${JSON.stringify(plugin)}`);
    }
    owners[name] = plugin;
  }
}

export function writeConfig(out: string) {
  mkdirSync(out, { recursive: true });
  // No profile contributes to the build any more: this is the shape a launch
  // merges the profiles' plugins into (`adapter.launch`), so both start empty.
  writeFileSync(join(out, 'config.json'), JSON.stringify({ skills: [], mcpServers: {} }, null, 2));
}

function readObject(path: string): JsonObject {
  const data = existsSync(path) ? JSON.parse(readFileSync(path, 'utf8')) : {};
  if (!isObject(data)) throw new Invalid(`${path} must contain a JSON object`);
  return data;
}

function readRecord(path: string): LaunchRecord {
  const record = readObject(path);
  const skills = record.skills ?? [];
  const servers = record.mcpServers ?? {};
  if (!Array.isArray(skills) || skills.some((s) => typeof s !== 'string') || !isObject(servers)) {
    throw new Invalid(`${path} is not a launch record`);
  }
  return { skills, mcpServers: servers };
}

type Changes = { writes: Map<string, JsonObject>; remove: string | null };
/** Pi's own files a merge edits: `<name>.json` in its agent directory. */
type PiFile = 'mcp' | 'settings';

/** The files to write or remove; none of them touched yet. */
function prepare(directory: string, fragment: Fragment): Changes {
  const names: PiFile[] = ['mcp', 'settings'];
  const paths: Record<PiFile, string> = {
    mcp: realpath(join(directory, 'mcp.json')), settings: realpath(join(directory, 'settings.json')),
  };
  // Validate every input before any write, including files another merge owns.
  const original: Record<PiFile, JsonObject> = { mcp: readObject(paths.mcp), settings: readObject(paths.settings) };
  // Resolved only when it is there: `realpath` on a path that does not exist
  // yet is what `--check` would fail on, and a home Pi cannot write must skip
  // the merge rather than fail the launch.
  const at = join(directory, RECORD);
  const recordPath = existsSync(at) ? realpath(at) : at;
  const previous = readRecord(recordPath);
  const data = structuredClone(original);
  const servers = Object.hasOwn(data.mcp, 'mcpServers') ? data.mcp.mcpServers : {};
  if (!isObject(servers)) throw new Invalid('mcpServers must be a JSON object');
  // Take back what the last launch added and what it displaced, unless the
  // user has changed it since; the fragment puts back what is still wanted.
  const remaining = { ...servers };
  const undo = { ...previous.mcpServers };
  for (const [name, entry] of Object.entries(undo)) {
    if (isDeepStrictEqual(remaining[name], entry)) delete remaining[name];
  }
  const merged = { ...remaining, ...fragment.mcpServers };
  if (!isDeepStrictEqual(merged, servers)) data.mcp.mcpServers = merged;
  const skills = Object.hasOwn(data.settings, 'skills') ? data.settings.skills : [];
  if (!Array.isArray(skills) || skills.some((s) => typeof s !== 'string')) {
    throw new Invalid('skills must be an array of paths');
  }
  // Stale resource recognition relies on the pi-config derivation name.
  const refreshed = [
    ...skills.filter((s: string) => !s.includes('-pi-config/skills/') && !previous.skills.includes(s)),
    ...fragment.skills,
  ];
  if (!isDeepStrictEqual(refreshed, skills)) data.settings.skills = refreshed;
  // Thinking blocks are transcript content, not the thinking-level indicator.
  // Absent by default; a user's explicit value, including `false`, survives.
  if (!Object.hasOwn(data.settings, 'hideThinkingBlock')) data.settings.hideThinkingBlock = true;
  const writes = new Map(names.filter((name) => !isDeepStrictEqual(data[name], original[name]))
    .map((name): [string, JsonObject] => [paths[name], data[name]]));
  const launch = fragment.launch;
  // The record takes back everything this launch put in Pi's files, so the next
  // merge can rebuild them from its own fragment without doubling anything; it
  // is removed when there is nothing to take back, as it always was. (Main
  // caught the profile's build-time skills with a `-pi-config` path filter;
  // a launch-time translation lives in the cache, so completeness is the
  // record's job now.)
  const record: LaunchRecord = {
    skills: fragment.skills,
    mcpServers: fragment.mcpServers,
  };
  const empty = !record.skills.length && !Object.keys(record.mcpServers).length;
  let remove: string | null = null;
  if (empty) {
    if (existsSync(recordPath)) remove = recordPath;
  } else if (!isDeepStrictEqual(record, previous) || !existsSync(recordPath)) {
    writes.set(recordPath, record);
  }
  return { writes, remove };
}

export function mergeState(mode: string, directory: string, fragmentPath: string) {
  const fragment: Fragment = JSON.parse(readFileSync(fragmentPath, 'utf8'));
  const { writes, remove } = prepare(directory, fragment);
  const staged: [string, string][] = [];
  try {
    for (const [path, data] of writes) {
      mkdirSync(dirname(path), { recursive: true });
      const temporary = writeTemporary(dirname(path), '.pi-', JSON.stringify(data, null, 2) + '\n');
      staged.push([temporary, path]);
      chmodSync(temporary, existsSync(path) ? statSync(path).mode & 0o7777 : 0o600);
    }
    if (mode !== '--check') {
      for (const [temporary, path] of staged) renameSync(temporary, path);
      if (remove) rmSync(remove);
    }
  } finally {
    for (const [temporary] of staged) rmSync(temporary, { force: true });
  }
}

type LaunchArgs = Inputs & { config: string };

/** What `pi --list-models` prints when it has none, before its login help. */
const NO_MODELS = 'No models available.';

/**
 * `pi --list-models`: a table whose first two columns are the provider and the
 * id, which `--model` takes as `provider/id`.
 */
export const models: ModelSource = {
  launch: { kind: 'flag', flag: '--model' },
  list: {
    args: ['--list-models'],
    read: (stdout) => {
      if (stdout.startsWith(NO_MODELS)) return [];
      const [header, ...rows] = stdout.split('\n').filter((line) => line.trim());
      if (!/^provider\s+model\s/.test(header ?? '')) {
        throw new Error(`${JSON.stringify(header ?? '')}, not its table header`);
      }
      return rows.map((row) => {
        const [provider, id] = row.trim().split(/\s+/);
        return `${provider}/${id}`;
      });
    },
  },
};

/**
 * At launch: the profile's fragment with every plugin merged into it, written
 * to the cache by content. Prints its path, which the launcher hands
 * merge-state in place of the profile's.
 */
export const adapter: Adapter<LaunchArgs, Inputs> = {
  translationInputs: ({ bash, env }) => ({ bash, env }),
  translate: (description, out, inputs, report) =>
    writeFileSync(join(out, 'fragment.json'), JSON.stringify(pluginFragment(description, out, inputs, report))),
  launch: ({ args, plugins, cache }) => {
    if (!plugins.length) return join(args.config, 'config.json');
    // Pi reads plugins only from its agent directory, which needs a home: with
    // neither HOME nor PI_CODING_AGENT_DIR there is nothing to merge into, so
    // the plugins are skipped — said so, as the launcher's own no-home branch
    // says it — and the harness starts without them rather than not at all.
    if (!process.env.PI_CODING_AGENT_DIR && !process.env.HOME) {
      log.pi.warn('HOME and PI_CODING_AGENT_DIR are unset; skipping plugin merges');
      return join(args.config, 'config.json');
    }
    const base: Fragment = JSON.parse(readFileSync(join(args.config, 'config.json'), 'utf8'));
    const owners: Record<string, string> = {};
    // What the merge writes (every plugin's skills) and what the record keeps
    // (only the variable's): a profile's plugins are the launch's own state and
    // come back with the profile, so recording them would make the next merge
    // take them away.
    const merge = { skills: [] as string[], mcpServers: [] as string[] };
    const launch = { skills: [] as string[], mcpServers: [] as string[] };
    for (const plugin of plugins) {
      claim(owners, plugin.description, LaunchError);
      const fragment = readCached(join(plugin.translation, 'fragment.json'), isFragment);
      merge.skills.push(...fragment.skills);
      merge.mcpServers.push(...Object.keys(fragment.mcpServers));
      if (plugin.from === VARIABLE) {
        launch.skills.push(...fragment.skills);
        launch.mcpServers.push(...Object.keys(fragment.mcpServers));
      }
      Object.assign(base.mcpServers, fragment.mcpServers);
    }
    const fragment: Fragment = {
      skills: [...base.skills, ...merge.skills], mcpServers: base.mcpServers, launch,
    };
    return writeAddressed(join(cache!, 'pi', 'launch'), fragment);
  },
};

function run(argv: string[]): number {
  const [command, ...rest] = argv;
  if (command === 'write-config') {
    writeConfig(argument(rest, 0, 'OUT'));
    return 0;
  }
  if (command !== 'merge-state') throw new Error(`unknown command: ${command}`);
  const mode = argument(rest, 0, '--check|--merge');
  const directory = argument(rest, 1, 'AGENT_DIR');
  const fragment = argument(rest, 2, 'FRAGMENT_JSON');
  try {
    mergeState(mode, directory, fragment);
  } catch (error) {
    if (isSystemError(error)) {
      log.pi.warn(`cannot merge user configuration: ${error.message}`);
      return mode === '--check' ? 2 : 0;
    }
    log.pi.error(`invalid configuration; no files changed: ${(error as Error).message}`);
    return 1;
  }
  return 0;
}

if (import.meta.main) process.exitCode = run(process.argv.slice(2));
