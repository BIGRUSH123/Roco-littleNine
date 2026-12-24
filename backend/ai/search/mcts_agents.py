"""backend/ai/search/mcts_agents.py — MCTS 内部策略代理与动作包装器。"""

from __future__ import annotations

import numpy as np

from backend.ai.models.az.encoder import encode_battle_state
from backend.ai.search.evaluator import PolicyValueEvaluator, TorchEvaluator
from backend.ai.search.mcts_actions import (
    _GATHER_ACTION,
    _SWITCH_ACTIONS,
    _bench_to_team_index,
    _replacement_mask,
    action_index_to_action,
    get_valid_actions,
    policy_select_idx,
)
from backend.sim.action import Action


def _choose_policy_replacement(
    battle,
    player,
    evaluator: PolicyValueEvaluator,
    *,
    perspective: str,
    temperature: float = 0.0,
    greedy: bool = True,
) -> int:
    alive, mask = _replacement_mask(player)
    if not alive:
        return -1

    state = encode_battle_state(battle, perspective=perspective)
    _, probs = evaluator.evaluate(state, mask)
    action_idx = policy_select_idx(probs, temperature=temperature, greedy=greedy)
    if 10 <= action_idx < 15:
        team_idx = _bench_to_team_index(player, action_idx - 10)
        if team_idx is not None and team_idx in alive:
            return team_idx

    best_idx = -1
    best_score = -1.0
    bench_slot = 0
    for i, s in enumerate(player.team):
        if i == player.active_index:
            continue
        if bench_slot < 5:
            if not s.is_fainted and probs[10 + bench_slot] > best_score:
                best_score = float(probs[10 + bench_slot])
                best_idx = i
            bench_slot += 1
    return best_idx if best_idx >= 0 else alive[0]


class NetworkPolicyAgent:
    """用网络策略头（无搜索）为 battle.player_b 选动作的轻量 agent。"""

    team = "B"

    def __init__(
        self,
        model=None,
        device: str = "cpu",
        temperature: float = 1.0,
        greedy: bool = False,
        evaluator: PolicyValueEvaluator | None = None,
    ):
        if evaluator is None:
            if model is None:
                raise ValueError("NetworkPolicyAgent 需要 model 或 evaluator")
            evaluator = TorchEvaluator(model, device)
        self._evaluator = evaluator
        self._temperature = temperature
        self._greedy = greedy

    def _decide(self, battle) -> int | None:
        player = battle.player_b
        valid, mask = get_valid_actions(player, battle)
        if not valid:
            return None
        p = self.evaluate_policy(encode_battle_state(battle, perspective="B"), mask)
        return policy_select_idx(p, self._temperature, self._greedy)

    def evaluate_policy(self, state: dict[str, np.ndarray], mask: np.ndarray) -> np.ndarray:
        _, p = self._evaluator.evaluate(state, mask)
        return p

    def evaluate_policy_batch(
        self,
        states: list[dict[str, np.ndarray]],
        masks: list[np.ndarray] | np.ndarray,
    ) -> np.ndarray:
        batch_eval = getattr(self._evaluator, "evaluate_batch", None)
        if callable(batch_eval):
            _, priors = batch_eval(states, masks)
            return priors
        mask_list = masks if isinstance(masks, list) else list(masks)
        return np.stack(
            [self.evaluate_policy(state, mask) for state, mask in zip(states, mask_list, strict=False)],
            axis=0,
        )

    def choose_action(self, battle):
        idx = self._decide(battle)
        if idx is None:
            player = battle.player_b
            rep = player.find_replacement() if hasattr(player, "find_replacement") else None
            if rep is not None:
                return _SWITCH_ACTIONS[rep]
            return _GATHER_ACTION
        action = action_index_to_action(battle.player_b, idx)
        return action if action is not None else _GATHER_ACTION

    def choose_lead(self, battle) -> int:
        player = battle.player_b
        alive = [i for i, s in enumerate(player.team) if not s.is_fainted]
        return alive[0] if alive else 0

    def choose_replacement(self, battle) -> int:
        player = battle.player_b
        return _choose_policy_replacement(
            battle,
            player,
            self._evaluator,
            perspective="B",
            temperature=self._temperature,
            greedy=self._greedy,
        )

    def on_game_end(self, winner: str) -> None:
        pass


class FixedAgent:
    """包装器：choose_action 返回预定动作，其余委托给真实 agent。"""

    __slots__ = ("_action", "_real")

    def __init__(self, action: Action, real_agent):
        self._action = action
        self._real = real_agent

    def choose_action(self, battle) -> Action:
        return self._action

    def choose_lead(self, battle) -> int:
        return self._real.choose_lead(battle)

    def choose_replacement(self, battle) -> int:
        return self._real.choose_replacement(battle)

    def on_game_end(self, winner: str) -> None:
        self._real.on_game_end(winner)

    @property
    def team(self) -> str:
        return self._real.team

    @property
    def player(self):
        return self._real.player


class _PlayerSwappedAgent:
    """搜索方替补代理；保留真实队标，使用搜索方自己的策略网络。"""

    __slots__ = ("_source", "player", "team")

    def __init__(self, source, player, team="A"):
        self._source = source
        self.player = player
        self.team = team

    def choose_lead(self, battle) -> int:
        alive = [i for i, s in enumerate(self.player.team) if not s.is_fainted]
        return alive[0] if alive else 0

    def choose_replacement(self, battle) -> int:
        if isinstance(self._source, NetworkPolicyAgent):
            return _choose_policy_replacement(
                battle,
                self.player,
                self._source._evaluator,
                perspective=self.team,
                temperature=self._source._temperature,
                greedy=self._source._greedy,
            )
        alive = [i for i, s in enumerate(self.player.team)
                 if not s.is_fainted and i != self.player.active_index]
        return alive[0] if alive else -1

    def on_game_end(self, winner: str) -> None:
        pass


class _OppFixedAgent:
    """对手 FixedAgent：choose_action 返回预定动作，其余委托给 player 自身。"""

    __slots__ = ("_action", "_source", "player", "team")

    def __init__(self, action, player, source=None, team="B"):
        self._action = action
        self._source = source
        self.player = player
        self.team = team

    def choose_action(self, battle):
        return self._action

    def choose_lead(self, battle) -> int:
        alive = [i for i, s in enumerate(self.player.team) if not s.is_fainted]
        return alive[0] if alive else 0

    def choose_replacement(self, battle) -> int:
        if isinstance(self._source, NetworkPolicyAgent):
            return _choose_policy_replacement(
                battle,
                self.player,
                self._source._evaluator,
                perspective=self.team,
                temperature=self._source._temperature,
                greedy=self._source._greedy,
            )
        alive = [i for i, s in enumerate(self.player.team)
                 if not s.is_fainted and i != self.player.active_index]
        return alive[0] if alive else -1

    def on_game_end(self, winner: str) -> None:
        pass
