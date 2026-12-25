"""backend/ai/benchmark/cli.py — PVP Benchmark V1 CLI 入口与 Markdown/终端报表渲染。

典型用法（PowerShell 7 / 项目解释器）：

1) 评估一个或多个检查点对抗 V1 异构对手池（Gauntlet 模式）：
   env\\python.exe -m backend.ai.benchmark `
     --candidates checkpoints/spire_ppo_phase2_6m_strong/model_best.pt `
     --pool v1_default --preset standard --workers 8 --out backend/engine/ai/log/bench_v1

2) 首次顺便算出对手池交叉矩阵，后续运行用 --pool-matrix 零额外开销直接得 Nash Average：
   env\\python.exe -m backend.ai.benchmark `
     --candidates ckpt_a.pt ckpt_b.pt --baseline ckpt_a.pt `
     --pool v1_default --include-pool-matrix --preset quick --workers 8 `
     --out backend/engine/ai/log/bench_with_nash

3) 完整锦标赛循环赛（Round-Robin，输出完整 Payoff Matrix + Nash Equilibrium + Elo）：
   env\\python.exe -m backend.ai.benchmark `
     --mode round_robin --pool v1_default --preset quick --workers 8 `
     --out backend/engine/ai/log/bench_rr_pool
"""
from __future__ import annotations

import os

# Windows spawn 前限制 BLAS 线程数，避免多进程内存放大
for _blas_key in (
    "OPENBLAS_NUM_THREADS",
    "OMP_NUM_THREADS",
    "MKL_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
    "NUMEXPR_NUM_THREADS",
):
    os.environ.setdefault(_blas_key, "1")

import argparse
import json
from pathlib import Path
from typing import Any

from backend.ai.benchmark.runner import run_benchmark
from backend.ai.benchmark.specs import (
    BUILTIN_OPPONENTS,
    OPPONENT_POOLS,
    get_pool_specs,
    load_pool_file,
    parse_agent_spec,
)
from backend.ai.benchmark.suites import (
    ALL_SUITES,
    DEFAULT_BENCH_GAME_SEED,
    DEFAULT_BENCH_ROSTER_SEED,
    DEFAULT_HOLDOUT_META_COUNT,
    SUITE_PRESETS,
    build_benchmark_suites,
)
from backend.ai.benchmark.tactics import run_tactical_suite
from backend.ai.shared.console import safe_print
from backend.ai.shared.determinism import ensure_hash_seed
from backend.ai.shared.outcome import DEFAULT_DRAW_MARGIN, DEFAULT_EVAL_MAX_TURNS
from backend.sim.factory import SimFactory


def _fmt_pct(val: float | None) -> str:
    return "—" if val is None else f"{val * 100:.1f}%"


def _fmt_ci(ci: list[float] | None) -> str:
    if not ci or len(ci) != 2:
        return "—"
    return f"[{ci[0] * 100:.1f}%, {ci[1] * 100:.1f}%]"


def _fmt_delta(val: float | None) -> str:
    if val is None:
        return "—"
    sign = "+" if val >= 0 else ""
    return f"{sign}{val * 100:.1f}pt"


def render_markdown_report(result: dict[str, Any]) -> str:
    """将 Benchmark 结果渲染为清晰可读的 Markdown 报告（胜负主榜与风格诊断严格分离）。"""
    m = result["manifest"]
    suite = m["suite"]
    ranking: list[str] = result["ranking"]
    cands: dict[str, Any] = result["candidates"]
    nash = result.get("nash")
    primary_metric = result.get("primary_metric", "mean_score")

    lines: list[str] = []
    lines.append("# PVP Benchmark V1 Report")
    lines.append("")
    lines.append(
        "> **Scoring Policy (Outcome-Only)**: 排名与主分 100% 由真实对局胜负决定"
        "（胜=1.0 / 平=0.5 / 负=0.0，超时不计入主配对分）。"
        "动作风格分布严格为只读诊断，不加分也不扣分——如果“只按最高伤害键”能赢，它就会排在前面。"
    )
    lines.append("")
    lines.append("## 1. Run Manifest")
    lines.append("")
    lines.append(f"- **Version**: `{m['benchmark_version']}` | **Mode**: `{m['mode']}` | **Primary Metric**: `{primary_metric}`")
    lines.append(
        f"- **Suites**: `{', '.join(suite['suites'])}` "
        f"({suite['pairs_per_suite']} pairs/suite × 2 sides = {suite['total_games_per_matchup']} games/matchup)"
    )
    lines.append(
        f"- **Seeds**: `roster_seed={suite['roster_seed']}`, `game_seed={suite['game_seed']}`, "
        f"`PYTHONHASHSEED={m['pythonhashseed'] or '(unset)'}`"
    )
    lines.append(
        f"- **Rules**: `max_turns={m['max_turns']}`, "
        f"`adjudicate_cap={m['adjudicate_cap']}`, `team_size={suite['team_size']}`"
    )
    cache_hits = int(m.get("cache_hits_pairs", 0) or 0)
    cache_note = f" + {cache_hits} cached pairs ({cache_hits * 2} games)" if cache_hits > 0 else ""
    lines.append(
        f"- **Executed**: {m['executed_pairs']} pairs ({m['executed_games']} games){cache_note} "
        f"in {m['elapsed_seconds']:.1f}s | `suite_sha256={suite['suite_fingerprint_sha256'][:12]}`"
    )
    lines.append("")

    # ── 2. Scoreboard (Outcome-Only) ──
    lines.append("## 2. Scoreboard (Outcome-Only)")
    lines.append("")
    has_pool_nash = any(cands[nm].get("pool_nash_score") is not None for nm in ranking)
    has_nash = any(cands[nm].get("nash_score") is not None for nm in ranking)
    has_elo = any(cands[nm].get("elo") is not None for nm in ranking)
    has_delta = any(cands[nm].get("mean_delta_vs_baseline") is not None for nm in ranking)

    header = ["Rank", "Participant", "Budget", "Mean WR (95% CI)", "Worst-Case (Nemesis)"]
    if has_pool_nash:
        header.append("Pool Nash WR (95% CI)")
    if has_nash:
        header.extend(["Nash WR", "Nash Wt"])
    if has_elo:
        header.append("Elo")
    if has_delta:
        header.append("Δ vs Base (95% CI)")
    lines.append("| " + " | ".join(header) + " |")
    lines.append("| " + " | ".join(["---"] * len(header)) + " |")

    for idx, nm in enumerate(ranking, 1):
        rep = cands[nm]
        spec = rep["spec"]
        worst_txt = (
            f"{_fmt_pct(rep['worst_case_score'])} ({rep['worst_opponent']})"
            if rep["worst_opponent"] is not None
            else "—"
        )
        mean_txt = _fmt_pct(rep["mean_score"])
        if rep.get("mean_score_ci95") is not None:
            mean_txt = f"{mean_txt} {_fmt_ci(rep['mean_score_ci95'])}"
        row = [
            str(idx),
            f"`{nm}`",
            f"`{spec.get('budget_tier', '')}`",
            mean_txt,
            worst_txt,
        ]
        if has_pool_nash:
            pn_txt = _fmt_pct(rep.get("pool_nash_score"))
            if rep.get("pool_nash_score_ci95") is not None:
                pn_txt = f"{pn_txt} {_fmt_ci(rep['pool_nash_score_ci95'])}"
            row.append(pn_txt)
        if has_nash:
            row.append(_fmt_pct(rep.get("nash_score")))
            wt = rep.get("nash_weight")
            row.append("—" if wt is None else f"{wt * 100:.1f}%")
        if has_elo:
            elo = rep.get("elo")
            row.append("—" if elo is None else f"{elo:.0f}")
        if has_delta:
            d_txt = _fmt_delta(rep.get("mean_delta_vs_baseline"))
            if rep.get("mean_delta_ci95") is not None:
                d_txt = f"{d_txt} {_fmt_ci(rep['mean_delta_ci95'])}"
            row.append(d_txt)
        lines.append("| " + " | ".join(row) + " |")
    lines.append("")

    # ── 3. Suite Breakdown ──
    suite_names = list(suite["suites"])
    lines.append("## 3. Breakdown by Roster Suite (Outcome-Only)")
    lines.append("")
    s_header = ["Participant"] + [f"`{s}`" for s in suite_names]
    lines.append("| " + " | ".join(s_header) + " |")
    lines.append("| " + " | ".join(["---"] * len(s_header)) + " |")
    for nm in ranking:
        ps = cands[nm].get("per_suite_mean", {})
        s_row = [f"`{nm}`"] + [_fmt_pct(ps.get(s)) for s in suite_names]
        lines.append("| " + " | ".join(s_row) + " |")
    lines.append("")

    # ── 3.5 Side-A vs Side-B Bias ──
    global_sb = result.get("side_bias")
    if global_sb and global_sb.get("complete_pairs", 0) > 0:
        lines.append("### Side-A vs Side-B Bias (First-Mover / Symmetry Check)")
        lines.append("")
        lines.append(
            "> 换边配对中 Side-A 固定执 `team_a`、Side-B 固定执 `team_b`：仅 `meta_mirror`（`team_a == team_b`）衡量**纯引擎先手偏差**；其余非镜像套件为 **Side+Roster 混合差**（含抽样阵容强弱不对称）。"
        )
        lines.append("")
        pure_sb = global_sb.get("pure_engine_bias") or {}
        if pure_sb.get("complete_pairs", 0) > 0:
            lines.append(
                f"- **Pure Engine First-Mover Bias (`meta_mirror`)**: {_fmt_delta(pure_sb['side_bias'])} "
                f"{_fmt_ci(pure_sb['side_bias_ci95'])} "
                f"(Side-A `{_fmt_pct(pure_sb['side_a_score'])}` vs Side-B `{_fmt_pct(pure_sb['side_b_score'])}`, "
                f"{pure_sb['complete_pairs']} pairs)"
            )
        else:
            lines.append(
                "- **Pure Engine First-Mover Bias (`meta_mirror`)**: N/A（本次未包含镜像套件）"
            )
        mixed_sb = global_sb.get("side_plus_roster_bias") or {}
        if mixed_sb.get("complete_pairs", 0) > 0:
            lines.append(
                f"- **Side+Roster Mixed Diff (Non-Mirror Suites)**: {_fmt_delta(mixed_sb['side_bias'])} "
                f"{_fmt_ci(mixed_sb['side_bias_ci95'])} "
                f"(Side-A `{_fmt_pct(mixed_sb['side_a_score'])}` vs Side-B `{_fmt_pct(mixed_sb['side_b_score'])}`, "
                f"{mixed_sb['complete_pairs']} pairs)"
            )
        lines.append(
            f"- **All-Suite Pooled (Side+Roster Mixed)**: {_fmt_delta(global_sb['side_bias'])} "
            f"{_fmt_ci(global_sb['side_bias_ci95'])} "
            f"(Side-A `{_fmt_pct(global_sb['side_a_score'])}` vs Side-B `{_fmt_pct(global_sb['side_b_score'])}`, "
            f"{global_sb['complete_pairs']} pairs)"
        )
        sb_suites = global_sb.get("by_suite", {})
        if sb_suites:
            mirror_bits = [
                f"`{sname}`: {_fmt_delta(info['side_bias'])} ({info['complete_pairs']}p)"
                for sname, info in sb_suites.items()
                if info.get("side_bias") is not None and info.get("is_mirror")
            ]
            mixed_bits = [
                f"`{sname}`: {_fmt_delta(info['side_bias'])} ({info['complete_pairs']}p)"
                for sname, info in sb_suites.items()
                if info.get("side_bias") is not None and not info.get("is_mirror")
            ]
            if mirror_bits:
                lines.append("- **By Suite — Pure Engine (`meta_mirror`)**: " + " | ".join(mirror_bits))
            if mixed_bits:
                lines.append("- **By Suite — Side+Roster Mixed**: " + " | ".join(mixed_bits))
        lines.append("")
        lines.append(
            "| Participant | Pure Engine (`meta_mirror`) | Mirror 95% CI | Side+Roster (Non-Mirror) | All-Suite A / B (Diff) |"
        )
        lines.append("| --- | --- | --- | --- | --- |")
        for nm in ranking:
            sb = cands[nm].get("side_bias") or {}
            c_pure = sb.get("pure_engine_bias") or {}
            c_mixed = sb.get("side_plus_roster_bias") or {}
            pure_txt = (
                f"{_fmt_delta(c_pure.get('side_bias'))} ({c_pure.get('complete_pairs', 0)}p)"
                if c_pure.get("complete_pairs", 0) > 0
                else "—"
            )
            pure_ci = _fmt_ci(c_pure.get("side_bias_ci95")) if c_pure.get("complete_pairs", 0) > 0 else "—"
            mixed_txt = (
                f"{_fmt_delta(c_mixed.get('side_bias'))} ({c_mixed.get('complete_pairs', 0)}p)"
                if c_mixed.get("complete_pairs", 0) > 0
                else "—"
            )
            all_txt = (
                f"{_fmt_pct(sb.get('side_a_score'))} / {_fmt_pct(sb.get('side_b_score'))} "
                f"({_fmt_delta(sb.get('side_bias'))})"
            )
            lines.append(
                f"| `{nm}` | {pure_txt} | {pure_ci} | {mixed_txt} | {all_txt} |"
            )
        lines.append("")

    # ── 4. Per-Opponent Breakdown ──
    lines.append("## 4. Per-Opponent Head-to-Head Details")
    lines.append("")
    for nm in ranking:
        per_opp = cands[nm].get("per_opponent", {})
        if not per_opp:
            continue
        lines.append(f"### `{nm}`")
        lines.append("")
        lines.append("| Opponent | Score | Pair-Bootstrap 95% CI | W/D/L | Pairs | AvgT | TO | Δ vs Base |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
        for oname in sorted(per_opp, key=lambda o: (per_opp[o]["score"] if per_opp[o]["score"] is not None else -1.0, o)):
            s = per_opp[oname]
            wdl = f"{s['wins']}/{s['draws']}/{s['losses']}"
            delta_txt = (
                f"{_fmt_delta(s.get('delta'))} {_fmt_ci(s.get('delta_ci95'))}"
                if s.get("delta") is not None
                else "—"
            )
            lines.append(
                f"| `{oname}` | {_fmt_pct(s['score'])} | {_fmt_ci(s['ci95'])} | "
                f"{wdl} | {s['complete_pairs']} | {s['avg_turns']:.1f} | "
                f"{s['timeout_games']} | {delta_txt} |"
            )
        lines.append("")

    # ── 4.5 Candidate Head-to-Head (--include-cand-h2h) ──
    cand_h2h = result.get("cand_h2h")
    if cand_h2h is not None:
        h_names: list[str] = cand_h2h["names"]
        h_per_pair: dict[str, dict[str, Any]] = cand_h2h.get("per_pair", {})
        h_nash = cand_h2h.get("nash")
        h_elo = cand_h2h.get("elo")
        lines.append("## 4.5 Candidate Head-to-Head (`--include-cand-h2h`)")
        lines.append("")
        lines.append(
            "> 主榜 `Mean WR` / `Pool Nash WR` 仍严格锚定于固定对手池，不受同批候选影响；"
            "本节专门展示候选之间的直接强强交手结果。"
        )
        lines.append("")
        lines.append("| Candidate A | vs Candidate B | A Score | Pair-Bootstrap 95% CI | W/D/L | Pairs | AvgT |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- |")
        for i in range(len(h_names)):
            for j in range(i + 1, len(h_names)):
                c1, c2 = h_names[i], h_names[j]
                s = h_per_pair.get(c1, {}).get(c2)
                if s is None:
                    continue
                wdl = f"{s['wins']}/{s['draws']}/{s['losses']}"
                lines.append(
                    f"| `{c1}` | `{c2}` | {_fmt_pct(s['score'])} | {_fmt_ci(s['ci95'])} | "
                    f"{wdl} | {s['complete_pairs']} | {s['avg_turns']:.1f} |"
                )
        lines.append("")
        if h_nash is not None and h_elo is not None:
            lines.append("| Candidate | H2H Nash WR | H2H Nash Wt | H2H Elo |")
            lines.append("| --- | --- | --- | --- |")
            for cn in sorted(h_names, key=lambda x: (-h_nash["nash_scores"][x], -h_elo[x], x)):
                lines.append(
                    f"| `{cn}` | {_fmt_pct(h_nash['nash_scores'][cn])} | "
                    f"{h_nash['nash_weights'][cn] * 100:.1f}% | {h_elo[cn]:.0f} |"
                )
            lines.append("")

    # ── 5. Cross-Table & Nash Equilibrium ──
    if nash is not None:
        m_names: list[str] = nash["names"]
        mat = nash["matrix"]
        lines.append("## 5. Payoff Matrix & Nash Equilibrium")
        lines.append("")
        lines.append(
            f"- **Nash Residual**: `{nash['nash_residual']:.6f}` "
            f"(0 = exact symmetric Nash equilibrium)"
        )
        support = [
            f"`{nm}` ({nash['nash_weights'][nm] * 100:.1f}%)"
            for nm in sorted(m_names, key=lambda x: -nash["nash_weights"][x])
            if nash["nash_weights"][nm] >= 0.01
        ]
        lines.append(f"- **Equilibrium Support (>=1%)**: {', '.join(support) if support else '(none)'}")
        lines.append("")
        lines.append("| Row \\ Col | " + " | ".join(f"`{n}`" for n in m_names) + " |")
        lines.append("| --- | " + " | ".join(["---"] * len(m_names)) + " |")
        for i, ni in enumerate(m_names):
            cells = ["—" if i == j else f"{mat[i][j] * 100:.1f}%" for j in range(len(m_names))]
            lines.append(f"| `{ni}` | " + " | ".join(cells) + " |")
        lines.append("")

    # ── 6. Behavior Diagnostics (Non-Scoring) ──
    lines.append("## 6. Behavior Diagnostics (Observational Only — Zero Scoring Weight)")
    lines.append("")
    lines.append(
        "> 仅用于解释各选手“靠什么赢/输在哪”，**不参与任何打分或排序**。"
    )
    lines.append("")
    lines.append("| Participant | Atk% | Def% | Sta% | Sw% | Gath% | CounterSkill% | NoopGath% | Item/Dec |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for nm in ranking:
        diag = cands[nm].get("diagnostics", {})
        r = diag.get("rates", {})
        lines.append(
            f"| `{nm}` | "
            f"{_fmt_pct(r.get('attack_rate'))} | "
            f"{_fmt_pct(r.get('defense_rate'))} | "
            f"{_fmt_pct(r.get('status_rate'))} | "
            f"{_fmt_pct(r.get('switch_rate'))} | "
            f"{_fmt_pct(r.get('gather_rate'))} | "
            f"{_fmt_pct(r.get('counter_skill_rate'))} | "
            f"{_fmt_pct(r.get('noop_gather_rate'))} | "
            f"{_fmt_pct(r.get('item_per_decision'))} |"
        )
    lines.append("")

    # ── 6.1 胜/负局对比诊断（只读）──
    contrast_rows: list[str] = []
    for nm in ranking:
        by_out = cands[nm].get("diagnostics", {}).get("by_outcome", {})
        for split_key, split_label in (("win", "Win"), ("loss", "Loss")):
            bucket = by_out.get(split_key)
            if not bucket or bucket.get("games", 0) <= 0:
                continue
            r = bucket.get("rates", {})
            contrast_rows.append(
                f"| `{nm}` | {split_label} | {bucket['games']} | "
                f"{_fmt_pct(r.get('attack_rate'))} | "
                f"{_fmt_pct(r.get('defense_rate'))} | "
                f"{_fmt_pct(r.get('status_rate'))} | "
                f"{_fmt_pct(r.get('switch_rate'))} | "
                f"{_fmt_pct(r.get('gather_rate'))} | "
                f"{_fmt_pct(r.get('counter_skill_rate'))} | "
                f"{_fmt_pct(r.get('noop_gather_rate'))} | "
                f"{_fmt_pct(r.get('item_per_decision'))} |"
            )
    if contrast_rows:
        lines.append("### Win vs Loss Diagnostics Contrast (Zero Scoring Weight)")
        lines.append("")
        lines.append("| Participant | Split | Games | Atk% | Def% | Sta% | Sw% | Gath% | CounterSkill% | NoopGath% | Item/Dec |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        lines.extend(contrast_rows)
        lines.append("")

    # ── 6.2 单步耗时与神经模型价值校准/策略熵诊断（只读）──
    cal_rows: list[str] = []
    for nm in ranking:
        diag = cands[nm].get("diagnostics", {})
        lat = diag.get("latency")
        neu = diag.get("neural")
        if lat is None and neu is None:
            continue
        lat_str = f"{lat['mean_ms']:.2f} / {lat['max_ms']:.1f}" if lat else "N/A"
        if neu:
            brier = f"{neu['brier_score']:.4f}" if neu.get("brier_score") is not None else "N/A"
            ece = f"{neu['ece']:.4f}" if neu.get("ece") is not None else "N/A"
            early = _fmt_pct(neu.get("value_acc_early"))
            late = _fmt_pct(neu.get("value_acc_late"))
            acc_str = f"{_fmt_pct(neu.get('value_acc'))} ({early}/{late})"
            disc = (
                f"{neu['value_discrimination']:+.3f}"
                if neu.get("value_discrimination") is not None
                else "N/A"
            )
            ent_str = f"{neu['mean_entropy']:.3f} ({neu['mean_norm_entropy'] * 100:.0f}%)"
            top1_str = _fmt_pct(neu.get("mean_top1_prob"))
        else:
            brier = ece = acc_str = disc = ent_str = top1_str = "—"
        cal_rows.append(
            f"| `{nm}` | {lat_str} | {brier} | {ece} | {acc_str} | {disc} | {ent_str} | {top1_str} |"
        )
    if cal_rows:
        lines.append("### Decision Latency & Neural Calibration Diagnostics (Zero Scoring Weight)")
        lines.append("")
        lines.append(
            "| Participant | Latency ms (Mean/Max) | Value Brier | ECE (5-bin) | Val Acc (Early/Late) | Win-Loss ΔP | Policy H (Norm) | Top-1 Prob |"
        )
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
        lines.extend(cal_rows)
        lines.append("")

    # ── 7. 典型败局索引（供复盘定位盲区）──
    typical_losses = result.get("typical_losses") or {}
    if typical_losses:
        lines.append("## 7. Typical Losses (For Replay & Blind-Spot Analysis)")
        lines.append("")
        lines.append("| Candidate | Opponent | Suite | Side | Pair | Battle Seed | Turns | Teams (A vs B) | Reason |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        for nm in ranking:
            for rec in typical_losses.get(nm, []):
                ta = rec.get("team_name_a") or "random"
                tb = rec.get("team_name_b") or "random"
                lines.append(
                    f"| `{nm}` | `{rec['opponent']}` | `{rec['suite']}` | {rec['side']} | "
                    f"{rec['pair_id']} | `{rec['battle_seed']}` | {rec['turns']} | "
                    f"{ta} vs {tb} | `{rec['reason']}` |"
                )
        lines.append("")

    # ── 8. 战术残局与关键局面考题套件（独立诊断考试，零主分权重）──
    tactics = result.get("tactics")
    if tactics:
        lines.append(render_tactics_markdown(tactics, heading="## 8. Tactical Endgame & Critical-Position Exam (Zero Main-Score Weight)"))
        lines.append("")

    return "\n".join(lines)


def render_tactics_markdown(
    tactics: dict[str, Any],
    *,
    heading: str = "# Tactical Endgame & Critical-Position Exam (Zero Main-Score Weight)",
) -> str:
    """将战术残局/关键局面考题结果渲染为 Markdown 表格。"""
    cats = list(tactics.get("categories") or [])
    cands = tactics.get("candidates") or {}
    lines: list[str] = [
        heading,
        "",
        f"> 共 {tactics.get('total_puzzles', 0)} 道确定性真实引擎考题（seed=`{tactics.get('seed')}`），**独立诊断不参与主榜打分**。",
        "",
    ]
    header = ["Candidate", "Overall"] + cats
    lines.append("| " + " | ".join(header) + " |")
    lines.append("| " + " | ".join(["---"] * len(header)) + " |")
    for nm, rep in cands.items():
        row = [f"`{nm}`", f"**{rep['passed']}/{rep['total']} ({rep['pass_rate'] * 100:.1f}%)**"]
        by_cat = rep.get("by_category") or {}
        for cat in cats:
            cb = by_cat.get(cat)
            if cb:
                row.append(f"{cb['passed']}/{cb['total']}")
            else:
                row.append("—")
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="python -m backend.ai.benchmark",
        description="PVP Benchmark V1 — Outcome-only evaluation against heterogeneous opponents.",
    )
    ap.add_argument(
        "--mode",
        choices=("gauntlet", "round_robin"),
        default="gauntlet",
        help="gauntlet: candidates vs pool; round_robin: all participants pairwise.",
    )
    ap.add_argument(
        "--candidates",
        nargs="*",
        default=[],
        help=(
            "Candidate specs: builtin names, checkpoint paths (auto-detect Spire/AZ), "
            "or 'alias=spire:path.pt', 'alias=az_mcts:path.pt;sims=64'."
        ),
    )
    ap.add_argument(
        "--pool",
        default=None,
        choices=(*sorted(OPPONENT_POOLS), "none"),
        help="Frozen built-in opponent pool (default: v1_default when --pool-file is unset; use 'none' for custom-only).",
    )
    ap.add_argument(
        "--pool-file",
        type=Path,
        default=None,
        help="JSON config file defining a frozen neural/mixed anchor opponent pool.",
    )
    ap.add_argument(
        "--add-opponent",
        action="append",
        default=[],
        help="Append extra frozen opponent(s) to the pool (e.g. historical M0 checkpoint).",
    )
    ap.add_argument(
        "--baseline",
        default=None,
        help="Candidate name to compute exact paired delta & CI against.",
    )
    ap.add_argument(
        "--include-pool-matrix",
        action="store_true",
        help="In gauntlet mode, also run pool-vs-pool pairs so Nash Average & Elo are computed.",
    )
    ap.add_argument(
        "--include-cand-h2h",
        action="store_true",
        help="In gauntlet mode, also run pairwise candidate-vs-candidate matches and report H2H matrix/Nash/Elo.",
    )
    ap.add_argument(
        "--pool-matrix",
        type=Path,
        default=None,
        help="Load a previously exported pool_matrix.json (must match suite fingerprint & rules).",
    )
    ap.add_argument(
        "--preset",
        choices=tuple(SUITE_PRESETS.keys()),
        default="standard",
        help="Suite size preset: smoke(2), quick(8), standard(16), full(32) pairs per suite.",
    )
    ap.add_argument(
        "--suites",
        nargs="+",
        choices=ALL_SUITES,
        default=None,
        help="Override suite list (default: all 4 suites from preset).",
    )
    ap.add_argument(
        "--pairs-per-suite",
        type=int,
        default=None,
        help="Override pairs per suite from preset (each pair plays 2 side-swapped games).",
    )
    ap.add_argument("--roster-seed", type=int, default=DEFAULT_BENCH_ROSTER_SEED)
    ap.add_argument("--game-seed", type=int, default=DEFAULT_BENCH_GAME_SEED)
    ap.add_argument("--holdout-meta-count", type=int, default=DEFAULT_HOLDOUT_META_COUNT)
    ap.add_argument("--team-size", type=int, default=6)
    ap.add_argument("--max-turns", type=int, default=DEFAULT_EVAL_MAX_TURNS)
    ap.add_argument(
        "--adjudicate-cap",
        action="store_true",
        help="Use HP/lives board-score adjudication on turn cap (default: strict draw=0.5).",
    )
    ap.add_argument("--draw-margin", type=float, default=DEFAULT_DRAW_MARGIN)
    ap.add_argument("--timeout-s", type=float, default=180.0)
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--device", default="cpu")
    ap.add_argument(
        "--dump-losses",
        type=int,
        default=0,
        help="Export up to N representative losses per candidate to losses.json and report.md.",
    )
    ap.add_argument(
        "--cache",
        type=Path,
        default=None,
        help="SQLite cache file or directory for pair-level caching, crash-safe resume, and incremental runs.",
    )
    ap.add_argument(
        "--tactics",
        action="store_true",
        help="Also run the independent tactical endgame & critical-position exam (zero main-score weight).",
    )
    ap.add_argument(
        "--tactics-only",
        action="store_true",
        help="Run ONLY the tactical endgame & critical-position exam on --candidates and exit.",
    )
    ap.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Output directory for results.json, report.md, pool_matrix.json, losses.json, and tactics.json.",
    )
    ap.add_argument("--quiet", action="store_true", help="Suppress incremental progress logs.")
    ap.add_argument(
        "--list-opponents",
        action="store_true",
        help="Print all built-in opponents and pools, then exit.",
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    ensure_hash_seed()
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.list_opponents:
        safe_print("Built-in opponents:")
        for nm, sp in BUILTIN_OPPONENTS.items():
            safe_print(f"  - {nm:<24} style={sp.style_tag:<20} budget={sp.budget_tier}")
        safe_print("\nBuilt-in pools:")
        for pname, members in OPPONENT_POOLS.items():
            safe_print(f"  - {pname:<12}: {', '.join(members)}")
        return 0

    cand_specs = [parse_agent_spec(raw) for raw in (args.candidates or [])]

    if args.tactics_only:
        if not cand_specs:
            parser.error("--tactics-only requires at least one --candidates spec")
        factory = SimFactory()
        tactics_res = run_tactical_suite(cand_specs, factory=factory, device=args.device)
        tactics_md = render_tactics_markdown(tactics_res)
        safe_print("\n" + tactics_md)
        if args.out is not None:
            out_dir = args.out.resolve()
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "tactics.json").write_text(
                json.dumps(tactics_res, ensure_ascii=False, indent=2, allow_nan=False),
                encoding="utf-8",
            )
            (out_dir / "tactics.md").write_text(tactics_md, encoding="utf-8")
            safe_print(f"Saved tactical exam artifacts to {out_dir}")
        return 0
    opp_specs = []
    seen_opp: dict[str, Any] = {}

    def _append_opp(sp) -> None:
        if sp.name in seen_opp:
            if seen_opp[sp.name] != sp:
                parser.error(f"Duplicate opponent name '{sp.name}' with conflicting specs")
            return
        seen_opp[sp.name] = sp
        opp_specs.append(sp)

    eff_pool = args.pool if args.pool is not None else ("none" if args.pool_file is not None else "v1_default")
    if eff_pool != "none":
        for sp in get_pool_specs(eff_pool):
            _append_opp(sp)
    if args.pool_file is not None:
        file_specs, pool_meta = load_pool_file(args.pool_file)
        for sp in file_specs:
            _append_opp(sp)
        if pool_meta.get("skipped_optional") and not args.quiet:
            safe_print(
                f"[pool-file] Skipped missing optional anchors: {', '.join(pool_meta['skipped_optional'])}"
            )
    for raw in (args.add_opponent or []):
        _append_opp(parse_agent_spec(raw))

    if args.mode == "gauntlet" and not cand_specs:
        parser.error("gauntlet mode requires at least one --candidates spec (or use --mode round_robin)")
    if args.mode == "gauntlet" and not opp_specs:
        parser.error("gauntlet mode requires at least one opponent (--pool or --add-opponent)")
    if args.mode == "round_robin" and len(cand_specs) + len(opp_specs) < 2:
        parser.error("round_robin mode requires at least 2 participants")

    preset_cfg = SUITE_PRESETS[args.preset]
    suites = tuple(args.suites) if args.suites else tuple(preset_cfg["suites"])
    pairs_per_suite = (
        int(args.pairs_per_suite)
        if args.pairs_per_suite is not None
        else int(preset_cfg["pairs_per_suite"])
    )

    factory = SimFactory()
    pairs, suite_manifest = build_benchmark_suites(
        factory,
        suites=suites,
        pairs_per_suite=pairs_per_suite,
        roster_seed=args.roster_seed,
        game_seed=args.game_seed,
        holdout_meta_count=args.holdout_meta_count,
        team_size=args.team_size,
    )

    pool_matrix_data = None
    if args.pool_matrix is not None:
        pool_matrix_data = json.loads(args.pool_matrix.read_text(encoding="utf-8"))

    baseline_name = args.baseline
    if baseline_name is not None and baseline_name not in {c.name for c in cand_specs}:
        try:
            resolved_base = parse_agent_spec(baseline_name).name
            if resolved_base in {c.name for c in cand_specs}:
                baseline_name = resolved_base
        except ValueError:
            pass

    result = run_benchmark(
        candidates=cand_specs,
        opponents=opp_specs,
        pairs=pairs,
        suite_manifest=suite_manifest,
        mode=args.mode,
        include_pool_matrix=bool(args.include_pool_matrix),
        include_cand_h2h=bool(args.include_cand_h2h),
        pool_matrix_data=pool_matrix_data,
        baseline_name=baseline_name,
        workers=args.workers,
        device=args.device,
        max_turns=args.max_turns,
        adjudicate_cap=bool(args.adjudicate_cap),
        draw_margin=args.draw_margin,
        timeout_s=args.timeout_s,
        dump_losses=args.dump_losses,
        cache_path=args.cache,
        progress=not args.quiet,
    )

    if args.tactics:
        tactics_targets = cand_specs if cand_specs else opp_specs
        result["tactics"] = run_tactical_suite(
            tactics_targets,
            factory=factory,
            device=args.device,
        )

    report_md = render_markdown_report(result)
    safe_print("\n" + report_md)

    if args.out is not None:
        out_dir = args.out.resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "results.json").write_text(
            json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False),
            encoding="utf-8",
        )
        (out_dir / "report.md").write_text(report_md, encoding="utf-8")
        if result.get("pool_matrix_export") is not None:
            (out_dir / "pool_matrix.json").write_text(
                json.dumps(result["pool_matrix_export"], ensure_ascii=False, indent=2, allow_nan=False),
                encoding="utf-8",
            )
        if result.get("typical_losses"):
            (out_dir / "losses.json").write_text(
                json.dumps(result["typical_losses"], ensure_ascii=False, indent=2, allow_nan=False),
                encoding="utf-8",
            )
        if result.get("tactics") is not None:
            (out_dir / "tactics.json").write_text(
                json.dumps(result["tactics"], ensure_ascii=False, indent=2, allow_nan=False),
                encoding="utf-8",
            )
        safe_print(f"Saved benchmark artifacts to {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
