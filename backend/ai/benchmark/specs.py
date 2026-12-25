"""backend/ai/benchmark/specs.py — PVP Benchmark V1 选手规格、异构对手池与自动模型加载。

核心设计原则：
  1. **胜负唯一标准**：内建 `max_damage`（纯按最高伤害键）作为一等公民基线选手，
     如果纯猛攻在面对防御/应对/轮转/自适应反制等异构对手时依然赢球，Benchmark 会
     如实给出高分，绝不因"风格不够多样"人为扣分。
  2. **统一自动加载**：同时原生支持 `SpireBattleNet`（无搜索直接策略）、
     `ModularBattleNet`（AZ 直接策略 / AZ MCTS 搜索）以及规则/风格/专精/自适应对手。
  3. **严守因果与隔离**：每局构造全新实例，无跨局状态泄漏；自适应对手仅观测已完成回合。
"""
from __future__ import annotations

import hashlib
import json
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from backend.ai.datasets.meta_teams import load_meta_teams, strategy_from_team
from backend.ai.heuristic import belief as belief_mod
from backend.ai.heuristic import ev as ev_mod
from backend.ai.heuristic.agent_v2 import RuleAgentV2, SpriteStrategy, TeamStrategy
from backend.ai.heuristic.agent_v3 import RuleAgentV3
from backend.ai.heuristic.experts import expert_for_team
from backend.ai.models.az.encoder import encode_battle_state
from backend.ai.search.mcts import (
    NetworkPolicyAgent,
    _replacement_mask,
    action_index_to_action,
    get_valid_actions,
)
from backend.ai.training.az.selfplay import MCTSAgent
from backend.ai.training.ppo.agents import SpirePolicyAgent
from backend.sim.action import Action
from backend.sim.agent import (
    _GATHER_ACTION,
    _skill_action,
    first_usable_skill_index,
    gather_is_noop,
)
from backend.sim.battleskill import SkillUse

# ── 元数据表缓存（用于 team_expert 根据队名挂载专精策略）──
_META_TEAM_BY_NAME: dict[str, dict] | None = None


def _meta_team_by_name() -> dict[str, dict]:
    global _META_TEAM_BY_NAME
    if _META_TEAM_BY_NAME is None:
        _META_TEAM_BY_NAME = {
            str(t.get("name", "")): t for t in load_meta_teams() if t.get("name")
        }
    return _META_TEAM_BY_NAME


# ═══════════════════════════════════════════════════════════════════
# 1. 内置特色对手实现（纯最高伤 / 在线因果反制 / AZ直出）
# ═══════════════════════════════════════════════════════════════════

class MaxDamageAgent:
    """纯最高伤害键基线：合法攻击技能里只选即时预估伤害最高者。

    无换人预判、无防御/状态博弈、无前瞻搜索：
      - 合法攻击技中按 `(预估伤害, -能耗)` 取最大；
      - 无可用攻击技时：满能量取第一个合法非攻击技，否则聚能；
      - 阵亡补位选对当前对手最高即时伤害的存活替补。
    放入默认对手池的目的：客观验证"只按最高伤害键"在真实异构生态里的真实水位。
    """

    def __init__(self, team: str, player):
        self.team = team
        self.player = player

    def _best_attack(self, battle, sprite, opp) -> tuple[int, int, int]:
        best_idx, best_dmg, best_cost = -1, -1, 10**9
        for i, skill in enumerate(getattr(sprite, "skills", None) or ()):
            if not getattr(skill, "is_attack", False):
                continue
            if not battle.action_legality(self.team, _skill_action(i)).ok:
                continue
            dmg, _ = battle._resolver.calc_damage(
                sprite,
                opp,
                SkillUse(battle_skill=skill, skill_index=i),
                battle.globals,
                attacker_team=self.team,
            )
            cost = int(getattr(skill, "energy_cost", 0) or 0)
            if dmg > best_dmg or (dmg == best_dmg and cost < best_cost):
                best_idx, best_dmg, best_cost = i, int(dmg), cost
        return best_idx, best_dmg, best_cost

    def choose_lead(self, battle) -> int:
        opp = battle.get_opponent(self.team).active
        best_idx, best_dmg = 0, -1
        for i, sprite in enumerate(self.player.team):
            if sprite.is_fainted:
                continue
            _, dmg, _ = self._best_attack(battle, sprite, opp)
            if dmg > best_dmg:
                best_idx, best_dmg = i, dmg
        return best_idx

    def choose_action(self, battle) -> Action:
        s = self.player.active
        if s is None or s.is_fainted:
            return _GATHER_ACTION
        opp = battle.get_opponent(self.team).active
        idx, _, _ = self._best_attack(battle, s, opp)
        if idx >= 0:
            return _skill_action(idx)
        if gather_is_noop(s):
            fallback = first_usable_skill_index(battle, self.team, s, attack_first=False)
            if fallback >= 0:
                return _skill_action(fallback)
        return _GATHER_ACTION

    def choose_replacement(self, battle) -> int:
        opp = battle.get_opponent(self.team).active
        alive = [i for i in self.player.alive_sprites if i != self.player.active_index]
        if not alive:
            return -1
        best_idx, best_dmg = alive[0], -1
        for i in alive:
            _, dmg, _ = self._best_attack(battle, self.player.team[i], opp)
            if dmg > best_dmg:
                best_idx, best_dmg = i, dmg
        return best_idx

    def on_game_end(self, winner: str) -> None:
        pass


class AdaptiveCounterAgent(RuleAgentV2):
    """在线因果读牌反制对手（V1 轻量级抗剥削测试器）。

    严格因果（绝不偷看对手当回合动作）：
      - 每回合结束后由评测包装器（或 `battle.log`）注入对手上一回合的真实行为类别；
      - 用 Dirichlet 平滑把局内观测频率与 `belief.belief()` 先验融合；
      - 若某行为在当前局面下不可行（先验概率为 0，如无可用防御技或无替补），后验强制为 0；
      - 注入 `ev.choose()` 收益矩阵做期望值反制（如对手高频猛攻则抬高防御应对与抗性切宠价值；
        对手高频举盾则抬高状态反制与强化窗口价值）。
    """

    def __init__(
        self,
        team: str,
        player,
        *,
        prior_strength: float = 3.0,
        defend_threshold: float = 0.25,
    ):
        strat = TeamStrategy(
            default=SpriteStrategy(
                ev_decide=True,
                plan_depth=0,
                defend_threshold=defend_threshold,
                status_counter=True,
                switch_hp=0.40,
            )
        )
        super().__init__(team, player, strategy=strat)
        self.prior_strength = float(prior_strength)
        self._opp_counts: dict[str, int] = {sc: 0 for sc in ev_mod.SCENARIOS}
        self._total_obs: int = 0
        self._last_observed_turn: int = -1
        self.belief_provider = self._causal_belief

    def on_turn_observed(self, turn: int, opp_scenario: str) -> None:
        """记录对手在已结算回合 `turn` 中实际采取的行为类别。"""
        if turn <= self._last_observed_turn:
            return
        self._last_observed_turn = int(turn)
        if opp_scenario in self._opp_counts:
            self._opp_counts[opp_scenario] += 1
            self._total_obs += 1

    def _sync_from_log_if_needed(self, battle) -> None:
        """脱离包装器单独运行时，退回到 `battle.log` 做因果观测。"""
        entries = getattr(battle, "log", None) or []
        if not entries:
            return
        rec = entries[-1]
        turn = int(getattr(rec, "turn", getattr(battle, "turn", 0)) or 0)
        if turn <= self._last_observed_turn:
            return
        their = getattr(rec, "action_b" if self.team == "A" else "action_a", None)
        if their is None:
            return
        kind = getattr(their, "kind", "")
        if kind == "switch":
            sc = "switch"
        elif kind == "gather":
            sc = "gather"
        elif kind == "skill":
            sk_name = getattr(their, "skill_name", "")
            sc = "attack"
            getter = getattr(battle, "_get_skill_record", None)
            if callable(getter) and sk_name:
                try:
                    stype = getter(sk_name).skill_type or ""
                    if stype == "防御":
                        sc = "defense"
                    elif stype == "状态":
                        sc = "status"
                except Exception:  # noqa: BLE001
                    pass
        else:
            return
        self.on_turn_observed(turn, sc)

    def _causal_belief(self, battle) -> dict[str, float]:
        self._sync_from_log_if_needed(battle)
        opp_player = battle.get_opponent(self.team)
        s = self.player.active
        opp = opp_player.active
        my_best_dmg = 0
        if s is not None and opp is not None:
            my_best_dmg, _, _ = self._best_hit(battle, s, opp)
        prior = belief_mod.belief(
            battle, self.team, opp_player, my_best_dmg, self.belief_params
        )
        if self._total_obs <= 0 or opp is None:
            return prior

        # 直接按真实技能可用性判断各分支结构可行性（不依赖 belief._usable_status 的历史空桩）
        opp_skills = getattr(opp, "skills", None) or ()
        opp_energy = int(getattr(opp, "energy", 0) or 0)
        feasible = {
            "attack": any(
                sk.is_attack and sk.cooldown <= 0 and not sk.sealed and sk.energy_cost <= opp_energy
                for sk in opp_skills
            ),
            "defense": any(
                sk.is_defense and sk.cooldown <= 0 and not sk.sealed and sk.energy_cost <= opp_energy
                for sk in opp_skills
            ),
            "status": any(
                (not sk.is_attack) and (not sk.is_defense)
                and sk.cooldown <= 0 and not sk.sealed and sk.energy_cost <= opp_energy
                for sk in opp_skills
            ),
            "switch": any(
                i != getattr(opp_player, "active_index", -1)
                for i in (getattr(opp_player, "alive_sprites", None) or ())
            ),
            "gather": True,
        }

        alpha = max(1e-6, self.prior_strength)
        raw: dict[str, float] = {}
        for sc in ev_mod.SCENARIOS:
            if not feasible.get(sc, False):
                raw[sc] = 0.0
            else:
                p0 = float(prior.get(sc, 0.0))
                raw[sc] = alpha * p0 + float(self._opp_counts.get(sc, 0))
        total = sum(raw.values())
        if total <= 0:
            return prior
        return {sc: raw[sc] / total for sc in ev_mod.SCENARIOS}


class AZDirectPolicyAgent:
    """ModularBattleNet（AZ 架构）的无搜索直接策略代理，与 SpirePolicyAgent 口径对齐。"""

    def __init__(
        self,
        team: str,
        player,
        evaluator,
        *,
        stochastic: bool = False,
        rng: np.random.Generator | None = None,
    ):
        self.team = team
        self.player = player
        self.evaluator = evaluator
        self.stochastic = bool(stochastic)
        self.rng = rng if rng is not None else np.random.default_rng()
        self.decisions = 0
        self.forced_skips = 0

    def _choose(self, battle, mask: np.ndarray) -> int:
        self.decisions += 1
        state = encode_battle_state(battle, perspective=self.team)
        if not all(np.isfinite(v).all() for v in state.values()):
            raise ValueError("Nonfinite AZ observation")
        value, probs = self.evaluator.evaluate(state, mask)
        probs = np.asarray(probs, dtype=np.float64) * (mask > 0)
        if not np.isfinite(probs).all() or not np.isfinite(value) or probs.sum() <= 0:
            raise ValueError("Invalid AZ policy/value output")
        probs /= probs.sum()
        if self.stochastic:
            return int(self.rng.choice(len(probs), p=probs))
        return int(probs.argmax())

    def choose_action(self, battle) -> Action:
        valid, mask = get_valid_actions(self.player, battle)
        if not valid:
            wait = _GATHER_ACTION
            check = battle.action_legality(self.team, wait)
            if check.status == "state_skip" or check.code == "charging_locked":
                self.forced_skips += 1
                return wait
            raise ValueError(
                f"No legal action: side={self.team} turn={battle.turn} code={check.code}"
            )
        action = action_index_to_action(self.player, self._choose(battle, mask))
        if action is None:
            raise ValueError("Legal action did not map to an engine action")
        return action

    def choose_lead(self, battle) -> int:
        return 0

    def choose_replacement(self, battle) -> int:
        alive, mask = _replacement_mask(self.player)
        if not alive:
            return -1
        action = action_index_to_action(self.player, self._choose(battle, mask))
        if action is None or action.kind != "switch" or action.switch_index not in alive:
            raise ValueError("Invalid replacement selected")
        return action.switch_index

    def on_game_end(self, winner: str) -> None:
        pass


# ═══════════════════════════════════════════════════════════════════
# 2. 选手规格定义与内置异构对手池
# ═══════════════════════════════════════════════════════════════════

@dataclass(frozen=True)
class AgentSpec:
    """可跨进程 pickle 的不可变选手规格。"""

    name: str
    kind: str
    ref: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    style_tag: str = "custom"
    budget_tier: str = "direct"

    def to_manifest_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "kind": self.kind,
            "style_tag": self.style_tag,
            "budget_tier": self.budget_tier,
        }
        if self.ref:
            out["ref"] = self.ref
            p = Path(self.ref)
            if p.exists() and p.is_file():
                out["ref_sha256"] = _cached_file_sha256(p)
        if self.params:
            out["params"] = dict(self.params)
        return out


# ── V1 内置固定对手目录 ──
BUILTIN_OPPONENTS: dict[str, AgentSpec] = {
    "max_damage": AgentSpec(
        name="max_damage",
        kind="max_damage",
        style_tag="pure_offense",
        budget_tier="0-sim",
    ),
    "rule_v2_greedy": AgentSpec(
        name="rule_v2_greedy",
        kind="rule_v2_greedy",
        style_tag="heuristic_fast",
        budget_tier="0-sim",
    ),
    "rule_v2_plan": AgentSpec(
        name="rule_v2_plan",
        kind="rule_v2_plan",
        style_tag="balanced_plan",
        budget_tier="1-ply",
    ),
    "rule_v3_tactic": AgentSpec(
        name="rule_v3_tactic",
        kind="rule_v3_tactic",
        style_tag="tactical_plan",
        budget_tier="1-ply",
    ),
    "style_turtle_counter": AgentSpec(
        name="style_turtle_counter",
        kind="style_turtle_counter",
        params={"defend_threshold": 0.30, "status_counter": True, "plan_depth": 1},
        style_tag="defense_counter",
        budget_tier="1-ply",
    ),
    "style_ev_switch": AgentSpec(
        name="style_ev_switch",
        kind="style_ev_switch",
        params={"defend_threshold": 0.25, "status_counter": True, "switch_hp": 0.45},
        style_tag="ev_rotation",
        budget_tier="0-sim",
    ),
    "style_adaptive_counter": AgentSpec(
        name="style_adaptive_counter",
        kind="style_adaptive_counter",
        params={"prior_strength": 3.0, "defend_threshold": 0.25},
        style_tag="adaptive_exploiter",
        budget_tier="0-sim",
    ),
    "team_expert": AgentSpec(
        name="team_expert",
        kind="team_expert",
        style_tag="archetype_specialist",
        budget_tier="1-ply",
    ),
}

OPPONENT_POOLS: dict[str, tuple[str, ...]] = {
    # 快速冒烟/低成本迭代池（全 0-sim，每秒数十局）
    "v1_fast": (
        "max_damage",
        "rule_v2_greedy",
        "style_ev_switch",
        "style_adaptive_counter",
    ),
    # V1 标准异构对手池（覆盖纯高伤、贪心、1-ply规划、战术、防御反制、在线自适应剥削、专精体系）
    "v1_default": (
        "max_damage",
        "rule_v2_greedy",
        "rule_v2_plan",
        "rule_v3_tactic",
        "style_turtle_counter",
        "style_adaptive_counter",
        "team_expert",
    ),
    # V1 全量规则/风格池
    "v1_full": (
        "max_damage",
        "rule_v2_greedy",
        "rule_v2_plan",
        "rule_v3_tactic",
        "style_turtle_counter",
        "style_ev_switch",
        "style_adaptive_counter",
        "team_expert",
    ),
}


def get_pool_specs(pool_name: str) -> list[AgentSpec]:
    if pool_name not in OPPONENT_POOLS:
        valid = ", ".join(sorted(OPPONENT_POOLS))
        raise ValueError(f"Unknown pool '{pool_name}'. Expected one of: {valid}")
    return [BUILTIN_OPPONENTS[key] for key in OPPONENT_POOLS[pool_name]]


def _resolve_pool_ref(ref: str, pool_dir: Path) -> Path | None:
    """解析锚点池中的检查点路径：优先按当前工作目录解析，再回退到配置文件同级目录。"""
    raw_p = Path(ref)
    if raw_p.exists():
        return raw_p.resolve()
    rel_p = (pool_dir / raw_p)
    if rel_p.exists():
        return rel_p.resolve()
    return None


def _parse_pool_entry(
    entry: str | dict[str, Any],
    pool_dir: Path,
    *,
    skip_missing_optional: bool = True,
) -> tuple[AgentSpec | None, str | None]:
    """解析锚点池单条配置，返回 (spec, skipped_label)。"""
    if isinstance(entry, str):
        text = entry.strip()
        if not text:
            raise ValueError("Empty opponent entry in pool file")
        try:
            return parse_agent_spec(text), None
        except ValueError:
            # 尝试按 pool_dir 相对路径解析 `alias=kind:relpath;opts` 或 `relpath`
            head, *opts = text.split(";")
            alias_part = ""
            if "=" in head and not Path(head).exists():
                cand_name, rest = head.split("=", 1)
                if cand_name.strip() and not any(ch in cand_name for ch in ("/", "\\", ":")):
                    alias_part = f"{cand_name.strip()}="
                    head = rest.strip()
            prefix = ""
            ref_str = head
            for pfx in ("spire:", "az_mcts:", "az:"):
                if head.startswith(pfx):
                    prefix = pfx
                    ref_str = head[len(pfx):].strip()
                    break
            resolved = _resolve_pool_ref(ref_str, pool_dir)
            if resolved is None:
                raise
            rebuilt = f"{alias_part}{prefix}{resolved}"
            if opts:
                rebuilt += ";" + ";".join(opts)
            return parse_agent_spec(rebuilt), None

    if not isinstance(entry, dict):
        raise ValueError(f"Pool opponent entry must be string or object, got {type(entry).__name__}")

    optional = bool(entry.get("optional", False))
    name = str(entry.get("name", "")).strip()
    kind = str(entry.get("kind", "")).strip()
    ref = str(entry.get("ref", "")).strip()
    params = dict(entry.get("params") or {})

    if kind in BUILTIN_OPPONENTS and not ref:
        base = BUILTIN_OPPONENTS[kind]
        merged = dict(base.params)
        merged.update(params)
        return (
            AgentSpec(
                name=name or base.name,
                kind=base.kind,
                ref=base.ref,
                params=merged,
                style_tag=str(entry.get("style_tag", base.style_tag)),
                budget_tier=str(entry.get("budget_tier", base.budget_tier)),
            ),
            None,
        )

    if not ref:
        raise ValueError(f"Pool entry '{name or kind or entry}' requires 'ref' or a built-in 'kind'")

    resolved = _resolve_pool_ref(ref, pool_dir)
    if resolved is None:
        if optional and skip_missing_optional:
            return None, name or ref
        raise FileNotFoundError(f"Anchor checkpoint not found for pool entry '{name or ref}': {ref}")

    eff_kind = kind or detect_checkpoint_kind(resolved)
    opts = dict(params)
    if eff_kind == "az_mcts":
        sims = int(opts.get("sims", 32))
        opts.setdefault("sims", sims)
        opts.setdefault("leaf_value_weight", 0.0)
        default_budget = f"mcts-{sims}"
        default_style = "neural_mcts"
    elif eff_kind == "spire":
        opts.setdefault("stochastic", False)
        opts.setdefault("mask_opp_bench", False)
        if bool(opts.get("fog_of_war", False)):
            opts["fog_of_war"] = True
        else:
            opts.pop("fog_of_war", None)
        default_budget = "0-sim-neural"
        default_style = "neural_spire"
    elif eff_kind == "az":
        opts.setdefault("stochastic", False)
        default_budget = "0-sim-neural"
        default_style = "neural_az"
    else:
        raise ValueError(f"Unsupported pool entry kind: '{eff_kind}'")

    default_name = f"{resolved.parent.name}/{resolved.stem}" if resolved.parent.name else resolved.stem
    return (
        AgentSpec(
            name=name or default_name,
            kind=eff_kind,
            ref=str(resolved),
            params=opts,
            style_tag=str(entry.get("style_tag", default_style)),
            budget_tier=str(entry.get("budget_tier", default_budget)),
        ),
        None,
    )


def load_pool_file(
    path: str | Path,
    *,
    skip_missing_optional: bool = True,
) -> tuple[list[AgentSpec], dict[str, Any]]:
    """从 JSON 配置文件加载可配置的神经/混合锚点对手池。"""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Pool config file not found: {p}")
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Pool file {p} must contain a JSON object")

    pool_dir = p.resolve().parent
    specs_by_name: dict[str, AgentSpec] = {}
    ordered_specs: list[AgentSpec] = []

    def _add(sp: AgentSpec) -> None:
        if sp.name in specs_by_name:
            if specs_by_name[sp.name] != sp:
                raise ValueError(f"Duplicate opponent name '{sp.name}' with conflicting specs in {p}")
            return
        specs_by_name[sp.name] = sp
        ordered_specs.append(sp)

    base_pool = data.get("base_pool")
    if base_pool and str(base_pool).lower() != "none":
        for sp in get_pool_specs(str(base_pool)):
            _add(sp)

    raw_opponents = data.get("opponents") or []
    if not isinstance(raw_opponents, list):
        raise ValueError(f"'opponents' in {p} must be a list")

    skipped_optional: list[str] = []
    for entry in raw_opponents:
        sp, skipped = _parse_pool_entry(
            entry, pool_dir, skip_missing_optional=skip_missing_optional
        )
        if skipped is not None:
            skipped_optional.append(skipped)
        elif sp is not None:
            _add(sp)

    meta = {
        "pool_name": str(data.get("pool_name", p.stem)),
        "description": str(data.get("description", "")),
        "source_path": str(p.resolve()),
        "base_pool": str(base_pool) if base_pool else "none",
        "loaded_count": len(ordered_specs),
        "skipped_optional": skipped_optional,
    }
    return ordered_specs, meta


def detect_checkpoint_kind(path: str | Path) -> str:
    """探测 .pt 检查点属于 SpireBattleNet 还是 ModularBattleNet（AZ）。"""
    import torch

    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Checkpoint not found: {p}")
    data = torch.load(str(p), map_location="cpu", weights_only=False)
    if isinstance(data, dict) and data.get("type") == "SpireBattleNet":
        return "spire"
    if isinstance(data, dict) and (
        "state_dict" in data
        or "model_state_dict" in data
        or any(k in data for k in ("trunk_dim", "num_actions", "arch"))
    ):
        return "az"
    raise ValueError(f"Unrecognized checkpoint format at {p}")


def _parse_kv_options(raw_opts: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for item in raw_opts:
        if "=" not in item:
            raise ValueError(f"Invalid option '{item}'; expected key=value")
        k, v = item.split("=", 1)
        k = k.strip()
        v = v.strip()
        low = v.lower()
        if low in ("true", "false"):
            out[k] = low == "true"
        else:
            try:
                out[k] = int(v)
            except ValueError:
                try:
                    out[k] = float(v)
                except ValueError:
                    out[k] = v
    return out


def parse_agent_spec(raw: str) -> AgentSpec:
    """解析 CLI 选手表达式。

    支持格式：
      - 内置名：`max_damage` / `rule_v2_plan` / `style_turtle_counter` / ...
      - 自动探测检查点路径：`checkpoints/spire_xxx/model_best.pt`
      - 自定义名称：`my_v2=checkpoints/spire_xxx/model_best.pt`
      - 显式类型与参数：
          `spire:path/to/ckpt.pt`
          `spire:path/to/ckpt.pt;stochastic=true`
          `az:path/to/ckpt.pt`
          `az_mcts:path/to/ckpt.pt;sims=64;leaf_value_weight=0.0`
          `my_mcts=az_mcts:path/to/ckpt.pt;sims=100`
    """
    text = raw.strip()
    if not text:
        raise ValueError("Empty agent spec")

    explicit_name: str | None = None
    # 拆出可选的 `label=...`（仅当 `=` 出现在第一个 `;` 之前且不是选项片段）
    head_part, *opt_parts = text.split(";")
    if "=" in head_part and not Path(head_part).exists():
        cand_name, rest = head_part.split("=", 1)
        if cand_name.strip() and not any(ch in cand_name for ch in ("/", "\\", ":")):
            explicit_name = cand_name.strip()
            head_part = rest.strip()

    options = _parse_kv_options(opt_parts) if opt_parts else {}

    if head_part in BUILTIN_OPPONENTS and not options:
        base = BUILTIN_OPPONENTS[head_part]
        return AgentSpec(
            name=explicit_name or base.name,
            kind=base.kind,
            ref=base.ref,
            params=dict(base.params),
            style_tag=base.style_tag,
            budget_tier=base.budget_tier,
        )

    if head_part in BUILTIN_OPPONENTS:
        base = BUILTIN_OPPONENTS[head_part]
        merged = dict(base.params)
        merged.update(options)
        return AgentSpec(
            name=explicit_name or base.name,
            kind=base.kind,
            ref=base.ref,
            params=merged,
            style_tag=base.style_tag,
            budget_tier=base.budget_tier,
        )

    explicit_kind: str | None = None
    ref = head_part
    for prefix in ("spire:", "az_mcts:", "az:"):
        if head_part.startswith(prefix):
            explicit_kind = prefix[:-1]
            ref = head_part[len(prefix) :].strip()
            break

    ref_path = Path(ref)
    if not ref_path.exists():
        raise ValueError(
            f"Agent spec '{raw}' is neither a builtin opponent "
            f"({', '.join(sorted(BUILTIN_OPPONENTS))}) nor an existing checkpoint path."
        )

    kind = explicit_kind or detect_checkpoint_kind(ref_path)
    resolved = str(ref_path.resolve())
    default_name = f"{ref_path.parent.name}/{ref_path.stem}" if ref_path.parent.name else ref_path.stem
    if kind == "az_mcts":
        sims = int(options.get("sims", 32))
        options.setdefault("sims", sims)
        options.setdefault("leaf_value_weight", 0.0)
        budget = f"mcts-{sims}"
        style = "neural_mcts"
    elif kind == "spire":
        options.setdefault("stochastic", False)
        options.setdefault("mask_opp_bench", False)
        if bool(options.get("fog_of_war", False)):
            options["fog_of_war"] = True
        else:
            options.pop("fog_of_war", None)
        budget = "0-sim-neural"
        style = "neural_spire"
    elif kind == "az":
        options.setdefault("stochastic", False)
        budget = "0-sim-neural"
        style = "neural_az"
    else:
        raise ValueError(f"Unsupported agent kind: {kind}")

    return AgentSpec(
        name=explicit_name or default_name,
        kind=kind,
        ref=resolved,
        params=options,
        style_tag=style,
        budget_tier=budget,
    )


# ═══════════════════════════════════════════════════════════════════
# 3. 模型缓存与 Agent 实例化工厂（每个进程独立缓存）
# ═══════════════════════════════════════════════════════════════════

_FILE_SHA256_CACHE: dict[tuple[str, int, int], str] = {}


def _cached_file_sha256(path: Path, chunk_size: int = 1024 * 1024) -> str:
    """流式分块计算文件 SHA256 并按 (path, mtime_ns, size) 缓存。"""
    st = path.stat()
    cache_key = (str(path.resolve()), int(st.st_mtime_ns), int(st.st_size))
    cached = _FILE_SHA256_CACHE.get(cache_key)
    if cached is not None:
        return cached
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    digest = h.hexdigest()
    if len(_FILE_SHA256_CACHE) >= 256:
        _FILE_SHA256_CACHE.clear()
    _FILE_SHA256_CACHE[cache_key] = digest
    return digest


class ModelCache:
    """单进程 LRU 模型推理器缓存（避免每局重复 torch.load 与缓存满时抖动全清）。"""

    def __init__(self, device: str = "cpu", max_entries: int = 8):
        self.device = device
        self.max_entries = max(1, int(max_entries))
        self._evaluators: OrderedDict[tuple[str, str], Any] = OrderedDict()

    def get_evaluator(self, kind: str, path: str):
        key = (kind, path)
        cached = self._evaluators.get(key)
        if cached is not None:
            self._evaluators.move_to_end(key)
            return cached

        from backend.ai.search.evaluator import TorchEvaluator

        if kind == "spire":
            from backend.ai.models.spire.spire_model import SpireBattleNet

            model = SpireBattleNet.load(path, device=self.device)
        elif kind in ("az", "az_mcts"):
            from backend.ai.models.az.model import ModularBattleNet

            model = ModularBattleNet.load(path, device=self.device)
            if getattr(model, "history", 0):
                raise ValueError(
                    f"Checkpoint {path} uses history={model.history}; "
                    "V1 benchmark currently supports history=0 checkpoints."
                )
        else:
            raise ValueError(f"Cannot load neural evaluator for kind={kind}")

        model.eval()
        evaluator = TorchEvaluator(model, self.device)
        while len(self._evaluators) >= self.max_entries:
            self._evaluators.popitem(last=False)
        self._evaluators[key] = evaluator
        return evaluator


class TelemetryEvaluatorProxy:
    """只读推理遥测代理：零额外前向开销地记录每次根节点评估的 value 预测与策略熵。

    仅在 `begin_decision(turn)` 打开捕获窗口后的**首次** `evaluate()` 记录一次，
    对 `MCTSAgent` 自动只采集根节点评估而忽略树内 rollout 模拟，不改写任何返回值。
    """

    def __init__(self, inner):
        self._inner = inner
        self._capture_next: bool = False
        self._cur_turn: int = 0
        self.records: list[tuple[int, float, float, float, float]] = []

    def begin_decision(self, turn: int) -> None:
        self._cur_turn = int(turn)
        self._capture_next = True

    def end_decision(self) -> None:
        self._capture_next = False

    def evaluate(self, state: dict[str, np.ndarray], mask: np.ndarray) -> tuple[float, np.ndarray]:
        value, probs = self._inner.evaluate(state, mask)
        if self._capture_next:
            self._capture_next = False
            v_clamped = max(-1.0, min(1.0, float(value)))
            p_win = 0.5 * (v_clamped + 1.0)
            probs_arr = np.asarray(probs, dtype=np.float64)
            mask_arr = np.asarray(mask) > 0
            legal = probs_arr[mask_arr] if probs_arr.shape == mask_arr.shape else probs_arr
            n_legal = int(legal.size)
            if n_legal > 0:
                s = float(legal.sum())
                p_norm = legal / s if s > 1e-12 else np.full(n_legal, 1.0 / n_legal, dtype=np.float64)
                pos = p_norm[p_norm > 1e-12]
                entropy = float(-np.sum(pos * np.log(pos))) if pos.size > 0 else 0.0
                norm_entropy = float(entropy / np.log(n_legal)) if n_legal > 1 else 0.0
                top1 = float(np.max(p_norm))
            else:
                entropy = 0.0
                norm_entropy = 0.0
                top1 = 1.0
            self.records.append((self._cur_turn, p_win, entropy, norm_entropy, top1))
        return value, probs

    def evaluate_batch(self, states, masks):
        return self._inner.evaluate_batch(states, masks)

    def __getattr__(self, name: str):
        return getattr(self._inner, name)


def build_agent(
    spec: AgentSpec,
    side: str,
    player,
    *,
    factory,
    model_cache: ModelCache,
    policy_seed: int,
    team_name: str = "",
    max_turns: int = 150,
    draw_margin: float = 0.15,
):
    """根据不可变 AgentSpec 为当前单局构造全新 Agent 实例。"""
    kind = spec.kind
    params = spec.params

    if kind == "max_damage":
        return MaxDamageAgent(side, player)

    if kind == "rule_v2_greedy":
        strat = TeamStrategy(default=SpriteStrategy(plan_depth=0))
        return RuleAgentV2(side, player, strategy=strat)

    if kind == "rule_v2_plan":
        strat = TeamStrategy(
            default=SpriteStrategy(
                plan_depth=int(params.get("plan_depth", 1)),
                plan_responses=int(params.get("plan_responses", 3)),
            )
        )
        return RuleAgentV2(side, player, strategy=strat)

    if kind == "rule_v3_tactic":
        return RuleAgentV3(side, player)

    if kind == "style_turtle_counter":
        strat = TeamStrategy(
            default=SpriteStrategy(
                defend_threshold=float(params.get("defend_threshold", 0.30)),
                status_counter=bool(params.get("status_counter", True)),
                plan_depth=int(params.get("plan_depth", 1)),
                plan_responses=int(params.get("plan_responses", 3)),
            )
        )
        return RuleAgentV2(side, player, strategy=strat)

    if kind == "style_ev_switch":
        strat = TeamStrategy(
            default=SpriteStrategy(
                ev_decide=True,
                plan_depth=0,
                defend_threshold=float(params.get("defend_threshold", 0.25)),
                status_counter=bool(params.get("status_counter", True)),
                switch_hp=float(params.get("switch_hp", 0.45)),
            )
        )
        return RuleAgentV2(side, player, strategy=strat)

    if kind == "style_adaptive_counter":
        return AdaptiveCounterAgent(
            side,
            player,
            prior_strength=float(params.get("prior_strength", 3.0)),
            defend_threshold=float(params.get("defend_threshold", 0.25)),
        )

    if kind == "team_expert":
        team_def = _meta_team_by_name().get(team_name) if team_name else None
        team_strat = strategy_from_team(team_def) if team_def is not None else TeamStrategy()
        cls = expert_for_team(team_name) if team_name else None
        if cls is not None:
            return cls(side, player, strategy=team_strat)
        return RuleAgentV2(side, player, strategy=team_strat)

    if kind == "spire":
        evaluator = model_cache.get_evaluator("spire", spec.ref)
        proxy = TelemetryEvaluatorProxy(evaluator)
        agent = SpirePolicyAgent(
            side,
            player,
            proxy,
            stochastic=bool(params.get("stochastic", False)),
            record=False,
            rng=np.random.default_rng(policy_seed),
            mask_opp_bench=bool(params.get("mask_opp_bench", False)),
            fog_of_war=bool(params.get("fog_of_war", False)),
        )
        agent._bench_evaluator_proxy = proxy
        return agent

    if kind == "az":
        evaluator = model_cache.get_evaluator("az", spec.ref)
        proxy = TelemetryEvaluatorProxy(evaluator)
        agent = AZDirectPolicyAgent(
            side,
            player,
            proxy,
            stochastic=bool(params.get("stochastic", False)),
            rng=np.random.default_rng(policy_seed),
        )
        agent._bench_evaluator_proxy = proxy
        return agent

    if kind == "az_mcts":
        evaluator = model_cache.get_evaluator("az_mcts", spec.ref)
        proxy = TelemetryEvaluatorProxy(evaluator)
        opp_model_agent = NetworkPolicyAgent(evaluator=evaluator, greedy=True)
        agent = MCTSAgent(
            side,
            player,
            factory,
            opp_model_agent,
            int(params.get("sims", 32)),
            temperature=0.0,
            root_noise=0.0,
            record=False,
            evaluator=proxy,
            opp_greedy=True,
            max_turns=max_turns,
            draw_margin=draw_margin,
            leaf_value_weight=float(params.get("leaf_value_weight", 0.0)),
        )
        agent._bench_evaluator_proxy = proxy
        return agent

    raise ValueError(f"Unsupported AgentSpec kind: {kind}")


__all__ = [
    "AZDirectPolicyAgent",
    "AdaptiveCounterAgent",
    "AgentSpec",
    "BUILTIN_OPPONENTS",
    "MaxDamageAgent",
    "ModelCache",
    "OPPONENT_POOLS",
    "build_agent",
    "detect_checkpoint_kind",
    "get_pool_specs",
    "load_pool_file",
    "parse_agent_spec",
]
