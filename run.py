import sys
from pathlib import Path


def _get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys._MEIPASS)
    return Path(__file__).resolve().parent


def main():
    # Imports live here so `--update` can run without loading Qt or the GUI.
    import asyncio
    from concurrent.futures import ThreadPoolExecutor

    from PyQt6.QtGui import QIcon
    from PyQt6.QtWidgets import QApplication
    from qasync import QEventLoop

    from gui.app.main_window import MainWindow
    from gui.app.single_instance import SingleInstance
    from gui.app.application_runtime import ApplicationRuntime
    from core.engine import Engine
    from core.ipc.protocol import parse_protocol_url
    from core.logger import logger
    from core.utils import CONFIG
    from core.updater.installer import cleanup_staging
    from gui.common.theme import apply_theme

    argv = sys.argv[1:]
    background = "--background" in argv
    protocol_url = None
    for index, value in enumerate(argv):
        if value == "--url" and index + 1 < len(argv):
            protocol_url = argv[index + 1]
        elif value.startswith("--url="):
            protocol_url = value.split("=", 1)[1]
    if protocol_url and parse_protocol_url(protocol_url) is None:
        logger.warning("[protocol] ignoring unsupported URL")
        protocol_url = None

    # A leftover staging folder from a previous update is removed here.
    cleanup_staging()

    app = QApplication(sys.argv)

    instance = SingleInstance()
    if not instance.acquire():
        if protocol_url:
            payload = {"action": "background_open", "url": protocol_url}
        elif background:
            payload = {"action": "background_open"}
        else:
            payload = {"action": "show"}
        instance.send(payload)
        return

    # The whole look comes from one stylesheet, applied before any window exists.
    apply_theme(CONFIG.get("theme", "system"), app)

    icon_path = _get_base_dir() / "assets" / "app" / "icon.png"
    if icon_path.exists():
        app.setWindowIcon(QIcon(str(icon_path)))

    loop = QEventLoop(app)
    asyncio.set_event_loop(loop)

    # yt-dlp downloads run in this pool so they never block the Qt event loop.
    # Reserve extra threads for interactive work (preview extraction, thumbnails).
    max_workers = int(CONFIG.get("max_workers", 3))
    executor = ThreadPoolExecutor(max_workers=max_workers + 8)
    loop.set_default_executor(executor)

    engine = Engine(max_workers=max_workers, config=CONFIG)
    engine.start_network()
    window = MainWindow(engine)

    runtime = ApplicationRuntime(
        window,
        engine,
        loop,
        executor,
        single_instance=instance,
    )
    if background:
        window.mark_background_launch()
    runtime.start()

    cleanup_state = {"done": False}

    def final_cleanup():
        if cleanup_state["done"]:
            return
        cleanup_state["done"] = True
        try:
            window.final_cleanup()
            runtime.stop()
        finally:
            executor.shutdown(wait=False)

    app.aboutToQuit.connect(final_cleanup)

    if background and runtime.tray is not None:
        window.hide()
    elif background:
        # No tray means this window is the only way back in, so show it and
        # release the deferred restore prompt.
        window.show_from_tray()
    else:
        window.show()

    try:
        with loop:
            loop.run_forever()
    finally:
        final_cleanup()


if __name__ == "__main__":
    # `--update` runs the standalone updater, which replaces this installation
    # after the app exits. It must not import Qt (see core/updater/apply.py).
    if "--update" in sys.argv[1:]:
        from core.updater.apply import run_from_cli

        sys.exit(run_from_cli(sys.argv[1:]))

    try:
        main()
    except Exception:
        from core.logger import logger

        logger.critical("Critical error / crash occurred", exc_info=True)
        raise
