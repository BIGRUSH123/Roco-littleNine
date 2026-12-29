import json
import random
import re
import sys
import threading
import uuid
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware

# Ensure we can import from backend
BASE = Path(__file__).resolve().parent.parent.parent
WIKI_ROOT = BASE / 'wiki'
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from backend.api import schemas
from backend.common.constants import LOCKED_BLOODLINES, SPECIAL_BLOODLINES
from backend.common.models import SpeciesStats
from backend.sim.action import Action
from backend.sim.battle import Battle
from backend.sim.battleskill import BattleSkill
from backend.sim.factory import SimFactory
from backend.sim.globals import kingdom_is_night
from backend.sim.player import Player, PlayStyle
from backend.sim.resolver import _TYPE_CHART
from backend.sim.skill import Skill
from backend.sim.skill_ir import iter_ops
from backend.sim.sprite import Sprite
from backend.vm.compiler.skill_compiler import SkillCompiler

# Agent registry: whitelist of registered AI agents.
# NEVER accept raw file paths — agents are loaded by registered name only.
AGENT_REGISTRY: dict[str, dict] = {
    "Random": {
        "name": "Random",
        "description": "随机选择合法操作。基准线对手，用于衡量其他 AI 的水平。",
        "source": "builtin",
        "module": "roco.ai.agent",
        "class": "RandomAgent",
    },
    "DamageAgent": {
        "name": "DamageAgent",
        "description": "始终选择第一个可用技能。简单攻击型 AI。",
        "source": "example",
        "module": None,
        "file": "examples/my_agent.py",
    },
    "RuleAgent": {
        "name": "RuleAgent",
        "description": "基于启发式评分的内置规则 AI。考虑伤害、属性克制、HP 阈值、道具使用。",
        "source": "builtin",
        "module": "backend.sim.agent",
        "class": "RuleAgent",
    },
    "NeuralNet": {
        "name": "NeuralNet",
        "description": "神经网络策略头直出 AI（AlphaZero 训练，无搜索，毫秒级出招）。",
        "source": "builtin",
        "module": "backend.ai.service.agent",
        "class": "PolicyAgent",
    },
    "NeuralMCTS": {
        "name": "NeuralMCTS",
        "description": "神经网络 + MCTS 搜索 AI（AlphaZero 训练，100 次仿真，秒级出招，最强）。",
        "source": "builtin",
        "module": "backend.ai.service.agent",
        "class": "NeuralMCTSAgent",
    },
    "HealBot": {
        "name": "HealBot",
        "description": "优先防御和回复。低 HP 时换宠，否则聚能。防御型 AI。",
        "source": "demo",
        "module": None,
        "file": "scripts/demo.py",
    },
    "AggroBot": {
        "name": "AggroBot",
        "description": "始终进攻。无视防御，优先选择技能攻击。攻击型 AI。",
        "source": "demo",
        "module": None,
        "file": "scripts/demo.py",
    },
}

app = FastAPI(title="Roco Battle API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class DummyAgent:
    """Agent that resolves a skill-by-name action after transmission.

    Skill index lookup is deferred to choose_action() so it always sees
    the current skill list (e.g. after position-swap effects).
    """

    def __init__(self, team: str, kind: str, skill_name: str = '', switch_index: int = 0):
        self.team = team
        self._kind = kind
        self._skill_name = skill_name
        self._switch_index = switch_index

    def choose_lead(self, battle):
        return 0

    def choose_action(self, battle):
        if self._kind == 'skill' and self._skill_name:
            sprite = battle.get_player(self.team).active
            for i, sk in enumerate(sprite.skills):
                if sk.name == self._skill_name:
                    return Action(kind='skill', skill_index=i)
            return Action(kind='gather')
        if self._kind == 'switch':
            return Action(kind='switch', switch_index=self._switch_index)
        return Action(kind=self._kind)

    def choose_replacement(self, battle):
        for i, s in enumerate(battle.get_player(self.team).team):
            if not s.is_fainted:
                return i
        return 0

    def on_game_end(self, winner):
        pass


@app.get("/api/agents")
def get_agents():
    """Return registered AI agents (whitelist-based, no file path routing)."""
    agents = []
    for _name, info in AGENT_REGISTRY.items():
        agents.append({
            "name": info["name"],
            "description": info["description"],
            "source": info["source"],
        })
    return {"agents": agents}


@app.get("/api/agents/{name}")
def get_agent(name: str):
    """Return details for a specific registered agent."""
    info = AGENT_REGISTRY.get(name)
    if info is None:
        msg = f"Agent {name!r} not registered. Available: {', '.join(AGENT_REGISTRY.keys())}."
        raise HTTPException(status_code=404, detail=msg)
    return {
        "name": info["name"],
        "description": info["description"],
        "source": info["source"],
    }


@app.get("/api/models")
def list_models():
    """列出 checkpoints/ 下所有可用模型文件, 供前端选择。"""
    from pathlib import Path
    ckpt_dir = Path("checkpoints")
    models: list[dict] = []
    if ckpt_dir.exists():
        for pt in sorted(ckpt_dir.rglob("*.pt"), key=lambda p: p.stat().st_mtime, reverse=True):
            rel = pt.as_posix()
            size_kb = pt.stat().st_size / 1024
            models.append({
                "path": rel,
                "size_kb": round(size_kb, 1),
                "name": rel,
            })
    return {"models": models}


SKILLS_DIR = BASE / "data" / "skills"
SPRITES_DIR = BASE / "data" / "sprites"

# In-memory session store
sessions: dict[str, dict] = {}
debug_sessions: dict[str, dict] = {}
advisor_sessions: dict[str, dict] = {}
_ADVISOR_SESSIONS_LOCK = threading.RLock()

def _build_skill_id_map() -> dict[int, str]:
    """Build a mapping from skill ID to skill name."""
    id_map: dict[int, str] = {}
    for skill_file in SKILLS_DIR.glob("*.json"):
        try:
            data = json.loads(skill_file.read_text(encoding="utf-8"))
            sid = data.get("id")
            name = data.get("name")
            if sid is not None and name:
                id_map[sid] = name
        except (json.JSONDecodeError, KeyError):
            continue
    return id_map

SKILL_ID_MAP = _build_skill_id_map()

def load_sprite_skills() -> list[schemas.SpriteEntry]:
    entries: list[schemas.SpriteEntry] = []
    seen: set[str] = set()

    if not SPRITES_DIR.is_dir():
        return entries

    for sprite_file in sorted(SPRITES_DIR.glob("*.json")):
        try:
            data = json.loads(sprite_file.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue

        name = data.get("name")
        if not name:
            continue

        # 每个（名字, 外观）是独立条目；兼容旧数据（外观写在 form 里）
        appearance = str(data.get("appearance", "") or "").strip()
        form = str(data.get("form", "") or "").strip()
        if not appearance and form and "首领" not in form:
            appearance, form = form, ""
        display = f"{name}（{appearance}）" if appearance else name
        if display in seen:
            continue
        seen.add(display)

        number = data.get("number", 0)
        number = int(number) if number else 0

        # Resolve attributes (element list)
        attrs = data.get("attributes", [])
        element = ", ".join(attrs) if attrs else ""

        # Resolve skill IDs → names (base + stone skills; bloodline excluded)
        all_ids = set(data.get("skills", []))
        for sid in data.get("stone_skills", []):
            all_ids.add(sid)
        skills = []
        for sid in sorted(all_ids):
            skill_name = SKILL_ID_MAP.get(sid)
            if skill_name:
                skills.append(skill_name)

        entries.append(schemas.SpriteEntry(
            name=display,
            element=element,
            number=number,
            skills=skills,
        ))

    # Sort by number
    entries.sort(key=lambda e: e.number)
    return entries

SPRITE_ENTRIES = load_sprite_skills()
FACTORY = SimFactory()

# Cache for skill metadata
_skill_cache: dict[str, dict] = {}
_wiki_desc: dict[str, str] = {}

def _load_wiki_descriptions() -> dict[str, str]:
    """Scan wiki/技能图鉴 for hand-written skill descriptions."""
    global _wiki_desc
    if _wiki_desc:
        return _wiki_desc
    wiki_skill_dir = WIKI_ROOT / '技能图鉴'
    if not wiki_skill_dir.is_dir():
        return {}
    for md in wiki_skill_dir.rglob('*.md'):
        if md.name.startswith('_'):
            continue
        try:
            text = md.read_text(encoding='utf-8', errors='ignore')
            m = re.search(r'^description:\s*"(.+?)"', text, re.MULTILINE)
            if m:
                _wiki_desc[md.stem] = m.group(1)
        except Exception:
            continue
    return _wiki_desc


def load_skill_metadata() -> dict[str, dict]:
    """Load all skill JSON metadata, keyed by skill name. Uses wiki description if available."""
    global _skill_cache
    if _skill_cache:
        return _skill_cache
    wiki_desc = _load_wiki_descriptions()
    for path in SKILLS_DIR.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            data["description"] = (wiki_desc.get(data["name"])
                                   or data.get("description")
                                   or "无特殊效果")
            _skill_cache[data["name"]] = data
        except (json.JSONDecodeError, KeyError):
            continue
    return _skill_cache

# --- Helper Functions ---

def _effect_category(e) -> str:
    from backend.vm.effect import AbnormalEffect, StatBuffEffect, StateEffect
    if isinstance(e, StatBuffEffect):
        return 'stat'
    if isinstance(e, AbnormalEffect):
        return 'abnormal'
    if isinstance(e, StateEffect):
        return e.state_type or 'state'
    return getattr(e, 'category', getattr(e, 'state_type', ''))


def _is_trait_metadata_effect(e) -> bool:
    """Return True for effects that are trait metadata, not visible buffs."""
    from backend.vm.effect import ModifierEffect, ObserverEffect
    if isinstance(e, ObserverEffect):
        return True
    return bool(isinstance(e, ModifierEffect))


def _is_display_stat_effect(e) -> bool:
    """Return True for StatBuffEffect that is display-only (steps==0, has display_mult or display_value)."""
    from backend.vm.effect import StatBuffEffect
    if isinstance(e, StatBuffEffect) and e.steps == 0:
        if e.display_mult is not None or e.display_value is not None:
            return True
    return False


def _is_trait_stat_effect(e, ability: str) -> bool:
    """Return True for StatBuffEffect whose source is the sprite's trait/ability.

    These are already shown in the trait tooltip and should be hidden from the buff bar.
    """
    from backend.vm.effect import StatBuffEffect
    if not ability:
        return False
    return bool(isinstance(e, StatBuffEffect) and e.steps != 0 and getattr(e, 'source', '') == ability)


def _extract_display_effects(sprite) -> list[schemas.EffectSummary]:
    """Extract display-only StatBuffEffects for trait tooltip display."""
    from backend.vm.effect import StatBuffEffect
    result = []
    for e in getattr(sprite, 'active_effects', []):
        if isinstance(e, StatBuffEffect) and e.steps == 0:
            if e.display_mult is not None or e.display_value is not None:
                result.append(schemas.EffectSummary(
                    name=e.name,
                    category='stat',
                    stacks=1,
                    steps=0,
                    display_mult=e.display_mult,
                    display_value=e.display_value,
                    source=getattr(e, 'source', ''),
                ))
    return result

def _compute_trait_info(sprite) -> schemas.TraitInfo | None:
    """Load trait definition and return TraitInfo for API serialization."""
    species = getattr(sprite, 'species', None)
    if not species:
        return None
    trait_name = species.ability or ''
    trait_id = getattr(species, 'ability_id', 0) if species else 0
    if not trait_name and not trait_id:
        return None

    from backend.engine.trait_loader import _trait_cache
    if trait_id and trait_id in _trait_cache:
        data = _trait_cache[trait_id]
    else:
        data_dir = Path(__file__).parent.parent.parent / "data" / "traits"
        fpath = data_dir / f"{trait_name}.json"
        if fpath.exists():
            data = json.loads(fpath.read_text("utf-8"))
        else:
            return schemas.TraitInfo(name=trait_name, description="", display_effects=[])

    return schemas.TraitInfo(
        name=data.get("name", trait_name),
        description=data.get("description", ""),
        display_effects=_extract_display_effects(sprite),
    )

def serialize_battle_state(battle: Battle, session_id: str) -> schemas.BattleState:
    pa = battle.player_a
    pb = battle.player_b

    # 确保位置效果缓存已初始化（首次序列化时 TurnPipeline 可能尚未运行）
    if not hasattr(battle, '_position_power_bonus'):
        from backend.sim.pipeline import TurnPipeline
        battle._position_power_bonus = TurnPipeline._scan_position_effects(battle)

    def _serialize_sprite(s, team='A') -> schemas.SpriteState:
        charging = getattr(s, '_charging', False)
        charged_name = ''
        if charging:
            _, charged_skill = battle._charged_skill(s)
            if charged_skill is not None:
                charged_name = charged_skill.name
            else:
                ref = getattr(s, '_charged_skill_ref', None)
                charged_name = getattr(ref, 'name', '')

        mark_e_mod = battle.globals.mark_energy_mod(team)
        pos_bonus_map = getattr(battle, '_position_power_bonus', {})
        skills_data = []
        for i, sk in enumerate(s.skills):
            base_p = sk.base.power
            base_e = sk.base.energy_cost
            pos_bonus = pos_bonus_map.get((team, i), 0)
            perm_p = base_p + int(sk._modifiers.get("power", 0)) + s.power_mod * 10
            eff_p = perm_p + battle.globals.mark_power_bonus(team, sk.base) + pos_bonus
            # 轴承支撑被动：两侧技能能耗-1
            adj_ec = 0
            for offset in (-1, 1):
                ni = i + offset
                if 0 <= ni < len(s.skills) and s.skills[ni].name == '轴承支撑':
                    adj_ec = 1
                    break
            pending_ec = int(sum(m.value for m in s._pending_modifiers if getattr(m, 'stat', '') == 'energy_cost'))
            eff_e = max(0, base_e + s.energy_cost_mod + pending_ec + int(s._modifiers.get("energy_cost", 0)) + int(sk._modifiers.get("energy_cost", 0)) + getattr(sk, '_mech_energy_reduction', 0) - mark_e_mod - adj_ec)
            skills_data.append(schemas.SkillSummary(
                name=sk.name,
                skill_index=i,
                base_power=base_p,
                effective_power=eff_p,
                position_power_bonus=pos_bonus,
                base_energy_cost=base_e,
                effective_energy_cost=eff_e,
                cooldown=sk.cooldown,
                sealed=sk.sealed,
                transmission=getattr(sk, '_transmission', 0),
                usable_while_charging=getattr(sk.base, 'usable_while_charging', False),
            ))
        return schemas.SpriteState(
            name=s.name,
            image_key=s.species.display_name(),
            element=s.species.attributes,
            bloodline=s.bloodline,
            bloodline_skills=s.bloodline_skills,
            current_hp=s.current_hp,
            max_hp=s.max_hp,
            energy=s.energy,
            is_fainted=s.is_fainted,
            charging=charged_name if charging else '',
            charge_any_skill=s._modifiers.get("charge_any_skill", 0) > 0,
            blood_price=s._modifiers.get("blood_price", 0.0),
            trait=_compute_trait_info(s),
            energy_cost_mod=s.energy_cost_mod,
            effects=[schemas.EffectSummary(
                name=e.name,
                category=_effect_category(e),
                stacks=getattr(e, 'stacks', 0),
                steps=getattr(e, 'steps', 0),
                display_mult=getattr(e, 'display_mult', None),
                source=getattr(e, 'source', ''),
            ) for e in getattr(s, 'active_effects', [])
             if e.name != '首领化'
             and not _is_trait_metadata_effect(e)
             and not _is_display_stat_effect(e)
             and not _is_trait_stat_effect(e, getattr(s.species, 'ability', ''))],
            skills=skills_data,
        )

    def _serialize_player(p, team='A') -> schemas.PlayerState:
        item_info = None
        if p.item:
            try:  # 进化之力的首领形态候选（前端供玩家选择目标形态）
                variants = [s.display_name() for s in battle.item_variants(team)]
            except Exception:  # noqa: BLE001 — 序列化不应因道具判定失败而中断
                variants = []
            item_info = schemas.ItemState(
                name=p.item.name,
                max_uses=p.item.max_uses,
                uses=p.item.uses,
                cooldown_turns=p.item.cooldown_turns,
                last_use_turn=p.item.last_use_turn,
                is_exhausted=p.item.is_exhausted,
                variants=variants,
            )
        return schemas.PlayerState(
            name=p.name,
            active_index=p.active_index,
            lives=p.lives,
            item=item_info,
            team=[_serialize_sprite(s, team) for s in p.team],
        )

    marks_a_pos, marks_a_neg = battle.globals.get_marks("A")
    marks_b_pos, marks_b_neg = battle.globals.get_marks("B")

    # ── Pending escape (non-urgent) — player needs to choose bench ──
    pending_escape = None
    if battle.pending_escape:
        pe = battle.pending_escape
        pe_player = pa if pe["team"] == "A" else pb
        bench = []
        for i, s in enumerate(pe_player.team):
            if i != pe_player.active_index and not s.is_fainted:
                bench.append({
                    "index": i,
                    "name": s.name,
                    "element": getattr(s.species, 'attributes', '') if hasattr(s, 'species') else '',
                    "current_hp": s.current_hp,
                    "max_hp": s.max_hp,
                })
        pending_escape = schemas.PendingEscape(
            team=pe["team"],
            inherit=pe.get("inherit", False),
            user_name=pe.get("user_name", ""),
            bench_options=bench,
        )

    return schemas.BattleState(
        session_id=session_id,
        turn=battle.turn,
        is_finished=battle.is_finished,
        winner=battle.winner,
        weather=battle.globals.weather,
        weather_turns=battle.globals.weather_turns,
        player_a=_serialize_player(pa, 'A'),
        player_b=_serialize_player(pb, 'B'),
        marks_a=[schemas.MarkSummary(name=m.name, stacks=m.stacks, type='positive') for m in marks_a_pos]
                + [schemas.MarkSummary(name=m.name, stacks=m.stacks, type='negative') for m in marks_a_neg],
        marks_b=[schemas.MarkSummary(name=m.name, stacks=m.stacks, type='positive') for m in marks_b_pos]
                + [schemas.MarkSummary(name=m.name, stacks=m.stacks, type='negative') for m in marks_b_neg],
        mark_energy_mod_a=battle.globals.mark_energy_mod("A"),
        mark_energy_mod_b=battle.globals.mark_energy_mod("B"),
        pending_escape=pending_escape,
    )

def _build_turn_snapshot(battle, turn_log):
    """Build a lightweight turn snapshot for timeline replay."""
    from backend.api import schemas as s

    sa = battle.player_a.active
    sb = battle.player_b.active

    def _snap(sprite):
        return s.SnapshotSprite(
            name=sprite.name,
            current_hp=sprite.current_hp,
            max_hp=sprite.max_hp,
            energy=sprite.energy,
            is_fainted=sprite.is_fainted,
            effects=[s.EffectSummary(
                name=e.name,
                category=_effect_category(e),
                stacks=getattr(e, 'stacks', 0),
                steps=getattr(e, 'steps', 0),
                display_mult=getattr(e, 'display_mult', None),
                source=getattr(e, 'source', ''),
            ) for e in getattr(sprite, 'active_effects', [])
             if e.name != '首领化'
             and not _is_trait_metadata_effect(e)
             and not _is_display_stat_effect(e)
             and not _is_trait_stat_effect(e, getattr(sprite.species, 'ability', ''))],
            skills=[s.SkillSummary(
                name=sk.name,
                skill_index=i,
                base_power=sk.base.power,
                effective_power=sk.base.power + int(sk._modifiers.get("power", 0)) + sprite.power_mod * 10,
                position_power_bonus=0,
                base_energy_cost=sk.base.energy_cost,
                effective_energy_cost=sk.base.energy_cost + int(sk._modifiers.get("energy_cost", 0)) + getattr(sk, '_mech_energy_reduction', 0),
                cooldown=sk.cooldown,
                sealed=sk.sealed,
                transmission=getattr(sk, '_transmission', 0),
            ) for i, sk in enumerate(sprite.skills)],
        )

    return s.TurnSnapshot(
        turn=battle.turn,
        self_sprite=_snap(sa),
        opp_sprite=_snap(sb),
        log_entries=list(turn_log) if turn_log else [],
    )

def _load_ai_agent(name: str, player, model: str | None = None):
    """Load an AI agent from the registry by name. Falls back to RuleAgent."""
    info = AGENT_REGISTRY.get(name)
    if info is None:
        from backend.sim.agent import RuleAgent
        return RuleAgent("B", player)

    source = info.get("source", "")
    if source == "builtin":
        mod_name = info.get("module", "")
        cls_name = info.get("class", "")
        import importlib
        mod = importlib.import_module(mod_name)
        cls = getattr(mod, cls_name)
        if cls_name == "RuleAgent":
            return cls("B", player)
        # 神经网络 agent: 传 model 路径
        if mod_name == "backend.ai.service.agent":
            if model:
                mod.set_checkpoint(model)
            try:
                return cls()
            except (FileNotFoundError, RuntimeError) as err:
                import sys

                from backend.sim.agent import RuleAgent

                mod.set_checkpoint(mod.DEFAULT_CHECKPOINT)
                print(
                    f"[WARN] Neural agent {name} unavailable, falling back to RuleAgent: {err}",
                    file=sys.stderr,
                )
                return RuleAgent("B", player)
        try:
            from roco.bridge import adapt_agent
        except ImportError as err:
            raise ImportError("roco package not installed — AI agent support will be added in a future version") from err
        instance = cls() if isinstance(cls, type) else cls
        return adapt_agent(instance, "B")
    elif source in ("example", "demo"):
        file_path = info.get("file", "")
        try:
            from roco.bridge import adapt_agent
            from roco.tournament import load_agent
        except ImportError as err:
            raise ImportError("roco package not installed — AI agent support will be added in a future version") from err
        agent = load_agent(file_path)
        return adapt_agent(agent, "B")
    else:
        from backend.sim.agent import RuleAgent
        return RuleAgent("B", player)


# --- Endpoints ---

@app.get("/api/sprites")
def get_sprites():
    return {"sprites": SPRITE_ENTRIES}

@app.get("/api/sprites/{name}/evolution")
def check_evolution(name: str):
    """检查精灵是否可使用进化之力（同编号有首领形态）。"""
    db = FACTORY.sprite_db
    species = db.get(name, '')
    if species is None:
        raise HTTPException(status_code=404, detail=f"Sprite {name!r} not found in the Pokedex. Check the name spelling or consult /api/sprites for available sprites.")
    if species.is_leader_stage():
        # 首领形态不能再进化
        return {"sprite": name, "number": species.number, "can_evolve": False,
                "reason": "首领形态无法再次进化"}
    for p in db._by_number.get(species.number, []):
        s = db._read_one(p)
        if s and '首领' in (s.form or ''):
            return {
                "sprite": name,
                "number": species.number,
                "can_evolve": True,
                "leader_form": s.display_name(),
                "leader_species": {
                    "name": s.name,
                    "form": s.form,
                    "hp": s.hp,
                    "atk": s.atk,
                    "sp_atk": s.sp_atk,
                    "def": s.def_,
                    "sp_def": s.sp_def,
                    "speed": s.speed,
                },
            }
    return {"sprite": name, "number": species.number, "can_evolve": False}

@app.get("/api/sprites/{name}/bloodlines")
def get_bloodlines(name: str):
    """获取精灵可选血脉系别。"""
    db = FACTORY.sprite_db
    species = db.get(name, '')
    if species is None:
        raise HTTPException(status_code=404, detail=f"Sprite {name!r} not found in the Pokedex. Check the name spelling or consult /api/sprites for available sprites.")
    # 默认血脉=第一属性，可选=bloodline_skills的所有key + 特殊血脉
    bl_skills = species.bloodline_skills or {}
    return {
        "sprite": name,
        "default_bloodline": species.elements[0] if species.elements else '',
        "available_bloodlines": list(bl_skills.keys()) + SPECIAL_BLOODLINES,
        "bloodline_skills": bl_skills,
        "locked_bloodlines": list(LOCKED_BLOODLINES),
    }

@app.get("/api/items")
def get_items():
    """返回可用道具列表。"""
    return {
        "items": [
            {
                "name": "愿力",
                "description": "将本回合一技能替换为血脉属性的愿力冲击（2费80威力，物/魔取高项，应对状态威力+150%）",
                "max_uses": 2,
                "cooldown_turns": 4,
                "cooldown_description": "两次使用需间隔3回合",
                "requirement": "",
                "bloodline_requirement": "elemental",
            },
            {
                "name": "进化之力",
                "description": "使具有特殊血脉的精灵进化为对应的首领形态，获得更强大的力量！",
                "max_uses": 1,
                "cooldown_turns": 0,
                "cooldown_description": "全场仅可使用一次",
                "requirement": "需将精灵血脉设为\"首领\"",
                "bloodline_requirement": "首领",
            },
            {
                "name": "光合治愈",
                "description": "立即恢复15%最大生命值，随后回合结束时恢复15%最大生命值（持续3回合，换下场不保留）",
                "max_uses": 1,
                "cooldown_turns": 0,
                "cooldown_description": "全场仅可使用一次",
                "requirement": "任意血脉可用",
                "bloodline_requirement": "any",
            },
        ]
    }

@app.get("/api/skills")
def get_skills():
    return {"skills": load_skill_metadata()}

@app.get("/api/type-chart")
def get_type_chart():
    return {"chart": _TYPE_CHART}

@app.post("/api/battle/init")
def init_battle(req: schemas.InitRequest):
    try:
        return _init_battle_impl(req)
    except Exception as err:
        import sys
        import traceback
        tb = traceback.format_exc()
        print(f"[ERROR] init_battle failed:\n{tb}", file=sys.stderr)
        raise HTTPException(status_code=500, detail=tb[:500]) from err


def _init_battle_impl(req: schemas.InitRequest):
    if not req.team:
        raise HTTPException(status_code=400, detail="Team cannot be empty — at least one sprite with skills is required to start a battle.")

    team_a_specs = [{
        "name": s.name, "skills": s.skills,
        "bloodline": s.bloodline, "form": s.form,
    } for s in req.team]

    if req.opponent_team:
        team_b_specs = [{
            "name": s.name, "skills": s.skills,
            "bloodline": s.bloodline, "form": s.form,
        } for s in req.opponent_team]
    else:
        # Generate random opponent team
        team_b_specs = []
        pool = list(SPRITE_ENTRIES)
        random.shuffle(pool)
        for entry in pool[:len(team_a_specs)]:
            chosen_skills = random.sample(entry.skills, min(6, len(entry.skills)))
            team_b_specs.append({"name": entry.name, "skills": chosen_skills, "bloodline": None, "form": ""})

    # 道具
    from backend.sim.player import Item
    item = None
    if req.item == '愿力':
        item = Item.wish()
    elif req.item == '进化之力':
        item = Item.leader()
    elif req.item == '光合治愈':
        item = Item.photosynthesis()

    player_a = FACTORY.build_player("玩家", team_a_specs, item=item)
    player_b = FACTORY.build_player("AI", team_b_specs, style=PlayStyle(aggression=0.7))

    # 设置首发
    li = req.lead_index
    if 0 <= li < len(player_a.team):
        player_a.active_index = li

    battle = FACTORY.build_battle(player_a, player_b, night=kingdom_is_night())

    # Load AI agent from registry (default: RuleAgent)
    agent_b = _load_ai_agent(req.ai_agent or "RuleAgent", player_b, model=req.model)
    player_b.active_index = agent_b.choose_lead(battle)

    session_id = str(uuid.uuid4())
    sessions[session_id] = {
        "battle": battle,
        "agent_b": agent_b,
        "ai_agent_name": req.ai_agent or "RuleAgent",
    }

    return serialize_battle_state(battle, session_id)

@app.post("/api/battle/action")
def battle_action(req: schemas.ActionRequest):
    if req.session_id not in sessions:
        raise HTTPException(status_code=404, detail="Battle session not found — it may have expired. Start a new battle via POST /api/battle/init.")

    from backend.sim.agent import RuleAgent

    session = sessions[req.session_id]
    battle: Battle = session["battle"]
    agent_b: RuleAgent = session["agent_b"]

    if battle.is_finished:
        return {"state": serialize_battle_state(battle, req.session_id), "log": []}

    # 道具：只应用效果不执行回合，前端重新选择动作
    if req.action_type == "item":
        item_result = battle._resolve_item('A', req.variant)
        # 延迟到下一回合日志中显示，避免出现在错误回合上下文
        session['pending_item_log'] = item_result or ''
        return {
            "state": serialize_battle_state(battle, req.session_id),
            "log": [],
        }

    # 验证请求参数，skill_index 由 DummyAgent 在传动后动态解析
    if req.action_type == "skill":
        if not req.skill_name:
            raise HTTPException(status_code=400, detail="Missing skill_name — required when action_type is 'skill'. Provide the name of a skill your active sprite knows.")
        found = any(skill.name == req.skill_name and not skill.sealed for skill in battle.player_a.active.skills)
        if not found:
            matched_sealed = any(skill.name == req.skill_name and skill.sealed for skill in battle.player_a.active.skills)
            if matched_sealed:
                raise HTTPException(status_code=400, detail=f"Skill {req.skill_name!r} is sealed and cannot be used.")
            raise HTTPException(status_code=400, detail=f"Skill {req.skill_name!r} not available — your active sprite does not know this skill.")
    elif req.action_type == "switch":
        if req.switch_index is None:
            raise HTTPException(status_code=400, detail="Missing switch_index — required when action_type is 'switch'. Provide the bench index of the sprite to switch to.")
    elif req.action_type not in ("gather",):
        raise HTTPException(status_code=400, detail=f"Unknown action_type {req.action_type!r}. Valid types: skill, switch, gather, item.")

    # 在 execute_turn 内部传动后才解析 skill_index（避免 position 过期）
    agent_a = DummyAgent("A", req.action_type,
                         skill_name=req.skill_name or '',
                         switch_index=req.switch_index or 0)
    
    # Execute turn
    try:
        battle.execute_turn(agent_a, agent_b)
    except Exception as err:
        import sys
        import traceback
        tb = traceback.format_exc()
        print(f"[ERROR] battle.execute_turn failed:\n{tb}", file=sys.stderr)
        raise HTTPException(status_code=500, detail=tb[:500]) from err
    
    # Get the latest turn record
    turn_log = []
    if battle.log:
        latest_record = battle.log[-1]
        turn_log = latest_record.to_frontend_events()
        # 将上一轮使用的道具日志插入本回合（在 >>>SPRITES: 标记之后）
        pending_item = session.pop('pending_item_log', None)
        if pending_item:
            # events[0]=回合标题, events[1]=>>>SPRITES:  — 道具标记插入在两者之后
            turn_log.insert(2, f'>>>ITEM:A:{pending_item}')
        
    turn_snap = _build_turn_snapshot(battle, turn_log)

    return {
        "state": serialize_battle_state(battle, req.session_id),
        "log": turn_log,
        "turn_snapshot": turn_snap,
    }

# ── Escape Resolution ──────────────────────────────────────────────

@app.post("/api/battle/resolve-escape")
def resolve_escape(req: schemas.ResolveEscapeRequest):
    """Resolve a pending non-urgent escape with the player's chosen bench index."""
    if req.session_id not in sessions:
        raise HTTPException(status_code=404, detail="Battle session not found.")

    session = sessions[req.session_id]
    battle: Battle = session["battle"]

    if not battle.pending_escape or battle.pending_escape.get("urgent"):
        raise HTTPException(status_code=400, detail="No pending escape to resolve.")

    events = battle.resolve_escape("A", req.switch_index)
    if not events:
        raise HTTPException(status_code=400, detail="Invalid switch_index — sprite is fainted or same as active.")

    return {
        "state": serialize_battle_state(battle, req.session_id),
        "log": events,
    }

# ── Batch Battle Endpoint ──────────────────────────────────────────

@app.post("/api/battle/batch")
def batch_battle(req: schemas.BatchRequest):
    """Run multiple battles against a selected AI agent and return aggregate stats."""
    if not req.team:
        raise HTTPException(status_code=400, detail="Team cannot be empty — at least one sprite with skills is required.")
    if req.rounds < 1 or req.rounds > 100:
        raise HTTPException(status_code=400, detail="Rounds must be between 1 and 100.")

    team_specs = [{
        "name": s.name, "skills": s.skills,
        "bloodline": s.bloodline, "form": s.form,
    } for s in req.team]

    ai_name = req.ai_agent or "RuleAgent"

    import time
    wins = 0
    losses = 0
    draws = 0
    total_turns = 0
    total_ms = 0.0

    for _ in range(req.rounds):
        t0 = time.perf_counter()
        try:
            pa = FACTORY.build_player("玩家", team_specs)
            pb = FACTORY.build_player("AI", team_specs, style=PlayStyle(aggression=0.7))
            battle = FACTORY.build_battle(pa, pb, night=kingdom_is_night())
            agent_b = _load_ai_agent(ai_name, pb)
            pb.active_index = agent_b.choose_lead(battle)

            from backend.sim.agent import RuleAgent as SimRuleAgent
            agent_a = SimRuleAgent("A", pa)
            pa.active_index = agent_a.choose_lead(battle)

            while not battle.is_finished:
                battle.execute_turn(agent_a, agent_b)

            total_turns += battle.turn
            if battle.winner == "玩家":
                wins += 1
            elif battle.winner == "AI":
                losses += 1
            else:
                draws += 1
        except Exception:
            losses += 1
        total_ms += (time.perf_counter() - t0) * 1000

    return schemas.BatchResult(
        rounds=req.rounds,
        wins=wins,
        losses=losses,
        draws=draws,
        win_rate=wins / req.rounds if req.rounds > 0 else 0.0,
        avg_turns=total_turns / req.rounds if req.rounds > 0 else 0.0,
        avg_duration_ms=total_ms / req.rounds if req.rounds > 0 else 0.0,
        ai_agent=ai_name,
    )


# ── Debug Mode Endpoints ───────────────────────────────────────────

def _make_debug_sprite(name: str, skills: list[BattleSkill], team: str) -> Sprite:
    """Create a tanky debug sprite with given skills."""
    species = SpeciesStats(
        name=name, number=999, hp=300, atk=60, sp_atk=60,
        def_=250, sp_def=250, speed=50, attributes='普通', ability='',
    )
    stats = {'hp': 999, 'atk': 60, 'sp_atk': 60, 'def': 250, 'sp_def': 250, 'speed': 50}
    s = Sprite(
        species=species, bloodline='普通', initial_stats=stats,
        current_hp=999, max_hp=999, energy=10,
    )
    s.skills = skills
    return s


def _parse_action_info(action_data: dict, player, label: str) -> dict:
    """Extract action info, validate skill exists. Returns {kind, skill_name, switch_index}.
    skill_index is NOT computed here — DummyAgent resolves it after transmission."""
    atype = action_data.get('type', 'gather')
    if atype == 'skill':
        skill_name = action_data.get('skill_name', '')
        found = any(skill.name == skill_name for skill in player.active.skills)
        if not found:
            raise HTTPException(status_code=400, detail=f"{label}: skill {skill_name!r} not available — the sprite does not know this skill.")
        return {'kind': 'skill', 'skill_name': skill_name, 'switch_index': 0}
    elif atype == 'switch':
        return {'kind': 'switch', 'skill_name': '', 'switch_index': action_data.get('switch_index', 0)}
    elif atype == 'gather':
        return {'kind': 'gather', 'skill_name': '', 'switch_index': 0}
    else:
        raise HTTPException(status_code=400, detail=f"{label}: unknown action_type {atype!r}. Valid types: skill, switch, gather.")


@app.post("/api/debug/init")
def debug_init():
    """Initialize a debug battle with two tanky sprites.
    Player A: all skills with special effects.
    Player B: 3 simple skills (attack, defense, status)."""

    # Load all skills, classify by whether they have special effects
    # Sort order: 物攻/魔攻 (0) < 防御 (1) < 状态 (2)
    # 「特殊效果」旧口径读的是已删除的 kind 层（`{"kind": "special"}` = 技能自带修正
    # power_mult/damage_mult/multi_hit/ignore_mods/burst…），该层 2026-09-22 删除后这里恒为空
    # —— A 侧一个技能都没有（静默失效）。现口径走编译后的 IR：除 `Damage` 之外还有别的 op
    # 就算"有特殊效果"（状态/增益/印记/连击都算），与 `sim/skill_ir.iter_ops` 同源。
    _TYPE_ORDER = {'物攻': 0, '魔攻': 0, '动态攻击': 0, '防御': 1, '状态': 2}
    all_skills: list[BattleSkill] = []
    special_skills: list[BattleSkill] = []
    compiler = SkillCompiler()
    for path in sorted(SKILLS_DIR.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            bs = BattleSkill(base=Skill.load(data))
            all_skills.append(bs)
            record = compiler.compile(data)
            has_special = any(
                type(op).__name__ != "Damage"
                for op, _branch in iter_ops(record.effects)
            )
            if has_special:
                special_skills.append(bs)
        except (json.JSONDecodeError, KeyError):
            continue

    special_skills.sort(key=lambda bs: _TYPE_ORDER.get(bs.base.skill_type, 9))

    # Player B: 3 debug skills
    b_skills = []
    for name in ('丢冰块', '不动如山', '假寐'):
        found = [bs for bs in all_skills if bs.name == name]
        if found:
            b_skills.append(found[0])

    # Create sprites
    sprite_a = _make_debug_sprite('测试员A', special_skills, 'A')
    sprite_b = _make_debug_sprite('测试员B', b_skills, 'B')

    player_a = Player(name='我方(调试)', team=[sprite_a], style=PlayStyle())
    player_b = Player(name='对方(调试)', team=[sprite_b], style=PlayStyle())

    battle = FACTORY.build_battle(player_a, player_b, night=kingdom_is_night())

    session_id = str(uuid.uuid4())
    debug_sessions[session_id] = {'battle': battle}

    result = serialize_battle_state(battle, session_id)
    result['debug_skills_a'] = [bs.name for bs in special_skills]
    result['debug_skills_b'] = [bs.name for bs in b_skills]
    return result


@app.post("/api/debug/action")
def debug_action(req: schemas.DebugActionRequest):
    if req.session_id not in debug_sessions:
        raise HTTPException(status_code=404, detail="Debug session not found — it may have expired. Start a new debug session via POST /api/debug/init.")

    session = debug_sessions[req.session_id]
    battle: Battle = session['battle']

    if battle.is_finished:
        return {'state': serialize_battle_state(battle, req.session_id), 'log': []}

    # 道具：先应用效果，然后用聚能替代执行回合
    item_log = []
    if req.action_a.get('type') == 'item':
        result = battle._resolve_item('A', req.action_a.get('variant'))
        if result:
            item_log.append(f'[A] {result}')
        req.action_a = dict(req.action_a, type='gather')
    if req.action_b.get('type') == 'item':
        result = battle._resolve_item('B', req.action_b.get('variant'))
        if result:
            item_log.append(f'[B] {result}')
        req.action_b = dict(req.action_b, type='gather')

    info_a = _parse_action_info(req.action_a, battle.player_a, 'Player A')
    info_b = _parse_action_info(req.action_b, battle.player_b, 'Player B')

    agent_a = DummyAgent('A', info_a['kind'], info_a['skill_name'], info_a['switch_index'])
    agent_b = DummyAgent('B', info_b['kind'], info_b['skill_name'], info_b['switch_index'])

    battle.execute_turn(agent_a, agent_b)

    turn_log = item_log[:]
    if battle.log:
        turn_log += battle.log[-1].to_frontend_events()

    turn_snap = _build_turn_snapshot(battle, turn_log)

    return {
        'state': serialize_battle_state(battle, req.session_id),
        'log': turn_log,
        'turn_snapshot': turn_snap,
    }


# ── Backtrack & Import/Export ─────────────────────────────────────

@app.post("/api/battle/snapshots")
def list_snapshots(req: schemas.RestoreRequest):
    """List available snapshot turns for a battle session."""
    if req.session_id not in sessions:
        raise HTTPException(status_code=404, detail="Battle session not found.")

    battle: Battle = sessions[req.session_id]["battle"]
    turns = sorted(battle.snapshots.keys())
    return schemas.SnapshotsResponse(
        session_id=req.session_id,
        turns=turns,
        current_turn=battle.turn,
    )


@app.post("/api/battle/restore")
def restore_snapshot(req: schemas.RestoreRequest):
    """Restore battle to a previous turn snapshot."""
    if req.session_id not in sessions:
        raise HTTPException(status_code=404, detail="Battle session not found.")

    battle: Battle = sessions[req.session_id]["battle"]

    if req.turn not in battle.snapshots:
        available = sorted(battle.snapshots.keys())
        raise HTTPException(
            status_code=400,
            detail=f"Snapshot for turn {req.turn} not found. Available: {available}",
        )

    battle.restore_snapshot(req.turn)
    turn_snap = _build_turn_snapshot(battle, [f"◀ 已回溯至第 {req.turn} 回合"])
    return {
        "state": serialize_battle_state(battle, req.session_id),
        "restored_turn": req.turn,
        "turn_snapshot": turn_snap,
        "available_turns": sorted(battle.snapshots.keys()),
    }


@app.post("/api/battle/export")
def export_battle(req: schemas.ExportRequest):
    """Export current battle state to JSON + text files."""
    if req.session_id not in sessions:
        raise HTTPException(status_code=404, detail="Battle session not found.")

    battle: Battle = sessions[req.session_id]["battle"]

    from roco.serializer import export_match
    json_path = export_match(battle, req.name)

    return {
        "name": req.name,
        "json_path": str(json_path),
        "txt_path": str(json_path.with_suffix(".txt")),
        "turn": battle.turn,
    }


@app.post("/api/battle/import")
def import_battle(req: schemas.ImportRequest):
    """Import a battle from a saved .roco-match.json file."""
    from roco.serializer import _EXPORT_DIR

    path = _EXPORT_DIR / f"{req.name}.roco-match.json"
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"Export not found: {req.name}")

    from roco.serializer import import_match
    battle = import_match(path, FACTORY)

    session_id = str(uuid.uuid4())
    from backend.sim.agent import RuleAgent
    agent_b = RuleAgent("B", battle.player_b)

    sessions[session_id] = {
        "battle": battle,
        "agent_b": agent_b,
        "ai_agent_name": "RuleAgent",
    }

    return serialize_battle_state(battle, session_id)


@app.get("/api/exports")
def list_exports():
    """List all exported battle/team files."""
    from roco.serializer import _EXPORT_DIR

    exports = []
    if _EXPORT_DIR.is_dir():
        for f in sorted(_EXPORT_DIR.iterdir()):
            if f.suffix in (".json", ".txt"):
                name = f.stem
                # Determine type from extension pattern
                if ".roco-match" in f.name:
                    etype = "match"
                elif ".roco-team" in f.name:
                    etype = "team"
                else:
                    etype = "unknown"
                exports.append({
                    "name": f.name,
                    "stem": name,
                    "type": etype,
                    "format": f.suffix.lstrip("."),
                    "size": f.stat().st_size,
                })

    return {"exports": exports}


# ═══════════════════════════════════════════════════════════════════
# 实战雾战副驾驶 API（SpireBattleNet fog_of_war=True + 影子对局）
# ═══════════════════════════════════════════════════════════════════

_ADVISOR_PRESETS_CACHE: list[dict] | None = None


def _load_advisor_presets() -> list[dict]:
    global _ADVISOR_PRESETS_CACHE
    if _ADVISOR_PRESETS_CACHE is not None:
        return _ADVISOR_PRESETS_CACHE

    presets: list[dict] = []
    meta_path = BASE / "backend" / "engine" / "ai" / "data" / "meta_teams.json"
    if meta_path.exists():
        try:
            raw = json.loads(meta_path.read_text(encoding="utf-8"))
            for item in raw.get("teams", []):
                sprites = item.get("sprites") or []
                if not sprites:
                    continue
                lead_idx = 0
                team_specs = []
                for idx, sp in enumerate(sprites):
                    if sp.get("lead"):
                        lead_idx = idx
                    team_specs.append({
                        "name": sp.get("name", ""),
                        "skills": list(sp.get("skills") or []),
                        "bloodline": sp.get("bloodline"),
                        "form": sp.get("form") or "",
                    })
                presets.append({
                    "name": item.get("name") or f"预设队 #{len(presets) + 1}",
                    "tags": list(item.get("tags") or []),
                    "archetype": item.get("archetype") or "",
                    "lead_index": lead_idx,
                    "team": team_specs,
                })
        except Exception:
            pass

    _ADVISOR_PRESETS_CACHE = presets
    return presets


@app.get("/api/advisor/presets")
def list_advisor_presets():
    """返回可用于覆盖层一键开局的预设阵容列表。"""
    return {"presets": _load_advisor_presets()}


@app.get("/api/advisor/latest")
def get_latest_advisor_session(since: str | None = None):
    """返回最近创建的活跃实战副驾驶会话快照与最新建议（战前选首发阶段附带首发推荐）。"""
    tracker_status = _AUTO_TRACKER.status() if _AUTO_TRACKER is not None else None
    auto_track_running = bool(tracker_status and tracker_status.get("running"))
    tracker_sid = tracker_status.get("session_id") if tracker_status else None
    lead_rec = tracker_status.get("lead_recommendation") if tracker_status else None
    lead_cands = (lead_rec or {}).get("candidates") or []
    tracker_sig = (
        f"{int(auto_track_running)}:{tracker_status.get('phase') if tracker_status else ''}:"
        f"{tracker_status.get('activity') if tracker_status else ''}:"
        f"{int(bool(tracker_status.get('activity_busy'))) if tracker_status else 0}:"
        f"{tracker_status.get('commits_count') if tracker_status else 0}:"
        f"{len(lead_cands)}:{(lead_rec or {}).get('mode') or ''}:"
        f"{tracker_status.get('last_error') if tracker_status else ''}"
    )
    tracker_info = (
        {
            "running": auto_track_running,
            "phase": tracker_status.get("phase"),
            "activity": tracker_status.get("activity") or "",
            "busy": bool(tracker_status.get("activity_busy")),
            "frame_count": int(tracker_status.get("frame_count") or 0),
        }
        if tracker_status is not None
        else None
    )

    if auto_track_running and not tracker_sid:
        state_ver = f"{tracker_sig}|none"
        if since and since == state_ver:
            return {"unchanged": True, "state_ver": state_ver}
        return {
            "session_id": None,
            "state": None,
            "advice": None,
            "lead_recommendation": lead_rec,
            "auto_track_running": True,
            "tracker": tracker_info,
            "state_ver": state_ver,
        }

    with _ADVISOR_SESSIONS_LOCK:
        if not advisor_sessions:
            state_ver = f"{tracker_sig}|empty"
            if since and since == state_ver:
                return {"unchanged": True, "state_ver": state_ver}
            return {
                "session_id": None,
                "state": None,
                "advice": None,
                "lead_recommendation": lead_rec,
                "auto_track_running": auto_track_running,
                "tracker": tracker_info,
                "state_ver": state_ver,
            }
        if auto_track_running and tracker_sid in advisor_sessions:
            session_id = tracker_sid
        else:
            session_id = next(reversed(advisor_sessions))
        entry = advisor_sessions[session_id]
        shadow = entry["shadow"]
        advisor = entry["advisor"]
        pa = shadow.battle.player_a
        pb = shadow.battle.player_b
        awaiting_skills = bool(getattr(shadow, "_awaiting_own_skills", False))
        state_ver = (
            f"{tracker_sig}|{session_id}:{shadow.battle.turn}:{len(shadow.turn_history)}:"
            f"{int(awaiting_skills)}:{pa.active_index}:{pa.active.current_hp}:{pa.active.energy}:"
            f"{pb.active_index}:{pb.active.current_hp}:{len(shadow.seen_opp_sprites)}"
        )
        if since and since == state_ver:
            return {"unchanged": True, "state_ver": state_ver}
        history = [] if awaiting_skills else list(shadow.turn_history)
        latest_advice = None if awaiting_skills else (history[-1].get("advice") if history else None)
        snapshot = shadow.snapshot()
    return {
        "session_id": session_id,
        "model_path": advisor.model_path,
        "state": snapshot,
        "advice": latest_advice,
        "history": history,
        "awaiting_skills": awaiting_skills,
        "auto_track_running": auto_track_running,
        "tracker": tracker_info,
        "state_ver": state_ver,
    }


@app.post("/api/advisor/session", response_model=schemas.AdvisorSessionResponse)
def create_advisor_session(req: schemas.AdvisorSessionCreateRequest):
    """创建一场面向真实游戏的雾战影子对局，并可选立即给出首回合 Top-K 建议。"""
    if not req.team:
        raise HTTPException(status_code=400, detail="我方队伍 team 不能为空。")

    from backend.ai.service.spire_advisor import LiveShadowBattle, SpireAdvisor

    team_specs = [
        {
            "name": s.name,
            "skills": s.skills,
            "bloodline": s.bloodline,
            "form": s.form,
        }
        for s in req.team
    ]
    try:
        advisor = SpireAdvisor(checkpoint=req.model_path, device=req.device, fog_of_war=True)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"加载 SpireBattleNet 失败: {exc}") from exc

    try:
        shadow = LiveShadowBattle(
            FACTORY,
            team_specs,
            lead_index=req.lead_index,
            own_item=req.item,
            opp_team_size=req.opp_team_size,
            opp_lead=req.opp_lead,
            opp_lead_form=req.opp_lead_form,
            opp_lead_bloodline=req.opp_lead_bloodline,
            opp_lead_skills=req.opp_lead_skills,
            night=kingdom_is_night(),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    session_id = str(uuid.uuid4())
    with _ADVISOR_SESSIONS_LOCK:
        advisor_sessions[session_id] = {
            "shadow": shadow,
            "advisor": advisor,
        }
        advice_dict = None
        if req.recommend:
            advice = shadow.advise(advisor, top_k=req.top_k)
            advice_dict = advice.to_dict(top_k=req.top_k)
        snapshot = shadow.snapshot()

    return {
        "session_id": session_id,
        "model_path": advisor.model_path,
        "state": snapshot,
        "advice": advice_dict,
        "warnings": [],
    }


@app.post("/api/advisor/sync", response_model=schemas.AdvisorSessionResponse)
def sync_advisor_session(req: schemas.AdvisorSyncRequest):
    """将实机 HUD/战报观测覆写到影子对局，并返回最新的 Top-K 推荐动作与胜率。"""
    with _ADVISOR_SESSIONS_LOCK:
        entry = advisor_sessions.get(req.session_id)
        if entry is None:
            raise HTTPException(
                status_code=404,
                detail="Advisor session not found — 请先通过 POST /api/advisor/session 创建实战会话。",
            )

        from backend.ai.service.spire_advisor import SpireAdvisor

        shadow = entry["shadow"]
        advisor = entry["advisor"]
        if req.model_path:
            try:
                advisor = SpireAdvisor(checkpoint=req.model_path, device=advisor.device, fog_of_war=True)
                entry["advisor"] = advisor
            except FileNotFoundError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"切换 SpireBattleNet 失败: {exc}") from exc

        own = req.own
        opp = req.opp
        bench_updates = (
            [u.model_dump() for u in own.bench_updates]
            if (own is not None and own.bench_updates is not None)
            else None
        )

        try:
            warnings = shadow.sync(
                turn=req.turn,
                advance_turn=req.advance_turn,
                own_active_index=own.active_index if own else None,
                own_active_name=own.active_name if own else None,
                own_evolved_to=own.evolved_to if own else None,
                own_hp=own.hp if own else None,
                own_max_hp=own.max_hp if own else None,
                own_hp_pct=own.hp_pct if own else None,
                own_energy=own.energy if own else None,
                own_lives=own.lives if own else None,
                own_skills=own.skills if own else None,
                own_abnormals=own.abnormals if own else None,
                own_bench_updates=bench_updates,
                opp_active_name=opp.active_name if opp else None,
                opp_active_form=opp.active_form if opp else "",
                opp_active_bloodline=opp.active_bloodline if opp else None,
                opp_hp=opp.hp if opp else None,
                opp_hp_pct=opp.hp_pct if opp else None,
                opp_energy=opp.energy if opp else None,
                opp_lives=opp.lives if opp else None,
                opp_revealed_skills=opp.revealed_skills if opp else None,
                opp_revealed_skills_by_sprite=opp.revealed_skills_by_sprite if opp else None,
                opp_fainted_names=opp.fainted_names if opp else None,
                opp_alive_count=opp.alive_count if opp else None,
                opp_abnormals=opp.abnormals if opp else None,
                weather=req.weather,
                weather_turns=req.weather_turns,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        advice_dict = None
        if req.recommend:
            advice = shadow.advise(advisor, top_k=req.top_k)
            advice_dict = advice.to_dict(top_k=req.top_k)
        snapshot = shadow.snapshot()

    return {
        "session_id": req.session_id,
        "model_path": advisor.model_path,
        "state": snapshot,
        "advice": advice_dict,
        "warnings": warnings,
    }


@app.post("/api/advisor/step", response_model=schemas.AdvisorSessionResponse)
def step_advisor_session(req: schemas.AdvisorStepRequest):
    """使用真实对战引擎模拟推演一回合，自动更新血量/能量/异常/天气并给出下一回合推荐。"""
    with _ADVISOR_SESSIONS_LOCK:
        entry = advisor_sessions.get(req.session_id)
        if entry is None:
            raise HTTPException(
                status_code=404,
                detail="Advisor session not found — 请先通过 POST /api/advisor/session 创建实战会话。",
            )

        from backend.ai.service.spire_advisor import SpireAdvisor

        shadow = entry["shadow"]
        advisor = entry["advisor"]
        if req.model_path:
            try:
                advisor = SpireAdvisor(checkpoint=req.model_path, device=advisor.device, fog_of_war=True)
                entry["advisor"] = advisor
            except FileNotFoundError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            except Exception as exc:
                raise HTTPException(status_code=400, detail=f"切换 SpireBattleNet 失败: {exc}") from exc

        pre_warnings: list[str] = []
        if req.own is not None or req.opp is not None or req.weather is not None or req.weather_turns is not None:
            own = req.own
            opp = req.opp
            try:
                pre_warnings = shadow.sync(
                    advance_turn=False,
                    own_active_index=own.active_index if own else None,
                    own_active_name=own.active_name if own else None,
                    own_evolved_to=own.evolved_to if own else None,
                    own_hp=own.hp if own else None,
                    own_max_hp=own.max_hp if own else None,
                    own_hp_pct=own.hp_pct if own else None,
                    own_energy=own.energy if own else None,
                    own_lives=own.lives if own else None,
                    own_skills=own.skills if own else None,
                    own_abnormals=own.abnormals if own else None,
                    own_bench_updates=(
                        [u.model_dump() for u in own.bench_updates]
                        if (own is not None and own.bench_updates is not None)
                        else None
                    ),
                    opp_active_name=opp.active_name if opp else None,
                    opp_active_form=opp.active_form if opp else "",
                    opp_active_bloodline=opp.active_bloodline if opp else None,
                    opp_hp=opp.hp if opp else None,
                    opp_hp_pct=opp.hp_pct if opp else None,
                    opp_energy=opp.energy if opp else None,
                    opp_lives=opp.lives if opp else None,
                    opp_revealed_skills=opp.revealed_skills if opp else None,
                    opp_revealed_skills_by_sprite=opp.revealed_skills_by_sprite if opp else None,
                    opp_fainted_names=opp.fainted_names if opp else None,
                    opp_alive_count=opp.alive_count if opp else None,
                    opp_abnormals=opp.abnormals if opp else None,
                    weather=req.weather,
                    weather_turns=req.weather_turns,
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            sim_events, warnings = shadow.simulate_turn(
                own_action_index=req.own_action_index,
                own_kind=req.own_kind,
                own_skill_name=req.own_skill_name,
                own_switch_index=req.own_switch_index,
                own_branch=req.own_branch,
                own_variant=req.own_variant,
                opp_active_name=req.opp_active_name,
                opp_kind=req.opp_kind,
                opp_skill_name=req.opp_skill_name,
                opp_switch_name=req.opp_switch_name,
                opp_branch=req.opp_branch,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        warnings = pre_warnings + warnings

        advice_dict = None
        if req.recommend:
            advice = shadow.advise(advisor, top_k=req.top_k)
            advice_dict = advice.to_dict(top_k=req.top_k)
        snapshot = shadow.snapshot()

    return {
        "session_id": req.session_id,
        "model_path": advisor.model_path,
        "state": snapshot,
        "advice": advice_dict,
        "warnings": warnings,
        "sim_events": sim_events,
    }


@app.post("/api/advisor/undo", response_model=schemas.AdvisorSessionResponse)
def undo_advisor_step(req: schemas.AdvisorUndoRequest):
    """撤销最近一次引擎推演，恢复推演前的对局状态与推荐。"""
    with _ADVISOR_SESSIONS_LOCK:
        entry = advisor_sessions.get(req.session_id)
        if entry is None:
            raise HTTPException(
                status_code=404,
                detail="Advisor session not found — 请先通过 POST /api/advisor/session 创建实战会话。",
            )

        shadow = entry["shadow"]
        advisor = entry["advisor"]
        if not shadow.undo_last_step():
            raise HTTPException(status_code=400, detail="没有可撤销的引擎推演记录。")

        advice_dict = None
        if req.recommend:
            advice = shadow.advise(advisor, top_k=req.top_k, record_history=False)
            advice_dict = advice.to_dict(top_k=req.top_k)
        snapshot = shadow.snapshot()

    return {
        "session_id": req.session_id,
        "model_path": advisor.model_path,
        "state": snapshot,
        "advice": advice_dict,
        "warnings": ["已撤销最近一次引擎推演"],
        "sim_events": [],
    }


@app.get("/api/advisor/session/{session_id}")
def get_advisor_session(session_id: str):
    """查看当前影子对局快照及已记录的回合建议历史。"""
    tracker_status = _AUTO_TRACKER.status() if _AUTO_TRACKER is not None else None
    auto_track_running = bool(tracker_status and tracker_status.get("running"))
    tracker_info = (
        {
            "running": auto_track_running,
            "phase": tracker_status.get("phase"),
            "activity": tracker_status.get("activity") or "",
            "busy": bool(tracker_status.get("activity_busy")),
            "frame_count": int(tracker_status.get("frame_count") or 0),
        }
        if tracker_status is not None
        else None
    )
    with _ADVISOR_SESSIONS_LOCK:
        entry = advisor_sessions.get(session_id)
        if entry is None:
            raise HTTPException(status_code=404, detail="Advisor session not found.")
        shadow = entry["shadow"]
        advisor = entry["advisor"]
        snapshot = shadow.snapshot()
        history = list(shadow.turn_history)
    return {
        "session_id": session_id,
        "model_path": advisor.model_path,
        "state": snapshot,
        "history": history,
        "auto_track_running": auto_track_running,
        "tracker": tracker_info,
    }


@app.delete("/api/advisor/session/{session_id}")
def delete_advisor_session(session_id: str):
    """结束并清理一场实战副驾驶会话。"""
    with _ADVISOR_SESSIONS_LOCK:
        if session_id not in advisor_sessions:
            raise HTTPException(status_code=404, detail="Advisor session not found.")
        advisor_sessions.pop(session_id, None)
    return {"deleted": session_id}


_AUTO_TRACKER = None


def _get_auto_tracker():
    global _AUTO_TRACKER
    if _AUTO_TRACKER is None:
        from backend.ai.service.auto_tracker import BattleAutoTracker

        _AUTO_TRACKER = BattleAutoTracker(
            factory=FACTORY,
            advisor_sessions=advisor_sessions,
            is_night_fn=kingdom_is_night,
            sessions_lock=_ADVISOR_SESSIONS_LOCK,
        )
    return _AUTO_TRACKER


@app.post("/api/advisor/auto-track/start")
def start_advisor_auto_track(req: schemas.AdvisorAutoTrackStartRequest):
    """启动后台 BattleFlowFSM 全自动追踪（供 Tauri 吸附悬浮窗零手动消费）。"""
    team_specs = None
    if req.team:
        team_specs = [
            {
                "name": s.name,
                "skills": s.skills,
                "bloodline": s.bloodline,
                "form": s.form,
            }
            for s in req.team
        ]
    tracker = _get_auto_tracker()
    return tracker.start(
        target_title=req.target_title,
        item=req.item,
        team=team_specs,
        model_path=req.model_path,
        device=req.device,
        top_k=req.top_k,
    )


@app.post("/api/advisor/auto-track/stop")
def stop_advisor_auto_track():
    """停止后台 BattleFlowFSM 全自动追踪。"""
    return _get_auto_tracker().stop()


@app.get("/api/advisor/auto-track/status")
def get_advisor_auto_track_status():
    """查询后台 BattleFlowFSM 全自动追踪状态。"""
    return _get_auto_tracker().status()


@app.post("/api/advisor/bloodline", response_model=schemas.AdvisorSessionResponse)
def override_advisor_bloodline(req: schemas.AdvisorBloodlineOverrideRequest):
    """局内快捷覆写我方精灵血脉/首领进化资格，并立即重算当前回合推荐。"""
    from backend.ai.service.user_team_store import NON_LEADER_MARKER, get_user_advisor_store

    with _ADVISOR_SESSIONS_LOCK:
        entry = advisor_sessions.get(req.session_id)
        if entry is None:
            raise HTTPException(
                status_code=404,
                detail="Advisor session not found — 请先创建对局或开启自动追踪。",
            )

        shadow = entry["shadow"]
        advisor = entry["advisor"]
        warnings = shadow.set_own_bloodline(
            sprite_index=req.sprite_index,
            bloodline=req.bloodline,
            allow_leader=req.allow_leader,
        )

        # 可选持久化到本地单宠血脉覆盖表
        if req.remember:
            team = shadow.battle.player_a.team
            idx = shadow.battle.player_a.active_index if req.sprite_index is None else int(req.sprite_index)
            if 0 <= idx < len(team):
                sp_name = team[idx].name
                store = get_user_advisor_store()
                if req.allow_leader is False:
                    store.set_bloodline_override(sp_name, NON_LEADER_MARKER)
                elif req.allow_leader is True:
                    store.set_bloodline_override(sp_name, "首领")
                elif req.bloodline is not None:
                    store.set_bloodline_override(sp_name, req.bloodline)

        advice_dict = None
        if req.recommend:
            advice = shadow.advise(advisor, top_k=req.top_k, record_history=False)
            advice_dict = advice.to_dict(top_k=req.top_k)
            entry["last_advice"] = advice_dict
        snapshot = shadow.snapshot()

    return {
        "session_id": req.session_id,
        "model_path": advisor.model_path,
        "state": snapshot,
        "advice": advice_dict,
        "warnings": warnings,
    }


@app.get("/api/advisor/user-teams")
def list_advisor_user_teams():
    """读取本地持久化的用户队伍库与单宠血脉记忆。"""
    from backend.ai.service.user_team_store import get_user_advisor_store

    return get_user_advisor_store().get_all()


@app.post("/api/advisor/user-teams/import")
def import_advisor_user_team(req: schemas.AdvisorUserTeamImportRequest):
    """解析游戏导出的队伍文本码并保存到本地队伍库。"""
    from backend.ai.service.user_team_store import get_user_advisor_store

    store = get_user_advisor_store()
    try:
        saved = store.import_team_code(req.team_code, name=req.name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"team": saved, **store.get_all()}


@app.delete("/api/advisor/user-teams/{team_id}")
def delete_advisor_user_team(team_id: str):
    """删除本地队伍库中的指定队伍。"""
    from backend.ai.service.user_team_store import get_user_advisor_store

    store = get_user_advisor_store()
    deleted = store.delete_team(team_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"未找到本地队伍: {team_id}")
    return {"deleted": True, **store.get_all()}


@app.delete("/api/advisor/user-bloodlines/{sprite_name}")
def delete_advisor_user_bloodline_override(sprite_name: str):
    """清除单只精灵的本地血脉记忆覆盖。"""
    from backend.ai.service.user_team_store import get_user_advisor_store

    store = get_user_advisor_store()
    overrides = store.set_bloodline_override(sprite_name, None)
    return {"bloodline_overrides": overrides}


from backend.api.vision_router import router as vision_router  # noqa: E402

app.include_router(vision_router)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("backend.api.main:app", host="0.0.0.0", port=8000, reload=True)
