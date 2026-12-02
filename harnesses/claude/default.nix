# Claude's plugin layout and CLI are local to this adapter. Shared sources stay
# portable; no provider initialization or persistent plugin install is needed.
{ pkgs, name, package, launchPlugins }:
let
  inherit (pkgs) lib writeShellApplication;
  claude = package;
  runtime = import ../../lib/runtime.nix pkgs;
in
writeShellApplication {
  inherit name;
  derivationArgs.version = claude.version;
  text = ''
    # The profiles in effect, their env and packages, and every plugin's
    # launch-time translation.
    ${launchPlugins { }}
    # The plugin words, parsed once into an array: they are shell words with
    # their own quotes, so only `eval` can read them.
    eval "launch_plugins=($launched)"
    # The arguments Claude Code gets. The module decides which of this
    # session's defaults still stand (src/harness/claude.ts `SESSION_DEFAULTS`)
    # and prints one statement naming the caller's arguments by position, so
    # none of them is quoted again: with no `--settings` of the caller's it
    # leads with ours, as before; with one it adds what still stands to that
    # one, wherever it is, and never sends a second. Captured before the eval,
    # so a module that fails stops the launch rather than handing an empty
    # text to `eval` (as lib/runtime.nix does).
    settings=$(${runtime.script "harness/claude.ts"} settings "$@")
    eval "$settings"
    exec ${lib.getExe claude} "$@"
  '';
}
