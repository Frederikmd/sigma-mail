"""Start and reap the disposable search process away from the GUI thread."""

import multiprocessing
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from threading import Event
from time import monotonic

from .search_worker import SearchOutcome, run_search


class SearchService:
    def __init__(
        self, path: Path, *, timeout: float = 5.0, worker: Callable = run_search
    ) -> None:
        self._path = path
        self._timeout = timeout
        self._worker = worker
        self._monitor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="search")
        self._cancelled = Event()

    def start(self, query: str, advanced: bool) -> Future[SearchOutcome]:
        self.cancel()
        self._cancelled = Event()
        deadline = monotonic() + self._timeout
        return self._monitor.submit(
            self._run, query, advanced, self._cancelled, deadline
        )

    def cancel(self) -> None:
        self._cancelled.set()

    def wait_for_idle(self) -> None:
        self.cancel()
        self._monitor.submit(lambda: None).result()

    def close(self) -> None:
        self.cancel()
        self._monitor.shutdown(wait=True, cancel_futures=True)

    def _run(
        self, query: str, advanced: bool, cancelled: Event, deadline: float
    ) -> SearchOutcome:
        if cancelled.is_set():
            return SearchOutcome(error="Search cancelled.")
        context = multiprocessing.get_context("spawn")
        receiver, sender = context.Pipe(duplex=False)
        process = context.Process(
            target=self._worker, args=(self._path, query, advanced, sender), daemon=True
        )
        try:
            if monotonic() < deadline:
                process.start()
                sender.close()
                while not cancelled.is_set() and monotonic() < deadline:
                    remaining = max(0, deadline - monotonic())
                    if receiver.poll(min(0.03, remaining)):
                        result = receiver.recv()
                        if not cancelled.is_set() and monotonic() < deadline:
                            return result
                    elif not process.is_alive():
                        return SearchOutcome(
                            error="The search worker exited unexpectedly."
                        )
            if cancelled.is_set():
                return SearchOutcome(error="Search cancelled.")
            return SearchOutcome(error="Search timed out.")
        except (EOFError, OSError):
            return SearchOutcome(error="The search worker could not finish.")
        finally:
            receiver.close()
            sender.close()
            if process.pid is not None:
                if process.is_alive():
                    process.terminate()
                process.join(0.2)
                if process.is_alive():
                    process.kill()
                    process.join()
            process.close()
