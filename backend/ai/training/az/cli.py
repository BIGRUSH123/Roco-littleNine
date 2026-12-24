"""backend/ai/training/az/cli.py — AlphaZero 风格自我博弈强化学习训练 CLI 入口

用法:
    python -m backend.ai.training.az.cli                         # 默认参数 RL 训练
    python -m backend.ai.training.az.cli --iterations 10         # 10轮迭代
    python -m backend.ai.training.az.cli --battles 200 --sims 400  # 每轮200局, 400次模拟
    python -m backend.ai.training.az.cli --resume model.pt       # 继续训练

核心实现已拆分为：
    - backend.ai.training.az.selfplay : 配队采样、MCTSAgent 与自我博弈数据收集
    - backend.ai.training.az.learner  : 训练循环、样本落盘与模型克隆
    - backend.ai.training.az.gating   : 配对门控评估与候选回滚
"""

from __future__ import annotations

import argparse
import copy
import multiprocessing as mp
import os
import time
import warnings
from datetime import datetime
from pathlib import Path

import numpy as np
import torch

warnings.filterwarnings(
    "ignore",
    message="The PyTorch API of nested tensors is in prototype stage.*",
    category=UserWarning,
)

from backend.ai.models.az.vocab import VOCAB_SIZE
from backend.ai.search.evaluator import TorchEvaluator
from backend.ai.search.mcts import NetworkPolicyAgent
from backend.ai.shared.console import safe_print as _console_print
from backend.ai.shared.outcome import (
    DEFAULT_DRAW_MARGIN,
    DEFAULT_EVAL_MAX_TURNS,
    DEFAULT_SELFPLAY_MAX_TURNS,
    battle_outcome_a,
    format_reason_counts,
)
from backend.ai.training.az import selfplay as _selfplay
from backend.ai.training.az.gating import (
    _EVAL_GAME_SEED,
    _EVAL_ROSTER_SEED,
    EvalMatchup,
    _build_eval_battle,
    _eval_roster_rng,
    _gate_decision,
    _paired_eval_tasks,
    _PairedGateTracker,
    _play_one_eval_game,
    _random_eval_matchup,
    _restore_rejected_candidate,
    _seed_eval_game,
    evaluate,
    evaluate_parallel,
)
from backend.ai.training.az.learner import (
    _clone_model,
    _dump_round_samples,
    _grouped_train_val_indices,
    _round_samples_path,
    _value_classes,
    train_rl,
)
from backend.ai.training.az.selfplay import (
    _META_FRAC,
    _OPTIMAL_FRAC,
    _ROLE_CACHE,
    _SKILL_TYPE_CACHE,
    _TEAM_TEMPLATES,
    _TEMPLATE_WEIGHTS,
    DEFAULT_LEAF_VALUE_SCALE,
    DEFAULT_MCTS_LEAF_BATCH_SIZE,
    PROJECT_ROOT,
    MCTSAgent,
    _load_sprite_skills,
    _maybe_meta_team,
    _play_one_rl_battle,
    _random_item,
    _random_teams,
    _reference_by_number,
    _sample_action,
    _skill_type,
    _sprite_roles,
    _timestamp_print,
    collect_rl_samples,
    collect_rl_samples_parallel,
    plan_leaf_value,
)
from backend.ai.training.battle_log import BattleLogWriter
from backend.sim.factory import SimFactory

__all__ = [
    "PROJECT_ROOT",
    "DEFAULT_MCTS_LEAF_BATCH_SIZE",
    "DEFAULT_LEAF_VALUE_SCALE",
    "EvalMatchup",
    "MCTSAgent",
    "TorchEvaluator",
    "NetworkPolicyAgent",
    "battle_outcome_a",
    "plan_leaf_value",
    "collect_rl_samples",
    "collect_rl_samples_parallel",
    "train_rl",
    "evaluate",
    "evaluate_parallel",
    "_META_FRAC",
    "_OPTIMAL_FRAC",
    "_EVAL_ROSTER_SEED",
    "_EVAL_GAME_SEED",
    "_ROLE_CACHE",
    "_SKILL_TYPE_CACHE",
    "_TEAM_TEMPLATES",
    "_TEMPLATE_WEIGHTS",
    "_timestamp_print",
    "_load_sprite_skills",
    "_random_item",
    "_reference_by_number",
    "_skill_type",
    "_sprite_roles",
    "_maybe_meta_team",
    "_random_teams",
    "_sample_action",
    "_play_one_rl_battle",
    "_value_classes",
    "_grouped_train_val_indices",
    "_clone_model",
    "_round_samples_path",
    "_dump_round_samples",
    "_random_eval_matchup",
    "_paired_eval_tasks",
    "_eval_roster_rng",
    "_seed_eval_game",
    "_build_eval_battle",
    "_restore_rejected_candidate",
    "_gate_decision",
    "_PairedGateTracker",
    "_play_one_eval_game",
    "main",
]


def main():
    from backend.ai.shared.determinism import ensure_hash_seed
    ensure_hash_seed()

    parser = argparse.ArgumentParser(description="AlphaZero 风格 RL 训练")
    parser.add_argument("--battles", type=int, default=200,
                        help="每轮迭代自我博弈局数 (default: 200)")
    parser.add_argument("--sims", type=int, default=200,
                        help="MCTS 每步模拟次数 (default: 200)")
    parser.add_argument("--iterations", type=int, default=5,
                        help="RL 迭代轮数 (default: 5)")
    parser.add_argument("--epochs", type=int, default=20,
                        help="每轮训练 epoch 数 (default: 20)")
    parser.add_argument("--batch-size", type=int, default=256)
    parser.add_argument("--lr", type=float, default=1e-3)
    parser.add_argument("--hidden", type=str, default="256,128")
    parser.add_argument("--dropout", type=float, default=0.0)
    parser.add_argument("--resume", type=str, default="")
    parser.add_argument("--base-model", type=str,
                        default="",
                        help="基座模型路径（无 --resume 时从此权重加载而非随机初始化）")
    parser.add_argument("--device", type=str, default="")
    parser.add_argument("--data-cache", type=str, default="",
                        help="监督模式: 预生成数据缓存路径")
    parser.add_argument("--temperature", type=float, default=1.0,
                        help="自我博弈动作采样温度 (default: 1.0)")
    parser.add_argument("--temp-decay", type=float, default=0.9,
                        help="温度衰减率，每轮乘以该值。设 1.0 取消衰减 (default: 0.9)")
    parser.add_argument("--weight-decay", type=float, default=1e-4,
                        help="L2 正则系数 (default: 1e-4)")
    parser.add_argument("--policy-loss-weight", type=float, default=1.0,
                        help="策略损失权重 (default: 1.0)")
    parser.add_argument("--buffer", type=int, default=5,
                        help="经验回放缓冲：严格保留最近 N 轮完整自我博弈数据 (default: 5)")
    parser.add_argument("--eval-games", type=int, default=20,
                        help="每轮门控评估对局数，0=关闭门控 (default: 20)")
    parser.add_argument("--eval-sims", type=int, default=100,
                        help="门控评估时每步 MCTS 模拟次数 (default: 100)")
    parser.add_argument("--eval-workers", type=int, default=0,
                        help="门控评估并行 worker 数 (default: 0=自动跟随 --workers)")
    parser.add_argument("--gate", type=float, default=0.55,
                        help="晋升阈值：候选胜率≥该值才替换最优模型 (default: 0.55)")
    parser.add_argument("--selfplay-model", choices=("best", "latest"), default="latest",
                        help="用哪个模型产生自博弈数据 (default: latest)")
    parser.add_argument("--rollback", action="store_true",
                        help="门控失败时把候选权重和优化器动量回滚到 best（旧行为）")
    parser.add_argument("--eval-candidate-leaf-weight", type=float, default=-1.0,
                        help="门控里候选侧搜索的叶节点权重；-1 = 跟随 --leaf-value-weight")
    parser.add_argument("--eval-best-leaf-weight", type=float, default=-1.0,
                        help="门控里 best 侧搜索的叶节点权重；-1 = 跟随 --leaf-value-weight")
    parser.add_argument("--root-noise", type=float, default=0.05,
                        help="自我博弈根节点 Dirichlet 噪声强度 (default: 0.05)")
    parser.add_argument("--leaf-value-weight", type=float, default=0.0,
                        help="启发式叶值混合权重，0 = 纯网络价值（默认）")
    parser.add_argument("--leaf-value-scale", type=float, default=DEFAULT_LEAF_VALUE_SCALE,
                        help=f"附加估值 → (-1,1) 的 tanh 缩放系数 (default: {DEFAULT_LEAF_VALUE_SCALE})")
    parser.add_argument("--workers", type=int, default=1,
                        help="自我博弈并行 worker 数 (default: 1=串行)")
    parser.add_argument("--batched-inference", action="store_true",
                        help="多 worker 时由主进程 CUDA 批量推理（需 workers>1）")
    parser.add_argument("--inference-batch-size", type=int, default=128,
                        help="批量推理最大 batch (default: 128)")
    parser.add_argument("--inference-timeout-ms", type=float, default=5.0,
                        help="攒 batch 等待毫秒 (default: 5)")
    parser.add_argument("--leaf-batch-size", type=int, default=DEFAULT_MCTS_LEAF_BATCH_SIZE,
                        help=f"MCTS 叶节点批量评估大小；1=串行路径 (default: {DEFAULT_MCTS_LEAF_BATCH_SIZE})")
    parser.add_argument("--mcts-parallel", action="store_true",
                        help="启用 MCTS 根并行（每次搜索并行化，预期 2x 加速）")
    parser.add_argument("--mcts-workers", type=int, default=4,
                        help="MCTS 根并行 worker 数 (default: 4)")
    parser.add_argument("--progress-every", type=int, default=10,
                        help="自我博弈每 N 局打印进度 (default: 10)")
    parser.add_argument("--worker-stall-timeout", type=float, default=600.0,
                        help="并行采样/评估卡死判定秒数 (default: 600)")
    parser.add_argument("--game-budget-s", type=float, default=0.0,
                        help="自我博弈单局 wall-clock 上限（秒）；0 = 沿用旧默认")
    parser.add_argument("--no-dump-samples", action="store_true",
                        help="不把每轮自我博弈的样本落盘到 checkpoints/<run>/samples/round{N}.npz")
    parser.add_argument("--max-turns", type=int, default=DEFAULT_SELFPLAY_MAX_TURNS,
                        help=f"自我博弈单局回合上限 (default: {DEFAULT_SELFPLAY_MAX_TURNS})")
    parser.add_argument("--eval-max-turns", type=int, default=DEFAULT_EVAL_MAX_TURNS,
                        help=f"门控评估单局回合上限 (default: {DEFAULT_EVAL_MAX_TURNS})")
    parser.add_argument("--draw-margin", type=float, default=DEFAULT_DRAW_MARGIN,
                        help=f"打满回合时局面分差低于此值记平局 (default: {DEFAULT_DRAW_MARGIN})")
    parser.add_argument("--gamma", type=float, default=1.0,
                        help="回合衰减因子 (default: 1.0)")
    parser.add_argument("--tanh-k", type=float, default=0.0,
                        help="tanh 软裁决缩放系数 (default: 0)")
    parser.add_argument("--mirror-frac", type=float, default=0.0,
                        help="镜像迭代比例 (default: 0)")
    parser.add_argument("--meta-frac", type=float, default=0.6,
                        help="meta 原型队采样概率 (default: 0.6)")
    parser.add_argument("--bc-init", type=str, default="",
                        help="BC 预训练权重路径：自博弈微调前加载（default: 关闭）")
    parser.add_argument("--log-dir", type=str, default="backend/engine/ai/log",
                        help="训练日志目录 (default: backend/engine/ai/log)")
    parser.add_argument("--no-log", action="store_true",
                        help="关闭自动日志记录")
    parser.add_argument("--run-name", type=str, default="",
                        help="实验批次名称，模型和日志自动存入对应子目录 (如 --run-name resnet_v1)")
    args = parser.parse_args()

    device = args.device or ("cuda" if torch.cuda.is_available() else "cpu")

    # meta 采样概率传给 spawn 子进程并同步到 selfplay 模块
    global _META_FRAC
    os.environ["ROCO_META_FRAC"] = str(args.meta_frac)
    _META_FRAC = args.meta_frac
    _selfplay._META_FRAC = args.meta_frac

    eval_workers = args.eval_workers if args.eval_workers > 0 else args.workers

    logger = None
    battle_log = None
    run_name = args.run_name.strip() if args.run_name else ""
    if run_name:
        print(f"实验批次: {run_name}")

    log_dir = args.log_dir
    checkpoints_dir = "checkpoints"

    def _log(msg: str) -> None:
        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        timestamped_msg = f"[{timestamp}] {msg}"
        _console_print(timestamped_msg, flush=True)
        if logger is not None:
            logger.info(msg)

    if run_name:
        log_dir = f"{args.log_dir}/{run_name}"
        checkpoints_dir = f"checkpoints/{run_name}"

    if not args.no_log:
        from backend.ai.training.run_logger import RunLogger
        log_params = {
            "mode": "rl", "device": device,
            "iterations": args.iterations, "battles": args.battles,
            "sims": args.sims, "epochs": args.epochs,
            "batch_size": args.batch_size, "lr": args.lr,
            "hidden": args.hidden, "buffer": args.buffer,
            "eval_games": args.eval_games, "eval_sims": args.eval_sims,
            "gate": args.gate, "max_turns": args.max_turns,
            "eval_max_turns": args.eval_max_turns, "draw_margin": args.draw_margin,
            "workers": args.workers, "eval_workers": eval_workers,
            "leaf_batch_size": args.leaf_batch_size,
            "weight_decay": args.weight_decay,
            "policy_loss_weight": args.policy_loss_weight,
            "dropout": args.dropout,
            "mirror_frac": args.mirror_frac,
            "run_name": run_name,
        }
        logger = RunLogger(log_dir, params=log_params)
        battle_log = BattleLogWriter(log_dir, run_id=logger.run_id)

    _log(f"设备: {device}")

    _log("加载精灵技能数据...")
    sprite_skills = _load_sprite_skills()
    _log(f"  可用精灵: {len(sprite_skills)}")

    factory = SimFactory()
    hidden = tuple(int(h) for h in args.hidden.split(","))

    from backend.ai.models.az.model import ModularBattleNet
    from backend.ai.training.replay_buffer import RecentIterationsReplayBuffer

    if args.resume:
        _log(f"加载模型: {args.resume}")
        model = ModularBattleNet.load(args.resume, device=device)
    elif args.bc_init:
        _log(f"加载 BC 预训练权重: {args.bc_init}（按检查点结构加载，保留其架构开关）")
        model = ModularBattleNet.load(args.bc_init, device=device)
        want = hidden[0] if hidden else 256
        if model.trunk_dim != want:
            _log(f"  注意: 检查点 trunk_dim={model.trunk_dim}，与 --hidden {want} 不一致 → 以检查点为准")
        if getattr(model, "slot_pool", False) or getattr(model, "aux_heads", False) \
                or getattr(model, "history", 0):
            _log(f"  可选件: slot_pool={model.slot_pool} aux_heads={model.aux_heads}"
                 f"(dim={model.aux_dim}) history={model.history}")
        if args.dropout != model.dropout_val:
            _log(f"  注意: --dropout {args.dropout} 不覆盖检查点里的 {model.dropout_val}"
                 f"（dropout 是结构件，随检查点）")
    elif args.base_model and Path(args.base_model).exists():
        _log(f"加载基座模型: {args.base_model}")
        model = ModularBattleNet.load(args.base_model, device=device)
    else:
        if args.base_model:
            _log(f"基座模型未找到: {args.base_model}，使用随机初始化")
        model = ModularBattleNet(
            trunk_dim=hidden[0] if hidden else 256,
            num_blocks=4,
            dropout=args.dropout,
            vocab_size=VOCAB_SIZE,
            with_attention=True,
        )
    model.to(device)
    _log("模型类型: ModularBattleNet (模块化+残差+注意力)")
    _log(f"模型参数量: {model.num_params:,}")

    best_model = _clone_model(model, device)
    Path(checkpoints_dir).mkdir(parents=True, exist_ok=True)
    from backend.ai.training.baseline import preserve_initial_baseline

    m0_path, m0_created = preserve_initial_baseline(model, checkpoints_dir)
    _log(f"冻结 M0 对照: {m0_path}（{'新建' if m0_created else '保留已有，不覆盖'}）")
    best_ckpt = f"{checkpoints_dir}/model_rl_best.pt"

    replay = RecentIterationsReplayBuffer(keep_iterations=args.buffer)
    best_iteration: int | None = None

    mcts_pool = None
    if args.mcts_parallel:
        mcts_pool = mp.Pool(args.mcts_workers)
        _log(f"🚀 MCTS 并行化已启用: {args.mcts_workers} workers")
        _log("   预期加速: ~2x, 推荐模拟次数: 800+")

    eval_cand_leaf = (args.leaf_value_weight if args.eval_candidate_leaf_weight < 0
                      else args.eval_candidate_leaf_weight)
    eval_best_leaf = (args.leaf_value_weight if args.eval_best_leaf_weight < 0
                      else args.eval_best_leaf_weight)

    optimizer = torch.optim.Adam(model.parameters(), lr=args.lr, weight_decay=args.weight_decay)
    total_steps = args.iterations * args.epochs
    scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(
        optimizer, T_max=total_steps, eta_min=args.lr * 0.1,
    )

    for iteration in range(1, args.iterations + 1):
        iteration_started = time.time()
        _log(f"\n{'=' * 60}")
        _log(f"RL 迭代 {iteration}/{args.iterations}")
        _log(f"{'=' * 60}")

        all_mirror = args.mirror_frac > 0 and iteration <= int(args.iterations * args.mirror_frac)
        if all_mirror:
            _log("  镜像迭代：全部对局使用相同阵容")

        if args.mirror_frac > 0:
            transition_iteration = int(args.iterations * args.mirror_frac) + 1
            if iteration == transition_iteration:
                warmup_lr = args.lr * 0.8
                for param_group in optimizer.param_groups:
                    param_group["lr"] = warmup_lr
                remaining_steps = (args.iterations - iteration + 1) * args.epochs
                scheduler = torch.optim.lr_scheduler.CosineAnnealingLR(
                    optimizer, T_max=remaining_steps, eta_min=args.lr * 0.1,
                )
                _log(
                    f"\n  [Phase Shift] 镜像迭代结束，切换数据分布，执行学习率预热 (Warmup)\n"
                    f"  当前 LR 拉升至 {warmup_lr:.2e}\n"
                )

        gen_model = model if args.selfplay_model == "latest" else best_model
        temp = args.temperature * (args.temp_decay ** (iteration - 1))
        effective_sims = max(args.sims, 50) if all_mirror else args.sims
        use_parallel = args.batched_inference and args.workers > 1
        mode = f"{args.workers} workers + 批量推理" if use_parallel else "串行"
        _log(f"自我博弈 ({args.battles} 局, {effective_sims} sims, T={temp:.2f}, {mode}, "
             f"生成器={args.selfplay_model}, 叶值={args.leaf_value_weight:g}, "
             f"根噪声={args.root_noise:g})...")
        t0 = time.time()
        if use_parallel:
            X, P, M, v, game_ids, reason_counts = collect_rl_samples_parallel(
                gen_model, factory, sprite_skills,
                num_battles=args.battles,
                num_workers=args.workers,
                device=device,
                inference_batch_size=args.inference_batch_size,
                inference_timeout_ms=args.inference_timeout_ms,
                num_simulations=effective_sims,
                max_turns=args.max_turns,
                draw_margin=args.draw_margin,
                temperature=temp,
                root_noise=args.root_noise,
                progress_every=args.progress_every,
                stall_timeout_s=args.worker_stall_timeout,
                game_budget_s=args.game_budget_s,
                battle_log_writer=battle_log,
                gamma=args.gamma,
                tanh_k=args.tanh_k,
                leaf_batch_size=args.leaf_batch_size,
                mirror=all_mirror,
                leaf_value_weight=args.leaf_value_weight,
                leaf_value_scale=args.leaf_value_scale,
            )
        else:
            X, P, M, v, game_ids, reason_counts = collect_rl_samples(
                gen_model, factory, sprite_skills,
                num_battles=args.battles,
                num_simulations=effective_sims,
                device=device,
                max_turns=args.max_turns,
                draw_margin=args.draw_margin,
                temperature=temp,
                root_noise=args.root_noise,
                progress_every=args.progress_every,
                battle_log_writer=battle_log,
                game_timeout_s=(args.game_budget_s or 450.0),
                gamma=args.gamma,
                tanh_k=args.tanh_k,
                leaf_batch_size=args.leaf_batch_size,
                mirror=all_mirror,
                mcts_parallel=args.mcts_parallel,
                mcts_workers=args.mcts_workers,
                mcts_pool=mcts_pool,
                leaf_value_weight=args.leaf_value_weight,
                leaf_value_scale=args.leaf_value_scale,
            )
        selfplay_sec = time.time() - t0
        rate = len(X) / selfplay_sec if selfplay_sec > 0 else 0.0
        _log(f"  完成: {len(X)} 样本, {selfplay_sec:.1f}s ({rate:.0f} 样本/s)")

        pos, neg, zero = int((v > 0).sum()), int((v < 0).sum()), int((v == 0).sum())
        _log(f"  结果分布: 本方赢={pos}  本方输={neg}  平={zero}")
        _log(f"  终局原因(局): {format_reason_counts(reason_counts)}")

        if len(X) == 0:
            _log("  本轮无样本，跳过。")
            if logger is not None:
                logger.record_iteration({
                    "iteration": iteration, "samples": 0, "skipped": True,
                })
            continue

        total_games = sum(reason_counts.values())
        decisive_games = sum(
            n for k, n in reason_counts.items() if not k.endswith("_draw")
        )
        draw_ratio = (zero / len(v)) if len(v) else 0.0

        pushed = replay.push_batch(X, P, M, v, game_ids=game_ids)
        _log(f"  回放缓冲: {len(replay)} 样本 (本轮 +{pushed})")

        if not args.no_dump_samples:
            try:
                _dump_round_samples(
                    checkpoints_dir, iteration, X, P, M, v, game_ids,
                    sims=args.sims, max_turns=args.max_turns,
                    temperature=args.temperature, decisive=decisive_games,
                    total_games=total_games, draw=zero,
                )
                _log(f"  样本已落盘: {_round_samples_path(checkpoints_dir, iteration)}")
            except Exception as exc:  # noqa: BLE001
                _log(f"  ⚠ 样本落盘失败（不影响训练）: {exc}")

        _log(f"训练 ({args.epochs} epochs)...")
        t0 = time.time()
        optimizer_before = copy.deepcopy(optimizer.state_dict())
        history = train_rl(
            model, replay, args.epochs, args.batch_size,
            device, optimizer=optimizer, scheduler=scheduler,
            draw_margin=args.draw_margin,
            policy_loss_weight=args.policy_loss_weight,
        )
        train_sec = time.time() - t0
        _log(f"  完成: {train_sec:.1f}s")
        final_metrics = history[-1] if history else {}
        best_val_acc = max((h["val_acc"] for h in history), default=0.0)

        # ── 保存本轮检查点（必须在门控之前） ──
        checkpoint_sec = 0.0
        ckpt = f"{checkpoints_dir}/model_rl_iter{iteration}.pt"
        t_save = time.time()
        model.save(ckpt)
        checkpoint_sec += time.time() - t_save
        _log(f"  检查点已保存: {ckpt}")

        # ── 门控评估：候选 vs 最优 ──
        win_rate = None
        promoted = False
        eval_sec = 0.0
        if args.eval_games > 0:
            eval_mode = f"{eval_workers} workers + 批量推理" if eval_workers > 1 else "串行"
            _log(
                f"门控评估（候选 vs 最优, {args.eval_games} 局, "
                f"{args.eval_sims} sims, {eval_mode}）..."
            )
            t0 = time.time()
            if eval_workers > 1:
                win_rate = evaluate_parallel(
                    model, best_model, factory, sprite_skills,
                    n_games=args.eval_games,
                    num_workers=eval_workers,
                    device=device,
                    inference_batch_size=args.inference_batch_size,
                    inference_timeout_ms=args.inference_timeout_ms,
                    num_simulations=args.eval_sims,
                    max_turns=args.eval_max_turns,
                    draw_margin=args.draw_margin,
                    progress_every=args.progress_every,
                    stall_timeout_s=args.worker_stall_timeout,
                    leaf_batch_size=args.leaf_batch_size,
                    early_stop_gate=args.gate,
                    candidate_leaf_weight=eval_cand_leaf,
                    best_leaf_weight=eval_best_leaf,
                )
            else:
                win_rate = evaluate(
                    model, best_model, factory, sprite_skills,
                    n_games=args.eval_games, num_simulations=args.eval_sims, device=device,
                    max_turns=args.eval_max_turns,
                    draw_margin=args.draw_margin,
                    leaf_batch_size=args.leaf_batch_size,
                    early_stop_gate=args.gate,
                    candidate_leaf_weight=eval_cand_leaf,
                    best_leaf_weight=eval_best_leaf,
                )
            eval_sec = time.time() - t0
            if np.isfinite(win_rate):
                _log(f"  候选胜率: {win_rate:.2%}  ({eval_sec:.1f}s)")
            else:
                _log("  ⚠ 评估未完成或含超时：本轮无有效门控结论，不晋升 best；保留既定回滚策略")
            if win_rate >= args.gate:
                best_model.load_state_dict(model.state_dict())
                t_save = time.time()
                best_model.save(best_ckpt)
                checkpoint_sec += time.time() - t_save
                promoted = True
                best_iteration = iteration
                _log(f"  ✓ 候选晋升为新最优，已保存: {best_ckpt}")
            elif args.rollback:
                _restore_rejected_candidate(
                    model,
                    best_model,
                    optimizer,
                    optimizer_before,
                    scheduled_lr=scheduler.get_last_lr()[0],
                )
                _log("  ✗ 未达门控阈值，回滚到最优模型")
            else:
                _log("  · 未达门控阈值：保留候选继续训练（门控仅记录 best，不回滚）")
        else:
            best_model.load_state_dict(model.state_dict())
            best_iteration = iteration

        if logger is not None:
            iteration_sec = time.time() - iteration_started
            accounted_sec = selfplay_sec + train_sec + eval_sec + checkpoint_sec
            other_sec = max(0.0, iteration_sec - accounted_sec)
            phase_seconds = {
                "selfplay": round(selfplay_sec, 1),
                "train": round(train_sec, 1),
                "eval": round(eval_sec, 1),
                "checkpoint": round(checkpoint_sec, 1),
                "other": round(other_sec, 1),
            }
            phase_percent = {
                k: round((v / iteration_sec) * 100, 1) if iteration_sec > 0 else 0.0
                for k, v in phase_seconds.items()
            }
            logger.record_iteration({
                "iteration": iteration,
                "samples": int(len(X)),
                "win": pos, "loss": neg, "draw": zero,
                "draw_ratio": round(draw_ratio, 4),
                "total_games": total_games,
                "decisive_games": decisive_games,
                "reason_counts": reason_counts,
                "buffer_samples": int(len(replay)),
                "selfplay_sec": round(selfplay_sec, 1),
                "samples_per_sec": round(rate, 1),
                "train_sec": round(train_sec, 1),
                "eval_sec": round(eval_sec, 1),
                "checkpoint_sec": round(checkpoint_sec, 1),
                "other_sec": round(other_sec, 1),
                "iteration_sec": round(iteration_sec, 1),
                "phase_seconds": phase_seconds,
                "phase_percent": phase_percent,
                "epochs": args.epochs,
                "final_train_v_loss": round(final_metrics.get("train_v_loss", 0.0), 4),
                "final_val_v_loss": round(final_metrics.get("val_v_loss", 0.0), 4),
                "final_train_p_loss": round(final_metrics.get("train_p_loss", 0.0), 4),
                "final_val_p_loss": round(final_metrics.get("val_p_loss", 0.0), 4),
                "final_val_acc": round(final_metrics.get("val_acc", 0.0), 4),
                "best_val_acc": round(best_val_acc, 4),
                "final_val_policy_top1": round(final_metrics.get("val_policy_top1", 0.0), 4),
                "final_val_policy_top3": round(final_metrics.get("val_policy_top3", 0.0), 4),
                "final_val_policy_entropy": round(final_metrics.get("val_policy_entropy", 0.0), 4),
                "win_rate": round(win_rate, 4) if win_rate is not None else None,
                "gate": args.gate,
                "promoted": promoted,
            })

    best_model.save(f"{checkpoints_dir}/model_rl.pt")
    _log(f"\n最终模型（最优）: {checkpoints_dir}/model_rl.pt")

    if mcts_pool is not None:
        mcts_pool.close()
        mcts_pool.join()
        _log("🚀 MCTS 并行进程池已关闭")

    if logger is not None:
        logger.finalize(best_iteration=best_iteration)
    if battle_log is not None:
        battle_log.close()
        _log(f"  对局技能日志: {battle_log.path}")


if __name__ == "__main__":
    main()
