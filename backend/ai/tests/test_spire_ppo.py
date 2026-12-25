"""backend/ai/tests/test_spire_ppo.py — SpireNet/AlphaDefect 风格组件契约测试"""

from __future__ import annotations

import copy
import random
from types import SimpleNamespace

import numpy as np
import pytest
import torch

from backend.ai.models.spire.spire_encoder import (
    SPIRE_OBS_KEYS,
    encode_spire_state,
    get_entity_vocab_sizes,
    state_potential,
)
from backend.ai.models.spire.spire_model import SpireBattleNet
from backend.ai.models.spire.spire_vec_server import (
    CooperativeVecBatcher,
    SpireGPUInferenceServer,
    VecRemoteEvaluator,
)
from backend.ai.search.evaluator import TorchEvaluator
from backend.ai.search.mcts import NUM_ACTIONS, get_valid_actions
from backend.ai.training.az.gating import _build_eval_battle
from backend.ai.training.az.selfplay import _load_sprite_skills, _random_teams
from backend.ai.training.ppo.cli import (
    PFSPPool,
    RestartSpec,
    SpirePolicyAgent,
    SpireVecWorkerPool,
    _ActionRecorder,
    _ReplayAgent,
    _run_one_game_core,
    build_roster_pool,
    compute_episode_gae,
    pick_failure_restart_turn,
    run,
    update_ema,
)
from backend.sim.factory import SimFactory


def _make_sample_battle(seed: int = 20261224):
    factory = SimFactory()
    skills = _load_sprite_skills()
    matchup = _random_teams(factory, skills, rng=random.Random(seed))
    return factory, _build_eval_battle(factory, matchup)


def test_spire_encoder_produces_finite_ids_consequences_and_is_readonly():
    _, battle = _make_sample_battle()
    hp_before = [
        (s.current_hp, s.energy)
        for p in (battle.player_a, battle.player_b)
        for s in p.team
    ]

    state_a = encode_spire_state(battle, perspective="A")
    state_b = encode_spire_state(battle, perspective="B")
    masked_a = encode_spire_state(battle, perspective="A", mask_opp_bench=True)

    hp_after = [
        (s.current_hp, s.energy)
        for p in (battle.player_a, battle.player_b)
        for s in p.team
    ]
    assert hp_before == hp_after
    assert set(state_a.keys()) == SPIRE_OBS_KEYS
    for k, arr in state_a.items():
        assert np.isfinite(arr).all(), f"nonfinite in {k}"

    # 显式 ID 非零（己方/对方场上精灵与技能均映射到词表）
    assert state_a["sprite_ids"][0] > 0
    assert state_a["sprite_ids"][6] > 0
    assert (state_a["skill_ids"] > 0).any()
    assert (state_a["opp_skill_ids"] > 0).any()

    # 视角镜像一致性：A 视角对方场上 ID == B 视角己方场上 ID
    assert state_a["sprite_ids"][6] == state_b["sprite_ids"][0]
    assert state_a["sprite_ids"][0] == state_b["sprite_ids"][6]

    # mask_opp_bench 严格清空对方板凳（索引 7..11）
    assert np.all(masked_a["sprite_ids"][7:] == 0)
    assert np.all(masked_a["sprite_stats"][7:] == 0)


def test_spire_model_pointer_slot_permutation_equivariance():
    """SpireNet Pointer 策略头契约：交换技能槽或板凳槽，对应 logit 同步交换，价值不变。"""
    _, battle = _make_sample_battle()
    raw = encode_spire_state(battle, perspective="A")
    batch = {k: torch.from_numpy(v).unsqueeze(0) for k, v in raw.items()}

    model = SpireBattleNet(d_model=64, num_layers=2, nhead=4).eval()
    with torch.no_grad():
        val1, logits1, win1 = model.forward_full(batch)

    assert val1.shape == (1, 1)
    assert logits1.shape == (1, NUM_ACTIONS)
    assert win1.shape == (1, 1)
    assert torch.isfinite(val1).all() and torch.isfinite(logits1).all()

    # 交换己方技能槽 0 与 1
    swapped_sk = {k: v.clone() for k, v in batch.items()}
    for key in ("skill_ids", "skill_elements", "skill_features"):
        swapped_sk[key][:, [0, 1]] = swapped_sk[key][:, [1, 0]]
    with torch.no_grad():
        val2, logits2, win2 = model.forward_full(swapped_sk)

    assert torch.allclose(val1, val2, atol=1e-5)
    assert torch.allclose(win1, win2, atol=1e-5)
    assert torch.allclose(logits1[0, 0], logits2[0, 1], atol=1e-5)
    assert torch.allclose(logits1[0, 1], logits2[0, 0], atol=1e-5)
    assert torch.allclose(logits1[0, 2:], logits2[0, 2:], atol=1e-5)

    # 交换己方板凳槽 0 与 2（对应 sprite 槽 1 与 3，动作 10 与 12）
    swapped_bn = {k: v.clone() for k, v in batch.items()}
    for key in ("sprite_ids", "trait_ids", "sprite_elements", "sprite_stats", "sprite_states"):
        swapped_bn[key][:, [1, 3]] = swapped_bn[key][:, [3, 1]]
    swapped_bn["bench_conseq"][:, [0, 2]] = swapped_bn["bench_conseq"][:, [2, 0]]
    with torch.no_grad():
        val3, logits3, _ = model.forward_full(swapped_bn)

    assert torch.allclose(val1, val3, atol=1e-5)
    assert torch.allclose(logits1[0, 10], logits3[0, 12], atol=1e-5)
    assert torch.allclose(logits1[0, 12], logits3[0, 10], atol=1e-5)


def test_spire_model_save_load_and_torch_evaluator(tmp_path):
    _, battle = _make_sample_battle()
    state = encode_spire_state(battle, perspective="A")
    _, mask = get_valid_actions(battle.player_a, battle)

    sp_v, sk_v, tr_v = get_entity_vocab_sizes()
    model = SpireBattleNet(
        d_model=64, num_layers=2, nhead=4,
        species_vocab_size=sp_v, skill_vocab_size=sk_v, trait_vocab_size=tr_v,
    ).eval()
    ckpt = tmp_path / "spire.pt"
    model.save(str(ckpt))
    loaded = SpireBattleNet.load(str(ckpt), device="cpu")

    ev_a = TorchEvaluator(model, "cpu")
    ev_b = TorchEvaluator(loaded, "cpu")
    va, pa = ev_a.evaluate(state, mask)
    vb, pb = ev_b.evaluate(state, mask)
    assert va == pytest.approx(vb, abs=1e-5)
    assert np.allclose(pa, pb, atol=1e-5)
    assert np.all(pb[mask < 0.5] == 0.0)
    assert pb.sum() == pytest.approx(1.0, abs=1e-5)


def test_pbrs_telescoping_invariance_and_gae_exactness():
    """PBRS 折现总回报严格等于 gamma^(T-1)*R_term - Phi(s_0)，不改变最优策略。"""
    gamma = 0.99
    lam = 0.95
    phis = [0.1, 0.25, -0.05, 0.4]
    vals = [0.05, 0.1, -0.1, 0.2]
    recs = [{"potential": p, "value": v} for p, v in zip(phis, vals, strict=True)]
    compute_episode_gae(recs, terminal_reward=1.0, gamma=gamma, gae_lambda=lam, pbrs_scale=1.0)

    discounted_sum = sum((gamma ** t) * r["reward"] for t, r in enumerate(recs))
    expected = (gamma ** (len(recs) - 1)) * 1.0 - phis[0]
    assert discounted_sum == pytest.approx(expected, abs=1e-6)
    assert all(r["win_target"] == 1.0 for r in recs)

    # 验证单步 lam=1.0 时 return_0 == discounted_sum
    recs_mc = [{"potential": p, "value": v} for p, v in zip(phis, vals, strict=True)]
    compute_episode_gae(recs_mc, terminal_reward=1.0, gamma=gamma, gae_lambda=1.0, pbrs_scale=1.0)
    assert recs_mc[0]["return"] == pytest.approx(expected, abs=1e-6)


def test_failure_restart_replay_matches_recorded_midgame_state():
    """确定性动作前缀回放必须把战局精准还原到中局同一状态。"""
    rosters, _ = build_roster_pool("meta_mirror", num_rosters=2, seed=42, team_size=3)
    factory = SimFactory()
    model = SpireBattleNet(d_model=64, num_layers=1, nhead=4).eval()
    ev = TorchEvaluator(model, "cpu")

    random.seed(999)
    np.random.seed(999)
    battle1 = _build_eval_battle(factory, rosters[0])
    a1 = _ActionRecorder(SpirePolicyAgent("A", battle1.player_a, ev, stochastic=True, record=True, rng=np.random.default_rng(1)))
    b1 = _ActionRecorder(SpirePolicyAgent("B", battle1.player_b, ev, stochastic=True, record=False, rng=np.random.default_rng(2)))
    snap_turn = 3
    snap_hp = None
    for _ in range(5):
        if battle1.is_finished:
            break
        battle1.execute_turn_headless(a1, b1)
        if battle1.turn == snap_turn:
            snap_hp = [(s.current_hp, s.energy) for p in (battle1.player_a, battle1.player_b) for s in p.team]

    assert snap_hp is not None
    rst = RestartSpec(
        roster_idx=0, battle_seed=999, side="A", restart_turn=snap_turn,
        actions_a=list(a1.actions), repl_a=list(a1.replacements),
        actions_b=list(b1.actions), repl_b=list(b1.replacements),
    )

    random.seed(999)
    np.random.seed(999)
    battle2 = _build_eval_battle(factory, rosters[0])
    ra = _ReplayAgent("A", battle2.player_a, rst.actions_a, rst.repl_a)
    rb = _ReplayAgent("B", battle2.player_b, rst.actions_b, rst.repl_b)
    for _ in range(rst.restart_turn):
        battle2.execute_turn_headless(ra, rb)
    replay_hp = [(s.current_hp, s.energy) for p in (battle2.player_a, battle2.player_b) for s in p.team]
    assert replay_hp == snap_hp
    assert not ra.exhausted and not rb.exhausted

    # pick_failure_restart_turn 合法范围
    t_pick = pick_failure_restart_turn(a1._inner.records, battle1.turn, random.Random(7))
    assert 1 <= t_pick <= max(1, battle1.turn - 1)


def test_pfsp_prioritizes_harder_opponents_and_ema_updates():
    pool = PFSPPool("rule_fast")
    pool.add_checkpoint("ckpt_1.pt")
    pool.update_results([{"opp_key": "rule_fast:default", "score": 0.0}] * 10)
    pool.update_results([{"opp_key": "model:ckpt_1.pt", "score": 1.0}] * 10)
    rng = random.Random(0)
    picks = [pool.sample(rng)[0] for _ in range(200)]
    assert picks.count("rule_fast") > picks.count("model")

    m1 = SpireBattleNet(d_model=32, num_layers=1, nhead=4)
    m2 = copy.deepcopy(m1)
    with torch.no_grad():
        for p in m1.parameters():
            p.add_(1.0)
    update_ema(m2, m1, decay=0.5)
    for p1, p2 in zip(m1.parameters(), m2.parameters(), strict=True):
        assert torch.allclose(p2, p1 - 0.5, atol=1e-5)


def test_spire_ppo_end_to_end_smoke(tmp_path):
    """端到端冒烟：2 队 3v3、2 轮更新、2 worker、启用重启与 EMA，完整跑通并落盘。"""
    out = tmp_path / "smoke_run"
    args = SimpleNamespace(
        out=str(out),
        resume="",
        roster_mode="meta_mirror",
        num_rosters=2,
        team_size=3,
        opponent="rule_fast",
        eval_opponent="rule_fast",
        updates=2,
        games_per_update=4,
        eval_pairs_per_roster=1,
        eval_every=1,
        workers=2,
        d_model=64,
        num_layers=1,
        nhead=4,
        epochs=2,
        batch_size=32,
        lr=3e-4,
        clip=0.2,
        value_coef=0.5,
        entropy_coef=0.02,
        entropy_min=0.01,
        win_aux_coef=0.25,
        target_kl=0.1,
        gamma=0.99,
        gae_lambda=0.95,
        pbrs_scale=1.0,
        pbrs_lives=0.4,
        pbrs_hp=0.2,
        ema_decay=0.9,
        restart_frac=0.5,
        max_turns=30,
        seed=20261224,
        device="cpu",
    )
    report = run(args)
    assert report["total_decisions"] > 0
    assert (out / "result.json").exists()
    assert (out / "model_ema.pt").exists()
    assert 0.0 <= report["final_greedy"]["score"] <= 1.0


def test_vec_gpu_server_matches_torch_evaluator_numerically():
    """SharedMemory 批量推理服务器对多模型、多槽位必须与 TorchEvaluator 逐位一致。"""
    import multiprocessing as mp
    import threading

    _, battle_a = _make_sample_battle(101)
    _, battle_b = _make_sample_battle(202)
    st_a = encode_spire_state(battle_a, perspective="A")
    st_b = encode_spire_state(battle_b, perspective="A")
    _, m_a = get_valid_actions(battle_a.player_a, battle_a)
    _, m_b = get_valid_actions(battle_b.player_a, battle_b)

    torch.manual_seed(7)
    m_live = SpireBattleNet(d_model=64, num_layers=1, nhead=4).eval()
    m_snap = SpireBattleNet(d_model=64, num_layers=1, nhead=4).eval()

    ref_a = TorchEvaluator(m_live, "cpu").evaluate(st_a, m_a)
    ref_b = TorchEvaluator(m_snap, "cpu").evaluate(st_b, m_b)

    ctx = mp.get_context("spawn")
    server = SpireGPUInferenceServer(num_workers=1, envs_per_worker=2, device="cpu", ctx=ctx, wait_ms=0.0)
    server.register_model("live", m_live)
    server.register_model("snap", m_snap)
    server.start()
    try:
        info = server.worker_connect_info(0)
        batcher = CooperativeVecBatcher(
            0, server.shm_buf, info["request_queue"], info["reply_conn"], active_count=2
        )
        got: list = [None, None]

        def worker(slot: int, mid: str, st: dict, mask: np.ndarray) -> None:
            batcher.acquire_exec()
            exc = None
            try:
                got[slot] = VecRemoteEvaluator(batcher, slot, mid).evaluate(st, mask)
            except BaseException as err:
                exc = err
            finally:
                batcher.release_exec()
                batcher.mark_thread_done(exc)

        t0 = threading.Thread(target=worker, args=(0, "live", st_a, m_a))
        t1 = threading.Thread(target=worker, args=(1, "snap", st_b, m_b))
        t0.start()
        t1.start()
        t0.join()
        t1.join()
        assert batcher.error is None
        assert got[0][0] == pytest.approx(ref_a[0], abs=1e-5)
        assert np.allclose(got[0][1], ref_a[1], atol=1e-5)
        assert got[1][0] == pytest.approx(ref_b[0], abs=1e-5)
        assert np.allclose(got[1][1], ref_b[1], atol=1e-5)
        assert server.total_items == 2
    finally:
        server.stop()


def test_vec_worker_pool_is_bit_deterministic_and_matches_serial():
    """多进程 + worker 内 4 局并发 VecEnv 必须与串行单局执行结果逐局完全一致，且无死锁。"""
    rosters, _ = build_roster_pool("meta_mirror", num_rosters=2, seed=77, team_size=3)
    torch.manual_seed(11)
    model = SpireBattleNet(d_model=64, num_layers=1, nhead=4).eval()
    tasks = []
    for idx in range(8):
        tasks.append(
            {
                "model_path": "live",
                "pair": idx // 2,
                "side": "A" if idx % 2 == 0 else "B",
                "roster_idx": idx % 2,
                "matchup": rosters[idx % 2],
                "lineup_hash": f"h{idx % 2}",
                "battle_seed": 500 + idx // 2,
                "policy_seed": 900 + idx,
                "max_turns": 25,
                "stochastic": False,
                "record": False,
                "opp_spec": ("rule_fast", "default"),
                "gamma": 0.99,
                "gae_lambda": 0.95,
                "pbrs_scale": 1.0,
                "lives_weight": 0.4,
                "hp_weight": 0.2,
                "restart": None,
                "collect_restart": False,
            }
        )

    factory = SimFactory()
    ev = TorchEvaluator(model, "cpu")
    serial_rows = [_run_one_game_core(t, factory, lambda _ref: ev)[0] for t in tasks]

    with SpireVecWorkerPool(num_workers=2, envs_per_worker=4, device="cpu", wait_ms=0.5) as pool:
        pool.register_model("live", model)
        vec_rows = [r[0] for r in pool.collect(tasks)]

    for s_row, v_row in zip(serial_rows, vec_rows, strict=True):
        assert v_row["score"] == s_row["score"]
        assert v_row["turns"] == s_row["turns"]
        assert v_row["decisions"] == s_row["decisions"]
        assert v_row["reason"] == s_row["reason"]


def test_spire_ppo_vec_pfsp_end_to_end_smoke(tmp_path):
    """端到端冒烟：开启 batched_gpu=True（CPU 模拟）+ envs_per_worker=4 + PFSP 快照对手。"""
    out = tmp_path / "vec_pfsp_smoke"
    args = SimpleNamespace(
        out=str(out),
        resume="",
        roster_mode="meta_mirror",
        num_rosters=2,
        team_size=3,
        opponent="pfsp",
        eval_opponent="rule_fast",
        updates=2,
        games_per_update=6,
        eval_pairs_per_roster=1,
        eval_every=1,
        workers=2,
        envs_per_worker=3,
        gpu_wait_ms=0.5,
        batched_gpu=True,
        d_model=64,
        num_layers=1,
        nhead=4,
        epochs=2,
        batch_size=32,
        lr=3e-4,
        clip=0.2,
        value_coef=0.5,
        entropy_coef=0.02,
        entropy_min=0.01,
        win_aux_coef=0.25,
        target_kl=0.1,
        gamma=0.99,
        gae_lambda=0.95,
        pbrs_scale=1.0,
        pbrs_lives=0.4,
        pbrs_hp=0.2,
        ema_decay=0.9,
        restart_frac=0.5,
        max_turns=25,
        seed=20261224,
        device="cpu",
    )
    report = run(args)
    assert report["vec_gpu"] is True
    assert report["gpu_infer_stats"]["items"] > 0
    assert report["total_decisions"] > 0
    assert (out / "result.json").exists()


def test_pfsp_sample_update_plan_prevents_batch_fragmentation():
    """PFSP 每轮只抽 1 个历史快照，保证 GPU 推理最多只有 live + 1 个快照不发生批分裂。"""
    pool = PFSPPool(base_rule_kind="rule_fast")
    for k in range(6):
        pool.add_checkpoint(f"snap_{k}.pt", max_snapshots=6)
        # 故意把 snap_4 胜率压到最低（0.1），验证高失败率快照被优先采样
        pool.win_ema[f"model:snap_{k}.pt"] = 0.1 if k == 4 else 0.9

    rng = random.Random(2026)
    snap_picks: dict[str, int] = {}
    for _ in range(60):
        plan = pool.sample_update_plan(144, rng)
        # 核心不变量：同一轮返回 [(rule_opp, n_rule), (chosen_snap, n_snap)]，最多 1 个快照
        assert len(plan) == 2
        assert sum(cnt for _, cnt in plan) == 144
        (rule_opp, n_rule), (snap_opp, n_snap) = plan
        assert rule_opp == ("rule_fast", "default")
        assert snap_opp[0] == "model"
        assert n_rule >= 1 and n_snap >= 1
        snap_picks[snap_opp[1]] = snap_picks.get(snap_opp[1], 0) + 1

    # 最难快照 snap_4 应被采样最多
    assert snap_picks.get("snap_4.pt", 0) > snap_picks.get("snap_0.pt", 0)


@pytest.mark.skipif(not torch.cuda.is_available(), reason="CUDA required")
def test_cuda_graph_inference_parity_and_live_weight_update():
    """CUDA Graph 推理必须与 eager 数值一致，且 register_model 就地更新权重后立即生效。"""
    import multiprocessing as mp
    import threading

    _, battle_a = _make_sample_battle(seed=101)
    _, battle_b = _make_sample_battle(seed=202)
    st_a = encode_spire_state(battle_a, perspective="A")
    st_b = encode_spire_state(battle_b, perspective="A")
    _, m_a = get_valid_actions(battle_a.player_a, battle_a)
    _, m_b = get_valid_actions(battle_b.player_a, battle_b)

    torch.manual_seed(17)
    m_v1 = SpireBattleNet(d_model=64, num_layers=2, nhead=4).eval()
    torch.manual_seed(29)
    m_v2 = SpireBattleNet(d_model=64, num_layers=2, nhead=4).eval()

    ctx = mp.get_context("spawn")
    server = SpireGPUInferenceServer(
        num_workers=1, envs_per_worker=2, device="cuda", ctx=ctx, wait_ms=0.0, use_cuda_graph=True
    )
    server.register_model("live", m_v1)
    server.start()
    try:
        info = server.worker_connect_info(0)

        def run_pair(expected_model: SpireBattleNet) -> None:
            batcher = CooperativeVecBatcher(
                0, server.shm_buf, info["request_queue"], info["reply_conn"], active_count=2
            )
            got: list = [None, None]

            def w(slot: int, st: dict, mask: np.ndarray) -> None:
                batcher.acquire_exec()
                exc = None
                try:
                    got[slot] = VecRemoteEvaluator(batcher, slot, "live").evaluate(st, mask)
                except BaseException as err:
                    exc = err
                finally:
                    batcher.release_exec()
                    batcher.mark_thread_done(exc)

            t0 = threading.Thread(target=w, args=(0, st_a, m_a))
            t1 = threading.Thread(target=w, args=(1, st_b, m_b))
            t0.start()
            t1.start()
            t0.join()
            t1.join()
            assert batcher.error is None
            ev_ref = TorchEvaluator(copy.deepcopy(expected_model).to("cuda").eval(), "cuda")
            ref_a = ev_ref.evaluate(st_a, m_a)
            ref_b = ev_ref.evaluate(st_b, m_b)
            assert got[0][0] == pytest.approx(ref_a[0], abs=1e-5)
            assert np.allclose(got[0][1], ref_a[1], atol=1e-5)
            assert got[1][0] == pytest.approx(ref_b[0], abs=1e-5)
            assert np.allclose(got[1][1], ref_b[1], atol=1e-5)

        # 第一次推理：捕获 CUDA Graph 并校验 v1 权重
        run_pair(m_v1)
        assert "live" in server._graphs and len(server._graphs["live"]) >= 1
        # 就地更新为 v2 权重：无需重新捕获 CUDA Graph，推理结果必须立刻变为 v2
        server.register_model("live", m_v2)
        run_pair(m_v2)
    finally:
        server.stop()


def test_mixed_roster_pool_and_tiered_pfsp_weighted_chunks():
    """验证 mixed 混合阵容池（meta 跨队+随机 6v6+严格 OOD 留出）、三档阶梯 PFSP 与工时均衡分块。"""
    train_rosters, transfer_rosters = build_roster_pool(
        "mixed", num_rosters=8, seed=2026, team_size=6, random_frac=0.30
    )
    # 8 支 meta 队跨队=64 组，按 30% 随机占比混入 ~27 组随机队 → 共 ~91 组
    assert len(train_rosters) >= 85
    # 留出集为剩余未参与训练的 meta 队跨队组合
    assert len(transfer_rosters) >= 36

    # 三档规则阶梯 PFSP：单轮最多 1 档规则 + 1 个快照，且慢规则配额受 cap 保护
    pool = PFSPPool(rule_kinds=("rule_fast", "rule", "rule_v3"))
    pool.add_checkpoint("snap_01", max_snapshots=6)
    pool.add_checkpoint("snap_02", max_snapshots=6)
    pool.win_ema["rule_v3:default"] = 0.15
    pool.win_ema["rule_fast:default"] = 0.90

    rng = random.Random(99)
    seen_rules: set[str] = set()
    for _ in range(40):
        plan = pool.sample_update_plan(100, rng, slow_rule_cap_frac=0.35)
        assert len(plan) == 2
        assert sum(c for _, c in plan) == 100
        (rule_opp, n_rule), (snap_opp, n_snap) = plan
        assert rule_opp[0] in ("rule_fast", "rule", "rule_v3")
        assert snap_opp[0] == "model"
        assert n_rule >= 1 and n_snap >= 1
        if rule_opp[0] in ("rule", "rule_v3"):
            assert n_rule <= 35
        seen_rules.add(rule_opp[0])
    assert "rule_v3" in seen_rules

    # 工时均衡分块：慢规则（权重 6.0）每个 worker 分到的局数应少于快自博弈（权重 1.0）
    fake_tasks = [{"opp_spec": ("rule_v3", "default")}] * 40 + [{"opp_spec": ("model", "snap_01")}] * 120
    chunks = SpireVecWorkerPool._partition_weighted_chunks(fake_tasks, 8)
    assert len(chunks) == 8
    assert sum(len(c) for c in chunks) == 160
    assert len(chunks[0]) < len(chunks[-1])

    # 强对手 PFSP 池：不含 rule_fast，仅含 rule 与 rule_v3
    strong_pool = PFSPPool(rule_kinds=("rule", "rule_v3"))
    strong_pool.add_checkpoint("snap_0000", max_snapshots=12)
    plan = strong_pool.sample_update_plan(100, random.Random(7), slow_rule_cap_frac=0.35)
    assert len(plan) == 2
    assert plan[0][0][0] in ("rule", "rule_v3") and plan[0][1] <= 35
    assert plan[1][0] == ("model", "snap_0000") and plan[1][1] >= 65


def test_random_lead_rotation_and_rule_v3_opponent():
    """验证随机首发位交换进场与 FrozenRuleAgentV3 对手在无头对局下稳定运行。"""
    rosters, _ = build_roster_pool("meta_mirror", num_rosters=2, seed=42, team_size=4)
    torch.manual_seed(5)
    model = SpireBattleNet(d_model=64, num_layers=1, nhead=4).eval()
    factory = SimFactory()
    ev = TorchEvaluator(model, "cpu")
    task = {
        "model_path": "live",
        "pair": 0,
        "side": "A",
        "roster_idx": 0,
        "matchup": rosters[0],
        "lineup_hash": "h0",
        "battle_seed": 123,
        "policy_seed": 456,
        "max_turns": 15,
        "stochastic": False,
        "record": True,
        "opp_spec": ("rule_v3", "default"),
        "gamma": 0.99,
        "gae_lambda": 0.95,
        "pbrs_scale": 1.0,
        "lives_weight": 0.4,
        "hp_weight": 0.2,
        "lead_a": 2,
        "lead_b": 1,
        "restart": None,
        "collect_restart": True,
    }
    row, recs, rst = _run_one_game_core(task, factory, lambda _ref: ev)
    assert row["opp_key"] == "rule_v3:default"
    assert row["turns"] >= 1
    assert len(recs) >= 1
    if rst is not None:
        assert rst.lead_a == 2 and rst.lead_b == 1


def test_vec_worker_import_is_torch_free_and_vm_sort_cache_is_bounded():
    """防止回归：VecEnv worker 进程不得导入 torch（省 ~750MB/worker 提交内存），且 VM 排序缓存有上限。"""
    import subprocess
    import sys

    out = subprocess.check_output(
        [
            sys.executable,
            "-c",
            (
                "import sys, backend.ai.training.ppo.workers; "
                "from backend.sim.factory import SimFactory; "
                "f = SimFactory(); "
                "p1 = f.build_player('A', [{'name': '火花', 'skills': ['抓挠']}]); "
                "p2 = f.build_player('B', [{'name': '喵喵', 'skills': ['抓挠']}]); "
                "b = f.build_battle(p1, p2); "
                "b._first_legal_action('A'); "
                "print('torch' in sys.modules)"
            ),
        ],
        text=True,
        timeout=30,
    ).strip()
    assert out == "False", "VecEnv worker 及 battle._first_legal_action 不应导入 torch"

    from backend.vm import executor as vm_exec

    vm_exec._SORTED_EFFECTS_CACHE.clear()
    for i in range(vm_exec._SORTED_EFFECTS_CACHE_MAX + 50):
        vm_exec._sort_effects_cached((i,))
    assert len(vm_exec._SORTED_EFFECTS_CACHE) < vm_exec._SORTED_EFFECTS_CACHE_MAX
    vm_exec._SORTED_EFFECTS_CACHE.clear()


def test_spire_policy_agent_handles_charging_locked_forced_skip():
    """蓄力中若已蓄技能不可用且无合法换宠（如最后一只精灵），应走 forced_skip 而非崩溃。"""
    factory = SimFactory()
    p1 = factory.build_player("A", [{"name": "火花", "skills": ["抓挠"]}])
    p2 = factory.build_player("B", [{"name": "喵喵", "skills": ["抓挠"]}])
    battle = factory.build_battle(p1, p2)
    battle.player_a.active._charging = True
    battle.player_a.active.skills[0].sealed = True

    model = SpireBattleNet(d_model=64, num_layers=1, nhead=4).eval()
    agent = SpirePolicyAgent("A", battle.player_a, TorchEvaluator(model, "cpu"), stochastic=False, record=True)
    act = agent.choose_action(battle)
    assert act.kind == "gather"
    assert agent.forced_skips == 1
    assert len(agent.records) == 0


def test_make_ctx_falls_back_to_python_on_cython_int32_overflow():
    """极长对局中翻倍机制使属性/印记突破 32 位 C int 时，_make_ctx 应自动回退 Python 而非崩溃。"""
    from backend.engine.battle import _make_ctx
    from backend.vm.effect import StatBuffEffect

    factory = SimFactory()
    p1 = factory.build_player("A", [{"name": "火花", "skills": ["抓挠"]}])
    p2 = factory.build_player("B", [{"name": "喵喵", "skills": ["抓挠"]}])
    battle = factory.build_battle(p1, p2)
    huge = 1 << 35
    battle.player_a.active.add_effect(
        StatBuffEffect(name="极巨强化", source="测试", stat_key="atk", steps=huge, ttl=-1)
    )
    battle.globals.apply_mark("A", "星陨印记", "negative", huge, coexist=True)
    ctx = _make_ctx(
        battle.player_a.active,
        battle.player_b.active,
        None,
        None,
        battle.globals,
        team="A",
        turn=40,
    )
    assert ctx.stat_stages_self["atk"] >= huge
    assert ctx.mark_stacks_own["星陨印记"] >= huge
