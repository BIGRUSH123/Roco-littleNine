"""native/tools/search_team.py — 局外构筑搜索、锁宠精细培养精修与 Rust 真机回测 CLI。"""
from __future__ import annotations

import argparse
import json
import random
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
    verify_cultivation_delta_rust,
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
    parser = argparse.ArgumentParser(description="局外构筑演化搜索、精细培养精修与真机回测工具")
    parser.add_argument("--surrogate", required=True, help="胜率代理模型权重路径 (.pt)")
    parser.add_argument("--meta-teams", default="", help="可选：自定义 meta_teams.json 路径（如协同进化池）")
    parser.add_argument("--opponent-split", choices=["train", "holdout", "all"], default="train")
    parser.add_argument("--opponent-name", default="", help="可选：只针对包含该关键词的环境队做定向克制搜索")
    parser.add_argument("--opponent-names", default="", help="可选：逗号分隔的目标环境队名称列表（用于天敌反制搜索）")
    parser.add_argument("--mode", choices=["hybrid", "scratch", "polish"], default="hybrid")
    parser.add_argument("--seed-team-name", default="", help="polish 模式下指定要精修的 train 环境队名称关键词")
    parser.add_argument("--lock-species", action="store_true", help="polish 模式下锁死 6 只精灵物种，仅优化技能/血脉/个体/性格")
    parser.add_argument("--generations", type=int, default=25)
    parser.add_argument("--pop-size", type=int, default=48)
    parser.add_argument("--elite-k", type=int, default=12)
    parser.add_argument("--top-k", type=int, default=5)
    parser.add_argument("--cvar-weight", type=float, default=0.25)
    parser.add_argument("--opponent-weight-mode", choices=["uniform", "dirichlet"], default="uniform", help="对手池加权方式：uniform 或 dirichlet 随机生态位加权")
    parser.add_argument("--dirichlet-alpha", type=float, default=1.0, help="Dirichlet 随机加权浓度系数（越小生态位越聚焦）")
    parser.add_argument("--immigrant-ratio", type=float, default=0.15, help="演化每代注入随机新个体的比例")
    parser.add_argument("--polish-steps", type=int, default=12)
    parser.add_argument("--cultivation-polish-steps", type=int, default=8, help="Phase B 锁宠精细培养精修轮数")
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
    parser.add_argument("--verify-cultivation-delta", action="store_true", help="polish 模式下用 CRN 对比精修前后真机胜率增益")
    parser.add_argument("--save-backtest-jsonl", default="", help="可选：将真机回测结果追加写入 .jsonl 用于主动学习")
    args = parser.parse_args()

    device = args.device
    if device == "cuda" and not torch.cuda.is_available():
        device = "cpu"

    meta_path = args.meta_teams or None
    factory = SimFactory()
    table = load_pruning_table()
    model, vocab, _ = TeamMatchupSurrogate.load(args.surrogate, device=device)

    opp_pool = load_meta_teams(path=meta_path, split=args.opponent_split)
    if args.opponent_names:
        wanted = {x.strip() for x in args.opponent_names.split(",") if x.strip()}
        opp_pool = [
            t for t in opp_pool if str(t.get("name", "")) in wanted or any(w in str(t.get("name", "")) for w in wanted)
        ]
        if not opp_pool:
            raise ValueError(f"未找到匹配 --opponent-names={args.opponent_names!r} 的对手队伍")
    elif args.opponent_name:
        opp_pool = [t for t in opp_pool if args.opponent_name in str(t.get("name", ""))]
        if not opp_pool:
            raise ValueError(f"未找到名称包含 '{args.opponent_name}' 的对手队伍")

    train_pool = load_meta_teams(path=meta_path, split="train")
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
        opponent_weight_mode=args.opponent_weight_mode,
        dirichlet_alpha=args.dirichlet_alpha,
        immigrant_ratio=args.immigrant_ratio,
        polish_steps=args.polish_steps,
        cultivation_polish_steps=args.cultivation_polish_steps,
        lock_species=bool(args.lock_species and args.mode == "polish"),
        tier1_only=not args.all_tiers,
        seed=args.seed,
    )

    print(
        f"启动局外搜索: mode={cfg.mode} (lock_species={cfg.lock_species}), opps={len(opp_pool)} ({args.opponent_split}), "
        f"opp_w={cfg.opponent_weight_mode}(a={cfg.dirichlet_alpha}), imm={cfg.immigrant_ratio:.0%}, "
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
        "lock_species": cfg.lock_species,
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
        all_v_opps = load_meta_teams(path=meta_path, split=args.verify_split)
        n_v = max(1, min(len(all_v_opps), args.verify_opponents))
        if len(all_v_opps) > n_v:
            v_opps = random.Random(args.seed + 777).sample(all_v_opps, n_v)
        else:
            v_opps = all_v_opps
        if args.verify_cultivation_delta and seed_team is not None and results:
            print(
                f"\n启动 CRN 精细培养精修前后真机对比 vs {len(v_opps)} 支 {args.verify_split} 队 "
                f"(每对 {args.verify_games} 局, 共用随机种子)...",
                flush=True,
            )
            delta_res = verify_cultivation_delta_rust(
                seed_team,
                results[0].team,
                v_opps,
                model_path=args.verify_model,
                factory=factory,
                games_per_opponent=args.verify_games,
                num_envs=args.verify_num_envs,
                device=device,
                seed=args.seed + 888,
            )
            payload["cultivation_delta"] = delta_res
            print(
                f"[CRN培养对比] 原版={delta_res['base_mean_wr']:.1%} → 精修后={delta_res['polished_mean_wr']:.1%} "
                f"(Δ={delta_res['delta_wr']:+.1%}, 改善对局={delta_res['improved_opponents']}/{delta_res['num_opponents']}, "
                f"{delta_res['games_per_sec']:.2f} games/s)",
                flush=True,
            )
        else:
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
