"""Inference text preprocessing from the DistilBERT experiment (version 1)."""

import re
from unicodedata import normalize

LABELS = {0: "Not spam", 1: "Spam"}


def normalize_body(text: str) -> str:
    return re.sub(r"\s+", " ", normalize("NFKC", text).replace("\x00", "")).strip()


def select_token_excerpts(ids: list[int], budget: int) -> list[int]:
    if budget < 4:
        raise ValueError("Content budget must be at least 4 tokens")
    if len(ids) <= budget:
        return list(ids)
    beginning = (budget + 1) // 2
    middle = budget // 4
    end = budget - beginning - middle
    # Center the middle window and prevent overlap with the first or last window.
    start = max(beginning, min((len(ids) - middle) // 2, len(ids) - end - middle))
    return ids[:beginning] + ids[start : start + middle] + ids[-end:]


def encode_body(text: str, tokenizer, config: dict) -> dict:
    if config["version"] != 1:
        raise ValueError("Unsupported preprocessing version")
    maximum = int(config["max_length"])
    if not 8 <= maximum <= 512:
        raise ValueError("max_length must be between 8 and 512")
    text = normalize_body(text)
    if not text:
        raise ValueError("No usable body text")
    ids = tokenizer(text, add_special_tokens=False, truncation=False, verbose=False)[
        "input_ids"
    ]
    budget = maximum - tokenizer.num_special_tokens_to_add(pair=False)
    selected = select_token_excerpts(ids, budget)
    return dict(
        tokenizer.prepare_for_model(
            selected,
            add_special_tokens=True,
            truncation=False,
            return_attention_mask=True,
            return_token_type_ids=False,
        )
    )
