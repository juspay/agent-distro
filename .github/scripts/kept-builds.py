#!/usr/bin/env python3
"""Keep the builds people fix on downloadable, and sweep the index of the rest.

The index on the branch binary-cache.json names (`index`) says, per revision
and system, where the package and each launcher are: the signed path (`ia`)
and, off darwin, its content-addressed rewrite (`ca`):

    <index>/<rev>/<system>/<name>.json     = {"rev": …, "ia": …, "ca": …}
    <index>/latest/<system>/<name>.json    = {"rev": …, "ia": …, "ca": …}

The publisher (kolu's `publish-closure` action) writes those entries and never
removes one, and it pins none of their paths. The cache evicts a path once its
retention has run out and no pin holds it, so an entry outlives its build and
the build somebody fixed on goes with every other. This script is the other
half, one subcommand per workflow step:

    check  — kept-builds.json is well formed. Offline.
    plan   — every kept revision, with every system the index has for it, as
             the matrix of the `hold` job.
    hold   — fetch one revision's closures for one system from this cache
             alone, as a consumer does, then pin them under
             `<repo>@<rev>/<system>` (`<repo>@latest/<system>` with
             `--latest`). What gets pinned is what was just fetched whole.
    sweep  — ask the cache for every path the index names, and drop the
             entries whose build it no longer has. Only a 404 drops anything.

The cache, its keys and the repository are binary-cache.json's, and odu is the
one pinned reference plugin.json names: nothing here is a second spelling.
"""
import argparse
import concurrent.futures
import json
import os
import pathlib
import re
import subprocess
import sys
import urllib.error
import urllib.request
from urllib.parse import urlsplit

ROOT = pathlib.Path(__file__).resolve().parents[2]
STORE_PATH = re.compile(r"/nix/store/([0-9a-z]{32})-[^/]+")
FULL_REV = re.compile(r"[0-9a-f]{40}")
# The one odu this repository runs, at a full revision: a reference without
# one follows master, which renames verbs on a major.
ODU = re.compile(r"github:juspay/odu/[0-9a-f]{40}")
# The cache answers 403 to Python's default User-Agent, which a sweep must not
# read as anything at all, so every probe names itself.
USER_AGENT = "agent-distro-kept-builds"
PROBE_TIMEOUT = 30
PROBES = 8
THERE, GONE = "there", "gone"


def die(message: str, code: int = 1):
    print(f"kept-builds: {message}", file=sys.stderr)
    sys.exit(code)


def read_json(path: pathlib.Path):
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as error:
        die(f"{path.name}: cannot be read as JSON: {error}")


def kept_revisions(path: pathlib.Path) -> list:
    """The revisions kept-builds.json keeps, or exit naming its first fault."""
    data = read_json(path)
    if not isinstance(data, dict) or set(data) != {"builds"}:
        die(f"{path.name}: must be an object with one key, `builds`")
    builds = data["builds"]
    if not isinstance(builds, list):
        die(f"{path.name}: `builds` must be a list")
    revisions = []
    for position, build in enumerate(builds):
        where = f"{path.name}: builds[{position}]"
        if not isinstance(build, dict) or set(build) != {"rev", "why"}:
            keys = sorted(build) if isinstance(build, dict) else build
            die(f"{where} must have exactly `rev` and `why`, not {keys!r}")
        rev, why = build["rev"], build["why"]
        if not isinstance(rev, str) or not FULL_REV.fullmatch(rev):
            die(f"{where}.rev {rev!r} is not a full revision (40 lowercase hex)")
        if not isinstance(why, str) or not why.strip():
            die(f"{where}.why must say why {rev} is kept")
        if rev in revisions:
            die(f"{where}.rev {rev} is kept twice")
        revisions.append(rev)
    return revisions


def read_declaration(path: pathlib.Path) -> tuple:
    """(cache URL, keys as one space-separated value, repository): the first
    substituter, every trusted key and the index's repository."""
    data = read_json(path)
    try:
        cache = data["substituters"][0]
        keys = data["trustedPublicKeys"]
        repo = data["index"]["repo"]
    except (KeyError, IndexError, TypeError):
        die(f"{path.name}: names no substituter, trustedPublicKeys and index.repo")
    if not isinstance(cache, str) or not cache:
        die(f"{path.name}: its first substituter is not a URL")
    if not isinstance(keys, list) or not keys or \
            not all(isinstance(key, str) and key and " " not in key for key in keys):
        die(f"{path.name}: trustedPublicKeys is not a list of keys")
    if not isinstance(repo, str) or not re.fullmatch(r"[^/\s]+/[^/\s]+", repo):
        die(f"{path.name}: index.repo {repo!r} is not owner/name")
    return cache.rstrip("/"), " ".join(keys), repo


def odu_reference(path: pathlib.Path) -> str:
    """The one pinned odu plugin.json names, which is the odu CI runs."""
    data = read_json(path)
    try:
        plugins = data["extensions"]["asia.nixos.agent-distro"]["plugins"]
    except (KeyError, TypeError):
        plugins = None
    if not isinstance(plugins, list):
        die(f'{path.name}: no extensions."asia.nixos.agent-distro".plugins list')
    found = [plugin for plugin in plugins if isinstance(plugin, str) and ODU.fullmatch(plugin)]
    if len(found) != 1:
        die(f"{path.name}: names {len(found)} pinned odu references {found}, not one")
    return found[0]


def read_entry(path: pathlib.Path, rev_required: bool = True) -> tuple:
    """(entry, None), or (None, what is wrong with it).

    The first entries on the branch were written before `rev` was: `{ ia,
    ca? }`, a Mac's with a `ca` too. A sweep reads them as entries like any
    other (`rev_required=False`); a hold never does, since it holds a revision
    by what its entries say they are."""
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as error:
        return None, f"cannot be read as JSON: {error}"
    required = {"rev", "ia"} if rev_required else {"ia"}
    if not isinstance(data, dict) or not required <= set(data) <= {"rev", "ia", "ca"}:
        return None, "is not { rev, ia, ca? }"
    if "rev" in data and not (isinstance(data["rev"], str) and FULL_REV.fullmatch(data["rev"])):
        return None, f"rev {data['rev']!r} is not a full revision"
    for form in ("ia", "ca"):
        if form in data and not (isinstance(data[form], str) and STORE_PATH.fullmatch(data[form])):
            return None, f"{form} {data[form]!r} is not a store path"
    return data, None


def named(entry: dict) -> list:
    return [entry[form] for form in ("ia", "ca") if form in entry]


def check(args) -> int:
    revisions = kept_revisions(args.kept)
    print(f"kept-builds: {args.kept.name}: {len(revisions)} kept revision(s)")
    return 0


def plan(args) -> int:
    """`matrix=[{rev, system}…]` for `$GITHUB_OUTPUT`. A kept revision the index
    has no entry for is already lost to it, which is an alarm, not a skip."""
    matrix, missing = [], []
    for rev in kept_revisions(args.kept):
        folder = args.index / rev
        systems = sorted(system.name for system in folder.iterdir()
                         if system.is_dir() and not system.name.startswith(".")
                         and any(system.glob("*.json"))) if folder.is_dir() else []
        if not systems:
            missing.append(rev)
        matrix += [{"rev": rev, "system": system} for system in systems]
    if missing:
        die(f"kept revision(s) {', '.join(missing)}: the list has no entry for it")
    print("matrix=" + json.dumps(matrix, separators=(",", ":")))
    return 0


def hold(args) -> int:
    """Fetch, then pin. The copy is a consumer's own command against this cache
    alone, so a closure with any path missing stops here and no pin claims it.
    The push then uploads whatever the bucket lacks and points the pin at the
    paths; the bucket walks their references among its own rows, so the
    nixpkgs paths in the closure are held with them."""
    # The write token stays in the environment, where odu reads it: never an
    # argument, never a line in a log.
    if not os.environ.get("ODU_CACHE_TOKEN", "").strip():
        die("ODU_CACHE_TOKEN is empty: a pin needs the bucket's write token")
    if not FULL_REV.fullmatch(args.rev):
        die(f"--rev {args.rev!r} is not a full revision")
    if not args.system or "/" in args.system or args.system.startswith("."):
        die(f"--system {args.system!r} cannot name an index directory")
    cache, keys, repo = read_declaration(args.declaration)
    # odu sends the token to <cache>/nix-cache-info as a Bearer header.
    if urlsplit(cache).scheme != "https":
        die(f"{cache} is not https: the push would send the write token in clear")
    odu = odu_reference(args.plugin)
    folder = args.index / args.rev / args.system
    files = sorted(folder.glob("*.json")) if folder.is_dir() else []
    if not files:
        die(f"the list has no entry under {args.rev}/{args.system}")
    paths = []
    for file in files:
        entry, problem = read_entry(file)
        if entry is not None and entry["rev"] != args.rev:
            problem = f"names revision {entry['rev']}, not {args.rev}"
        if problem:
            die(f"{file.relative_to(args.index)}: {problem}")
        paths += [path for path in named(entry) if path not in paths]
    name = f"{repo}@{'latest' if args.latest else args.rev}/{args.system}"

    print(f"kept-builds: fetching {len(paths)} closure(s) of {args.rev}/{args.system} "
          f"from {cache} alone")
    copy = subprocess.run(["nix", "copy", "--from", cache,
                           "--option", "extra-trusted-public-keys", keys, *paths])
    if copy.returncode != 0:
        die(f"nix copy --from {cache} exited {copy.returncode}: {name} is not pinned")

    print(f"kept-builds: pinning {name}")
    push = subprocess.run(["nix", "run", "--accept-flake-config", odu, "--",
                           "cache", "push", "--cache", cache, "--pin", name,
                           "--output", "json", *paths],
                          stdout=subprocess.PIPE, text=True)
    if push.returncode != 0:
        die(f"odu cache push exited {push.returncode}: {push.stdout.strip()}")
    try:
        answer = json.loads(push.stdout)
    except json.JSONDecodeError as error:
        die(f"odu cache push answered no JSON ({error}): {push.stdout.strip()}")
    failed = answer.get("failed") if isinstance(answer, dict) else None
    pinned = answer.get("pinned") if isinstance(answer, dict) else None
    pinned_name = pinned.get("name") if isinstance(pinned, dict) else None
    if type(failed) is not int or failed != 0:
        die(f"odu cache push refused {failed!r} path(s): {name} is not held")
    if pinned_name != name:
        die(f"odu cache push pinned {pinned_name!r}, not {name!r}")
    print(f"kept-builds: {name} holds {pinned.get('rootPaths', '?')} path(s)")
    return 0


def ask(url: str) -> str:
    """THERE for a 200, GONE for a 404, and otherwise why there is no answer."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=PROBE_TIMEOUT) as response:
            status = response.status
    except urllib.error.HTTPError as error:
        status = error.code
        error.close()
    # Whatever else went wrong is an answer nobody can read: a sweep that took
    # it for a 404 would delete entries for a build that is there.
    except Exception as error:  # noqa: BLE001
        return f"no answer ({error})"
    return {200: THERE, 404: GONE}.get(status, f"HTTP {status}")


def probe(cache: str, paths: list) -> dict:
    """{path: THERE | GONE | why the cache could not say}. A narinfo is what a
    substituter asks for first, so it is the question a consumer would ask."""
    urls = [f"{cache}/{STORE_PATH.fullmatch(path).group(1)}.narinfo" for path in paths]
    with concurrent.futures.ThreadPoolExecutor(PROBES) as pool:
        return dict(zip(paths, pool.map(ask, urls)))


def sweep(args) -> int:
    """Drop every entry naming a path the cache answers 404 for. Any other
    answer leaves the whole list as it was (exit 2). A kept revision that lost
    an entry, or has none, is exit 1 — after the deletions, since the entry is
    dead either way."""
    output = os.environ.get("GITHUB_OUTPUT")

    def report(removed: int):
        if output:
            with open(output, "a") as handle:
                handle.write(f"removed={removed}\n")

    def cannot_tell(message: str):
        report(0)
        die(f"{message}; the list is left as it was", 2)

    revisions = kept_revisions(args.kept)
    cache, _, _ = read_declaration(args.declaration)
    entries = {}
    for file in sorted(args.index.glob("*/*/*.json")):
        relative = file.relative_to(args.index)
        # The publisher names no key, system or entry with a leading dot.
        if any(part.startswith(".") for part in relative.parts) or not file.is_file():
            continue
        entry, problem = read_entry(file, rev_required=False)
        if problem:
            cannot_tell(f"{relative}: {problem}")
        entries[relative] = entry

    # A bucket that is gone, or a URL that moved, answers 404 for everything:
    # the cache must first answer as a cache before its 404s mean anything.
    itself = ask(f"{cache}/nix-cache-info")
    if itself != THERE:
        cannot_tell(f"{cache}/nix-cache-info: {itself}")
    answers = probe(cache, sorted({path for entry in entries.values() for path in named(entry)}))
    unknown = {path: answer for path, answer in answers.items() if answer not in (THERE, GONE)}
    if unknown:
        for path, answer in sorted(unknown.items()):
            print(f"kept-builds: cannot tell whether the cache has {path}: {answer}", file=sys.stderr)
        cannot_tell(f"{len(unknown)} path(s) got no 200 or 404")

    dead = [relative for relative, entry in entries.items()
            if any(answers[path] == GONE for path in named(entry))]
    for relative in dead:
        gone = [path for path in named(entries[relative]) if answers[path] == GONE]
        print(f"kept-builds: dead: {relative} ({', '.join(gone)} not in the cache)")
    if args.write:
        for relative in dead:
            (args.index / relative).unlink()
            for folder in (relative.parent, relative.parent.parent):
                if not any((args.index / folder).iterdir()):
                    (args.index / folder).rmdir()
    report(len(dead) if args.write else 0)
    print(f"kept-builds: {len(dead)} of {len(entries)} entries dead"
          f"{', removed' if args.write else ' (dry run: nothing removed)'}")

    alarm = False
    keys = {relative.parts[0] for relative in entries}
    for rev in revisions:
        lost = [str(relative) for relative in dead if relative.parts[0] == rev]
        if lost:
            print(f"kept-builds: kept revision {rev} lost {', '.join(lost)}", file=sys.stderr)
            alarm = True
        elif rev not in keys:
            print(f"kept-builds: kept revision {rev}: the list has no entry for it", file=sys.stderr)
            alarm = True
    return 1 if alarm else 0


def main(argv=None) -> int:
    # Each line as it happens: a step's stdout is a pipe, and the push's own
    # output must not overtake the line that announced it.
    sys.stdout.reconfigure(line_buffering=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--declaration", type=pathlib.Path, default=ROOT / "binary-cache.json",
                        help="the cache and index declaration (default: the repository's)")
    common.add_argument("--kept", type=pathlib.Path, default=ROOT / "kept-builds.json",
                        help="the kept revisions (default: the repository's)")
    common.add_argument("--plugin", type=pathlib.Path, default=ROOT / "plugin.json",
                        help="where the pinned odu is named (default: the repository's)")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("check", parents=[common])
    p.set_defaults(run=check)

    p = sub.add_parser("plan", parents=[common])
    p.add_argument("--index", required=True, type=pathlib.Path, help="a checkout of the list's tree")
    p.set_defaults(run=plan)

    p = sub.add_parser("hold", parents=[common])
    p.add_argument("--index", required=True, type=pathlib.Path)
    p.add_argument("--rev", required=True)
    p.add_argument("--system", required=True)
    p.add_argument("--latest", action="store_true",
                   help="pin as <repo>@latest/<system>, the pin that moves with `latest/`")
    p.set_defaults(run=hold)

    p = sub.add_parser("sweep", parents=[common])
    p.add_argument("--index", required=True, type=pathlib.Path)
    p.add_argument("--write", action="store_true", help="delete the dead entries")
    p.set_defaults(run=sweep)

    args = parser.parse_args(argv)
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main())
