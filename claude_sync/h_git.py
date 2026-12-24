"""Helper command for the git part: reports repos and worktrees under ~/dev. Read only,
never changes a repo except `git fetch`. See docs/contract.md, the git row. Python 3.9."""
import os
import platform
import shlex
import signal
import subprocess
from concurrent.futures import ThreadPoolExecutor

try:
    from claude_sync.helper import COMMANDS, is_link
except ImportError:  # inside the combined program COMMANDS already exists
    pass

FETCH_TIMEOUT = 30
GIT_TIMEOUT = 10
WORKERS = 8


def _kill_tree(pid):
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True)
        return
    try:
        os.killpg(os.getpgid(pid), signal.SIGKILL)
    except OSError:
        pass


def _run_git(argv, timeout, use_bash_ic=False):
    """Run a git command, or (for fetch, on Linux) the same command inside `bash -ic` so
    ~/.bash_env tokens load. Runs in its own process group so a timeout kills the whole
    tree (git can spawn ssh, an askpass prompt, a credential helper, ...), not only the
    immediate child. Returns (returncode, stdout, stderr); returncode is None on a timeout
    or a launch failure, and stderr then holds "timed out" or the launch exception."""
    cmd = ["bash", "-ic", " ".join(shlex.quote(c) for c in argv)] if use_bash_ic else argv
    env = None
    if os.name == "nt":  # no new session there, so tell git and its credential window not to ask
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
                                errors="replace", start_new_session=True, env=env)
    except Exception as e:
        return None, "", str(e)
    try:
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, out, err
    except subprocess.TimeoutExpired:
        _kill_tree(proc.pid)
        try:  # a child outside the group (a credential daemon) can keep the pipes open
            proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            for pipe in (proc.stdout, proc.stderr):
                if pipe:
                    pipe.close()
            proc.wait(timeout=5)
        return None, "", "timed out"


def _fail(what, err):
    return f"{what} timed out" if err == "timed out" else f"{what} failed: {(err or '').strip() or 'unknown error'}"


def _git_out(path, args):
    code, out, _ = _run_git(["git", "-C", path] + args, GIT_TIMEOUT)
    return out.strip() if code == 0 else None


def _fetch(path, system):
    """git fetch, 30s timeout; on Linux inside `bash -ic` so ~/.bash_env tokens load.
    Never changes the repo otherwise. A failure or a timeout is reported, not raised."""
    code, _, err = _run_git(["git", "-C", path, "fetch"], FETCH_TIMEOUT, use_bash_ic=(system == "Linux"))
    return None if code == 0 else _fail("git fetch", err)


def _status(path):
    code, out, err = _run_git(["git", "-C", path, "status", "--porcelain"], GIT_TIMEOUT)
    if code != 0:
        return [], [], _fail("git status", err)
    changed, untracked = [], []
    for line in out.splitlines():
        if not line:
            continue
        (untracked if line[:2] == "??" else changed).append(line[3:])
    return changed, untracked, None


def _fetch_repo(paths, system):
    """Worktrees share the refs of their repo, so fetch one time per remote. {path: warning}."""
    done, out = {}, {}
    for path in paths:
        branch = _git_out(path, ["rev-parse", "--abbrev-ref", "HEAD"])
        remote = _git_out(path, ["config", "--get", f"branch.{branch}.remote"]) or "origin"
        if remote not in done:
            done[remote] = _fetch(path, system)
        out[path] = done[remote]
    return out


def _unpushed(path, branch):
    """True when HEAD holds commits that are on no remote. A branch that lost its upstream does not
    count: GitHub deletes a branch after the merge, and a squash merge gives the commits new ids.
    ponytail: a commit made after that merge is missed; ask GitHub for the PR if it matters."""
    if branch and branch != "HEAD" and _git_out(path, ["config", "--get", f"branch.{branch}.merge"]):
        return False
    known = ["--remotes"] if branch != "HEAD" else ["--remotes", "--branches"]
    return _git_out(path, ["rev-list", "--count", "HEAD", "--not", *known]) != "0"


def _scan_one(path, kind, fetch_warning):
    origin = _git_out(path, ["config", "--get", "remote.origin.url"])
    branch = _git_out(path, ["rev-parse", "--abbrev-ref", "HEAD"])
    upstream = _git_out(path, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"])
    ahead = behind = 0
    if upstream:
        counts = _git_out(path, ["rev-list", "--left-right", "--count", f"{upstream}...HEAD"])
        if counts and len(counts.split()) == 2:
            behind, ahead = (int(x) for x in counts.split())
    changed, untracked, status_warning = _status(path)
    return {"path": path, "kind": kind, "origin": origin, "branch": None if branch == "HEAD" else branch,
            "upstream": upstream, "unpushed": not upstream and _unpushed(path, branch), "ahead": ahead, "behind": behind, "changed": changed,
            "untracked": untracked, "fetch_warning": fetch_warning, "status_warning": status_warning}


def _find_repos(dev_dir):
    """Repos under ~/dev, two levels deep: dev/x or dev/games/capsa. A folder whose .git
    is a file (a worktree) is never itself walked as a top-level repo here."""
    if not os.path.isdir(dev_dir):
        return []
    repos = []
    for name in sorted(os.listdir(dev_dir)):
        top = os.path.join(dev_dir, name)
        if not os.path.isdir(top) or is_link(top):
            continue
        if os.path.isdir(os.path.join(top, ".git")):
            repos.append(top)
            continue
        try:
            children = sorted(os.listdir(top))
        except OSError:
            continue
        for cname in children:
            sub = os.path.join(top, cname)
            if os.path.isdir(sub) and not is_link(sub) and os.path.isdir(os.path.join(sub, ".git")):
                repos.append(sub)
    return repos


def _find_worktrees(repo_path):
    """Every worktree `git worktree list` knows about, besides the main one and those whose folder
    is gone. git resolves
    symlinks in the paths it reports; map a worktree back under repo_path's own (possibly
    symlinked) form, so it still sits under the machine's home for paths.neutral()."""
    code, out, _ = _run_git(["git", "-C", repo_path, "worktree", "list", "--porcelain"], GIT_TIMEOUT)
    if code != 0:
        return []
    blocks = [b.splitlines() for b in out.split("\n\n") if b.strip()]
    listed = [b[0][len("worktree "):] for b in blocks if not any(x.startswith("prunable") for x in b)]
    real_repo = os.path.realpath(repo_path)
    out_paths = []
    for p in map(os.path.normpath, listed):  # git writes C:/x on Windows
        if os.path.realpath(p) == real_repo:
            continue  # the main worktree itself
        if p.startswith(real_repo + os.sep):
            p = repo_path + p[len(real_repo):]
        out_paths.append(p)
    return out_paths


def cmd_git_scan(args, stdin):
    system = platform.system()
    repos = _find_repos(os.path.join(args["home"], "dev"))
    with ThreadPoolExecutor(WORKERS) as pool:
        groups = [[r, *wts] for r, wts in zip(repos, pool.map(_find_worktrees, repos))]
        warnings = {}
        for w in pool.map(lambda g: _fetch_repo(g, system), groups):
            warnings.update(w)
        items = [(p, "worktree" if i else "repo") for g in groups for i, p in enumerate(g)]
        return {"repos": list(pool.map(lambda it: _scan_one(*it, warnings[it[0]]), items))}


COMMANDS.update({"git_scan": cmd_git_scan})
