"""Application startup and dependency wiring. Run with python -m sigma_mail."""

import sys

from PyQt6.QtGui import QFont
from PyQt6.QtWidgets import QApplication

from .controller import MailboxController
from .memory_repository import DEMO_SENDER, create_demo_repository
from .widgets import MailboxWindow


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("Σ Mail")
    app.setFont(QFont("Segoe UI", 10))
    repository = create_demo_repository()
    window = MailboxWindow()
    controller = MailboxController(repository, window, DEMO_SENDER)
    controller.start()
    window.show()
    window.folders.setFocus()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
