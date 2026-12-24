"""backend/ai/training/az/learner.py — 训练循环、样本落盘与模型克隆。"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import torch
import torch.nn.functional as functional

from backend.ai.models.az.model import ModularBattleNet
from backend.ai.shared.outcome import DEFAULT_DRAW_MARGIN
from backend.ai.training.az.selfplay import _timestamp_print


def _value_classes(values: torch.Tensor, draw_margin: float) -> torch.Tensor:
    return (values > draw_margin).float() - (values < -draw_margin).float()


def _grouped_train_val_indices(
    game_ids: np.ndarray,
    val_split: float,
    rng=None,
) -> tuple[np.ndarray, np.ndarray]:
    """按完整对局随机切分训练/验证索引，避免同局状态跨集合泄漏。"""
    ids = np.asarray(game_ids, dtype=np.int64)
    if ids.ndim != 1 or len(ids) < 2:
        raise ValueError("按 game_id 切分至少需要两个样本")

    unique_games = np.unique(ids)
    if len(unique_games) < 2:
        raise ValueError("按 game_id 切分至少需要两局")

    random_source = np.random if rng is None else rng
    shuffled_games = random_source.permutation(unique_games)
    target_val_samples = max(1, int(len(ids) * val_split))
    val_games: list[int] = []
    val_samples = 0
    for game_id in shuffled_games[:-1]:
        val_games.append(int(game_id))
        val_samples += int(np.count_nonzero(ids == game_id))
        if val_samples >= target_val_samples:
            break

    val_mask = np.isin(ids, np.asarray(val_games, dtype=np.int64))
    train_indices = np.flatnonzero(~val_mask).astype(np.int64, copy=False)
    val_indices = np.flatnonzero(val_mask).astype(np.int64, copy=False)
    return train_indices, val_indices


def train_rl(
    model: ModularBattleNet,
    replay,
    epochs: int,
    batch_size: int,
    device: str,
    optimizer: torch.optim.Optimizer,
    scheduler: torch.optim.lr_scheduler.LRScheduler | None = None,
    val_split: float = 0.1,
    draw_margin: float = DEFAULT_DRAW_MARGIN,
    policy_loss_weight: float = 1.0,
    val_indices: np.ndarray | None = None,
    on_epoch=None,
    aux_loss_weight: float = 0.0,
    value_loss_mode: str = "mse",
    aux_loss: str = "bce",
) -> list[dict]:
    """训练双头网络：value loss (MSE/BCE) + policy loss (cross-entropy)。"""
    batch_size = max(1, int(batch_size))
    n = len(replay)
    if n < 2:
        print("  [train_rl] 样本不足，跳过训练")
        return []
    if val_indices is None:
        game_ids = getattr(replay, "game_id_buffer", np.arange(n, dtype=np.int64))
        try:
            train_indices, val_indices = _grouped_train_val_indices(game_ids, val_split)
        except ValueError as exc:
            print(f"  [train_rl] {exc}，跳过训练")
            return []
    else:
        val_indices = np.asarray(val_indices, dtype=np.int64)
        if val_indices.size == 0 or val_indices.size >= n:
            print("  [train_rl] 外部验证集为空或占满全部样本，跳过训练")
            return []
        train_indices = np.setdiff1d(np.arange(n, dtype=np.int64), val_indices)
        if len(train_indices) == 0:
            print("  [train_rl] 训练样本不足(全被划入验证集)，跳过训练")
            return []
    n_train = len(train_indices)
    n_val = len(val_indices)

    use_pin = device.startswith("cuda")
    obs_keys = tuple(replay.buffers.keys())

    def make_batch(indices: np.ndarray) -> dict[str, torch.Tensor]:
        batch: dict[str, torch.Tensor] = {
            key: torch.from_numpy(replay.buffers[key][indices])
            for key in obs_keys
        }
        batch["policy"] = torch.from_numpy(replay.policy_buffer[indices])
        batch["mask"] = torch.from_numpy(replay.mask_buffer[indices])
        batch["outcome"] = torch.from_numpy(replay.outcome_buffer[indices])
        if use_aux and replay.aux_buffer is not None:
            batch["aux"] = torch.from_numpy(replay.aux_buffer[indices])
        if getattr(replay, "obs_extra", None):
            for key, arr in replay.obs_extra.items():
                batch[key] = torch.from_numpy(arr[indices])
        if use_pin:
            batch = {key: value.pin_memory() for key, value in batch.items()}
        return batch

    def iter_batches(indices: np.ndarray):
        for start in range(0, len(indices), batch_size):
            yield make_batch(indices[start:start + batch_size])

    def move_batch(batch: dict[str, torch.Tensor]):
        xb = {
            k: v.to(device, non_blocking=use_pin)
            for k, v in batch.items()
            if k not in ("policy", "mask", "outcome", "aux")
        }
        pb = batch["policy"].to(device, non_blocking=use_pin)
        mb = batch["mask"].to(device, non_blocking=use_pin)
        vb = batch["outcome"].unsqueeze(1).to(device, non_blocking=use_pin)
        raw_aux = batch.get("aux")
        ab = None if raw_aux is None else raw_aux.to(device, non_blocking=use_pin)
        return xb, pb, mb, vb, ab

    use_aux = bool(getattr(model, "aux_heads", False)) and aux_loss_weight > 0 \
        and getattr(replay, "aux_buffer", None) is not None
    if getattr(model, "aux_heads", False) and not use_aux:
        print("  [train_rl] 模型开了辅助头，但数据/权重未就绪 → 本轮不计辅助损失")

    history: list[dict] = []
    model.to(device)

    for epoch in range(epochs):
        model.train()
        total_value_loss = 0.0
        total_policy_loss = 0.0
        total_aux_loss = 0.0
        aux_samples = 0

        shuffled_train_indices = np.random.permutation(train_indices).astype(np.int64, copy=False)
        for batch in iter_batches(shuffled_train_indices):
            xb, pb, mb, vb, ab = move_batch(batch)

            if use_aux:
                value, logits, aux_pred = model.forward_with_aux(xb)
            else:
                value, logits = model(xb)
                aux_pred = None
            nn = len(vb)
            if value_loss_mode == "bce":
                p = ((value + 1.0) * 0.5).clamp(1e-6, 1.0 - 1e-6)
                t = (vb + 1.0) * 0.5
                value_loss = functional.binary_cross_entropy(p, t)
            else:
                value_loss = functional.mse_loss(value, vb)
            pb_safe = pb * mb
            pb_sum = pb_safe.sum(dim=-1, keepdim=True).clamp(min=1e-8)
            pb_safe = pb_safe / pb_sum
            masked_logits = logits.masked_fill(mb < 0.5, -1e9)
            per_sample = -torch.sum(pb_safe * functional.log_softmax(masked_logits, dim=-1), dim=-1)
            policy_loss = per_sample.mean()
            loss = value_loss + policy_loss_weight * policy_loss
            aux_loss_val = None
            if use_aux and ab is not None and aux_pred is not None:
                if aux_loss == "ce":
                    aux_loss_val = functional.cross_entropy(aux_pred, ab.long(),
                                                   ignore_index=aux_pred.shape[1] - 1)
                else:
                    aux_loss_val = functional.binary_cross_entropy_with_logits(aux_pred, ab)
                loss = loss + aux_loss_weight * aux_loss_val

            optimizer.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(model.parameters(), max_norm=1.0)
            optimizer.step()

            total_value_loss += value_loss.item() * nn
            total_policy_loss += policy_loss.item() * nn
            if aux_loss_val is not None:
                total_aux_loss += aux_loss_val.item() * nn
                aux_samples += nn

        train_v_loss = total_value_loss / n_train
        train_p_loss = total_policy_loss / n_train
        train_aux_loss = total_aux_loss / aux_samples if aux_samples else 0.0

        model.eval()
        val_v_loss = 0.0
        val_p_loss = 0.0
        val_aux_loss = 0.0
        val_aux_samples = 0
        val_correct = 0.0
        val_top1_count = 0.0
        val_top3_count = 0.0
        val_entropy_sum = 0.0
        with torch.no_grad():
            for batch in iter_batches(val_indices):
                xv, pv, mv, vv, av = move_batch(batch)
                if use_aux:
                    val_v, val_logits, val_aux_pred = model.forward_with_aux(xv)
                else:
                    val_v, val_logits = model(xv)
                    val_aux_pred = None
                if use_aux and av is not None and val_aux_pred is not None:
                    if aux_loss == "ce":
                        val_aux_loss += functional.cross_entropy(
                            val_aux_pred, av.long(),
                            ignore_index=val_aux_pred.shape[1] - 1).item() * len(av)
                    else:
                        val_aux_loss += functional.binary_cross_entropy_with_logits(
                            val_aux_pred, av).item() * len(av)
                    val_aux_samples += len(av)
                if value_loss_mode == "bce":
                    vp = ((val_v + 1.0) * 0.5).clamp(1e-6, 1.0 - 1e-6)
                    vt = (vv + 1.0) * 0.5
                    val_v_loss += functional.binary_cross_entropy(vp, vt).item() * len(vv)
                else:
                    val_v_loss += functional.mse_loss(val_v, vv).item() * len(vv)
                pb_safe = pv * mv
                pb_sum = pb_safe.sum(dim=-1, keepdim=True).clamp(min=1e-8)
                pb_safe = pb_safe / pb_sum
                masked_logits = val_logits.masked_fill(mv < 0.5, -1e9)
                val_p_loss += -torch.sum(pb_safe * functional.log_softmax(masked_logits, dim=-1), dim=-1).sum().item()
                val_flat = val_v.squeeze(1)
                vv_flat = vv.squeeze(1)
                pred = _value_classes(val_flat, draw_margin)
                true = _value_classes(vv_flat, draw_margin)
                val_correct += (pred == true).float().sum().item()
                probs = functional.softmax(masked_logits, dim=-1)
                target_best = torch.argmax(pb_safe, dim=-1)
                _, top1 = torch.topk(masked_logits, 1, dim=-1)
                val_top1_count += (top1.squeeze(1) == target_best).float().sum().item()
                _, top3 = torch.topk(masked_logits, min(3, masked_logits.size(-1)), dim=-1)
                val_top3_count += top3.eq(target_best.unsqueeze(1)).any(dim=1).float().sum().item()
                log_probs = functional.log_softmax(masked_logits, dim=-1)
                val_entropy_sum += -torch.sum(probs * log_probs, dim=-1).sum().item()
        val_v_loss /= n_val
        val_p_loss /= n_val
        val_aux_loss = val_aux_loss / val_aux_samples if val_aux_samples else 0.0
        val_acc = val_correct / n_val
        val_policy_top1 = val_top1_count / n_val
        val_policy_top3 = val_top3_count / n_val
        val_policy_entropy = val_entropy_sum / n_val

        if scheduler is not None:
            scheduler.step()

        history.append({
            "epoch": epoch + 1,
            "train_v_loss": train_v_loss,
            "train_p_loss": train_p_loss,
            "train_aux_loss": train_aux_loss,
            "val_v_loss": val_v_loss,
            "val_p_loss": val_p_loss,
            "val_aux_loss": val_aux_loss,
            "val_acc": val_acc,
            "val_policy_top1": val_policy_top1,
            "val_policy_top3": val_policy_top3,
            "val_policy_entropy": val_policy_entropy,
        })

        if on_epoch is not None:
            on_epoch(history[-1], model)

        if (epoch + 1) % 5 == 0 or epoch == 0:
            current_lr = scheduler.get_last_lr()[0] if scheduler is not None else optimizer.param_groups[0]["lr"]
            aux_msg = (f"aux={train_aux_loss:.4f}/{val_aux_loss:.4f}  " if use_aux else "")
            _timestamp_print(f"  Epoch {epoch + 1:3d}/{epochs}  "
                  f"v_loss={train_v_loss:.4f}/{val_v_loss:.4f}  "
                  f"p_loss={train_p_loss:.4f}/{val_p_loss:.4f}  "
                  f"{aux_msg}"
                  f"val_acc={val_acc:.3f}  p_top1={val_policy_top1:.3f}  H={val_policy_entropy:.2f}  "
                  f"lr={current_lr:.2e}")

    return history


def _clone_model(model, device: str):
    """深拷贝 ModularBattleNet。"""
    clone = ModularBattleNet(
        trunk_dim=model.trunk_dim,
        num_blocks=model.num_blocks,
        dropout=model.dropout_val,
        vocab_size=model.vocab_size,
        ast_max_len=model.ast_max_len,
        with_attention=model.with_attention,
        slot_pool=getattr(model, "slot_pool", False),
        aux_heads=getattr(model, "aux_heads", False),
        aux_dim=getattr(model, "aux_dim", 12),
        history=getattr(model, "history", 0),
    )
    clone.load_state_dict(model.state_dict())
    clone.to(device)
    clone.eval()
    return clone


def _round_samples_path(checkpoints_dir: str, iteration: int) -> str:
    """本轮样本的落盘路径（离线复训的入口）。"""
    return f"{checkpoints_dir}/samples/round{iteration}.npz"


def _dump_round_samples(
    checkpoints_dir: str,
    iteration: int,
    states: list[dict[str, np.ndarray]],
    policies: np.ndarray,
    masks: np.ndarray,
    outcomes: np.ndarray,
    game_ids: np.ndarray | None,
    **meta,
) -> None:
    """把一轮自我博弈的样本写成 npz（+ sidecar JSON），供 `bc_pretrain --data` 离线复训。"""
    from backend.ai.training.replay_buffer import _OBS_KEYS

    out = Path(_round_samples_path(checkpoints_dir, iteration))
    out.parent.mkdir(parents=True, exist_ok=True)

    n = len(outcomes)
    arrays: dict[str, np.ndarray] = {}
    for key in _OBS_KEYS:
        arrays[key] = np.stack([s[key] for s in states[:n]], axis=0)
    arrays["mask"] = np.asarray(masks[:n], dtype=np.float32)
    arrays["outcome"] = np.asarray(outcomes[:n], dtype=np.float32)
    arrays["policy"] = np.asarray(policies[:n], dtype=np.float32)
    arrays["action"] = arrays["policy"].argmax(axis=1).astype(np.int64)
    arrays["game_id"] = (np.arange(n, dtype=np.int64) if game_ids is None
                         else np.asarray(game_ids[:n], dtype=np.int64))
    arrays["is_meta"] = np.zeros(n, dtype=np.int8)
    arrays["team_id"] = np.zeros(n, dtype=np.int64)
    np.savez(out, **arrays)

    sidecar = out.with_suffix(".json")
    sidecar.write_text(json.dumps(
        {"round": int(iteration), "samples": int(n), **{k: v for k, v in meta.items()},
         "state_semantics": "side-aware-marks-v2"},
        ensure_ascii=False, indent=1), encoding="utf-8")
