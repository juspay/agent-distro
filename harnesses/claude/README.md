# Claude Code

Writes each plugin as a self-contained Claude Code plugin
root, passed with `--plugin-dir` for that session: its manifest, its
discovered skills, and a `.mcp.json`. Each stdio MCP server runs through a
generated launcher that provides `PLUGIN_ROOT`, `PLUGIN_DATA`, placeholder
expansion and the working directory (doc/index.md, "Working directory").
Extra user plugins compose with them; no persistent installation is needed.

A plugin on `AGENT_DISTRO_PLUGINS` is written the same way into the cache and
added as one more `--plugin-dir`; one named like a plugin of a profile in
effect takes its place. Like the profile's, it lasts only for the session. A
profile read at launch (a `plugin.json`) is written the same way, its
plugins ahead of the variable's.

Each launch also hands Claude Code the settings it settles for that session
and the user has not settled themselves, as one `--settings`: the table in
src/harness/claude.ts, a row per setting:

- attribution: empty text, so the commits and pull request descriptions a
  session writes carry none of Claude Code's own. Its keys are `attribution`
  and the deprecated `includeCoAuthoredBy`.
- prompt suggestions: `promptSuggestionEnabled: false`, so no greyed-out
  guess at your next prompt appears in the input box. Each guess is one more
  billed request over the whole conversation. Set
  `"promptSuggestionEnabled": true` in a settings file, or export
  `CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION=true`, to have them back. The
  **Prompt suggestions** toggle in `/config` lasts one session: turning it on
  removes the key from your settings instead of writing `true`.

A row stands down, on its own, when a settings file of the user's names any of
its keys — their own file, or the launch directory's project or local one — or
when the launch's own `--settings` names one of them. Every row decided means
the launcher adds nothing.

Claude Code keeps only the last `--settings` it is given, so the launcher never
sends a second one. A launch that was given its own — `--settings <value>` or
`--settings=<value>`, the last one before a `--` — keeps it where it is. Inline
JSON has this session's standing settings added under the keys it did not name,
and is passed again whole. A file stays a file: it is read once, at launch, and
the standing settings are added to a copy kept by content under
`${XDG_CACHE_HOME:-~/.cache}/agent-distro/claude/settings`, readable only by
its owner; that path takes the file's place, so a secret the file holds never
reaches the command line. A launch with no cache to keep the copy passes the
caller's arguments untouched and says so. The caller's keys always win, so
naming `attribution` or `includeCoAuthoredBy` there decides the whole
attribution row, exactly as a settings file does. A value Claude Code cannot
read — bad JSON, an array, a missing file, no value — is passed through
untouched and nothing is added: Claude Code refuses it in its own words.

The npins branch pin tracks `sadjow/claude-code-nix`. Its standalone binary
packaging recipe is called with the distribution's shared nixpkgs, which allows
unfree packages, rather than the packaging repo's own pin.
