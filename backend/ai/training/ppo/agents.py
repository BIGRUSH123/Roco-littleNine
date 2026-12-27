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
from backend.ai.models.spire.spire_encoder import (
    SHORT_HORIZON_DIM,
    encode_spire_state,
    lookup_skill_id,
    lookup_species_id,
    state_potential,
    turns_left_to_bucket,
)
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


def _resolve_streak_penalty(
    switch_ping_pong_penalty: float,
    switch_streak_penalty: float | None,
) -> tuple[float, float]:
    """解析乒乓惩罚与第 3+ 次连续主动换宠惩罚（默认 streak = 0.75 * pp）。"""
    pp_pen = max(0.0, float(switch_ping_pong_penalty))
    if switch_streak_penalty is None:
        st_pen = 0.75 * pp_pen if pp_pen > 0.0 else 0.0
    else:
        st_pen = max(0.0, float(switch_streak_penalty))
    return pp_pen, st_pen


def _compute_episode_switch_penalties(
    ep_records: list[dict],
    *,
    pp_pen: float,
    streak_pen: float,
    penalty_cap: float,
) -> list[float]:
    """按时间正序计算单局每步换宠惩罚并施加单局累计上限，防止早期极端循环拉爆价值靶值。"""
    n = len(ep_records)
    if n == 0 or (pp_pen <= 0.0 and streak_pen <= 0.0):
        return [0.0] * n
    cap = float(penalty_cap)
    use_cap = cap > 0.0
    cum = 0.0
    out: list[float] = []
    for rec in ep_records:
        raw = 0.0
        if pp_pen > 0.0 and rec.get("is_switch_ping_pong", False):
            raw = max(raw, pp_pen)
        if streak_pen > 0.0 and rec.get("is_switch_streak", False):
            raw = max(raw, streak_pen)
        if use_cap and raw > 0.0:
            applied = min(raw, max(0.0, cap - cum))
            cum += applied
        else:
            applied = raw
        out.append(applied)
    return out


def compute_episode_gae(
    records: list[dict],
    terminal_reward: float,
    *,
    gamma: float = 0.99,
    gae_lambda: float = 0.95,
    pbrs_scale: float = 1.0,
    switch_ping_pong_penalty: float = 0.0,
    switch_streak_penalty: float | None = None,
    switch_penalty_cap: float = 0.5,
    truncated: bool = False,
    bootstrap_value: float = 0.0,
    final_potential: float | None = None,
) -> None:
    """就地为单局决策序列写入 reward / advantage / return / win_target。

    - 真实终局（`truncated=False`）：末步 `r_{n-1} = R_term - s*Φ_{n-1}`，不 bootstrap；
    - 人为回合上限截断（`truncated=True`）：末步以 `bootstrap_value = V(s_T)` 衔接，
      `r_{n-1} = s*(γ*Φ(s_T) - Φ_{n-1})`，避免劣势拖满回合拿到 `+Φ` 悬崖奖励，并标记 `win_valid=False`。
    """
    n = len(records)
    if n == 0:
        return
    pp_pen, st_pen = _resolve_streak_penalty(switch_ping_pong_penalty, switch_streak_penalty)
    step_pens = _compute_episode_switch_penalties(
        records, pp_pen=pp_pen, streak_pen=st_pen, penalty_cap=switch_penalty_cap
    )
    is_trunc = bool(truncated)
    win_target = 0.5 * (float(terminal_reward) + 1.0)
    win_valid = not is_trunc
    gae = 0.0
    for t in range(n - 1, -1, -1):
        phi_t = float(records[t].get("potential", 0.0))
        v_t = float(records[t]["value"])
        if t == n - 1:
            step_gamma = gamma
            if is_trunc:
                phi_end = phi_t if final_potential is None else float(final_potential)
                r_t = pbrs_scale * (step_gamma * phi_end - phi_t)
                next_v = float(bootstrap_value)
                non_terminal_v = 1.0
                records[t]["final_potential"] = phi_end
                records[t]["bootstrap_value"] = next_v
            else:
                r_t = float(terminal_reward) - pbrs_scale * phi_t
                next_v = 0.0
                non_terminal_v = 0.0
            gae_carry = 0.0
        else:
            # 同一回合内免费道具/进化子步 → 紧接着本回合真正出招：两步间不额外乘 γ 折现
            same_turn_free = bool(
                records[t].get("is_free_step", False)
                and int(records[t].get("turn", -1)) == int(records[t + 1].get("turn", -2))
            )
            step_gamma = 1.0 if same_turn_free else gamma
            phi_next = float(records[t + 1].get("potential", 0.0))
            r_t = pbrs_scale * (step_gamma * phi_next - phi_t)
            next_v = float(records[t + 1]["value"])
            non_terminal_v = 1.0
            gae_carry = 1.0
        pen_t = step_pens[t]
        if pen_t > 0.0:
            r_t -= pen_t
        delta = r_t + step_gamma * next_v * non_terminal_v - v_t
        gae = delta + step_gamma * gae_lambda * gae_carry * gae
        records[t]["reward"] = r_t
        records[t]["switch_penalty"] = pen_t
        records[t]["advantage"] = gae
        records[t]["return"] = gae + v_t
        records[t]["win_target"] = win_target
        records[t]["win_valid"] = win_valid
        records[t]["truncated"] = is_trunc
        records[t]["done"] = (t == n - 1)
        records[t]["terminal_reward"] = float(terminal_reward)


def recompute_batch_gae_with_values(
    records: list[dict],
    new_values: np.ndarray,
    *,
    gamma: float = 0.99,
    gae_lambda: float = 0.95,
    pbrs_scale: float = 1.0,
    switch_ping_pong_penalty: float = 0.0,
    switch_streak_penalty: float | None = None,
    switch_penalty_cap: float = 0.5,
    bootstrap_values: dict[int, float] | None = None,
) -> None:
    """用特权全信息 Critic 估值就地重算一批多局轨迹的 GAE 优势与回报（Asymmetric Actor-Critic）。"""
    n = len(records)
    if n == 0:
        return
    if len(new_values) != n:
        raise ValueError(f"new_values length {len(new_values)} != records length {n}")
    pp_pen, st_pen = _resolve_streak_penalty(switch_ping_pong_penalty, switch_streak_penalty)
    boot_map = bootstrap_values or {}
    ep_start = 0
    for i in range(n):
        if records[i].get("done") or i == n - 1:
            ep_slice = records[ep_start : i + 1]
            term_r = float(ep_slice[-1].get("terminal_reward", 2.0 * float(ep_slice[-1]["win_target"]) - 1.0))
            is_trunc = bool(ep_slice[-1].get("truncated", False))
            step_pens = _compute_episode_switch_penalties(
                ep_slice, pp_pen=pp_pen, streak_pen=st_pen, penalty_cap=switch_penalty_cap
            )
            for k, rec in enumerate(ep_slice):
                rec["critic_value"] = float(new_values[ep_start + k])
            gae = 0.0
            m = len(ep_slice)
            for t in range(m - 1, -1, -1):
                phi_t = float(ep_slice[t].get("potential", 0.0))
                v_t = float(ep_slice[t]["critic_value"])
                if t == m - 1:
                    step_gamma = gamma
                    if is_trunc:
                        phi_end = float(ep_slice[t].get("final_potential", phi_t))
                        r_t = pbrs_scale * (step_gamma * phi_end - phi_t)
                        next_v = float(boot_map.get(i, ep_slice[t].get("bootstrap_value", v_t)))
                        non_terminal_v = 1.0
                    else:
                        r_t = term_r - pbrs_scale * phi_t
                        next_v = 0.0
                        non_terminal_v = 0.0
                    gae_carry = 0.0
                else:
                    same_turn_free = bool(
                        ep_slice[t].get("is_free_step", False)
                        and int(ep_slice[t].get("turn", -1)) == int(ep_slice[t + 1].get("turn", -2))
                    )
                    step_gamma = 1.0 if same_turn_free else gamma
                    phi_next = float(ep_slice[t + 1].get("potential", 0.0))
                    r_t = pbrs_scale * (step_gamma * phi_next - phi_t)
                    next_v = float(ep_slice[t + 1]["critic_value"])
                    non_terminal_v = 1.0
                    gae_carry = 1.0
                pen_t = step_pens[t]
                if pen_t > 0.0:
                    r_t -= pen_t
                delta = r_t + step_gamma * next_v * non_terminal_v - v_t
                gae = delta + step_gamma * gae_lambda * gae_carry * gae
                ep_slice[t]["reward"] = r_t
                ep_slice[t]["switch_penalty"] = pen_t
                ep_slice[t]["advantage"] = gae
                ep_slice[t]["return"] = gae + v_t
            ep_start = i + 1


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
        fog_of_war: bool = False,
        record_full_state: bool = False,
        seen_opp_sprites: set[int] | None = None,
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
        self.fog_of_war = fog_of_war
        self.record_full_state = bool(record_full_state)
        self.seen_opp_sprites: set[int] = set(seen_opp_sprites) if seen_opp_sprites else set()
        self.records: list[dict] = []
        self.decisions = 0
        self.forced_skips = 0

    def _choose(self, battle, mask: np.ndarray, *, is_replacement: bool = False) -> int:
        self.decisions += 1
        if self.fog_of_war:
            opp = battle.player_b if self.team == "A" else battle.player_a
            if opp.active is not None:
                self.seen_opp_sprites.add(id(opp.active))
        state = encode_spire_state(
            battle,
            perspective=self.team,
            mask_opp_bench=self.mask_opp_bench,
            fog_of_war=self.fog_of_war,
            seen_opp_sprites=self.seen_opp_sprites if self.fog_of_war else None,
        )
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
            rec = {
                "state": state,
                "mask": mask.astype(np.float32),
                "action": action,
                "old_logp": float(np.log(max(probs[action], 1e-12))),
                "value": float(value),
                "potential": float(phi),
                "turn": int(battle.turn),
                "is_replacement": bool(is_replacement),
                "opp_action": -1,
                "_hp_alive_snap": battle_hp_alive_snapshot(battle, self.team),
            }
            if self.record_full_state:
                rec["full_state"] = encode_spire_state(
                    battle, perspective=self.team, mask_opp_bench=False, fog_of_war=False
                )
            self.records.append(rec)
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
        prev_idx = int(getattr(self.player, "active_index", -1))
        last_sw_out = int(getattr(self.player, "last_switched_out_index", -1))
        consec_sw_before = int(getattr(self.player, "consec_voluntary_switches", 0))
        action = action_index_to_action(self.player, self._choose(battle, mask))
        if action is None:
            raise ValueError("Legal action did not map to an engine action")
        if self.record and self.records:
            is_vol_sw = (
                action.kind == "switch"
                and action.switch_index is not None
                and int(action.switch_index) != prev_idx
            )
            is_pp = bool(is_vol_sw and last_sw_out >= 0 and int(action.switch_index) == last_sw_out)
            is_streak = bool(is_vol_sw and consec_sw_before >= 2)
            self.records[-1]["is_voluntary_switch"] = is_vol_sw
            self.records[-1]["is_switch_ping_pong"] = is_pp
            self.records[-1]["is_switch_streak"] = is_streak
            self.records[-1]["is_free_step"] = (action.kind == "item")
        return action

    def evaluate_terminal_bootstrap(self, battle) -> tuple[float, float, dict | None]:
        """对未终结的 turn_cap 截断局面估值，返回 (bootstrap_value, phi_final, full_state|None)。"""
        if self.fog_of_war:
            opp = battle.player_b if self.team == "A" else battle.player_a
            if opp.active is not None:
                self.seen_opp_sprites.add(id(opp.active))
        state = encode_spire_state(
            battle,
            perspective=self.team,
            mask_opp_bench=self.mask_opp_bench,
            fog_of_war=self.fog_of_war,
            seen_opp_sprites=self.seen_opp_sprites if self.fog_of_war else None,
        )
        _, mask = get_valid_actions(self.player, battle)
        if not np.any(mask > 0):
            mask = np.ones_like(mask, dtype=np.float32)
        value, _ = self.evaluator.evaluate(state, mask)
        phi = state_potential(
            battle, self.team, lives_weight=self.lives_weight, hp_weight=self.hp_weight
        )
        full_state = (
            encode_spire_state(
                battle, perspective=self.team, mask_opp_bench=False, fog_of_war=False
            )
            if self.record_full_state
            else None
        )
        return float(value), float(phi), full_state

    def choose_lead(self, battle) -> int:
        return 0

    def choose_replacement(self, battle) -> int:
        alive, mask = _replacement_mask(self.player)
        if not alive:
            return -1
        action = action_index_to_action(self.player, self._choose(battle, mask, is_replacement=True))
        if action is None or action.kind != "switch" or action.switch_index not in alive:
            raise ValueError("Invalid replacement selected")
        return action.switch_index


class _OppActionTracker:
    """透明对手动作观测包装（仅训练采样用）：按回合记录对手最终非道具动作，供对手预测辅助头监督。"""

    def __init__(self, inner):
        self._inner = inner
        # turn -> (kind, skill_index, skill_vocab_id, bench_slot, switch_species_vocab_id)
        self.turn_actions: dict[int, tuple[str, int, int, int, int]] = {}

    @property
    def team(self):
        return self._inner.team

    @property
    def player(self):
        return self._inner.player

    def choose_action(self, battle):
        act = self._inner.choose_action(battle)
        kind = getattr(act, "kind", "")
        if kind != "item":
            player = self._inner.player
            active_idx = int(getattr(player, "active_index", 0))
            skill_idx = -1
            skill_vid = 0
            bench_slot = -1
            sw_sp_vid = 0
            if kind == "skill":
                skill_idx = int(getattr(act, "skill_index", -1))
                active = player.active if 0 <= active_idx < len(player.team) else None
                skills = getattr(active, "skills", None) or ()
                if 0 <= skill_idx < len(skills) and skills[skill_idx] is not None:
                    skill_vid = lookup_skill_id(getattr(skills[skill_idx], "name", ""))
            elif kind == "switch":
                sw_idx = int(getattr(act, "switch_index", -1))
                if 0 <= sw_idx < len(player.team) and sw_idx != active_idx:
                    bench_slot = sw_idx if sw_idx < active_idx else sw_idx - 1
                    sw_sp_vid = lookup_species_id(player.team[sw_idx])
            self.turn_actions[int(battle.turn)] = (
                kind,
                skill_idx,
                skill_vid,
                bench_slot,
                sw_sp_vid,
            )
        return act

    def choose_lead(self, battle):
        return self._inner.choose_lead(battle)

    def choose_replacement(self, battle):
        return self._inner.choose_replacement(battle)


def label_opponent_actions(
    records: list[dict],
    turn_actions: dict[int, tuple[str, int, int, int, int]],
    *,
    fog_of_war: bool = False,
) -> None:
    """在整局结束后为同步回合决策样本写入对手真实动作索引 0..15（不可见/替补决策记 -1）。"""
    for rec in records:
        if rec.get("is_replacement", False):
            rec["opp_action"] = -1
            continue
        info = turn_actions.get(int(rec.get("turn", -1)))
        if info is None:
            rec["opp_action"] = -1
            continue
        kind, skill_idx, skill_vid, bench_slot, sw_sp_vid = info
        st = rec["state"]
        if kind == "gather":
            rec["opp_action"] = 15
        elif kind == "skill":
            if fog_of_war:
                if skill_vid > 0:
                    matches = np.flatnonzero(st["opp_skill_ids"] == skill_vid)
                    rec["opp_action"] = int(matches[0]) if matches.size > 0 else -1
                else:
                    rec["opp_action"] = -1
            elif 0 <= skill_idx < 10 and (
                int(st["opp_skill_ids"][skill_idx]) > 0
                or float(np.abs(st["opp_skill_features"][skill_idx]).sum()) > 1e-8
            ):
                rec["opp_action"] = int(skill_idx)
            else:
                rec["opp_action"] = -1
        elif kind == "switch":
            if fog_of_war:
                target = -1
                if sw_sp_vid > 0:
                    for j in range(5):
                        if (
                            int(st["sprite_ids"][7 + j]) == sw_sp_vid
                            and float(st["sprite_states"][7 + j, 1]) < 0.5
                        ):
                            target = 10 + j
                            break
                rec["opp_action"] = target
            elif (
                0 <= bench_slot < 5
                and int(st["sprite_ids"][7 + bench_slot]) > 0
                and float(st["sprite_states"][7 + bench_slot, 1]) < 0.5
            ):
                rec["opp_action"] = 10 + int(bench_slot)
            else:
                rec["opp_action"] = -1
        else:
            rec["opp_action"] = -1


def battle_hp_alive_snapshot(battle, side: str) -> tuple[float, float, float, float]:
    """提取双方全队满血等效精灵数与存活精灵数：(own_hp_units, opp_hp_units, own_alive, opp_alive)。"""
    own = battle.player_a if side == "A" else battle.player_b
    opp = battle.player_b if side == "A" else battle.player_a

    def _team_stats(player) -> tuple[float, float]:
        hp_units = 0.0
        alive = 0.0
        for s in (player.team or ()):
            if not s.is_fainted:
                alive += 1.0
            cur = max(0, int(s.current_hp))
            if cur > 0:
                mhp = max(1, int(s.max_hp))
                hp_units += min(1.0, cur / mhp)
        return hp_units, alive

    own_hp, own_alive = _team_stats(own)
    opp_hp, opp_alive = _team_stats(opp)
    return own_hp, opp_hp, own_alive, opp_alive


def label_short_horizon_targets(
    records: list[dict],
    turn_snaps: dict[int, tuple[float, float, float, float]],
    *,
    final_turn: int,
    final_snap: tuple[float, float, float, float],
    is_decisive: bool = True,
) -> None:
    """从真实对局轨迹回填 1–2 回合血量/存活变化目标 (8,) 与终局剩余回合桶 (-1..5)。"""
    if not records:
        return
    sorted_turns = sorted(turn_snaps.keys())

    def _snap_at(target_turn: int) -> tuple[float, float, float, float]:
        if target_turn in turn_snaps:
            return turn_snaps[target_turn]
        if target_turn >= final_turn or not sorted_turns:
            return final_snap
        for tk in sorted_turns:
            if tk >= target_turn:
                return turn_snaps[tk]
        return final_snap

    for rec in records:
        cur_snap = rec.pop("_hp_alive_snap", None)
        t = int(rec.get("turn", 1))
        is_repl = bool(rec.get("is_replacement", False))
        if cur_snap is not None:
            # 正常回合决策在回合 t 开始时做出：1 回合后为回合 t 结束，2 回合后为回合 t+1 结束；
            # 替补决策在回合 t 力竭后做出：1/2 回合后分别为回合 t+1 / t+2 结束。
            t1 = (t + 1) if is_repl else t
            t2 = t1 + 1
            s1 = _snap_at(t1)
            s2 = _snap_at(t2)
            rec["short_horizon_target"] = np.array(
                [
                    s1[0] - cur_snap[0],
                    s1[1] - cur_snap[1],
                    s1[2] - cur_snap[2],
                    s1[3] - cur_snap[3],
                    s2[0] - cur_snap[0],
                    s2[1] - cur_snap[1],
                    s2[2] - cur_snap[2],
                    s2[3] - cur_snap[3],
                ],
                dtype=np.float32,
            )
            rec["short_horizon_valid"] = True
        else:
            rec["short_horizon_target"] = np.zeros(SHORT_HORIZON_DIM, dtype=np.float32)
            rec["short_horizon_valid"] = False

        if is_decisive:
            rem = max(1, final_turn - t) if is_repl else max(1, final_turn - t + 1)
            rec["turns_left_bucket"] = turns_left_to_bucket(rem)
        else:
            rec["turns_left_bucket"] = -1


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

        # 优先把协同进化新准入的队伍（source=coevo_gen*）纳入训练集，避免被随机划去 transfer 导致漏练
        coevo_indices = [
            i for i, t in enumerate(meta) if str(t.get("source", "")).startswith("coevo_gen")
        ]
        other_indices = [i for i in range(len(meta)) if i not in set(coevo_indices)]
        rng.shuffle(coevo_indices)
        rng.shuffle(other_indices)
        order = coevo_indices + other_indices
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
