"""Playing the phone's sound on this computer: the header's sound button and what the status line says."""

import pytest
from applet_helpers import make_mock
from mock_orbitd import AUDIO_DECLINED, GALAXY_TAB, PIXEL_8, WORK_PHONE
from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtWidgets import QLabel

from orbit.applet import icons, model
from orbit.applet import panel as panel_mod
from orbit.applet.cards import ElidedLabel
from orbit.applet.client import DaemonClient
from orbit.applet.model import AudioButton, AudioPhone
from orbit.applet.panel import Panel
from orbit.applet.theme import LIGHT
from orbit.applet.tray import TrayController

SILENT = "Spotify blocks capturing its sound"


def audio(state="off", problem=None, silent=None):
    return {"state": state, "problem": problem, "silentApp": silent}


def dev(name="Pixel 8", sound=None, transport="lan", state="connected", paired=True):
    return {
        "id": name.lower(),
        "name": name,
        "paired": paired,
        "connected": state == "connected",
        "state": state,
        "transport": transport,
        "audio": sound,
    }


def make_panel(qtbot, client):
    panel = Panel(client, LIGHT, popup=False)
    qtbot.addWidget(panel)
    panel.show()
    qtbot.waitExposed(panel)
    return panel


def image(icon):
    return icon.pixmap(QSize(24, 24)).toImage()


def glyph(color):
    return image(icons.icon("unmute", color))


def click(qtbot, panel):
    qtbot.mouseClick(panel.sound, Qt.MouseButton.LeftButton)


def status(panel):
    return panel.status.fullText(), panel.status.property("role")


def sound_calls(mock):
    return [(r["method"], r["params"]) for r in mock.requests if r["method"].startswith("audio.")]


# -- model -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "device, expected",
    [
        ({}, None),  # daemons predating `audio`
        ({"audio": None}, None),
        ({"audio": "on"}, None),
        ({"audio": {"state": "bogus"}}, None),
        ({"audio": {"state": ["on"]}}, None),
        ({"audio": audio("on", silent="Spotify")}, {"state": "on", "silentApp": "Spotify"}),
        ({"audio": {"state": "off", "problem": 5}}, {"state": "off"}),
    ],
)
def test_device_audio(device, expected):
    assert model.device_audio(device) == expected


@pytest.mark.parametrize(
    "devices",
    [
        [],
        [dev(state="offline")],
        [dev(state="reconnecting", transport=None)],
        [dev(sound=audio(), paired=False)],
    ],
)
def test_button_is_hidden_without_a_connected_phone(devices):
    assert model.audio_button(devices) is None


@pytest.mark.parametrize(
    "devices, tip",
    [
        ([dev(transport="ble")], "Phone sound needs Wi-Fi"),
        ([dev()], "Update Orbit on Pixel 8 to play its sound here"),
        ([dev("Tab", transport="ble"), dev()], "Update Orbit on Pixel 8 to play its sound here"),
    ],
)
def test_button_says_why_no_phone_can_stream(devices, tip):
    assert model.audio_button(devices) == AudioButton(None, tip)


@pytest.mark.parametrize(
    "state, tip",
    [("off", "Play Pixel 8's sound here"), ("asking", "Cancel"), ("on", "Stop playing Pixel 8's sound")],
)
def test_button_with_one_phone_that_can_stream(state, tip):
    devices = [dev("Tab", transport="ble"), dev("Old phone"), dev(sound=audio(state))]
    assert model.audio_button(devices) == AudioButton(state, tip, (AudioPhone("pixel 8", "Pixel 8", state),))


def test_unanswered_start_counts_as_asking():
    assert model.audio_button([dev(sound=audio())], {"pixel 8"}).state == "asking"
    assert model.audio_button([dev(sound=audio("on"))], {"pixel 8"}).state == "on"
    assert model.audio_button([dev(sound=audio())], {"tab"}).state == "off"


@pytest.mark.parametrize(
    "states, state",
    [(("off", "off"), "off"), (("off", "on"), "on"), (("on", "asking"), "asking"), (("asking", "off"), "asking")],
)
def test_button_with_several_phones_shows_the_busiest(states, state):
    button = model.audio_button([dev("A", sound=audio(states[0])), dev("B", sound=audio(states[1]))])
    assert (button.state, button.tip) == (state, "Choose which phone's sound to play here")
    assert button.phones == (AudioPhone("a", "A", states[0]), AudioPhone("b", "B", states[1]))


@pytest.mark.parametrize(
    "devices, text",
    [
        ([dev(sound=audio())], "Pixel 8 connected"),
        ([dev(sound=audio("off", problem="Declined"))], "Pixel 8 connected"),
        ([dev(sound=audio("asking"))], "Allow it on Pixel 8..."),
        ([dev(sound=audio("on")), dev("Tab", transport="ble")], "Playing Pixel 8's sound"),
        ([dev(sound=audio("on", silent="Spotify"))], SILENT),
        ([dev(sound=audio("on")), dev("Tab", sound=audio("on"))], "Playing Pixel 8's and Tab's sound"),
        ([dev(sound=audio("on")), dev("Tab", sound=audio("on", silent="Spotify"))], SILENT),
        ([dev(sound=audio("on", silent="Spotify")), dev("Tab", sound=audio("asking"))], "Allow it on Tab..."),
    ],
)
def test_summary(devices, text):
    assert model.summary(devices) == text


@pytest.mark.parametrize(
    "error, start, text",
    [
        ({"code": model.ORBITD_DOWN, "message": "orbitd is not running"}, True, "orbitd is not running"),
        ({"code": model.ORBITD_UNRESPONSIVE, "message": "orbitd isn't responding"}, True, "orbitd isn't responding"),
        ({"code": "not_connected", "message": "phone offline"}, True, "Pixel 8 is offline"),
        ({"code": "not_found", "message": "unknown device"}, True, "Pixel 8 is offline"),
        ({"code": "not_paired", "message": "x"}, True, "Pixel 8 isn't paired"),
        ({"code": "timeout", "message": "x"}, True, "Pixel 8 didn't respond"),
        ({"code": "failed", "message": "x"}, True, "Couldn't play Pixel 8's sound"),
        ({"code": "bad_request", "message": "unknown method"}, False, "Couldn't stop Pixel 8's sound"),
    ],
)
def test_audio_failure(error, start, text):
    assert model.audio_failure(error, "Pixel 8", start) == text


def test_problem_is_news_once_and_only_if_it_came_up_while_connected():
    p = model.AudioProblems()
    old, new = [dev(sound=audio(problem="Old"))], [dev(sound=audio(problem="New"))]
    p.update(old)
    p.update(old)
    assert p.news is None
    p.update(new)
    assert p.news == "New"
    p.told()
    p.update(new)
    assert p.news is None
    p.update([dev(sound=None)])  # the session dropped; orbitd may keep the problem for the next one
    p.update(new)
    assert p.news is None
    p.reset()
    p.update(old)
    assert p.news is None


def test_problem_after_another_start_is_news_again():
    p = model.AudioProblems()
    declined = [dev(sound=audio(problem="Declined"))]
    for step in ([dev(sound=audio())], declined):
        p.update(step)
    assert p.news == "Declined"
    p.update([dev(sound=audio("asking"))])
    assert p.news is None  # no longer true
    p.update(declined)
    assert p.news == "Declined"


# -- the button -------------------------------------------------------------------------------


def test_click_plays_and_click_stops(qtbot, client, mock):
    mock.audio_answer = None
    panel = make_panel(qtbot, client)
    button = panel.sound
    assert button.isVisible() and button.isEnabled()
    assert button.toolTip() == button.accessibleName() == "Play Pixel 8's sound here"
    assert image(button.icon()) == glyph(LIGHT.muted)
    assert button.geometry().right() < panel.devices_button.geometry().left()
    assert button.iconSize() == panel.devices_button.iconSize() and button.size() == panel.devices_button.size()

    click(qtbot, panel)
    qtbot.waitUntil(lambda: status(panel) == ("Allow it on Pixel 8...", "time"))
    assert button.toolTip() == button.accessibleName() == "Cancel"
    frame = image(button.icon())
    assert frame != glyph(LIGHT.muted)
    qtbot.waitUntil(lambda: image(button.icon()) != frame, timeout=1000)  # it spins

    mock.set_audio(PIXEL_8, "on")
    qtbot.waitUntil(lambda: status(panel) == ("Playing Pixel 8's sound", "time"))
    assert button.toolTip() == button.accessibleName() == "Stop playing Pixel 8's sound"
    assert image(button.icon()) == glyph(LIGHT.accent)

    click(qtbot, panel)
    qtbot.waitUntil(lambda: status(panel) == ("Pixel 8, Galaxy Tab S9 connected", "time"))
    assert image(button.icon()) == glyph(LIGHT.muted)
    assert sound_calls(mock) == [("audio.start", {"id": PIXEL_8}), ("audio.stop", {"id": PIXEL_8})]


def test_click_while_asking_cancels(qtbot, client, mock):
    mock.audio_answer = None
    panel = make_panel(qtbot, client)
    click(qtbot, panel)
    qtbot.waitUntil(lambda: client.devices[0]["audio"]["state"] == "asking")
    click(qtbot, panel)
    qtbot.waitUntil(lambda: client.devices[0]["audio"]["state"] == "off")
    assert sound_calls(mock) == [("audio.start", {"id": PIXEL_8}), ("audio.stop", {"id": PIXEL_8})]
    assert panel.sound.toolTip() == "Play Pixel 8's sound here"


def test_button_is_busy_from_the_click_on(qtbot, client, mock):
    client.quick_timeout_ms = 100  # a start reaches the phone, so it may take longer than local requests
    mock.method_delay_s["audio.start"] = 0.4
    panel = make_panel(qtbot, client)
    click(qtbot, panel)
    assert panel.sound.toolTip() == "Cancel" and image(panel.sound.icon()) != glyph(LIGHT.muted)
    assert status(panel)[0] == "Pixel 8, Galaxy Tab S9 connected"  # the phone was not asked yet
    qtbot.waitUntil(lambda: status(panel)[0] == "Playing Pixel 8's sound", timeout=2000)


def test_spinner_rests_while_the_panel_is_closed(qtbot, client, mock):
    panel = make_panel(qtbot, client)
    mock.set_audio(PIXEL_8, "asking")
    qtbot.waitUntil(lambda: panel.sound._spin.isActive())
    panel.hide()
    assert not panel.sound._spin.isActive()
    panel.show()
    assert panel.sound._spin.isActive()
    mock.set_audio(PIXEL_8, "on")
    qtbot.waitUntil(lambda: not panel.sound._spin.isActive())


def test_only_shown_on_the_activities_page(qtbot, client, mock):
    panel = make_panel(qtbot, client)
    panel.show_devices()
    assert not panel.sound.isVisible()
    mock.set_audio(PIXEL_8, "on")
    qtbot.waitUntil(lambda: panel.sound.view.state == "on")
    assert not panel.sound.isVisible() and status(panel)[0].startswith("Connected to orbitd")
    panel.show_activities()
    assert panel.sound.isVisible() and status(panel)[0] == "Playing Pixel 8's sound"


def test_phone_on_bluetooth_or_with_an_old_app(qtbot, client, mock):
    panel = make_panel(qtbot, client)
    client.request("devices.disconnect", {"id": PIXEL_8})
    qtbot.waitUntil(lambda: panel.sound.toolTip() == "Phone sound needs Wi-Fi")
    assert panel.sound.isVisible() and not panel.sound.isEnabled()

    client.request("devices.disconnect", {"id": GALAXY_TAB})
    qtbot.waitUntil(lambda: not panel.sound.isVisible())

    old = [{k: v for k, v in d.items() if k != "audio"} for d in mock.devices]
    mock.set_devices(old)
    client.request("devices.connect", {"id": PIXEL_8})
    qtbot.waitUntil(lambda: panel.sound.isVisible())
    assert not panel.sound.isEnabled()
    assert panel.sound.toolTip() == panel.sound.accessibleName() == "Update Orbit on Pixel 8 to play its sound here"
    click(qtbot, panel)
    qtbot.wait(100)
    assert sound_calls(mock) == []


def test_several_phones_share_a_menu(qtbot, client, mock):
    mock.audio_answer = None
    panel = make_panel(qtbot, client)
    client.request("devices.connect", {"id": WORK_PHONE})
    qtbot.waitUntil(lambda: len(panel.sound.view.phones) == 2)
    assert panel.sound.size() == panel.devices_button.size()
    menu = panel.sound.phones_menu
    shown = []

    def pick(name):
        """Clicks the button and then the menu entry of phone `name`. Some Qt versions return from the
        first click only once the menu has closed."""

        def choose():
            try:
                shown.append([(a.text(), a.isCheckable(), a.isChecked()) for a in menu.actions()])
                act = next(a for a in menu.actions() if a.text().startswith(name))
                qtbot.mouseClick(menu, Qt.MouseButton.LeftButton, pos=menu.actionGeometry(act).center())
            finally:
                menu.hide()

        QTimer.singleShot(100, choose)
        click(qtbot, panel)

    pick("Work Phone")
    qtbot.waitUntil(lambda: status(panel)[0] == "Allow it on Work Phone...")
    mock.set_audio(PIXEL_8, "on")
    qtbot.waitUntil(lambda: panel.sound.view.phones[0].state == "on")
    pick("Work Phone")
    qtbot.waitUntil(lambda: status(panel)[0] == "Playing Pixel 8's sound")
    pick("Pixel 8")
    qtbot.waitUntil(lambda: panel.sound.view.state == "off")
    assert shown == [
        [("Pixel 8", True, False), ("Work Phone", True, False)],
        [("Pixel 8", True, True), ("Work Phone - asking...", True, True)],
        [("Pixel 8", True, True), ("Work Phone", True, False)],
    ]
    assert sound_calls(mock) == [
        ("audio.start", {"id": WORK_PHONE}),
        ("audio.stop", {"id": WORK_PHONE}),
        ("audio.stop", {"id": PIXEL_8}),
    ]

    client.request("devices.disconnect", {"id": WORK_PHONE})
    qtbot.waitUntil(lambda: len(panel.sound.view.phones) == 1)
    assert panel.sound.menu() is None
    click(qtbot, panel)
    qtbot.waitUntil(lambda: status(panel)[0] == "Allow it on Pixel 8...")


# -- the status line --------------------------------------------------------------------------


def test_silent_app_is_named(qtbot, client, mock):
    mock.audio_silent_app = "Spotify"
    panel = make_panel(qtbot, client)
    click(qtbot, panel)
    qtbot.waitUntil(lambda: status(panel) == (SILENT, "time"), timeout=2000)
    assert panel.status.toolTip() == SILENT
    assert panel.status.text() == SILENT  # not elided
    assert panel.sound.toolTip() == "Stop playing Pixel 8's sound"


def test_app_names_are_not_markup(qtbot):
    label = ElidedLabel("<b>Radio</b>")
    qtbot.addWidget(label)
    plain = QLabel("<b>Radio</b>")
    plain.setTextFormat(Qt.TextFormat.PlainText)
    qtbot.addWidget(plain)
    for w in (label, plain):
        w.resize(200, 20)
    assert label.grab().toImage() == plain.grab().toImage()


def test_problem_shows_for_a_while_once(qtbot, client, mock, monkeypatch):
    monkeypatch.setattr(panel_mod, "MESSAGE_VISIBLE_MS", 400)
    mock.audio_answer = False
    panel = make_panel(qtbot, client)
    header = panel.devices_button.y(), panel.pages.y()
    click(qtbot, panel)
    qtbot.waitUntil(lambda: status(panel) == (AUDIO_DECLINED, "error"), timeout=2000)
    qtbot.wait(50)
    assert (panel.devices_button.y(), panel.pages.y()) == header
    assert image(panel.sound.icon()) == glyph(LIGHT.muted)
    qtbot.waitUntil(lambda: status(panel) == ("Pixel 8, Galaxy Tab S9 connected", "time"), timeout=2000)

    client.request("devices.connect", {"id": WORK_PHONE})  # orbitd lists the old problem again
    qtbot.waitUntil(lambda: "Work Phone" in status(panel)[0])
    assert client.devices[0]["audio"]["problem"] == AUDIO_DECLINED
    assert panel.status.property("role") == "time"


def test_starting_again_takes_the_problem_away(qtbot, client, mock):
    mock.audio_answer = False
    panel = make_panel(qtbot, client)
    click(qtbot, panel)
    qtbot.waitUntil(lambda: status(panel) == (AUDIO_DECLINED, "error"), timeout=2000)
    mock.audio_answer = None
    click(qtbot, panel)
    assert panel.status.property("role") == "time"
    qtbot.waitUntil(lambda: status(panel) == ("Allow it on Pixel 8...", "time"))


def test_problem_from_before_the_applet_connected_is_not_shown(qtbot, sock_path):
    m = make_mock(sock_path)
    m.set_audio(PIXEL_8, "off", problem=AUDIO_DECLINED)
    c = DaemonClient(sock_path)
    panel = make_panel(qtbot, c)
    seen = []
    c.devicesChanged.connect(lambda *_: seen.append(status(panel)[1]))
    c.start()
    try:
        qtbot.waitUntil(lambda: bool(c.devices), timeout=5000)
        m.stop()  # orbitd restarts and lists it once more
        qtbot.waitUntil(lambda: not c.connected, timeout=3000)
        m.start()
        qtbot.waitUntil(lambda: bool(c.devices), timeout=8000)
        assert make_panel(qtbot, c).status.property("role") == "time"  # as after a theme change
        assert set(seen) == {"time"}
        m.set_audio(PIXEL_8, "off", problem="Nobody answered on the phone")
        qtbot.waitUntil(lambda: status(panel) == ("Nobody answered on the phone", "error"))
    finally:
        c.stop()
        m.stop()


def test_problem_while_the_panel_is_closed_waits_for_it_to_open(qtbot, client, mock, monkeypatch):
    monkeypatch.setattr(panel_mod, "MESSAGE_VISIBLE_MS", 200)
    panel = make_panel(qtbot, client)
    panel.hide()
    mock.set_audio(PIXEL_8, "off", problem=AUDIO_DECLINED)
    qtbot.wait(500)
    panel.show()
    assert status(panel) == (AUDIO_DECLINED, "error")
    qtbot.waitUntil(lambda: panel.status.property("role") == "time", timeout=2000)


@pytest.mark.parametrize(
    "error, text",
    [
        ({"code": "failed", "message": "the phone's sound cannot be streamed here"}, "Couldn't play Pixel 8's sound"),
        ({"code": "not_connected", "message": "phone offline"}, "Pixel 8 is offline"),
    ],
)
def test_failed_start_is_told(qtbot, client, mock, monkeypatch, error, text):
    monkeypatch.setattr(panel_mod, "MESSAGE_VISIBLE_MS", 300)
    panel = make_panel(qtbot, client)
    mock.fail_next["audio.start"] = error
    click(qtbot, panel)
    qtbot.waitUntil(lambda: status(panel) == (text, "error"))
    assert image(panel.sound.icon()) == glyph(LIGHT.muted) and panel.sound.isEnabled()
    qtbot.waitUntil(lambda: status(panel) == ("Pixel 8, Galaxy Tab S9 connected", "time"), timeout=2000)


def test_orbitd_dying_or_frozen_during_a_start_is_told(qtbot, client, mock, monkeypatch):
    monkeypatch.setattr(panel_mod, "MESSAGE_VISIBLE_MS", 300)
    client.timeouts_ms["audio.start"] = client.probe_timeout_ms = 100
    panel = make_panel(qtbot, client)
    mock.unresponsive = True
    click(qtbot, panel)
    qtbot.waitUntil(lambda: status(panel) == ("orbitd isn't responding", "error"), timeout=2000)
    assert panel.sound.toolTip() == "Play Pixel 8's sound here"

    client.timeouts_ms["audio.start"] = 5000
    click(qtbot, panel)
    assert panel.sound.toolTip() == "Cancel"
    mock.stop()
    qtbot.waitUntil(lambda: status(panel) == ("lost the connection to orbitd", "error"), timeout=2000)
    assert not panel.sound.isVisible()
    qtbot.waitUntil(lambda: status(panel) == ("orbitd not running - reconnecting", "time"), timeout=2000)


def test_tray_tooltip_tells_what_plays(qtbot, client, mock):
    tray = TrayController(client, LIGHT)
    mock.set_audio(PIXEL_8, "on")
    qtbot.waitUntil(lambda: tray.tray.toolTip() == "Orbit - Playing Pixel 8's sound")
    mock.set_audio(PIXEL_8, "off")
    qtbot.waitUntil(lambda: tray.tray.toolTip() == "Orbit - Pixel 8, Galaxy Tab S9 connected")
