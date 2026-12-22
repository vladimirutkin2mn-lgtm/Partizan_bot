from __future__ import annotations

import argparse
import asyncio
import json
from io import BytesIO
from pathlib import Path
from uuid import UUID

from PIL import Image, ImageEnhance, ImageFilter, ImageOps

from app.customer_telegram_profile_apply_reviewed import (
    _validate_target,
)
from app.runtime_store import get_runtime_store

CONFIRMATION = "APPLY_FEMDOM_PROFILE_HQ_AND_STORY_V1"
PROFILE_MARKER_NAMESPACE = "reviewed_customer_telegram_profile_hq"
STORY_MARKER_NAMESPACE = "reviewed_customer_telegram_story_publish"
PROFILE_OPERATION_ID = "femdom-profile-hq-username-removed-2026-10-08-v1"
STORY_OPERATION_ID = "femdom-story-2026-10-08-v1"
EXPECTED_DISPLAY_NAME = "Nika"
AVATAR_SIZE = (1024, 1024)
STORY_SIZE = (1080, 1920)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Read the result of the completed October profile and captioned story operation."
        )
    )
    parser.add_argument("--project-id", type=UUID, required=True)
    parser.add_argument("--expected-product-id", type=UUID, required=True)
    parser.add_argument("--expected-product-name", required=True)
    parser.add_argument("--profile-config", type=Path, required=True)
    parser.add_argument("--review-config", type=Path, required=True)
    parser.add_argument("--confirm", required=True)
    return parser


def _jpeg_bytes(image: Image.Image, *, quality: int = 95) -> bytes:
    output = BytesIO()
    image.save(
        output,
        format="JPEG",
        quality=quality,
        subsampling=0,
        optimize=True,
        progressive=True,
    )
    return output.getvalue()


def prepare_avatar_for_telegram(content: bytes) -> bytes:
    with Image.open(BytesIO(content)) as source:
        source = ImageOps.exif_transpose(source).convert("RGB")
        avatar = ImageOps.fit(
            source,
            AVATAR_SIZE,
            method=Image.Resampling.LANCZOS,
            centering=(0.5, 0.5),
        )
        avatar = avatar.filter(
            ImageFilter.UnsharpMask(radius=1.15, percent=125, threshold=3)
        )
        return _jpeg_bytes(avatar, quality=96)


def prepare_story_media(content: bytes) -> bytes:
    with Image.open(BytesIO(content)) as source:
        source = ImageOps.exif_transpose(source).convert("RGB")
        background = ImageOps.fit(
            source,
            STORY_SIZE,
            method=Image.Resampling.LANCZOS,
            centering=(0.5, 0.5),
        ).filter(ImageFilter.GaussianBlur(radius=42))
        background = ImageEnhance.Brightness(background).enhance(0.46)

        portrait = ImageOps.fit(
            source,
            (960, 960),
            method=Image.Resampling.LANCZOS,
            centering=(0.5, 0.5),
        ).filter(ImageFilter.UnsharpMask(radius=1.0, percent=115, threshold=3))

        canvas = background.copy()
        canvas.paste(portrait, (60, 390))
        return _jpeg_bytes(canvas, quality=94)


def _marker_key(project_id: UUID, operation_id: str) -> str:
    return f"{project_id}:{operation_id}"


async def run(args: argparse.Namespace) -> dict:
    if args.confirm != CONFIRMATION:
        raise ValueError(f"Exact confirmation is required: {CONFIRMATION}")

    _validate_target(args)
    # This one-off always required a caption. Never change the avatar or remove the
    # username before discovering the historical creative cannot be sent.
    store = get_runtime_store()
    profile_marker = store.get(PROFILE_MARKER_NAMESPACE, _marker_key(args.project_id, PROFILE_OPERATION_ID))
    story_marker = store.get(STORY_MARKER_NAMESPACE, _marker_key(args.project_id, STORY_OPERATION_ID))
    if not profile_marker or not story_marker:
        raise ValueError("The captioned story workflow has retired. Use Profile & stories instead.")

    return {
        "status": "DONE",
        "profile": profile_marker,
        "story": story_marker,
        "comment_published": False,
        "reply_published": False,
        "message_published": False,
    }


def main() -> int:
    args = build_parser().parse_args()
    result = asyncio.run(run(args))
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
