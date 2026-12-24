"""Runs on each machine, local or over SSH as one program with paths.py. See docs/contract.md."""
import glob
import hashlib
import io
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time

try:
    from claude_sync.model import Machine, CLI_ITEMS, DESKTOP_ITEMS, SKIP_NAMES, SKIP_PATHS, DEV_SKIP_DIRS
    from claude_sync.paths import *  # noqa: F401,F403
except ImportError:  # inside the combined program the names already exist
    pass

CACHE_REL = ".cache/claude-sync"
LOCK_NAME = "lock.json"
STATE_NAME = "state.json"
EXPECT_MEMBER = ".claude-sync-expect.json"


def _cache_root(m):
    return f"{m.home}/{CACHE_REL}"


def _mkdirs_secure(path, base):
    """Create path under base and force mode 700 on base and every folder down to it,
    because a file that leaks into ~/.cache/claude-sync must not be world/group readable."""
    os.makedirs(path, exist_ok=True)
    os.chmod(base, 0o700)
    rel = os.path.relpath(path, base)
    cur = base
    if rel != ".":
        for part in rel.split(os.sep):
            cur = os.path.join(cur, part)
            os.chmod(cur, 0o700)


def _atomic_write(path, data, mtime=None, mode=0o600):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, mode)
        if mtime is not None:
            os.utime(tmp, (mtime, mtime))
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def is_link(path):
    """A symlink, or a Windows junction (Python 3.12 or later knows those)."""
    return os.path.islink(path) or getattr(os.path, "isjunction", lambda p: False)(path)


def _powershell(script):
    """stdout of a PowerShell command, "" when it fails."""
    res = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                         capture_output=True, encoding="utf-8", errors="replace")
    return res.stdout.strip() if res.returncode == 0 else ""


def _exec_mode(bits):
    # rule 6: any execute bit on the source means the copy is written 700, else 600.
    return 0o700 if bits & 0o111 else 0o600


def _under_root(path, root):
    # catches a symlink escape that a string-only safe_key check cannot see.
    rp, rroot = os.path.realpath(path), os.path.realpath(root)
    return rp == rroot or rp.startswith(rroot + os.sep)


def _key_root_dir(key, m):
    if key.startswith("cli/"):
        return f"{m.home}/.claude"
    if key.startswith("dev/"):
        return f"{m.home}/dev"
    return m.desktop


def _expect_mismatch(target, exp, key=""):
    """rule 5: skip when the target exists and differs from exp, or exists when exp is null."""
    exists = os.path.exists(target)
    if exp is None:
        return exists
    if not exists:
        return False
    st = os.stat(target)
    size = _full_line_size(target, st.st_size) if classify(key) == "transcript" else st.st_size
    return [int(st.st_mtime), size] != list(exp)


def _full_line_size(path, size):
    """The inventory counts a transcript only up to its last full line, so compare the same way."""
    with open(path, "rb") as f:
        f.seek(max(0, size - (1 << 20)))
        tail = f.read()
        if b"\n" not in tail and size > len(tail):
            f.seek(0)
            tail = f.read()
    cut = tail.rfind(b"\n")
    return size - len(tail) + cut + 1 if cut >= 0 else 0


# --- info -----------------------------------------------------------------------------

def native_claude(home):
    """The native install of Claude Code under home, or None."""
    path = os.path.join(home, ".local", "bin", "claude.exe" if os.name == "nt" else "claude")
    return path if os.path.isfile(path) and os.access(path, os.X_OK) else None


def _find_claude_bin():
    # a non-interactive ssh shell has a short PATH, so also look in the usual install spot
    return shutil.which("claude") or native_claude(os.path.expanduser("~"))


def _pgrep(pattern, exact):
    try:
        res = subprocess.run(["pgrep", "-x" if exact else "-f", pattern], capture_output=True, text=True)
    except FileNotFoundError:
        return []
    if res.returncode != 0:
        return []
    return [int(p) for p in res.stdout.split()]


def split_windows_claude(procs):
    """(app is running, CLI pids). The desktop app and the CLI are both claude.exe on Windows, so
    only the folder tells them apart. A process with a hidden path counts as the app: that stops
    the sync instead of writing under a running app."""
    app, cli = False, []
    for p in procs:
        path = (p.get("ExecutablePath") or "").lower()
        if not path or "\\anthropicclaude\\" in path or "\\windowsapps\\" in path:
            app = True
        else:
            cli.append(p["ProcessId"])
    return app, cli


def _windows_claude():
    out = _powershell("ConvertTo-Json -Compress @(Get-CimInstance Win32_Process -Filter \"Name='claude.exe'\""
                      " | Select-Object ProcessId,ExecutablePath)")
    if not out:
        raise RuntimeError("could not list the Claude processes")  # never read a failure as "not running"
    return split_windows_claude(json.loads(out))


def _windows_desktop(home):
    """New builds of the app keep their data in Claude-Data, older ones in the package folder or AppData."""
    roaming = os.environ.get("APPDATA") or os.path.join(home, "AppData", "Roaming")
    local = os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
    default = os.path.join(roaming, "Claude")
    found = glob.glob(os.path.join(local, "Claude-Data", "claude_*"))
    found += glob.glob(os.path.join(local, "Packages", "Claude_*", "LocalCache", "Roaming", "Claude"))
    used = [d for d in [default, *found] if os.path.isdir(os.path.join(d, "claude-code-sessions"))]
    return max(used, key=lambda d: os.path.getmtime(os.path.join(d, "claude-code-sessions"))) if used else default


def cmd_info(args, stdin):
    home = os.path.expanduser("~")
    system = platform.system()
    if system == "Windows":
        desktop = _windows_desktop(home)
    else:
        desktop = (f"{home}/Library/Application Support/Claude" if system == "Darwin"
                   else f"{home}/.config/Claude")
    claude_bin = _find_claude_bin()
    version = None
    if claude_bin:
        try:
            out = subprocess.run([claude_bin, "--version"], capture_output=True, text=True, timeout=5)
            version = out.stdout.strip() or None
        except Exception:
            version = None
    if system == "Windows":
        app_running, cli_pids = _windows_claude()
    else:
        app_running = bool(_pgrep("Claude", exact=True) if system == "Darwin"
                           else _pgrep("/usr/lib/claude-desktop/claude-desktop", exact=False))
        cli_pids = [p for p in _pgrep("claude", exact=True) if p != os.getpid()]
    return {
        "hostname": socket.gethostname(),
        "home": home,
        "desktop": desktop,
        "platform": system,
        "claude_version": version,
        "app_running": app_running,
        "cli_pids": cli_pids,
    }


# --- inventory --------------------------------------------------------------------------

def _walk_root(base_dir, items, root, warnings):
    """Yield keys' rel path (posix separators) for every regular file under the given
    phase-1 items. A missing item is not a warning (a new machine can lack agents/); a
    symlinked item, an unreadable folder, or an os.walk error is (rule 7)."""
    for item in items:
        top = os.path.join(base_dir, item)
        if is_link(top):
            warnings.append(f"{root}/{item} is a symlink, skipped")
            continue
        if not os.path.exists(top):
            continue
        if os.path.isfile(top):
            if item not in SKIP_NAMES and not is_secret(item):
                yield item
            continue
        if not os.access(top, os.R_OK | os.X_OK):
            warnings.append(f"{root}/{item} is not readable, skipped")
            continue

        def onerror(exc, _item=item):
            warnings.append(f"error walking {root}/{_item}: {exc}")

        for dirpath, dirnames, filenames in os.walk(top, onerror=onerror):
            dirnames[:] = [d for d in dirnames
                           if d not in SKIP_NAMES and not is_link(os.path.join(dirpath, d))
                           and os.path.relpath(os.path.join(dirpath, d), base_dir).replace(os.sep, "/")
                           not in SKIP_PATHS]
            for fn in filenames:
                full = os.path.join(dirpath, fn)
                if fn in SKIP_NAMES or os.path.islink(full) or is_secret(fn):
                    continue
                yield os.path.relpath(full, base_dir).replace(os.sep, "/")


def _is_repo(path):
    # A worktree's ".git" is a file (a "gitdir: ..." pointer), a normal repo's is a folder.
    git = os.path.join(path, ".git")
    return os.path.isdir(git) or os.path.isfile(git)


def _walk_dev(m, warnings, dev_repos):
    """Yield rel paths (posix separators) of files under <home>/dev to sync: skip git
    repos and worktrees entirely except <repo>/.claude/settings.local.json, skip
    symlinks, SKIP_NAMES, secret files and the dependency folders in DEV_SKIP_DIRS.

    dev_repos collects the neutral path of every repo, worktree and dependency folder
    skipped, so the cli can tell a file that moved into one of those from a deletion."""
    top = os.path.join(m.home, "dev")
    if not os.path.exists(top):
        return
    if is_link(top):
        warnings.append("dev is a symlink, skipped")
        return
    if not os.access(top, os.R_OK | os.X_OK):
        warnings.append("dev is not readable, skipped")
        return

    def onerror(exc):
        warnings.append(f"error walking dev: {exc}")

    for dirpath, dirnames, filenames in os.walk(top, onerror=onerror):
        dirnames[:] = [d for d in dirnames if not is_link(os.path.join(dirpath, d))]
        if _is_repo(dirpath):
            dev_repos.append(neutral(dirpath, m))
            settings = os.path.join(dirpath, ".claude", "settings.local.json")
            if os.path.isfile(settings) and not os.path.islink(settings):
                yield os.path.relpath(settings, top).replace(os.sep, "/")
            dirnames[:] = []  # a repo's other files are git's job, not ours
            continue
        kept = []
        for d in dirnames:
            if d in DEV_SKIP_DIRS:
                dev_repos.append(neutral(os.path.join(dirpath, d), m))
            else:
                kept.append(d)
        dirnames[:] = kept
        for fn in filenames:
            full = os.path.join(dirpath, fn)
            if os.path.islink(full) or fn in SKIP_NAMES or is_secret(fn):
                continue
            yield os.path.relpath(full, top).replace(os.sep, "/")


def _cwds(data):
    for line in data.split(b"\n"):
        if b'"cwd"' in line:
            cwd = transcript_cwd(line + b"\n")
            if cwd:
                yield cwd


def _folder_cwd(folder_dir, folder, given_folders, m):
    """The folder's absolute and neutral cwd. Only a cwd whose folder name is this folder counts:
    a session moved to another folder keeps its old cwd on its first lines (seen on real data)."""
    try:
        names = sorted(f for f in os.listdir(folder_dir)
                        if f.endswith(".jsonl") and not os.path.islink(os.path.join(folder_dir, f)))
    except OSError:
        names = []
    known = given_folders.get(folder)
    if known and same_folder(folder_name(localize(known, m)), folder, m):  # the state's cwd keeps the key stable
        return localize(known, m), known
    for full in (False, True):  # the first 1 MB of each file first, whole files only if needed
        for name in names:
            with open(os.path.join(folder_dir, name), "rb") as fh:
                data = fh.read() if full else fh.read(1 << 20)
            for cwd in _cwds(data):
                if same_folder(folder_name(cwd), folder, m):
                    return cwd, neutral(cwd, m)
    neutral_cwd = given_folders.get(folder)
    if neutral_cwd:
        return localize(neutral_cwd, m), neutral_cwd
    return None, None


def _hash_entry(key, full, cache, hash_of):
    """[hash, mtime, size] for one file, reusing the cache when mtime and size match."""
    st = os.stat(full)
    mtime = int(st.st_mtime)
    cached = cache.get(key)
    # ponytail: a transcript with a partial last line is read each run; its cached size is shorter.
    if cached and cached[0] == mtime and cached[1] == st.st_size:
        return [cached[2], mtime, st.st_size]
    with open(full, "rb") as fh:
        data = fh.read()
    if classify(key) == "transcript":
        cut = data.rfind(b"\n")
        data = data[:cut + 1] if cut >= 0 else b""
    size = len(data)
    digest = cached[2] if (cached and cached[0] == mtime and cached[1] == size) else hash_of(key, data)
    return [digest, mtime, size]


def cmd_inventory(args, stdin):
    m = Machine("here", args["home"], args["desktop"])
    cache = json.loads(stdin.decode()) if stdin else {}
    given_folders = args.get("folders", {})
    prefixes = args.get("prefixes", ())  # rule 1: [home, desktop] pairs of all machines
    files, warnings, out_folders, folder_cwd_cache, dev_repos = {}, [], {}, {}, []

    def hash_of(key, data):
        return hashlib.sha256(normalize_bytes(key, data, m, prefixes=prefixes)).hexdigest()

    def handle(root, base_dir, items):
        for rel in _walk_root(base_dir, items, root, warnings):
            folder_cwd = None
            if root == "cli" and rel.startswith("projects/"):
                parts = rel.split("/", 2)
                folder = parts[1] if len(parts) >= 2 else None
                if folder not in folder_cwd_cache:
                    folder_dir = os.path.join(base_dir, "projects", folder)
                    folder_cwd_cache[folder] = _folder_cwd(folder_dir, folder, given_folders, m)
                folder_cwd, neutral_cwd = folder_cwd_cache[folder]
                if neutral_cwd:
                    out_folders[folder] = neutral_cwd
            key = key_for(root, rel, m, folder_cwd)
            if key is None:
                warnings.append(f"no key for {root}/{rel}")
                continue
            files[key] = _hash_entry(key, os.path.join(base_dir, rel), cache, hash_of)

    def handle_dev():
        dev_dir = os.path.join(m.home, "dev")
        for rel in _walk_dev(m, warnings, dev_repos):
            key = key_for("dev", rel, m, None)
            files[key] = _hash_entry(key, os.path.join(dev_dir, rel), cache, hash_of)

    handle("cli", f"{m.home}/.claude", CLI_ITEMS)
    handle("desktop", m.desktop, DESKTOP_ITEMS)
    handle_dev()
    return {"files": files, "folders": out_folders, "warnings": warnings, "dev_repos": sorted(set(dev_repos))}


# --- pack / apply / delete / undo -------------------------------------------------------

def cmd_pack(args, stdin):
    m = Machine("here", args["home"], args["desktop"])
    keys = json.loads(stdin)["keys"]  # rule 4: keys travel on stdin, not the ssh argument
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w|gz") as tar:
        for key in keys:
            if not safe_key(key):
                raise ValueError(f"unsafe key: {key}")
            if is_secret(key):  # rule 8: never pack a secret file's content
                raise ValueError(f"secret key: {key}")
            path = key_to_path(key, m)
            try:
                with open(path, "rb") as f:
                    data = f.read()
                st = os.stat(path)
            except FileNotFoundError:
                continue  # deleted since the file list; the cli sees it missing and skips the key
            if classify(key) == "transcript":
                cut = data.rfind(b"\n")
                data = data[:cut + 1] if cut >= 0 else b""
            info = tarfile.TarInfo(key)
            info.size = len(data)
            info.mtime = int(st.st_mtime)
            info.mode = _exec_mode(st.st_mode)  # rule 6
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _load_manifest(backup_dir):
    p = f"{backup_dir}/manifest.json"
    return json.loads(open(p, "rb").read()) if os.path.isfile(p) else {}


def _backup(target, key, backup_dir, root, manifest):
    """Record the file as it was before this run. A run can write one key more than once,
    so only the first call keeps a backup: undo must restore the state before the run."""
    if key in manifest:
        return
    backup_path = None
    if os.path.exists(target):
        backup_path = f"{backup_dir}/{key}"
        _mkdirs_secure(os.path.dirname(backup_path), root)
        shutil.copy2(target, backup_path)
    manifest[key] = {"path": target, "backup": backup_path, "written": None}


def cmd_apply(args, stdin):
    dst = Machine("here", args["home"], args["desktop"])
    src = Machine("there", args["src"]["home"], args["src"]["desktop"])
    run_id = args["run_id"]
    root = _cache_root(dst)
    backup_dir = f"{root}/backup/{run_id}"
    _mkdirs_secure(backup_dir, root)
    written, errors, skipped = {}, [], []
    manifest = _load_manifest(backup_dir)
    expect = {}
    with tarfile.open(fileobj=io.BytesIO(stdin), mode="r:gz") as tar:
        for i, member in enumerate(tar):
            if not member.isfile():
                continue
            try:
                data = tar.extractfile(member).read()
                if i == 0 and member.name == EXPECT_MEMBER:  # rule 5
                    expect = json.loads(data) if data else {}
                    continue
                mode = _exec_mode(member.mode)  # rule 6
                if member.name.startswith("conflicts/"):
                    rel = member.name[len("conflicts/"):]
                    if not safe_key(rel):  # rule 3
                        errors.append(f"{member.name}: unsafe key")
                        continue
                    if is_secret(rel):  # rule 8
                        errors.append(f"{member.name}: secret key")
                        continue
                    target = f"{root}/conflicts/{run_id}/{rel}"
                    if not _under_root(target, f"{root}/conflicts/{run_id}"):
                        errors.append(f"{member.name}: target escapes its root")
                        continue
                    _mkdirs_secure(os.path.dirname(target), root)
                    _atomic_write(target, data, mtime=member.mtime, mode=mode)
                    continue
                key = member.name
                if not safe_key(key):  # rule 3
                    errors.append(f"{key}: unsafe key")
                    continue
                if is_secret(key):  # rule 8: never write a secret file's content
                    errors.append(f"{key}: secret key")
                    continue
                target = key_to_path(key, dst)
                if not _under_root(target, _key_root_dir(key, dst)):
                    errors.append(f"{key}: target escapes its root")
                    continue
                if key in expect and _expect_mismatch(target, expect[key], key):  # rule 5
                    skipped.append(key)
                    continue
                if is_windows(src) and not is_windows(dst):
                    # Windows has no execute bit: keep the one the file has here, and give one to a new script.
                    old = os.stat(target).st_mode if os.path.exists(target) else 0o100 * data.startswith(b"#!")
                    mode = _exec_mode(old)
                localized = localize_bytes(key, data, src, dst)
                _backup(target, key, backup_dir, root, manifest)
                _atomic_write(target, localized, mtime=member.mtime, mode=mode)
                manifest[key]["written"] = [int(member.mtime), len(localized)]
                written[key] = [int(member.mtime), len(localized)]
            except Exception as e:
                errors.append(f"{member.name}: {e}")
    _atomic_write(f"{backup_dir}/manifest.json", json.dumps(manifest).encode())
    return {"written": written, "errors": errors, "skipped": skipped}


def cmd_delete(args, stdin):
    m = Machine("here", args["home"], args["desktop"])
    run_id = args["run_id"]
    payload = json.loads(stdin)  # rule 4: keys (and expect) travel on stdin
    keys, expect = payload["keys"], payload.get("expect", {})
    root = _cache_root(m)
    backup_dir = f"{root}/backup/{run_id}"
    _mkdirs_secure(backup_dir, root)
    deleted, errors, skipped = [], [], []
    manifest = _load_manifest(backup_dir)
    for key in keys:
        try:
            if not safe_key(key):  # rule 3
                errors.append(f"{key}: unsafe key")
                continue
            target = key_to_path(key, m)
            if key in expect and _expect_mismatch(target, expect[key], key):  # rule 5
                skipped.append(key)
                continue
            _backup(target, key, backup_dir, root, manifest)
            if os.path.exists(target):
                os.remove(target)
                deleted.append(key)
        except Exception as e:
            errors.append(f"{key}: {e}")
    _atomic_write(f"{backup_dir}/manifest.json", json.dumps(manifest).encode())
    return {"deleted": deleted, "errors": errors, "skipped": skipped}


def cmd_undo(args, stdin):
    m = Machine("here", args["home"], args["desktop"])
    run_id = args["run_id"]  # rule 9: no more "newest run" fallback
    root = _cache_root(m)
    backup_dir = f"{root}/backup/{run_id}"
    mf_path = f"{backup_dir}/manifest.json"
    if not os.path.isfile(mf_path):
        return {"restored": [], "removed": [], "skipped": []}
    manifest = json.loads(open(mf_path, "rb").read())
    undo_dir = f"{root}/backup/undo-{run_id}"
    restored, removed, skipped = [], [], []
    for key, info in manifest.items():
        target, backup, wrote = info["path"], info["backup"], info.get("written")
        exists = os.path.exists(target)
        current = [int(os.stat(target).st_mtime), os.stat(target).st_size] if exists else None
        # rule 9: skip a file that changed since the run instead of clobbering the change.
        if (wrote is None and exists) or (wrote is not None and current != list(wrote)):
            skipped.append(key)
            continue
        if exists:
            # rule 9: never remove or overwrite without a safety copy of the current file first.
            safety = f"{undo_dir}/{key}"
            _mkdirs_secure(os.path.dirname(safety), root)
            shutil.copy2(target, safety)
        if backup:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            shutil.copy2(backup, target)
            restored.append(target)
        elif exists:
            os.remove(target)
            removed.append(target)
    return {"restored": restored, "removed": removed, "skipped": skipped, "keys": sorted(manifest)}


def cmd_prune(args, stdin):
    m = Machine("here", args["home"], args["desktop"])
    backup_root = f"{_cache_root(m)}/backup"
    cutoff = time.time() - args["days"] * 86400
    removed = []
    if os.path.isdir(backup_root):
        for rid in os.listdir(backup_root):
            p = f"{backup_root}/{rid}"
            if os.path.isdir(p) and os.path.getmtime(p) < cutoff:
                shutil.rmtree(p)
                removed.append(rid)
    return {"removed": removed}


# --- lock / state / proc_alive -----------------------------------------------------------

def cmd_lock_read(args, stdin):
    p = f"{_cache_root(Machine('here', args['home'], args['desktop']))}/{LOCK_NAME}"
    return {"lock": json.loads(open(p, "rb").read()) if os.path.isfile(p) else None}


def cmd_lock_write(args, stdin):
    m = Machine("here", args["home"], args["desktop"])
    root = _cache_root(m)
    _mkdirs_secure(root, root)
    path = f"{root}/{LOCK_NAME}"
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)  # rule 8: atomic create
    except FileExistsError:
        existing = json.loads(open(path, "rb").read()) if os.path.isfile(path) else None
        return {"ok": False, "lock": existing}
    with os.fdopen(fd, "wb") as f:
        f.write(json.dumps(args["lock"]).encode())
    os.chmod(path, 0o600)
    return {"ok": True, "lock": args["lock"]}


def cmd_lock_remove(args, stdin):
    p = f"{_cache_root(Machine('here', args['home'], args['desktop']))}/{LOCK_NAME}"
    if os.path.isfile(p):
        os.remove(p)
    return {"lock": None}


def cmd_state_read(args, stdin):
    p = f"{_cache_root(Machine('here', args['home'], args['desktop']))}/{STATE_NAME}"
    return {"state": json.loads(open(p, "rb").read()) if os.path.isfile(p) else None}


def cmd_state_write(args, stdin):
    root = _cache_root(Machine("here", args["home"], args["desktop"]))
    _mkdirs_secure(root, root)
    _atomic_write(f"{root}/{STATE_NAME}", stdin)
    return {"state": json.loads(stdin)}


def proc_start(pid):
    """When the process started, "" when it does not run. With the pid, it names one process.
    No os.kill(pid, 0) here: on Windows that sends Ctrl+C instead of testing the pid."""
    if os.name == "nt":
        return _powershell(f"(Get-Process -Id {int(pid)}).StartTime.ToFileTimeUtc()")
    res = subprocess.run(["ps", "-o", "lstart=", "-p", str(int(pid))], capture_output=True, text=True)
    return res.stdout.strip() if res.returncode == 0 else ""


def cmd_proc_alive(args, stdin):
    start = proc_start(args["pid"])
    return {"alive": start != "" and start == args["start"]}


COMMANDS = {
    "info": cmd_info,
    "inventory": cmd_inventory,
    "pack": cmd_pack,
    "apply": cmd_apply,
    "delete": cmd_delete,
    "lock_read": cmd_lock_read,
    "lock_write": cmd_lock_write,
    "lock_remove": cmd_lock_remove,
    "proc_alive": cmd_proc_alive,
    "state_read": cmd_state_read,
    "state_write": cmd_state_write,
    "undo": cmd_undo,
    "prune": cmd_prune,
}


def main(argv: list) -> int:
    """argv = [command, json args], and the bulk input is the rest of stdin. Writes the result to stdout."""
    command = argv[0]
    args = json.loads(argv[1]) if len(argv) > 1 and argv[1] else {}
    stdin = sys.stdin.buffer.read()
    try:
        result = COMMANDS[command](args, stdin)
    except Exception as e:
        sys.stderr.write(f"{type(e).__name__}: {e}\n")
        return 1
    if command == "pack":
        sys.stdout.buffer.write(result)
    else:
        sys.stdout.buffer.write(json.dumps(result).encode())
    return 0

