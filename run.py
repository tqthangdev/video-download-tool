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
    from core.engine import Engine
    from core.utils import CONFIG
    from core.updater.installer import cleanup_staging
    from gui.common.theme import apply_theme

    # A leftover staging folder from a previous update is removed here.
    cleanup_staging()

    app = QApplication(sys.argv)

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

    cleanup_state = {"done": False}

    def final_cleanup():
        if cleanup_state["done"]:
            return
        cleanup_state["done"] = True
        try:
            window.final_cleanup()
        finally:
            executor.shutdown(wait=False)

    app.aboutToQuit.connect(final_cleanup)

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
