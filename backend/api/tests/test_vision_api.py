"""精灵头像与技能图标识别模块及 FastAPI 路由单元测试。"""

from __future__ import annotations

import asyncio
import base64
import io
from pathlib import Path

import cv2
import numpy as np
import pytest
from fastapi import HTTPException, UploadFile
from PIL import Image

from backend.api.main import app
from backend.api.vision_router import (
    VisionIdentifyBase64Request,
    identify_base64,
    identify_upload,
    vision_status,
)
from backend.vision.index_builder import DEFAULT_INDEX_PATH, DEFAULT_META_PATH
from backend.vision.preprocess import load_image_rgba

VISION_DIR = Path(__file__).resolve().parents[3] / "data" / "vision"

pytestmark = pytest.mark.skipif(
    not (DEFAULT_INDEX_PATH.exists() and DEFAULT_META_PATH.exists()),
    reason="视觉特征索引尚未构建，跳过 vision API 测试",
)


def _composite_png_bytes(img_path: Path, bg_rgb: tuple[int, int, int], *, circle_border: bool = False, size: int = 64) -> bytes:
    rgba = load_image_rgba(img_path)
    alpha = rgba[:, :, 3:4].astype(np.float32) / 255.0
    bg = np.full_like(rgba[:, :, :3], bg_rgb, dtype=np.float32)
    rgb = np.clip(rgba[:, :, :3].astype(np.float32) * alpha + bg * (1.0 - alpha), 0, 255).astype(np.uint8)
    if circle_border:
        cv2.circle(rgb, (64, 64), 60, (235, 195, 70), 6)
    resized = cv2.resize(rgb, (size, size), interpolation=cv2.INTER_AREA)
    buf = io.BytesIO()
    Image.fromarray(resized).save(buf, format="PNG")
    return buf.getvalue()


def test_vision_routes_registered_on_app() -> None:
    paths = set(app.openapi()["paths"].keys())
    assert "/api/vision/status" in paths
    assert "/api/vision/identify" in paths
    assert "/api/vision/identify/upload" in paths


def test_vision_status_ready() -> None:
    res = vision_status()
    assert res["ready"] is True
    assert res["avatar_count"] == 641
    assert res["skill_count"] == 604
    assert res["template_size"] == 48


def test_identify_avatar_base64_with_data_uri_and_local_id() -> None:
    # PetAvatar_3001.png 对应 喵喵（local_number=2, local_id=2_喵喵）
    img_bytes = _composite_png_bytes(
        VISION_DIR / "avatars" / "PetAvatar_3001.png",
        bg_rgb=(50, 95, 140),
        circle_border=True,
        size=64,
    )
    b64 = "data:image/png;base64," + base64.b64encode(img_bytes).decode("ascii")

    req = VisionIdentifyBase64Request(kind="avatar", image_base64=b64, top_k=3)
    res = identify_base64(req)

    assert res["kind"] == "avatar"
    assert len(res["candidates"]) == 3
    top1 = res["candidates"][0]
    assert top1["icon_file"] == "PetAvatar_3001.png"
    assert top1["score"] > 0.75
    assert res["confidence_gap"] > 0.05

    match = top1["matches"][0]
    assert match["local_name"] == "喵喵"
    assert match["local_number"] == 2
    assert match["local_id"] == "2_喵喵"
    assert "草" in match["elements"]


def test_identify_skill_base64_returns_local_skill_id() -> None:
    # Skill_111032.png 对应 投毒（local_id=7120310）
    img_bytes = _composite_png_bytes(
        VISION_DIR / "skill_icons" / "Skill_111032.png",
        bg_rgb=(20, 25, 35),
        size=56,
    )
    b64 = base64.b64encode(img_bytes).decode("ascii")

    req = VisionIdentifyBase64Request(kind="skill", image_base64=b64, top_k=3)
    res = identify_base64(req)

    assert res["kind"] == "skill"
    top1 = res["candidates"][0]
    assert top1["icon_file"] == "Skill_111032.png"
    assert top1["score"] > 0.85

    match = top1["matches"][0]
    assert match["local_name"] == "投毒"
    assert match["local_id"] == 7120310
    assert match["element"] == "毒"
    assert match["skill_type"] == "物攻"


def test_identify_skill_collision_disambiguated_by_allowed_skills() -> None:
    # Skill_709004.png 由 冰墙 和 冰锥 共用，传入白名单后应精确消歧为 冰墙
    img_bytes = _composite_png_bytes(
        VISION_DIR / "skill_icons" / "Skill_709004.png",
        bg_rgb=(20, 25, 35),
        size=56,
    )
    b64 = base64.b64encode(img_bytes).decode("ascii")

    req = VisionIdentifyBase64Request(
        kind="skill",
        image_base64=b64,
        top_k=3,
        allowed_skills=["冰墙", "冰冻光线", "寒潮"],
    )
    res = identify_base64(req)
    assert res["filter_applied"] is True
    top1 = res["candidates"][0]
    assert top1["icon_file"] == "Skill_709004.png"
    assert [m["local_name"] for m in top1["matches"]] == ["冰墙"]
    assert isinstance(top1["matches"][0]["local_id"], int)


def test_identify_skill_with_sprite_name_learnset_filter() -> None:
    # 用 喵喵 的合法技能池过滤技能识别
    img_bytes = _composite_png_bytes(
        VISION_DIR / "skill_icons" / "Skill_102048.png",
        bg_rgb=(25, 30, 40),
        size=56,
    )
    b64 = base64.b64encode(img_bytes).decode("ascii")

    req = VisionIdentifyBase64Request(
        kind="skill",
        image_base64=b64,
        top_k=3,
        sprite_name="喵喵",
    )
    res = identify_base64(req)
    assert res["filter_applied"] is True
    assert len(res["candidates"]) >= 1
    assert res["candidates"][0]["matches"][0]["local_id"] is not None


def test_identify_upload_multipart_avatar_and_skill() -> None:
    av_bytes = _composite_png_bytes(
        VISION_DIR / "avatars" / "PetAvatar_3001.png",
        bg_rgb=(180, 180, 180),
        size=64,
    )
    up_av = UploadFile(filename="avatar.png", file=io.BytesIO(av_bytes))
    res_av = asyncio.run(
        identify_upload(
            file=up_av,
            kind="avatar",
            top_k=3,
            crop_mode="auto",
            sprite_name=None,
            allowed_skills=None,
            enable_shift=True,
        )
    )
    assert res_av["candidates"][0]["matches"][0]["local_name"] == "喵喵"

    sk_bytes = _composite_png_bytes(
        VISION_DIR / "skill_icons" / "Skill_111032.png",
        bg_rgb=(30, 30, 30),
        size=56,
    )
    up_sk = UploadFile(filename="skill.png", file=io.BytesIO(sk_bytes))
    res_sk = asyncio.run(
        identify_upload(
            file=up_sk,
            kind="skill",
            top_k=3,
            crop_mode="auto",
            sprite_name=None,
            allowed_skills=None,
            enable_shift=True,
        )
    )
    assert res_sk["candidates"][0]["matches"][0]["local_name"] == "投毒"
    assert res_sk["candidates"][0]["matches"][0]["local_id"] == 7120310


def test_identify_invalid_inputs_raise_400() -> None:
    with pytest.raises(HTTPException) as exc_b64:
        identify_base64(VisionIdentifyBase64Request(kind="avatar", image_base64="not-valid-base64!!!"))
    assert exc_b64.value.status_code == 400

    bad_bytes_b64 = base64.b64encode(b"this is definitely not an image file").decode("ascii")
    with pytest.raises(HTTPException) as exc_img:
        identify_base64(VisionIdentifyBase64Request(kind="skill", image_base64=bad_bytes_b64))
    assert exc_img.value.status_code == 400

    empty_upload = UploadFile(filename="empty.png", file=io.BytesIO(b""))
    with pytest.raises(HTTPException) as exc_up:
        asyncio.run(
            identify_upload(
                file=empty_upload,
                kind="avatar",
                top_k=3,
                crop_mode="auto",
                sprite_name=None,
                allowed_skills=None,
                enable_shift=True,
            )
        )
    assert exc_up.value.status_code == 400
