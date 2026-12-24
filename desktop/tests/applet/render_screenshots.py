"""Render the applet's main states to PNGs against the mock daemon (for visual review).

uv run python tests/applet/render_screenshots.py OUT_DIR [--platform cocoa|xcb]
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("out", type=Path)
    ap.add_argument(
        "--platform", default="offscreen", help="QT_QPA_PLATFORM; a native one puts the windows on the real screen"
    )
    args = ap.parse_args()
    if args.platform:
        os.environ["QT_QPA_PLATFORM"] = args.platform

    from mock_orbitd import AUDIO_DECLINED, PIXEL_7A, PIXEL_8, WORK_PHONE, MockOrbitd
    from PySide6.QtCore import QEventLoop, QRect, Qt, QTimer
    from PySide6.QtGui import QPainter, QPixmap
    from PySide6.QtWidgets import QApplication

    from orbit.applet import theme as themes
    from orbit.applet.client import DaemonClient
    from orbit.applet.login import LoginStart
    from orbit.applet.model import now_ms
    from orbit.applet.pairing import PairingDialog
    from orbit.applet.panel import Panel
    from orbit.applet.tray import TrayController

    app = QApplication(["render"])
    app.setStyle("Fusion")
    args.out.mkdir(parents=True, exist_ok=True)

    def wait(ms: int) -> None:
        loop = QEventLoop()
        QTimer.singleShot(ms, loop.quit)
        loop.exec()

    def save(widget, name: str) -> None:
        widget.activities_page.tick(now_ms())
        path = args.out / f"{name}.png"
        widget.grab().save(str(path))
        print(path)

    def save_with_menu(panel, menu, name: str) -> None:
        """Offscreen a menu is a window of its own, so it is painted onto the panel where it would open."""
        at = panel.sound.mapTo(panel, panel.sound.rect().bottomLeft())
        menu.popup(panel.mapToGlobal(at))
        wait(200)
        ratio = panel.devicePixelRatio()
        pix = QPixmap(panel.rect().united(QRect(at, menu.size())).size() * ratio)
        pix.setDevicePixelRatio(ratio)
        pix.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pix)
        painter.drawPixmap(0, 0, panel.grab())
        painter.drawPixmap(at, menu.grab())
        painter.end()
        menu.hide()
        path = args.out / f"{name}.png"
        pix.save(str(path))
        print(path)

    def save_sound_states(panel, mock, mode: str) -> None:
        save(panel, f"sound-off-{mode}")
        mock.set_audio(PIXEL_8, "asking")
        wait(300)
        save(panel, f"sound-asking-{mode}")
        mock.set_audio(PIXEL_8, "on")
        wait(200)
        save(panel, f"sound-on-{mode}")
        mock.set_audio(PIXEL_8, "on", silent_app="Spotify")
        wait(200)
        save(panel, f"sound-silent-app-{mode}")
        mock.set_audio(PIXEL_8, "off", problem=AUDIO_DECLINED)
        wait(200)
        save(panel, f"sound-problem-{mode}")
        mock.set_audio(PIXEL_8, "on")
        panel.client.request("devices.connect", {"id": WORK_PHONE})
        wait(200)
        save_with_menu(panel, panel.sound.phones_menu, f"sound-two-phones-{mode}")
        panel.client.request("devices.disconnect", {"id": WORK_PHONE})
        panel.client.request("devices.disconnect", {"id": PIXEL_8})
        wait(200)
        save(panel, f"sound-bluetooth-only-{mode}")
        panel.client.request("devices.connect", {"id": PIXEL_8})
        wait(200)

    def save_update_states(panel, mock, mode: str) -> None:
        for state in ("available", "downloading", "failed"):
            mock.set_update("0.3.0", state, "GitHub is not reachable" if state == "failed" else None)
            panel.client.refresh_status()
            wait(300)
            save(panel, f"update-{state}-{mode}")
        mock.set_update("0.3.0")
        panel.client.refresh_status()
        panel.show_devices()
        wait(300)
        save(panel, f"update-devices-{mode}")

    def save_login_states(panel, login, mode: str) -> None:
        panel.show_devices()
        wait(100)
        for name, state, step, error in (
            ("off", "off", None, None),
            ("installing", "off", "Installing", None),
            ("on", "on", None, None),
            ("blocked", "blocked", None, None),
            ("error", "off", None, "uv is missing. Install it from https://docs.astral.sh/uv/ and try again"),
        ):
            login.state, login.step, login.error = state, step, error
            login.changed.emit()
            wait(100)
            save(panel, f"login-{name}-{mode}")
        login.state, login.error = "on", None
        login.changed.emit()
        tray = TrayController(panel.client, panel.theme, login)
        tray._rebuild_menu()
        for name, step in (("", None), ("-installing", "Installing")):
            login.step = step
            login.changed.emit()
            tray.menu.popup(panel.mapToGlobal(panel.rect().topRight()))
            wait(200)
            path = args.out / f"login-menu{name}-{mode}.png"
            tray.menu.grab().save(str(path))
            print(path)
            tray.menu.hide()
        login.step = None

    for scenario in ("demo", "update", "login", "sound", "stale", "crowded", "idle", "empty", "down"):
        sock = str(Path(tempfile.mkdtemp(prefix="orb", dir="/tmp")) / "s.sock")
        mock = MockOrbitd(
            sock,
            scenario={"down": "empty"}.get(
                scenario, "demo" if scenario in ("stale", "sound", "update", "login") else scenario
            ),
            evolve=False,
        )
        mock.reconnect_hold_s = 0.2
        if scenario != "down":
            mock.start()
        for t in (themes.LIGHT, themes.DARK):
            mode = "dark" if t.dark else "light"
            app.setPalette(themes.palette(t))
            app.setStyleSheet(themes.stylesheet(t))
            client = DaemonClient(sock)
            client.start()
            login = LoginStart(read_state=lambda: "on")
            panel = Panel(client, t, popup=False, login=login)
            panel.show()
            wait(1200)
            if scenario in ("update", "login"):
                if scenario == "update":
                    save_update_states(panel, mock, mode)
                else:
                    save_login_states(panel, login, mode)
                panel.close()
                client.stop()
                continue
            if scenario == "sound":
                save_sound_states(panel, mock, mode)
                panel.close()
                client.stop()
                continue
            if scenario == "stale":
                mock.drop_device(PIXEL_8)
                wait(400)
                save(panel, f"stale-{mode}")
                mock.restore_device(PIXEL_8)
                wait(300)
                # The link drops just as play/pause is clicked: the action's result is the one in-card line.
                media = next(c for c in panel.activities_page.cards.values() if c.activity["kind"] == "media")
                mock.drop_device(PIXEL_8)
                media.trigger("media.pause")
                wait(800)
                save(panel, f"stale-notice-{mode}")
                panel.show_devices()
                wait(200)
                save(panel, f"stale-devices-{mode}")
                mock.restore_device(PIXEL_8)
                panel.close()
                client.stop()
                continue
            save(panel, f"{scenario}-{mode}")
            if scenario == "demo":
                media = next(c for c in panel.activities_page.cards.values() if c.activity["kind"] == "media")
                mock.fail_next_action = "phone is locked"
                media.trigger("media.next")
                wait(300)
                save(panel, f"action-error-{mode}")
                media.trigger("media.pause" if mode == "light" else "media.play")
                wait(300)
                save(panel, f"toggled-{mode}")
                mock.action_delay_s = 3
                media.trigger("media.next")
                download = next(c for c in panel.activities_page.cards.values() if c.activity["kind"] == "progress")
                download.trigger(download.activity["actions"][0]["id"])
                wait(400)
                save(panel, f"pending-{mode}")
                mock.action_delay_s = 0
                wait(3000)
                bar = panel.activities_page.scroll.verticalScrollBar()
                bar.setValue(bar.maximum())
                wait(100)
                save(panel, f"demo-scrolled-{mode}")
                panel.show_devices()
                wait(200)
                save(panel, f"devices-{mode}")
                pairing = {
                    "session": "s1",
                    "deviceId": PIXEL_7A,
                    "name": "Pixel 7a",
                    "sas": "042917",
                    "localAccepted": False,
                    "remoteAccepted": True,
                }
                dlg = PairingDialog(client, t, pairing)
                dlg.show()
                wait(200)
                path = args.out / f"pairing-{mode}.png"
                dlg.grab().save(str(path))
                print(path)
                dlg.done(0)
            panel.close()
            client.stop()
        if scenario != "down":
            mock.stop()


if __name__ == "__main__":
    main()
