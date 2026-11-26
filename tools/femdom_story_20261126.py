"""One exact FemDom story; snapshot default, publish only after media review."""
from __future__ import annotations
import argparse, asyncio, base64, hashlib, json, os, shlex, subprocess, sys
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

PROJECT_ID = "124cdd70-49b0-48b3-aee0-a037dda4bcd0"
PRODUCT_ID = "52d7e59e-5ac5-4363-b829-c93e33e48272"
RELEASE = "8185e38d4bbe0b5ed60a688b4c52a1f5fd79796a"
ASSET_SHA = "8eaca7dfcfa336ad5582dac12151275849402423d06c7e711e2db595ac156a4c"
OPERATION = "femdom-story-2026-11-26-v2"
CONFIRM = "PUBLISH_NIKA_STORY_20261126_V2"
NAMESPACE = "reviewed_customer_telegram_story_publish"
ROOT = Path(__file__).resolve().parents[1] if "__file__" in globals() else None

async def remote():
    from app.customer_telegram_profile_apply_reviewed import _validate_target
    from app.runtime_store import get_runtime_store
    from app.telegram_client_publishing import customer_telegram_client_publish_service as service
    from telethon.tl import functions
    payload = json.load(sys.stdin)
    if payload.get("project_id") != PROJECT_ID or os.environ.get("PARTIZAN_RELEASE_SHA") != RELEASE:
        raise ValueError("TARGET_OR_RELEASE_MISMATCH")
    _validate_target(argparse.Namespace(project_id=UUID(PROJECT_ID),
        expected_product_id=UUID(PRODUCT_ID), expected_product_name="FemDom"))
    service._require_ready()
    profile = await service.profile_internal(UUID(PROJECT_ID))
    # Bind the exact account and actual profile without exporting credentials or bio links.
    client = service._transport._client(service._active_session_internal(UUID(PROJECT_ID)))
    await client.connect()
    try:
        if not await client.is_user_authorized():
            raise ValueError("SESSION_NOT_AUTHORIZED")
        me = await client.get_me()
        if getattr(me, "bot", False):
            raise ValueError("EXPECTED_USER_ACCOUNT")
        fingerprint = hashlib.sha256(json.dumps({
            "self_id": me.id, "display_name": profile.display_name,
            "username": profile.username, "about": profile.about,
            "avatar_photo_id": profile.avatar.photo_id if profile.avatar else None,
        }, sort_keys=True).encode()).hexdigest()
        store = get_runtime_store()
        if payload["mode"] == "snapshot":
            avatar = await client.download_profile_photo(me, file=bytes)
            if avatar and len(avatar) > 1048576:
                raise ValueError("AVATAR_EXPORT_TOO_LARGE")
            active = await client(functions.stories.GetPeerStoriesRequest(peer=me))
            archive = await client(functions.stories.GetStoriesArchiveRequest(peer=me, offset_id=0, limit=3))
            history = []
            for item in archive.stories:
                history.append({"story_id": item.id, "date": getattr(item,"date",None).isoformat()
                    if getattr(item,"date",None) else None, "has_media": bool(getattr(item,"media",None))})
            markers = []
            for ns, op in [
                ("reviewed_customer_telegram_story_publish", "femdom-story-2026-10-08-v1"),
                ("reviewed_customer_telegram_story_replacement", "femdom-story-approved-creative-replacement-2026-10-08-v1"),
            ]:
                value = store.get(ns, PROJECT_ID+":"+op)
                if value:
                    markers.append({"operation_id":op, **{k:value[k] for k in
                        ("status","story_id","new_story_id","published_at","asset_sha256") if k in value}})
            return {"status":"READ_ONLY", "project_id":PROJECT_ID,
                "checked_at":datetime.now(UTC).isoformat(), "release":RELEASE,
                "display_name":profile.display_name, "has_username":bool(profile.username),
                "has_avatar":bool(profile.avatar), "profile_fingerprint":fingerprint,
                "active_story_ids":[s.id for s in active.stories.stories],
                "archive_count":archive.count, "latest_archived_stories":history,
                "historical_receipts":markers,
                "avatar_sha256":hashlib.sha256(avatar).hexdigest() if avatar else None,
                "avatar_base64":base64.b64encode(avatar).decode() if avatar else None}
        if payload["mode"] != "publish" or payload.get("confirm") != CONFIRM:
            raise ValueError("EXACT_REVIEW_CONFIRMATION_REQUIRED")
        if profile.display_name != "Nika" or fingerprint != payload.get("expected_profile_fingerprint"):
            raise ValueError("PROFILE_CHANGED_SINCE_REVIEW")
        content = base64.b64decode(payload["image_base64"], validate=True)
        if hashlib.sha256(content).hexdigest() != ASSET_SHA or not content.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("APPROVED_IMAGE_MISMATCH")
        key = PROJECT_ID+":"+OPERATION
        existing = store.get(NAMESPACE, key)
        if existing:
            if existing.get("status") == "PUBLISHED":
                return {"status":"ALREADY_PUBLISHED", **existing}
            raise ValueError("PREVIOUS_ATTEMPT_REQUIRES_MANUAL_RECONCILIATION")
        reservation = {"operation_id":OPERATION,"project_id":PROJECT_ID,
            "status":"PUBLISHING","asset_sha256":ASSET_SHA,
            "started_at":datetime.now(UTC).isoformat(),"period_seconds":86400,"caption":""}
        if not store.put_if_absent(NAMESPACE, key, reservation):
            raise ValueError("CONCURRENT_PUBLICATION_BLOCKED")
    finally:
        await client.disconnect()
    try:
        result = await service.publish_story_internal(UUID(PROJECT_ID), content=content,
            filename="nika-story-20261126-v2.png", caption="", period_seconds=86400, noforwards=False)
    except Exception:
        # A network error may occur after Telegram accepted the story. Never blindly retry.
        store.put(NAMESPACE, key, {**reservation,"status":"OUTCOME_UNKNOWN",
            "checked_at":datetime.now(UTC).isoformat()})
        raise
    receipt = {**reservation,"status":"PUBLISHED","story_id":result.story_id,
        "published_at":result.published_at.isoformat()}
    store.put(NAMESPACE, key, receipt)
    return receipt

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["snapshot","publish"], default="snapshot")
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--confirm", default="")
    parser.add_argument("--expected-profile-fingerprint", default="")
    args=parser.parse_args()
    if args.project_id != PROJECT_ID:
        raise ValueError("EXACT_PROJECT_REQUIRED")
    payload={"mode":args.mode,"project_id":PROJECT_ID}
    if args.mode == "publish":
        if args.confirm != CONFIRM or len(args.expected_profile_fingerprint) != 64:
            raise ValueError("EXACT_REVIEW_CONFIRMATION_REQUIRED")
        content=(ROOT/"ops/femdom/story_2026-11-26_v2.png").read_bytes()
        if hashlib.sha256(content).hexdigest() != ASSET_SHA:
            raise ValueError("APPROVED_IMAGE_MISMATCH")
        payload.update(confirm=args.confirm,
            expected_profile_fingerprint=args.expected_profile_fingerprint,
            image_base64=base64.b64encode(content).decode())
    source=Path(__file__).read_text()
    # Session credentials never leave the deployed service. Only scoped readback is returned.
    command="cd "+shlex.quote(os.environ["DEPLOY_PATH"])+" && "+shlex.join([
        "bash","tools/compose_shared_host.sh","exec","-T","api","python","-B","-c",
        source+"\n"])
    result=subprocess.run(["ssh","-o","BatchMode=yes","-o","ConnectTimeout=12",
        os.environ["DEPLOY_HOST"],command],input=json.dumps(payload),capture_output=True,
        text=True,timeout=90,check=False)
    if result.returncode:
        raise RuntimeError("SCOPED_STORY_OPERATION_FAILED")
    report=json.loads(result.stdout)
    if report.get("project_id") != PROJECT_ID:
        raise ValueError("INVALID_SCOPED_RESPONSE")
    Path("femdom-story-readback.json").write_text(json.dumps(report,ensure_ascii=False,indent=2))
    print("FEMDOM_STORY_READBACK="+json.dumps(report,ensure_ascii=False))

if __name__ == "__main__":
    try:
        if len(sys.argv)==1:
            print(json.dumps(asyncio.run(remote()),ensure_ascii=False))
        else:
            main()
    except Exception as exc:
        print(json.dumps({"status":"FAILED","error_type":type(exc).__name__}))
        raise SystemExit(1)
