"""backend/ai/training/ppo/core.py — Spire PPO 损失、更新、EMA、PFSP 与配对评估。"""

from __future__ import annotations

import hashlib
import json
import random
from collections import Counter
from dataclasses import asdict

import numpy as np
import torch
from torch.nn import functional as fn

from backend.ai.models.spire.spire_encoder import SHORT_HORIZON_DIM
from backend.ai.models.spire.spire_model import SpireBattleNet, hl_gauss_loss
from backend.ai.training.ppo.agents import recompute_batch_gae_with_values
from backend.ai.training.ppo.workers import _collect_batch


def _pair_values(rows: list[dict]) -> tuple[list[int], np.ndarray]:
    groups: dict[int, dict[str, float]] = {}
    for row in rows:
        pair, side = row["pair"], row["side"]
        if side not in ("A", "B") or side in groups.setdefault(pair, {}):
            raise ValueError("Duplicate or invalid pair side")
        groups[pair][side] = float(row["score"])
    if not groups or any(set(sides) != {"A", "B"} for sides in groups.values()):
        raise ValueError("Incomplete pair evaluation")
    keys = sorted(groups)
    return keys, np.array([(groups[k]["A"] + groups[k]["B"]) / 2.0 for k in keys])


def paired_summary(rows: list[dict], baseline: list[dict] | None = None) -> dict:
    keys, scores = _pair_values(rows)
    rng = np.random.default_rng(49027)
    samples = rng.integers(0, len(scores), size=(4096, len(scores)))
    ci = np.quantile(scores[samples].mean(1), [0.025, 0.975]).tolist()
    result = {
        "games": len(rows),
        "pairs": len(scores),
        "score": float(scores.mean()),
        "ci95": ci,
        "wins": sum(r["score"] == 1 for r in rows),
        "draws": sum(r["score"] == 0.5 for r in rows),
        "losses": sum(r["score"] == 0 for r in rows),
        "reasons": dict(Counter(r["reason"] for r in rows)),
    }
    if baseline is not None:
        base_keys, base_scores = _pair_values(baseline)
        if keys != base_keys:
            raise ValueError("Baseline pair IDs do not match")
        lookup = {(r["pair"], r["side"]): r for r in baseline}
        for row in rows:
            old = lookup[row["pair"], row["side"]]
            if any(row.get(k) != old.get(k) for k in ("roster_seed", "battle_seed", "policy_seed", "lineup_hash")):
                raise ValueError("Baseline pair conditions do not match")
        differences = scores - base_scores
        result["delta"] = float(differences.mean())
        result["delta_ci95"] = np.quantile(differences[samples].mean(1), [0.025, 0.975]).tolist()
    return result


def spire_ppo_loss(
    logits: torch.Tensor,
    values: torch.Tensor,
    win_logits: torch.Tensor,
    mask: torch.Tensor,
    actions: torch.Tensor,
    old_logp: torch.Tensor,
    advantages: torch.Tensor,
    returns: torch.Tensor,
    win_targets: torch.Tensor,
    *,
    clip: float = 0.2,
    value_coef: float = 0.5,
    entropy_coef: float = 0.015,
    win_aux_coef: float = 0.25,
    win_valid: torch.Tensor | None = None,
    value_logits: torch.Tensor | None = None,
    value_bin_edges: torch.Tensor | None = None,
    value_sigma: float | None = None,
    opp_logits: torch.Tensor | None = None,
    opp_targets: torch.Tensor | None = None,
    opp_aux_coef: float = 0.2,
    short_horizon_pred: torch.Tensor | None = None,
    short_horizon_targets: torch.Tensor | None = None,
    short_horizon_valid: torch.Tensor | None = None,
    short_horizon_coef: float = 0.50,
    turns_left_logits: torch.Tensor | None = None,
    turns_left_targets: torch.Tensor | None = None,
    turns_left_coef: float = 0.04,
) -> tuple[torch.Tensor, dict[str, float]]:
    if torch.any(mask.sum(-1) <= 0) or torch.any(mask.gather(1, actions[:, None]) <= 0):
        raise ValueError("PPO batch contains illegal actions or empty legal masks")
    logp = fn.log_softmax(logits.masked_fill(mask < 0.5, -1e9), dim=-1)
    probs = logp.exp() * mask
    selected = logp.gather(1, actions[:, None]).squeeze(1)
    log_ratio = selected - old_logp
    ratio = log_ratio.exp()

    surr1 = ratio * advantages
    surr2 = ratio.clamp(1.0 - clip, 1.0 + clip) * advantages
    actor_loss = -torch.minimum(surr1, surr2).mean()

    if value_logits is not None and value_logits.shape[-1] > 1:
        if value_bin_edges is None or value_sigma is None:
            raise ValueError("Distributional value_logits requires value_bin_edges and value_sigma")
        value_loss = hl_gauss_loss(
            value_logits, returns, value_bin_edges, value_sigma, apply_symlog=True
        )
    else:
        value_loss = fn.smooth_l1_loss(values.reshape(-1), returns, beta=0.5)
    win_logits_flat = win_logits.reshape(-1)
    if win_valid is not None:
        valid_w = win_valid.bool().reshape(-1)
        if bool(valid_w.any()):
            win_loss = fn.binary_cross_entropy_with_logits(win_logits_flat[valid_w], win_targets[valid_w])
        else:
            win_loss = logits.new_zeros(())
    else:
        valid_w = None
        win_loss = fn.binary_cross_entropy_with_logits(win_logits_flat, win_targets)
    entropy = -(probs * logp.clamp(min=-1e4)).sum(-1).mean()

    opp_loss = logits.new_zeros(())
    opp_acc = 0.0
    if opp_logits is not None and opp_targets is not None and opp_aux_coef > 0.0:
        n_opp = opp_logits.shape[-1]
        opp_t = opp_targets.long().reshape(-1)
        safe_t = opp_t.clamp(0, n_opp - 1)
        opp_f = opp_logits.float()
        t_logit = opp_f.gather(1, safe_t.unsqueeze(1)).squeeze(1)
        valid_opp = (opp_t >= 0) & (opp_t < n_opp) & (t_logit > -1e8)
        if bool(valid_opp.any()):
            opp_loss = fn.cross_entropy(opp_f[valid_opp], opp_t[valid_opp])
            with torch.no_grad():
                opp_acc = float(
                    (opp_f[valid_opp].argmax(dim=-1) == opp_t[valid_opp]).float().mean().item()
                )

    sh_loss = logits.new_zeros(())
    sh_mae = 0.0
    if (
        short_horizon_pred is not None
        and short_horizon_targets is not None
        and short_horizon_coef > 0.0
    ):
        sh_p = short_horizon_pred.float()
        sh_t = short_horizon_targets.float()
        if short_horizon_valid is not None:
            v_sh = short_horizon_valid.bool().reshape(-1)
            if bool(v_sh.any()):
                sh_p = sh_p[v_sh]
                sh_t = sh_t[v_sh]
                # 跨 8 维变化量求和、跨样本取均值，避免 1/8 均值稀释导致主干梯度过弱
                sh_loss = fn.smooth_l1_loss(sh_p, sh_t, beta=0.25, reduction="none").sum(dim=-1).mean()
                with torch.no_grad():
                    sh_mae = float((sh_p - sh_t).abs().mean().item())
        else:
            sh_loss = fn.smooth_l1_loss(sh_p, sh_t, beta=0.25, reduction="none").sum(dim=-1).mean()
            with torch.no_grad():
                sh_mae = float((sh_p - sh_t).abs().mean().item())

    tl_loss = logits.new_zeros(())
    tl_acc = 0.0
    if (
        turns_left_logits is not None
        and turns_left_targets is not None
        and turns_left_coef > 0.0
    ):
        n_tl = turns_left_logits.shape[-1]
        tl_t = turns_left_targets.long().reshape(-1)
        valid_tl = (tl_t >= 0) & (tl_t < n_tl)
        if bool(valid_tl.any()):
            tl_f = turns_left_logits.float()[valid_tl]
            tl_loss = fn.cross_entropy(tl_f, tl_t[valid_tl])
            with torch.no_grad():
                tl_acc = float((tl_f.argmax(dim=-1) == tl_t[valid_tl]).float().mean().item())

    loss = (
        actor_loss
        + value_coef * value_loss
        + win_aux_coef * win_loss
        + opp_aux_coef * opp_loss
        + short_horizon_coef * sh_loss
        + turns_left_coef * tl_loss
        - entropy_coef * entropy
    )
    if not torch.isfinite(loss):
        raise ValueError("Nonfinite SpirePPO loss")

    with torch.no_grad():
        approx_kl = ((ratio - 1.0) - log_ratio).mean().item()
        clip_frac = ((ratio - 1.0).abs() > clip).float().mean().item()
        if valid_w is not None:
            win_acc = (
                ((win_logits_flat[valid_w] > 0) == (win_targets[valid_w] > 0.5)).float().mean().item()
                if bool(valid_w.any())
                else 0.0
            )
        else:
            win_acc = ((win_logits_flat > 0) == (win_targets > 0.5)).float().mean().item()
        v_flat = values.reshape(-1).float()
        r_flat = returns.float()
        err = r_flat - v_flat
        value_mae = err.abs().mean().item()
        value_rmse = err.pow(2).mean().sqrt().item()
        ret_var = r_flat.var(unbiased=False)
        explained_var = (
            float((1.0 - err.var(unbiased=False) / ret_var.clamp_min(1e-6)).clamp(-5.0, 1.0).item())
            if float(ret_var.item()) > 1e-6
            else 0.0
        )
    metrics = {
        "actor_loss": float(actor_loss.detach()),
        "value_loss": float(value_loss.detach()),
        "value_mae": float(value_mae),
        "value_rmse": float(value_rmse),
        "explained_var": float(explained_var),
        "win_loss": float(win_loss.detach()),
        "win_acc": float(win_acc),
        "opp_loss": float(opp_loss.detach()),
        "opp_acc": float(opp_acc),
        "sh_loss": float(sh_loss.detach()),
        "sh_mae": float(sh_mae),
        "tl_loss": float(tl_loss.detach()),
        "tl_acc": float(tl_acc),
        "entropy": float(entropy.detach()),
        "approx_kl": float(approx_kl),
        "clip_fraction": float(clip_frac),
    }
    return loss, metrics


def ppo_update(
    model: SpireBattleNet,
    optimizer: torch.optim.Optimizer,
    records: list[dict],
    *,
    device: str,
    epochs: int,
    batch_size: int,
    clip: float = 0.2,
    value_coef: float = 0.5,
    entropy_coef: float = 0.015,
    win_aux_coef: float = 0.25,
    opp_aux_coef: float = 0.2,
    short_horizon_coef: float = 0.50,
    turns_left_coef: float = 0.04,
    target_kl: float = 0.05,
    max_grad_norm: float = 0.5,
    use_bf16: bool = False,
) -> dict[str, float]:
    if not records:
        raise ValueError("Empty rollout records")

    keys = list(records[0]["state"].keys())
    states = {k: torch.from_numpy(np.stack([r["state"][k] for r in records])) for k in keys}
    masks = torch.from_numpy(np.stack([r["mask"] for r in records]))
    actions = torch.tensor([r["action"] for r in records], dtype=torch.long)
    old_logp = torch.tensor([r["old_logp"] for r in records], dtype=torch.float32)
    returns = torch.tensor([r["return"] for r in records], dtype=torch.float32)
    win_targets = torch.tensor([r["win_target"] for r in records], dtype=torch.float32)
    win_valid = torch.tensor([bool(r.get("win_valid", True)) for r in records], dtype=torch.bool)
    opp_targets = torch.tensor([int(r.get("opp_action", -1)) for r in records], dtype=torch.long)
    _zero_sh = np.zeros(SHORT_HORIZON_DIM, dtype=np.float32)
    sh_targets = torch.from_numpy(
        np.stack(
            [
                np.asarray(r["short_horizon_target"], dtype=np.float32)
                if r.get("short_horizon_target") is not None
                else _zero_sh
                for r in records
            ]
        )
    )
    sh_valid = torch.tensor(
        [
            bool(r.get("short_horizon_valid", r.get("short_horizon_target") is not None))
            for r in records
        ],
        dtype=torch.bool,
    )
    tl_targets = torch.tensor(
        [int(r.get("turns_left_bucket", -1)) for r in records], dtype=torch.long
    )
    advantages = torch.tensor([r["advantage"] for r in records], dtype=torch.float32)
    advantages = (advantages - advantages.mean()) / advantages.std(unbiased=False).clamp_min(1e-6)

    model.eval()
    amp_on = bool(use_bf16 and device.startswith("cuda") and torch.cuda.is_bf16_supported())
    metrics_list: list[dict[str, float]] = []
    stopped = False
    n = len(records)

    for _ in range(epochs):
        perm = torch.randperm(n)
        for ids in perm.split(batch_size):
            if len(ids) < 2 and n >= 2:
                continue
            x = {k: v[ids].to(device, non_blocking=True) for k, v in states.items()}
            m = masks[ids].to(device, non_blocking=True)
            with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=amp_on):
                aux_out = model.forward_train_aux(x)
            value = aux_out["value"]
            value_logits = aux_out["value_logits"]
            logits = aux_out["policy_logits"]
            win_logit = aux_out["win_logit"]
            opp_logit = aux_out["opp_logits"]
            sh_pred = aux_out["short_horizon"]
            tl_logit = aux_out["turns_left_logits"]
            assert (
                value is not None
                and value_logits is not None
                and logits is not None
                and win_logit is not None
            )
            dist_v = model.is_distributional_value
            loss, metric = spire_ppo_loss(
                logits.float(),
                value.float(),
                win_logit.float(),
                m,
                actions[ids].to(device, non_blocking=True),
                old_logp[ids].to(device, non_blocking=True),
                advantages[ids].to(device, non_blocking=True),
                returns[ids].to(device, non_blocking=True),
                win_targets[ids].to(device, non_blocking=True),
                clip=clip,
                value_coef=value_coef,
                entropy_coef=entropy_coef,
                win_aux_coef=win_aux_coef,
                win_valid=win_valid[ids].to(device, non_blocking=True),
                value_logits=value_logits.float() if dist_v else None,
                value_bin_edges=model._value_bin_edges if dist_v else None,
                value_sigma=model.value_sigma if dist_v else None,
                opp_logits=opp_logit.float() if opp_logit is not None else None,
                opp_targets=opp_targets[ids].to(device, non_blocking=True) if opp_logit is not None else None,
                opp_aux_coef=opp_aux_coef,
                short_horizon_pred=sh_pred.float() if sh_pred is not None else None,
                short_horizon_targets=sh_targets[ids].to(device, non_blocking=True) if sh_pred is not None else None,
                short_horizon_valid=sh_valid[ids].to(device, non_blocking=True) if sh_pred is not None else None,
                short_horizon_coef=short_horizon_coef,
                turns_left_logits=tl_logit.float() if tl_logit is not None else None,
                turns_left_targets=tl_targets[ids].to(device, non_blocking=True) if tl_logit is not None else None,
                turns_left_coef=turns_left_coef,
            )
            if target_kl > 0 and metric["approx_kl"] > target_kl:
                stopped = True
                break
            optimizer.zero_grad(set_to_none=True)
            loss.backward()
            grad_norm = torch.nn.utils.clip_grad_norm_(model.parameters(), max_grad_norm)
            optimizer.step()
            metric["grad_norm"] = float(grad_norm)
            metrics_list.append(metric)
        if stopped:
            break

    summary: dict[str, float] = (
        {k: float(np.mean([m[k] for m in metrics_list])) for k in metrics_list[0]}
        if metrics_list
        else {}
    )
    summary["samples"] = float(n)
    summary["optimizer_steps"] = float(len(metrics_list))
    summary["kl_stopped"] = float(1.0 if stopped else 0.0)
    return summary


@torch.no_grad()
def asymmetric_critic_recompute_gae(
    critic_model: SpireBattleNet,
    records: list[dict],
    *,
    device: str,
    batch_size: int = 512,
    gamma: float = 0.99,
    gae_lambda: float = 0.95,
    pbrs_scale: float = 1.0,
    switch_ping_pong_penalty: float = 0.0,
    switch_streak_penalty: float | None = None,
    switch_penalty_cap: float = 0.5,
    use_bf16: bool = False,
) -> None:
    """用特权全信息 Critic 估值重算本批轨迹的 GAE 优势与回报（CTDE / Asymmetric Actor-Critic）。"""
    if not records or "full_state" not in records[0]:
        return
    keys = list(records[0]["full_state"].keys())
    full_states = {k: torch.from_numpy(np.stack([r["full_state"][k] for r in records])) for k in keys}
    n = len(records)
    critic_model.eval()
    amp_on = bool(use_bf16 and device.startswith("cuda") and torch.cuda.is_bf16_supported())
    vals_chunks: list[np.ndarray] = []
    with torch.inference_mode():
        for start in range(0, n, max(1, batch_size)):
            end = min(n, start + max(1, batch_size))
            x = {k: v[start:end].to(device, non_blocking=True) for k, v in full_states.items()}
            with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=amp_on):
                v, _, _ = critic_model.forward_full(x)
            vals_chunks.append(v.float().reshape(-1).cpu().numpy())
    new_values = np.concatenate(vals_chunks, axis=0)

    bootstrap_values: dict[int, float] = {}
    trunc_indices = [
        idx
        for idx, rec in enumerate(records)
        if rec.get("done") and rec.get("truncated") and rec.get("final_full_state") is not None
    ]
    if trunc_indices:
        final_states = {
            k: torch.from_numpy(np.stack([records[idx]["final_full_state"][k] for idx in trunc_indices]))
            for k in keys
        }
        boot_chunks: list[np.ndarray] = []
        with torch.inference_mode():
            for start in range(0, len(trunc_indices), max(1, batch_size)):
                end = min(len(trunc_indices), start + max(1, batch_size))
                x = {k: v[start:end].to(device, non_blocking=True) for k, v in final_states.items()}
                with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=amp_on):
                    v, _, _ = critic_model.forward_full(x)
                boot_chunks.append(v.float().reshape(-1).cpu().numpy())
        boot_arr = np.concatenate(boot_chunks, axis=0)
        for idx, bv in zip(trunc_indices, boot_arr, strict=True):
            bootstrap_values[idx] = float(bv)

    recompute_batch_gae_with_values(
        records,
        new_values,
        gamma=gamma,
        gae_lambda=gae_lambda,
        pbrs_scale=pbrs_scale,
        switch_ping_pong_penalty=switch_ping_pong_penalty,
        switch_streak_penalty=switch_streak_penalty,
        switch_penalty_cap=switch_penalty_cap,
        bootstrap_values=bootstrap_values,
    )


def critic_update(
    critic_model: SpireBattleNet,
    critic_optimizer: torch.optim.Optimizer,
    records: list[dict],
    *,
    device: str,
    epochs: int = 2,
    batch_size: int = 256,
    win_aux_coef: float = 0.25,
    short_horizon_coef: float = 0.50,
    turns_left_coef: float = 0.04,
    max_grad_norm: float = 0.5,
    use_bf16: bool = False,
) -> dict[str, float]:
    """在特权全信息观测上更新 Asymmetric Critic（价值头 + 辅助胜率/短视距头，不影响 Actor）。"""
    if not records or "full_state" not in records[0]:
        return {}
    keys = list(records[0]["full_state"].keys())
    full_states = {k: torch.from_numpy(np.stack([r["full_state"][k] for r in records])) for k in keys}
    returns = torch.tensor([r["return"] for r in records], dtype=torch.float32)
    win_targets = torch.tensor([r["win_target"] for r in records], dtype=torch.float32)
    win_valid = torch.tensor([bool(r.get("win_valid", True)) for r in records], dtype=torch.bool)
    _zero_sh = np.zeros(SHORT_HORIZON_DIM, dtype=np.float32)
    sh_targets = torch.from_numpy(
        np.stack(
            [
                np.asarray(r["short_horizon_target"], dtype=np.float32)
                if r.get("short_horizon_target") is not None
                else _zero_sh
                for r in records
            ]
        )
    )
    sh_valid = torch.tensor(
        [
            bool(r.get("short_horizon_valid", r.get("short_horizon_target") is not None))
            for r in records
        ],
        dtype=torch.bool,
    )
    tl_targets = torch.tensor(
        [int(r.get("turns_left_bucket", -1)) for r in records], dtype=torch.long
    )
    n = len(records)
    critic_model.eval()
    amp_on = bool(use_bf16 and device.startswith("cuda") and torch.cuda.is_bf16_supported())
    v_losses: list[float] = []
    v_maes: list[float] = []
    w_accs: list[float] = []
    for _ in range(max(1, epochs)):
        perm = torch.randperm(n)
        for ids in perm.split(batch_size):
            if len(ids) < 2 and n >= 2:
                continue
            x = {k: v[ids].to(device, non_blocking=True) for k, v in full_states.items()}
            ret_b = returns[ids].to(device, non_blocking=True)
            with torch.amp.autocast("cuda", dtype=torch.bfloat16, enabled=amp_on):
                aux_out = critic_model.forward_train_aux(x)
            value = aux_out["value"]
            value_logits = aux_out["value_logits"]
            win_logit = aux_out["win_logit"]
            sh_pred = aux_out["short_horizon"]
            tl_logit = aux_out["turns_left_logits"]
            assert value is not None and value_logits is not None and win_logit is not None
            v_loss = critic_model.compute_value_loss(value_logits.float(), ret_b)
            w_t = win_targets[ids].to(device, non_blocking=True)
            v_w = win_valid[ids].to(device, non_blocking=True)
            w_logits_flat = win_logit.float().reshape(-1)
            if bool(v_w.any()):
                w_loss = fn.binary_cross_entropy_with_logits(w_logits_flat[v_w], w_t[v_w])
            else:
                w_loss = v_loss.new_zeros(())
            loss = v_loss + win_aux_coef * w_loss
            if sh_pred is not None and short_horizon_coef > 0.0:
                v_sh = sh_valid[ids].to(device, non_blocking=True)
                if bool(v_sh.any()):
                    sh_t = sh_targets[ids].to(device, non_blocking=True)
                    loss = loss + short_horizon_coef * fn.smooth_l1_loss(
                        sh_pred.float()[v_sh], sh_t.float()[v_sh], beta=0.25, reduction="none"
                    ).sum(dim=-1).mean()
            if tl_logit is not None and turns_left_coef > 0.0:
                tl_t = tl_targets[ids].to(device, non_blocking=True)
                v_tl = (tl_t >= 0) & (tl_t < tl_logit.shape[-1])
                if bool(v_tl.any()):
                    loss = loss + turns_left_coef * fn.cross_entropy(
                        tl_logit.float()[v_tl], tl_t[v_tl]
                    )
            if not torch.isfinite(loss):
                raise ValueError("Nonfinite asymmetric critic loss")
            critic_optimizer.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(critic_model.parameters(), max_grad_norm)
            critic_optimizer.step()
            v_losses.append(float(v_loss.detach()))
            with torch.no_grad():
                v_maes.append(float((value.float().reshape(-1) - ret_b.float()).abs().mean().item()))
                if bool(v_w.any()):
                    w_accs.append(float(((w_logits_flat[v_w] > 0) == (w_t[v_w] > 0.5)).float().mean().item()))
    return {
        "critic_value_loss": float(np.mean(v_losses)) if v_losses else 0.0,
        "critic_value_mae": float(np.mean(v_maes)) if v_maes else 0.0,
        "critic_win_acc": float(np.mean(w_accs)) if w_accs else 0.0,
    }


@torch.no_grad()
def update_ema(ema_model: SpireBattleNet, live_model: SpireBattleNet, decay: float) -> None:
    for p_ema, p_live in zip(ema_model.parameters(), live_model.parameters(), strict=True):
        p_ema.mul_(decay).add_(p_live, alpha=1.0 - decay)


_SLOW_RULE_KINDS = frozenset({
    "rule",
    "rule_v3",
    "rule_v2_plan",
    "turtle_counter",
    "style_turtle_counter",
})

SUPPORTED_RULE_OPPONENTS: tuple[str, ...] = (
    "rule_fast",
    "rule",
    "rule_v3",
    "rule_v2_plan",
    "turtle_counter",
    "adaptive_counter",
)

MULTI_STYLE_EVAL_OPPONENTS: tuple[str, ...] = (
    "rule_fast",
    "rule_v2_plan",
    "adaptive_counter",
    "turtle_counter",
)

_RULE_OPPONENT_ALIASES: dict[str, str] = {
    "style_adaptive_counter": "adaptive_counter",
    "style_turtle_counter": "turtle_counter",
}


def parse_rule_opponent_list(spec: str) -> tuple[str, ...]:
    """解析规则对手名、预设（`multi_style`）或逗号分隔列表为规范化的对手类型元组。"""
    raw = str(spec or "").strip()
    if not raw:
        return ("rule_fast",)
    if raw == "multi_style":
        return MULTI_STYLE_EVAL_OPPONENTS
    out: list[str] = []
    for tok in raw.split(","):
        name = tok.strip()
        if not name:
            continue
        name = _RULE_OPPONENT_ALIASES.get(name, name)
        if name not in SUPPORTED_RULE_OPPONENTS:
            raise ValueError(
                f"Unsupported rule opponent {name!r}; expected one of {SUPPORTED_RULE_OPPONENTS} or 'multi_style'"
            )
        if name not in out:
            out.append(name)
    if not out:
        raise ValueError(f"Empty rule opponent list: {spec!r}")
    return tuple(out)


class PFSPPool:
    """Prioritized Fictitious Self-Play：按 (1 - win_rate)^2 + floor 加权采样规则阶梯与历史快照。"""

    def __init__(
        self,
        base_rule_kind: str = "rule_fast",
        rule_kinds: tuple[str, ...] | list[str] | None = None,
    ):
        kinds = tuple(rule_kinds) if rule_kinds else (base_rule_kind,)
        self.rule_opponents: list[tuple[str, str]] = [(k, "default") for k in kinds]
        self.snapshots: list[tuple[str, str]] = []
        self.win_ema: dict[str, float] = {f"{k}:default": 0.5 for k in kinds}

    @property
    def opponents(self) -> list[tuple[str, str]]:
        return [*self.rule_opponents, *self.snapshots]

    def add_checkpoint(self, path: str, max_snapshots: int = 6) -> str | None:
        key = f"model:{path}"
        if key in self.win_ema:
            return None
        self.snapshots.append(("model", path))
        self.win_ema[key] = 0.5
        if len(self.snapshots) > max_snapshots:
            removed = self.snapshots.pop(0)
            self.win_ema.pop(f"{removed[0]}:{removed[1]}", None)
            return removed[1]
        return None

    def update_results(self, rows: list[dict], alpha: float = 0.25) -> None:
        by_opp: dict[str, list[float]] = {}
        for r in rows:
            by_opp.setdefault(r["opp_key"], []).append(float(r["score"]))
        for key, scores in by_opp.items():
            if key in self.win_ema and scores:
                mean_s = float(np.mean(scores))
                self.win_ema[key] = (1.0 - alpha) * self.win_ema[key] + alpha * mean_s

    def rule_win_rates(self) -> dict[str, float]:
        return {k: self.win_ema.get(f"{k}:{r}", 0.5) for k, r in self.rule_opponents}

    def sample(self, rng: random.Random) -> tuple[str, str]:
        opps = self.opponents
        weights = []
        for kind, ref in opps:
            wr = self.win_ema.get(f"{kind}:{ref}", 0.5)
            w = (1.0 - wr) ** 2 + (0.25 if kind != "model" else 0.1)
            weights.append(w)
        return rng.choices(opps, weights=weights, k=1)[0]

    def sample_update_plan(
        self,
        n_pairs: int,
        rng: random.Random,
        *,
        slow_rule_cap_frac: float = 0.35,
    ) -> list[tuple[tuple[str, str], int]]:
        """为整轮更新生成不分裂 GPU batch 的对手配额计划（最多 1 档规则 + 1 个历史快照）。"""
        if n_pairs <= 0:
            return [(self.rule_opponents[0], n_pairs)]

        rule_floor = 0.25 if len(self.rule_opponents) == 1 else 0.20
        rule_weights = [
            (1.0 - self.win_ema.get(f"{k}:{r}", 0.5)) ** 2 + rule_floor
            for k, r in self.rule_opponents
        ]
        chosen_rule = rng.choices(self.rule_opponents, weights=rule_weights, k=1)[0]

        if not self.snapshots:
            return [(chosen_rule, n_pairs)]

        w_rule_eff = sum(rule_weights) / max(1, len(rule_weights))
        snap_weights = [
            (1.0 - self.win_ema.get(f"{k}:{r}", 0.5)) ** 2 + 0.1
            for k, r in self.snapshots
        ]
        w_snap_sum = sum(snap_weights)
        chosen_snap = rng.choices(self.snapshots, weights=snap_weights, k=1)[0]

        if n_pairs == 1:
            opp = chosen_rule if rng.random() < (w_rule_eff / (w_rule_eff + w_snap_sum)) else chosen_snap
            return [(opp, 1)]

        n_rule = round(n_pairs * (w_rule_eff / (w_rule_eff + w_snap_sum)))
        # 强规划规则（rule / rule_v3）单局约 14x 慢于 rule_fast，封顶配额使其与同轮自博弈工时均衡
        if chosen_rule[0] in _SLOW_RULE_KINDS and slow_rule_cap_frac > 0:
            cap = max(1, round(n_pairs * slow_rule_cap_frac))
            n_rule = min(n_rule, cap)
        n_rule = max(1, min(n_pairs - 1, n_rule))
        return [(chosen_rule, n_rule), (chosen_snap, n_pairs - n_rule)]


def _lineup_hash(matchup: tuple) -> str:
    payload = json.dumps(
        [matchup[0], matchup[1], asdict(matchup[2]), asdict(matchup[3])],
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def evaluate_suite(
    pool,
    model_path: str,
    rosters: list[tuple],
    roster_hashes: list[str],
    eval_seeds: list[tuple[int, int, int]],
    *,
    opp_spec: tuple[str, str] | None = None,
    opp_specs: list[tuple[str, str]] | tuple[tuple[str, str], ...] | None = None,
    stochastic: bool,
    max_turns: int,
    gamma: float,
    gae_lambda: float,
    pbrs_scale: float,
    lives_weight: float,
    hp_weight: float,
    fog_of_war: bool = False,
    baseline_rows: list[dict] | None = None,
) -> tuple[list[dict], dict]:
    if opp_specs is not None and len(opp_specs) > 0:
        spec_list = list(opp_specs)
    elif opp_spec is not None:
        spec_list = [opp_spec]
    else:
        spec_list = [("rule_fast", "default")]

    tasks: list[dict] = []
    for pair_id, (r_idx, b_seed, p_seed) in enumerate(eval_seeds):
        pair_opp = spec_list[pair_id % len(spec_list)]
        for side in ("A", "B"):
            tasks.append(
                {
                    "model_path": model_path,
                    "pair": pair_id,
                    "side": side,
                    "roster_idx": r_idx,
                    "matchup": rosters[r_idx],
                    "lineup_hash": roster_hashes[r_idx],
                    "battle_seed": b_seed,
                    "policy_seed": p_seed,
                    "max_turns": max_turns,
                    "stochastic": stochastic,
                    "record": False,
                    "opp_spec": pair_opp,
                    "gamma": gamma,
                    "gae_lambda": gae_lambda,
                    "pbrs_scale": pbrs_scale,
                    "lives_weight": lives_weight,
                    "hp_weight": hp_weight,
                    "fog_of_war": fog_of_war,
                    "restart": None,
                    "collect_restart": False,
                }
            )
    rows, _, _ = _collect_batch(pool, tasks)
    summary = paired_summary(rows, baseline_rows)
    if len(spec_list) > 1 and rows:
        by_opp_scores: dict[str, list[float]] = {}
        for r in rows:
            okey = str(r.get("opp_key", "")).split(":", 1)[0]
            by_opp_scores.setdefault(okey, []).append(float(r["score"]))
        per_opp = {k: float(np.mean(v)) for k, v in by_opp_scores.items() if v}
        summary["per_opponent"] = per_opp
        if per_opp:
            # 多风格选模按各对手等权均值记分，避免配对数不能整除时向某一风格倾斜
            summary["score"] = float(np.mean(list(per_opp.values())))
            summary["worst_opponent_score"] = float(min(per_opp.values()))
            summary["worst_opponent"] = min(per_opp, key=lambda k: (per_opp[k], k))
            if baseline_rows:
                base_by_opp: dict[str, list[float]] = {}
                for br in baseline_rows:
                    okey = str(br.get("opp_key", "")).split(":", 1)[0]
                    base_by_opp.setdefault(okey, []).append(float(br["score"]))
                base_means = [float(np.mean(v)) for v in base_by_opp.values() if v]
                if base_means:
                    summary["delta"] = float(summary["score"] - float(np.mean(base_means)))
    summary["mean_turns"] = float(np.mean([r["turns"] for r in rows])) if rows else 0.0
    summary["mean_decisions"] = float(np.mean([r["decisions"] for r in rows])) if rows else 0.0
    return rows, summary
