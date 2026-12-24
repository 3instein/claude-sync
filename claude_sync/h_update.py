"""Helper command for the update part: run `claude update` under the given home.
Joins the combined helper program after helper.py (Python 3.9)."""
import subprocess

try:
    from claude_sync.helper import COMMANDS, native_claude
except ImportError:  # inside the combined program the names already exist
    pass


def _update_version(binary):
    out = subprocess.run([binary, "--version"], capture_output=True, encoding="utf-8", errors="replace", timeout=20)
    return out.stdout.strip() or None


def cmd_claude_update(args, stdin):
    # Only the native install under the given home: never a claude found elsewhere on PATH.
    binary = native_claude(args["home"])
    if not binary:
        return {"found": False}
    before = _update_version(binary)
    try:
        out = subprocess.run([binary, "update"], capture_output=True, encoding="utf-8", errors="replace", timeout=180)
        code, tail = out.returncode, (out.stdout + out.stderr)[-500:]
    except subprocess.TimeoutExpired:
        code, tail = None, "timed out"
    return {"found": True, "before": before, "after": _update_version(binary), "code": code, "output": tail}


COMMANDS.update({"claude_update": cmd_claude_update})
