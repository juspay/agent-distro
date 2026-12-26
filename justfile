# List available targets
default:
    @just --list

# Run the wrapper integration tests (NixOS VMs; Linux with KVM).
[linux]
[metadata("odu:shard=8")]
test:
    #!/usr/bin/env bash
    # Sharded by odu: each lane builds its own slice of the checks; see the CI
    # section below.
    set -euo pipefail
    cd test
    # Cap how many VMs run at once — a `nix flake check` left to itself boots
    # one per check and each wants gigabytes. A shard gets a lane host to
    # itself, so the cap is per shard. Raise VM_JOBS on a bigger box.
    max_jobs={{ env('VM_JOBS', '4') }}
    index=${ODU_SHARD_INDEX-}
    total=${ODU_SHARD_TOTAL-}
    if [ -z "$index" ] && [ -z "$total" ]; then
      exec nix flake check -L --max-jobs "$max_jobs"
    fi
    if ! { [[ "$index" =~ ^(0|[1-9][0-9]*)$ ]] && [[ "$total" =~ ^[1-9][0-9]*$ ]] && [ "$index" -lt "$total" ]; }; then
      echo "test: ODU_SHARD_INDEX='$index' ODU_SHARD_TOTAL='$total' is not a shard pair (index must be 0…total-1)" >&2
      exit 2
    fi
    # The check list is read from the flake, so a new check needs no edit here;
    # `--apply` keeps the selection to pure builtins, since a lane host has no
    # jq. The position is the index in `builtins.attrNames`, so the shards
    # partition the list however it is ordered.
    select=$(cat <<EOF
    checks: let
      index = $index;
      total = $total;
      names = builtins.attrNames checks;
    in builtins.concatStringsSep " " (map (i: ".#checks.x86_64-linux." + builtins.elemAt names i)
      (builtins.filter (i: i - (i / total) * total == index)
        (builtins.genList (i: i) (builtins.length names))))
    EOF
    )
    picked=$(nix eval --raw .#checks.x86_64-linux --apply "$select")
    if [ -z "$picked" ]; then
      echo "test: shard $index/$total of the checks is empty"
      exit 0
    fi
    echo "test: shard $index/$total: $picked"
    exec nix build -L --no-link --max-jobs "$max_jobs" $picked

# Build a fresh template against this checkout and a tiny local plugin
[linux]
[macos]
test-template:
    bash test/template.sh

# Build the website into result-site
[linux]
site:
    nix build ./doc -o result-site

# Build the website and serve it at http://localhost:8080
site-serve:
    nix run ./doc

# Re-record the demo GIF and the website's still images (needs network).
# The take runs in a fresh copy of templates/default, with an empty home and
# none of your environment, so it shows no account and no path of yours.
demo:
    #!/usr/bin/env bash
    set -euo pipefail
    # Build before the fence: Nix with an empty home would skip the binary
    # cache and compile.
    picker=$(nix build --no-link --print-out-paths .)
    vhs=$(nix build --no-link --print-out-paths nixpkgs#vhs)
    ffmpeg=$(nix build --no-link --print-out-paths nixpkgs#ffmpeg.bin)/bin/ffmpeg
    # The tape cds here; doc/demo.tape names the same path.
    take=/tmp/agent-distro-demo
    root=$(mktemp -d /tmp/agent-distro-demo-home.XXXXXX)
    trap 'rm -rf "$take" "$root" doc/frames' EXIT
    rm -rf "$take" doc/frames
    mkdir -p "$take" "$root"/{home,state,config,cache,data}
    cp -R templates/default "$take/my-distribution"
    chmod -R u+w "$take/my-distribution"
    fenced() {
      env -i PATH="$picker/bin:$PATH" TERM="${TERM:-xterm-256color}" \
        HOME="$root/home" XDG_STATE_HOME="$root/state" XDG_CONFIG_HOME="$root/config" \
        XDG_CACHE_HOME="$root/cache" XDG_DATA_HOME="$root/data" "$@"
    }
    fenced git -C "$take/my-distribution" init -q
    fenced "$vhs/bin/vhs" doc/demo.tape
    # The canvas is the tape's Width and Height; the frames sit at its Padding.
    "$ffmpeg" -v error -y \
        -framerate 50 -i doc/frames/frame-text-%05d.png \
        -framerate 50 -i doc/frames/frame-cursor-%05d.png \
        -filter_complex "color=c=0x171717:s=1100x440:r=50[bg];[bg][0]overlay=30:30:shortest=1[t];[t][1]overlay=30:30,fps=20,split[a][b];[a]palettegen=max_colors=32[p];[b][p]paletteuse=dither=none" \
        doc/demo.gif
    # The still: the filtered list, 4.6 seconds before the end (doc/demo.tape).
    "$ffmpeg" -v error -y -sseof -4.6 -i doc/demo.gif -frames:v 1 doc/demo.png
    # og.png: the picker's box and its key line, on a 1200x630 card.
    "$ffmpeg" -v error -y -i doc/demo.png \
        -vf "crop=1024:330:26:40,scale=1140:-2,pad=1200:630:(ow-iw)/2:(oh-ih)/2:color=0x171717" \
        doc/og.png

# ── CI, as odu runs it ──────────────────────────────────────────────────────
#
# odu (github.com/juspay/odu) IS this repository's CI. It discovers the one
# recipe tagged [metadata("ci")], expands its dependency graph, and runs every
# (recipe × platform) as a node on a lane host, posting one
# `<recipe>@<platform>` commit status each — the statuses `just protect` keeps
# in main's ruleset. The nodes are the recipes above, so every check keeps one
# definition: this section is what *runs* them, not a second spelling of any of
# them.
#
# Run it with `nix run --accept-flake-config
# github:juspay/odu/71e62402008e328779676618e43d499f9d299988 -- ci run`; hosts
# come from ~/.config/odu/hosts.json (or $ODU_HOSTS). That revision is pinned
# here, in plugin.json, in AGENTS.md, in doc/index.md and in
# .github/scripts/describe-flake-update.py, and is bumped together with the
# push action in .github/workflows/cache.yml — a reference without a revision
# follows master, which is how the 2.10 rename broke this file's `protect`
# (#149).
#
# A lane host has nix, git and bash but no python3 (the cache workflow's
# scripts use its runner's own), so `scripts` takes python3 from nixpkgs.
# `test` and `site` are Linux-only, as their VMs and their KVM require.
#
# Dependency edges order work rather than express requirements: `picker` waits
# for the wide flake build instead of racing it for CPU and store locks.
#
# Sharding: `test` carries [metadata("odu:shard=8")], so odu runs its VM checks
# on up to 8 lanes at once, giving each ODU_SHARD_INDEX (0-based) and
# ODU_SHARD_TOTAL (the lanes it got, at most 8 — a ceiling, since the
# x86_64-linux pool has 9 hosts and the others have work to do). The recipe
# picks its own slice of ./test's checks. With neither variable set it runs
# them all in one `nix flake check`, which is the local spelling.
#
# Pinning: an out-link is what a node pushes, and `picker`'s `nix build` leaves
# `result` — the pipeline's one out-link naming the package itself (`site`
# leaves result-site, a website nobody substitutes). So `picker` carries
# [metadata("odu:pin")]: a run on the default branch holds that closure under
# juspay/agent-distro@main/<system>, past the bucket's retention, so what
# consumers substitute stays served however long main goes between pushes. A
# run on any other branch pushes as before and pins nothing. The content-
# addressed entries on `ca-index` are held apart from this one: cache.yml's
# publish job pins what `latest/` names and keep.yml the revisions
# kept-builds.json keeps (juspay/agent-distro@latest/<system>,
# juspay/agent-distro@<rev>/<system>).
#
# Both halves have to be true, and a run from a laptop fails the first: a node
# pushes only when the coordinator's own odu serves the cache flake.nix names
# — otherwise `_ci-setup` says `[odu] not pushing: no substituter in flake.nix
# nixConfig is a cache this odu serves` — and only a push can carry a pin.
# cache.yml's push step derives the SAME name by the same rule, so the two
# never hold two pins: whichever ran last owns it, and the package's closure
# is in either one.

# `[linux]` alone, and it must be: `just` on a lane parses the whole justfile,
# and a dependency on a recipe this platform pruned is an unknown dependency —
# so a root naming the Linux-only `test` and `site` is itself Linux-only. The
# darwin lane still runs the four recipes enabled there: odu drops the edges it
# cannot honour, and a node it does not schedule posts no status. odu resolves
# the pipeline with `just --dump`, which prunes the same way, so the coordinator
# has to be on a platform where this root is enabled.

# The pipeline: odu expands these leaves and runs each with `just --no-deps`.
[linux]
[parallel]
[metadata("ci")]
ci: flake picker test test-template scripts site

# Every flake output, so a new one cannot silently escape CI.
[linux]
[macos]
flake:
    nix build github:srid/devour-flake -L --no-link --override-input flake .

# The picker depends on every launcher, so this builds them all.
[linux]
[macos]
[metadata("odu:pin")]
picker: flake
    nix build --print-build-logs .#default

# The workflow's own scripts, and their unit tests.
[linux]
[macos]
scripts:
    nix shell --accept-flake-config nixpkgs#python3 nixpkgs#jq -c python3 .github/scripts/test-update-flake.py
    nix shell --accept-flake-config nixpkgs#python3 -c python3 .github/scripts/check-cache-config.py
    nix shell --accept-flake-config nixpkgs#python3 -c python3 .github/scripts/test-kept-builds.py
    nix shell --accept-flake-config nixpkgs#python3 -c python3 .github/scripts/kept-builds.py check

# Require what CI posts on main: odu's contexts plus the cache workflow's.
protect *args:
    #!/usr/bin/env bash
    # Coordinator-side, and the one recipe here that writes to GitHub:
    # unreachable from `ci`, so odu never schedules it. It is also the reason
    # the cache workflow's contexts live beside it — `odu ci protect` sets the
    # ruleset's list to exactly the contexts odu posts, replacing it wholesale,
    # so a context appended out of band would survive only until the next
    # protect run. Appending inside `protect` is what keeps them together.
    #
    # The cache contexts are DERIVED from .github/workflows/cache.yml by
    # check-cache-config.py (never spelled a second time), so renaming that
    # workflow's job or matrix reaches the ruleset through the next protect run.
    #
    # `--dry-run` prints the whole set — odu's contexts, then the cache ones —
    # and writes nothing.
    set -euo pipefail
    # `{{ args }}` and not `"$@"`: just interpolates a recipe's parameters into
    # its body and passes none of them positionally, so a bare `$@` here is
    # always empty — the dry run below would then look like a real one. They are
    # word-split, so an argument holding a space needs no quoting to survive
    # (none of this recipe's flags takes one).
    odu=(nix run --accept-flake-config \
      github:juspay/odu/71e62402008e328779676618e43d499f9d299988 -- ci protect \
      --platform x86_64-linux --platform aarch64-darwin {{ args }})
    contexts=$(nix shell --accept-flake-config nixpkgs#python3 \
      -c python3 .github/scripts/check-cache-config.py --contexts)
    # No guard on that: the script IS the check for it — it refuses a workflow
    # it cannot read the contexts out of — and `set -e` carries its failure out
    # of this substitution. What it prints is one context per line, never empty.
    mapfile -t cache_contexts <<<"$contexts"
    case " {{ args }} " in
      *" --dry-run "*)
        # odu prints the contexts it would require; the cache ones follow, so
        # the two lines together are the whole required set. Nothing is
        # written, by odu or by the ruleset write below.
        "${odu[@]}"
        printf '%s\n' "${cache_contexts[@]}"
        exit 0
        ;;
    esac
    # odu owns the list; it goes first, and whatever it dropped and we require
    # is re-added below.
    "${odu[@]}"
    slug=$(gh repo view --json nameWithOwner --jq .nameWithOwner)
    # WHICH ruleset odu wrote is not this recipe's to know: it picks the one
    # whose required checks already contain a context odu posts
    # (`<recipe>@x86_64-linux`, which only odu writes). Exactly one ruleset must
    # match, since the contexts required of a branch are the union of its
    # rulesets': appending to a second one would leave contexts no run reports.
    owners=()
    while read -r id; do
      [ -n "$id" ] || continue
      posted=$(gh api "repos/$slug/rulesets/$id" --jq '
        [.rules[] | select(.type == "required_status_checks")
         | .parameters.required_status_checks[]? | .context | strings
         | select(endswith("@x86_64-linux"))] | length')
      [ "$posted" = "0" ] || owners+=("$id")
    done < <(gh api --paginate "repos/$slug/rulesets" --jq '.[].id')
    if [ "${#owners[@]}" -ne 1 ]; then
      found=none
      [ "${#owners[@]}" -eq 0 ] || found="${owners[*]}"
      echo "protect: expected one ruleset requiring an odu context; found $found" >&2
      exit 1
    fi
    ruleset=${owners[0]}
    work=$(mktemp -d)
    trap 'rm -rf "$work"' EXIT
    gh api "repos/$slug/rulesets/$ruleset" >"$work/ruleset.json"
    # A ruleset PUT replaces the whole object, so this is the same
    # read-modify-write odu does: every field the read returned goes back out
    # and only the checks rule's contexts change. Ours are deduplicated against
    # odu's and carry the Actions integration id, because the cache workflow
    # posts them from Actions — odu posts its own contexts and carries none.
    nix shell --accept-flake-config nixpkgs#jq -c jq --args -c '
      {
        name, target, enforcement, conditions, bypass_actors,
        rules: (
          [.rules[] | select(.type != "required_status_checks")]
          + [.rules[] | select(.type == "required_status_checks")
             | .parameters.required_status_checks = (
                 ((.parameters.required_status_checks // [])
                  + [$ARGS.positional[] | select(. != "")
                     | {context: ., integration_id: 15368}])
                 | unique_by(.context))]
        )
      }' "${cache_contexts[@]}" <"$work/ruleset.json" >"$work/body.json"
    gh api --method PUT "repos/$slug/rulesets/$ruleset" --input "$work/body.json" >/dev/null
    # A 200 is not proof: read the ruleset back and check every context landed.
    got=$(gh api "repos/$slug/rulesets/$ruleset" \
      --jq '.rules[] | select(.type == "required_status_checks") | .parameters.required_status_checks[].context')
    missing=()
    for context in "${cache_contexts[@]}"; do
      grep -qxF "$context" <<<"$got" || missing+=("$context")
    done
    if [ "${#missing[@]}" -gt 0 ]; then
      echo "protect: $slug still does not require: ${missing[*]}" >&2
      exit 1
    fi
    echo "protect: $slug ruleset #$ruleset requires odu's contexts and ${#cache_contexts[@]} cache contexts"
