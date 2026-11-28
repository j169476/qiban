"""Offline construction of scoped Responses messages for role model ports."""

import base64
import io
import json
from pathlib import Path

from PIL import Image

from .errors import AssistantError
from .structured_output import strict_schema


def sanitized_images(images):
    if len(images) > 12:
        raise AssistantError("model_input_size", "本轮图片超过上限")
    for source in images:
        try:
            path = io.BytesIO(source) if isinstance(source, bytes) else Path(source)
            if (
                len(source) > 20_000_000
                if isinstance(source, bytes)
                else path.is_symlink() or path.stat().st_size > 20_000_000
            ):
                raise ValueError()
            with Image.open(path) as picture:
                if picture.width * picture.height > 25_000_000:
                    raise ValueError()
                target = io.BytesIO()
                picture.convert("RGBA" if "A" in picture.getbands() else "RGB").save(target, format="PNG")
                yield target.getvalue()
        except (OSError, ValueError, Image.DecompressionBombError):
            raise AssistantError("model_image", "提供的图片无法安全加载") from None


def role_input(instructions, content):
    messages = [{"role": "developer", "content": instructions}] if instructions else []
    return [*messages, {"role": "user", "content": content}]


def role_request(
    instructions, context, schema, model, reasoning_effort=None, service_tier=None, *, images=()
):
    content = json.dumps(context, ensure_ascii=False)
    if images:
        parts = [{"type": "input_text", "text": content}]
        size = 0
        for data in sanitized_images(images):
            size += len(data)
            if size > 32_000_000:
                raise AssistantError("model_input_size", "本轮内容超出模型上下文上限，请缩小输入范围。")
            parts.append(
                {
                    "type": "input_image",
                    "image_url": "data:image/png;base64," + base64.b64encode(data).decode("ascii"),
                }
            )
        content = parts
    body = {
        "model": model,
        **({"service_tier": service_tier} if service_tier else {}),
        **({"reasoning": {"effort": reasoning_effort}} if reasoning_effort is not None else {}),
        "store": False,
        "stream": True,
        "input": role_input(instructions, content),
        "text": {
            "format": {
                "type": "json_schema",
                "name": "result",
                "strict": True,
                "schema": strict_schema(schema),
            }
        },
    }
    if len(json.dumps(body, ensure_ascii=False).encode("utf8")) > (48_000_000 if images else 4_000_000):
        raise AssistantError("model_input_size", "本轮内容超出模型上下文上限，请缩小输入范围。")
    return body
