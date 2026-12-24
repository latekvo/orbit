"""`orbit-applet` entry point."""

from __future__ import annotations

import argparse
import ctypes
import ctypes.util
import logging
import os
import signal
import sys
from contextlib import nullcontext
from pathlib import Path

from .. import __version__, logs
from ..instance import Unreplaceable, only_one
from ..paths import frontend_lock

log = logging.getLogger("orbit.applet")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    from .model import default_socket_path

    p = argparse.ArgumentParser(prog="orbit-applet", description="Orbit tray applet (client of orbitd)")
    p.add_argument(
        "--socket", type=Path, default=None, help=f"orbitd socket (default: $ORBIT_SOCKET or {default_socket_path()})"
    )
    p.add_argument("--replace", action="store_true", help="end the applet that runs now and take its place")
    p.add_argument("--version", action="version", version=f"orbit-applet {__version__}")
    p.add_argument("--theme", choices=["auto", "light", "dark"], default="auto")
    p.add_argument("--show-panel", action="store_true", help="open the panel on startup (debug)")
    p.add_argument(
        "--screenshot", type=Path, metavar="PNG", help="debug: once data has loaded, save the panel to PNG and quit"
    )
    p.add_argument("--quit-after", type=float, metavar="SECONDS", help="debug: quit after N seconds")
    p.add_argument("-v", "--verbose", action="count", default=0)
    return p.parse_args(argv)


def hide_dock_icon() -> bool:
    """macOS: run as an accessory app (menu-bar only, no Dock icon or app switcher entry)."""
    try:
        objc = ctypes.cdll.LoadLibrary(ctypes.util.find_library("objc"))
        objc.objc_getClass.restype = ctypes.c_void_p
        objc.objc_getClass.argtypes = [ctypes.c_char_p]
        objc.sel_registerName.restype = ctypes.c_void_p
        objc.sel_registerName.argtypes = [ctypes.c_char_p]
        send = objc.objc_msgSend
        send.restype = ctypes.c_void_p
        send.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        app = send(objc.objc_getClass(b"NSApplication"), objc.sel_registerName(b"sharedApplication"))
        set_policy = ctypes.CFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_long)(
            ctypes.cast(send, ctypes.c_void_p).value
        )
        get_policy = ctypes.CFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.c_void_p)(
            ctypes.cast(send, ctypes.c_void_p).value
        )
        set_policy(app, objc.sel_registerName(b"setActivationPolicy:"), 1)  # Accessory
        return get_policy(app, objc.sel_registerName(b"activationPolicy")) == 1
    except (OSError, AttributeError, TypeError) as exc:
        log.warning("could not hide the Dock icon: %s", exc)
        return False


def main(argv: list[str] | None = None) -> int:
    from .model import default_socket_path

    args = parse_args(argv)
    logs.setup(logging.DEBUG if args.verbose > 1 else logging.INFO, "%(asctime)s %(name)s %(levelname)s: %(message)s")
    socket_path = args.socket or default_socket_path()
    # Until Qt runs. Asked to end this early, the applet must still count as quit, or its login job restarts it.
    # Not sys.exit: PySide swallows exceptions while it sets up its classes.
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    # A screenshot is taken in a moment, next to the applet that runs.
    alone = nullcontext() if args.screenshot else only_one(frontend_lock("applet", socket_path), args.replace)
    try:
        with alone:
            return _run(args, socket_path)
    except Unreplaceable as e:
        print(f"orbit-applet: {e}", file=sys.stderr)
        return 1


def _run(args: argparse.Namespace, socket_path: Path) -> int:
    from PySide6.QtCore import QTimer
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtWidgets import QApplication

    from . import theme as themes
    from .client import DaemonClient
    from .login import LoginStart
    from .tray import TrayController

    QApplication.setApplicationName("Orbit")
    QApplication.setDesktopFileName("orbit-applet")
    app = QApplication(sys.argv[:1])
    app.setQuitOnLastWindowClosed(False)
    app.setStyle("Fusion")
    if sys.platform == "darwin":
        log.info("dock icon hidden: %s", hide_dock_icon())

    def apply_theme():
        t = themes.resolve(args.theme)
        app.setPalette(themes.palette(t))
        app.setStyleSheet(themes.stylesheet(t))
        return t

    theme = apply_theme()
    log.info("platform=%s, theme=%s, socket=%s", app.platformName(), "dark" if theme.dark else "light", socket_path)

    client = DaemonClient(str(socket_path))
    login = LoginStart(args.socket)
    tray = TrayController(client, theme, login)
    tray.show()
    login.refresh()

    def on_scheme_changed(*_):
        t = apply_theme()
        if t != tray.theme:
            tray.set_theme(t)

    QGuiApplication.styleHints().colorSchemeChanged.connect(on_scheme_changed)
    client.start()

    if args.show_panel:
        QTimer.singleShot(500, tray.show_panel)  # once the tray icon has a real geometry
    if args.screenshot:
        _schedule_screenshot(app, client, tray, args.screenshot)
    if args.quit_after:
        QTimer.singleShot(int(args.quit_after * 1000), app.quit)

    def quit_on_signals():
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: app.quit())

    QTimer.singleShot(0, quit_on_signals)  # quit() does nothing before the loop runs
    # Let Python see the signals while Qt's loop runs.
    heartbeat = QTimer()
    heartbeat.timeout.connect(lambda: None)
    heartbeat.start(200)

    def shutdown():
        log.info("quitting")
        client.stop()
        tray.hide()

    app.aboutToQuit.connect(shutdown)
    code = app.exec()
    log.info("exited cleanly (code %d)", code)
    return code


def _schedule_screenshot(app, client, tray, path: Path) -> None:
    from PySide6.QtCore import QTimer

    from .model import now_ms

    def grab():
        tray.panel.activities_page.tick(now_ms())
        path.parent.mkdir(parents=True, exist_ok=True)
        ok = tray.panel.grab().save(str(path))
        log.info("screenshot saved=%s to %s (%dx%d)", ok, path, tray.panel.width(), tray.panel.height())
        app.exit(0 if ok else 1)

    # Wait for the first data and art to arrive (or for the connection to fail) before grabbing.
    QTimer.singleShot(2500, grab)


if __name__ == "__main__":
    sys.exit(main())
