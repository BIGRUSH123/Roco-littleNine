"""backend/ai/contracts.py — 统一 AI 抽象契约（零 torch / 零循环依赖）。

设计目标：
  - 统一规则 AI（heuristic）、策略网络（AZ / PPO）与搜索 AI（MCTS）的调用协议；
  - 顶层仅依赖标准库与 TYPE_CHECKING，确保 Windows multiprocessing.spawn 安全。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol, TypeAlias, runtime_checkable

if TYPE_CHECKING:
    import numpy as np

    from backend.sim.action import Action
    from backend.sim.battle import Battle

# 动作合法性掩码：float32 一维数组（1.0=合法，0.0=非法），长度与对应动作空间一致。
ActionMask: TypeAlias = Any

# AlphaZero / MCTS / Spire 统一动作空间大小
# （技能0-9 + 换宠10-14 + 聚能15 + 愿力16 + 首领形态17-21 + 技能分支1 22-31 + 聚能分支1 32）
AZ_NUM_ACTIONS = 33


@runtime_checkable
class AgentProtocol(Protocol):
    """所有对战 Agent 的统一协议（规则 / 神经 / 搜索共用）。"""

    team: str

    def choose_lead(self, battle: Battle) -> int:
        """选择首发精灵索引。"""
        ...

    def choose_action(self, battle: Battle) -> Action:
        """选择当前回合动作。"""
        ...

    def choose_replacement(self, battle: Battle) -> int:
        """阵亡后选择替补精灵索引。"""
        ...


@runtime_checkable
class EvaluatorProtocol(Protocol):
    """策略/价值网络单步推理协议：state (dict) + mask -> (value, probs)。"""

    def evaluate(
        self,
        state: dict[str, Any],
        mask: np.ndarray,
    ) -> tuple[float, np.ndarray]:
        ...


@runtime_checkable
class BatchedEvaluatorProtocol(EvaluatorProtocol, Protocol):
    """支持批量前向推理的评估器协议。"""

    def evaluate_batch(
        self,
        states: list[dict[str, Any]],
        masks: list[np.ndarray] | np.ndarray,
    ) -> tuple[np.ndarray, np.ndarray]:
        ...


@runtime_checkable
class PolicyAgentProtocol(AgentProtocol, Protocol):
    """可直接输出掩码后策略分布的轻量 Agent 协议。"""

    def evaluate_policy(
        self,
        state: dict[str, Any],
        mask: np.ndarray,
    ) -> np.ndarray:
        ...


__all__ = [
    "AZ_NUM_ACTIONS",
    "ActionMask",
    "AgentProtocol",
    "BatchedEvaluatorProtocol",
    "EvaluatorProtocol",
    "PolicyAgentProtocol",
]
