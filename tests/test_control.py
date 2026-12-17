"""--pair and --install-update: jobs for the copy that is already running (control.py)."""

from __future__ import annotations

import subprocess
import threading
from types import SimpleNamespace

import pytest

from monitorapp import app as app_mod
from monitorapp import control
from monitorapp.server import App, make_server
from tests.test_core import closed_port, data_dir, dummy, eng, make_engine  # noqa: F401
from tests.test_remote import addresses, stop_server  # noqa: F401


@pytest.fixture
def running(eng, addresses, data_dir):
    """MonitorApp's dashboard on a free port, recorded in the data folder like a real start."""
    app = App(eng)
    srv = make_server(app, port=closed_port())
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    port = srv.server_address[1]
    (data_dir / app_mod.INSTANCE_FILE).write_text(f'{{"port": {port}, "pid": 1}}', "utf-8")
    eng.update_settings({"remote_port": closed_port()})
    yield SimpleNamespace(app=app, port=port, eng=eng)
    app.remote.close()
    stop_server(srv)


def test_pair_turns_phone_access_on_and_prints_the_code_and_links(running, data_dir, monkeypatch, capsys):
    monkeypatch.setattr(control.shutil, "which", lambda name: None)
    assert app_mod.main(["--pair", "--data-dir", str(data_dir)]) == 0
    out = capsys.readouterr().out
    settings = running.eng.get_settings()
    assert settings["remote_access"] is True and running.app.remote._server is not None
    code = running.app.remote._pairing["code"]
    port = settings["remote_port"]
    assert "Phone access was off: it is on now." in out
    assert f"Pairing code: {code[:4]} {code[4:]}" in out
    assert f"http://192.168.1.20:{port}/pair?code={code}" in out
    assert f"http://100.101.102.103:{port}/pair?code={code}" in out
    assert "sudo apt install qrencode" in out
    # Again, with phone access already on: no note, a new code replaces the old one.
    assert app_mod.main(["--pair", "--data-dir", str(data_dir)]) == 0
    out = capsys.readouterr().out
    assert "it is on now" not in out and running.app.remote._pairing["code"] != code


def test_pair_shows_a_qr_code_when_qrencode_is_installed(running, data_dir, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(control.shutil, "which", lambda name: "/usr/bin/qrencode" if name == "qrencode" else None)

    def fake_run(args, **kw):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="██  ██\n  ██  \n", stderr="")

    monkeypatch.setattr(control.subprocess, "run", fake_run)
    assert app_mod.main(["--pair", "--data-dir", str(data_dir)]) == 0
    out = capsys.readouterr().out
    code = running.app.remote._pairing["code"]
    assert calls[0][:3] == ["/usr/bin/qrencode", "-t", "UTF8"] and calls[0][-1].endswith(f"/pair?code={code}")
    assert "Scan this with the phone's camera:" in out and "  ██  ██" in out and "qrencode" not in out


def test_pair_with_tailscale_only_lists_only_the_tailscale_link(running, data_dir, capsys, monkeypatch):
    monkeypatch.setattr(control.shutil, "which", lambda name: None)
    running.eng.update_settings({"remote_tailscale_only": True})
    assert app_mod.main(["--pair", "--data-dir", str(data_dir)]) == 0
    out = capsys.readouterr().out
    assert "100.101.102.103" in out and "192.168.1.20" not in out


def test_jobs_need_a_running_copy(tmp_path, capsys):
    missing = tmp_path / "nothing-here"
    assert app_mod.main(["--pair", "--data-dir", str(missing)]) == 1
    assert "isn't running with the data folder" in capsys.readouterr().out
    assert not missing.exists()  # a job never creates a data folder
    missing.mkdir()
    (missing / app_mod.INSTANCE_FILE).write_text(f'{{"port": {closed_port()}}}', "utf-8")
    assert app_mod.main(["--install-update", "--data-dir", str(missing)]) == 1
    assert "isn't answering on port" in capsys.readouterr().out


def test_pair_and_install_update_cannot_be_combined(capsys):
    with pytest.raises(SystemExit):
        app_mod.main(["--pair", "--install-update"])


class FakeRunning:
    """Answers like a running copy that installs an update and restarts."""

    def __init__(self, script):
        self.script = list(script)  # [(method, path) -> reply or exception]
        self.calls = []

    def call(self, method, path, body=None):
        self.calls.append((method, path, body))
        reply = self.script.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def checked(**kw):
    return {"current": "1.4.1", "available": True, "latest": {"version": "1.5.0"}, "can_install": True,
            "cannot_install_reason": None, "check_error": None, **kw}


def test_install_update_follows_the_install_through_the_restart():
    run = FakeRunning([
        checked(), {"install": {"state": "downloading"}},
        {"install": {"state": "downloading"}}, {"install": {"state": "installing"}},
        {"install": {"state": "restarting"}}, control.ControlError("down"),
        {"current": "1.5.0", "install": {"state": "idle"}},
    ])
    out: list[str] = []
    assert control.install_update(run, "", out=out.append, poll=0) == 0
    assert run.calls[1] == ("POST", "/api/update/install", {"version": "1.5.0"})
    assert out == ["Installing MonitorApp 1.5.0 (now 1.4.1)...", "  Downloading...", "  Installing...",
                   "  Restarting...", "MonitorApp 1.5.0 is running."]


def test_install_update_reports_a_version_that_was_put_back():
    run = FakeRunning([
        checked(), {}, {"install": {"state": "installing"}}, control.ControlError("down"),
        {"current": "1.4.1", "install": {"state": "idle"},
         "last_result": {"ok": False, "message": "Version 1.5.0 didn't start, so MonitorApp went back to 1.4.1."}},
    ])
    with pytest.raises(control.ControlError, match="went back to 1.4.1"):
        control.install_update(run, "", out=lambda m: None, poll=0)


def test_install_update_accepts_a_version_with_a_v_in_front():
    run = FakeRunning([
        checked(), {}, {"install": {"state": "installing"}}, control.ControlError("down"),
        {"current": "1.5.0", "install": {"state": "idle"}},
    ])
    out: list[str] = []
    assert control.install_update(run, "v1.5.0", out=out.append, poll=0) == 0
    assert run.calls[1] == ("POST", "/api/update/install", {"version": "1.5.0"})
    assert out[0] == "Installing MonitorApp 1.5.0 (now 1.4.1)..."
    assert out[-1] == "MonitorApp 1.5.0 is running."


def test_install_update_when_up_to_date_or_not_allowed():
    out: list[str] = []
    assert control.install_update(FakeRunning([checked(available=False)]), "", out=out.append) == 0
    assert out == ["MonitorApp 1.4.1 is up to date."]
    git = FakeRunning([checked(can_install=False, cannot_install_reason="You're running from a git clone.")])
    with pytest.raises(control.ControlError, match="git clone"):
        control.install_update(git, "", out=out.append)
    failed = FakeRunning([checked(), {}, {"install": {"state": "failed", "error": "Download failed"}}])
    with pytest.raises(control.ControlError, match="Download failed"):
        control.install_update(failed, "", out=out.append, poll=0)
