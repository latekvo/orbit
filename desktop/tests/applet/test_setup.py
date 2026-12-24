"""The applet's update notice and its "Start at login" setting."""

import json
import subprocess
import sys
import threading
import time

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QPushButton, QSystemTrayIcon

from orbit.applet.login import LoginStart
from orbit.applet.model import login_status, update_view
from orbit.applet.panel import Panel
from orbit.applet.theme import DARK, LIGHT
from orbit.applet.tray import TrayController

NEXT = "0.3.0"


@pytest.fixture
def panel(qtbot, client):
    p = Panel(client, LIGHT, popup=False)
    qtbot.addWidget(p)
    p.show()
    return p


def offer(client, mock, *args):
    mock.set_update(NEXT, *args)
    client.refresh_status()


def notice_texts(panel):
    n = panel.update_notice
    return [w.text() for w in n.findChildren(QLabel) + n.findChildren(QPushButton) if not w.isHidden()]


def click(qtbot, button):
    qtbot.mouseClick(button, Qt.MouseButton.LeftButton)


def test_update_from_the_notice(qtbot, client, mock, panel):
    assert panel.update_notice.isHidden()
    offer(client, mock)
    qtbot.waitUntil(panel.update_notice.isVisible)
    assert notice_texts(panel) == ["Orbit 0.3.0 is available", "Not now", "Update"]

    click(qtbot, panel.update_notice.install)
    qtbot.waitUntil(lambda: notice_texts(panel) == ["Updating to Orbit 0.3.0", "Downloading..."])
    mock.set_update(NEXT, "restarting")  # asked for sooner than the heartbeat's 5 s
    qtbot.waitUntil(lambda: "Restarting..." in notice_texts(panel), timeout=2500)
    mock.stop()
    qtbot.waitUntil(lambda: not client.connected)
    assert "Restarting..." in notice_texts(panel)


def test_the_notice_takes_room_only_while_it_is_shown(qtbot, client, mock, panel):
    panel.show_devices()
    lay = panel.pages.parentWidget().layout()
    below_header = lay.itemAt(0).geometry().bottom() + 1 + lay.spacing()
    page = panel.pages.size()
    assert panel.pages.y() == below_header
    offer(client, mock)
    qtbot.waitUntil(lambda: panel.pages.y() > below_header)
    assert panel.pages.size() == page  # the panel grew by as much


def test_not_now_hides_the_notice(qtbot, client, mock, panel):
    offer(client, mock)
    qtbot.waitUntil(panel.update_notice.isVisible)
    click(qtbot, panel.update_notice.later)
    qtbot.waitUntil(panel.update_notice.isHidden)
    assert mock.status_extra["update"] is None


def test_a_failed_update_says_that_the_old_version_runs(qtbot, client, mock, panel):
    offer(client, mock, "failed", "GitHub is not reachable")
    qtbot.waitUntil(panel.update_notice.isVisible)
    version = client.status["version"]
    assert notice_texts(panel) == ["Update to 0.3.0 failed", f"Orbit {version} still runs", "Not now", "Try again"]
    assert panel.update_notice.detail.toolTip() == "GitHub is not reachable"


def test_an_update_that_does_not_start_says_why(qtbot, client, mock, panel):
    offer(client, mock)
    qtbot.waitUntil(panel.update_notice.isVisible)
    mock.fail_next["update.install"] = {"code": "failed", "message": "uv is missing"}
    click(qtbot, panel.update_notice.install)
    qtbot.waitUntil(lambda: "uv is missing" in notice_texts(panel))
    assert panel.update_notice.install.isEnabled()


def test_update_view_ignores_what_it_does_not_know():
    for update in (None, {}, "x", {"version": 3, "state": "available"}, {"version": NEXT, "state": "new"}):
        assert update_view({"update": update}, True) is None
    assert update_view({"update": {"version": NEXT, "state": "available", "error": None}}, False) is None


# ---- start at login ------------------------------------------------------------------------


def says(*lines):
    """A command that prints these JSON lines."""
    return [sys.executable, "-c", "".join(f"print({json.dumps(line)!r}, flush=True)\n" for line in lines)]


@pytest.fixture
def make_tray(qtbot, client):
    trays = []

    def make(login):
        tray = TrayController(client, LIGHT, login)
        trays.append(tray)
        return tray

    yield make
    for t in trays:
        t.hide()


def test_turning_it_on_shows_the_steps_and_then_on(qtbot, make_tray):
    seen, asked = [], []

    def command(on):
        asked.append(on)
        return says({"step": "Installing"}, {"step": "Starting"}, {"state": "on"})

    login = LoginStart(command=command, read_state=lambda: "off")
    tray = make_tray(login)
    row, act = tray.panel.devices_page.login_row, tray.login_action
    login.changed.connect(lambda: seen.append((row.status.fullText(), row.button.isEnabled(), act.text())))
    login.refresh()
    qtbot.waitUntil(lambda: row.status.fullText() == "Off")
    assert (row.button.text(), act.isChecked(), act.isEnabled()) == ("Turn on", False, True)
    seen.clear()

    act.trigger()
    assert not act.isChecked()  # not before it is true
    qtbot.waitUntil(lambda: login.on)
    assert seen == [
        ("Turning on...", False, "Start at login - turning on..."),
        ("Installing...", False, "Start at login - installing..."),
        ("Starting...", False, "Start at login - starting..."),
        ("On", True, "Start at login"),
    ]
    assert (row.button.text(), act.isChecked()) == ("Turn off", True)
    login._command = lambda on: asked.append(on) or says({"state": "off"})
    click(qtbot, row.button)
    qtbot.waitUntil(lambda: login.state == "off")
    assert asked == [True, False]


def test_a_failure_is_told_when_the_panel_is_closed(make_tray, monkeypatch):
    login = LoginStart(read_state=lambda: "off")
    tray = make_tray(login)
    told = []
    monkeypatch.setattr(QSystemTrayIcon, "supportsMessages", lambda: True)
    monkeypatch.setattr(tray.tray, "isVisible", lambda: True)
    monkeypatch.setattr(tray.tray, "showMessage", lambda *a: told.append(a[1]))
    login.failed.emit("uv is missing")
    assert told == ["Start at login: uv is missing"]


@pytest.mark.parametrize(
    "command, error",
    [
        (says({"step": "Building"}, {"error": "uv is missing"}), "uv is missing"),
        ([sys.executable, "-c", "raise SystemExit(3)"], "it ended without saying why"),
        (["/nonexistent/python"], "No such file"),
    ],
)
def test_a_failure_is_shown_and_can_be_tried_again(qtbot, make_tray, command, error):
    login = LoginStart(command=lambda on: command, read_state=lambda: "off")
    row = make_tray(login).panel.devices_page.login_row
    login.refresh()
    qtbot.waitUntil(lambda: login.state == "off")
    with qtbot.waitSignal(login.failed):
        click(qtbot, row.button)
    assert error in row.status.fullText() and row.status.property("role") == "error"
    assert row.button.isEnabled() and row.button.text() == "Turn on"


def test_the_ui_does_not_wait_for_the_state(qtbot, make_tray):
    let_go = threading.Event()
    login = LoginStart(read_state=lambda: let_go.wait(10) and "on")
    tray = make_tray(login)
    tray.panel.show_devices()
    row = tray.panel.devices_page.login_row
    assert row.status.fullText() == "Checking..." and not row.button.isEnabled()
    let_go.set()
    qtbot.waitUntil(lambda: row.status.fullText() == "On")


def test_the_setting_survives_a_theme_change_and_is_in_the_menu(qtbot, make_tray):
    login = LoginStart(read_state=lambda: "on")
    tray = make_tray(login)
    tray.set_theme(DARK)
    login.refresh()
    qtbot.waitUntil(lambda: tray.panel.devices_page.login_row.status.fullText() == "On")
    tray._rebuild_menu()
    texts = [a.text() for a in tray.menu.actions()]
    assert texts[-2:] == ["Start at login", "Quit Orbit"]


def test_login_states():
    assert login_status("blocked", None, None) == ("Off in System Settings > Login Items", "muted")
    assert login_status("on", None, "no") == ("no", "error")


# ---- being asked to end while starting -----------------------------------------------------

ENDED_EARLY = """
import os, signal, sys, time
from orbit.applet import app

def swallows(*_):
    try:
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(1)
    except BaseException:
        pass
    return 3

app._run = swallows
sys.exit(app.main(["--replace"]))
"""

ENDED_BEFORE_THE_LOOP = """
import os, signal, sys
from PySide6.QtWidgets import QApplication
from orbit.applet import app

loop = QApplication.exec
def exec_(*_):
    os.kill(os.getpid(), signal.SIGTERM)
    return loop()

QApplication.exec = exec_
sys.exit(app.main(["--replace", "--quit-after", "5"]))
"""


@pytest.mark.parametrize("code", [ENDED_EARLY, ENDED_BEFORE_THE_LOOP])
def test_ended_while_starting_is_a_clean_and_quick_exit(code):
    """Its login job starts the applet again after any other exit code."""
    started = time.monotonic()
    assert subprocess.run([sys.executable, "-c", code], timeout=30).returncode == 0
    assert time.monotonic() - started < 5
