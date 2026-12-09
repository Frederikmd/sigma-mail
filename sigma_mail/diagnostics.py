"""Write application diagnostics without including mail or credentials."""

import faulthandler
import logging
import sys
import traceback
from logging.handlers import RotatingFileHandler
from pathlib import Path

from PyQt6.QtCore import QtMsgType, qInstallMessageHandler

logger = logging.getLogger(__name__)
_fault_file = None

QT_LEVELS = {
    QtMsgType.QtDebugMsg: logging.DEBUG,
    QtMsgType.QtInfoMsg: logging.INFO,
    QtMsgType.QtWarningMsg: logging.WARNING,
    QtMsgType.QtCriticalMsg: logging.ERROR,
    QtMsgType.QtFatalMsg: logging.CRITICAL,
}


def configure_logging(directory: Path) -> None:
    global _fault_file
    try:
        directory.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            directory / "sigma-mail.log",
            maxBytes=1_000_000,
            backupCount=2,
            encoding="utf-8",
        )
    except OSError:
        return
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[handler],
    )
    sys.excepthook = _log_exception
    qInstallMessageHandler(_log_qt_message)
    if _fault_file is None:
        try:
            _fault_file = (directory / "sigma-mail-fault.log").open("ab", buffering=0)
            faulthandler.enable(file=_fault_file, all_threads=True)
        except OSError:
            logger.warning("Could not enable native crash diagnostics.")


def _log_exception(error_type, error, frames) -> None:
    # Exception messages may contain data from a provider or the local cache.
    logger.critical("Unhandled %s\n%s", error_type.__name__, "".join(traceback.format_tb(frames)))


def _log_qt_message(kind, _context, message: str) -> None:
    logger.log(QT_LEVELS[kind], "%s", message)
