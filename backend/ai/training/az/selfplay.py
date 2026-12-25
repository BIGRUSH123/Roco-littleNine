"""backend/ai/training/az/selfplay.py — 配队采样、MCTSAgent 与自我博弈数据收集。"""

from __future__ import annotations

import copy
import multiprocessing as mp
import os
import pickle
import queue
import random
import tempfile
import time
from contextlib import suppress
from datetime import datetime
from pathlib import Path

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[4]

from backend.ai.datasets.build_from_reference import (
    item_for_team,
    optimal_build,
    sample_build,
)
from backend.ai.datasets.meta_teams import item_from_team, load_meta_teams, spec_from_team
from backend.ai.models.az.encoder import encode_battle_state
from backend.ai.models.az.model import ModularBattleNet
from backend.ai.search.evaluator import (
    BatchedInferenceServer,
    SyncPickleQueue,
    TorchEvaluator,
)
from backend.ai.search.mcts import (
    NUM_ACTIONS,
    NetworkPolicyAgent,
    action_index_to_action,
    get_valid_actions,
    mcts_search,
)
from backend.ai.search.parallel_agent import ParallelMCTSAgent
from backend.ai.shared.console import safe_print as _console_print
from backend.ai.shared.outcome import (
    DEFAULT_DRAW_MARGIN,
    DEFAULT_SELFPLAY_MAX_TURNS,
    battle_outcome_a,
)
from backend.ai.training.az.selfplay_worker import run_selfplay_worker
from backend.ai.training.battle_log import extract_battle_summary
from backend.sim.factory import SimFactory
from backend.sim.player import Item

DEFAULT_MCTS_LEAF_BATCH_SIZE = 16

# meta 采样概率：默认 0.6（meta_teams.json 不存在时自动退化为纯随机）。
# 通过环境变量传给 spawn 子进程（worker 重新 import 时读取）。
_META_FRAC = float(os.environ.get("ROCO_META_FRAC", "0.6"))

# BC 预训练数据里「最优配装队伍」的占比：自博弈/评测默认 0（全抽样），
# gen_bc_data 显式传 0.95（95% 最优 + 5% 抽样）。
_OPTIMAL_FRAC = 0.0

# ── 叶节点附加估值（效果感知局面分）──
DEFAULT_LEAF_VALUE_SCALE = 0.5


def _timestamp_print(msg: str, **kwargs) -> None:
    """带时间戳的print函数"""
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _console_print(f"[{timestamp}] {msg}", **kwargs)


def _load_sprite_skills() -> dict[str, list[str]]:
    from backend.ai.datasets.sprite_random_pool import SPRITE_RANDOM_POOL
    return SPRITE_RANDOM_POOL


def _random_item() -> Item:
    """随机道具（进化之力 / 愿力 等概率）。

    **训练与评测路径不再用它**：队级道具由 `build_from_reference.item_for_team`
    按血脉决定（有「首领」→ 进化之力），随机发道具会让首领进化流永不出现。
    保留此函数只为 `native/tools` 下的诊断脚本仍能导入。
    """
    return Item.leader() if random.random() < 0.5 else Item.wish()


def _reference_by_number() -> dict:
    """wiki 培养参考的 `by_number` 块（配装生成器用）；缺文件返回空表。"""
    from backend.ai.datasets.role_from_reference import load_reference

    return load_reference().get("by_number", {})


_SKILL_TYPE_CACHE: dict[str, str] = {}


def _skill_type(name: str) -> str:
    """技能类型（物攻/魔攻/状态/防御…），带进程级缓存。"""
    if name not in _SKILL_TYPE_CACHE:
        import json as _json

        p = Path("data/skills") / f"{name}.json"
        _SKILL_TYPE_CACHE[name] = (
            _json.loads(p.read_text(encoding="utf-8")).get("skill_type", "")
            if p.exists() else ""
        )
    return _SKILL_TYPE_CACHE[name]


_ROLE_CACHE: dict | None = None


def _sprite_roles(factory: SimFactory, sprite_skills: dict[str, list[str]]) -> dict:
    """把精灵分成攻击手/辅助/坦克桶（进程级缓存）。

    主来源是**线上 wiki 的培养参考**（`data/role_from_reference.py`，按编号对齐，
    天赋/性格/技能/血脉的玩家实际配置分布）；旧的数值分位法只用于「无参考数据」
    的形态兜底，最后再加一层兜底保证**每个池条目至少落一个桶**。
    """
    global _ROLE_CACHE
    if _ROLE_CACHE is not None:
        return _ROLE_CACHE
    from backend.ai.datasets.role_from_reference import classify_roles
    from backend.common.formulas import StatsCalc

    info: dict[str, dict] = {}
    species_of: dict[str, str] = {}
    for name, skills in sprite_skills.items():
        species = factory.sprite_db.get(name)
        if species is None:
            continue
        fs = StatsCalc().compute(species).final_stats
        n_atk = sum(1 for s in skills if _skill_type(s) in ("物攻", "魔攻"))
        info[name] = {
            "offense": max(fs["atk"], fs["sp_atk"]),
            "bulk": fs["hp"] + fs["def"] + fs["sp_def"],
            "util_frac": 1.0 - n_atk / max(1, len(skills)),
            "n_attack": n_atk,
            "main_attack": "atk" if fs["atk"] >= fs["sp_atk"] else "sp_atk",
        }
        # 队内唯一键：图鉴编号（同编号多外观 = 同一只精灵，只是样子不同）
        species_of[name] = species.number or species.name

    wiki = classify_roles(factory.sprite_db, sprite_skills)
    attackers = set(wiki["attackers"])
    tanks = set(wiki["tanks"])
    supports = set(wiki["supports"])
    covered = attackers | tanks | supports

    # 兜底 1：无参考数据的形态 → 旧数值分位法
    missing = [n for n in info if n not in covered]
    if missing:
        by_off = sorted(missing, key=lambda n: -info[n]["offense"])
        by_bulk = sorted(missing, key=lambda n: -info[n]["bulk"])
        attackers |= set(by_off[: int(len(by_off) * 0.4)])
        tanks |= set(by_bulk[: int(len(by_bulk) * 0.3)])
        supports |= {n for n in missing if info[n]["util_frac"] >= 0.6}
        # 兜底 2：仍落空的按 工具占比/耐久 vs 双攻 归桶，保证零遗漏
        for n in missing:
            if n in (attackers | tanks | supports):
                continue
            if info[n]["util_frac"] >= 0.5:
                supports.add(n)
            elif info[n]["bulk"] > info[n]["offense"] * 2:
                tanks.add(n)
            else:
                attackers.add(n)

    src: dict[str, int] = {}
    for how in wiki["source"].values():
        src[how] = src.get(how, 0) + 1
    total = max(1, len(info))
    print(f"  角色分桶: 攻击手 {len(attackers)} / 辅助 {len(supports)} / 坦克 {len(tanks)}"
          f"（并集覆盖 {len(attackers | tanks | supports)}/{len(info)} = "
          f"{len(attackers | tanks | supports) / total:.0%}）；"
          f"wiki 命中 {len(covered)}（{src}），分位兜底 {len(missing)}")

    _ROLE_CACHE = {
        "attackers": attackers,
        "tanks": tanks,
        "supports": supports,
        "info": info,
        "species_of": species_of,
    }
    return _ROLE_CACHE


# 配队模板（来源：洛克王国世界社区配队教学——T0 工具人+推队 / 输出流 / 平衡队）
_TEAM_TEMPLATES: list[dict[str, int]] = [
    {"attacker": 3, "support": 2, "tank": 1},
    {"attacker": 2, "support": 3, "tank": 1},
    {"attacker": 2, "support": 2, "tank": 2},
]
_TEMPLATE_WEIGHTS = [0.4, 0.35, 0.25]


def _maybe_meta_team(used: set[str], meta_frac: float | None = None,
                     rng: random.Random | None = None) -> tuple[list[dict], Item | None]:
    """以 meta_frac 概率返回 (meta 队 spec, 队伍道具)，否则 (None, None)。"""
    rnd = random if rng is None else rng
    if rnd.random() >= (_META_FRAC if meta_frac is None else meta_frac):
        return None, None
    teams = load_meta_teams(split="train") or load_meta_teams()
    if not teams:
        return None, None
    pool = [
        t for t in teams
        if not ({sp["name"] for sp in t["sprites"]} & used)
    ]
    if not pool:
        return None, None
    team = rnd.choice(pool)
    specs, names = spec_from_team(team, rnd)
    used |= names
    return specs, item_from_team(team, specs)


def _random_teams(
    factory: SimFactory,
    sprite_skills: dict[str, list[str]],
    max_team_size: int = 6,
    max_skills: int = 4,
    *,
    optimal_frac: float | None = None,
    meta_frac: float | None = None,
    rng: random.Random | None = None,
) -> tuple:
    """随机生成两队 spec（实战格式 6v6：先力竭 4 只判负，即 lives=4）。"""
    roles = _sprite_roles(factory, sprite_skills)
    species_of = roles["species_of"]
    db = factory.sprite_db
    by_number = _reference_by_number()
    frac = _OPTIMAL_FRAC if optimal_frac is None else optimal_frac
    mfrac = _META_FRAC if meta_frac is None else meta_frac
    rnd = random if rng is None else rng
    used: set[str] = set()  # 两队共享排重，避免 AB 重复选同一批精灵

    max_possible = min(max_team_size, len(sprite_skills) // 2)
    team_size = min(max_team_size, max_possible)

    def build_team(size: int, optimal: bool) -> list[dict]:
        template = rnd.choices(_TEAM_TEMPLATES, weights=_TEMPLATE_WEIGHTS)[0]
        slots = (["attacker"] * template["attacker"]
                 + ["support"] * template["support"]
                 + ["tank"] * template["tank"])
        rnd.shuffle(slots)
        specs: list[dict] = []
        team_species: set[str] = set()  # 队内已占用的编号
        for role in slots:
            bucket = [n for n in roles[role + "s"]
                      if n not in used and species_of[n] not in team_species]
            if not bucket:
                bucket = [n for n in sprite_skills
                          if n not in used and species_of[n] not in team_species]
            if not bucket:
                break
            name = rnd.choice(bucket)
            used.add(name)
            team_species.add(species_of[name])
            if optimal:
                build = optimal_build(db, name, sprite_skills, by_number)
                build["_mode"] = "optimal"
            else:
                build = sample_build(db, name, sprite_skills, by_number, rnd, role)
                build["_mode"] = "sample"
            if max_skills < len(build["skills"]):
                build["skills"] = build["skills"][:max_skills]
            specs.append(build)
            if len(specs) >= size:
                break
        return specs

    team_a, item_a = _maybe_meta_team(used, mfrac, rnd)
    team_b, item_b = _maybe_meta_team(used, mfrac, rnd)
    if team_a is None:
        team_a = build_team(team_size, optimal=rnd.random() < frac)
    if team_b is None:
        team_b = build_team(team_size, optimal=rnd.random() < frac)
    return (team_a, team_b,
            item_a or item_for_team(team_a),
            item_b or item_for_team(team_b))


def plan_leaf_value(battle) -> float:
    """A 视角效果感知局面分（`backend.ai.heuristic.value.state_value`），供 MCTS 叶节点使用。"""
    from backend.ai.heuristic.value import state_value
    return state_value(battle, "A")


# ═══════════════════════════════════════════════════════════════════
# MCTSAgent — 将 MCTS 包装为 Agent 接口
# ═══════════════════════════════════════════════════════════════════


class MCTSAgent:
    """使用 MCTS 选择动作的 Agent，兼容 battle.execute_turn 接口。

    通过显式 perspective 搜索，始终保留 battle 的真实 A/B 身份。
    """

    def __init__(
        self,
        team: str,
        player,
        factory: SimFactory,
        opponent_agent,
        num_simulations: int = 200,
        temperature: float = 1.0,
        root_noise: float = 0.25,
        record: bool = False,
        opp_greedy: bool = False,
        *,
        model: ModularBattleNet | None = None,
        device: str = "cpu",
        evaluator=None,
        max_turns: int = DEFAULT_SELFPLAY_MAX_TURNS,
        draw_margin: float = DEFAULT_DRAW_MARGIN,
        gamma: float = 1.0,
        tanh_k: float = 0.0,
        leaf_batch_size: int = DEFAULT_MCTS_LEAF_BATCH_SIZE,
        leaf_value_weight: float = 0.0,
        leaf_value_scale: float = DEFAULT_LEAF_VALUE_SCALE,
        leaf_value_fn=None,
    ):
        self.team = team
        self.player = player
        self._factory = factory
        self._opponent = opponent_agent
        self._num_simulations = num_simulations
        self._temperature = temperature
        self._root_noise = root_noise
        self._record = record
        self._opp_greedy = opp_greedy
        self._max_turns = max_turns
        self._draw_margin = draw_margin
        self._gamma = gamma
        self._tanh_k = tanh_k
        self._leaf_batch_size = leaf_batch_size
        self._leaf_value_weight = float(leaf_value_weight)
        self._leaf_value_scale = float(leaf_value_scale)
        self._leaf_value_fn = (
            leaf_value_fn if leaf_value_fn is not None
            else (plan_leaf_value if self._leaf_value_weight > 0 else None)
        )
        if evaluator is None:
            if model is None:
                raise ValueError("MCTSAgent 需要 model 或 evaluator")
            evaluator = TorchEvaluator(model, device)
        self._evaluator = evaluator
        self.history: list[tuple[dict[str, np.ndarray], np.ndarray, np.ndarray]] = []

    def choose_lead(self, battle) -> int:
        alive = [i for i, s in enumerate(self.player.team) if not s.is_fainted]
        return alive[0] if alive else 0

    def choose_action(self, battle):
        from backend.sim.action import Action

        state = encode_battle_state(battle, perspective=self.team) if self._record else None
        probs = mcts_search(
            battle, None, self._factory, self._opponent,
            num_simulations=self._num_simulations,
            root_noise=self._root_noise,
            max_turns=self._max_turns,
            opp_greedy=self._opp_greedy,
            evaluator=self._evaluator,
            perspective=self.team,
            root_state=state,
            draw_margin=self._draw_margin,
            gamma=self._gamma,
            tanh_k=self._tanh_k,
            leaf_batch_size=self._leaf_batch_size,
            leaf_value_fn=self._leaf_value_fn,
            leaf_value_weight=self._leaf_value_weight,
            leaf_value_scale=self._leaf_value_scale,
        )
        _, valid_mask = get_valid_actions(self.player, battle)
        probs = probs * valid_mask
        s = probs.sum()
        if s > 0:
            probs = probs / s
        else:
            return Action(kind="gather")
        if self._record and state is not None:
            self.history.append((state, probs.copy(), valid_mask.copy()))

        action_idx = _sample_action(probs, self._temperature)
        if action_idx < 0:
            return Action(kind="gather")
        player = battle.player_a if self.team == "A" else battle.player_b
        action = action_index_to_action(player, action_idx)
        if action is not None:
            return action
        return Action(kind="gather")

    def choose_replacement(self, battle) -> int:
        """力竭换宠：用网络策略头选择最佳替补。"""
        alive = [i for i, s in enumerate(self.player.team)
                 if not s.is_fainted and i != self.player.active_index]
        if not alive:
            return -1

        state = encode_battle_state(battle, perspective=self.team)
        mask = np.zeros(NUM_ACTIONS, dtype=np.float32)
        bench_slot = 0
        for i, s in enumerate(self.player.team):
            if i == self.player.active_index:
                continue
            if bench_slot < 5 and not s.is_fainted:
                mask[10 + bench_slot] = 1.0
            bench_slot += 1
        _, probs = self._evaluator.evaluate(state, mask)
        best_idx = -1
        best_score = -1.0
        bench_slot = 0
        for i, s in enumerate(self.player.team):
            if i == self.player.active_index:
                continue
            if bench_slot < 5:
                if not s.is_fainted:
                    if probs[10 + bench_slot] > best_score:
                        best_score = probs[10 + bench_slot]
                        best_idx = i
                bench_slot += 1

        return best_idx if best_idx >= 0 else alive[0]

    def on_game_end(self, winner: str) -> None:
        pass


def _sample_action(probs: np.ndarray, temperature: float) -> int:
    """按温度参数从概率分布中采样动作索引。
    当 probs 全零时返回 -1，由调用方兜底为聚能。
    """
    if probs.sum() <= 0:
        return -1
    if temperature <= 0 or temperature < 1e-8:
        return int(np.argmax(probs))
    if temperature != 1.0:
        probs = probs ** (1.0 / max(temperature, 1e-8))
    s = probs.sum()
    if s <= 0:
        return -1
    probs = probs / s
    return int(np.random.choice(len(probs), p=probs))


# ═══════════════════════════════════════════════════════════════════
# RL 数据收集 — MCTS 自我博弈
# ═══════════════════════════════════════════════════════════════════


def collect_rl_samples(
    model: ModularBattleNet,
    factory: SimFactory,
    sprite_skills: dict[str, list[str]],
    num_battles: int,
    num_simulations: int = 200,
    device: str = "cpu",
    max_turns: int = DEFAULT_SELFPLAY_MAX_TURNS,
    draw_margin: float = DEFAULT_DRAW_MARGIN,
    temperature: float = 1.0,
    root_noise: float = 0.25,
    verbose: bool = True,
    progress_every: int = 10,
    battle_log_writer=None,
    gamma: float = 1.0,
    tanh_k: float = 0.0,
    leaf_batch_size: int = DEFAULT_MCTS_LEAF_BATCH_SIZE,
    mirror: bool = False,
    game_timeout_s: float = 450.0,
    mcts_parallel: bool = False,
    mcts_workers: int = 4,
    mcts_pool=None,
    leaf_value_weight: float = 0.0,
    leaf_value_scale: float = DEFAULT_LEAF_VALUE_SCALE,
) -> tuple[list[dict[str, np.ndarray]], np.ndarray, np.ndarray, np.ndarray, np.ndarray, dict[str, int]]:
    """MCTS 自我博弈收集 (state_dict, target_probs, mask, outcome) 四元组。"""
    all_states: list[dict[str, np.ndarray]] = []
    all_probs: list[np.ndarray] = []
    all_masks: list[np.ndarray] = []
    all_outcomes: list[float] = []
    all_game_ids: list[int] = []
    reason_counts: dict[str, int] = {}
    evaluator = TorchEvaluator(model, device)
    pe = max(1, progress_every)

    for i in range(num_battles):
        team_a, team_b, item_a, item_b = _random_teams(factory, sprite_skills)
        if mirror:
            team_b = copy.deepcopy(team_a)
        p1 = factory.build_player("A", team_a, item=item_a)
        p2 = factory.build_player("B", team_b, item=item_b)
        battle = factory.build_battle(p1, p2)

        opp_a = NetworkPolicyAgent(evaluator=evaluator, greedy=True)
        opp_b = NetworkPolicyAgent(evaluator=evaluator, greedy=True)

        AgentClass = ParallelMCTSAgent if mcts_parallel else MCTSAgent
        agent_kwargs = {
            "factory": factory,
            "opponent_agent": None,
            "num_simulations": num_simulations,
            "temperature": temperature,
            "root_noise": root_noise,
            "record": True,
            "evaluator": evaluator,
            "max_turns": max_turns,
            "draw_margin": draw_margin,
            "gamma": gamma,
            "tanh_k": tanh_k,
            "leaf_batch_size": leaf_batch_size,
            "leaf_value_weight": leaf_value_weight,
            "leaf_value_scale": leaf_value_scale,
            "opp_greedy": True,
        }

        if mcts_parallel:
            agent_kwargs["num_workers"] = mcts_workers
            agent_kwargs["pool"] = mcts_pool

        agent_kwargs["opponent_agent"] = opp_a
        agent_a = AgentClass("A", p1, **agent_kwargs)

        agent_kwargs["opponent_agent"] = opp_b
        agent_b = AgentClass("B", p2, **agent_kwargs)

        battle_started = time.monotonic()
        turn = 0
        while not battle.is_finished and turn < max_turns:
            battle.execute_turn(agent_a, agent_b)
            turn += 1
            if time.monotonic() - battle_started >= game_timeout_s:
                break

        outcome_a, end_reason = battle_outcome_a(
            battle, max_turns, draw_margin=draw_margin,
            gamma=gamma, tanh_k=tanh_k,
        )
        if time.monotonic() - battle_started >= game_timeout_s:
            end_reason = "timeout"

        if battle_log_writer is not None:
            battle_summary = extract_battle_summary(battle, end_reason)
            battle_log_writer.write(battle_summary)

        if end_reason == "timeout":
            reason_counts[end_reason] = reason_counts.get(end_reason, 0) + 1
            pe = max(1, progress_every)
            if verbose and (i + 1) % pe == 0:
                _timestamp_print(f"  RL 自我博弈 {i + 1}/{num_battles} 局 (timeout, 跳过), 样本 {len(all_states)}", flush=True)
            continue

        reason_counts[end_reason] = reason_counts.get(end_reason, 0) + 1

        for state, probs, m in agent_a.history:
            all_states.append(state)
            all_probs.append(probs)
            all_masks.append(m)
            all_outcomes.append(outcome_a)
            all_game_ids.append(i)
        for state, probs, m in agent_b.history:
            all_states.append(state)
            all_probs.append(probs)
            all_masks.append(m)
            all_outcomes.append(-outcome_a)
            all_game_ids.append(i)

        pe = max(1, progress_every)
        if verbose and (i + 1) % pe == 0:
            _timestamp_print(f"  RL 自我博弈 {i + 1}/{num_battles} 局, 样本 {len(all_states)}", flush=True)

    if not all_states:
        return (
            [],
            np.zeros((0, NUM_ACTIONS), dtype=np.float32),
            np.zeros((0, NUM_ACTIONS), dtype=np.float32),
            np.zeros((0,), dtype=np.float32),
            np.zeros((0,), dtype=np.int64),
            {},
        )

    P = np.stack(all_probs).astype(np.float32)
    M = np.stack(all_masks).astype(np.float32)
    v = np.array(all_outcomes, dtype=np.float32)
    game_ids = np.array(all_game_ids, dtype=np.int64)
    return all_states, P, M, v, game_ids, reason_counts


def _play_one_rl_battle(
    factory: SimFactory,
    sprite_skills: dict[str, list[str]],
    evaluator,
    num_simulations: int,
    max_turns: int,
    temperature: float,
    root_noise: float,
    draw_margin: float = DEFAULT_DRAW_MARGIN,
    game_timeout_s: float = 450.0,
    gamma: float = 1.0,
    tanh_k: float = 0.0,
    leaf_batch_size: int = DEFAULT_MCTS_LEAF_BATCH_SIZE,
    mirror: bool = False,
    leaf_value_weight: float = 0.0,
    leaf_value_scale: float = DEFAULT_LEAF_VALUE_SCALE,
) -> tuple[list[dict[str, np.ndarray]], list[np.ndarray], list[np.ndarray], list[float], str, dict]:
    """单局自我博弈，返回 (states, probs, masks, outcomes, end_reason, battle_summary)。"""
    team_a, team_b, item_a, item_b = _random_teams(factory, sprite_skills)
    if mirror:
        team_b = copy.deepcopy(team_a)
    p1 = factory.build_player("A", team_a, item=item_a)
    p2 = factory.build_player("B", team_b, item=item_b)
    battle = factory.build_battle(p1, p2)

    opp_a = NetworkPolicyAgent(evaluator=evaluator, greedy=True)
    opp_b = NetworkPolicyAgent(evaluator=evaluator, greedy=True)
    agent_a = MCTSAgent(
        "A", p1, factory, opp_a, num_simulations,
        temperature, root_noise=root_noise, record=True,
        evaluator=evaluator, max_turns=max_turns,
        draw_margin=draw_margin,
        gamma=gamma, tanh_k=tanh_k,
        leaf_batch_size=leaf_batch_size,
        leaf_value_weight=leaf_value_weight,
        leaf_value_scale=leaf_value_scale,
        opp_greedy=True,
    )
    agent_b = MCTSAgent(
        "B", p2, factory, opp_b, num_simulations,
        temperature, root_noise=root_noise, record=True,
        evaluator=evaluator, max_turns=max_turns,
        draw_margin=draw_margin,
        gamma=gamma, tanh_k=tanh_k,
        leaf_batch_size=leaf_batch_size,
        leaf_value_weight=leaf_value_weight,
        leaf_value_scale=leaf_value_scale,
        opp_greedy=True,
    )

    battle_started = time.monotonic()
    turn = 0
    while not battle.is_finished and turn < max_turns:
        battle.execute_turn(agent_a, agent_b)
        turn += 1
        if time.monotonic() - battle_started >= game_timeout_s:
            break

    outcome_a, end_reason = battle_outcome_a(
        battle, max_turns, draw_margin=draw_margin,
        gamma=gamma, tanh_k=tanh_k,
    )
    if time.monotonic() - battle_started >= game_timeout_s:
        end_reason = "timeout"

    battle_summary = extract_battle_summary(battle, end_reason)

    states: list[dict[str, np.ndarray]] = []
    probs: list[np.ndarray] = []
    masks: list[np.ndarray] = []
    outcomes: list[float] = []
    for state, pi, m in agent_a.history:
        states.append(state)
        probs.append(pi)
        masks.append(m)
        outcomes.append(outcome_a)
    for state, pi, m in agent_b.history:
        states.append(state)
        probs.append(pi)
        masks.append(m)
        outcomes.append(-outcome_a)
    return states, probs, masks, outcomes, end_reason, battle_summary


def collect_rl_samples_parallel(
    model: ModularBattleNet,
    factory: SimFactory,
    sprite_skills: dict[str, list[str]],
    num_battles: int,
    num_workers: int,
    device: str,
    inference_batch_size: int = 128,
    inference_timeout_ms: float = 5.0,
    num_simulations: int = 200,
    max_turns: int = DEFAULT_SELFPLAY_MAX_TURNS,
    draw_margin: float = DEFAULT_DRAW_MARGIN,
    temperature: float = 1.0,
    root_noise: float = 0.25,
    verbose: bool = True,
    progress_every: int = 1,
    stall_timeout_s: float = 600.0,
    game_budget_s: float = 0.0,
    battle_log_writer=None,
    gamma: float = 1.0,
    tanh_k: float = 0.0,
    leaf_batch_size: int = DEFAULT_MCTS_LEAF_BATCH_SIZE,
    mirror: bool = False,
    leaf_value_weight: float = 0.0,
    leaf_value_scale: float = DEFAULT_LEAF_VALUE_SCALE,
) -> tuple[list[dict[str, np.ndarray]], np.ndarray, np.ndarray, np.ndarray, np.ndarray, dict[str, int]]:
    """多进程局级 self-play + 主进程 CUDA 批量推理。"""
    n_workers = max(1, min(num_workers, num_battles))

    if verbose:
        _timestamp_print(
            f"  并行自我博弈: {n_workers} workers 动态领取 {num_battles} 局, "
            f"batch={inference_batch_size}, timeout={inference_timeout_ms}ms",
            flush=True,
        )

    ctx = mp.get_context("spawn")
    request_queue = SyncPickleQueue(maxsize=n_workers * 4, ctx=ctx)
    result_queue = ctx.Queue(maxsize=n_workers * 2)
    task_queue = ctx.Queue()
    for i in range(num_battles):
        task_queue.put(i)
    for _ in range(n_workers):
        task_queue.put(None)

    model.eval()
    reply_queues: dict[int, object] = {}
    processes: list[mp.Process] = []
    temp_dir_ctx = tempfile.TemporaryDirectory(prefix="selfplay_")
    temp_dir = temp_dir_ctx.name
    game_timeout_s = game_budget_s if game_budget_s > 0 else stall_timeout_s * 0.75
    for wid in range(n_workers):
        reply_q = ctx.Queue()
        reply_queues[wid] = reply_q
        seed = random.randint(0, 2**31 - 1)
        proc = ctx.Process(
            target=run_selfplay_worker,
            args=(
                wid, seed,
                num_simulations, max_turns, draw_margin, temperature, root_noise,
                progress_every, game_timeout_s, gamma, tanh_k, leaf_batch_size, mirror,
                leaf_value_weight, leaf_value_scale,
                task_queue, request_queue, reply_q, result_queue,
                temp_dir,
            ),
        )
        proc.start()
        processes.append(proc)

    server = BatchedInferenceServer(
        model, device, request_queue, reply_queues,
        batch_size=inference_batch_size,
        timeout_ms=inference_timeout_ms,
    )
    server.start()

    xs: list[dict[str, np.ndarray]] = []
    ps: list[np.ndarray] = []
    ms: list[np.ndarray] = []
    vs: list[np.ndarray] = []
    game_id_batches: list[np.ndarray] = []
    all_reason_counts: dict[str, int] = {}
    finished: set[int] = set()
    done_workers = 0
    battles_done = 0
    last_wait_report = time.monotonic()
    last_progress = time.monotonic()
    stalled = False
    try:
        while done_workers < n_workers:
            try:
                raw_result = result_queue.get(timeout=10.0)
                tag, wid = raw_result[0], raw_result[1]
            except queue.Empty:
                for pid_idx, proc in enumerate(processes):
                    if (
                        pid_idx not in finished
                        and proc.exitcode is not None
                        and proc.exitcode != 0
                    ):
                        raise RuntimeError(
                            f"self-play worker {pid_idx} 提前退出 "
                            f"(pid={proc.pid}, exitcode={proc.exitcode})"
                        ) from None
                now = time.monotonic()
                if now - last_progress >= stall_timeout_s:
                    alive = [
                        wid for wid in range(n_workers)
                        if wid not in finished
                    ]
                    _timestamp_print(
                        f"  ⚠ 卡死保护：{stall_timeout_s:.0f}s 内无任何对局完成，"
                        f"判定 worker {alive} 单局死循环，终止剩余 worker，"
                        f"用已完成的 {battles_done}/{num_battles} 局继续",
                        flush=True,
                    )
                    stalled = True
                    break
                if verbose and now - last_wait_report >= 60.0:
                    _timestamp_print(
                        f"  进度: {battles_done}/{num_battles} 局完成",
                        flush=True,
                    )
                    last_wait_report = now
                continue

            if tag == "error":
                raise RuntimeError(f"self-play worker {wid} 异常:\n{raw_result[2]}")
            last_progress = time.monotonic()
            if tag == "done":
                finished.add(wid)
                done_workers += 1
                continue
            filepath, end_reason, battle_summary = raw_result[2], raw_result[3], raw_result[4]
            battle_idx = int(raw_result[5])
            corrupt = False
            try:
                with open(filepath, "rb") as f:
                    X, P, M, v = pickle.load(f)
            except (EOFError, pickle.UnpicklingError, OSError):
                corrupt = True
                print(f"  ⚠ worker {wid} 产生脏文件，已跳过: {os.path.basename(filepath)}", flush=True)
            finally:
                with suppress(OSError):
                    os.unlink(filepath)

            if corrupt:
                battles_done += 1
                all_reason_counts["corrupt_worker"] = all_reason_counts.get("corrupt_worker", 0) + 1
                continue
            if len(X) > 0:
                if end_reason != "timeout":
                    xs.extend(X)
                    ps.append(P)
                    ms.append(M)
                    vs.append(v)
                    game_id_batches.append(np.full(len(X), battle_idx, dtype=np.int64))
            all_reason_counts[end_reason] = all_reason_counts.get(end_reason, 0) + 1
            battles_done += 1
            if battle_log_writer is not None and battle_summary is not None:
                battle_log_writer.write(battle_summary)
            if verbose and (battles_done % max(1, progress_every) == 0):
                _timestamp_print(
                    f"  进度: {battles_done}/{num_battles} 局完成",
                    flush=True,
                )

        if stalled:
            for proc in processes:
                if proc.is_alive():
                    proc.terminate()
                    proc.join(timeout=10.0)
        for proc in processes:
            proc.join(timeout=3600)
            if proc.is_alive():
                proc.terminate()
                proc.join()
                raise RuntimeError(f"self-play worker {proc.pid} 超时未结束")
    except Exception:
        for proc in processes:
            if proc.is_alive():
                proc.terminate()
                proc.join(timeout=10.0)
        raise
    finally:
        server.stop()
        with suppress(OSError):
            temp_dir_ctx.cleanup()

    if not xs:
        return (
            [],
            np.zeros((0, NUM_ACTIONS), dtype=np.float32),
            np.zeros((0, NUM_ACTIONS), dtype=np.float32),
            np.zeros((0,), dtype=np.float32),
            np.zeros((0,), dtype=np.int64),
            all_reason_counts,
        )
    return (
        xs,
        np.concatenate(ps),
        np.concatenate(ms),
        np.concatenate(vs),
        np.concatenate(game_id_batches),
        all_reason_counts,
    )
