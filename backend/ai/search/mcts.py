"""backend/ai/search/mcts.py — 蒙特卡洛树搜索（AlphaZero 风格）

相关子模块：
    - backend.ai.search.mcts_actions : 动作空间定义、合法性掩码与采样辅助
    - backend.ai.search.mcts_agents  : NetworkPolicyAgent、FixedAgent 与搜索代理
"""

from __future__ import annotations

import math
import random
from typing import TYPE_CHECKING

import numpy as np

from backend.ai.models.az.encoder import encode_battle_state
from backend.ai.search.evaluator import PolicyValueEvaluator, TorchEvaluator
from backend.ai.search.mcts_actions import (
    _EMPTY_PRIOR,
    _GATHER_ACTION,
    _ITEM_ACTION,
    _ITEM_VARIANT_ACTIONS,
    _SKILL_ACTIONS,
    _SWITCH_ACTIONS,
    ITEM_ACTION_IDX,
    NUM_ACTIONS,
    _bench_to_team_index,
    _can_pay_skill_cost,
    _effective_skill_cost,
    _replacement_mask,
    _sample_weighted_idx,
    _valid_from_mask,
    action_index_to_action,
    get_valid_actions,
    policy_select_idx,
)
from backend.ai.search.mcts_agents import (
    FixedAgent,
    NetworkPolicyAgent,
    _choose_policy_replacement,
    _OppFixedAgent,
    _PlayerSwappedAgent,
)
from backend.ai.shared.outcome import DEFAULT_DRAW_MARGIN, battle_outcome_a

if TYPE_CHECKING:
    from backend.ai.models.az.model import ModularBattleNet
    from backend.sim.battle import Battle
    from backend.sim.factory import SimFactory

__all__ = [
    "NUM_ACTIONS",
    "ITEM_ACTION_IDX",
    "_EMPTY_PRIOR",
    "_SKILL_ACTIONS",
    "_SWITCH_ACTIONS",
    "_GATHER_ACTION",
    "_ITEM_ACTION",
    "_ITEM_VARIANT_ACTIONS",
    "_valid_from_mask",
    "_effective_skill_cost",
    "_can_pay_skill_cost",
    "get_valid_actions",
    "action_index_to_action",
    "_bench_to_team_index",
    "policy_select_idx",
    "_sample_weighted_idx",
    "_replacement_mask",
    "_choose_policy_replacement",
    "NetworkPolicyAgent",
    "FixedAgent",
    "MCTSNode",
    "_blend_leaf_value",
    "mcts_search",
    "_step_battle",
    "_PlayerSwappedAgent",
    "_OppFixedAgent",
]


class MCTSNode:
    __slots__ = (
        "visit_count", "total_value", "prior", "children", "valid_actions",
        "opp_policy",
    )

    def __init__(self, valid_actions: list[int], prior: np.ndarray):
        self.visit_count = 0
        self.total_value = 0.0
        self.prior = prior
        self.children: list[MCTSNode | None] = [None] * NUM_ACTIONS
        self.valid_actions = valid_actions
        self.opp_policy: np.ndarray | None = None

    @property
    def value(self) -> float:
        if self.visit_count == 0:
            return 0.0
        return self.total_value / self.visit_count

    @property
    def has_children(self) -> bool:
        return bool(self.valid_actions)


def _blend_leaf_value(
    net_value: float,
    extra_value: float | None,
    weight: float,
    scale: float,
) -> float:
    """把「效果感知附加估值」混进网络价值（weight=0 时与旧行为逐位一致）。"""
    if extra_value is None or weight <= 0.0:
        return float(net_value)
    extra = math.tanh(scale * float(extra_value))
    return (1.0 - weight) * float(net_value) + weight * extra


def mcts_search(
    battle: Battle,
    model: ModularBattleNet | None,
    factory: SimFactory,
    opponent_agent,
    num_simulations: int = 200,
    c_puct: float = 2.0,
    device: str = "cpu",
    root_noise: float = 0.25,
    *,
    max_turns: int = 100,
    perspective: str = "A",
    opp_greedy: bool = False,
    evaluator: PolicyValueEvaluator | None = None,
    root_state: np.ndarray | None = None,
    draw_margin: float = DEFAULT_DRAW_MARGIN,
    gamma: float = 1.0,
    tanh_k: float = 0.0,
    leaf_batch_size: int = 1,
    leaf_value_fn=None,
    leaf_value_weight: float = 0.0,
    leaf_value_scale: float = 0.5,
) -> np.ndarray:
    """从当前对战状态执行 MCTS，返回动作概率分布 (22,)。"""
    if perspective not in ("A", "B"):
        raise ValueError("perspective must be A or B")
    own_player = battle.player_a if perspective == "A" else battle.player_b
    other_player = battle.player_b if perspective == "A" else battle.player_a
    other_team = "B" if perspective == "A" else "A"
    value_sign = 1.0 if perspective == "A" else -1.0

    if evaluator is None:
        if model is None:
            raise ValueError("mcts_search 需要 model 或 evaluator")
        evaluator = TorchEvaluator(model, device)

    real_rng_state = random.getstate()
    prev_mcts_sim = getattr(battle, "_mcts_sim", False)
    prev_agents = (getattr(battle, "_agent_a", None), getattr(battle, "_agent_b", None))
    battle._mcts_sim = True
    try:
        player = own_player
        valid, mask = get_valid_actions(player, battle)
        if not valid:
            return mask / max(mask.sum(), 1.0)

        if root_state is None:
            root_state = encode_battle_state(battle, perspective=perspective)
        batch_eval = getattr(evaluator, "evaluate_batch", None)
        use_network_opponent = isinstance(opponent_agent, NetworkPolicyAgent)
        if use_network_opponent:
            opp_player = other_player
            opp_valid, opp_mask = get_valid_actions(opp_player, battle)
            _, prior = evaluator.evaluate(root_state, mask)
            root_opp_prior = (
                opponent_agent.evaluate_policy(encode_battle_state(battle, perspective=other_team), opp_mask)
                if opp_valid else None
            )
        else:
            _, prior = evaluator.evaluate(root_state, mask)
            root_opp_prior = None

        if root_noise > 0:
            noise = np.random.dirichlet([0.3] * len(valid))
            for i, a in enumerate(valid):
                prior[a] = (1 - root_noise) * prior[a] + root_noise * noise[i]

        root = MCTSNode(valid, prior)
        for a in valid:
            root.children[a] = MCTSNode([], _EMPTY_PRIOR)
        if use_network_opponent and opp_valid:
            if root_opp_prior is None:
                opp_state = encode_battle_state(battle, perspective=other_team)
                _, root_opp_prior = evaluator.evaluate(opp_state, opp_mask)
            root.opp_policy = root_opp_prior
        elif use_network_opponent:
            root.opp_policy = opp_mask / max(opp_mask.sum(), 1.0)

        own_policy = NetworkPolicyAgent(evaluator=evaluator, greedy=True)
        agent_a_proxy = _PlayerSwappedAgent(own_policy, own_player, team=perspective)
        fixed_b_proxy = _OppFixedAgent(_GATHER_ACTION, other_player, opponent_agent, team=other_team) if use_network_opponent else None

        use_extra_leaf_value = leaf_value_fn is not None and leaf_value_weight > 0.0
        batch_leaf_eval = leaf_batch_size > 1 and callable(batch_eval)
        if batch_leaf_eval:
            batch_size = max(1, int(leaf_batch_size))
            simulations_left = num_simulations
            pending_states: list[dict[str, np.ndarray]] = []
            pending_masks: list[np.ndarray] = []
            pending_opp_states: list[dict[str, np.ndarray]] = []
            pending_opp_masks: list[np.ndarray] = []
            pending_plan: list[float] = []
            pending_meta: list[tuple[MCTSNode, list[tuple[MCTSNode, int]], list[int], int, int | None]] = []

            while simulations_left > 0:
                pending_states.clear()
                pending_masks.clear()
                pending_opp_states.clear()
                pending_opp_masks.clear()
                pending_plan.clear()
                pending_meta.clear()

                while simulations_left > 0 and len(pending_meta) < batch_size:
                    simulations_left -= 1
                    saved = battle.save_mutable_state()
                    try:
                        node = root
                        path: list[tuple[MCTSNode, int]] = []
                        step_ok = True

                        while node.has_children:
                            best_a = -1
                            best_score = -1e9
                            sqrt_n = math.sqrt(node.visit_count + 1)
                            for a in node.valid_actions:
                                child = node.children[a]
                                if child is None:
                                    continue
                                q = child.value
                                u = c_puct * node.prior[a] * sqrt_n / (1 + child.visit_count)
                                if q + u > best_score:
                                    best_score = q + u
                                    best_a = a
                            if best_a < 0:
                                break
                            if battle.is_finished or own_player.active.is_fainted or battle.turn >= max_turns:
                                break
                            path.append((node, best_a))
                            node = node.children[best_a]
                            if not _step_battle(
                                battle, best_a, opponent_agent,
                                opp_policy=path[-1][0].opp_policy if use_network_opponent else None,
                                opp_greedy=opp_greedy,
                                agent_a_proxy=agent_a_proxy,
                                fixed_b_proxy=fixed_b_proxy,
                                perspective=perspective,
                            ):
                                step_ok = False
                                break

                        if not step_ok:
                            continue

                        sim_player = own_player
                        sim_valid, sim_mask = get_valid_actions(sim_player, battle)
                        if sim_valid and not battle.is_finished and battle.turn < max_turns:
                            leaf_state = encode_battle_state(battle, perspective=perspective)
                            leaf_idx = len(pending_states)
                            pending_states.append(leaf_state)
                            pending_masks.append(sim_mask)
                            if use_extra_leaf_value:
                                pending_plan.append(value_sign * float(leaf_value_fn(battle)))

                            opp_idx: int | None = None
                            if use_network_opponent:
                                opp_player = other_player
                                opp_valid, opp_mask = get_valid_actions(opp_player, battle)
                                if opp_valid:
                                    opp_idx = len(pending_opp_states)
                                    pending_opp_states.append(encode_battle_state(battle, perspective=other_team))
                                    pending_opp_masks.append(opp_mask)
                                else:
                                    node.opp_policy = opp_mask / max(opp_mask.sum(), 1.0)

                            for parent, _ in path:
                                parent.visit_count += 1
                            node.visit_count += 1
                            pending_meta.append((node, path, sim_valid, leaf_idx, opp_idx))
                        else:
                            leaf_value, _ = battle_outcome_a(
                                battle, max_turns, draw_margin=draw_margin,
                                gamma=gamma, tanh_k=tanh_k,
                            )
                            leaf_value *= value_sign
                            for parent, _ in reversed(path):
                                parent.visit_count += 1
                                parent.total_value += leaf_value
                            node.visit_count += 1
                            node.total_value += leaf_value
                    finally:
                        battle.restore_mutable_state(saved)

                if pending_states:
                    values, priors = batch_eval(pending_states, pending_masks)
                    opp_priors = (
                        opponent_agent.evaluate_policy_batch(pending_opp_states, pending_opp_masks)
                        if use_network_opponent and pending_opp_states else None
                    )
                    for node, path, sim_valid, leaf_idx, opp_idx in pending_meta:
                        leaf_value = _blend_leaf_value(
                            float(values[leaf_idx]),
                            pending_plan[leaf_idx] if use_extra_leaf_value else None,
                            leaf_value_weight,
                            leaf_value_scale,
                        )
                        node.valid_actions = sim_valid
                        node.prior = priors[leaf_idx]
                        if opp_idx is not None and opp_priors is not None:
                            node.opp_policy = opp_priors[opp_idx]
                        for a in sim_valid:
                            node.children[a] = MCTSNode([], _EMPTY_PRIOR)
                        for parent, _ in reversed(path):
                            parent.total_value += leaf_value
                        node.total_value += leaf_value

            num_simulations = 0

        for _ in range(num_simulations):
            saved = battle.save_mutable_state()
            try:
                node = root
                path: list[tuple[MCTSNode, int]] = []
                step_ok = True
                while node.has_children:
                    best_a = -1
                    best_score = -1e9
                    sqrt_n = math.sqrt(node.visit_count + 1)
                    for a in node.valid_actions:
                        child = node.children[a]
                        if child is None:
                            continue
                        q = child.value
                        u = c_puct * node.prior[a] * sqrt_n / (1 + child.visit_count)
                        if q + u > best_score:
                            best_score = q + u
                            best_a = a
                    if best_a < 0:
                        break
                    if battle.is_finished or own_player.active.is_fainted or battle.turn >= max_turns:
                        break
                    path.append((node, best_a))
                    node = node.children[best_a]
                    if not _step_battle(
                        battle, best_a, opponent_agent,
                        opp_policy=path[-1][0].opp_policy if use_network_opponent else None,
                        opp_greedy=opp_greedy,
                        agent_a_proxy=agent_a_proxy,
                        fixed_b_proxy=fixed_b_proxy,
                        perspective=perspective,
                    ):
                        step_ok = False
                        break

                if not step_ok:
                    continue

                sim_player = own_player
                sim_valid, sim_mask = get_valid_actions(sim_player, battle)

                if sim_valid and not battle.is_finished and battle.turn < max_turns:
                    leaf_state = encode_battle_state(battle, perspective=perspective)
                    if use_network_opponent:
                        opp_player = other_player
                        opp_valid, opp_mask = get_valid_actions(opp_player, battle)
                    if use_network_opponent and opp_valid:
                        opp_state = encode_battle_state(battle, perspective=other_team)
                        leaf_value, sim_prior = evaluator.evaluate(leaf_state, sim_mask)
                        node.opp_policy = opponent_agent.evaluate_policy(opp_state, opp_mask)
                    else:
                        leaf_value, sim_prior = evaluator.evaluate(leaf_state, sim_mask)
                    leaf_value = _blend_leaf_value(
                        leaf_value,
                        value_sign * leaf_value_fn(battle) if use_extra_leaf_value else None,
                        leaf_value_weight,
                        leaf_value_scale,
                    )
                    node.valid_actions = sim_valid
                    node.prior = sim_prior
                    if use_network_opponent and opp_valid and node.opp_policy is None:
                        opp_state = encode_battle_state(battle, perspective=other_team)
                        node.opp_policy = opponent_agent.evaluate_policy(opp_state, opp_mask)
                    elif use_network_opponent and not opp_valid:
                        node.opp_policy = opp_mask / max(opp_mask.sum(), 1.0)
                    for a in sim_valid:
                        node.children[a] = MCTSNode([], _EMPTY_PRIOR)
                else:
                    leaf_value, _ = battle_outcome_a(
                        battle, max_turns, draw_margin=draw_margin,
                        gamma=gamma, tanh_k=tanh_k,
                    )
                    leaf_value *= value_sign

                for parent, a in reversed(path):
                    parent.visit_count += 1
                    parent.total_value += leaf_value
                node.visit_count += 1
                node.total_value += leaf_value
            finally:
                battle.restore_mutable_state(saved)
    finally:
        random.setstate(real_rng_state)
        battle._mcts_sim = prev_mcts_sim
        battle._agent_a, battle._agent_b = prev_agents

    counts = np.zeros(NUM_ACTIONS, dtype=np.float32)
    for a in root.valid_actions:
        child = root.children[a]
        if child:
            counts[a] = float(child.visit_count)
    total = counts.sum()
    if total > 0:
        return counts / total
    return mask / max(mask.sum(), 1.0)


def _step_battle(
    battle: Battle, action_idx: int, opponent_agent,
    *, opp_policy: np.ndarray | None = None,
    opp_greedy: bool = False,
    agent_a_proxy=None,
    fixed_b_proxy=None,
    perspective: str = "A",
) -> bool:
    """Advance one real-coordinate turn using the search side's action."""
    own = battle.player_a if perspective == "A" else battle.player_b
    other = battle.player_b if perspective == "A" else battle.player_a
    other_team = "B" if perspective == "A" else "A"
    action = action_index_to_action(own, action_idx)
    if action is None:
        return False
    own_agent = agent_a_proxy or _PlayerSwappedAgent(opponent_agent, own, team=perspective)
    kwargs = {"fixed_action_a" if perspective == "A" else "fixed_action_b": action}
    if opp_policy is not None:
        opp_idx = policy_select_idx(opp_policy, temperature=0.0 if opp_greedy else 1.0)
        other_action = action_index_to_action(other, opp_idx) if opp_idx >= 0 else None
        other_action = other_action or _GATHER_ACTION
        other_agent = fixed_b_proxy or _OppFixedAgent(
            other_action, other, opponent_agent, team=other_team)
        other_agent._action = other_action
        kwargs["fixed_action_b" if perspective == "A" else "fixed_action_a"] = other_action
    else:
        other_agent = opponent_agent
    battle.execute_turn_headless(
        agent_a=own_agent if perspective == "A" else other_agent,
        agent_b=other_agent if perspective == "A" else own_agent,
        **kwargs,
    )
    return True
