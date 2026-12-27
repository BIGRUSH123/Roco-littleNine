"""native/tools/coevolve.py — 局内 PPO 策略 × 局外构筑代理（含 CRN 精细培养）双向协同进化编排器。

每代 g = 1..G 执行四阶段闭环：
  Stage 1: 用当前局内策略 π_g 在 meta_pool_gen{g}.json 上采样「宏观对局 + CRN 控制变量精细培养对」
  Stage 2: 热启动微调局外代理 V_{φ_g}（宏观 BCE + 精细培养 Pairwise Delta Loss + 难例回流）
  Stage 3: 两阶段局外搜索（hybrid + scratch + Phase B 锁宠精细培养精修）+ Rust 真机回测准入 →
           生成下一代演化队伍池 meta_pool_gen{g+1}.json（严守 8 支 holdout 零污染）
  Stage 4: 设置 ROCO_META_TEAMS=meta_pool_gen{g+1}.json 启动增量 Rust PPO（π_g → π_{g+1}），
           可通过 --skip-ppo 跳过以单独运行局外主动学习迭代。
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import random
import subprocess
import sys
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT))
sys.stdout.reconfigure(encoding="utf-8")

from backend.ai.datasets.meta_teams import DEFAULT_META_TEAMS_PATH, load_meta_teams, resolve_entry_name  # noqa: E402
from backend.ai.teambuilder.searcher import (  # noqa: E402
    CandidateEvaluation,
    _species_jaccard_dist,
    verify_candidates_rust,
)
from backend.sim.factory import SimFactory  # noqa: E402


def _run_step(cmd: list[str], *, env: dict[str, str] | None = None, title: str = "") -> None:
    if title:
        print(f"\n>>> {title}", flush=True)
    print("CMD:", " ".join(cmd), flush=True)
    proc = subprocess.run(cmd, cwd=str(_ROOT), env=env)
    if proc.returncode != 0:
        raise RuntimeError(f"子步骤失败 (exit={proc.returncode}): {title or cmd[0]}")


def _normalize_team_for_meta_pool(team: dict[str, Any], *, gen: int, tag: str) -> dict[str, Any]:
    """将搜索器产出的队伍转为 meta_teams.json 标准格式，显式标注 split=train 与来源代际。"""
    out = copy.deepcopy(team)
    out["name"] = f"{team.get('name', 'coevo')}_g{gen}_{tag}"
    out["split"] = "train"
    out["source"] = f"coevo_gen{gen}"
    for sp in out["sprites"]:
        sp["name"] = resolve_entry_name(str(sp["name"]))[0]
    return out


def select_counter_targets(
    pool_path: Path,
    *,
    gen: int,
    max_targets: int = 6,
    seed: int = 42,
) -> list[str]:
    """为天敌反制（Counter-Meta）轨道挑选目标对手：优先针对最新准入的强队，不足时随机抽样环境队补齐。"""
    pool_data = json.loads(pool_path.read_text(encoding="utf-8"))
    train_teams = [
        t for t in pool_data.get("teams", []) if str(t.get("split", "train")).lower() != "holdout"
    ]
    if not train_teams:
        return []

    prev_src = f"coevo_gen{gen - 1}"
    latest_coevo = [t for t in train_teams if str(t.get("source", "")) == prev_src]
    older_coevo = [
        t for t in train_teams if str(t.get("source", "")).startswith("coevo_gen") and t not in latest_coevo
    ]
    latest_coevo.sort(key=lambda t: float(t.get("admit_rust_wr", 0.0)), reverse=True)
    older_coevo.sort(key=lambda t: float(t.get("admit_rust_wr", 0.0)), reverse=True)

    chosen: list[str] = []
    for t in latest_coevo + older_coevo:
        nm = str(t.get("name", ""))
        if nm and nm not in chosen:
            chosen.append(nm)
            if len(chosen) >= max_targets:
                return chosen

    rem = [str(t.get("name", "")) for t in train_teams if str(t.get("name", "")) not in chosen]
    rng = random.Random(seed + gen * 97)
    need = min(len(rem), max(0, max_targets - len(chosen)))
    if need > 0:
        chosen.extend(rng.sample(rem, need))
    return chosen


def admit_verified_teams_to_pool(
    base_pool_path: Path,
    out_pool_path: Path,
    search_json_paths: list[Path],
    *,
    gen: int,
    min_admit_wr: float = 0.58,
    min_jaccard_dist: float = 0.34,
    max_admit: int = 3,
    reserve_counter_slot: bool = True,
) -> list[dict[str, Any]]:
    """按真机胜率门槛与物种多样性筛选新构筑（优先保留 1 个天敌反制名额防流派坍缩），绝不改动 holdout。"""
    pool_data = json.loads(base_pool_path.read_text(encoding="utf-8"))
    existing_teams: list[dict[str, Any]] = list(pool_data.get("teams", []))
    train_existing = [t for t in existing_teams if str(t.get("split", "train")).lower() != "holdout"]

    # 收集所有通过真机回测的候选队
    scored_candidates: list[tuple[float, str, dict[str, Any]]] = []
    for spath in search_json_paths:
        if not spath.exists():
            continue
        payload = json.loads(spath.read_text(encoding="utf-8"))
        cand_by_name = {c["team"]["name"]: c["team"] for c in payload.get("candidates", [])}
        mode_tag = "counter" if "counter" in spath.stem.lower() else str(payload.get("mode", "search"))
        for bt in payload.get("backtests", []):
            rust_wr = float(bt.get("rust_mean_wr", 0.0))
            name = str(bt.get("name", ""))
            if rust_wr >= min_admit_wr and name in cand_by_name:
                scored_candidates.append((rust_wr, mode_tag, cand_by_name[name]))

    scored_candidates.sort(key=lambda x: x[0], reverse=True)
    admitted: list[dict[str, Any]] = []
    reference_pool = list(train_existing)
    used_indices: set[int] = set()

    # 若开启反制保底席位且 max_admit >= 2，优先准入 1 支达标的 counter 天敌队，避免被单一强势流派挤占
    if reserve_counter_slot and max_admit >= 2:
        for idx, (rust_wr, mode_tag, team) in enumerate(scored_candidates):
            if mode_tag != "counter":
                continue
            if all(_species_jaccard_dist(team, prev) >= min_jaccard_dist for prev in reference_pool):
                norm = _normalize_team_for_meta_pool(team, gen=gen, tag=mode_tag)
                norm["admit_rust_wr"] = round(rust_wr, 4)
                admitted.append(norm)
                reference_pool.append(norm)
                used_indices.add(idx)
                break

    for idx, (rust_wr, mode_tag, team) in enumerate(scored_candidates):
        if idx in used_indices:
            continue
        if len(admitted) >= max_admit:
            break
        if all(_species_jaccard_dist(team, prev) >= min_jaccard_dist for prev in reference_pool):
            norm = _normalize_team_for_meta_pool(team, gen=gen, tag=mode_tag)
            norm["admit_rust_wr"] = round(rust_wr, 4)
            admitted.append(norm)
            reference_pool.append(norm)

    new_pool = copy.deepcopy(pool_data)
    new_pool["teams"] = existing_teams + admitted
    out_pool_path.parent.mkdir(parents=True, exist_ok=True)
    out_pool_path.write_text(json.dumps(new_pool, ensure_ascii=False, indent=2), encoding="utf-8")
    return admitted


def main() -> int:
    parser = argparse.ArgumentParser(description="局内 PPO × 局外代理（含精细培养）协同进化编排器")
    parser.add_argument("--work-dir", default="data/teambuilder/coevo", help="协同进化实验根目录")
    parser.add_argument("--init-ppo", required=True, help="初始局内 SpireBattleNet 权重路径 (.pt)")
    parser.add_argument("--init-surrogate", default="", help="可选：初始局外代理模型权重路径 (.pt)")
    parser.add_argument("--base-train-jsonl", default="", help="可选：复用已有宏观训练集 .jsonl（如 2000 组底池）")
    parser.add_argument("--generations", type=int, default=2, help="协同进化总代数")
    parser.add_argument("--device", default="cuda")
    parser.add_argument("--num-envs", type=int, default=64)
    parser.add_argument("--seed", type=int, default=42)

    # Stage 1 采样预算
    parser.add_argument("--macro-matchups", type=int, default=400, help="每代新增宏观采样组数")
    parser.add_argument("--macro-games", type=int, default=8)
    parser.add_argument("--holdout-matchups", type=int, default=80, help="每代刷新盲测宏观组数")
    parser.add_argument("--cult-pairs", type=int, default=150, help="每代新增 CRN 精细培养训练配对数")
    parser.add_argument("--cult-val-pairs", type=int, default=40, help="每代盲测 CRN 精细培养配对数")
    parser.add_argument("--cult-games", type=int, default=16, help="精细培养每侧对局数（CRN 共用种子）")

    # Stage 2 代理模型训练
    parser.add_argument("--surrogate-epochs", type=int, default=25)
    parser.add_argument(
        "--surrogate-lr",
        type=float,
        default=0.0,
        help="代理模型学习率（0 表示自动：热启动 1e-4 防遗忘，从零训练 3e-4）",
    )
    parser.add_argument("--pair-loss-weight", type=float, default=1.5)

    # Stage 3 搜索与真机准入（含随机生态位加权 + 天敌反制轨 + train 随机抽样准入）
    parser.add_argument("--search-gens", type=int, default=30)
    parser.add_argument("--search-pop", type=int, default=64)
    parser.add_argument("--verify-top-k", type=int, default=3)
    parser.add_argument("--verify-opponents", type=int, default=12, help="准入回测从 train 池随机抽样的对手数")
    parser.add_argument("--verify-games", type=int, default=4)
    parser.add_argument("--counter-targets", type=int, default=6, help="天敌反制轨每代锁定的目标强队数")
    parser.add_argument("--min-admit-wr", type=float, default=0.58)
    parser.add_argument("--max-admit-per-gen", type=int, default=3)

    # Stage 4 增量 Rust PPO（默认参数与 7M pfsp_strong 基座完全对齐，防续训遗忘）
    parser.add_argument("--skip-ppo", action="store_true", help="跳过局内 PPO 更新，仅跑局外主动学习与精细培养迭代")
    parser.add_argument("--ppo-updates", type=int, default=300, help="每代增量 PPO 更新步数")
    parser.add_argument("--ppo-games-per-update", type=int, default=384)
    parser.add_argument("--ppo-workers", type=int, default=7)
    parser.add_argument("--ppo-envs-per-worker", type=int, default=16)
    parser.add_argument("--ppo-num-rosters", type=int, default=40)
    parser.add_argument("--ppo-opponent", default="pfsp_strong", help="PPO 对手模式（与基座对齐默认 pfsp_strong）")
    parser.add_argument("--ppo-eval-opponent", default="rule_v3", help="PPO 选模验证对手")
    parser.add_argument("--ppo-lr", type=float, default=2e-5, help="增量续训学习率（默认 2e-5 防遗忘）")
    parser.add_argument("--ppo-batch-size", type=int, default=512)
    parser.add_argument("--ppo-eval-every", type=int, default=25)
    args = parser.parse_args()

    py = sys.executable
    work = Path(args.work_dir)
    work.mkdir(parents=True, exist_ok=True)

    cur_ppo = Path(args.init_ppo)
    cur_surrogate = Path(args.init_surrogate) if args.init_surrogate else None
    cur_pool = work / "meta_pool_gen00.json"
    if not cur_pool.exists():
        cur_pool.write_text(DEFAULT_META_TEAMS_PATH.read_text(encoding="utf-8"), encoding="utf-8")

    active_bt_jsonl = work / "active_backtest.jsonl"
    macro_train_history: list[Path] = []
    if args.base_train_jsonl and Path(args.base_train_jsonl).exists():
        macro_train_history.append(Path(args.base_train_jsonl))
    cult_train_history: list[Path] = []

    for gen in range(1, args.generations + 1):
        gdir = work / f"gen_{gen:02d}"
        gdir.mkdir(parents=True, exist_ok=True)
        print(f"\n================ 协同进化 Generation {gen}/{args.generations} ================", flush=True)
        print(f"当前局内策略: {cur_ppo} | 当前队伍池: {cur_pool}", flush=True)

        macro_tr = gdir / "macro_train.jsonl"
        macro_ho = gdir / "macro_holdout.jsonl"
        cult_tr = gdir / "cult_train.jsonl"
        cult_ho = gdir / "cult_holdout.jsonl"
        surr_out = gdir / f"surrogate_gen{gen:02d}.pt"

        # Stage 1A: 宏观采样（train + holdout）
        if args.macro_matchups > 0:
            _run_step(
                [
                    py, "native/tools/train_surrogate.py", "sample",
                    "--model", str(cur_ppo),
                    "--out", str(macro_tr),
                    "--matchups", str(args.macro_matchups),
                    "--games", str(args.macro_games),
                    "--num-envs", str(args.num_envs),
                    "--split", "train",
                    "--meta-teams", str(cur_pool),
                    "--device", args.device,
                    "--seed", str(args.seed + gen * 101),
                    "--log-every", "50",
                ],
                title=f"[Gen {gen} Stage 1A] 宏观训练集采样 ({args.macro_matchups} 组)",
            )
        if args.holdout_matchups > 0:
            _run_step(
                [
                    py, "native/tools/train_surrogate.py", "sample",
                    "--model", str(cur_ppo),
                    "--out", str(macro_ho),
                    "--matchups", str(args.holdout_matchups),
                    "--games", str(args.macro_games),
                    "--num-envs", str(args.num_envs),
                    "--split", "holdout",
                    "--meta-teams", str(cur_pool),
                    "--device", args.device,
                    "--seed", str(args.seed + gen * 307 + 999),
                    "--log-every", "20",
                ],
                title=f"[Gen {gen} Stage 1B] 宏观盲测集采样 ({args.holdout_matchups} 组)",
            )

        # Stage 1C: CRN 精细培养配对采样（train + holdout）
        if args.cult_pairs > 0:
            _run_step(
                [
                    py, "native/tools/train_surrogate.py", "sample-cultivation",
                    "--model", str(cur_ppo),
                    "--out", str(cult_tr),
                    "--pairs", str(args.cult_pairs),
                    "--games", str(args.cult_games),
                    "--num-envs", str(args.num_envs),
                    "--split", "train",
                    "--meta-teams", str(cur_pool),
                    "--device", args.device,
                    "--seed", str(args.seed + gen * 503),
                    "--log-every", "25",
                ],
                title=f"[Gen {gen} Stage 1C] CRN 精细培养配对训练集采样 ({args.cult_pairs} 对 × {args.cult_games} 局)",
            )
        if args.cult_val_pairs > 0:
            _run_step(
                [
                    py, "native/tools/train_surrogate.py", "sample-cultivation",
                    "--model", str(cur_ppo),
                    "--out", str(cult_ho),
                    "--pairs", str(args.cult_val_pairs),
                    "--games", str(args.cult_games),
                    "--num-envs", str(args.num_envs),
                    "--split", "holdout",
                    "--meta-teams", str(cur_pool),
                    "--device", args.device,
                    "--seed", str(args.seed + gen * 709 + 555),
                    "--log-every", "20",
                ],
                title=f"[Gen {gen} Stage 1D] CRN 精细培养盲测集采样 ({args.cult_val_pairs} 对 × {args.cult_games} 局)",
            )

        # Stage 2: 训练/微调局外代理（滚动累积底池 + 历代宏观/精细培养 + 历史真机难例，热启动自动降 lr 防遗忘）
        if macro_tr.exists() and macro_tr not in macro_train_history:
            macro_train_history.append(macro_tr)
        if cult_tr.exists() and cult_tr not in cult_train_history:
            cult_train_history.append(cult_tr)

        tr_inputs = [str(p) for p in macro_train_history if p.exists()]
        if active_bt_jsonl.exists():
            tr_inputs.append(str(active_bt_jsonl))

        warm_start = cur_surrogate is not None and cur_surrogate.exists()
        eff_surr_lr = args.surrogate_lr if args.surrogate_lr > 0.0 else (1e-4 if warm_start else 3e-4)

        train_cmd = [
            py, "native/tools/train_surrogate.py", "train",
            "--train-data", ",".join(tr_inputs),
            "--val-data", str(macro_ho),
            "--out", str(surr_out),
            "--epochs", str(args.surrogate_epochs),
            "--lr", str(eff_surr_lr),
            "--pair-loss-weight", str(args.pair_loss_weight),
            "--device", args.device,
            "--seed", str(args.seed + gen),
        ]
        cult_inputs = [str(p) for p in cult_train_history if p.exists()]
        if cult_inputs:
            train_cmd += ["--cultivation-train", ",".join(cult_inputs)]
        if cult_ho.exists():
            train_cmd += ["--cultivation-val", str(cult_ho)]
        if warm_start:
            train_cmd += ["--init-from", str(cur_surrogate)]
        _run_step(
            train_cmd,
            title=f"[Gen {gen} Stage 2] 联合训练局外代理 (宏观×{len(tr_inputs)}文件, 精细培养×{len(cult_inputs)}文件, lr={eff_surr_lr:g})",
        )
        cur_surrogate = surr_out

        # Stage 3: 三轨反坍缩局外搜索（hybrid 随机生态位 + scratch 随机生态位 + counter 天敌反制）
        # 准入回测严格使用 train 池随机抽样对手，holdout 仅在准入后做只读泛化体检（零泄露）
        hybrid_json = gdir / "search_hybrid.json"
        scratch_json = gdir / "search_scratch.json"
        counter_json = gdir / "search_counter.json"
        counter_targets = select_counter_targets(
            cur_pool, gen=gen, max_targets=args.counter_targets, seed=args.seed
        )

        search_tracks: list[tuple[str, str, Path, int, list[str]]] = [
            (
                "hybrid",
                "hybrid",
                hybrid_json,
                11,
                ["--opponent-weight-mode", "dirichlet", "--dirichlet-alpha", "1.0", "--immigrant-ratio", "0.15"],
            ),
            (
                "scratch",
                "scratch",
                scratch_json,
                29,
                ["--opponent-weight-mode", "dirichlet", "--dirichlet-alpha", "0.7", "--immigrant-ratio", "0.20"],
            ),
        ]
        if counter_targets:
            search_tracks.append(
                (
                    "counter",
                    "scratch",
                    counter_json,
                    47,
                    ["--opponent-names", ",".join(counter_targets), "--immigrant-ratio", "0.20"],
                )
            )

        for track_label, mode_name, out_j, s_off, extra_flags in search_tracks:
            _run_step(
                [
                    py, "native/tools/search_team.py",
                    "--surrogate", str(cur_surrogate),
                    "--meta-teams", str(cur_pool),
                    "--opponent-split", "train",
                    "--mode", mode_name,
                    *extra_flags,
                    "--generations", str(args.search_gens),
                    "--pop-size", str(args.search_pop),
                    "--top-k", str(max(3, args.verify_top_k)),
                    "--device", args.device,
                    "--seed", str(args.seed + gen * 100 + s_off),
                    "--verify-model", str(cur_ppo),
                    "--verify-split", "train",
                    "--verify-opponents", str(args.verify_opponents),
                    "--verify-top-k", str(args.verify_top_k),
                    "--verify-games", str(args.verify_games),
                    "--verify-num-envs", str(args.num_envs),
                    "--out-json", str(out_j),
                    "--save-backtest-jsonl", str(active_bt_jsonl),
                ],
                title=f"[Gen {gen} Stage 3] 构筑搜索 ({track_label}) + Phase B 精细培养 + train 随机回测",
            )

        # 真机准入 → 生成下一代队伍池（优先保留 1 个天敌反制席位）
        next_pool = work / f"meta_pool_gen{gen:02d}.json"
        admitted = admit_verified_teams_to_pool(
            cur_pool,
            next_pool,
            [hybrid_json, scratch_json, counter_json],
            gen=gen,
            min_admit_wr=args.min_admit_wr,
            max_admit=args.max_admit_per_gen,
            reserve_counter_slot=True,
        )
        print(
            f"[Gen {gen}] 真机准入 {len(admitted)} 支新强队 → {next_pool}: "
            f"{[(t['name'], t.get('admit_rust_wr')) for t in admitted]}",
            flush=True,
        )

        # 只读盲测体检：用 8 支 holdout 队评估新准入队伍泛化胜率（不写入训练集、不参与准入决策）
        holdout_audit: list[dict[str, Any]] = []
        if admitted:
            ho_opps = load_meta_teams(path=next_pool, split="holdout")
            if ho_opps:
                audit_cands = [
                    CandidateEvaluation(
                        team=t,
                        fitness=float(t.get("admit_rust_wr", 0.5)),
                        mean_wr=float(t.get("admit_rust_wr", 0.5)),
                        cvar_wr=0.0,
                        min_wr=0.0,
                        win_share=0.0,
                    )
                    for t in admitted
                ]
                holdout_audit = verify_candidates_rust(
                    audit_cands,
                    ho_opps,
                    model_path=cur_ppo,
                    factory=SimFactory(),
                    games_per_opponent=args.verify_games,
                    num_envs=args.num_envs,
                    device=args.device,
                    seed=args.seed + gen * 1009 + 333,
                    save_backtest_jsonl=None,
                    split_tag="holdout_audit",
                )
                for au in holdout_audit:
                    print(
                        f"[Gen {gen} 盲测体检(只读)] {au['name']} | holdout_wr={au['rust_mean_wr']:.1%} "
                        f"(min={au['rust_min_wr']:.1%})",
                        flush=True,
                    )
        cur_pool = next_pool

        # Stage 4: 增量 Rust PPO（π_g → π_{g+1}，与 7M pfsp_strong 基座超参对齐）
        next_ppo = cur_ppo
        if not args.skip_ppo:
            ppo_out = gdir / "ppo"
            ppo_env = dict(os.environ)
            ppo_env["ROCO_META_TEAMS"] = str(cur_pool.resolve())
            eval_every = max(1, min(args.ppo_eval_every, args.ppo_updates))
            _run_step(
                [
                    py, "-m", "backend.ai.training.ppo.cli",
                    "--out", str(ppo_out),
                    "--resume", str(cur_ppo),
                    "--roster-mode", "mixed",
                    "--num-rosters", str(args.ppo_num_rosters),
                    "--random-frac", "0.4",
                    "--random-lead",
                    "--opponent", str(args.ppo_opponent),
                    "--eval-opponent", str(args.ppo_eval_opponent),
                    "--max-snapshots", "12",
                    "--rust-env",
                    "--batched-gpu",
                    "--bf16-train",
                    "--warmup-steps", "10",
                    "--updates", str(args.ppo_updates),
                    "--games-per-update", str(args.ppo_games_per_update),
                    "--workers", str(args.ppo_workers),
                    "--envs-per-worker", str(args.ppo_envs_per_worker),
                    "--batch-size", str(args.ppo_batch_size),
                    "--lr", str(args.ppo_lr),
                    "--entropy-coef", "0.008",
                    "--entropy-min", "0.003",
                    "--ema-decay", "0.98",
                    "--restart-frac", "0.25",
                    "--eval-every", str(eval_every),
                    "--max-eval-pairs", "64",
                    "--seed", str(args.seed + gen * 10007),
                ],
                env=ppo_env,
                title=f"[Gen {gen} Stage 4] 增量 Rust PPO 局内策略进化 (ROCO_META_TEAMS={cur_pool.name})",
            )
            best_pt = ppo_out / "model_best.pt"
            ema_pt = ppo_out / "model_ema.pt"
            latest_pt = ppo_out / "model_latest.pt"
            if best_pt.exists():
                next_ppo = best_pt
            elif ema_pt.exists():
                next_ppo = ema_pt
            elif latest_pt.exists():
                next_ppo = latest_pt
            cur_ppo = next_ppo

        summary = {
            "gen": gen,
            "surrogate": str(cur_surrogate),
            "meta_pool": str(cur_pool),
            "counter_targets": counter_targets,
            "admitted_teams": [
                {"name": t["name"], "admit_rust_wr": t.get("admit_rust_wr")} for t in admitted
            ],
            "holdout_audit": [
                {"name": a["name"], "holdout_wr": a["rust_mean_wr"], "holdout_min_wr": a["rust_min_wr"]}
                for a in holdout_audit
            ],
            "next_ppo": str(cur_ppo),
            "skipped_ppo": bool(args.skip_ppo),
        }
        (gdir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Generation {gen} 完成 → {gdir / 'summary.json'}", flush=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
