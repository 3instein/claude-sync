"""Windows as one of the two machines. The path rules follow the home folder, not the system that
runs them, so most tests run anywhere: on the Mac, "C:\\Users\\rey" is a legal folder name, and the
end-to-end tests run a real sync into it."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

from claude_sync import cli, helper, p_git, p_mcp, p_secrets, paths, remote
from claude_sync.model import Machine

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OLD = int(time.time()) - 3600
WIN = Machine("windows-pc", r"C:\Users\rey", r"C:\Users\rey\AppData\Roaming\Claude", "win")
MAC = Machine("here", "/Users/r", "/Users/r/Library/Application Support/Claude", "mac")


class Paths(unittest.TestCase):
    def test_every_spelling_is_one_neutral_path(self):
        for p in (r"C:\Users\rey\dev\x", "C:/Users/rey/dev/x", "/c/Users/rey/dev/x", r"c:\users\REY\dev\x"):
            self.assertEqual(paths.neutral(p, WIN), "~/dev/x", p)
        self.assertEqual(paths.neutral(r"C:\Users\rey2\x", WIN), r"C:\Users\rey2\x")
        self.assertEqual(paths.neutral(WIN.desktop + r"\scratch-workspaces\a", WIN), "{desktop}/scratch-workspaces/a")

    def test_localize_uses_backslashes(self):
        self.assertEqual(paths.localize("~/dev/x", WIN), r"C:\Users\rey\dev\x")
        self.assertEqual(paths.localize("/opt/x", WIN), "/opt/x")

    def test_project_folder_name_and_key(self):
        self.assertEqual(paths.folder_name(r"C:\Users\rey\dev\x"), "C--Users-rey-dev-x")
        key = paths.key_for("cli", "projects/C--Users-rey-dev-x/s.jsonl", WIN, r"C:\Users\rey\dev\x")
        self.assertEqual(key, "cli/projects/{~/dev/x}/s.jsonl")
        self.assertEqual(paths.key_to_path(key, MAC), "/Users/r/.claude/projects/-Users-r-dev-x/s.jsonl")
        self.assertEqual(paths.key_for("cli", "projects/c--Users-rey-dev-x/m.md", WIN, None), "cli/projects/[~-dev-x]/m.md")

    def test_names_that_windows_cannot_hold(self):
        for bad in ("dev/a:b.md", "dev/x/..\\..\\evil", "dev/con", "dev/NUL.txt", "dev/a.", "cli/plans/what?.md"):
            self.assertFalse(paths.windows_ok(bad), bad)
            with self.assertRaises(ValueError):
                paths.key_to_path(bad, WIN)
        for good in ("dev/console.md", "cli/projects/{D:\\work}/s.jsonl", "cli/file-history/s/ab12@v1"):
            self.assertTrue(paths.windows_ok(good), good)


class Content(unittest.TestCase):
    def test_transcript_round_trip(self):
        line = {"cwd": "/Users/r/dev/x", "trackingPath": "src/a.ts",
                "snapshot": {"trackedFileBackups": {"src/a.ts": {"realParentDir": "/Users/r/dev/x/src"},
                                                    "/Users/r/.zshrc": {}}}}
        data = json.dumps(line, separators=(",", ":")).encode() + b"\n"
        key = "cli/projects/{~/dev/x}/s.jsonl"
        there = paths.localize_bytes(key, data, MAC, WIN)
        obj = json.loads(there)
        self.assertEqual(obj["cwd"], r"C:\Users\rey\dev\x")
        self.assertEqual(obj["trackingPath"], r"src\a.ts")
        self.assertEqual(set(obj["snapshot"]["trackedFileBackups"]), {r"src\a.ts", r"C:\Users\rey\.zshrc"})
        self.assertEqual(paths.localize_bytes(key, there, WIN, MAC), data)
        self.assertEqual(paths.normalize_bytes(key, data, MAC), paths.normalize_bytes(key, there, WIN))

    def test_settings_get_forward_slashes(self):
        """Hooks run in Git Bash on Windows, which drops backslashes."""
        data = json.dumps({"hook": 'node "/Users/r/.claude/h.js" --x'}).encode()
        there = paths.localize_bytes("cli/settings.json", data, MAC, WIN)
        self.assertEqual(json.loads(there)["hook"], 'node "C:/Users/rey/.claude/h.js" --x')
        for spelled in (r"C:\Users\rey\.claude\h.js", "/c/Users/rey/.claude/h.js"):
            edited = json.dumps({"hook": f'node "{spelled}" --x'}).encode()
            self.assertEqual(paths.normalize_bytes("cli/settings.json", edited, WIN),
                             paths.normalize_bytes("cli/settings.json", data, MAC))


class Processes(unittest.TestCase):
    def test_app_and_cli_have_the_same_name(self):
        app = {"ProcessId": 1, "ExecutablePath": r"C:\Users\rey\AppData\Local\AnthropicClaude\app-1\claude.exe"}
        store = {"ProcessId": 2, "ExecutablePath": r"C:\Program Files\WindowsApps\Claude_1_x64\app\Claude.exe"}
        cli_p = {"ProcessId": 3, "ExecutablePath": r"C:\Users\rey\.local\bin\claude.exe"}
        self.assertEqual(helper.split_windows_claude([app]), (True, []))
        self.assertEqual(helper.split_windows_claude([store]), (True, []))
        self.assertEqual(helper.split_windows_claude([cli_p]), (False, [3]))
        self.assertEqual(helper.split_windows_claude([{"ProcessId": 4, "ExecutablePath": None}]), (True, []))

    def test_proc_start_names_one_process(self):
        start = helper.proc_start(os.getpid())
        self.assertTrue(start)
        self.assertEqual(helper.cmd_proc_alive({"pid": os.getpid(), "start": start}, b""), {"alive": True})
        self.assertEqual(helper.cmd_proc_alive({"pid": os.getpid(), "start": "x"}, b""), {"alive": False})


class DesktopFolder(unittest.TestCase):
    def test_finds_the_folder_that_holds_sessions(self):
        with tempfile.TemporaryDirectory() as home:
            local, roaming = os.path.join(home, "Local"), os.path.join(home, "Roaming")
            old = os.path.join(local, "Packages", "Claude_x", "LocalCache", "Roaming", "Claude")
            new = os.path.join(local, "Claude-Data", "claude_x")
            with mock.patch.dict(os.environ, {"LOCALAPPDATA": local, "APPDATA": roaming}):
                self.assertEqual(helper._windows_desktop(home), os.path.join(roaming, "Claude"))
                os.makedirs(old)  # a build that moved its data leaves this folder without sessions
                os.makedirs(os.path.join(new, "claude-code-sessions"))
                self.assertEqual(helper._windows_desktop(home), new)


class Commands(unittest.TestCase):
    def test_remote_command_fits_cmd_exe(self):
        argv = remote.Runner("windows-pc")._argv("py -3", "inventory")
        self.assertLess(len(argv[-1]), 8191)
        self.assertEqual(argv[-1].count('"'), 2)
        self.assertNotRegex(remote.BOOTSTRAP, r"[\"'$%`&|<>^]")

    def test_git_command_for_windows(self):
        argv = ["git", "-C", r"C:\Users\rey\my dev\x", "pull", "--ff-only"]
        self.assertEqual(p_git._next_cmd(argv, "there", WIN),
                         r"""ssh windows-pc 'git "-C" "C:\Users\rey\my dev\x" "pull" "--ff-only"'""")
        for evil in ("https://x/a&calc", "https://x/%PATH%", 'x" & calc "', "$(calc)", "a`b"):
            self.assertIsNone(p_git._next_cmd(["git", "clone", "--", evil, "x"], "there", WIN), evil)

    def test_scp(self):
        self.assertEqual(p_secrets._scp("windows-pc", "~/dev/x/.env", MAC, WIN, True),
                         "scp windows-pc:dev/x/.env /Users/r/dev/x/.env")
        self.assertEqual(p_secrets._scp("mac", "~/dev/x/.env", WIN, MAC, True),
                         "scp mac:/Users/r/dev/x/.env /c/Users/rey/dev/x/.env")

    def test_mcp_command_name(self):
        self.assertEqual(p_mcp._basename_if_abs(r"C:\Program Files\nodejs\npx.CMD"), "npx")
        self.assertEqual(p_mcp._basename_if_abs("/opt/homebrew/bin/npx"), "npx")
        self.assertEqual(p_mcp._basename_if_abs("npx"), "npx")


@unittest.skipIf(os.name == "nt", "a fake Windows home needs a system where C:\\ is a plain folder name")
class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = os.path.realpath(self.tmp.name)
        common = {"app_running": False, "cli_pids": [], "claude_version": "x"}
        self.mac = {"home": f"{self.t}/mac", "desktop": f"{self.t}/mac/Library/Application Support/Claude",
                    "platform": "Darwin", "hostname": "mac", **common}
        self.ubu = {"home": f"{self.t}/ubu", "desktop": f"{self.t}/ubu/.config/Claude",
                    "platform": "Linux", "hostname": "ubu", **common}
        self.win = {"home": WIN.home, "desktop": WIN.desktop, "platform": "Windows", "hostname": "win", **common}
        for r in (self.mac, self.ubu, self.win):
            os.makedirs(self.path(r, ".claude"))

    def tearDown(self):
        self.tmp.cleanup()

    def path(self, r, rel):
        return os.path.join(self.t, r["home"], rel)

    def put(self, r, rel, data, mtime=OLD):
        p = self.path(r, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)
        os.utime(p, (mtime, mtime))
        return p

    def get(self, r, rel):
        with open(self.path(r, rel), "rb") as f:
            return f.read()

    def sync(self, other, *args):
        env = {**os.environ, "PYTHONPATH": "", "CLAUDE_SYNC_TEST_ROOTS": json.dumps({"here": self.mac, "other": other})}
        p = subprocess.run([sys.executable, f"{REPO}/claude-sync", *args, "other", "--json"], cwd=self.t,
                           env=env, capture_output=True, text=True, timeout=300)
        self.assertNotIn("Traceback", p.stderr, p.stderr)
        return p.returncode, json.loads(p.stdout or "{}")

    def test_sync_both_ways(self):
        cwd = self.mac["home"] + "/dev/x"
        line = json.dumps({"type": "user", "cwd": cwd, "uuid": "1"}, separators=(",", ":")).encode() + b"\n"
        here = f".claude/projects/{paths.folder_name(cwd)}/s1.jsonl"
        there = ".claude/projects/C--Users-rey-dev-x/s1.jsonl"
        self.put(self.mac, here, line)
        self.put(self.mac, "dev/notes/a.md", b"a")
        self.put(self.mac, "dev/notes/a:b.md", b"not on Windows")
        code, out = self.sync(self.win)
        self.assertEqual((code, out["in_sync"]), (0, True), out)
        self.assertEqual(json.loads(self.get(self.win, there))["cwd"], r"C:\Users\rey\dev\x")
        self.assertEqual(self.get(self.win, "dev/notes/a.md"), b"a")
        self.assertTrue(any("a:b.md" in w for w in out["warnings"]), out["warnings"])
        self.assertEqual(self.sync(self.win, "status")[0], 0)
        # The session continues on Windows, then comes back.
        more = json.dumps({"type": "user", "cwd": r"C:\Users\rey\dev\x", "uuid": "2"}, separators=(",", ":")).encode()
        self.put(self.win, there, self.get(self.win, there) + more + b"\n", OLD + 60)
        code, out = self.sync(self.win)
        self.assertEqual((code, out["files"]["to_here"]), (0, 1), out)
        self.assertEqual([json.loads(l)["cwd"] for l in self.get(self.mac, here).splitlines()], [cwd, cwd])

    def test_new_machine_never_looks_like_a_deletion(self):
        """The state from a sync with the Ubuntu PC must not delete Mac files that Windows lacks, and
        files older than the 2026-09-23 migration are not deletions either."""
        before_migration = 1_700_000_000
        self.put(self.mac, ".claude/plans/p.md", b"plan", before_migration)
        self.put(self.ubu, ".claude/plans/p.md", b"plan", before_migration)
        self.assertEqual(self.sync(self.ubu)[0], 0)
        code, out = self.sync(self.win)
        self.assertEqual((code, out["files"]["deletions"], out["files"]["to_host"]), (0, 0, 1), out)
        self.assertEqual(self.get(self.mac, ".claude/plans/p.md"), b"plan")
        self.assertEqual(self.get(self.win, ".claude/plans/p.md"), b"plan")
        # The Ubuntu pair still has its own state on the Ubuntu PC: a deletion there still syncs.
        os.remove(self.path(self.ubu, ".claude/plans/p.md"))
        self.assertEqual(self.sync(self.ubu, "status")[1]["files"]["deletions"], 1)

    def test_script_from_windows_stays_executable(self):
        p = self.put(self.mac, ".claude/uploads/run.sh", b"#!/bin/sh\necho 1\n")
        os.chmod(p, 0o755)
        self.assertEqual(self.sync(self.win)[0], 0)
        copy = self.put(self.win, ".claude/uploads/run.sh", b"#!/bin/sh\necho 2\n", OLD + 60)
        os.chmod(copy, 0o600)
        self.assertEqual(self.sync(self.win)[0], 0)
        self.assertIn(b"echo 2", self.get(self.mac, ".claude/uploads/run.sh"))
        self.assertTrue(os.access(p, os.X_OK))


if __name__ == "__main__":
    unittest.main()
