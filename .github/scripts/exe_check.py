"""Checks MonitorApp.exe on a real Windows PC (a GitHub Actions runner), after
packaging/build_exe.py has built it into dist/. Run by .github/workflows/exe.yml and by
the release workflow before the .exe is attached to a release.

1. It starts from a folder of its own (with a space and an & in its path), without a
   console window, keeps its data folder next to itself, serves the UI, has every store
   type and curl_cffi, and writes what it prints to data/logs/console.log.
2. --version-check (what the updater runs on a download) writes its version.
3. The update swap: while it runs, the updater renames it MonitorApp.old.exe and puts
   the new .exe in its place (Windows allows renaming a running .exe, not replacing it).
   The new one starts, reports the update and deletes MonitorApp.old.exe.
4. Going back: a new .exe that fails before its server is up renames itself
   MonitorApp.failed.exe, puts the old one back and starts it; that one deletes the
   failed one.
5. Quit ends every copy.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from windows_launch_check import (WORK, app_process, check, console_log, failures, has_console,  # noqa: E402
                                  ping, quit_app, wait)

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from monitorapp import __version__  # noqa: E402
from monitorapp import updater as upd  # noqa: E402

EXE_WORK = WORK.parent / "exe check"


def api(port: int, path: str) -> dict | None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers={"X-MonitorApp": "1"})
    try:
        with opener.open(req, timeout=5) as r:
            body = r.read()
            return json.loads(body) if path.startswith("/api/") else {"text": body.decode("utf-8", "replace")}
    except Exception as exc:
        print(f"  ({path}: {exc})")
        return None


def exe_processes(folder: Path) -> list[dict]:
    out = subprocess.run(["powershell", "-NoProfile", "-Command",
                          "Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -like '"
                          + str(folder).replace("'", "''") + "\\*' } | "
                          "Select-Object ProcessId,ExecutablePath,CommandLine | ConvertTo-Json -Compress"],
                         capture_output=True, text=True).stdout.strip()
    if not out:
        return []
    found = json.loads(out)
    return found if isinstance(found, list) else [found]


def start(exe: Path, *args: str) -> None:
    """Like a double-click (Start-Process opens it the way Explorer does): the .exe gets
    no console and no output handles of ours, so its sys.stdout is None as on a PC."""
    env = {**os.environ, "EXE_PATH": str(exe), "EXE_ARGS": subprocess.list2cmdline(args), "EXE_DIR": str(exe.parent)}
    command = "Start-Process -FilePath $env:EXE_PATH -WorkingDirectory $env:EXE_DIR"
    if args:
        command += " -ArgumentList $env:EXE_ARGS"
    subprocess.run(["powershell", "-NoProfile", "-Command", command], env=env, check=True)


def main() -> int:
    built = REPO / "dist" / "MonitorApp.exe"
    if not built.is_file():
        print(f"{built} is missing: run packaging/build_exe.py first")
        return 1
    print(f"MonitorApp.exe {__version__}: {built.stat().st_size / 1e6:.1f} MB", flush=True)
    if EXE_WORK.exists():
        shutil.rmtree(EXE_WORK)
    folder = EXE_WORK / "My Apps & Co"
    folder.mkdir(parents=True)
    exe = folder / "MonitorApp.exe"
    shutil.copy2(built, exe)
    data = folder / "data"

    print("\n1. First start", flush=True)
    t = time.monotonic()
    start(exe, "--no-window", "--port", "8711")
    up = wait(lambda: ping(8711), 120)
    check(bool(up) and up.get("version") == __version__, f"it answers in {time.monotonic() - t:.1f} s ({up})")
    for p in exe_processes(folder):
        print(f"    {p['ProcessId']}: {p['CommandLine']}")
    proc = wait(lambda: app_process(data), 10)
    check(bool(proc), f"its data folder is next to it ({data})")
    if proc:
        check(proc["Name"].lower() == "monitorapp.exe", f"it runs as MonitorApp.exe ({proc['Name']})")
        check(not has_console(proc["ProcessId"]), "it has no console")
    meta = api(8711, "/api/meta") or {}
    types = sorted(t["type"] if "type" in t else t.get("id", "?") for t in meta.get("monitor_types", []))
    check(types == ["page", "rockstar", "shopify"], f"every store type is there ({types})")
    check((meta.get("http_backends") or {}).get("curl_cffi") is True, "curl_cffi works")
    page = api(8711, "/") or {}
    check("<html" in page.get("text", ""), "it serves the UI")
    check((api(8711, "/js/app.js") or {}).get("text", "") != "", "and its scripts")
    update = api(8711, "/api/update") or {}
    check(update.get("can_install") is True, f"it can install updates ({update.get('cannot_install_reason')})")
    log = wait(lambda: "is running at" in console_log(data) and console_log(data), 10) or console_log(data)
    print("  console.log:\n    " + "\n    ".join(str(log).strip().splitlines()))
    check("Running without a console window" in str(log), "console.log has what a console would show")

    print("\n2. --version-check", flush=True)
    copy = EXE_WORK / "MonitorApp-new.exe"
    shutil.copy2(built, copy)
    try:
        found = upd.exe_version(copy)
    except upd.UpdateError as exc:
        found = f"error: {exc}"
    check(found == __version__, f"it says {found}")
    check(not (EXE_WORK / "data").exists(), "and leaves no data folder behind")

    print("\n3. The update swap, while it runs", flush=True)
    u = upd.Updater(data, current="0.0.1", exe=exe)
    staged = upd.stage_exe(copy, exe)
    check(u._apply_exe(exe, staged, __version__), "the running .exe was renamed and the new one put in its place")
    check(exe.is_file() and (folder / "MonitorApp.old.exe").is_file(), "MonitorApp.exe and MonitorApp.old.exe")
    check(bool(ping(8711)), "the running copy didn't notice")
    quit_app(8711)
    check(bool(wait(lambda: not ping(8711) and not exe_processes(folder), 30)), "it quit")
    start(exe, "--no-window", "--port", "8712", "--after-update")
    check(bool(wait(lambda: ping(8712), 120)), "the new .exe starts")
    update = wait(lambda: (api(8712, "/api/update") or {}).get("last_result"), 10) or {}
    check(update.get("ok") is True and update.get("to") == __version__, f"and reports the update ({update})")
    check(bool(wait(lambda: not (folder / "MonitorApp.old.exe").exists(), 40)), "MonitorApp.old.exe is deleted")
    quit_app(8712)
    check(bool(wait(lambda: not exe_processes(folder), 30)), "it quit")

    print("\n4. A new .exe that fails to start goes back to the old one", flush=True)
    staged = upd.stage_exe(copy, exe)
    check(u._apply_exe(exe, staged, __version__), "swapped again")
    start(exe, "--no-window", "--port", "not-a-number")  # fails before its server is up
    gone = wait(lambda: (folder / "MonitorApp.failed.exe").is_file() and not (folder / "MonitorApp.old.exe").exists(),
                60)
    check(bool(gone), "it renamed itself MonitorApp.failed.exe and put MonitorApp.old.exe back")
    pending = upd.read_json(data / "updates" / "pending.json", {})
    check(pending.get("state") == "rolled_back", f"pending.json says so ({pending.get('state')})")
    print("  console.log:\n    " + "\n    ".join(console_log(data).strip().splitlines()[-8:]))
    # The old one started again with the same bad port: it shows a message box. Close it.
    time.sleep(5)
    for p in exe_processes(folder):
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(p["ProcessId"])], capture_output=True)
    start(exe, "--no-window", "--port", "8713")
    check(bool(wait(lambda: ping(8713), 120)), "the old .exe starts")
    check(bool(wait(lambda: not (folder / "MonitorApp.failed.exe").exists(), 40)),
          "and deletes MonitorApp.failed.exe")

    print("\n5. Quit", flush=True)
    quit_app(8713)
    check(bool(wait(lambda: not exe_processes(folder), 30)), "every copy has quit")
    tail = console_log(data).strip().splitlines()[-1:]
    check(tail == ["  Bye!"] or (tail and tail[-1].strip() == "Bye!"), f"console.log ends with Bye! ({tail})")
    print("  files:", sorted(p.name for p in folder.iterdir()))

    print(f"\n{'All checks passed.' if not failures else str(len(failures)) + ' check(s) failed:'}")
    for f in failures:
        print(f"  - {f}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
