"""CPU prediction subprocess for the model supplied with the application."""

import json
import os
import sys
from pathlib import Path

from .spam_preprocessing import LABELS, encode_body, normalize_body


def main() -> None:
    # Drain stdin before loading the model so the parent can enforce its deadline.
    bodies = json.load(sys.stdin)
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    import torch
    from transformers import AutoModelForSequenceClassification, AutoTokenizer

    model_path = Path(sys.argv[1])
    config = json.loads(
        (model_path / "preprocessing_config.json").read_text(encoding="utf-8")
    )
    labels = json.loads(
        (model_path / "label_mappings.json").read_text(encoding="utf-8")
    )
    if (
        labels["id2label"] != {"0": "Not spam", "1": "Spam"}
        or config["threshold"] != 0.5
    ):
        raise ValueError("Unexpected model configuration")
    torch.set_num_threads(4)
    tokenizer = AutoTokenizer.from_pretrained(model_path, local_files_only=True)
    model = (
        AutoModelForSequenceClassification.from_pretrained(
            model_path,
            local_files_only=True,
            use_safetensors=True,
            attn_implementation="eager",
        )
        .to("cpu")
        .eval()
    )
    if model.config.id2label != LABELS:
        raise ValueError("Unexpected labels")
    results = []
    with torch.inference_mode():
        for body in bodies:
            if not normalize_body(body):
                results.append(None)
                continue
            encoded = encode_body(body, tokenizer, config)
            batch = tokenizer.pad([encoded], return_tensors="pt")
            score = float(torch.softmax(model(**batch).logits.float(), dim=-1)[0, 1])
            results.append(score >= 0.5)
    json.dump(results, sys.stdout)


if __name__ == "__main__":
    main()
