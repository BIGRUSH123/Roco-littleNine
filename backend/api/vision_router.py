"""精灵头像与技能图标视觉识别 FastAPI 路由。

提供两类输入方式：
- POST /api/vision/identify        ：JSON + Base64（支持 data:image/...;base64, 前缀，适合前端 Ctrl+V 粘贴）
- POST /api/vision/identify/upload ：multipart/form-data 文件上传（适合拖拽上传或脚本调用）
- GET  /api/vision/status          ：查询索引状态与已加载底库规模
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import time
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from pydantic import BaseModel, Field

from backend.vision.index_builder import DEFAULT_INDEX_PATH, DEFAULT_META_PATH
from backend.vision.matcher import MatchResult, VisionMatcher

ROOT = Path(__file__).resolve().parents[2]
SPRITES_DIR = ROOT / "data" / "sprites"
SKILLS_DIR = ROOT / "data" / "skills"

router = APIRouter(prefix="/api/vision", tags=["vision"])

_matcher_singleton: VisionMatcher | None = None
_local_registry: _LocalDataRegistry | None = None

_DATA_URI_PREFIX_RE = re.compile(r"^data:image/[a-zA-Z0-9.+-]+;base64,", re.IGNORECASE)
_PAREN_FORM_RE = re.compile(r"^(.+?)[（(](.+)[）)]$")


class VisionIdentifyBase64Request(BaseModel):
    kind: Literal["avatar", "skill"] = Field(..., description="识别类型：avatar（精灵头像）或 skill（技能图标）")
    image_base64: str = Field(..., min_length=8, description="图片 Base64 字符串（可选带 data:image/...;base64, 前缀）")
    top_k: int = Field(5, ge=1, le=20, description="返回 Top-K 候选数")
    crop_mode: Literal["auto", "full", "tight"] = Field("auto", description="头像裁剪视角（仅 avatar 生效）")
    sprite_name: str | None = Field(None, description="当前精灵名，用于自动加载该精灵合法技能池做过滤（仅 skill 生效）")
    allowed_skills: list[str] | None = Field(None, description="手动指定的技能名白名单（仅 skill 生效）")
    enable_shift: bool = Field(True, description="是否开启多尺度与小位移搜索")


class _LocalDataRegistry:
    """将 Wiki 精灵/技能条目映射到本项目 data/sprites 与 data/skills 的本地 ID 与技能池。"""

    def __init__(self, sprites_dir: Path = SPRITES_DIR, skills_dir: Path = SKILLS_DIR) -> None:
        self.sprites_by_display: dict[str, dict[str, Any]] = {}
        self.sprites_by_base: dict[str, list[dict[str, Any]]] = {}
        self.sprite_learnset_names: dict[str, set[str]] = {}
        self.skills_by_name: dict[str, dict[str, Any]] = {}
        self.skills_by_id: dict[int, dict[str, Any]] = {}

        self._load_skills(skills_dir)
        self._load_sprites(sprites_dir)

    def _load_skills(self, skills_dir: Path) -> None:
        if not skills_dir.is_dir():
            return
        for path in sorted(skills_dir.glob("*.json")):
            if path.name.startswith("_"):
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                name = raw.get("name")
                sid = raw.get("id")
                if not name or sid is None:
                    continue
                rec = {
                    "local_id": int(sid),
                    "local_name": str(name),
                    "element": raw.get("element", ""),
                    "skill_type": raw.get("skill_type", ""),
                    "energy_cost": raw.get("energy_cost"),
                    "power": raw.get("power"),
                }
                self.skills_by_name[rec["local_name"]] = rec
                self.skills_by_id[rec["local_id"]] = rec
            except (json.JSONDecodeError, ValueError, OSError):
                continue

    def _load_sprites(self, sprites_dir: Path) -> None:
        if not sprites_dir.is_dir():
            return
        for path in sorted(sprites_dir.glob("*.json")):
            if path.name.startswith("_"):
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                name = raw.get("name")
                if not name:
                    continue
                form = raw.get("form") or ""
                appearance = raw.get("appearance") or ""
                suffix = form or appearance
                display = f"{name}（{suffix}）" if suffix else name
                num_str = str(raw.get("number", "0"))
                number = int(num_str) if num_str.isdigit() else 0

                rec = {
                    "local_id": path.stem,
                    "local_number": number,
                    "local_name": display,
                    "base_name": name,
                    "form": suffix,
                    "elements": list(raw.get("attributes") or []),
                }
                self.sprites_by_display[display] = rec
                # 同时按文件名去编号后的名称索引，兼容括号形态差异
                stem_name = path.stem.split("_", 1)[1] if "_" in path.stem else path.stem
                self.sprites_by_display.setdefault(stem_name, rec)
                self.sprites_by_base.setdefault(name, []).append(rec)

                # 收集该精灵的全部可学技能名（自学 + 血脉 + 技能石）
                skill_ids: set[int] = set()
                for sid in raw.get("skills") or []:
                    if isinstance(sid, int):
                        skill_ids.add(sid)
                for sid in (raw.get("bloodline_skills") or {}).values():
                    if isinstance(sid, int):
                        skill_ids.add(sid)
                for sid in raw.get("stone_skills") or []:
                    if isinstance(sid, int):
                        skill_ids.add(sid)
                learnset_names = {
                    self.skills_by_id[sid]["local_name"]
                    for sid in skill_ids
                    if sid in self.skills_by_id
                }
                self.sprite_learnset_names[display] = learnset_names
                self.sprite_learnset_names.setdefault(stem_name, learnset_names)
                if name not in self.sprite_learnset_names:
                    self.sprite_learnset_names[name] = set(learnset_names)
                else:
                    self.sprite_learnset_names[name] |= learnset_names
            except (json.JSONDecodeError, ValueError, OSError):
                continue

    def resolve_sprite(self, wiki_entry: dict[str, Any]) -> dict[str, Any]:
        wiki_name = str(wiki_entry.get("name", "")).strip()
        wiki_form = str(wiki_entry.get("form", "")).strip()

        local = self.sprites_by_display.get(wiki_name)
        if local is None and wiki_form:
            local = self.sprites_by_display.get(f"{wiki_name}（{wiki_form}）")
        if local is None:
            m = _PAREN_FORM_RE.match(wiki_name)
            base = m.group(1).strip() if m else wiki_name
            candidates = self.sprites_by_base.get(base)
            if candidates:
                # 优先选无后缀的常规形态，否则取第一个
                local = next((c for c in candidates if not c["form"]), candidates[0])

        if local is not None:
            return {
                **local,
                "wiki_pet_id": wiki_entry.get("pet_id", ""),
                "wiki_name": wiki_name,
            }
        return {
            "local_id": None,
            "local_number": None,
            "local_name": wiki_name,
            "base_name": wiki_name,
            "form": wiki_form,
            "elements": [],
            "wiki_pet_id": wiki_entry.get("pet_id", ""),
            "wiki_name": wiki_name,
        }

    def resolve_skill(self, wiki_entry: dict[str, Any]) -> dict[str, Any]:
        wiki_name = str(wiki_entry.get("name", "")).strip()
        game_id = wiki_entry.get("game_id")

        local = self.skills_by_name.get(wiki_name)
        if local is None and isinstance(game_id, int):
            local = self.skills_by_id.get(game_id)

        if local is not None:
            return {
                **local,
                "wiki_skill_id": wiki_entry.get("skill_id", ""),
                "wiki_name": wiki_name,
            }
        return {
            "local_id": game_id if isinstance(game_id, int) else None,
            "local_name": wiki_name,
            "element": str(wiki_entry.get("element", "")).removesuffix("系"),
            "skill_type": wiki_entry.get("category", ""),
            "energy_cost": None,
            "power": None,
            "wiki_skill_id": wiki_entry.get("skill_id", ""),
            "wiki_name": wiki_name,
        }

    def get_learnset_for_sprite(self, sprite_name: str) -> set[str] | None:
        key = sprite_name.strip()
        if not key:
            return None
        if key in self.sprite_learnset_names:
            return set(self.sprite_learnset_names[key])
        m = _PAREN_FORM_RE.match(key)
        if m and m.group(1).strip() in self.sprite_learnset_names:
            return set(self.sprite_learnset_names[m.group(1).strip()])
        return None


def get_local_registry() -> _LocalDataRegistry:
    global _local_registry
    if _local_registry is None:
        _local_registry = _LocalDataRegistry()
    return _local_registry


def get_vision_matcher() -> VisionMatcher:
    global _matcher_singleton
    if _matcher_singleton is None:
        if not DEFAULT_INDEX_PATH.exists() or not DEFAULT_META_PATH.exists():
            raise HTTPException(
                status_code=503,
                detail="视觉特征索引尚未构建，请先运行 `python -m backend.vision.index_builder`。",
            )
        _matcher_singleton = VisionMatcher(DEFAULT_INDEX_PATH, DEFAULT_META_PATH)
    return _matcher_singleton


def decode_base64_image(raw_b64: str) -> bytes:
    cleaned = _DATA_URI_PREFIX_RE.sub("", raw_b64.strip())
    if not cleaned:
        raise HTTPException(status_code=400, detail="image_base64 不能为空。")
    try:
        data = base64.b64decode(cleaned, validate=True)
    except (binascii.Error, ValueError) as err:
        raise HTTPException(status_code=400, detail=f"无效的 Base64 图片数据: {err}") from err
    if len(data) < 16:
        raise HTTPException(status_code=400, detail="解码后的图片数据过短，不是有效图片。")
    return data


def _format_response(
    kind: Literal["avatar", "skill"],
    hits: list[MatchResult],
    elapsed_ms: float,
    filter_applied: bool,
) -> dict[str, Any]:
    registry = get_local_registry()
    candidates: list[dict[str, Any]] = []
    for rank, hit in enumerate(hits, start=1):
        if kind == "avatar":
            matches = [registry.resolve_sprite(e) for e in hit.entries]
        else:
            matches = [registry.resolve_skill(e) for e in hit.entries]
        candidates.append(
            {
                "rank": rank,
                "icon_file": hit.icon_file,
                "score": round(hit.score, 4),
                "ncc_score": round(hit.ncc_score, 4),
                "hsv_score": round(hit.hsv_score, 4),
                "view": hit.view,
                "matches": matches,
            }
        )

    confidence_gap = 0.0
    if len(hits) >= 2:
        confidence_gap = round(hits[0].score - hits[1].score, 4)
    elif len(hits) == 1:
        confidence_gap = round(hits[0].score, 4)

    return {
        "kind": kind,
        "elapsed_ms": round(elapsed_ms, 2),
        "is_grayscale_query": bool(hits[0].is_grayscale_query) if hits else False,
        "confidence_gap": confidence_gap,
        "filter_applied": filter_applied,
        "candidates": candidates,
    }


def _run_identify(
    image_bytes: bytes,
    *,
    kind: Literal["avatar", "skill"],
    top_k: int,
    crop_mode: Literal["auto", "full", "tight"],
    sprite_name: str | None,
    allowed_skills: list[str] | None,
    enable_shift: bool,
) -> dict[str, Any]:
    matcher = get_vision_matcher()
    t0 = time.perf_counter()

    filter_applied = False
    try:
        if kind == "avatar":
            hits = matcher.identify_avatar(
                image_bytes,
                top_k=top_k,
                crop_mode=crop_mode,
                enable_shift=enable_shift,
            )
        else:
            skill_pool: set[str] | None = None
            if allowed_skills:
                skill_pool = {s.strip() for s in allowed_skills if s and s.strip()}
            if sprite_name:
                learnset = get_local_registry().get_learnset_for_sprite(sprite_name)
                if learnset:
                    skill_pool = learnset if skill_pool is None else (skill_pool & learnset or learnset)
            filter_applied = bool(skill_pool)
            hits = matcher.identify_skill(
                image_bytes,
                top_k=top_k,
                allowed_skills=skill_pool,
                enable_shift=enable_shift,
            )
    except HTTPException:
        raise
    except Exception as err:
        raise HTTPException(status_code=400, detail=f"无法解析或识别输入图片: {err}") from err

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return _format_response(kind, hits, elapsed_ms, filter_applied)


@router.get("/status")
def vision_status() -> dict[str, Any]:
    """查询视觉识别索引状态。"""
    index_ready = DEFAULT_INDEX_PATH.exists() and DEFAULT_META_PATH.exists()
    if not index_ready:
        return {"ready": False, "avatar_count": 0, "skill_count": 0, "template_size": 0}
    matcher = get_vision_matcher()
    return {
        "ready": True,
        "avatar_count": len(matcher.avatars),
        "skill_count": len(matcher.skills),
        "template_size": matcher.size,
    }


@router.post("/identify")
def identify_base64(req: VisionIdentifyBase64Request) -> dict[str, Any]:
    """通过 Base64 JSON 识别精灵头像或技能图标。"""
    image_bytes = decode_base64_image(req.image_base64)
    return _run_identify(
        image_bytes,
        kind=req.kind,
        top_k=req.top_k,
        crop_mode=req.crop_mode,
        sprite_name=req.sprite_name,
        allowed_skills=req.allowed_skills,
        enable_shift=req.enable_shift,
    )


@router.post("/identify/upload")
async def identify_upload(
    file: Annotated[UploadFile, File(description="上传的精灵头像或技能图标截图")],
    kind: Annotated[Literal["avatar", "skill"], Form(description="识别类型：avatar 或 skill")],
    top_k: Annotated[int, Form(ge=1, le=20)] = 5,
    crop_mode: Annotated[Literal["auto", "full", "tight"], Form()] = "auto",
    sprite_name: Annotated[str | None, Form()] = None,
    allowed_skills: Annotated[str | None, Form(description="逗号分隔的技能名白名单")] = None,
    enable_shift: Annotated[bool, Form()] = True,
) -> dict[str, Any]:
    """通过 multipart/form-data 上传图片文件识别精灵头像或技能图标。"""
    image_bytes = await file.read()
    if len(image_bytes) < 16:
        raise HTTPException(status_code=400, detail="上传的图片文件为空或过小。")

    allowed_list = [s.strip() for s in allowed_skills.split(",") if s.strip()] if allowed_skills else None
    return _run_identify(
        image_bytes,
        kind=kind,
        top_k=top_k,
        crop_mode=crop_mode,
        sprite_name=sprite_name,
        allowed_skills=allowed_list,
        enable_shift=enable_shift,
    )
