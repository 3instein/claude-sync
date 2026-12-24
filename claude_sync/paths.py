"""Machine-neutral paths, keys, path fields and hashes. See docs/contract.md."""
import fnmatch
import json
import re

try:
    from claude_sync.model import Machine, HOME_TOKEN, DESKTOP_TOKEN
except ImportError:  # inside the combined helper program
    pass


# ---- folder_name ----

def _java_hash_code(s: str) -> int:
    """Java's String.hashCode: h = 31*h + ord(c), 32-bit signed overflow."""
    h = 0
    for ch in s:
        h = (31 * h + ord(ch)) & 0xFFFFFFFF
    return h - 0x100000000 if h >= 0x80000000 else h


def _base36(n: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    if n == 0:
        return "0"
    out = []
    while n:
        n, r = divmod(n, 36)
        out.append(digits[r])
    return "".join(reversed(out))


def _slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", s)


def folder_name(cwd: str) -> str:
    """Claude Code's project folder name for cwd, with the 200-character cut and hash."""
    slug = _slug(cwd)
    if len(slug) > 200:
        slug = slug[:200] + "-" + _base36(abs(_java_hash_code(cwd)))
    return slug


# ---- Windows ----

def is_windows(m: "Machine") -> bool:
    """The home folder tells: C:\\Users\\r. So each side knows the other side's path rules."""
    return re.match(r"[A-Za-z]:[\\/]", m.home) is not None


def is_abs(path: str) -> bool:
    """Absolute on any machine, whichever one runs this."""
    return path.startswith("/") or re.match(r"[A-Za-z]:[\\/]", path) is not None


def _win_slashes(path: str) -> str:
    """C:\\x, C:/x and Git Bash's /c/x name one folder: give all of them the C:/x form."""
    return re.sub(r"^/([A-Za-z])/", r"\1:/", path.replace("\\", "/"))


def same_folder(a: str, b: str, m: "Machine") -> bool:
    return a.lower() == b.lower() if is_windows(m) else a == b


_WIN_RESERVED = re.compile(r"(con|prn|aux|nul|com[1-9]|lpt[1-9])(\.|$)", re.IGNORECASE)


def windows_ok(key: str) -> bool:
    """False when a file name in key cannot exist on Windows. ":" and "\\" matter most: they
    would write a hidden data stream or another folder instead of failing."""
    rest = key.split("/", 1)[-1]
    if key.startswith("cli/projects/"):
        rest = _split_token(key[len("cli/projects/"):])[1]  # the token becomes a slug, which is safe
    return not any(re.search(r'[<>:"|?*\\\x00-\x1f]', s) or s.endswith((".", " ")) or _WIN_RESERVED.match(s)
                   for s in rest.split("/"))


# ---- neutral paths ----

def _tail(path: str, prefix: str, win: bool) -> "str | None":
    """What follows prefix in path ("" or "/..."), or None when path is not under it."""
    if win:
        path, prefix = _win_slashes(path), _win_slashes(prefix)
    head, tail = path[:len(prefix)], path[len(prefix):]
    same = head.lower() == prefix.lower() if win else head == prefix
    return tail if same and tail[:1] in ("", "/") else None


def neutral(path: str, m: "Machine") -> str:
    """Absolute path on m to neutral form. Paths outside home stay the same."""
    for prefix, token in ((m.desktop, DESKTOP_TOKEN), (m.home, HOME_TOKEN)):
        tail = _tail(path, prefix, is_windows(m))
        if tail is not None:
            return token + tail
    return path


def localize(npath: str, m: "Machine") -> str:
    """Neutral path to an absolute path on m."""
    for token, prefix in ((DESKTOP_TOKEN, m.desktop), (HOME_TOKEN, m.home)):
        tail = _tail(npath, token, False)
        if tail is not None:
            return prefix + (tail.replace("/", "\\") if is_windows(m) else tail)
    return npath


def _neutral_file(path: str, m: "Machine") -> str:
    """neutral() for a field that is always a file path, so a relative one changes too."""
    return path.replace("\\", "/") if is_windows(m) and not is_abs(path) else neutral(path, m)


def _localize_file(npath: str, m: "Machine") -> str:
    relative = not is_abs(npath) and npath[:1] != HOME_TOKEN and not npath.startswith(DESKTOP_TOKEN)
    return npath.replace("/", "\\") if is_windows(m) and relative else localize(npath, m)


# ---- slug form of the prefixes, for the "[...]" key when cwd is unknown ----

def _neutral_slug(folder: str, m: "Machine") -> str:
    for prefix, token in ((_slug(m.desktop), DESKTOP_TOKEN), (_slug(m.home), HOME_TOKEN)):
        if same_folder(folder[:len(prefix)], prefix, m) and folder[len(prefix):][:1] in ("", "-"):
            return token + folder[len(prefix):]
    return folder


def _localize_slug(slug: str, m: "Machine") -> str:
    for token, prefix in ((DESKTOP_TOKEN, _slug(m.desktop)), (HOME_TOKEN, _slug(m.home))):
        if slug == token or slug.startswith(token + "-"):
            return prefix + slug[len(token):]
    return slug


# ---- keys ----

# A cwd can itself contain "{", "}", "[" or "]" (or "%"), which would otherwise be
# mistaken for the token's own delimiters. Escape them inside a token's content.
_TOKEN_ESCAPES = (("{", "%7B"), ("}", "%7D"), ("[", "%5B"), ("]", "%5D"))


def _escape_token(s: str) -> str:
    s = s.replace("%", "%25")  # escape literal "%" first, before it appears in an escape
    for ch, esc in _TOKEN_ESCAPES:
        s = s.replace(ch, esc)
    return s


def _unescape_token(s: str) -> str:
    for ch, esc in _TOKEN_ESCAPES:
        s = s.replace(esc, ch)
    s = s.replace("%25", "%")  # undo the "%" escape last, after the others are gone
    return s


def key_for(root: str, rel: str, m: "Machine", folder_cwd: str | None) -> str | None:
    """Key for the file at <root dir of m>/<rel>. folder_cwd is the absolute cwd of the
    project folder when rel is under projects/. None when no key is possible."""
    if root == "cli" and rel.startswith("projects/"):
        folder, _, rest = rel[len("projects/"):].partition("/")
        if folder_cwd is not None:
            token = "{" + _escape_token(neutral(folder_cwd, m)) + "}"
        elif len(folder) <= 200:
            token = "[" + _escape_token(_neutral_slug(folder, m)) + "]"
        else:
            return None
        return f"cli/projects/{token}/{rest}"
    return f"{root}/{rel}"


def _split_token(remainder: str) -> tuple[str, str]:
    """Split "<{...} or [...]>/<rest>" into the token and the rest.

    Safe because a token's content has its own "{}[]" escaped, so the first
    unescaped closing character is always the real end of the token.
    """
    end_char = "}" if remainder.startswith("{") else "]"
    end = remainder.index(end_char)
    token, rest = remainder[:end + 1], remainder[end + 1:]
    if rest.startswith("/"):
        rest = rest[1:]
    return token, rest


def _resolve_folder(token: str, m: "Machine") -> str:
    content = _unescape_token(token[1:-1])
    if token.startswith("{"):
        return folder_name(localize(content, m))
    return _localize_slug(content, m)


def safe_key(key: str) -> bool:
    """False for a key that could escape its root: empty/"."/".." segments, a
    leading "/", a NUL, or a root other than cli/desktop/dev."""
    if "\0" in key:
        return False
    segments = key.split("/")
    if segments[0] not in ("cli", "desktop", "dev"):
        return False
    return all(seg not in ("", ".", "..") for seg in segments)


def key_to_path(key: str, m: "Machine") -> str:
    """Absolute path on m for key."""
    if not safe_key(key):
        raise ValueError(f"unsafe key: {key}")
    if is_windows(m) and not windows_ok(key):
        raise ValueError(f"name not allowed on Windows: {key}")
    root, rest = key.split("/", 1)
    if root == "cli":
        base = m.home + "/.claude"
    elif root == "dev":
        base = m.home + "/dev"
    else:
        base = m.desktop
    if root == "cli" and rest.startswith("projects/"):
        token, path_rest = _split_token(rest[len("projects/"):])
        folder = _resolve_folder(token, m)
        return f"{base}/projects/{folder}/{path_rest}" if path_rest else f"{base}/projects/{folder}"
    return f"{base}/{rest}"


# ---- file kinds ----

def _is_dev_settings_local(key: str) -> bool:
    return key.startswith("dev/") and key.endswith("/.claude/settings.local.json")


def classify(key: str) -> str:
    """transcript | session | json | raw"""
    if key.startswith("cli/projects/") and key.endswith(".jsonl"):
        return "transcript"
    if fnmatch.fnmatch(key, "desktop/claude-code-sessions/*/*/local_*.json"):
        return "session"
    if (key == "cli/settings.json" or _is_dev_settings_local(key)
            or fnmatch.fnmatch(key, "desktop/claude-code-sessions/*/*/archived-sessions.idx")):
        return "json"
    return "raw"


def is_exec(key: str) -> bool:
    if key == "cli/settings.json" or _is_dev_settings_local(key):
        return True
    return key.startswith(("cli/skills/", "cli/agents/", "cli/commands/"))


# ---- secret files: never synced, see docs/contract.md `dev` and `secrets` ----

_SECRET_PATTERNS = (
    ".env*", "*.pem", "*.key", "*.p12", "id_rsa*", "id_ed25519*", "id_ecdsa*", "token.json",
    "client_secret*.json", "credentials", "credentials*.json", "service_account*.json",
    "*-sa.json", "*service-account*.json", ".npmrc", ".netrc", "*.jks", "*.keystore",
    ".pgpass", ".git-credentials", "*.tfvars", "auth.json",
)


def is_secret(name_or_path: str) -> bool:
    """True when the file name matches a secret pattern. Matched on the name only,
    so a full path works the same as a bare file name."""
    name = name_or_path.rsplit("/", 1)[-1]
    return any(fnmatch.fnmatch(name, p) for p in _SECRET_PATTERNS)


def transcript_cwd(data: bytes) -> str | None:
    """cwd of the first transcript line that has one."""
    for raw in data.split(b"\n"):
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("cwd"), str):
            return obj["cwd"]
    return None


# ---- transcript line fields ----

def _map_transcript_fields(obj: dict, fn, file_fn):
    """Apply fn to every folder field in one transcript line, and file_fn to every field that
    names a tracked file (which can be relative). Returns (new_obj, found)."""
    obj = dict(obj)
    found = False

    if isinstance(obj.get("cwd"), str):
        obj["cwd"] = fn(obj["cwd"])
        found = True

    scc = obj.get("serverClassifierContext")
    if isinstance(scc, dict) and isinstance(scc.get("context"), dict):
        ctx = dict(scc["context"])
        ctx_changed = False
        if isinstance(ctx.get("live_cwd"), str):
            ctx["live_cwd"] = fn(ctx["live_cwd"])
            ctx_changed = True
        gs = ctx.get("git_state")
        if isinstance(gs, dict) and isinstance(gs.get("cwd"), str):
            gs = dict(gs)
            gs["cwd"] = fn(gs["cwd"])
            ctx["git_state"] = gs
            ctx_changed = True
        if ctx_changed:
            scc = dict(scc)
            scc["context"] = ctx
            obj["serverClassifierContext"] = scc
            found = True

    att = obj.get("attachment")
    if isinstance(att, dict) and isinstance(att.get("snapshot"), dict) \
            and isinstance(att["snapshot"].get("workingDirectory"), str):
        snap = dict(att["snapshot"])
        snap["workingDirectory"] = fn(snap["workingDirectory"])
        att = dict(att)
        att["snapshot"] = snap
        obj["attachment"] = att
        found = True

    if isinstance(obj.get("trackingPath"), str):
        obj["trackingPath"] = file_fn(obj["trackingPath"])
        found = True

    backup = obj.get("backup")
    if isinstance(backup, dict) and isinstance(backup.get("realParentDir"), str):
        backup = dict(backup)
        backup["realParentDir"] = fn(backup["realParentDir"])
        obj["backup"] = backup
        found = True

    snap_top = obj.get("snapshot")
    if isinstance(snap_top, dict) and isinstance(snap_top.get("trackedFileBackups"), dict):
        new_tfb = {}
        for k, v in snap_top["trackedFileBackups"].items():
            new_k = file_fn(k)
            if isinstance(v, dict) and isinstance(v.get("realParentDir"), str):
                v = dict(v)
                v["realParentDir"] = fn(v["realParentDir"])
            new_tfb[new_k] = v
        snap_top = dict(snap_top)
        snap_top["trackedFileBackups"] = new_tfb
        obj["snapshot"] = snap_top
        found = True

    return obj, found


def _rewrite_transcript(data: bytes, fn, file_fn) -> bytes:
    """Re-serialize each transcript line whose path fields fn touches; keep other lines' bytes.

    For .jsonl input, data may lack a final newline (a partial last line); that line
    is kept as-is if it does not parse, so a cut-off tail never crashes this.
    """
    text = data.decode("utf-8", "surrogateescape")
    trailing = text.endswith("\n")
    lines = text.split("\n")
    if trailing:
        lines.pop()
    out = []
    for raw in lines:
        if raw == "":
            out.append(raw)
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            out.append(raw)
            continue
        if not isinstance(obj, dict):
            out.append(raw)
            continue
        new_obj, found = _map_transcript_fields(obj, fn, file_fn)
        out.append(json.dumps(new_obj, ensure_ascii=False, separators=(",", ":")) if found else raw)
    result = "\n".join(out)
    if trailing:
        result += "\n"
    return result.encode("utf-8", "surrogateescape")


# ---- session fields ----

def _map_session(obj: dict, fn) -> dict:
    obj = dict(obj)
    if isinstance(obj.get("cwd"), str):
        obj["cwd"] = fn(obj["cwd"])
    if isinstance(obj.get("originCwd"), str):
        obj["originCwd"] = fn(obj["originCwd"])
    if isinstance(obj.get("scratchPromptRecents"), list):
        obj["scratchPromptRecents"] = [fn(x) if isinstance(x, str) else x
                                        for x in obj["scratchPromptRecents"]]
    return obj


# ---- settings.json: prefix occurs anywhere in any string, at a path boundary ----

def _scan_replace(text: str, old: str, new: str) -> str:
    if not old:
        return text
    # Both ends at a boundary: "/Users/r" must not match inside "/x/Users/r" or "/Users/r2".
    return re.sub(r"(?<![\w.~/-])" + re.escape(old) + r"(?=/|\Z|[^\w.-])", lambda _: new, text)


def _win_text(text: str, prefix: str, token: str) -> str:
    """Every spelling of prefix (C:\\x, C:/x, /c/x, any case) to token, and the rest of that path to "/"."""
    drive, *names = re.split(r"[\\/]+", prefix)
    body = r"[\\/]+".join(re.escape(n) for n in names)
    pattern = (rf"(?<![\w.~/-])(?:{drive}[\\/]+|/{drive[0]}/){body}(?=[\\/]|\Z|[^\w.-])"
               r"""((?:[\\/]+[^\s"'\\/<>|:*?,;()]*)*)""")
    return re.sub(pattern, lambda g: token + g.group(1).replace("\\", "/"), text, flags=re.IGNORECASE)


def _neutral_text(text: str, m: "Machine") -> str:
    if is_windows(m):
        return _win_text(_win_text(text, m.desktop, DESKTOP_TOKEN), m.home, HOME_TOKEN)
    text = _scan_replace(text, m.desktop, DESKTOP_TOKEN)
    return _scan_replace(text, m.home, HOME_TOKEN)


def _localize_text(text: str, m: "Machine") -> str:
    # On Windows, hooks run in Git Bash, which drops "\\". C:/x works there and in cmd.exe.
    desktop, home = (p.replace("\\", "/") if is_windows(m) else p for p in (m.desktop, m.home))
    text = _scan_replace(text, DESKTOP_TOKEN, desktop)
    return _scan_replace(text, HOME_TOKEN, home)


def _map_settings(obj, fn):
    if isinstance(obj, dict):
        return {k: _map_settings(v, fn) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_map_settings(v, fn) for v in obj]
    if isinstance(obj, str):
        return fn(obj)
    return obj


# ---- hashes and localization ----

def _loose_neutral(data: bytes, prefixes) -> bytes:
    """Also fold free text mentioning any machine's home or desktop folder to the
    same token. The migration rewrote such text outside path fields, so two
    copies that are otherwise identical can still differ there (see contract).
    Longest prefix first, so one prefix cannot shadow a longer one that starts
    the same way.
    """
    text = data.decode("utf-8", "surrogateescape")
    desktops = sorted({d for _, d in prefixes if d}, key=len, reverse=True)
    homes = sorted({h for h, _ in prefixes if h}, key=len, reverse=True)
    # Right boundary only: inside JSON strings a path often follows "\\n" or "file://",
    # and a left boundary would miss it. This form is used only for hashes.
    for d in desktops:
        text = re.sub(re.escape(d) + r"(?=/|\Z|[^\w.-])", DESKTOP_TOKEN, text)
    for h in homes:
        text = re.sub(re.escape(h) + r"(?=/|\Z|[^\w.-])", HOME_TOKEN, text)
    return text.encode("utf-8", "surrogateescape")


def normalize_bytes(key: str, data: bytes, m: "Machine", prefixes=()) -> bytes:
    """Neutral form of the content, the input of FileInfo.hash. `prefixes` is a
    list of [home, desktop] pairs of all machines, for the loose text pass."""
    kind = classify(key)
    if kind == "raw":
        result = data
    elif kind == "transcript":
        result = _rewrite_transcript(data, lambda p: neutral(p, m), lambda p: _neutral_file(p, m))
    else:
        obj = json.loads(data)
        if kind == "session":
            obj = _map_session(obj, lambda p: neutral(p, m))
        elif key == "cli/settings.json" or _is_dev_settings_local(key):
            obj = _map_settings(obj, lambda s: _neutral_text(s, m))
        result = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if prefixes:
        result = _loose_neutral(result, prefixes)
    return result


def localize_bytes(key: str, data: bytes, src: "Machine", dst: "Machine") -> bytes:
    """Content from src written for dst: only path fields change."""
    kind = classify(key)
    if kind == "raw":
        return data
    if kind == "transcript":
        return _rewrite_transcript(data, lambda p: localize(neutral(p, src), dst),
                                   lambda p: _localize_file(_neutral_file(p, src), dst))
    if kind == "session":
        obj = _map_session(json.loads(data), lambda p: localize(neutral(p, src), dst))
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if key == "cli/settings.json" or _is_dev_settings_local(key):
        obj = _map_settings(json.loads(data), lambda s: _localize_text(_neutral_text(s, src), dst))
        # settings.json is edited by hand, so it keeps the indented form Claude Code writes.
        return (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    return data  # json kind other than settings.json/settings.local.json: no path fields to change
