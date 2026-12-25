"""backend/ai/benchmark/ratings.py — 纯胜负口径统计、配对 Bootstrap 与纳什均衡评分。

铁律：
  - **Outcome-Only Scoring**：所有主分、CI、最差对位、Nash Average、Elo 均 100%
    由真实对局终局胜负（胜=1.0 / 平=0.5 / 负=0.0）计算，**绝不引入任何动作风格加减分**。
  - 最小统计单元是“阵容配对（A/B 互换两局均值）”，避免先后手与单边阵容优势造成偏差。
  - 超时局（`score is None` / `reason == "timeout"`）单列记账，所属半对绝不混入主配对分。
  - 零 Torch 依赖，可独立用于离线重算与单元测试。
"""
from __future__ import annotations

import math
from collections import Counter
from typing import Any

import numpy as np

BOOTSTRAP_SAMPLES = 4096
BOOTSTRAP_SEED = 49027


# ═══════════════════════════════════════════════════════════════════
# 1. 配对聚合与 Bootstrap / Hoeffding 置信区间
# ═══════════════════════════════════════════════════════════════════

def _complete_pair_means(rows: list[dict[str, Any]]) -> tuple[list[int], np.ndarray, list[dict[str, Any]], dict[str, int]]:
    """按 pair_id 提取完整 A/B 有效配对均值；超时或缺失半对显式排除。"""
    grouped: dict[int, dict[str, dict[str, Any]]] = {}
    timeouts = 0
    for row in rows:
        pid = int(row["pair_id"])
        side = str(row["side"])
        if side not in ("A", "B"):
            raise ValueError(f"Invalid side '{side}' for pair_id={pid}")
        bucket = grouped.setdefault(pid, {})
        if side in bucket:
            raise ValueError(f"Duplicate pair_id={pid} side={side}")
        bucket[side] = row
        if row.get("timed_out") or row.get("score") is None:
            timeouts += 1

    keys: list[int] = []
    means: list[float] = []
    eligible_rows: list[dict[str, Any]] = []
    incomplete_pairs = 0

    for pid in sorted(grouped):
        sides = grouped[pid]
        row_a = sides.get("A")
        row_b = sides.get("B")
        if (
            row_a is not None
            and row_b is not None
            and not row_a.get("timed_out")
            and not row_b.get("timed_out")
            and row_a.get("score") is not None
            and row_b.get("score") is not None
        ):
            keys.append(pid)
            means.append((float(row_a["score"]) + float(row_b["score"])) / 2.0)
            eligible_rows.extend((row_a, row_b))
        else:
            incomplete_pairs += 1

    counts = {
        "total_rows": len(rows),
        "scored_games": len(eligible_rows),
        "complete_pairs": len(keys),
        "incomplete_pairs": incomplete_pairs,
        "timeout_games": timeouts,
        "excluded_games": len(rows) - len(eligible_rows),
    }
    return keys, np.asarray(means, dtype=np.float64), eligible_rows, counts


def _pair_bootstrap_ci(
    values: np.ndarray,
    *,
    n_resamples: int = BOOTSTRAP_SAMPLES,
    seed: int = BOOTSTRAP_SEED,
) -> list[float] | None:
    if len(values) == 0:
        return None
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(values), size=(n_resamples, len(values)))
    means = values[idx].mean(axis=1)
    lo, hi = np.quantile(means, [0.025, 0.975])
    return [float(lo), float(hi)]


def _hoeffding_ci(mean: float, n_pairs: int) -> list[float] | None:
    if n_pairs <= 0:
        return None
    half = math.sqrt(math.log(40.0) / (2.0 * n_pairs))
    return [max(0.0, float(mean - half)), min(1.0, float(mean + half))]


def summarize_matchup_rows(
    rows: list[dict[str, Any]],
    *,
    baseline_rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """汇总某一组 `(候选 vs 对手)` 的全部对局记录（纯胜负口径）。"""
    keys, pair_means, eligible, counts = _complete_pair_means(rows)
    if len(pair_means) > 0:
        score: float | None = float(pair_means.mean())
        boot_ci = _pair_bootstrap_ci(pair_means)
        hoeff_ci = _hoeffding_ci(score, len(pair_means))
        avg_turns = float(np.mean([r["turns"] for r in eligible]))
        avg_seconds = float(np.mean([r["seconds"] for r in eligible]))
    else:
        score = None
        boot_ci = None
        hoeff_ci = None
        avg_turns = 0.0
        avg_seconds = 0.0

    # 分套件拆解（每个套件独立算配对均分与 bootstrap CI）
    suites_present = sorted({str(r["suite"]) for r in rows})
    by_suite: dict[str, Any] = {}
    for suite_name in suites_present:
        s_rows = [r for r in rows if r["suite"] == suite_name]
        _sk, s_means, s_elig, s_cnt = _complete_pair_means(s_rows)
        s_score = float(s_means.mean()) if len(s_means) > 0 else None
        by_suite[suite_name] = {
            "score": s_score,
            "ci95": _pair_bootstrap_ci(s_means),
            "hoeffding_ci95": _hoeffding_ci(s_score, len(s_means)) if s_score is not None else None,
            "complete_pairs": s_cnt["complete_pairs"],
            "scored_games": s_cnt["scored_games"],
            "timeout_games": s_cnt["timeout_games"],
            "wins": sum(r["score"] == 1.0 for r in s_elig),
            "draws": sum(r["score"] == 0.5 for r in s_elig),
            "losses": sum(r["score"] == 0.0 for r in s_elig),
        }

    result: dict[str, Any] = {
        **counts,
        "score": score,
        "ci95": boot_ci,
        "ci_method": "pair_bootstrap_95 (4096 resamples over complete A/B roster pairs)",
        "hoeffding_ci95": hoeff_ci,
        "wins": sum(r["score"] == 1.0 for r in eligible),
        "draws": sum(r["score"] == 0.5 for r in eligible),
        "losses": sum(r["score"] == 0.0 for r in eligible),
        "avg_turns": avg_turns,
        "avg_seconds": avg_seconds,
        "reasons": dict(Counter(str(r["reason"]) for r in rows)),
        "by_suite": by_suite,
    }

    if baseline_rows is not None:
        base_keys, base_means, _base_elig, _base_cnt = _complete_pair_means(baseline_rows)
        if keys != base_keys:
            raise ValueError("Baseline complete pair IDs do not match candidate")
        base_lookup = {(int(r["pair_id"]), str(r["side"])): r for r in baseline_rows}
        for row in eligible:
            old = base_lookup.get((int(row["pair_id"]), str(row["side"])))
            if old is None:
                raise ValueError("Missing matching pair/side in baseline")
            for k in ("suite", "roster_seed", "battle_seed", "lineup_hash"):
                if row.get(k) != old.get(k):
                    raise ValueError(
                        f"Baseline pair condition mismatch on '{k}' for pair_id={row['pair_id']}"
                    )
        diffs = pair_means - base_means
        result["delta"] = float(diffs.mean()) if len(diffs) > 0 else None
        result["delta_ci95"] = _pair_bootstrap_ci(diffs)

    return result


# ═══════════════════════════════════════════════════════════════════
# 2. 对称零和矩阵博弈：纳什均衡求解 + Nash Average + 可剥削度
# ═══════════════════════════════════════════════════════════════════

def solve_symmetric_nash(
    names: list[str],
    winrate_matrix: np.ndarray,
    *,
    max_iters: int = 8000,
    tol: float = 1e-5,
) -> dict[str, Any]:
    """求解对称二人零和胜率矩阵的纳什均衡混合策略与 Nash Average。

    输入：
      - `winrate_matrix`: K×K 矩阵，M[i, j] ∈ [0, 1] 为 i 对 j 的配对胜率；
        缺失项（NaN）不允许传入。内部严格对称化：`M_sym = 0.5 * (M + (1 - M.T))`，
        对角线置 0.5，确保 `A = M_sym - 0.5` 反对称（博弈值严格为 0）。

    算法：
      - Optimistic Multiplicative Weights Update（OMWU / 乐观乘性权重，对零和博弈
        具有 O(1/T) 收敛率），同时跟踪最后迭代点与时间平均分布，取纳什残差
        `eps(p) = max_i (A @ p)_i` 更小者。

    输出：
      - `nash_weights`: 均衡混合策略权重（自然压低同质/被严格支配的弱对手权重）
      - `nash_scores`:  每个选手面对均衡生态的期望胜率 `(M_sym @ p*)_i`（主博弈论分）
      - `max_exploitability`: 每个选手面对池内最强克星的亏分 `max_j (0.5 - M_sym[i, j])`
      - `worst_case_scores`:  每个选手在池内的最低胜率 `min_j M_sym[i, j]`（含或不含自对弈见字段）
      - `nash_residual`: 均衡残差 `max_i (A @ p*)_i`（越接近 0 越精确）
    """
    k = len(names)
    if k == 0:
        raise ValueError("Empty participant list for Nash solver")
    mat = np.asarray(winrate_matrix, dtype=np.float64)
    if mat.shape != (k, k):
        raise ValueError(f"Expected ({k}, {k}) matrix, got {mat.shape}")
    if not np.isfinite(mat).all():
        raise ValueError("Winrate matrix contains non-finite values; complete matrix required")

    m_sym = 0.5 * (mat + (1.0 - mat.T))
    np.fill_diagonal(m_sym, 0.5)
    a = m_sym - 0.5  # 反对称：a.T == -a

    if k == 1:
        p_star = np.array([1.0], dtype=np.float64)
        residual = 0.0
    else:
        scale = float(np.max(np.abs(a)))
        if scale <= 1e-12:
            p_star = np.full(k, 1.0 / k, dtype=np.float64)
            residual = 0.0
        else:
            eta = 0.45 / scale
            log_p = np.zeros(k, dtype=np.float64)
            p = np.full(k, 1.0 / k, dtype=np.float64)
            prev_g = np.zeros(k, dtype=np.float64)
            p_sum = np.zeros(k, dtype=np.float64)

            best_p = p.copy()
            best_res = float(np.max(a @ p))

            for step in range(1, max_iters + 1):
                g = a @ p
                res_curr = float(np.max(g))
                if res_curr < best_res:
                    best_res = res_curr
                    best_p = p.copy()
                    if best_res <= tol:
                        break
                p_sum += p
                if step % 64 == 0:
                    p_avg = p_sum / step
                    res_avg = float(np.max(a @ p_avg))
                    if res_avg < best_res:
                        best_res = res_avg
                        best_p = p_avg.copy()
                        if best_res <= tol:
                            break
                log_p = log_p + eta * (2.0 * g - prev_g)
                log_p -= float(np.max(log_p))
                # 防止极小权重下溢，但允许被支配策略充分趋近 0
                log_p = np.maximum(log_p, -60.0)
                w = np.exp(log_p)
                p = w / float(np.sum(w))
                prev_g = g

            # 末步再检查一次时间平均
            p_avg = p_sum / max(1, step)
            res_avg = float(np.max(a @ p_avg))
            if res_avg < best_res:
                best_res = res_avg
                best_p = p_avg

            p_star = best_p / float(np.sum(best_p))
            residual = float(np.max(a @ p_star))

    nash_scores = m_sym @ p_star
    # 面对其他对手的最差胜率（若 K==1 则为 0.5）
    worst_scores: dict[str, float] = {}
    worst_opponents: dict[str, str] = {}
    max_exploit: dict[str, float] = {}
    mean_vs_others: dict[str, float] = {}

    for i, nm in enumerate(names):
        if k == 1:
            worst_scores[nm] = 0.5
            worst_opponents[nm] = nm
            max_exploit[nm] = 0.0
            mean_vs_others[nm] = 0.5
        else:
            other_idx = [j for j in range(k) if j != i]
            j_min = min(other_idx, key=lambda j: (float(m_sym[i, j]), names[j]))
            worst_val = float(m_sym[i, j_min])
            worst_scores[nm] = worst_val
            worst_opponents[nm] = names[j_min]
            # 对手针对我最多能占到的胜率优势（0 表示无对手能胜过 50%）
            max_exploit[nm] = max(0.0, 0.5 - worst_val)
            mean_vs_others[nm] = float(np.mean([m_sym[i, j] for j in other_idx]))

    return {
        "names": list(names),
        "matrix": m_sym.tolist(),
        "nash_weights": {nm: float(p_star[i]) for i, nm in enumerate(names)},
        "nash_scores": {nm: float(nash_scores[i]) for i, nm in enumerate(names)},
        "mean_vs_others": mean_vs_others,
        "worst_case_scores": worst_scores,
        "worst_opponents": worst_opponents,
        "max_exploitability": max_exploit,
        "nash_residual": max(0.0, float(residual)),
    }


# ═══════════════════════════════════════════════════════════════════
# 3. Bradley-Terry / Elo 评分（带温和先验防止全胜/全败发散）
# ═══════════════════════════════════════════════════════════════════

def compute_elo_ratings(
    names: list[str],
    winrate_matrix: np.ndarray,
    *,
    games_per_pair: float = 100.0,
    prior_draws: float = 0.5,
    base_elo: float = 1500.0,
    max_iters: int = 500,
    tol: float = 1e-8,
) -> dict[str, float]:
    """从对称胜率矩阵计算正则化 Bradley-Terry Elo（均值锚定到 1500）。"""
    k = len(names)
    if k == 0:
        return {}
    if k == 1:
        return {names[0]: float(base_elo)}

    mat = np.asarray(winrate_matrix, dtype=np.float64)
    m_sym = 0.5 * (mat + (1.0 - mat.T))
    np.fill_diagonal(m_sym, 0.5)

    n_ij = np.full((k, k), float(games_per_pair), dtype=np.float64)
    np.fill_diagonal(n_ij, 0.0)
    wins_i = (m_sym * n_ij).sum(axis=1) + 0.5 * prior_draws  # 对虚拟 1500 锚点的先验平局

    strength = np.ones(k, dtype=np.float64)
    for _ in range(max_iters):
        denom = (n_ij / (strength[:, None] + strength[None, :])).sum(axis=1)
        # 加上对虚拟锚点（strength=1.0）的先验局数
        denom += prior_draws / (strength + 1.0)
        new_s = wins_i / np.maximum(denom, 1e-12)
        # 几何均值归一化到 1.0，锚定中心
        geo = float(np.exp(np.mean(np.log(np.maximum(new_s, 1e-12)))))
        new_s /= geo
        if float(np.max(np.abs(np.log(np.maximum(new_s, 1e-12)) - np.log(np.maximum(strength, 1e-12))))) < tol:
            strength = new_s
            break
        strength = new_s

    elos = base_elo + 400.0 * np.log10(np.maximum(strength, 1e-12))
    elos = elos - float(np.mean(elos)) + base_elo
    return {nm: float(elos[i]) for i, nm in enumerate(names)}


# ═══════════════════════════════════════════════════════════════════
# 4. 纯诊断行为画像聚合（显式零权重，绝不参与打分）
# ═══════════════════════════════════════════════════════════════════

_DIAG_ACTION_KEYS = ("attack", "defense", "status", "switch", "gather", "item")


def aggregate_diagnostics(diag_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """汇总若干局的行为诊断画像（只用于解释策略风格，绝不参与排名/打分）。"""
    totals: Counter[str] = Counter()
    for d in diag_rows:
        for k, v in d.items():
            if isinstance(v, (int, float)):
                totals[k] += int(v)

    turn_actions = sum(totals[k] for k in ("attack", "defense", "status", "switch", "gather"))
    all_actions = turn_actions + totals["item"]
    denom_turn = max(1, turn_actions)
    denom_all = max(1, all_actions)

    rates = {
        f"{k}_rate": totals[k] / denom_turn
        for k in ("attack", "defense", "status", "switch", "gather")
    }
    rates["item_per_decision"] = totals["item"] / denom_all
    rates["counter_skill_rate"] = totals["counter_skill"] / denom_turn
    rates["noop_gather_rate"] = totals["noop_gather"] / denom_turn

    return {
        "scoring_weight": 0.0,
        "note": "Diagnostic only — outcome winrate is the sole scoring criterion.",
        "games": len(diag_rows),
        "decisions": int(totals["decisions"]),
        "turn_actions": int(turn_actions),
        "counts": {k: int(totals[k]) for k in (*_DIAG_ACTION_KEYS, "counter_skill", "noop_gather", "forced_skips", "replacements")},
        "rates": rates,
    }


__all__ = [
    "BOOTSTRAP_SAMPLES",
    "BOOTSTRAP_SEED",
    "aggregate_diagnostics",
    "compute_elo_ratings",
    "solve_symmetric_nash",
    "summarize_matchup_rows",
]
