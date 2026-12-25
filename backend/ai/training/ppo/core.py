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

from backend.ai.models.spire.spire_model import SpireBattleNet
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

    value_loss = fn.smooth_l1_loss(values.reshape(-1), returns, beta=0.5)
    win_loss = fn.binary_cross_entropy_with_logits(win_logits.reshape(-1), win_targets)
    entropy = -(probs * logp.clamp(min=-1e4)).sum(-1).mean()

    loss = actor_loss + value_coef * value_loss + win_aux_coef * win_loss - entropy_coef * entropy
    if not torch.isfinite(loss):
        raise ValueError("Nonfinite SpirePPO loss")

    with torch.no_grad():
        approx_kl = ((ratio - 1.0) - log_ratio).mean().item()
        clip_frac = ((ratio - 1.0).abs() > clip).float().mean().item()
        win_acc = ((win_logits.reshape(-1) > 0) == (win_targets > 0.5)).float().mean().item()
    metrics = {
        "actor_loss": float(actor_loss.detach()),
        "value_loss": float(value_loss.detach()),
        "win_loss": float(win_loss.detach()),
        "win_acc": float(win_acc),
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
                value, logits, win_logit = model.forward_full(x)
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
def update_ema(ema_model: SpireBattleNet, live_model: SpireBattleNet, decay: float) -> None:
    for p_ema, p_live in zip(ema_model.parameters(), live_model.parameters(), strict=True):
        p_ema.mul_(decay).add_(p_live, alpha=1.0 - decay)


_SLOW_RULE_KINDS = frozenset({"rule", "rule_v3"})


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
    opp_spec: tuple[str, str],
    stochastic: bool,
    max_turns: int,
    gamma: float,
    gae_lambda: float,
    pbrs_scale: float,
    lives_weight: float,
    hp_weight: float,
    baseline_rows: list[dict] | None = None,
) -> tuple[list[dict], dict]:
    tasks: list[dict] = []
    for pair_id, (r_idx, b_seed, p_seed) in enumerate(eval_seeds):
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
                    "opp_spec": opp_spec,
                    "gamma": gamma,
                    "gae_lambda": gae_lambda,
                    "pbrs_scale": pbrs_scale,
                    "lives_weight": lives_weight,
                    "hp_weight": hp_weight,
                    "restart": None,
                    "collect_restart": False,
                }
            )
    rows, _, _ = _collect_batch(pool, tasks)
    summary = paired_summary(rows, baseline_rows)
    summary["mean_turns"] = float(np.mean([r["turns"] for r in rows])) if rows else 0.0
    summary["mean_decisions"] = float(np.mean([r["decisions"] for r in rows])) if rows else 0.0
    return rows, summary
