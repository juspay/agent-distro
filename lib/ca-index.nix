# Where CI publishes what it built, and the index that names it: the package
# content-addressed for the systems that can run one (a `ca` beside the signed
# `ia`), the signed package alone for macOS, where rewriting a Mach-O leaves a
# signature arm64 refuses to exec. `rawBase` is what the updater — and any
# other consumer, kolu among them, which reads it from `lib` rather than
# hardcoding one — fetches `<rev>/<system>/default.json` from: the one package,
# under the flake attribute the index names it by (src/update/ca-index.ts
# `ATTRIBUTE`).
#
# CI writes one entry per harness launcher beside it, the same `{ rev, ia,
# ca? }` shape under the flake's own name — `agy`, `claude`, `codex`, `omp`,
# `opencode`, `pi` (`packages.<system>.<name>`) — so a consumer that installs
# one agent asks for it by the name it knows. The updater reads `default.json`
# alone.
#
# CI publishes to `branch` through kolu's shared publisher (the
# `publish-closure` action, juspay/kolu#2294), which is handed
# `binary-cache.json` — the declaration this repository checks in, because the
# job that publishes has no Nix until the action installs its own. That file
# names this index and the cache the package goes to, and
# .github/scripts/check-cache-config.py keeps it equal to this file and to
# lib/cache.nix, the way flake.nix's `nixConfig` repeats lib/cache.nix's URL and
# key.
#
# The publisher only adds entries. keep.yml removes the ones whose build the
# cache no longer has, daily, and pins the revisions kept-builds.json keeps
# (.github/scripts/kept-builds.py reads this index's branch and repo from the
# same binary-cache.json): an entry here is one a consumer can fetch, to within
# a day — a build that left since the last sweep is named until the next.
let
  repo = "juspay/agent-distro";
  branch = "ca-index";
in
{
  inherit repo branch;
  rawBase = "https://raw.githubusercontent.com/${repo}/${branch}";
}
