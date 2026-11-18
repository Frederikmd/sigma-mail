"""Local inference adapter. Bodies travel over pipes and are never logged."""

import json
import os
import subprocess
from pathlib import Path


class SpamUnavailable(Exception):
    pass


def predict(bodies: list[str]) -> list[bool | None]:
    model = os.environ.get("SIGMA_MAIL_SPAM_MODEL", "")
    python = os.environ.get("SIGMA_MAIL_SPAM_PYTHON", "")
    preprocessing = os.environ.get("SIGMA_MAIL_SPAM_PREPROCESSING", "")
    if (
        not all(Path(value).is_file() for value in (python, preprocessing))
        or not (Path(model) / "model.safetensors").is_file()
    ):
        raise SpamUnavailable(
            "Spam filtering unavailable. Configure the local model and runtime."
        )
    try:
        result = subprocess.run(
            [
                python,
                str(Path(__file__).with_name("spam_predict.py")),
                model,
                preprocessing,
            ],
            input=json.dumps(bodies),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if result.returncode:
            raise ValueError("Inference failed")
        labels = json.loads(result.stdout)
        if len(labels) != len(bodies) or any(
            type(label) not in (bool, type(None)) for label in labels
        ):
            raise ValueError("Invalid labels")
        return labels
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise SpamUnavailable(
            "Spam filtering unavailable. Check the local model and runtime."
        ) from None
