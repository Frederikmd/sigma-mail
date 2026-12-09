"""Application startup and dependency wiring. Run with python -m sigma_mail."""

import argparse
import logging
import multiprocessing
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from PyQt6.QtCore import QCoreApplication, QStandardPaths
from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import QApplication

from .appearance import apply_appearance
from .controller import MailboxController
from .diagnostics import configure_logging
from .inbox_controller import InboxController
from .inbox_service import InboxService
from .memory_repository import DEMO_SENDER, create_demo_repository
from .widgets import MailboxWindow


def main(argv: Sequence[str] = ()) -> int:
    parser = argparse.ArgumentParser(description="Sigma Mail")
    parser.add_argument(
        "--demo", action="store_true", help="Open the fictional prototype."
    )
    parser.add_argument("--cache", type=Path, help="SQLite file for one Gmail account.")
    options = parser.parse_args(argv)
    QCoreApplication.setApplicationName("Σ Mail")
    data_location = Path(QStandardPaths.writableLocation(
        QStandardPaths.StandardLocation.AppLocalDataLocation
    ))
    cache_path = options.cache or data_location / "inbox.sqlite3"
    configure_logging(cache_path.parent / "logs")
    logging.getLogger(__name__).info(
        "Starting Sigma Mail (pid=%d, packaged=%s).", os.getpid(), getattr(sys, "frozen", False)
    )
    app = QApplication(sys.argv[:1])
    app.setWindowIcon(QIcon(str(Path(__file__).with_name("assets") / "sigma.ico")))
    apply_appearance(app)
    window = MailboxWindow(demo=options.demo)
    if options.demo:
        controller = MailboxController(create_demo_repository(), window, DEMO_SENDER)
        controller.start()
        window.show()
        window.folders.setFocus()
        return app.exec()

    service = InboxService(cache_path)
    try:
        controller = InboxController(service, window)
        controller.start()
        window.show()
        window.folders.setFocus()
        return app.exec()
    finally:
        service.close()
        logging.getLogger(__name__).info("Sigma Mail finished shutting down.")


if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main(sys.argv[1:]))
