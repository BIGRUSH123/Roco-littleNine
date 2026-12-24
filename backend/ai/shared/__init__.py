"""backend/ai/shared — 跨范式共享基础工具（零 torch 依赖）。

包含：
  outcome.py      胜负判定、平局口径与回合衰减
  eval_stats.py   配对评估统计与 Hoeffding 置信区间
  determinism.py  PYTHONHASHSEED=0 与可复现启动前提
  history.py      回合历史特征构造
  aux_targets.py  辅助训练目标构造
  console.py      跨平台安全控制台输出
"""

from __future__ import annotations

__all__ = [
    "outcome",
    "eval_stats",
    "determinism",
    "history",
    "aux_targets",
    "console",
]
