#!/usr/bin/env python3
"""Keep the builds people fix on downloadable, and sweep the index of the rest.

The index on the branch binary-cache.json names (`index`) says, per revision
and system, where the package and each launcher are: the signed path (`ia`)
and, off darwin, its content-addressed rewrite (`ca`):

    <rev>/<system>/<name>.json     = {"rev": …, "ia": …, "ca": …}
    latest/<system>/<name>.json    = {"rev": …, "ia": …, "ca": …}

The publisher (kolu's `publish-closure` action) writes those entries and never
removes one, and it pins none of their paths. The cache evicts a path once its
retention has run out and nothing holds it, so an entry outlives its build and
the build somebody fixed on goes with every other. This script is the other
half, and all of its logic:

    check         — kept-builds.json is well formed. Offline.
    plan          — every kept revision, with every system the list has for
                    it: the matrix of the `hold` job.
    hold          — fetch one revision's closures for one system from this
                    cache alone, as a consumer does, then pin them under
                    `<repo>@<rev>/<system>` (`<repo>@latest/<system>` with
                    `--latest`). What gets pinned is what was just fetched.
    sweep         — ask the cache for every path the list names, and report
                    the entries whose build it no longer has.
    sweep --push  — the same, then commit the list's tip minus exactly those
                    entries and push it, never forced.

Every subcommand but `check` reads the list's branch, fetched from `origin`;
`--index DIR` reads a tree on disk instead. `--root DIR` is the repository:
its binary-cache.json (the cache, its keys, the index), kept-builds.json,
plugin.json (the one pinned odu) and its git `origin`. Nothing is spelled here.
"""
import argparse
import concurrent.futures
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[2]
# Where an entry is, and the one place that says so.
ENTRY = re.compile(r"([^/]+)/([^/]+)/[^/]+\.json")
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
# How many times a push refused because the branch moved starts over.
ATTEMPTS = 5
BOT = ["-c", "user.name=github-actions[bot]",
       "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com"]
THERE, GONE = "there", "gone"


def die(message: str, code: int = 1):
    print(f"kept-builds: {message}", file=sys.stderr)
    sys.exit(code)


def read_json(path: pathlib.Path):
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as error:
        die(f"{path.name}: cannot be read as JSON: {error}")


def git(root: pathlib.Path, *args: str, stdin=None, env=None) -> str:
    """What `git ARGS` prints in ROOT, or exit naming what git said."""
    result = subprocess.run(["git", "-C", str(root), *args], input=stdin,
                            capture_output=True, text=True, env=env)
    if result.returncode != 0:
        die(f"git {' '.join(args)}: {result.stderr.strip() or result.returncode}")
    return result.stdout


def kept_revisions(root: pathlib.Path) -> list:
    """The revisions kept-builds.json keeps, or exit naming its first fault."""
    path = root / "kept-builds.json"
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


def read_declaration(root: pathlib.Path) -> dict:
    """The first substituter, every trusted key, and the index's repository
    and branch, from binary-cache.json."""
    path = root / "binary-cache.json"
    data = read_json(path)
    try:
        found = {"cache": data["substituters"][0], "keys": data["trustedPublicKeys"],
                 "repo": data["index"]["repo"], "branch": data["index"]["branch"]}
    except (KeyError, IndexError, TypeError):
        die(f"{path.name}: names no substituter, trustedPublicKeys and index {{ repo, branch }}")
    if not isinstance(found["cache"], str) or not found["cache"]:
        die(f"{path.name}: its first substituter is not a URL")
    keys = found["keys"]
    if not isinstance(keys, list) or not keys or \
            not all(isinstance(key, str) and key and " " not in key for key in keys):
        die(f"{path.name}: trustedPublicKeys is not a list of keys")
    if not isinstance(found["repo"], str) or not re.fullmatch(r"[^/\s]+/[^/\s]+", found["repo"]):
        die(f"{path.name}: index.repo {found['repo']!r} is not owner/name")
    if not isinstance(found["branch"], str) or not found["branch"]:
        die(f"{path.name}: index.branch is not a branch name")
    found["cache"] = found["cache"].rstrip("/")
    return found


def odu_reference(root: pathlib.Path) -> str:
    """The one pinned odu plugin.json names, which is the odu CI runs."""
    path = root / "plugin.json"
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


def fetch(root: pathlib.Path, branch: str) -> str:
    """The list branch's tip on `origin`, fetched: the commit every read and
    every push of this run starts from."""
    git(root, "fetch", "--quiet", "--depth=1", "origin", f"refs/heads/{branch}")
    return git(root, "rev-parse", "FETCH_HEAD").strip()


def layout(paths) -> list:
    """The paths among PATHS that are entries, sorted. A file anywhere else in
    the tree is not an entry, and is neither read nor touched."""
    return sorted(path for path in paths if ENTRY.fullmatch(path))


def as_entries(found: list, texts: list) -> list:
    return [(path, *ENTRY.fullmatch(path).groups(), text) for path, text in zip(found, texts)]


def in_directory(index: pathlib.Path) -> list:
    """Every entry in the tree on disk at INDEX, as (path, key, system, text)."""
    found = layout(path.relative_to(index).as_posix() for path in index.rglob("*") if path.is_file())
    return as_entries(found, [(index / path).read_text() for path in found])


def at_commit(root: pathlib.Path, tip: str) -> list:
    """Every entry in the commit TIP, as (path, key, system, text)."""
    blobs = {}
    for record in git(root, "ls-tree", "-r", "-z", "--full-tree", tip).split("\0"):
        if record:
            meta, path = record.split("\t", 1)
            _, kind, oid = meta.split()
            if kind == "blob":
                blobs[path] = oid
    found = layout(blobs)
    return as_entries(found, blobs_of(root, [blobs[path] for path in found]))


def listed(args, branch: str) -> list:
    """The list a report reads: `--index`'s tree, or the branch's tip."""
    return in_directory(args.index) if args.index else at_commit(args.root, fetch(args.root, branch))


def blobs_of(root: pathlib.Path, oids: list) -> list:
    """The contents of OIDS, in order, from one `git cat-file --batch`."""
    result = subprocess.run(["git", "-C", str(root), "cat-file", "--batch"],
                            input="".join(f"{oid}\n" for oid in oids).encode(), capture_output=True)
    if result.returncode != 0:
        die(f"git cat-file --batch: {result.stderr.decode().strip() or result.returncode}")
    out, at, texts = result.stdout, 0, []
    for oid in oids:
        end = out.index(b"\n", at)
        header = out[at:end].decode().split()
        if len(header) != 3 or header[0] != oid or header[1] != "blob":
            die(f"git cat-file --batch: {oid} answered {' '.join(header)!r}")
        size = int(header[2])
        texts.append(out[end + 1:end + 1 + size].decode())
        at = end + 1 + size + 1
    return texts


def read_entry(text: str) -> tuple:
    """(entry, None), or (None, what is wrong with it): `{ ia, ca?, rev? }`
    with store paths, and a full revision when `rev` is there. The first
    entries on the branch were written before `rev` was; what each reader asks
    of `rev` beyond that is its own rule."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        return None, f"cannot be read as JSON: {error}"
    if not isinstance(data, dict) or "ia" not in data or not set(data) <= {"rev", "ia", "ca"}:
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
    revisions = kept_revisions(args.root)
    print(f"kept-builds: kept-builds.json: {len(revisions)} kept revision(s)")
    return 0


def plan(args) -> int:
    """`matrix=[{rev, system}…]`, to `$GITHUB_OUTPUT` when there is one. A
    kept revision the list has no entry for is already lost to it, which is
    an alarm, not a skip."""
    revisions = kept_revisions(args.root)
    systems = {}
    for _, key, system, _ in listed(args, read_declaration(args.root)["branch"]):
        systems.setdefault(key, set()).add(system)
    missing = [rev for rev in revisions if rev not in systems]
    if missing:
        die(f"kept revision(s) {', '.join(missing)}: the list has no entry for it")
    line = "matrix=" + json.dumps([{"rev": rev, "system": system} for rev in revisions
                                   for system in sorted(systems[rev])], separators=(",", ":"))
    print(line)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as handle:
            handle.write(line + "\n")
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
    declaration = read_declaration(args.root)
    cache = declaration["cache"]
    odu = odu_reference(args.root)
    paths = []
    for path, key, system, text in listed(args, declaration["branch"]):
        if key != args.rev or system != args.system:
            continue
        entry, problem = read_entry(text)
        # An entry holds the revision its own `rev` says it is.
        if entry is not None and entry.get("rev") != args.rev:
            problem = f"names revision {entry.get('rev')!r}, not {args.rev}"
        if problem:
            die(f"{path}: {problem}")
        paths += [store for store in named(entry) if store not in paths]
    if not paths:
        die(f"the list has no entry under {args.rev}/{args.system}")
    name = f"{declaration['repo']}@{'latest' if args.latest else args.rev}/{args.system}"

    print(f"kept-builds: fetching {len(paths)} closure(s) of {args.rev}/{args.system} "
          f"from {cache} alone")
    copy = subprocess.run(["nix", "copy", "--from", cache, "--option", "extra-trusted-public-keys",
                           " ".join(declaration["keys"]), *paths])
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
    # it for a 404 would remove entries for a build that is there.
    except Exception as error:  # noqa: BLE001
        return f"no answer ({error})"
    return {200: THERE, 404: GONE}.get(status, f"HTTP {status}")


def probe(cache: str, paths: list) -> dict:
    """{path: THERE | GONE | why the cache could not say}, one narinfo per
    path. What the sweep stands on: one narinfo answers for the whole closure
    under it, because the cache evicts no path that a path it still has refers
    to. An entry's own paths are the only ones worth asking about."""
    urls = [f"{cache}/{STORE_PATH.fullmatch(path).group(1)}.narinfo" for path in paths]
    with concurrent.futures.ThreadPoolExecutor(PROBES) as pool:
        return dict(zip(paths, pool.map(ask, urls)))


def dead_entries(cache: str, revisions: list, listed: list) -> list:
    """The paths of the entries whose build the cache answers 404 for. Every
    other outcome exits, and nothing is removed after any of them:

    * exit 2 — an entry that is not one, an answer that is neither 200 nor
      404, a cache that does not answer as a cache, or a sweep that would
      leave no entry at all: a working cache never says that while `latest`
      is pinned.
    * exit 1 — a kept revision with a dead entry, or with none. Its paths are
      under a pin, so a 404 for one contradicts the cache's own state, and
      nothing ever writes a removed entry back: this run's 404s are not to be
      believed."""
    entries = {}
    for path, key, _, text in listed:
        entry, problem = read_entry(text)
        if problem:
            die(f"{path}: {problem}; nothing removed", 2)
        entries[path] = (key, entry)

    # A bucket that is gone, or a URL that moved, answers 404 for everything:
    # the cache must first answer as a cache before its 404s mean anything.
    itself = ask(f"{cache}/nix-cache-info")
    if itself != THERE:
        die(f"{cache}/nix-cache-info: {itself}; nothing removed", 2)
    answers = probe(cache, sorted({store for _, entry in entries.values() for store in named(entry)}))
    unknown = sorted((store, answer) for store, answer in answers.items() if answer not in (THERE, GONE))
    for store, answer in unknown:
        print(f"kept-builds: cannot tell whether the cache has {store}: {answer}", file=sys.stderr)
    if unknown:
        die(f"{len(unknown)} path(s) got no 200 or 404; nothing removed", 2)

    dead = [path for path, (_, entry) in entries.items()
            if any(answers[store] == GONE for store in named(entry))]
    for path in dead:
        gone = [store for store in named(entries[path][1]) if answers[store] == GONE]
        print(f"kept-builds: dead: {path} ({', '.join(gone)} not in the cache)")
    if entries and len(dead) == len(entries):
        die(f"the cache says every one of {len(entries)} entries is gone; nothing removed", 2)

    keys = {key for key, _ in entries.values()}
    alarms = []
    for rev in revisions:
        lost = [path for path in dead if entries[path][0] == rev]
        if lost:
            alarms.append(f"kept revision {rev} is not whole: {', '.join(lost)}")
        elif rev not in keys:
            alarms.append(f"kept revision {rev}: the list has no entry for it")
    for alarm in alarms:
        print(f"kept-builds: {alarm}", file=sys.stderr)
    if alarms:
        die("a kept revision is not whole; nothing removed")
    print(f"kept-builds: {len(dead)} of {len(entries)} entries dead")
    return dead


def without(root: pathlib.Path, tip: str, dead: list, branch: str) -> str:
    """A commit on TIP whose tree is TIP's minus exactly DEAD, written in a
    scratch index over an empty scratch work tree: no file of the list, and
    nothing of the repository's own checkout, is ever on disk to go missing."""
    with tempfile.TemporaryDirectory() as scratch:
        empty = pathlib.Path(scratch) / "work"
        empty.mkdir()
        env = dict(os.environ, GIT_INDEX_FILE=str(pathlib.Path(scratch) / "index"))
        scoped = ("--work-tree", str(empty))
        git(root, *scoped, "read-tree", tip, env=env)
        git(root, *scoped, "update-index", "--force-remove", "-z", "--stdin",
            stdin="".join(f"{path}\0" for path in dead), env=env)
        tree = git(root, *scoped, "write-tree", env=env).strip()
    return git(root, *BOT, "commit-tree", tree, "-p", tip, "-m",
               f"chore({branch}): drop {len(dead)} entries whose build the cache no longer has").strip()


def sweep(args) -> int:
    """Report the dead entries; with `--push`, remove exactly those from the
    list's branch. A push refused on a branch that moved starts over on its
    new tip; one refused on a branch that did not move is a failure, in git's
    own words."""
    if args.push and args.index:
        die("--push sweeps the list's branch itself; --index is for reading a tree")
    revisions = kept_revisions(args.root)
    declaration = read_declaration(args.root)
    branch = declaration["branch"]
    if not args.push:
        dead_entries(declaration["cache"], revisions, listed(args, branch))
        return 0
    tip = fetch(args.root, branch)
    for attempt in range(1, ATTEMPTS + 1):
        dead = dead_entries(declaration["cache"], revisions, at_commit(args.root, tip))
        if not dead:
            print(f"kept-builds: {branch} names no dead entry; nothing to push")
            return 0
        commit = without(args.root, tip, dead, branch)
        pushed = subprocess.run(["git", "-C", str(args.root), "push", "--quiet", "origin",
                                 f"{commit}:refs/heads/{branch}"], capture_output=True, text=True)
        if pushed.returncode == 0:
            print(f"kept-builds: pushed {commit} to {branch}, {len(dead)} entries removed")
            return 0
        moved = fetch(args.root, branch)
        if moved == tip:
            die(f"git push to {branch} refused, and the branch has not moved: "
                f"{pushed.stderr.strip()}")
        tip = moved
        if attempt < ATTEMPTS:
            print(f"kept-builds: {branch} moved since it was swept; sweeping {moved} "
                  f"(attempt {attempt + 1} of {ATTEMPTS})")
    die(f"{branch} moved under each of {ATTEMPTS} attempts; nothing removed")


def main(argv=None) -> int:
    # Each line as it happens: a step's stdout is a pipe, and the push's own
    # output must not overtake the line that announced it.
    sys.stdout.reconfigure(line_buffering=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", type=pathlib.Path, default=ROOT,
                        help="the repository: its declarations and its git origin (default: this one)")
    tree = argparse.ArgumentParser(add_help=False)
    tree.add_argument("--index", type=pathlib.Path,
                      help="read the list from this tree instead of fetching its branch")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("check", parents=[common])
    p.set_defaults(run=check)

    p = sub.add_parser("plan", parents=[common, tree])
    p.set_defaults(run=plan)

    p = sub.add_parser("hold", parents=[common, tree])
    p.add_argument("--rev", required=True)
    p.add_argument("--system", required=True)
    p.add_argument("--latest", action="store_true",
                   help="pin as <repo>@latest/<system>, the pin that moves with `latest/`")
    p.set_defaults(run=hold)

    p = sub.add_parser("sweep", parents=[common, tree])
    p.add_argument("--push", action="store_true",
                   help="remove the dead entries from the list's branch, and push it")
    p.set_defaults(run=sweep)

    args = parser.parse_args(argv)
    return args.run(args)


if __name__ == "__main__":
    sys.exit(main())
