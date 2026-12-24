"""backend/ai/models — 按模型世代清晰隔离的神经网络与状态编码。

  az/     AlphaZero / MCTS 世代（encoder / model / vocab）
  spire/  Spire PPO 世代（spire_encoder / spire_model / spire_vec_server）
"""

from __future__ import annotations

__all__ = ["az", "spire"]
