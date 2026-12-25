"""backend/ai/training/ppo/agents.py — Spire PPO 策略代理、重启记录、GAE/PBRS 与阵容构建。"""

from __future__ import annotations

import copy
import random
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np

from backend.ai.datasets.meta_teams import item_from_team, load_meta_teams, spec_from_team
from backend.ai.heuristic.agent_v2 import RuleAgentV2
from backend.ai.heuristic.agent_v3 import RuleAgentV3
from backend.ai.models.spire.spire_encoder import encode_spire_state, state_potential
from backend.ai.search.mcts_actions import (
    _replacement_mask,
    action_index_to_action,
    get_valid_actions,
)
from backend.sim.action import Action
from backend.sim.factory import SimFactory

if TYPE_CHECKING:
    from backend.ai.search.evaluator import TorchEvaluator


def terminal_result(battle, side: str) -> tuple[float, str]:
    if battle.winner in ("A", "B"):
        return (1.0 if battle.winner == side else -1.0), "decisive"
    return 0.0, "draw_or_cap"


class FrozenRuleAgent(RuleAgentV2):
    """保持 RuleAgentV2 决策不变，规划层 rollout 后恢复 battle 真实回调引用。"""

    def choose_action(self, battle):
        agents = battle._agent_a, battle._agent_b
        try:
            return super().choose_action(battle)
        finally:
            battle._agent_a, battle._agent_b = agents


class FrozenRuleAgentV3(RuleAgentV3):
    """保持 RuleAgentV3 决策不变，规划层 rollout 后恢复 battle 真实回调引用。"""

    def choose_action(self, battle):
        agents = battle._agent_a, battle._agent_b
        try:
            return super().choose_action(battle)
        finally:
            battle._agent_a, battle._agent_b = agents


@dataclass
class RestartSpec:
    """败局重启记录（只保存确定性动作前缀与种子，不含可变对象）。"""

    roster_idx: int
    battle_seed: int
    side: str
    restart_turn: int
    actions_a: list[Action]
    repl_a: list[int]
    actions_b: list[Action]
    repl_b: list[int]
    lead_a: int = 0
    lead_b: int = 0


def compute_episode_gae(
    records: list[dict],
    terminal_reward: float,
    *,
    gamma: float = 0.99,
    gae_lambda: float = 0.95,
    pbrs_scale: float = 1.0,
) -> None:
    """就地为单局决策序列写入 reward / advantage / return / win_target。"""
    n = len(records)
    if n == 0:
        return
    win_target = 0.5 * (float(terminal_reward) + 1.0)
    gae = 0.0
    for t in range(n - 1, -1, -1):
        phi_t = float(records[t].get("potential", 0.0))
        v_t = float(records[t]["value"])
        if t == n - 1:
            r_t = float(terminal_reward) - pbrs_scale * phi_t
            next_v = 0.0
            non_terminal = 0.0
        else:
            phi_next = float(records[t + 1].get("potential", 0.0))
            r_t = pbrs_scale * (gamma * phi_next - phi_t)
            next_v = float(records[t + 1]["value"])
            non_terminal = 1.0
        delta = r_t + gamma * next_v * non_terminal - v_t
        gae = delta + gamma * gae_lambda * non_terminal * gae
        records[t]["reward"] = r_t
        records[t]["advantage"] = gae
        records[t]["return"] = gae + v_t
        records[t]["win_target"] = win_target


def pick_failure_restart_turn(records: list[dict], total_turns: int, rng: random.Random) -> int:
    """从败局势能轨迹中挑选劣势转折点前 2 回合作为重启点。"""
    if total_turns < 4:
        return 1
    if len(records) >= 3:
        worst_drop = 0.0
        worst_turn = -1
        for i in range(1, len(records)):
            drop = float(records[i].get("potential", 0.0)) - float(records[i - 1].get("potential", 0.0))
            if drop < worst_drop:
                worst_drop = drop
                worst_turn = int(records[i].get("turn", 1))
        if worst_turn >= 3 and worst_drop <= -0.05:
            return max(1, min(total_turns - 2, worst_turn - 2))
    back = rng.randint(3, min(8, total_turns - 1))
    return max(1, total_turns - back)


class SpirePolicyAgent:
    """无搜索直接策略代理（基于 SpireBattleNet + encode_spire_state）。"""

    def __init__(
        self,
        team: str,
        player,
        evaluator: TorchEvaluator,
        *,
        stochastic: bool,
        record: bool,
        rng: np.random.Generator | None = None,
        lives_weight: float = 0.4,
        hp_weight: float = 0.2,
        mask_opp_bench: bool = False,
    ):
        self.team = team
        self.player = player
        self.evaluator = evaluator
        self.stochastic = stochastic
        self.record = record
        self.rng = rng if rng is not None else np.random.default_rng()
        self.lives_weight = lives_weight
        self.hp_weight = hp_weight
        self.mask_opp_bench = mask_opp_bench
        self.records: list[dict] = []
        self.decisions = 0
        self.forced_skips = 0

    def _choose(self, battle, mask: np.ndarray) -> int:
        self.decisions += 1
        state = encode_spire_state(battle, perspective=self.team, mask_opp_bench=self.mask_opp_bench)
        value, probs = self.evaluator.evaluate(state, mask)
        probs = np.asarray(probs, dtype=np.float64) * (mask > 0)
        if not np.isfinite(probs).all() or not np.isfinite(value) or probs.sum() <= 0:
            raise ValueError("Invalid SpireBattleNet policy/value output")
        probs /= probs.sum()
        action = int(self.rng.choice(len(probs), p=probs) if self.stochastic else probs.argmax())
        if self.record:
            phi = state_potential(
                battle, self.team, lives_weight=self.lives_weight, hp_weight=self.hp_weight
            )
            self.records.append(
                {
                    "state": state,
                    "mask": mask.astype(np.float32),
                    "action": action,
                    "old_logp": float(np.log(max(probs[action], 1e-12))),
                    "value": float(value),
                    "potential": float(phi),
                    "turn": int(battle.turn),
                }
            )
        return action

    def choose_action(self, battle) -> Action:
        valid, mask = get_valid_actions(self.player, battle)
        if not valid:
            wait = Action(kind="gather")
            check = battle.action_legality(self.team, wait)
            if check.status == "state_skip" or check.code == "charging_locked":
                self.forced_skips += 1
                return wait
            raise ValueError(f"No legal action: side={self.team} turn={battle.turn} code={check.code}")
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


class _ActionRecorder:
    """透明代理包装：按调用顺序记录每一手 Action 与替补索引，供失败重启确定性回放。"""

    def __init__(self, inner):
        self._inner = inner
        self.actions: list[Action] = []
        self.replacements: list[int] = []

    @property
    def team(self):
        return self._inner.team

    @property
    def player(self):
        return self._inner.player

    def choose_action(self, battle):
        act = self._inner.choose_action(battle)
        self.actions.append(act)
        return act

    def choose_lead(self, battle):
        return self._inner.choose_lead(battle)

    def choose_replacement(self, battle):
        idx = self._inner.choose_replacement(battle)
        self.replacements.append(int(idx))
        return idx


class _ReplayAgent:
    """回放已录制的动作前缀，快速直达中局状态。"""

    def __init__(self, team: str, player, actions: list[Action], replacements: list[int]):
        self.team = team
        self.player = player
        self._actions = deque(actions)
        self._repls = deque(replacements)
        self.exhausted = False

    def choose_action(self, battle) -> Action:
        if self._actions:
            return self._actions.popleft()
        self.exhausted = True
        return Action(kind="gather")

    def choose_lead(self, battle) -> int:
        return 0

    def choose_replacement(self, battle) -> int:
        if self._repls:
            idx = self._repls.popleft()
            if 0 <= idx < len(self.player.team) and not self.player.team[idx].is_fainted:
                return idx
        self.exhausted = True
        alive = [i for i, s in enumerate(self.player.team) if not s.is_fainted]
        return alive[0] if alive else -1


def build_roster_pool(
    roster_mode: str,
    num_rosters: int,
    seed: int,
    team_size: int = 6,
    *,
    random_frac: float = 0.30,
) -> tuple[list[tuple], list[tuple]]:
    """返回 (train_rosters, transfer_rosters)，每项为 (team_a, team_b, item_a, item_b)。"""
    factory = SimFactory()
    rng = random.Random(seed)
    team_size = max(1, min(6, int(team_size)))

    if roster_mode in ("meta_mirror", "meta_cross", "mixed"):
        meta = load_meta_teams(split="train") or load_meta_teams()
        min_holdout = 6 if roster_mode == "mixed" else 2
        if len(meta) < min_holdout + 2:
            raise ValueError(f"meta_teams 只有 {len(meta)} 支队，不足以切分训练与留出集")
        if roster_mode == "mixed":
            n_meta_train = max(2, min(int(num_rosters), len(meta) - min_holdout))
        else:
            if len(meta) < num_rosters + 2:
                raise ValueError(f"meta_teams 只有 {len(meta)} 支队，不足以切分 {num_rosters} 支训练队")
            n_meta_train = num_rosters

        order = list(range(len(meta)))
        rng.shuffle(order)
        train_indices = order[:n_meta_train]
        if roster_mode == "mixed":
            transfer_indices = order[n_meta_train:]
        else:
            transfer_indices = order[n_meta_train : n_meta_train + min(n_meta_train, len(meta) - n_meta_train)]

        from backend.sim.player import Item

        def _make_team(team_def):
            spec, _ = spec_from_team(team_def, rng=rng)
            spec = spec[:team_size]
            item = item_from_team(team_def, specs=spec) or Item.wish()
            return spec, item

        train_list: list[tuple] = []
        if roster_mode == "meta_mirror":
            for idx in train_indices:
                spec, item = _make_team(meta[idx])
                train_list.append((spec, copy.deepcopy(spec), item, copy.deepcopy(item)))
        else:
            built = [_make_team(meta[idx]) for idx in train_indices]
            for i in range(len(built)):
                for j in range(len(built)):
                    sa, ia = built[i]
                    sb, ib = built[j]
                    train_list.append((copy.deepcopy(sa), copy.deepcopy(sb), copy.deepcopy(ia), copy.deepcopy(ib)))

            if roster_mode == "mixed":
                rf = min(0.8, max(0.0, float(random_frac)))
                if rf > 0.0:
                    from backend.ai.training.az.selfplay import _load_sprite_skills, _random_teams

                    skills = _load_sprite_skills()
                    n_rand = max(1, round(len(train_list) * rf / (1.0 - rf)))
                    for _ in range(n_rand):
                        ta, tb, ia, ib = _random_teams(
                            factory, skills, rng=random.Random(rng.randrange(1, 2**30))
                        )
                        train_list.append((ta[:team_size], tb[:team_size], ia, ib))
                rng.shuffle(train_list)

        transfer_list: list[tuple] = []
        if roster_mode == "mixed":
            t_built = [_make_team(meta[idx]) for idx in transfer_indices]
            for i in range(len(t_built)):
                for j in range(len(t_built)):
                    sa, ia = t_built[i]
                    sb, ib = t_built[j]
                    transfer_list.append((copy.deepcopy(sa), copy.deepcopy(sb), copy.deepcopy(ia), copy.deepcopy(ib)))
        else:
            for idx in transfer_indices:
                spec, item = _make_team(meta[idx])
                transfer_list.append((spec, copy.deepcopy(spec), item, copy.deepcopy(item)))
        return train_list, transfer_list

    from backend.ai.training.az.selfplay import _load_sprite_skills, _random_teams

    skills = _load_sprite_skills()
    train_list = []
    transfer_list = []
    for i in range(num_rosters * 2):
        ta, tb, ia, ib = _random_teams(factory, skills, rng=random.Random(rng.randrange(1, 2**30)))
        ta, tb = ta[:team_size], tb[:team_size]
        if roster_mode == "random_mirror":
            pair = (ta, copy.deepcopy(ta), ia, copy.deepcopy(ia))
        else:
            pair = (ta, tb, ia, ib)
        if i < num_rosters:
            train_list.append(pair)
        else:
            transfer_list.append(pair)
    return train_list, transfer_list


def _rotate_lead(spec: list, lead_idx: int) -> list:
    if not spec or lead_idx <= 0 or lead_idx >= len(spec):
        return spec
    out = list(spec)
    out[0], out[lead_idx] = out[lead_idx], out[0]
    return out


def _build_battle_with_lives(
    factory: SimFactory,
    matchup: tuple,
    *,
    lead_a: int = 0,
    lead_b: int = 0,
):
    team_a, team_b, item_a, item_b = matchup
    if lead_a:
        team_a = _rotate_lead(team_a, lead_a)
    if lead_b:
        team_b = _rotate_lead(team_b, lead_b)
    p1 = factory.build_player("A", copy.deepcopy(team_a), item=copy.deepcopy(item_a))
    p2 = factory.build_player("B", copy.deepcopy(team_b), item=copy.deepcopy(item_b))
    battle = factory.build_battle(p1, p2)
    n_a = len(battle.player_a.team)
    n_b = len(battle.player_b.team)
    if n_a < 6:
        battle.player_a.lives = min(4, n_a)
    if n_b < 6:
        battle.player_b.lives = min(4, n_b)
    return battle
