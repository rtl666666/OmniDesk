"""Explicit local weight directories. Never download a model while handling a request."""

import os
from functools import lru_cache
from pathlib import Path


def path(key):
    directory = Path(os.environ[key]).resolve(strict=True)
    if not directory.is_dir():
        raise ValueError(key)
    return str(directory)


@lru_cache(maxsize=1)
def clip_model():
    from transformers import CLIPModel, CLIPProcessor

    directory = path("CLIP_PATH")
    return CLIPModel.from_pretrained(
        directory, local_files_only=True, weights_only=True
    ).eval(), CLIPProcessor.from_pretrained(directory, local_files_only=True)


def features(values):
    import torch

    model, processor = clip_model()
    with torch.inference_mode():
        if isinstance(values[0], str):
            inputs = processor(
                text=values, padding=True, truncation=True, max_length=77, return_tensors="pt"
            )
            output = model.get_text_features(
                input_ids=inputs.input_ids, attention_mask=inputs.attention_mask
            )
        else:
            output = model.get_image_features(
                pixel_values=processor(images=values, return_tensors="pt").pixel_values
            )
        return torch.nn.functional.normalize(getattr(output, "pooler_output", output), dim=-1).cpu().numpy()


@lru_cache(maxsize=1)
def dense_model():
    from transformers import AutoModel, AutoTokenizer

    directory = path("BGE_PATH")
    return AutoModel.from_pretrained(
        directory, local_files_only=True, weights_only=True
    ).eval(), AutoTokenizer.from_pretrained(directory, local_files_only=True)


def embed(texts):
    import torch

    model, tokenizer = dense_model()
    with torch.inference_mode():
        inputs = tokenizer(texts, padding=True, truncation=True, max_length=512, return_tensors="pt")
        return (
            torch.nn.functional.normalize(model(**inputs).last_hidden_state[:, 0], dim=-1)
            .cpu()
            .numpy()
            .tolist()
        )
