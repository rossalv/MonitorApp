"""Checks, on a real Windows PC (a GitHub Actions runner), that run.bat starts MonitorApp
without a console window. Run by .github/workflows/windows-launch.yml; it starts real
copies of the app, so it is not part of the pytest suite.

1. A first start: run.bat sets up .venv, starts pythonw.exe and ends. The app answers,
   has no console, and writes what it prints to data/logs/console.log.
2. The restart after an update: the exact command the app runs (cmd /c run.bat, in a
   minimised window) starts the next copy, with a data folder whose path has a space
   and an "&" in it.
3. A start that fails shows a message box instead of vanishing.
4. The update from 1.2.0: 1.2.0's run.bat, still running while the update replaces it,
   comes back into the new run.bat and ends; the app comes up without a console.
5. Quit (Settings, POST /api/shutdown) ends every copy.
"""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from ctypes import wintypes
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
WORK = Path(os.environ.get("RUNNER_TEMP") or tempfile.gettempdir()) / "launch check"
OLD_RUN_BAT_COMMIT = "eb892e0"  # release v1.2.0
CREATE_NEW_CONSOLE = 0x10
DETACHED_PROCESS = 0x8
failures: list[str] = []


def check(ok: bool, what: str) -> None:
    print(("  ok    " if ok else "  FAIL  ") + what, flush=True)
    if not ok:
        failures.append(what)


def copy_app(dest: Path) -> Path:
    files = subprocess.run(["git", "ls-files", "-z"], cwd=REPO, capture_output=True, check=True).stdout
    for rel in filter(None, files.decode().split("\0")):
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO / rel, target)
    return dest


def ping(port: int) -> dict | None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/api/ping", timeout=2) as r:
            return json.loads(r.read())
    except Exception:
        return None


def quit_app(port: int) -> None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/shutdown", data=b"{}", method="POST",
                                 headers={"X-MonitorApp": "1", "Content-Type": "application/json"})
    try:
        opener.open(req, timeout=5).read()
    except Exception as exc:
        print(f"  (shutdown on {port}: {exc})")


def wait(fn, timeout: float) -> object:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = fn()
        if found:
            return found
        time.sleep(0.5)
    return None


def processes(name: str) -> list[dict]:
    """[{pid, cmd}] of the processes with this exe name."""
    out = subprocess.run(["powershell", "-NoProfile", "-Command",
                          f"Get-CimInstance Win32_Process -Filter \"Name='{name}'\" | "
                          "Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress"],
                         capture_output=True, text=True).stdout.strip()
    if not out:
        return []
    found = json.loads(out)
    return [{"pid": p["ProcessId"], "cmd": p["CommandLine"] or ""} for p in
            (found if isinstance(found, list) else [found])]


def app_process(data: Path) -> dict | None:
    """The process that runs the app on this data folder (its pid is in instance.json; a
    venv's pythonw.exe is a small launcher that runs the real one as its child)."""
    try:
        pid = json.loads((data / "instance.json").read_text("utf-8"))["pid"]
    except (OSError, ValueError, KeyError):
        return None
    out = subprocess.run(["powershell", "-NoProfile", "-Command",
                          f"Get-CimInstance Win32_Process -Filter \"ProcessId={int(pid)}\" | "
                          "Select-Object Name,ProcessId,CommandLine | ConvertTo-Json -Compress"],
                         capture_output=True, text=True).stdout.strip()
    return json.loads(out) if out else None


def show_processes() -> None:
    for name in ("pythonw.exe", "python.exe", "cmd.exe", "conhost.exe"):
        for p in processes(name):
            print(f"    {name} {p['pid']}: {p['cmd']}")


def has_console(pid: int) -> bool:
    """AttachConsole(pid) from a process with no console of its own: it works only if
    pid has a console (else ERROR_INVALID_HANDLE)."""
    code = ("import ctypes, sys; k = ctypes.windll.kernel32; "
            f"sys.exit(0 if k.AttachConsole({pid}) else 100 + k.GetLastError())")
    rc = subprocess.run([sys.executable, "-c", code], creationflags=DETACHED_PROCESS).returncode
    print(f"  (AttachConsole({pid}) -> {'attached' if rc == 0 else 'error ' + str(rc - 100)})")
    return rc == 0


def windows_of(pid: int) -> list[str]:
    """Titles of the top-level windows of a process."""
    user32 = ctypes.windll.user32
    titles: list[str] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def each(hwnd, _):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid:
            buf = ctypes.create_unicode_buffer(256)
            user32.GetWindowTextW(hwnd, buf, 256)
            titles.append(buf.value)
        return True

    user32.EnumWindows(each, 0)
    return titles


def run_bat(app: Path, *args: str, timeout: float = 600) -> int | None:
    """Double-click run.bat: cmd.exe in a console of its own. Returns its exit code, or
    None if it is still running after ``timeout``."""
    proc = subprocess.Popen(["cmd.exe", "/c", "run.bat", *args], cwd=app, creationflags=CREATE_NEW_CONSOLE)
    try:
        return proc.wait(timeout)
    except subprocess.TimeoutExpired:
        return None


def console_log(data: Path) -> str:
    try:
        return (data / "logs" / "console.log").read_text("utf-8")
    except OSError:
        return ""


def main() -> int:
    if WORK.exists():
        shutil.rmtree(WORK)
    app = copy_app(WORK / "MonitorApp")
    data = WORK / "data one"
    started: list[int] = []

    print("\n1. First start with run.bat", flush=True)
    t = time.monotonic()
    rc = run_bat(app, "--no-window", "--port", "8701", "--data-dir", str(data))
    check(rc == 0, f"run.bat ended by itself (exit code {rc}, {time.monotonic() - t:.0f} s with the setup)")
    check((app / ".venv" / "Scripts" / "pythonw.exe").is_file(), ".venv has pythonw.exe")
    up = wait(lambda: ping(8701), 60)
    check(bool(up), f"the app answers on its port ({up})")
    print("  processes:")
    show_processes()
    proc = app_process(data)
    check(bool(proc) and proc["Name"].lower() == "pythonw.exe", f"it runs as pythonw.exe ({proc})")
    started.append(8701)
    if proc:
        check(not has_console(proc["ProcessId"]), "pythonw.exe has no console")
    log = wait(lambda: "Running without a console window" in console_log(data) and console_log(data), 10) or \
        console_log(data)
    print("  console.log:\n    " + "\n    ".join(str(log).strip().splitlines()))
    check("is running at http://127.0.0.1:8701/" in str(log), "console.log has what the console used to show")
    check("Running without a console window" in str(log), "console.log says how to quit")

    print("\n2. The restart after an update (cmd /c run.bat, minimised)", flush=True)
    data2 = WORK / "My R&D data"
    helper = WORK / "restart_helper.py"
    helper.write_text(
        "import subprocess, sys\n"
        f"sys.path.insert(0, {str(app)!r})\n"
        "from monitorapp import app\n"
        f"cmd, kw = app._next_copy(['--no-window', '--port', '8702', '--data-dir', {str(data2)!r}, '--after-update'])\n"
        f"open({str(WORK / 'restart_cmd.txt')!r}, 'w').write(repr(cmd))\n"
        "subprocess.Popen(cmd, **kw)\n")
    subprocess.run([str(app / ".venv" / "Scripts" / "pythonw.exe"), str(helper)], cwd=app, timeout=60)
    print(f"  command: {(WORK / 'restart_cmd.txt').read_text() if (WORK / 'restart_cmd.txt').exists() else '?'}")
    up = wait(lambda: ping(8702), 120)
    check(bool(up), "the next copy answers on its port")
    if up:
        started.append(8702)
    check(console_log(data2).count("is running at http://127.0.0.1:8702/") == 1,
          "it uses the data folder with a space and an & in its path")
    closed = wait(lambda: not [p for p in processes("cmd.exe") if "run.bat" in p["cmd"]], 30)
    check(bool(closed), "the minimised run.bat window closed by itself")

    print("\n3. A start that fails shows a message box", flush=True)
    data3 = WORK / "data bad"
    bad = subprocess.Popen([str(app / ".venv" / "Scripts" / "pythonw.exe"), "main.py", "--port", "not-a-number",
                            "--data-dir", str(data3)], cwd=app)

    def box() -> list[str] | None:
        pids = [p["pid"] for p in processes("pythonw.exe") if "not-a-number" in p["cmd"]]
        titles = [t for pid in pids for t in windows_of(pid)]
        return titles if "MonitorApp" in titles else None

    titles = wait(box, 20)
    check(bool(titles), f"a window titled MonitorApp shows ({titles})")
    check(bad.poll() is None, "the app waits for it to be closed")
    check("invalid int value" in console_log(data3), "the reason is in console.log")
    subprocess.run(["taskkill", "/T", "/F", "/PID", str(bad.pid)], capture_output=True)

    print("\n4. The update from 1.2.0: its run.bat comes back into the new one", flush=True)
    old_app = copy_app(WORK / "Old MonitorApp")
    data4 = WORK / "data old"
    old_bat = subprocess.run(["git", "show", f"{OLD_RUN_BAT_COMMIT}:run.bat"], cwd=REPO, capture_output=True,
                             check=True).stdout
    shutil.copy2(old_app / "run.bat", old_app / "run.bat.new")
    shutil.copy2(old_app / "main.py", old_app / "main.py.real")
    (old_app / "run.bat").write_bytes(old_bat)
    # 1.2.0 runs: the update puts the new files in place, then it exits with 75.
    (old_app / "main.py").write_text(
        "import os, shutil, sys\nfrom pathlib import Path\nhere = Path(__file__).parent\n"
        "Path(here, 'launcher.txt').write_text(os.environ.get('MONITORAPP_LAUNCHER', '-'))\n"
        "shutil.copy2(here / 'run.bat.new', here / 'run.bat')\n"
        "shutil.copy2(here / 'main.py.real', here / 'main.py')\n"
        "sys.exit(75)\n")
    rc = run_bat(old_app, "--no-window", "--port", "8704", "--data-dir", str(data4))
    check((old_app / "launcher.txt").exists() and (old_app / "launcher.txt").read_text() == "1",
          "1.2.0's run.bat ran its copy of the app (MONITORAPP_LAUNCHER=1)")
    check(rc == 0, f"then it ended by itself (exit code {rc})")
    up = wait(lambda: ping(8704), 60)
    check(bool(up), "the new version answers")
    started.append(8704)
    proc = wait(lambda: app_process(data4), 10)
    check(bool(proc) and proc["Name"].lower() == "pythonw.exe" and not has_console(proc["ProcessId"]),
          f"as pythonw.exe without a console ({proc})")

    print("\n5. Quit", flush=True)
    for port in started:
        quit_app(port)
    gone = wait(lambda: not [p for p in processes("pythonw.exe") if "main.py" in p["cmd"]], 30)
    if not gone:
        show_processes()
    check(bool(gone), "every copy has quit")
    for d in (data, data2, data4):
        tail = console_log(d).strip().splitlines()[-3:]
        check(bool(tail) and tail[-1].strip() == "Bye!", f"{d.name}: console.log ends with Bye! ({tail})")

    print(f"\n{'All checks passed.' if not failures else str(len(failures)) + ' check(s) failed:'}")
    for f in failures:
        print(f"  - {f}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
