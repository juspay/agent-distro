/**
 * Write one plugin as an Agent Plugins directory whose stdio servers run
 * through generated launchers.
 *
 * Usage: node write-spec-plugin.ts OUT ARGS_JSON
 *
 * ARGS_JSON is `{ bash, env, description }`, as the adapters' own CLIs take it.
 * This is the build-time half of what the OMP and Codex adapters translate at
 * launch: a plugin compiled into a distribution is materialized the same way,
 * so a built-in plugin's servers run in the launch directory too.
 */
import { readFileSync } from 'node:fs';
import { log } from '../log.ts';
import { readDescription, writeSpecPlugin } from './resources.ts';
import { argument } from '../util.ts';

if (import.meta.main) {
  const argv = process.argv.slice(2);
  const out = argument(argv, 0, 'OUT');
  const argsPath = argument(argv, 1, 'ARGS_JSON');
  const args: { bash: string; env: string; description: string } = JSON.parse(readFileSync(argsPath, 'utf8'));
  const description = readDescription(args.description);
  writeSpecPlugin(description, out, args, (message) => log.plugin.warn(`${description.root}: ${message}`));
}
