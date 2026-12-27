"""native/tools/search_team.py — 局外构筑搜索与 Rust 真机回测 CLI。

示例：
  1) 面向 train 53 支环境池搜出 Top-5 高胜率构筑并保存 JSON：
     .\\env\\python.exe native/tools/search_team.py \\
       --surrogate checkpoints/teambuilder/surrogate_v2.pt \\
       --opponent-split train --mode hybrid --generations 25 --top-k 5 \\
       --out-json data/teambuilder/searched_top5.json

  2) 搜完立刻用真实 Rust 引擎 + 冻结 PPO 在盲测 holdout 8 队上回测 Top-2 并回流主动学习数据：
     .\\env\\python.exe native/tools/search_team.py \\
       --surrogate checkpoints/teambuilder/surrogate_v2.pt \\
       --opponent-split train --mode scratch --generations 30 --top-k 3 \\
       --verify-model checkpoints/overnight_7m_legacy_pfsp_strong_part3_rust/model_best.pt \\
       --verify-split holdout --verify-top-k 2 --verify-games 4 \\
       --save-backtest-jsonl data/teambuilder/backtest_active.jsonl
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import torch

_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT))
sys.stdout.reconfigure(encoding="utf-8")

from backend.ai.datasets.meta_teams import load_meta_teams  # noqa: E402
from backend.ai.datasets.pruning_table import load_pruning_table  # noqa: E402
from backend.ai.teambuilder.searcher import (  # noqa: E402
    SearchConfig,
    search_teams_with_surrogate,
    verify_candidates_rust,
)
from backend.ai.teambuilder.surrogate import TeamMatchupSurrogate  # noqa: E402
from backend.sim.factory import SimFactory  # noqa: E402


def _format_team_brief(ev) -> str:
    t = ev.team
    lines = [
        f"=== {t['name']} | 道具: {t['item']} | "
        f"fit={ev.fitness:.4f} | mean_wr={ev.mean_wr:.1%} | cvar25={ev.cvar_wr:.1%} | "
        f"min_wr={ev.min_wr:.1%} | 优势对局率={ev.win_share:.1%} ==="
    ]
    for idx, sp in enumerate(t["sprites"], start=1):
        iv_str = "/".join(sp.get("iv_fixed") or [])
        sk_str = "、".join(sp["skills"])
        lines.append(
            f"  {idx}. {sp['name']}（血脉:{sp['bloodline']} | 性格:{sp['nature_fixed']} | 个体:{iv_str}）: {sk_str}"
        )
    worst_str = ", ".join(f"{n}:{w:.1%}" for n, w in ev.worst_matchups)
    best_str = ", ".join(f"{n}:{w:.1%}" for n, w in ev.best_matchups)
    lines.append(f"  最难对局: {worst_str}")
    lines.append(f"  最稳对局: {best_str}")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="局外构筑演化搜索与真机回测工具")
    parser.add_argument("--surrogate", required=True, help="胜率代理模型权重路径 (.pt)")
    parser.add_argument("--opponent-split", choices=["train", "holdout", "all"], default="train")
    parser.add_argument("--opponent-name", default="", help="可选：只针对包含该关键词的环境队做定向克制搜索")
    parser.add_argument("--mode", choices=["hybrid", "scratch", "polish"], default="hybrid")
    parser.add_argument("--seed-team-name", default="", help="polish 模式下指定要精修的 train 环境队名称关键词")
    parser.add_argument("--generations", type=int, default=25)
    parser.add_argument("--pop-size", type=int, default=48)
    parser.add_argument("--elite-k", type=int, default=12)
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--cvar-weight", type=float, default=0.25)
    parser.add_argument("--polish-steps", type=int, default=12)
    parser.add_argument("--all-tiers", action="store_true", help="搜索时包含 tier2 精灵")
    parser.add_argument("--device", default="cuda")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--out-json", default="", help="可选：保存搜出的 Top-K 构筑 JSON")

    # 可选 Rust 真机回测
    parser.add_argument("--verify-model", default="", help="可选：冻结局内 PPO 权重路径，开启真机回测")
    parser.add_argument("--verify-split", choices=["train", "holdout"], default="holdout")
    parser.add_argument("--verify-top-k", type=int, default=2)
    parser.add_argument("--verify-opponents", type=int, default=8)
    parser.add_argument("--verify-games", type=int, default=4)
    parser.add_argument("--verify-num-envs", type=int, default=64)
    parser.add_argument("--save-backtest-jsonl", default="", help="可选：将真机回测结果追加写入 .jsonl 用于主动学习")
    args = parser.parse_args()

    device = args.device
    if device == "cuda" and not torch.cuda.is_available():
        device = "cpu"

    factory = SimFactory()
    table = load_pruning_table()
    model, vocab, _ = TeamMatchupSurrogate.load(args.surrogate, device=device)

    opp_pool = load_meta_teams(split=args.opponent_split)
    if args.opponent_name:
        opp_pool = [t for t in opp_pool if args.opponent_name in str(t.get("name", ""))]
        if not opp_pool:
            raise ValueError(f"未找到名称包含 '{args.opponent_name}' 的对手队伍")

    train_pool = load_meta_teams(split="train")
    seed_team = None
    if args.mode == "polish":
        if args.seed_team_name:
            matched = [t for t in train_pool if args.seed_team_name in str(t.get("name", ""))]
            if not matched:
                raise ValueError(f"未找到名称包含 '{args.seed_team_name}' 的种子队伍")
            seed_team = matched[0]
        else:
            seed_team = train_pool[0]

    cfg = SearchConfig(
        mode=args.mode,
        generations=args.generations,
        pop_size=args.pop_size,
        elite_k=args.elite_k,
        top_k=args.top_k,
        cvar_weight=args.cvar_weight,
        polish_steps=args.polish_steps,
        tier1_only=not args.all_tiers,
        seed=args.seed,
    )

    print(
        f"启动局外搜索: mode={cfg.mode}, opps={len(opp_pool)} ({args.opponent_split}), "
        f"gens={cfg.generations}, pop={cfg.pop_size}, cvar_w={cfg.cvar_weight}, device={device}",
        flush=True,
    )
    results = search_teams_with_surrogate(
        model,
        vocab,
        factory,
        opp_pool,
        cfg=cfg,
        seed_pool=train_pool,
        seed_team=seed_team,
        table=table,
        device=device,
        verbose=True,
    )

    print("\n" + "\n\n".join(_format_team_brief(ev) for ev in results), flush=True)

    payload: dict = {
        "surrogate": str(args.surrogate),
        "mode": cfg.mode,
        "opponent_split": args.opponent_split,
        "num_opponents": len(opp_pool),
        "candidates": [
            {
                "team": ev.team,
                "fitness": ev.fitness,
                "mean_wr": ev.mean_wr,
                "cvar_wr": ev.cvar_wr,
                "min_wr": ev.min_wr,
                "win_share": ev.win_share,
                "worst_matchups": ev.worst_matchups,
                "best_matchups": ev.best_matchups,
            }
            for ev in results
        ],
    }

    if args.verify_model:
        v_opps = load_meta_teams(split=args.verify_split)[: max(1, args.verify_opponents)]
        v_cands = results[: max(1, min(args.verify_top_k, len(results)))]
        print(
            f"\n启动 Rust 真机回测: top_k={len(v_cands)} vs {len(v_opps)} 支 {args.verify_split} 队 "
            f"(每对 {args.verify_games} 局, envs={args.verify_num_envs})...",
            flush=True,
        )
        backtests = verify_candidates_rust(
            v_cands,
            v_opps,
            model_path=args.verify_model,
            factory=factory,
            games_per_opponent=args.verify_games,
            num_envs=args.verify_num_envs,
            device=device,
            seed=args.seed + 777,
            save_backtest_jsonl=args.save_backtest_jsonl or None,
            split_tag=args.verify_split,
        )
        payload["backtests"] = backtests
        for bt in backtests:
            print(
                f"[真机回测] {bt['name']} | 代理预测={bt['surrogate_mean_wr']:.1%} "
                f"vs 真机实测({args.verify_split})={bt['rust_mean_wr']:.1%} "
                f"(min={bt['rust_min_wr']:.1%}, 优势对局率={bt['rust_win_share']:.1%}, "
                f"{bt['games_per_sec']:.2f} games/s)",
                flush=True,
            )

    if args.out_json:
        out_p = Path(args.out_json)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n搜索结果已保存 → {out_p}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
