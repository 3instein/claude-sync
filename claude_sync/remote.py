"""Runs helper commands locally or on the other machine over SSH. See docs/contract.md."""
import base64
import json
import shlex
import subprocess
import sys
import zlib
from pathlib import Path

SSH_OPTS = ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ForwardAgent=no"]


# The program comes on the first line of stdin and its JSON args on the second. cmd.exe on Windows cuts
# a command line at 8191 characters. The quoting below is the same in sh, cmd.exe and PowerShell.
BOOTSTRAP = "import sys,zlib,base64;exec(zlib.decompress(base64.b64decode(sys.stdin.buffer.readline())))"
# Windows has no python3 command (or only a Store stub), and "py -3" is its launcher.
PYTHONS = ("python3", "py -3", "python")


class RemoteError(Exception):
    pass


class Runner:
    def __init__(self, host: str | None):
        self.host = host
        self.python = PYTHONS[0]

    def call(self, command: str, args: dict, stdin: bytes = b"") -> bytes:
        payload = program().encode() + b"\n" + json.dumps(args).encode() + b"\n" + stdin
        # info is the first call of every run and only reads, so it can look for the Python that works.
        pythons = PYTHONS if self.host and command == "info" else (self.python,)
        errors = []
        for python in pythons:
            proc = subprocess.run(self._argv(python, command), input=payload, capture_output=True)
            if proc.returncode == 0:
                self.python = python
                return proc.stdout
            errors.append(proc.stderr.decode(errors="replace"))
            if proc.returncode == 255:  # ssh itself failed: the other machine is not reachable
                break
        missing = ("not found", "not recognized")  # a Python name that this machine does not have
        raise RemoteError(next((e for e in errors if not any(w in e for w in missing)), errors[0]))

    def _argv(self, python: str, command: str) -> list:
        if self.host is None:
            return [sys.executable, "-c", BOOTSTRAP, command]
        return ["ssh", *SSH_OPTS, self.host, f'{python} -c "{BOOTSTRAP}" {shlex.quote(command)}']


def program() -> str:
    """The combined program on one line: model.py + paths.py + helper.py + h_*.py source."""
    here = Path(__file__).parent
    # A non-interactive SSH login on the Mac gets /usr/bin/python3 (3.9), so the program
    # must parse there: postponed annotations make `str | None` legal on 3.9.
    # The program must not import the claude_sync package from the working folder, which
    # may hold another version: drop the -c entry ("") from sys.path first.
    # Part helpers (h_*.py) come after helper.py and add their commands to COMMANDS.
    names = ["model.py", "paths.py", "helper.py"] + sorted(p.name for p in here.glob("h_*.py"))
    src = ("from __future__ import annotations\nimport sys\nsys.path[:] = [p for p in sys.path if p]\n"
           + "\n".join((here / name).read_text() for name in names)
           + "\nsys.exit(main([sys.argv[1], sys.stdin.buffer.readline().decode()]))\n")
    return base64.b64encode(zlib.compress(src.encode(), 9)).decode()
