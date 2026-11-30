"""Local inference adapter. Bodies travel over pipes and are never logged."""

import json
import subprocess
import sys
from pathlib import Path
from threading import Event
from time import monotonic

MODEL_PATH = Path(__file__).resolve().with_name("spam_model")
BATCH_TIMEOUT = 120


class SpamUnavailable(Exception):
    pass


def predict(bodies: list[str], *, cancel: Event | None = None) -> list[bool | None]:
    if cancel is not None and cancel.is_set():
        return [None] * len(bodies)
    if not (MODEL_PATH / "model.safetensors").is_file():
        raise SpamUnavailable(
            "Spam filtering unavailable. The app's local model files are missing."
        )
    python = Path(sys.executable)
    if python.name.lower() == "pythonw.exe":
        python = python.with_name("python.exe")
    try:
        with subprocess.Popen(
            [str(python), "-m", "sigma_mail.spam_predict", str(MODEL_PATH)],
            cwd=Path(__file__).resolve().parent.parent,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ) as worker:
            try:
                output = _read_prediction(worker, json.dumps(bodies), cancel)
                if output is None:
                    return [None] * len(bodies)
                if worker.returncode:
                    raise ValueError("Inference failed")
            finally:
                if worker.poll() is None:
                    worker.kill()
                    worker.communicate()
        labels = json.loads(output)
        if (
            not isinstance(labels, list)
            or len(labels) != len(bodies)
            or any(type(label) not in (bool, type(None)) for label in labels)
        ):
            raise ValueError("Invalid labels")
        return labels
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise SpamUnavailable(
            "Spam filtering unavailable. Check the local model files and Python dependencies."
        ) from None


def _read_prediction(
    worker: subprocess.Popen[str], payload: str | None, cancel: Event | None
) -> str | None:
    deadline = monotonic() + BATCH_TIMEOUT
    while cancel is None or not cancel.is_set():
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(worker.args, BATCH_TIMEOUT)
        try:
            output, _ = worker.communicate(payload, timeout=min(remaining, 0.2))
            return output
        except subprocess.TimeoutExpired:
            # stdin is sent once; later calls wait for the same process's output.
            payload = None
    return None
