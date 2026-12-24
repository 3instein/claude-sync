"""A fake command for the tests: a Python script that the system can start by its path."""
import io
import os
import sys
import zipfile


def write_command(path, source):
    """Write source as an executable at path. Windows starts only a real .exe, so there the script
    goes into the small launcher that pip ships for console scripts."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data = b"#!" + sys.executable.encode() + b"\n" + source.encode()
    if os.name == "nt":
        import pip
        with open(os.path.join(os.path.dirname(pip.__file__), "_vendor", "distlib", "t64.exe"), "rb") as f:
            launcher = f.read()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("__main__.py", source)
        data = launcher + b"#!" + sys.executable.encode() + b"\r\n" + buf.getvalue()
        path += ".exe"
    with open(path, "wb") as f:
        f.write(data)
    os.chmod(path, 0o755)
