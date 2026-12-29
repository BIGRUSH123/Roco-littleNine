"""backend/ai/training/ppo/cli.py — SpireNet/AlphaDefect 风格无搜索 PPO 训练入口

核心实现已拆分为：
    - backend.ai.training.ppo.agents  : 策略代理、重启记录、GAE/PBRS 与阵容构建
    - backend.ai.training.ppo.workers : 采样 Worker 与常驻 VecEnv 进程池
    - backend.ai.training.ppo.core    : PPO 损失、更新、EMA、PFSP 与配对评估
"""

from __future__ import annotations

import os

# 必须在导入 numpy / torch 之前限制 BLAS 线程数，防止 Windows spawn 子进程被 OpenBLAS 预留 ~620 MB/进程私有提交内存
for _blas_env_key in (
    "OPENBLAS_NUM_THREADS",
    "OMP_NUM_THREADS",
    "MKL_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
    "NUMEXPR_NUM_THREADS",
):
    os.environ.setdefault(_blas_env_key, "1")

import argparse
import copy
import json
import multiprocessing as mp
import random
import time
from collections import deque
from pathlib import Path

import numpy as np

# Windows multiprocessing spawn 会在每个子进程里以 __mp_main__ 重跑本入口文件；
# 常驻 VecEnv worker 全程走 SharedMemory 由主进程 GPU 推理，跳过 torch/core 导入可节省 ~750 MB/worker 提交内存。
if __name__ != "__mp_main__":
    import torch

    from backend.ai.models.spire.spire_model import (
        DEFAULT_SECOND_PASS_LAYERS,
        DEFAULT_VALUE_BINS,
        DEFAULT_VALUE_SIGMA_RATIO,
        DEFAULT_VALUE_V_MAX,
        DEFAULT_VALUE_V_MIN,
        POLICY_HEAD_LEGACY,
        SUPPORTED_POLICY_HEADS,
        SpireBattleNet,
    )
    from backend.ai.training.ppo.agents import (
        FrozenRuleAgent,
        FrozenRuleAgentV3,
        RestartSpec,
        SpirePolicyAgent,
        _ActionRecorder,
        _build_battle_with_lives,
        _ReplayAgent,
        build_roster_pool,
        compute_episode_gae,
        pick_failure_restart_turn,
        terminal_result,
    )
    from backend.ai.training.ppo.core import (
        MULTI_STYLE_EVAL_OPPONENTS,
        SUPPORTED_RULE_OPPONENTS,
        PFSPPool,
        _lineup_hash,
        _pair_values,
        asymmetric_critic_recompute_gae,
        critic_update,
        evaluate_suite,
        paired_summary,
        parse_rule_opponent_list,
        ppo_update,
        spire_ppo_loss,
        update_ema,
    )
    from backend.ai.training.ppo.workers import (
        _WORKER,
        SpireVecWorkerPool,
        _collect_batch,
        _get_evaluator,
        _make_opponent,
        _run_one_game,
        _run_one_game_core,
        _vec_worker_loop,
        _worker_init,
    )

__all__ = [
    "terminal_result",
    "FrozenRuleAgent",
    "FrozenRuleAgentV3",
    "_pair_values",
    "paired_summary",
    "RestartSpec",
    "compute_episode_gae",
    "pick_failure_restart_turn",
    "SpirePolicyAgent",
    "_ActionRecorder",
    "_ReplayAgent",
    "build_roster_pool",
    "_build_battle_with_lives",
    "_WORKER",
    "_worker_init",
    "_get_evaluator",
    "_make_opponent",
    "_run_one_game_core",
    "_run_one_game",
    "_vec_worker_loop",
    "SpireVecWorkerPool",
    "spire_ppo_loss",
    "ppo_update",
    "update_ema",
    "PFSPPool",
    "_lineup_hash",
    "_collect_batch",
    "evaluate_suite",
    "run",
    "main",
]


def run(args) -> dict:
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    torch.set_num_threads(2)
    random.seed(args.seed)
    np.random.seed(args.seed)
    torch.manual_seed(args.seed)
    rng = random.Random(args.seed)

    value_bins = int(getattr(args, "value_bins", DEFAULT_VALUE_BINS))
    value_v_min = float(getattr(args, "value_v_min", DEFAULT_VALUE_V_MIN))
    value_v_max = float(getattr(args, "value_v_max", DEFAULT_VALUE_V_MAX))
    value_sigma_ratio = float(getattr(args, "value_sigma_ratio", DEFAULT_VALUE_SIGMA_RATIO))
    use_symlog_inputs = bool(getattr(args, "symlog_inputs", True))
    use_ir_catalog = bool(getattr(args, "ir_catalog", True))
    second_pass_layers = max(0, int(getattr(args, "second_pass_layers", DEFAULT_SECOND_PASS_LAYERS)))
    opp_aux_coef = float(getattr(args, "opp_aux_coef", 0.2))
    use_dense_aux = bool(getattr(args, "dense_aux", False))
    policy_head = str(getattr(args, "policy_head", POLICY_HEAD_LEGACY))
    short_horizon_coef = float(getattr(args, "short_horizon_coef", 0.50))
    turns_left_coef = float(getattr(args, "turns_left_coef", 0.04))
    migrate_hl_gauss = bool(getattr(args, "migrate_hl_gauss", False))
    attach_ir_catalog = bool(getattr(args, "attach_ir_catalog", False))
    attach_second_pass = bool(getattr(args, "attach_second_pass", False))
    attach_dense_aux = bool(getattr(args, "attach_dense_aux", False))

    if args.resume:
        model = SpireBattleNet.load(args.resume, device=args.device)
        if migrate_hl_gauss and not model.is_distributional_value and value_bins > 1:
            model = model.migrate_value_head_to_hl_gauss(
                value_bins=value_bins,
                value_v_min=value_v_min,
                value_v_max=value_v_max,
                value_sigma_ratio=value_sigma_ratio,
            )
        if attach_ir_catalog and not model.use_ir_catalog:
            model = model.attach_ir_catalog()
        if attach_second_pass and not model.has_second_pass:
            model = model.attach_second_pass(
                second_pass_layers=max(1, second_pass_layers or DEFAULT_SECOND_PASS_LAYERS)
            )
        if attach_dense_aux and not model.has_dense_aux:
            model = model.attach_dense_aux()
    else:
        model = SpireBattleNet(
            d_model=args.d_model,
            num_layers=args.num_layers,
            nhead=args.nhead,
            dropout=0.0,
            value_bins=value_bins,
            value_v_min=value_v_min,
            value_v_max=value_v_max,
            value_sigma_ratio=value_sigma_ratio,
            use_symlog_inputs=use_symlog_inputs,
            use_ir_catalog=use_ir_catalog,
            second_pass_layers=second_pass_layers,
            use_dense_aux=use_dense_aux,
            policy_head=policy_head,
        ).to(args.device)
    ema_model = copy.deepcopy(model).eval()
    for p in ema_model.parameters():
        p.requires_grad_(False)

    fog_of_war = bool(getattr(args, "fog_of_war", False))
    asymmetric_critic = bool(getattr(args, "asymmetric_critic", False)) and fog_of_war
    critic_model = copy.deepcopy(model).to(args.device) if asymmetric_critic else None
    critic_optimizer = (
        torch.optim.AdamW(critic_model.parameters(), lr=args.lr, weight_decay=1e-4)
        if critic_model is not None
        else None
    )

    optimizer = torch.optim.AdamW(model.parameters(), lr=args.lr, weight_decay=1e-4)

    train_rosters, transfer_rosters = build_roster_pool(
        args.roster_mode,
        args.num_rosters,
        args.seed,
        team_size=args.team_size,
        random_frac=float(getattr(args, "random_frac", 0.30)),
    )
    train_hashes = [_lineup_hash(m) for m in train_rosters]
    transfer_hashes = [_lineup_hash(m) for m in transfer_rosters]

    eval_seeds = [
        (r_idx, rng.randrange(1, 2**30), rng.randrange(1, 2**30))
        for r_idx in range(len(train_rosters))
        for _ in range(args.eval_pairs_per_roster)
    ]
    max_eval_pairs = int(getattr(args, "max_eval_pairs", 0))
    if max_eval_pairs > 0 and len(eval_seeds) > max_eval_pairs:
        eval_seeds = rng.sample(eval_seeds, max_eval_pairs)
    transfer_seeds = [
        (r_idx, rng.randrange(1, 2**30), rng.randrange(1, 2**30))
        for r_idx in range(len(transfer_rosters))
        for _ in range(max(1, args.eval_pairs_per_roster // 2))
    ]
    if max_eval_pairs > 0 and len(transfer_seeds) > max_eval_pairs:
        transfer_seeds = rng.sample(transfer_seeds, max_eval_pairs)

    base_path = str(out / "baseline.pt")
    model.save(base_path)

    raw_eval_opp = getattr(args, "eval_opponent", None)
    if not raw_eval_opp:
        eval_opp_kinds = MULTI_STYLE_EVAL_OPPONENTS if args.opponent == "pfsp_diverse" else ("rule_fast",)
    else:
        eval_opp_kinds = parse_rule_opponent_list(raw_eval_opp)
    eval_opp_specs = [(k, "default") for k in eval_opp_kinds]
    eval_opp_kind = (
        "multi_style"
        if eval_opp_kinds == MULTI_STYLE_EVAL_OPPONENTS
        else ",".join(eval_opp_kinds)
    )
    is_pfsp = args.opponent in ("pfsp", "pfsp_tiered", "pfsp_strong", "pfsp_diverse")
    raw_pfsp_rules = str(getattr(args, "pfsp_rules", "") or "").strip()
    if raw_pfsp_rules:
        pfsp = PFSPPool(rule_kinds=parse_rule_opponent_list(raw_pfsp_rules))
    elif args.opponent == "pfsp_diverse":
        pfsp = PFSPPool(rule_kinds=MULTI_STYLE_EVAL_OPPONENTS)
    elif args.opponent == "pfsp_tiered":
        pfsp = PFSPPool(rule_kinds=("rule_fast", "rule", "rule_v3"))
    elif args.opponent == "pfsp_strong":
        pfsp = PFSPPool(rule_kinds=("rule", "rule_v3"))
    else:
        pfsp = PFSPPool(args.opponent if args.opponent in SUPPORTED_RULE_OPPONENTS else "rule_fast")
    random_lead = bool(getattr(args, "random_lead", False))
    keep_all_updates = bool(getattr(args, "keep_all_updates", False))
    bf16_train = bool(getattr(args, "bf16_train", False))
    max_snapshots = max(1, int(getattr(args, "max_snapshots", 6)))
    warmup_steps = max(0, int(getattr(args, "warmup_steps", 0)))
    raw_ms = int(getattr(args, "milestone_every", 0) or 0)
    milestone_every = raw_ms if raw_ms > 0 else (50 if args.updates >= 500 else 25)
    failure_pool: deque[RestartSpec] = deque(maxlen=256)

    raw_vc = getattr(args, "value_coef", None)
    value_coef = (
        float(raw_vc)
        if raw_vc is not None
        else (0.2 if model.is_distributional_value else 0.5)
    )
    sw_pp_pen = max(0.0, float(getattr(args, "switch_ping_pong_penalty", 0.02)))
    raw_st_pen = getattr(args, "switch_streak_penalty", None)
    sw_streak_pen = (
        (0.75 * sw_pp_pen if sw_pp_pen > 0.0 else 0.0)
        if raw_st_pen is None
        else max(0.0, float(raw_st_pen))
    )
    sw_pen_cap = max(0.0, float(getattr(args, "switch_penalty_cap", 0.5)))

    manifest = {
        "config": {
            **vars(args),
            "policy_head": model.policy_head,
            "value_coef": value_coef,
            "switch_ping_pong_penalty": sw_pp_pen,
            "switch_streak_penalty": sw_streak_pen,
            "switch_penalty_cap": sw_pen_cap,
        },
        "num_params": model.num_params,
        "train_rosters": len(train_rosters),
        "transfer_rosters": len(transfer_rosters),
        "eval_pairs": len(eval_seeds),
    }
    (out / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    started = time.monotonic()
    history: list[dict] = []
    best_path = base_path
    best_score = -1.0
    total_decisions = 0

    batched_gpu_opt = getattr(args, "batched_gpu", None)
    use_vec_gpu = args.device.startswith("cuda") if batched_gpu_opt is None else bool(batched_gpu_opt)
    envs_per_worker = max(1, int(getattr(args, "envs_per_worker", 24)))
    wait_ms = float(getattr(args, "gpu_wait_ms", 1.0))

    print(
        f"[SpirePPO] params={model.num_params:,} device={args.device} workers={args.workers} "
        f"vec_gpu={use_vec_gpu} envs/w={envs_per_worker if use_vec_gpu else 1} "
        f"rosters={len(train_rosters)} opp={args.opponent} eval_opp={eval_opp_kind} "
        f"restart_frac={args.restart_frac} fog={fog_of_war} asym_critic={asymmetric_critic} "
        f"vbins={model.value_bins} vcoef={value_coef:g} symlog_in={model.use_symlog_inputs} "
        f"ir_cat={model.use_ir_catalog} 2p={model.second_pass_layers} dense_aux={model.has_dense_aux} "
        f"phead={model.policy_head} sw_pen=(pp={sw_pp_pen:g},stk={sw_streak_pen:g},cap={sw_pen_cap:g})",
        flush=True,
    )

    pool_cm = (
        SpireVecWorkerPool(
            args.workers,
            envs_per_worker,
            args.device,
            max_batch_size=max(64, args.workers * envs_per_worker),
            wait_ms=wait_ms,
        )
        if use_vec_gpu
        else mp.get_context("spawn").Pool(processes=args.workers, initializer=_worker_init)
    )

    with pool_cm as pool:
        if use_vec_gpu:
            pool.register_model("baseline", model)
            pool.register_model("live", model)
            pool.register_model("ema", ema_model)
            pool.register_model("best", model)

        base_ref = "baseline" if use_vec_gpu else base_path
        live_ref = "live" if use_vec_gpu else base_path
        ema_ref = "ema" if use_vec_gpu else str(out / "model_ema.pt")
        best_ref = "best" if use_vec_gpu else base_path

        # 续训开启 PFSP 时立即把起点权重注册为首个历史快照（用独立 id 避免淘汰时卸载 baseline），
        # 首步即进入强规则 + 自博弈混合，避免前 eval_every 步纯跑慢规则且兼顾防遗忘锚点。
        if args.resume and is_pfsp:
            if use_vec_gpu:
                pool.register_model("snap_0000", model)
                pfsp.add_checkpoint("snap_0000", max_snapshots=max_snapshots)
            else:
                pfsp.add_checkpoint(base_path, max_snapshots=max_snapshots)

        base_greedy_rows, base_greedy = evaluate_suite(
            pool,
            base_ref,
            train_rosters,
            train_hashes,
            eval_seeds,
            opp_specs=eval_opp_specs,
            stochastic=False,
            max_turns=args.max_turns,
            gamma=args.gamma,
            gae_lambda=args.gae_lambda,
            pbrs_scale=args.pbrs_scale,
            lives_weight=args.pbrs_lives,
            hp_weight=args.pbrs_hp,
            fog_of_war=fog_of_war,
        )
        base_sampled_rows, base_sampled = evaluate_suite(
            pool,
            base_ref,
            train_rosters,
            train_hashes,
            eval_seeds,
            opp_specs=eval_opp_specs,
            stochastic=True,
            max_turns=args.max_turns,
            gamma=args.gamma,
            gae_lambda=args.gae_lambda,
            pbrs_scale=args.pbrs_scale,
            lives_weight=args.pbrs_lives,
            hp_weight=args.pbrs_hp,
            fog_of_war=fog_of_war,
        )
        best_score = base_greedy["score"]
        print(
            f"[Baseline] greedy={base_greedy['score']:.3f} {base_greedy['ci95']} "
            f"(W/D/L={base_greedy['wins']}/{base_greedy['draws']}/{base_greedy['losses']}) | "
            f"sampled={base_sampled['score']:.3f} | turns={base_greedy['mean_turns']:.1f}",
            flush=True,
        )

        current_path = base_path
        for step in range(1, args.updates + 1):
            frac = (step - 1) / max(1, args.updates - 1) if args.updates > 1 else 0.0
            base_lr = args.lr * (1.0 - 0.85 * frac)
            if warmup_steps > 0 and step <= warmup_steps:
                cur_lr = base_lr * (0.2 + 0.8 * (step / warmup_steps))
            else:
                cur_lr = base_lr
            for pg in optimizer.param_groups:
                pg["lr"] = cur_lr
            if critic_optimizer is not None:
                for pg in critic_optimizer.param_groups:
                    pg["lr"] = cur_lr
            cur_ent = args.entropy_coef + (args.entropy_min - args.entropy_coef) * frac

            n_pairs = max(1, args.games_per_update // 2)
            if is_pfsp:
                opp_schedule = [
                    opp
                    for opp, cnt in pfsp.sample_update_plan(n_pairs, rng)
                    for _ in range(cnt)
                ]
            elif args.opponent in SUPPORTED_RULE_OPPONENTS:
                opp_schedule = [(args.opponent, "default")] * n_pairs
            else:
                opp_schedule = [("rule_fast", "default")] * n_pairs

            tasks: list[dict] = []
            for p_idx in range(n_pairs):
                r_idx = (step * n_pairs + p_idx) % len(train_rosters)
                b_seed = rng.randrange(1, 2**30)
                p_seed = rng.randrange(1, 2**30)
                opp_spec = opp_schedule[p_idx]
                if random_lead:
                    pair_lead_a = rng.randrange(max(1, len(train_rosters[r_idx][0])))
                    pair_lead_b = rng.randrange(max(1, len(train_rosters[r_idx][1])))
                else:
                    pair_lead_a = 0
                    pair_lead_b = 0

                for side in ("A", "B"):
                    use_rst = (
                        args.restart_frac > 0
                        and len(failure_pool) > 0
                        and rng.random() < args.restart_frac
                        and opp_spec[0] != "model"
                    )
                    rst_obj = rng.choice(failure_pool) if use_rst else None
                    if rst_obj is not None:
                        use_r_idx = rst_obj.roster_idx
                        use_b_seed = rst_obj.battle_seed
                        use_side = rst_obj.side
                        use_la = rst_obj.lead_a
                        use_lb = rst_obj.lead_b
                    else:
                        use_r_idx = r_idx
                        use_b_seed = b_seed
                        use_side = side
                        use_la = pair_lead_a
                        use_lb = pair_lead_b

                    tasks.append(
                        {
                            "model_path": live_ref,
                            "pair": p_idx,
                            "side": use_side,
                            "roster_idx": use_r_idx,
                            "matchup": train_rosters[use_r_idx],
                            "lineup_hash": train_hashes[use_r_idx],
                            "battle_seed": use_b_seed,
                            "policy_seed": p_seed ^ (0 if side == "A" else 0x13579),
                            "max_turns": args.max_turns,
                            "stochastic": True,
                            "record": True,
                            "opp_spec": opp_spec,
                            "gamma": args.gamma,
                            "gae_lambda": args.gae_lambda,
                            "pbrs_scale": args.pbrs_scale,
                            "switch_ping_pong_penalty": sw_pp_pen,
                            "switch_streak_penalty": sw_streak_pen,
                            "switch_penalty_cap": sw_pen_cap,
                            "lives_weight": args.pbrs_lives,
                            "hp_weight": args.pbrs_hp,
                            "fog_of_war": fog_of_war,
                            "record_full_state": asymmetric_critic,
                            "lead_a": use_la,
                            "lead_b": use_lb,
                            "restart": rst_obj,
                            "collect_restart": (rst_obj is None and args.restart_frac > 0 and opp_spec[0] != "model"),
                            "use_rust_env": True if getattr(args, "rust_env", False) else None,
                        }
                    )

            t0 = time.monotonic()
            rows, records, new_restarts = _collect_batch(pool, tasks)
            rollout_s = time.monotonic() - t0
            total_decisions += len(records)
            sps = len(records) / max(rollout_s, 1e-6)

            for rst in new_restarts:
                failure_pool.append(rst)
            if is_pfsp:
                pfsp.update_results(rows)

            t1 = time.monotonic()
            if critic_model is not None and critic_optimizer is not None:
                asymmetric_critic_recompute_gae(
                    critic_model,
                    records,
                    device=args.device,
                    batch_size=max(256, args.batch_size * 2),
                    gamma=args.gamma,
                    gae_lambda=args.gae_lambda,
                    pbrs_scale=args.pbrs_scale,
                    switch_ping_pong_penalty=sw_pp_pen,
                    switch_streak_penalty=sw_streak_pen,
                    switch_penalty_cap=sw_pen_cap,
                    use_bf16=bf16_train,
                )
            upd = ppo_update(
                model,
                optimizer,
                records,
                device=args.device,
                epochs=args.epochs,
                batch_size=args.batch_size,
                clip=args.clip,
                value_coef=value_coef,
                entropy_coef=cur_ent,
                win_aux_coef=args.win_aux_coef,
                opp_aux_coef=opp_aux_coef,
                short_horizon_coef=short_horizon_coef,
                turns_left_coef=turns_left_coef,
                target_kl=args.target_kl,
                use_bf16=bf16_train,
            )
            if critic_model is not None and critic_optimizer is not None:
                c_upd = critic_update(
                    critic_model,
                    critic_optimizer,
                    records,
                    device=args.device,
                    epochs=min(2, max(1, args.epochs)),
                    batch_size=args.batch_size,
                    win_aux_coef=args.win_aux_coef,
                    short_horizon_coef=short_horizon_coef,
                    turns_left_coef=turns_left_coef,
                    use_bf16=bf16_train,
                )
                upd.update(c_upd)
                for r in records:
                    r.pop("full_state", None)
                    r.pop("final_full_state", None)
            update_s = time.monotonic() - t1

            if step == 1 and not args.resume:
                ema_model.load_state_dict(model.state_dict())
            else:
                update_ema(ema_model, model, args.ema_decay)

            if keep_all_updates or step % milestone_every == 0 or step == args.updates:
                current_path = str(out / f"update_{step:04d}.pt")
            else:
                current_path = str(out / "model_latest.pt")
            model.save(current_path)
            ema_path = str(out / "model_ema.pt")
            ema_model.save(ema_path)

            if use_vec_gpu:
                pool.register_model("live", model)
                pool.register_model("ema", ema_model)
            else:
                live_ref = current_path
                ema_ref = ema_path

            if is_pfsp and step % max(2, args.eval_every) == 0:
                if use_vec_gpu:
                    snap_ref = f"snap_{step:04d}"
                    pool.register_model(snap_ref, model)
                else:
                    snap_ref = str(out / f"snap_{step:04d}.pt")
                    model.save(snap_ref)
                evicted = pfsp.add_checkpoint(snap_ref, max_snapshots=max_snapshots)
                if use_vec_gpu and evicted is not None:
                    pool.unregister_model(evicted)

            train_wr = float(np.mean([r["score"] for r in rows])) if rows else 0.0
            rst_count = sum(1 for r in rows if r["used_restart"])
            non_repl = [r for r in records if not r.get("is_replacement", False)]
            n_non_repl = max(1, len(non_repl))
            sw_rate = sum(1 for r in non_repl if r.get("is_voluntary_switch", False)) / n_non_repl
            pp_rate = sum(1 for r in non_repl if r.get("is_switch_ping_pong", False)) / n_non_repl
            streak_rate = sum(1 for r in non_repl if r.get("is_switch_streak", False)) / n_non_repl
            cap_rate = sum(1 for r in rows if r.get("reason") == "turn_cap") / max(1, len(rows))
            sw_note = f" sw={sw_rate * 100:.0f}% pp={pp_rate * 100:.1f}%"
            if streak_rate > 0.0:
                sw_note += f" stk={streak_rate * 100:.1f}%"
            entry = {
                "step": step,
                "train_score": train_wr,
                "decisions": len(records),
                "total_decisions": total_decisions,
                "sps": sps,
                "rollout_s": rollout_s,
                "update_s": update_s,
                "restarts_used": rst_count,
                "failure_pool": len(failure_pool),
                "lr": cur_lr,
                "entropy_coef": cur_ent,
                "switch_stats": {
                    "sw_rate": sw_rate,
                    "pp_rate": pp_rate,
                    "streak_rate": streak_rate,
                    "turn_cap_rate": cap_rate,
                },
                "update": upd,
            }
            if is_pfsp:
                entry["pfsp_rule_wr"] = pfsp.rule_win_rates()

            if step % args.eval_every == 0 or step == args.updates:
                _, ev_live = evaluate_suite(
                    pool,
                    live_ref,
                    train_rosters,
                    train_hashes,
                    eval_seeds,
                    opp_specs=eval_opp_specs,
                    stochastic=False,
                    max_turns=args.max_turns,
                    gamma=args.gamma,
                    gae_lambda=args.gae_lambda,
                    pbrs_scale=args.pbrs_scale,
                    lives_weight=args.pbrs_lives,
                    hp_weight=args.pbrs_hp,
                    fog_of_war=fog_of_war,
                    baseline_rows=base_greedy_rows,
                )
                _, ev_ema = evaluate_suite(
                    pool,
                    ema_ref,
                    train_rosters,
                    train_hashes,
                    eval_seeds,
                    opp_specs=eval_opp_specs,
                    stochastic=False,
                    max_turns=args.max_turns,
                    gamma=args.gamma,
                    gae_lambda=args.gae_lambda,
                    pbrs_scale=args.pbrs_scale,
                    lives_weight=args.pbrs_lives,
                    hp_weight=args.pbrs_hp,
                    fog_of_war=fog_of_war,
                    baseline_rows=base_greedy_rows,
                )
                entry["eval_live_greedy"] = ev_live
                entry["eval_ema_greedy"] = ev_ema

                # 仅以平滑 EMA 权重评选 model_best.pt，避免小样本验证集上单步 live 抖动产生赢家诅咒
                if ev_ema["score"] > best_score:
                    best_score = ev_ema["score"]
                    best_path = str(out / "model_best.pt")
                    ema_model.save(best_path)
                    if use_vec_gpu:
                        pool.register_model("best", ema_model)
                    else:
                        best_ref = best_path

                pfsp_note = ""
                if is_pfsp:
                    r_str = " ".join(f"{k}={v:.2f}" for k, v in pfsp.rule_win_rates().items())
                    pfsp_note = f" | pfsp[{r_str}]"
                eval_sub = ""
                if ev_ema.get("per_opponent"):
                    sub_str = " ".join(
                        f"{k}={v:.2f}" for k, v in ev_ema["per_opponent"].items()
                    )
                    eval_sub = f" [{sub_str}]"
                opp_note = f" oAcc={upd.get('opp_acc', 0):.2f}" if model.has_second_pass else ""
                dense_note = (
                    f" shM={upd.get('sh_mae', 0):.3f} tlAcc={upd.get('tl_acc', 0):.2f}"
                    if model.has_dense_aux
                    else ""
                )
                print(
                    f"[Step {step:03d}/{args.updates}] train={train_wr:.3f} sps={sps:.0f} "
                    f"rst={rst_count}/{len(rows)} pool={len(failure_pool)}{sw_note} | "
                    f"H={upd.get('entropy', 0):.2f} vL={upd.get('value_loss', 0):.3f} "
                    f"vMAE={upd.get('value_mae', 0):.3f} ev={upd.get('explained_var', 0):.2f} "
                    f"wAcc={upd.get('win_acc', 0):.2f}{opp_note}{dense_note} | "
                    f"EVAL({eval_opp_kind}) live={ev_live['score']:.3f} (Δ={ev_live['delta']:+.3f}) "
                    f"ema={ev_ema['score']:.3f} (Δ={ev_ema['delta']:+.3f}){eval_sub} best={best_score:.3f}{pfsp_note}",
                    flush=True,
                )
                history.append(entry)
                (out / "progress.json").write_text(
                    json.dumps(
                        {
                            "step": step,
                            "updates": args.updates,
                            "elapsed_s": time.monotonic() - started,
                            "total_decisions": total_decisions,
                            "best_score": best_score,
                            "best_checkpoint": best_path,
                            "latest": entry,
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )
                continue
            else:
                opp_note = f" oAcc={upd.get('opp_acc', 0):.2f}" if model.has_second_pass else ""
                dense_note = (
                    f" shM={upd.get('sh_mae', 0):.3f} tlAcc={upd.get('tl_acc', 0):.2f}"
                    if model.has_dense_aux
                    else ""
                )
                print(
                    f"[Step {step:03d}/{args.updates}] train={train_wr:.3f} sps={sps:.0f} "
                    f"rst={rst_count}/{len(rows)} pool={len(failure_pool)}{sw_note} | "
                    f"H={upd.get('entropy', 0):.2f} vL={upd.get('value_loss', 0):.3f} "
                    f"vMAE={upd.get('value_mae', 0):.3f} ev={upd.get('explained_var', 0):.2f} "
                    f"wAcc={upd.get('win_acc', 0):.2f}{opp_note}{dense_note} steps={int(upd.get('optimizer_steps', 0))}",
                    flush=True,
                )
            history.append(entry)

        _, final_greedy = evaluate_suite(
            pool,
            best_ref,
            train_rosters,
            train_hashes,
            eval_seeds,
            opp_specs=eval_opp_specs,
            stochastic=False,
            max_turns=args.max_turns,
            gamma=args.gamma,
            gae_lambda=args.gae_lambda,
            pbrs_scale=args.pbrs_scale,
            lives_weight=args.pbrs_lives,
            hp_weight=args.pbrs_hp,
            fog_of_war=fog_of_war,
            baseline_rows=base_greedy_rows,
        )
        _, final_sampled = evaluate_suite(
            pool,
            best_ref,
            train_rosters,
            train_hashes,
            eval_seeds,
            opp_specs=eval_opp_specs,
            stochastic=True,
            max_turns=args.max_turns,
            gamma=args.gamma,
            gae_lambda=args.gae_lambda,
            pbrs_scale=args.pbrs_scale,
            lives_weight=args.pbrs_lives,
            hp_weight=args.pbrs_hp,
            fog_of_war=fog_of_war,
            baseline_rows=base_sampled_rows,
        )

        transfer_report = None
        if transfer_rosters and transfer_seeds:
            t_base_rows, t_base = evaluate_suite(
                pool,
                base_ref,
                transfer_rosters,
                transfer_hashes,
                transfer_seeds,
                opp_specs=eval_opp_specs,
                stochastic=False,
                max_turns=args.max_turns,
                gamma=args.gamma,
                gae_lambda=args.gae_lambda,
                pbrs_scale=args.pbrs_scale,
                lives_weight=args.pbrs_lives,
                hp_weight=args.pbrs_hp,
                fog_of_war=fog_of_war,
            )
            _, t_best = evaluate_suite(
                pool,
                best_ref,
                transfer_rosters,
                transfer_hashes,
                transfer_seeds,
                opp_specs=eval_opp_specs,
                stochastic=False,
                max_turns=args.max_turns,
                gamma=args.gamma,
                gae_lambda=args.gae_lambda,
                pbrs_scale=args.pbrs_scale,
                lives_weight=args.pbrs_lives,
                hp_weight=args.pbrs_hp,
                fog_of_war=fog_of_war,
                baseline_rows=t_base_rows,
            )
            transfer_report = {"baseline": t_base, "best": t_best}

        gpu_stats = None
        if use_vec_gpu:
            batches = pool.server.total_batches
            items = pool.server.total_items
            gpu_stats = {
                "batches": batches,
                "items": items,
                "avg_batch": (items / batches) if batches > 0 else 0.0,
                "gpu_infer_s": pool.server.total_gpu_s,
            }

    report = {
        "best_checkpoint": best_path,
        "elapsed_s": time.monotonic() - started,
        "total_decisions": total_decisions,
        "vec_gpu": use_vec_gpu,
        "gpu_infer_stats": gpu_stats,
        "baseline_greedy": base_greedy,
        "baseline_sampled": base_sampled,
        "final_greedy": final_greedy,
        "final_sampled": final_sampled,
        "transfer_greedy": transfer_report,
        "history": history,
    }
    (out / "result.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    gpu_note = (
        f" | gpu_bs={gpu_stats['avg_batch']:.1f} ({gpu_stats['gpu_infer_s']:.1f}s)"
        if gpu_stats
        else ""
    )
    print(
        f"[Done] {report['elapsed_s']:.1f}s | decisions={total_decisions}{gpu_note} | "
        f"best greedy={final_greedy['score']:.3f} (Δ={final_greedy['delta']:+.3f}, CI={final_greedy['delta_ci95']}) | "
        f"sampled={final_sampled['score']:.3f} (Δ={final_sampled['delta']:+.3f})"
        + (
            f" | transfer={transfer_report['best']['score']:.3f} (Δ={transfer_report['best']['delta']:+.3f})"
            if transfer_report
            else ""
        ),
        flush=True,
    )
    return report


def main():
    parser = argparse.ArgumentParser(description="SpireNet/AlphaDefect 风格无搜索 PPO 训练")
    parser.add_argument("--out", required=True, help="输出实验目录")
    parser.add_argument("--resume", default="", help="可选：从已有 SpireBattleNet 检查点续训")
    parser.add_argument("--roster-mode", choices=["meta_mirror", "meta_cross", "random_mirror", "random_6v6", "mixed"], default="meta_mirror")
    parser.add_argument("--num-rosters", type=int, default=4)
    parser.add_argument("--random-frac", type=float, default=0.30, help="mixed 模式下随机 6v6 阵容占比")
    parser.add_argument("--random-lead", action="store_true", default=False, help="训练期对称随机化双方首发位，防过拟合 0 号位")
    parser.add_argument("--fog-of-war", action="store_true", default=False, help="开启真实 PVP 暗后排+暗配招信息迷雾（含公开物种本系先验）")
    parser.add_argument("--asymmetric-critic", action="store_true", default=False, help="配合 --fog-of-war 使用全信息特权 Critic 计算低方差 GAE（推理零额外开销）")
    parser.add_argument("--team-size", type=int, default=6)
    parser.add_argument(
        "--opponent",
        choices=[
            "rule_fast",
            "rule",
            "rule_v3",
            "rule_v2_plan",
            "turtle_counter",
            "adaptive_counter",
            "pfsp",
            "pfsp_tiered",
            "pfsp_strong",
            "pfsp_diverse",
        ],
        default="rule_fast",
    )
    parser.add_argument(
        "--pfsp-rules",
        default="",
        help="可选：逗号分隔自定义 PFSP 规则对手池（如 rule_fast,rule_v2_plan,adaptive_counter,turtle_counter）",
    )
    parser.add_argument(
        "--eval-opponent",
        default=None,
        help="验证选模对手：单个规则名、'multi_style' 或逗号分隔列表（默认 pfsp_diverse 用 multi_style，其余用 rule_fast）",
    )
    parser.add_argument("--keep-all-updates", action="store_true", default=False, help="保留每一步 update_*.pt（默认仅保留 latest/ema/best 与里程碑）")
    parser.add_argument("--milestone-every", type=int, default=0, help="里程碑检查点落盘间隔（0=自动：长训每 50 步、短训每 25 步）")
    parser.add_argument("--max-snapshots", type=int, default=6, help="PFSP 历史快照池最大容量")
    parser.add_argument("--bf16-train", action="store_true", default=False, help="PPO 更新阶段开启 CUDA bfloat16 混合精度（loss 保持 fp32）")
    parser.add_argument("--warmup-steps", type=int, default=0, help="学习率线性预热步数（大模型从头训推荐 10）")
    parser.add_argument("--updates", type=int, default=20)
    parser.add_argument("--games-per-update", type=int, default=48)
    parser.add_argument("--eval-pairs-per-roster", type=int, default=6)
    parser.add_argument("--max-eval-pairs", type=int, default=0, help="评估配对总数上限（0=不限，meta_cross 大阵容推荐设 48-64）")
    parser.add_argument("--eval-every", type=int, default=4)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--envs-per-worker", type=int, default=24, help="每个 worker 内协作并发对局数（方案 C VecEnv）")
    parser.add_argument("--gpu-wait-ms", type=float, default=1.0, help="GPU 推理服务器合并多 worker 请求的等待窗口（毫秒）")
    parser.add_argument("--batched-gpu", dest="batched_gpu", action="store_true", default=None, help="强制开启 SharedMemory 批量推理服务")
    parser.add_argument("--no-batched-gpu", dest="batched_gpu", action="store_false", help="关闭批量推理，退回逐 worker CPU 推理")
    parser.add_argument("--rust-env", action="store_true", default=False, help="对 model-vs-model 自博弈启用 Rust 对局引擎与 Spire 编码器加速")
    parser.add_argument("--d-model", type=int, default=128)
    parser.add_argument("--num-layers", type=int, default=3)
    parser.add_argument("--nhead", type=int, default=4)
    parser.add_argument("--value-bins", type=int, default=DEFAULT_VALUE_BINS, help="价值头桶数（默认 51 桶 HL-Gauss；设为 1 退回标量 SmoothL1）")
    parser.add_argument("--value-v-min", type=float, default=DEFAULT_VALUE_V_MIN, help="HL-Gauss symlog 支撑下界（默认 -1.5）")
    parser.add_argument("--value-v-max", type=float, default=DEFAULT_VALUE_V_MAX, help="HL-Gauss symlog 支撑上界（默认 +1.5）")
    parser.add_argument("--value-sigma-ratio", type=float, default=DEFAULT_VALUE_SIGMA_RATIO, help="HL-Gauss 高斯平滑 σ/桶宽 比值（默认 0.75）")
    parser.add_argument("--symlog-inputs", dest="symlog_inputs", action="store_true", default=True, help="对数值特征施加 symlog 缩放（默认开启）")
    parser.add_argument("--no-symlog-inputs", dest="symlog_inputs", action="store_false", help="关闭数值特征 symlog 缩放（对照旧版行为）")
    parser.add_argument("--ir-catalog", dest="ir_catalog", action="store_true", default=True, help="开启零初始化静态图鉴/IR 机制残差编码器（默认开启）")
    parser.add_argument("--no-ir-catalog", dest="ir_catalog", action="store_false", help="关闭静态图鉴/IR 残差编码器（消融对照）")
    parser.add_argument("--second-pass-layers", type=int, default=DEFAULT_SECOND_PASS_LAYERS, help="同步回合二次前向轻量注意力层数（默认 1；设 0 关闭）")
    parser.add_argument(
        "--policy-head",
        choices=list(SUPPORTED_POLICY_HEADS),
        default=POLICY_HEAD_LEGACY,
        help="策略输出头结构：legacy（5 组分离头）或 unified_pointer（SpireNet 风格统一候选指针头 + 保留二次前向）",
    )
    parser.add_argument("--opp-aux-coef", type=float, default=0.2, help="对手动作预测辅助交叉熵损失权重（默认 0.2）")
    parser.add_argument(
        "--dense-aux",
        dest="dense_aux",
        action="store_true",
        default=False,
        help="开启稠密短视距辅助头（1–2 回合血量/存活变化 + 剩余回合桶；推荐大模型/长训或 Asymmetric Critic，默认关闭）",
    )
    parser.add_argument("--no-dense-aux", dest="dense_aux", action="store_false", help="关闭稠密短视距辅助头（默认）")
    parser.add_argument("--short-horizon-coef", type=float, default=0.50, help="1–2 回合血量/存活变化回归辅助损失权重（默认 0.50）")
    parser.add_argument("--turns-left-coef", type=float, default=0.04, help="终局剩余回合桶分类辅助损失权重（默认 0.04）")
    parser.add_argument("--migrate-hl-gauss", action="store_true", default=False, help="配合 --resume 将旧标量价值头迁移为 --value-bins 桶 HL-Gauss")
    parser.add_argument("--attach-ir-catalog", action="store_true", default=False, help="配合 --resume 无损挂载零初始化静态图鉴/IR 残差编码器")
    parser.add_argument("--attach-second-pass", action="store_true", default=False, help="配合 --resume 无损挂载对手动作预测辅助头与零初始化二次前向模块")
    parser.add_argument("--attach-dense-aux", action="store_true", default=False, help="配合 --resume 无损挂载稠密短视距辅助头")
    parser.add_argument("--epochs", type=int, default=4)
    parser.add_argument("--batch-size", type=int, default=256)
    parser.add_argument("--lr", type=float, default=3e-4)
    parser.add_argument("--clip", type=float, default=0.2)
    parser.add_argument("--value-coef", type=float, default=None, help="价值损失权重（默认自动：51 桶 HL-Gauss 为 0.2，标量 SmoothL1 为 0.5）")
    parser.add_argument("--entropy-coef", type=float, default=0.02)
    parser.add_argument("--entropy-min", type=float, default=0.005)
    parser.add_argument("--win-aux-coef", type=float, default=0.25)
    parser.add_argument("--target-kl", type=float, default=0.05)
    parser.add_argument("--gamma", type=float, default=0.99)
    parser.add_argument("--gae-lambda", type=float, default=0.95)
    parser.add_argument("--pbrs-scale", type=float, default=1.0)
    parser.add_argument("--switch-ping-pong-penalty", type=float, default=0.02, help="训练期 A->B->A 连续往返换宠惩罚（默认 0.02；设 0.0 关闭）")
    parser.add_argument("--switch-streak-penalty", type=float, default=None, help="第 3 次及以上连续主动换宠惩罚（默认自动为乒乓惩罚的 0.75 倍，即 0.015；防 3 宠轮转绕过）")
    parser.add_argument("--switch-penalty-cap", type=float, default=0.5, help="单局累计换宠惩罚上限（默认 0.5，防极端循环拉爆 HL-Gauss 价值靶值；设 0 关闭）")
    parser.add_argument("--pbrs-lives", type=float, default=0.4)
    parser.add_argument("--pbrs-hp", type=float, default=0.2)
    parser.add_argument("--ema-decay", type=float, default=0.92)
    parser.add_argument("--restart-frac", type=float, default=0.35)
    parser.add_argument("--max-turns", type=int, default=80)
    parser.add_argument("--seed", type=int, default=20261224)
    parser.add_argument("--device", default="cuda" if torch.cuda.is_available() else "cpu")
    args = parser.parse_args()

    os.environ["PYTHONHASHSEED"] = str(args.seed)
    os.environ["OMP_NUM_THREADS"] = "1"
    os.environ["MKL_NUM_THREADS"] = "1"
    os.environ["ROCO_SELFPLAY_GAME"] = "python"
    run(args)


if __name__ == "__main__":
    main()
