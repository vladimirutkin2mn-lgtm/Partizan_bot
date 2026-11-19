"""Prepare and inspect one scoped profile without applying or publishing it."""

import argparse
import asyncio
import json
from uuid import UUID

from app.config import get_settings
from app.llm import get_llm_provider
from app.runtime_store import get_runtime_store
from app.telegram_profile_context import TelegramProfileContextService
from app.telegram_profile_generation import (
    OpenAITelegramProfileImages,
    TelegramProfileGenerationService,
)


async def run(args):
    store = get_runtime_store()
    if (args.prepare_text or args.prepare_images) and store.ephemeral:
        raise ValueError("PROFILE_PAID_PREPARATION_REQUIRES_DURABLE_STORAGE")
    service = TelegramProfileGenerationService(store)
    row = service.reserve(project_id=args.project_id, product_id=args.product_id, cta_url=args.cta_url)
    if args.prepare_text:
        provider = get_llm_provider(max_output_tokens=1600, max_retries=0)
        if provider is None:
            raise ValueError("PROFILE_TEXT_PROVIDER_REQUIRED")
        row = await service.generate(
            project_id=args.project_id,
            product_id=args.product_id,
            plan_id=row["id"],
            provider=provider,
            allow_llm_call=True,
        )
    assets = {}
    if args.prepare_images:
        settings = get_settings()
        if not settings.openai_api_key:
            raise ValueError("PROFILE_IMAGE_PROVIDER_REQUIRED")
        assets = await service.generate_assets(
            project_id=args.project_id,
            product_id=args.product_id,
            plan_id=row["id"],
            generator=OpenAITelegramProfileImages(
                api_key=settings.openai_api_key,
                model=settings.creative_image_model,
                quality=settings.creative_image_quality,
            ),
            allow_image_calls=True,
        )
    if args.read_profile:
        from app.telegram_client_publishing import customer_telegram_client_publish_service

        # Existing readback also records a scoped observation for the ordinary writer.
        await customer_telegram_client_publish_service.profile_internal(args.project_id)
    context = TelegramProfileContextService(store).writer_context(
        project_id=args.project_id,
        product_id=args.product_id,
        review_plan_id=row["id"] if row["status"] == "PREPARED" else None,
        identity_id=args.identity_id,
    )
    return {
        "status": row["status"],
        "plan_id": row["id"],
        "source_fingerprint": row["source_fingerprint"],
        "prompt_version": row["prompt_version"],
        "text_provider_calls": row.get("provider_calls", 0),
        "usage": row.get("usage"),
        "assets": assets,
        "writer_context": context,
        "account_mutations": 0,
        "publications": 0,
        "destination_reachable": "NOT_CHECKED",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-id", type=UUID, required=True)
    parser.add_argument("--product-id", type=UUID, required=True)
    parser.add_argument("--cta-url", required=True)
    parser.add_argument("--identity-id", type=UUID)
    parser.add_argument(
        "--prepare-text", action="store_true", help="One possibly paid text call, at most once"
    )
    parser.add_argument("--prepare-images", action="store_true", help="At most two possibly paid image calls")
    parser.add_argument(
        "--read-profile", action="store_true", help="Read the connected account; never edit it"
    )
    print(json.dumps(asyncio.run(run(parser.parse_args())), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
