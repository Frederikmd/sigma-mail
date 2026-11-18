"""Application startup and dependency wiring. Run with python -m sigma_mail."""

import argparse
import multiprocessing
import sys
from collections.abc import Sequence
from pathlib import Path

from PyQt6.QtCore import QStandardPaths
from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import QApplication

from .controller import MailboxController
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
    app = QApplication(sys.argv[:1])
    app.setApplicationName("Σ Mail")
    app.setFont(QFont("Segoe UI", 10))
    window = MailboxWindow(demo=options.demo)
    if options.demo:
        controller = MailboxController(create_demo_repository(), window, DEMO_SENDER)
        controller.start()
        window.show()
        window.folders.setFocus()
        return app.exec()

    data_location = QStandardPaths.writableLocation(
        QStandardPaths.StandardLocation.AppLocalDataLocation
    )
    service = InboxService(options.cache or Path(data_location) / "inbox.sqlite3")
    try:
        controller = InboxController(service, window)
        controller.start()
        window.show()
        window.folders.setFocus()
        return app.exec()
    finally:
        service.close()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main(sys.argv[1:]))
