"""Offline TC-08/09 fixture and manual controls for delayed result delivery."""

import multiprocessing
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from PyQt6.QtWidgets import QApplication

from sigma_mail.inbox_cache import CachedMessage, InboxCache
from sigma_mail.inbox_controller import InboxController
from sigma_mail.inbox_service import InboxService
from sigma_mail.models import MessageSummary
from sigma_mail.widgets import MailboxWindow

MESSAGES = (
    (
        "A",
        "Alice Student <alice@example.org>",
        "Bob Reviewer <bob@example.org>",
        "Review Q4. literal a.b",
    ),
    (
        "B",
        "Alice Student <alice@example.org>",
        "Carol Editor <carol@example.org>",
        "Review Q7. literal axb",
    ),
    (
        "C",
        "Dan Tester <dan@example.org>",
        "Bob Reviewer <bob@example.org>",
        'Meeting Q2. Read "notes" in team/notes.',
    ),
    (
        "D",
        "Eve Guest <eve@example.org>",
        "Carol Editor <carol@example.org>",
        "Archive Q12.",
    ),
)


def seed_cache(path: Path) -> None:
    with closing(InboxCache(path)) as cache:
        cache.begin_scan("search-fixture@example.org")
        batch = []
        for uid, (label, sender, recipient, body) in enumerate(MESSAGES, 1):
            summary = MessageSummary(
                f"1:{uid}",
                sender,
                (recipient,),
                f"S-{label}",
                datetime(2026, 1, 1, tzinfo=timezone.utc),
                False,
            )
            batch.append((uid, CachedMessage(summary, body)))
        cache.commit_batch(1, batch)
        cache.finish_scan(1)


def no_network():
    raise AssertionError("The offline search fixture must never connect to Gmail.")


class SearchGate:
    def __init__(self, controller: InboxController) -> None:
        self.controller = controller
        self.hold_next = False
        self.held = None
        controller.search_ready.disconnect(controller._search_finished)
        controller.search_ready.connect(self.receive)

    def receive(self, request, response) -> None:
        if self.hold_next:
            self.hold_next = False
            self.held = (request, response)
        else:
            self.controller._search_finished(request, response)

    def deliver(self) -> None:
        if self.held is not None:
            request, response = self.held
            self.held = None
            self.controller._search_finished(request, response)


def main() -> int:
    app = QApplication([])
    with TemporaryDirectory() as directory:
        path = Path(directory) / "search.sqlite3"
        seed_cache(path)
        with closing(InboxService(path, connect=no_network)) as service:
            window = MailboxWindow(demo=False)
            controller = InboxController(service, window)
            gate = SearchGate(controller)
            toolbar = window.addToolBar("TC-09 fixture")
            hold = toolbar.addAction("Hold next result")
            deliver = toolbar.addAction("Deliver held result")
            deliver.setEnabled(False)
            state = toolbar.addAction("Fixture ready")
            state.setEnabled(False)

            def arm() -> None:
                gate.hold_next = True
                hold.setEnabled(False)
                state.setText("Waiting for a result")

            def release() -> None:
                request = gate.held[0]
                gate.deliver()
                state.setText(f"Delivered result {request}")
                print(
                    f"Delivered request {request}. {window.list_state.text()}",
                    flush=True,
                )
                hold.setEnabled(True)
                deliver.setEnabled(False)

            def update(request, response) -> None:
                if gate.held is not None and gate.held[0] == request:
                    state.setText(f"Result {request} held")
                    deliver.setEnabled(True)
                    print(f"Held request {request}", flush=True)
                else:
                    print(
                        f"Result {request} received. {window.list_state.text()}",
                        flush=True,
                    )

            hold.triggered.connect(arm)
            deliver.triggered.connect(release)
            controller.search_ready.connect(update)
            controller.start()
            window.show()
            return app.exec()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main())
