"""Linux preflight for a scheduled Chrome session. stdout is the selected DISPLAY."""
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys

from .errors import SourceError


def reachable(display):
    for name, args in (("xdpyinfo", []), ("xset", ["q"])):
        tool = shutil.which(name)
        if tool:
            try:
                return subprocess.run([tool, *args], env={**os.environ, "DISPLAY": display},
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                      timeout=3).returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                return False
    raise SourceError("缺少 xdpyinfo 或 xset，无法验证 DISPLAY。请安装 x11-utils 或 x11-xserver-utils。")


def own_processes():
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat().st_uid == os.geteuid():
                args = (entry / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")
                if args[0]:
                    yield [os.fsdecode(arg) for arg in args]
        except (FileNotFoundError, ProcessLookupError):
            continue


def select_display(requested):
    if requested and reachable(requested):
        return requested
    # Prefer an explicit ordered list. Otherwise only consider this user's Xvfb.
    candidates = os.getenv("HUCHAI_DISPLAYS", "").split(",")
    if candidates == [""]:
        candidates = sorted({arg for args in own_processes() if Path(args[0]).name == "Xvfb"
                             for arg in args[1:] if re.fullmatch(r":\d+", arg)})
    for display in candidates:
        display = display.strip()
        if display != requested and re.fullmatch(r":\d+(?:\.\d+)?", display) and reachable(display):
            return display
    raise SourceError(f"DISPLAY={requested!r} 不可用，未找到可连接的 Xvfb。请检查 X 服务及 XAUTHORITY。")


def clear_dead_lock(profile):
    """Remove only a local dead owner's symlink after checking the profile and lock again."""
    lock = profile / "SingletonLock"
    try:
        before = lock.lstat()
        host, _, pid = os.readlink(lock).rpartition("-")
        if host != socket.gethostname() or not pid.isdecimal() or not 0 < int(pid) < 2**31:
            return False
        try:
            os.kill(int(pid), 0)
            return False
        except ProcessLookupError:
            pass
        for args in own_processes():
            for i, arg in enumerate(args):
                if arg == "--user-data-dir" and i + 1 < len(args):
                    value = args[i + 1]
                elif arg.startswith("--user-data-dir="):
                    value = arg.split("=", 1)[1]
                else:
                    continue
                if not Path(value).is_absolute() or Path(value).resolve() == profile.resolve():
                    return False
        after = lock.lstat()
        if (before.st_ino, before.st_ctime_ns) != (after.st_ino, after.st_ctime_ns):
            return False
        lock.unlink()
        return True
    except (OSError, ValueError, RuntimeError):
        return False


if __name__ == "__main__":
    try:
        print(select_display(os.environ.get("DISPLAY")))
    except (SourceError, OSError) as exc:
        sys.exit(str(exc))
