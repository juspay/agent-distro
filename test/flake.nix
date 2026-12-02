{
  description = "Launcher integration tests for the one package, and for profiles read at launch";
  inputs = {
    agent-distro.url = "path:..";
    home-manager.url = "github:nix-community/home-manager";
    home-manager.inputs.nixpkgs.follows = "agent-distro/nixpkgs";
    nixpkgs.follows = "agent-distro/nixpkgs";
    # The Juspay profile's sources, for a test profile built from them and for
    # a fixture copy of its plugin.json read at launch.
    juspay-skills = { url = "github:juspay/skills"; flake = false; };
    kolu = { url = "github:juspay/kolu"; flake = false; };
  };
  outputs = { nixpkgs, agent-distro, home-manager, juspay-skills, kolu, ... }:
    let
      inherit (nixpkgs) lib;
      system = "x86_64-linux";
      pkgs = nixpkgs.legacyPackages.${system};
      # Kolu's plugin as kolu ships it: the repository root, a store path.
      koluPlugin = "${kolu}";
      # A team's profile as a repository would carry one: its skills, and the
      # LiteLLM gateway it points OMP and OpenCode at, written with `env` and
      # `settings`. test/support/gateway-fixture.py serves that gateway.
      gatewayProfile = {
        name = "gateway";
        description = "A team's skills, with the LiteLLM gateway it runs them on";
        plugins = [ juspay-skills koluPlugin ];
        packages = [ "mcp-nixos" ];
        env = {
          LITELLM_BASE_URL = "http://127.0.0.1:8080";
          LITELLM_API_KEY = { secret = true; hint = "Create a key at the team's dashboard"; };
        };
        settings = {
          omp.modelRoles = {
            default = "litellm/open-large";
            slow = "litellm/open-large";
            task = "litellm/open-large";
            smol = "litellm/open-fast";
          };
          opencode = {
            providers.litellm = {
              package = "@opencode/ai/providers/openai-compatible";
              settings.baseURL = "http://127.0.0.1:8080/v1";
            };
            model = "litellm/open-large";
            agents.title.model = "litellm/open-fast";
          };
        };
      };
      # The same profile with its plugins rebuilt to new store paths: what a
      # launch sees when a profile's own content changed.
      rebuilt = profile: profile // {
        plugins = map
          (plugin: pkgs.runCommand "updated-plugin" { } ''
            cp -r ${plugin} "$out"
            chmod u+w "$out"
            touch "$out/rebuild-marker"
          '')
          profile.plugins;
      };
      # Profiles are tested through the public builder and read from the store,
      # the way a caller pinning one reaches them.
      built = list: map (profile: agent-distro.lib.mkProfile { inherit system profile; }) list;
      suite = features: profiles: import ./lib.nix {
        inherit pkgs nixpkgs features koluPlugin;
        profiles = built profiles;
        updated = built (map rebuilt profiles);
      };
      # No profile at all, so kolu arrives only through AGENT_DISTRO_PLUGINS.
      plain = suite [ "koluLaunch" ] [ ];
      gateway = suite [ "plugins" "gateway" "kolu" ] [ gatewayProfile ];
      # Test-only: the plugin shapes the Agent Plugins spec allows beyond what
      # the real profiles happen to use.
      fixtures = suite [ "plugins" "spec" ] [ {
        name = "fixtures";
        description = "Agent Plugins test fixtures";
        plugins = [ ./fixtures/spec-plugin ./fixtures/mcp-only ./fixtures/my-skills ];
      } ];
      runtime = import "${agent-distro}/lib/runtime.nix" pkgs;
      named = profile: lib.mapAttrs' (check: lib.nameValuePair "${profile}-${check}");
    in
    {
      checks.${system} =
        named "plain" plain
        // named "gateway" gateway
        // named "fixtures" fixtures
        // lib.listToAttrs (lib.concatMap
          (harness:
            let directory = "${agent-distro}/harnesses/${harness}";
            in lib.optional (builtins.pathExists "${directory}/tests/check-adapter.ts") {
              name = "${harness}-adapter";
              value = pkgs.runCommand "${harness}-adapter-checks" { } ''
                ${runtime.node} ${directory}/tests/check-adapter.ts ${runtime.tree}/src ${directory}
                touch "$out"
              '';
            })
          (import "${agent-distro}/lib/discover-harnesses.nix").ordered)
        # A harness's Home Manager module, checked under the name the flake
        # exports it by, from `tests/<feature>.nix` beside the module.
        // lib.concatMapAttrs
          (exported: found:
            let check = "${agent-distro}/harnesses/${found.harness}/tests/${found.feature}.nix";
            in lib.optionalAttrs (builtins.pathExists check) {
              ${exported} = import check { inherit pkgs nixpkgs agent-distro home-manager; };
            })
          (import "${agent-distro}/lib/harness-modules.nix")
        // {
          # src/ against the root tsconfig.json: tsc with every strictness flag
          # a project compiling these sources may turn on, so its build cannot
          # fail on code that passed here. `@types/node` is the major of the
          # runtime's Node (lib/runtime.nix).
          typecheck =
            let npins = import "${agent-distro}/lib/npins";
            in pkgs.runCommand "typecheck-check" { } ''
              cp -r ${runtime.tree} work
              chmod -R u+w work
              cp ${agent-distro}/tsconfig.json work/
              # Copied, not linked: tsc follows a link to its store path, from
              # where `@types/node` would not find `undici-types`.
              mkdir work/node_modules/@types
              cp -r ${npins.types-node { inherit pkgs; }} work/node_modules/@types/node
              cp -r ${npins.undici-types { inherit pkgs; }} work/node_modules/undici-types
              ${pkgs.typescript}/bin/tsc -p work/tsconfig.json
              touch "$out"
            '';
          # The reader alone, without a VM: invalid manifests, skipped
          # components, and a failed build that names the field.
          reader = pkgs.runCommand "read-plugin-checks"
            {
              failed = pkgs.testers.testBuildFailure
                (runtime.readPlugin (pkgs.writeTextDir "plugin.json" ''{"name": "no-schema"}''));
            } ''
            ${runtime.node} ${./check-read-plugin.ts} ${runtime.tree}/src/plugin/read.ts
            grep -F '`$schema` is missing' "$failed/testBuildFailure.log"
            touch "$out"
          '';
          # AGENT_DISTRO_PLUGINS alone, without a VM: cache keys (a store
          # path as is, a checkout by what a translation reads), re-translation
          # after an edit, name-based precedence, the shell a launcher
          # evaluates (its `env` and the prompt for a secret), and the launches
          # that must fail.
          launch-plugins = pkgs.runCommand "launch-plugins-check" { } ''
            ${runtime.node} ${./check-launch-plugins.ts} ${runtime.tree}/src \
              ${./fixtures/my-skills} ${./fixtures}/my-skills ${../lib/prompt-secrets.nix}
            touch "$out"
          '';
          # The OpenCode launcher's own arguments, without a VM or the harness:
          # an interactive launch has to reach `--standalone`, since the shared
          # server would otherwise serve one launch's config to the next.
          # Built against a package that only prints what it was handed.
          opencode-standalone =
            let
              # The adapter takes its version from the package, as it does for
              # the real one; every harness is built against this stub's argv
              # printer, and only OpenCode's launcher is realized.
              argv = pkgs.writeShellScriptBin "opencode" ''printf '%s\n' "$*"'' // { version = "0"; };
              launcher = (agent-distro.lib.mkLaunchers {
                inherit pkgs;
                sources = _: _: argv;
              }).opencode;
            in
            pkgs.runCommand "opencode-standalone-check" { nativeBuildInputs = [ pkgs.bash ]; } ''
              export HOME="$TMPDIR/home"
              mkdir -p "$HOME" "$TMPDIR/project"
              opencode=${lib.getExe launcher}
              same() {
                expected=$1
                shift
                actual=$("$opencode" "$@")
                if [ "$actual" != "$expected" ]; then
                  echo "opencode $*: expected $(printf '%q' "$expected"), got $(printf '%q' "$actual")" >&2
                  exit 1
                fi
              }
              # An argument-free launch is a terminal session: the session
              # defaults have to reach the launcher for this to hold. Their
              # decisions themselves are in tests/check-adapter.ts.
              same '--standalone'
              same "--standalone $TMPDIR/project" "$TMPDIR/project"
              touch "$out"
            '';
          # The Claude launcher's arguments, without a VM or the harness: every
          # argument reaches Claude Code byte for byte, whether or not the
          # launch passes a `--settings` of its own; a settings file stays a
          # file, copied under the cache; and a plugin's words arrive as one
          # argument even when the cache path holds a space and a quote. Built
          # against a package that prints each argument separated by a NUL,
          # which no argument can hold.
          claude-arguments =
            let
              argv = pkgs.writeShellScriptBin "claude" ''printf '%s\0' "$@"'' // { version = "0"; };
              launcher = (agent-distro.lib.mkLaunchers {
                inherit pkgs;
                sources = _: _: argv;
              }).claude;
            in
            pkgs.runCommand "claude-arguments-check" { nativeBuildInputs = [ pkgs.bash ]; } ''
              export HOME="$TMPDIR/home" XDG_CACHE_HOME="$TMPDIR/ca che'q\"d"
              unset AI_PROFILE AGENT_DISTRO_PLUGINS
              mkdir -p "$HOME" "$XDG_CACHE_HOME" "$TMPDIR/project/.claude"
              cd "$TMPDIR/project"
              claude=${lib.getExe launcher}

              # What a launch settles when the user has decided none of it: the
              # shipped table (src/harness/claude.ts `SESSION_DEFAULTS`).
              defaults='{"attribution":{"commit":"","pr":""},"promptSuggestionEnabled":false}'
              composed='{"attribution":{"commit":"","pr":""},"promptSuggestionEnabled":false,"autoCompactEnabled":true}'

              # Arguments no quoting rule may touch: a space, both kinds of
              # quote, `$`, a backslash, a newline, a glob and an empty string.
              args=( 'a b' "single'quote" 'double"quote' '$HOME' 'back\slash' $'new\nline' '*' "" )

              call=()
              expect=()
              got=()
              replaced=
              check() {
                "$claude" "''${call[@]}" > "$TMPDIR/actual"
                mapfile -d "" got < "$TMPDIR/actual"
                for i in "''${!expect[@]}"; do
                  case "''${expect[i]}" in
                    PRODUCED)
                      expect[i]="''${got[i]-}"
                      replaced="''${expect[i]}" ;;
                    --settings=PRODUCED)
                      expect[i]="''${got[i]-}"
                      replaced="''${expect[i]#--settings=}" ;;
                  esac
                done
                printf '%s\0' "''${expect[@]}" > "$TMPDIR/expected"
                if ! cmp -s "$TMPDIR/expected" "$TMPDIR/actual"; then
                  echo "claude-arguments: $1" >&2
                  echo "expected:" >&2; od -An -c "$TMPDIR/expected" >&2
                  echo "actual:" >&2; od -An -c "$TMPDIR/actual" >&2
                  exit 1
                fi
              }

              # No flag of the caller's: the launcher's own settings lead, and
              # the caller's arguments arrive exactly as given, as before.
              call=( "''${args[@]}" )
              expect=( --settings "$defaults" "''${args[@]}" )
              check "no caller flag"

              # A readable settings of the caller's, in each spelling: one value
              # is composed, and every other argument is untouched.
              call=( "''${args[@]}" --settings '{"autoCompactEnabled":true}' "''${args[@]}" )
              expect=( "''${args[@]}" --settings "$composed" "''${args[@]}" )
              check "inline JSON, two words"

              call=( "''${args[@]}" '--settings={"autoCompactEnabled":true}' )
              expect=( "''${args[@]}" "--settings=$composed" )
              check "inline JSON, one word"

              # A settings file stays a file: the composed one is the launcher's
              # own, under the cache, and its path takes the value's place.
              printf '%s' '{"autoCompactEnabled":true}' > "$TMPDIR/mine.json"
              call=( "''${args[@]}" --settings "$TMPDIR/mine.json" )
              expect=( "''${args[@]}" --settings PRODUCED )
              check "a file"
              [ "$replaced" != "$TMPDIR/mine.json" ] || {
                echo "claude-arguments: the caller's own file was passed" >&2; exit 1; }
              [ -f "$replaced" ] || {
                echo "claude-arguments: no composed file: $replaced" >&2; exit 1; }
              case "$replaced" in
                "$XDG_CACHE_HOME"/agent-distro/claude/settings/*.json) ;;
                *) echo "claude-arguments: not under the cache: $replaced" >&2; exit 1 ;;
              esac
              [ "$(stat -c %a "$replaced")" = 600 ] || {
                echo "claude-arguments: the composed file is not readable only by its owner" >&2; exit 1; }
              grep -F '"attribution"' "$replaced" > /dev/null
              grep -F '"promptSuggestionEnabled": false' "$replaced" > /dev/null
              grep -F '"autoCompactEnabled": true' "$replaced" > /dev/null
              # The same content gives the same file, and the file is read once.
              settings_file=$replaced
              check "a file, again"
              [ "$replaced" = "$settings_file" ] || {
                echo "claude-arguments: the same settings gave two files" >&2; exit 1; }
              call=( "''${args[@]}" "--settings=$TMPDIR/mine.json" )
              expect=( "''${args[@]}" --settings=PRODUCED )
              check "a file, one word"
              [ "$replaced" = "$settings_file" ] || {
                echo "claude-arguments: the same settings gave two files" >&2; exit 1; }

              # A secret in the caller's file stays in the file, never on the
              # command line.
              secret='sk-made-up-for-this-test'
              printf '{"env":{"ANTHROPIC_AUTH_TOKEN":"%s"},"autoCompactEnabled":true}' "$secret" > "$TMPDIR/provider.json"
              call=( "''${args[@]}" --settings "$TMPDIR/provider.json" )
              expect=( "''${args[@]}" --settings PRODUCED )
              check "a file holding a secret"
              grep -F "$secret" "$replaced" > /dev/null
              for arg in "''${got[@]}"; do
                case "$arg" in
                  *"$secret"*) echo "claude-arguments: the secret is on the command line" >&2; exit 1 ;;
                esac
              done

              # A value Claude Code cannot read is left alone, and nothing is
              # added to it: the caller's arguments arrive exactly as given.
              call=( "''${args[@]}" --settings '{bad' "''${args[@]}" )
              expect=( "''${call[@]}" )
              check "unreadable settings"

              # No place for a cache: the caller's arguments arrive untouched,
              # and the launch says it cannot keep the composed settings.
              saved_home=$HOME saved_cache=$XDG_CACHE_HOME
              unset HOME XDG_CACHE_HOME
              call=( "''${args[@]}" --settings "$TMPDIR/mine.json" )
              expect=( "''${call[@]}" )
              check "no cache"
              export HOME=$saved_home XDG_CACHE_HOME=$saved_cache

              # Every row decided by the user's settings file: nothing is added,
              # with or without a settings of the caller's.
              printf '%s' "$defaults" > .claude/settings.json
              call=( "''${args[@]}" )
              expect=( "''${call[@]}" )
              check "every row decided"
              call=( "''${args[@]}" --settings '{"autoCompactEnabled":true}' )
              expect=( "''${call[@]}" )
              check "every row decided, with a caller's settings"
              rm .claude/settings.json

              # A plugin's words, with a cache directory whose name holds a
              # space and a quote: one `--plugin-dir` word, with and without a
              # settings of the caller's.
              mkdir -p "$TMPDIR/plugin/skills/hello"
              printf '%s' '{"$schema":"https://agent-plugins.org/schemas/1.0.0/plugin.schema.json","name":"hello"}' > "$TMPDIR/plugin/plugin.json"
              printf '%s\n' '---' 'name: hello' 'description: hello' '---' > "$TMPDIR/plugin/skills/hello/SKILL.md"
              export AGENT_DISTRO_PLUGINS="$TMPDIR/plugin"
              call=( "''${args[@]}" )
              expect=( --settings "$defaults" --plugin-dir PRODUCED "''${args[@]}" )
              check "a plugin's words, no caller flag"
              plugin=$replaced
              [ -d "$plugin" ] || {
                echo "claude-arguments: the plugin word is not one directory: $plugin" >&2; exit 1; }
              case "$plugin" in
                "$XDG_CACHE_HOME"/agent-distro/plugins/*) ;;
                *) echo "claude-arguments: the plugin word is not under the cache: $plugin" >&2; exit 1 ;;
              esac
              call=( "''${args[@]}" --settings '{"autoCompactEnabled":true}' )
              expect=( --plugin-dir "$plugin" "''${args[@]}" --settings "$composed" )
              check "a plugin's words, with a caller's settings"

              touch "$out"
            '';
          # The OMP launcher's setup-wizard rule, without a VM or OMP: a
          # non-empty `settings.omp` exports `OMP_SKIP_SETUP`, a profile that
          # says nothing leaves it unset, and the user's own value survives.
          # Built against a package that only prints the variable it was handed.
          omp-skip-setup =
            let
              argv = pkgs.writeShellScriptBin "omp" ''
                printf '%s' "''${OMP_SKIP_SETUP-unset}"
              '' // { version = "0"; };
              launcher = (agent-distro.lib.mkLaunchers {
                inherit pkgs;
                sources = _: _: argv;
              }).omp;
            in
            pkgs.runCommand "omp-skip-setup-check" { nativeBuildInputs = [ pkgs.bash ]; } ''
              export HOME="$TMPDIR/home" XDG_CACHE_HOME="$TMPDIR/cache"
              mkdir -p "$HOME" "$XDG_CACHE_HOME"
              omp=${lib.getExe launcher}
              # A profile handed over as the picker hands one, with the settings
              # section its extension carries (src/plugin/launch.ts).
              resolved() { printf '{"name":"%s","description":"d","source":"variable","origin":"/%s","plugins":[],"env":{},"settings":%s,"paths":[]}' "$1" "$1" "$2"; }
              configured=$(resolved configured '{"omp":{"modelRoles":{"default":"litellm/large"}}}')
              silent=$(resolved silent '{}')
              empty=$(resolved empty '{"omp":{}}')
              same() {
                expected=$1
                shift
                actual=$("$@")
                if [ "$actual" != "$expected" ]; then
                  echo "OMP_SKIP_SETUP: expected '$expected', got '$actual'" >&2
                  exit 1
                fi
              }
              same 1 env AGENT_DISTRO_PROFILE="$configured" "$omp"
              same unset env AGENT_DISTRO_PROFILE="$silent" "$omp"
              # An empty `settings.omp` configured nothing: no wizard skip.
              same unset env AGENT_DISTRO_PROFILE="$empty" "$omp"
              same keep env AGENT_DISTRO_PROFILE="$configured" OMP_SKIP_SETUP=keep "$omp"
              touch "$out"
            '';
          # The Antigravity CLI launcher's placement, without a VM or agy, in
          # a throwaway home: a launch places its plugins where agy reads them,
          # the next takes them back, a run that only lists models changes
          # nothing there, a short run leaves what a running session uses, and
          # a launch waits for another's lock rather than placing alongside
          # it. Built against a package that only prints its arguments, or,
          # given `session`, stays running as an interactive agy would.
          agy-launch =
            let
              argv = pkgs.writeShellScriptBin "agy" ''
                if [ "''${1:-}" = session ]; then exec sleep 60; fi
                printf '%s\n' "$*"
              '' // { version = "0"; };
              launcher = (agent-distro.lib.mkLaunchers {
                inherit pkgs;
                sources = _: _: argv;
              }).agy;
            in
            pkgs.runCommand "agy-launch-check" { nativeBuildInputs = [ pkgs.bash pkgs.flock ]; } ''
              export HOME="$TMPDIR/home" XDG_CACHE_HOME="$TMPDIR/cache" XDG_STATE_HOME="$TMPDIR/state"
              mkdir -p "$HOME" "$TMPDIR/project"
              cd "$TMPDIR/project"
              agy=${lib.getExe launcher}
              plugins="$HOME/.gemini/config/plugins"
              fixture=${./fixtures/launch-plugin}
              # Wait up to 30 seconds for a path to appear, or fail naming it.
              await() { for _ in $(seq 300); do [ -e "$1" ] || [ -L "$1" ] && return 0; sleep 0.1; done; fail "$2"; }
              fail() { echo "agy-launch: $*" >&2; exit 1; }

              # Listing models leaves ~/.gemini/config as it is, plugins or not.
              AGENT_DISTRO_PLUGINS=$fixture "$agy" models >/dev/null
              [ ! -e "$HOME/.gemini" ] || fail "a models run wrote $(find "$HOME/.gemini")"

              AGENT_DISTRO_PLUGINS=$fixture "$agy" --version >/dev/null
              [ -f "$plugins/launch-fixture/skills/launched/SKILL.md" ] || fail "the fixture was not placed"
              [ -L "$plugins/launch-fixture" ] || fail "the fixture is not a link"
              AGENT_DISTRO_PLUGINS=$fixture "$agy" models >/dev/null
              [ -L "$plugins/launch-fixture" ] || fail "a models run took the fixture back"
              "$agy" --version >/dev/null
              [ ! -e "$plugins/launch-fixture" ] || fail "the next launch did not take the fixture back"

              # A short run (`agy --version`, `agy plugin list`) places and takes
              # back as any launch does, but never what a running session uses.
              AGENT_DISTRO_PLUGINS=$fixture "$agy" session &
              session=$!
              await "$plugins/launch-fixture" "the running session never placed its entry"
              "$agy" --version >/dev/null
              "$agy" plugin list --json >/dev/null
              [ -L "$plugins/launch-fixture" ] || fail "a short run took back what a running session uses"
              kill "$session"
              wait "$session" || true
              "$agy" --version >/dev/null
              [ ! -e "$plugins/launch-fixture" ] || fail "the session's entry outlived it"

              # A launch waits while another holds the lock, then places its
              # own. The lock is the home's, whatever XDG_STATE_HOME says. The
              # holder marks when it lets go, so a launch that did not wait
              # returns before the mark exists.
              lock="$HOME/.local/state/agent-distro/agy-launches/lock"
              flock "$lock" bash -c 'touch "$TMPDIR/held"; sleep 2; touch "$TMPDIR/released"' &
              await "$TMPDIR/held" "the lock holder never started"
              AGENT_DISTRO_PLUGINS=$fixture "$agy" --version >/dev/null
              [ -e "$TMPDIR/released" ] || fail "the launch did not wait for the lock"
              wait
              [ -L "$plugins/launch-fixture" ] || fail "the fixture was not placed after the wait"
              touch "$out"
            '';
          # `--list --json` alone, without a VM: its type, the picker's menu
          # with the profile in effect, `--list`, and versions stripped of `+`
          # suffixes.
          list-json = pkgs.runCommand "list-json-check" { } ''
            ${runtime.node} ${./check-list-json.ts} ${runtime.tree}/src \
              ${lib.getExe agent-distro.packages.${system}.default} \
              ${agent-distro.packages.${system}.default}
            touch "$out"
          '';
          # `--models <harness>` without a VM: `unlisted` from the package for
          # the harnesses with no list command, each list command read through
          # a stand-in launcher, a failed one failing the command, and the
          # answer's type.
          models = pkgs.runCommand "models-check" { } ''
            ${runtime.node} ${./check-models.ts} ${runtime.tree}/src \
              ${lib.getExe agent-distro.packages.${system}.default}
            touch "$out"
          '';
          # Launchers name nixpkgs by a locked reference, fetched only for a
          # profile with packages (lib/nixpkgs-reference.nix): the package does
          # not hold its source.
          nixpkgs-reference = pkgs.runCommand "nixpkgs-reference-check"
            { closure = pkgs.closureInfo { rootPaths = [ agent-distro.packages.${system}.default ]; }; } ''
            source=${lib.escapeShellArg (builtins.unsafeDiscardStringContext nixpkgs.outPath)}
            if grep -qxF "$source" "$closure/store-paths"; then
              echo "the package's closure holds the nixpkgs source $source" >&2
              exit 1
            fi
            # The reference instead.
            grep -q '"nixpkgs":"github:NixOS/nixpkgs/' ${agent-distro.packages.${system}.default.passthru.infoFile}
            touch "$out"
          '';
          # The profile in effect without a VM: discovery, the stack and how
          # it composes, references, the evaluation cache and the no-compile policy, with a
          # fake nix.
          profile-resolve = pkgs.runCommand "profile-resolve-check" { } ''
            export HOME="$TMPDIR"
            ${runtime.node} ${./check-profile.ts} ${runtime.tree}/src ${agent-distro}/doc/agent-distro.schema.json
            touch "$out"
          '';
          # `check-profile` without a VM: one line per package, every package
          # reported, and the exit status, with a fake nix.
          check-check-profile = pkgs.runCommand "check-check-profile-check" { } ''
            export HOME="$TMPDIR"
            ${runtime.node} ${./check-check-profile.ts} ${runtime.tree}/src
            touch "$out"
          '';
          # Profiles read at launch, in a VM: paths and git+file: references,
          # discovery from a nested directory, precedence, the refusal of a
          # package the binary cache lacks, an `agent-distro.nix` refused, and
          # the Juspay profile's `plugin.json` read at launch, the way a profile
          # repository carries one.
          profiles = pkgs.testers.runNixOSTest (import ./test-profiles.nix {
            inherit pkgs agent-distro nixpkgs juspay-skills koluPlugin;
          });
          # The picker's widths, truncation and layout, without a terminal.
          picker-layout = pkgs.runCommand "picker-layout-check" { } ''
            ${runtime.node} ${./check-picker-layout.ts} ${runtime.tree}/src
            touch "$out"
          '';
          # The picker's auth probes, on fixture homes and stores.
          picker-auth = pkgs.runCommand "picker-auth-check" { } ''
            ${runtime.node} ${./check-picker-auth.ts} ${runtime.tree}/src
            touch "$out"
          '';
          # src/log.ts alone: the line format, levels, the journal prefix,
          # escaping, tags and `slow`.
          log = pkgs.runCommand "log-check" { } ''
            ${runtime.node} ${./check-log.ts} ${runtime.tree}/src
            touch "$out"
          '';
          # Stdout stays a protocol channel at AGENT_DISTRO_LOG=trace: the
          # launch's shell, `--list --json`, model discovery's path and
          # `--progress` JSON still parse.
          log-stdout = pkgs.runCommand "log-stdout-check" { } ''
            ${runtime.node} ${./check-log-stdout.ts} ${runtime.tree}/src ${./fixtures/my-skills}
            touch "$out"
          '';
          # The bytes a `--progress` run reports, from the internal-json stderr
          # of a real `nix build` captured on a CI machine.
          update-progress = pkgs.runCommand "update-progress-check" { } ''
            ${runtime.node} ${./check-update-progress.ts} ${runtime.tree}/src ${./fixtures/internal-json.log}
            touch "$out"
          '';
          update-schedule = import ./test-update-schedule.nix {
            inherit pkgs nixpkgs agent-distro home-manager;
          };
          lib-exports = import ./test-lib-exports.nix {
            inherit pkgs nixpkgs agent-distro home-manager;
          };
          auto-update = pkgs.testers.runNixOSTest (import ./test-auto-update.nix {
            inherit pkgs agent-distro home-manager;
          });
          # The update that takes the published content-addressed package
          # instead of skipping, in a VM as an untrusted user.
          ca-update = pkgs.testers.runNixOSTest (import ./test-ca-update.nix {
            inherit pkgs agent-distro;
          });
          discovery = import ./test-discovery.nix { inherit pkgs agent-distro nixpkgs; };
          packages = import ./test-packages.nix {
            inherit pkgs;
            mkLaunchers = agent-distro.lib.mkLaunchers;
          };
          # `mkProfile`'s output, without a VM or a launch.
          mk-profile = import ./test-mk-profile.nix {
            inherit pkgs agent-distro;
            mkProfile = agent-distro.lib.mkProfile;
          };
        };
    };
}
