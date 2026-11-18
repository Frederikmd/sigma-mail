"""CPU prediction subprocess using the experiment's shared preprocessing."""

import importlib.util
import json
import os
import sys
from pathlib import Path


def main() -> None:
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    import torch
    from transformers import AutoModelForSequenceClassification, AutoTokenizer

    model_path = Path(sys.argv[1])
    spec = importlib.util.spec_from_file_location("spam_preprocessing", sys.argv[2])
    preprocessing = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(preprocessing)
    config = json.loads((model_path / "preprocessing_config.json").read_text())
    labels = json.loads((model_path / "label_mappings.json").read_text())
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
    if model.config.id2label != preprocessing.LABELS:
        raise ValueError("Unexpected labels")
    bodies = json.load(sys.stdin)
    results = []
    with torch.inference_mode():
        for body in bodies:
            if not preprocessing.normalize_body(body):
                results.append(None)
                continue
            encoded = preprocessing.encode_body(body, tokenizer, config)
            batch = tokenizer.pad([encoded], return_tensors="pt")
            score = float(torch.softmax(model(**batch).logits.float(), dim=-1)[0, 1])
            results.append(score >= 0.5)
    json.dump(results, sys.stdout)


if __name__ == "__main__":
    main()
