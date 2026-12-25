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
from backend.ai.models.spire.spire_model import (
    DEFAULT_VALUE_BINS,
    SpireBattleNet,
    hl_gauss_loss,
    hl_gauss_target_probs,
    symexp,
    symlog,
)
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


def test_fog_of_war_zero_leakage_invariance():
    """暗后排 + 暗配招核心不变量：任意篡改对手未出场板凳、未释放技能与未使用道具，编码张量逐位完全一致。"""
    from backend.sim.player import Item

    factory = SimFactory()
    own_team = [
        {"name": "迪莫", "skills": ["抓挠", "暴打", "爆冲", "防御"]},
        {"name": "火花", "skills": ["抓挠", "暴打", "爆冲", "防御"]},
        {"name": "喵喵", "skills": ["抓挠", "暴打", "爆冲", "防御"]},
    ]
    opp_team_1 = [
        {"name": "火花", "skills": ["暗突袭", "暴打", "爆裂飞弹", "崩拳"]},
        {"name": "喵喵", "skills": ["抓挠", "孢子", "孢子爆散", "防御"]},
        {"name": "水蓝蓝", "skills": ["抓挠", "暴风雪", "暴风眼", "防御"]},
    ]
    # 对手在场仍是同一只火花，但 4 个未释放技能、未出场板凳精灵及未使用道具完全不同
    opp_team_2 = [
        {"name": "火花", "skills": ["防御", "薄纱环", "暗箱操作", "热身运动"]},
        {"name": "迪莫", "skills": ["抓挠", "暴打", "爆冲", "防御"]},
        {"name": "迪莫", "skills": ["抓挠", "暴打", "爆冲", "防御"]},
    ]

    b1 = factory.build_battle(
        factory.build_player("A", copy.deepcopy(own_team), item=Item.wish()),
        factory.build_player("B", opp_team_1, item=Item.wish()),
    )
    b2 = factory.build_battle(
        factory.build_player("A", copy.deepcopy(own_team), item=Item.wish()),
        factory.build_player("B", opp_team_2, item=Item.leader()),
    )
    # 故意把 b2 未出场板凳血量砍半，验证 global_features[28] 绝不偷看未出场板凳血量
    b2.player_b.team[1].current_hp = max(1, b2.player_b.team[1].current_hp // 2)
    b1.player_b.active.energy = 4
    b2.player_b.active.energy = 4

    s1 = encode_spire_state(b1, perspective="A", fog_of_war=True)
    s2 = encode_spire_state(b2, perspective="A", fog_of_war=True)

    for key in s1:
        assert np.array_equal(s1[key], s2[key]), f"Fog-of-war leaked hidden opponent info in '{key}'"

    # 未亮招前对方技能槽全 0，对方未出场板凳全 0，对方未用道具全 0
    assert np.all(s1["opp_skill_ids"] == 0)
    assert np.all(s1["sprite_ids"][7:12] == 0)
    assert np.all(s1["global_features"][11:14] == 0.0)
    # 公开物种本系先验必须给出非零保守威胁（不再错误输出 0.0），且能量归零时回落
    assert float(s1["global_features"][18]) > 0.0
    b1.player_b.active.energy = 0
    s_no_en = encode_spire_state(b1, perspective="A", fog_of_war=True)
    assert float(s_no_en["global_features"][18]) <= float(s1["global_features"][18])


def test_fog_of_war_dynamic_revelation_and_bench_memory():
    """验证对手出招后技能实时揭示、换人后历史出场精灵被板凳记住、使用道具后道具可见。"""
    from backend.sim.player import Item

    factory = SimFactory()
    own_team = [
        {"name": "迪莫", "skills": ["抓挠", "暴打", "爆冲", "防御"]},
        {"name": "火花", "skills": ["抓挠", "暴打", "爆冲", "防御"]},
    ]
    opp_team = [
        {"name": "火花", "skills": ["抓挠", "暴打", "爆裂飞弹", "防御"]},
        {"name": "喵喵", "skills": ["抓挠", "孢子", "孢子爆散", "防御"]},
        {"name": "水蓝蓝", "skills": ["抓挠", "暴风雪", "暴风眼", "防御"]},
    ]
    battle = factory.build_battle(
        factory.build_player("A", own_team, item=Item.wish()),
        factory.build_player("B", opp_team, item=Item.wish()),
    )
    opp_lead = battle.player_b.active
    seen_sprites = {id(opp_lead)}

    # 1) 对手首发放出「爆裂飞弹」后，仅该技能出现在 opp_skill_ids[0]
    opp_lead.inc_counter("skill_used:爆裂飞弹")
    st1 = encode_spire_state(battle, perspective="A", fog_of_war=True, seen_opp_sprites=seen_sprites)
    assert int(st1["opp_skill_ids"][0]) > 0
    assert np.all(st1["opp_skill_ids"][1:] == 0)

    # 2) 对手换上喵喵后，已见过的火花被记在板凳 7 号槽，从未出场的水蓝蓝仍在迷雾中（8..11 全 0）
    battle.player_b.active_index = 1
    seen_sprites.add(id(battle.player_b.active))
    st2 = encode_spire_state(battle, perspective="A", fog_of_war=True, seen_opp_sprites=seen_sprites)
    assert int(st2["sprite_ids"][7]) > 0
    assert np.all(st2["sprite_ids"][8:12] == 0)

    # 3) 对手用过一次道具后，global_features[11] 变为 1.0
    battle.player_b.item.use(turn=1)
    st3 = encode_spire_state(battle, perspective="A", fog_of_war=True, seen_opp_sprites=seen_sprites)
    assert float(st3["global_features"][11]) == pytest.approx(1.0)


def test_fog_of_war_asymmetric_critic_e2e_training(tmp_path):
    """端到端冒烟：--fog-of-war + --asymmetric-critic 完整走通 2 轮 PPO + 特权 Critic 更新。"""
    import argparse

    out = tmp_path / "fog_asym_smoke"
    args = argparse.Namespace(
        out=str(out),
        resume="",
        roster_mode="meta_mirror",
        num_rosters=2,
        random_frac=0.0,
        random_lead=False,
        fog_of_war=True,
        asymmetric_critic=True,
        team_size=3,
        opponent="pfsp_strong",
        eval_opponent="rule_fast",
        keep_all_updates=False,
        milestone_every=0,
        max_snapshots=4,
        bf16_train=False,
        warmup_steps=0,
        updates=2,
        games_per_update=4,
        eval_pairs_per_roster=1,
        max_eval_pairs=2,
        eval_every=2,
        workers=1,
        envs_per_worker=2,
        gpu_wait_ms=0.0,
        batched_gpu=False,
        d_model=32,
        num_layers=1,
        nhead=2,
        epochs=2,
        batch_size=16,
        lr=3e-4,
        clip=0.2,
        value_coef=0.5,
        entropy_coef=0.02,
        entropy_min=0.005,
        win_aux_coef=0.25,
        target_kl=0.05,
        gamma=0.99,
        gae_lambda=0.95,
        pbrs_scale=1.0,
        pbrs_lives=0.4,
        pbrs_hp=0.2,
        ema_decay=0.9,
        restart_frac=0.0,
        max_turns=20,
        seed=20261225,
        device="cpu",
    )
    report = run(args)
    assert report["total_decisions"] > 0
    assert len(report["history"]) == 2
    assert "critic_value_loss" in report["history"][0]["update"]
    assert np.isfinite(report["history"][0]["update"]["critic_value_loss"])
    # 产出的检查点仍是纯标准 SpireBattleNet（推理零特权依赖）
    loaded = SpireBattleNet.load(str(out / "model_ema.pt"), device="cpu")
    assert loaded.num_params > 0
    assert loaded.value_bins == DEFAULT_VALUE_BINS
    assert loaded.use_symlog_inputs is True


def test_hl_gauss_symlog_roundtrip_outliers_and_bimodal_expectation():
    """验证 symlog/symexp 可逆性、HL-Gauss 概率归一化、离群值稳定性与双峰胜负无偏期望。"""
    xs = torch.tensor([-10.0, -2.0, -1.0, -0.25, 0.0, 0.25, 1.0, 2.0, 10.0])
    assert torch.allclose(symexp(symlog(xs)), xs, atol=1e-5)

    edges = torch.linspace(-1.5, 1.5, 52, dtype=torch.float32)
    centers = 0.5 * (edges[:-1] + edges[1:])
    bin_vals = symexp(centers)
    sigma = 0.75 * (3.0 / 51.0)

    ys = torch.tensor([-2.0, -1.6, -1.0, -0.5, 0.0, 0.5, 1.0, 1.6, 2.0])
    probs = hl_gauss_target_probs(ys, edges, sigma, apply_symlog=True)
    assert probs.shape == (len(ys), 51)
    assert torch.isfinite(probs).all()
    assert (probs >= 0.0).all()
    assert torch.allclose(probs.sum(dim=-1), torch.ones(len(ys)), atol=1e-5)

    decoded = (probs * bin_vals.unsqueeze(0)).sum(dim=-1)
    assert (decoded - ys).abs().max().item() < 0.005

    # 双峰 75% 胜 (+1) / 25% 负 (-1)：真实期望 +0.50，E[symexp(Z)] 应无偏还原
    p_mix = 0.75 * probs[ys == 1.0] + 0.25 * probs[ys == -1.0]
    mix_val = float((p_mix * bin_vals.unsqueeze(0)).sum(dim=-1).item())
    assert mix_val == pytest.approx(0.5, abs=0.005)

    # 极端离群回报（±1e6）不得产生 NaN / Inf
    extreme = torch.tensor([-1e6, 1e6], dtype=torch.float32)
    p_ext = hl_gauss_target_probs(extreme, edges, sigma, apply_symlog=True)
    assert torch.isfinite(p_ext).all()
    assert torch.allclose(p_ext.sum(dim=-1), torch.ones(2), atol=1e-5)
    logits = torch.zeros((2, 51), requires_grad=True)
    loss = hl_gauss_loss(logits, extreme, edges, sigma, apply_symlog=True)
    assert torch.isfinite(loss)
    loss.backward()
    assert torch.isfinite(logits.grad).all()


def test_spire_model_hl_gauss_legacy_compat_and_migration(tmp_path):
    """验证 51 桶默认存取、旧版无字段标量检查点兼容、以及标量→HL-Gauss 迁移保策略一致。"""
    _, battle = _make_sample_battle(seed=31415)
    raw = encode_spire_state(battle, perspective="A")
    batch = {k: torch.from_numpy(v).unsqueeze(0) for k, v in raw.items()}

    # 1) 默认 51 桶 + symlog_inputs 模型
    m51 = SpireBattleNet(d_model=64, num_layers=1, nhead=4).eval()
    assert m51.is_distributional_value and m51.value_bins == 51 and m51.use_symlog_inputs is True
    with torch.no_grad():
        val, v_logits, p_logits, w_logit = m51.forward_train(batch)
    assert val.shape == (1, 1) and v_logits.shape == (1, 51)
    assert p_logits.shape == (1, NUM_ACTIONS) and w_logit.shape == (1, 1)
    # 51 桶对称支撑下，初始期望值自然落在 0 附近
    assert abs(float(val.item())) < 0.35

    p51 = tmp_path / "m51.pt"
    m51.save(str(p51))
    m51_loaded = SpireBattleNet.load(str(p51), device="cpu")
    assert m51_loaded.value_bins == 51 and m51_loaded.use_symlog_inputs is True
    with torch.no_grad():
        v2, l2, _ = m51_loaded.forward_full(batch)
    assert torch.allclose(val, v2, atol=1e-5)
    assert torch.allclose(p_logits, l2, atol=1e-5)

    # 2) 模拟历史标量检查点（删掉新字段 value_bins / use_symlog_inputs / use_ir_catalog / second_pass_layers / use_dense_aux）
    m1 = SpireBattleNet(
        d_model=64,
        num_layers=1,
        nhead=4,
        value_bins=1,
        use_symlog_inputs=False,
        use_ir_catalog=False,
        second_pass_layers=0,
        use_dense_aux=False,
    ).eval()
    p_legacy = tmp_path / "legacy_scalar.pt"
    m1.save(str(p_legacy))
    blob = torch.load(str(p_legacy), map_location="cpu", weights_only=False)
    for k in (
        "value_bins",
        "value_v_min",
        "value_v_max",
        "value_sigma_ratio",
        "use_symlog_inputs",
        "use_ir_catalog",
        "second_pass_layers",
        "use_dense_aux",
    ):
        blob.pop(k, None)
    torch.save(blob, str(p_legacy))

    m1_loaded = SpireBattleNet.load(str(p_legacy), device="cpu")
    assert m1_loaded.value_bins == 1 and not m1_loaded.is_distributional_value
    assert m1_loaded.use_symlog_inputs is False
    assert m1_loaded.use_ir_catalog is False
    assert m1_loaded.second_pass_layers == 0
    assert m1_loaded.use_dense_aux is False
    with torch.no_grad():
        v_orig, l_orig, _ = m1.forward_full(batch)
        v_leg, l_leg, _ = m1_loaded.forward_full(batch)
    assert torch.allclose(v_orig, v_leg, atol=1e-5)
    assert torch.allclose(l_orig, l_leg, atol=1e-5)

    # 3) 标量 → 51 桶迁移：策略 logits 必须逐位一致，价值头变为 51 桶且保持原输入缩放口径
    migrated = m1_loaded.migrate_value_head_to_hl_gauss(value_bins=51).eval()
    assert migrated.value_bins == 51 and migrated.use_symlog_inputs is False
    with torch.no_grad():
        _, mv_logits, mp_logits, _ = migrated.forward_train(batch)
    assert mv_logits.shape == (1, 51)
    assert torch.allclose(mp_logits, l_orig, atol=1e-5)


def test_zero_init_ir_catalog_warmstart_parity_masking_and_equivariance(tmp_path):
    """验证零初始化静态图鉴/IR 编码器：热启动第一步严格不变、PAD 严控归零、梯度流动与槽位等变。"""
    from backend.ai.models.spire.spire_catalog import (
        SKILL_CATALOG_DIM,
        SPECIES_CATALOG_DIM,
        TRAIT_CATALOG_DIM,
        build_static_catalog_tables,
    )
    from backend.ai.training.ppo.core import ppo_update

    tables = build_static_catalog_tables()
    assert tables["skill"].shape[1] == SKILL_CATALOG_DIM
    assert tables["trait"].shape[1] == TRAIT_CATALOG_DIM
    assert tables["species"].shape[1] == SPECIES_CATALOG_DIM
    for name, arr in tables.items():
        assert np.isfinite(arr).all(), f"nonfinite in catalog {name}"
        assert np.all(arr[0] == 0.0), f"row 0 of catalog {name} must be all-zero PAD"
        assert (arr[1:].abs().sum() if hasattr(arr, "abs") else np.abs(arr[1:]).sum()) > 0.0

    _, battle = _make_sample_battle(seed=27182)
    raw = encode_spire_state(battle, perspective="A")
    _, mask = get_valid_actions(battle.player_a, battle)
    batch = {k: torch.from_numpy(v).unsqueeze(0) for k, v in raw.items()}

    # 1) 旧模型（无 IR 图鉴）挂载零初始化 IR 编码器后，第一步输出必须逐位一致
    torch.manual_seed(123)
    base = SpireBattleNet(
        d_model=64, num_layers=1, nhead=4, value_bins=51, use_ir_catalog=False
    ).eval()
    upgraded = base.attach_ir_catalog().eval()
    assert upgraded.use_ir_catalog is True
    for mlp in (upgraded.skill_catalog_mlp, upgraded.trait_catalog_mlp, upgraded.species_catalog_mlp):
        assert mlp is not None
        assert torch.all(mlp.net[-1].weight == 0.0)
        assert torch.all(mlp.net[-1].bias == 0.0)

    with torch.no_grad():
        v0, vl0, l0, w0 = base.forward_train(batch)
        v1, vl1, l1, w1 = upgraded.forward_train(batch)
    assert torch.allclose(v0, v1, atol=1e-6)
    assert torch.allclose(vl0, vl1, atol=1e-6)
    assert torch.allclose(l0, l1, atol=1e-6)
    assert torch.allclose(w0, w1, atol=1e-6)

    # 2) PAD/隐藏槽位（id == 0）即使在 MLP 权重/偏置非零后也必须产出严格 0 残差（防迷雾泄露）
    with torch.no_grad():
        for mlp in (upgraded.skill_catalog_mlp, upgraded.trait_catalog_mlp, upgraded.species_catalog_mlp):
            mlp.net[-1].weight.fill_(0.25)
            mlp.net[-1].bias.fill_(0.5)
        zeros_feat = torch.zeros((1, 4, SKILL_CATALOG_DIM))
        pad_out = upgraded.skill_catalog_mlp(zeros_feat, torch.zeros((1, 4), dtype=torch.bool))
        assert torch.all(pad_out == 0.0)

        # 3) 即使残差非零，交换技能槽 0 与 1 仍保持严格槽位置换等变
        va, la, _ = upgraded.forward_full(batch)
        swapped = {k: v.clone() for k, v in batch.items()}
        for key in ("skill_ids", "skill_elements", "skill_features"):
            swapped[key][:, [0, 1]] = swapped[key][:, [1, 0]]
        vb, lb, _ = upgraded.forward_full(swapped)
        assert torch.allclose(va, vb, atol=1e-5)
        assert torch.allclose(la[0, 0], lb[0, 1], atol=1e-5)
        assert torch.allclose(la[0, 1], lb[0, 0], atol=1e-5)

    # 4) 从全零出发执行 PPO 更新后，IR 残差编码器末层权重脱离全零并正常存取
    fresh = base.attach_ir_catalog()
    opt = torch.optim.AdamW(fresh.parameters(), lr=3e-3)
    act = int(np.flatnonzero(mask > 0)[0])
    recs = [
        {
            "state": raw,
            "mask": mask.astype(np.float32),
            "action": act,
            "old_logp": -1.0,
            "return": 1.0,
            "advantage": 0.5,
            "win_target": 1.0,
        }
        for _ in range(8)
    ]
    ppo_update(fresh, opt, recs, device="cpu", epochs=2, batch_size=4, target_kl=0.0)
    assert fresh.skill_catalog_mlp.net[-1].weight.abs().max().item() > 0.0
    assert fresh.species_catalog_mlp.net[-1].weight.abs().max().item() > 0.0

    ckpt = tmp_path / "ir_cat.pt"
    fresh.eval().save(str(ckpt))
    loaded = SpireBattleNet.load(str(ckpt), device="cpu")
    assert loaded.use_ir_catalog is True
    with torch.no_grad():
        vf, lf, _ = fresh.forward_full(batch)
        vl, ll, _ = loaded.forward_full(batch)
    assert torch.allclose(vf, vl, atol=1e-5)
    assert torch.allclose(lf, ll, atol=1e-5)


def test_second_pass_opp_prediction_zero_init_equivariance_and_labeling(tmp_path):
    """验证同步回合对手预测头与零初始化二次前向：热启动零误差、非零门控双侧置换等变、真实对局标注与梯度激活。"""
    from backend.ai.training.ppo.core import ppo_update

    _, battle = _make_sample_battle(seed=16180)
    raw = encode_spire_state(battle, perspective="A")
    _, mask = get_valid_actions(battle.player_a, battle)
    batch = {k: torch.from_numpy(v).unsqueeze(0) for k, v in raw.items()}

    # 1) 单遍模型挂载零初始化二次前向后，第一步输出必须逐位一致
    torch.manual_seed(321)
    base = SpireBattleNet(
        d_model=64, num_layers=1, nhead=4, value_bins=51, use_ir_catalog=True, second_pass_layers=0
    ).eval()
    upgraded = base.attach_second_pass(second_pass_layers=1).eval()
    assert upgraded.has_second_pass and upgraded.second_pass_layers == 1
    for fb in (upgraded.own_act_feedback, upgraded.opp_act_feedback, upgraded.global_act_feedback):
        assert fb is not None
        assert torch.all(fb.net[-1].weight == 0.0)
        assert torch.all(fb.net[-1].bias == 0.0)
    for layer in upgraded.refine_layers:
        assert float(layer.alpha_attn.item()) == 0.0
        assert float(layer.alpha_ffn.item()) == 0.0

    with torch.no_grad():
        v0, vl0, l0, w0, o0 = base.forward_train_with_aux(batch)
        v1, vl1, l1, w1, o1 = upgraded.forward_train_with_aux(batch)
    assert o0 is None and o1 is not None and o1.shape == (1, SpireBattleNet.NUM_OPP_ACTIONS)
    assert torch.allclose(v0, v1, atol=1e-6)
    assert torch.allclose(vl0, vl1, atol=1e-6)
    assert torch.allclose(l0, l1, atol=1e-6)
    assert torch.allclose(w0, w1, atol=1e-6)

    # 2) 将二次前向门控与回注权重置为非零后，己方与对手技能槽均保持严格置换等变
    with torch.no_grad():
        for fb in (upgraded.own_act_feedback, upgraded.opp_act_feedback, upgraded.global_act_feedback):
            fb.net[-1].weight.fill_(0.05)
            fb.net[-1].bias.fill_(0.02)
        for layer in upgraded.refine_layers:
            layer.alpha_attn.fill_(0.3)
            layer.alpha_ffn.fill_(0.3)

        va, _, la, _, oa = upgraded.forward_train_with_aux(batch)

        # 交换己方技能槽 0 与 1
        swap_own = {k: v.clone() for k, v in batch.items()}
        for key in ("skill_ids", "skill_elements", "skill_features"):
            swap_own[key][:, [0, 1]] = swap_own[key][:, [1, 0]]
        vb, _, lb, _, ob = upgraded.forward_train_with_aux(swap_own)
        assert torch.allclose(va, vb, atol=1e-5)
        assert torch.allclose(oa, ob, atol=1e-5)
        assert torch.allclose(la[0, 0], lb[0, 1], atol=1e-5)
        assert torch.allclose(la[0, 1], lb[0, 0], atol=1e-5)

        # 交换对手技能槽 0 与 1
        swap_opp = {k: v.clone() for k, v in batch.items()}
        for key in ("opp_skill_ids", "opp_skill_elements", "opp_skill_features"):
            swap_opp[key][:, [0, 1]] = swap_opp[key][:, [1, 0]]
        vc, _, lc, _, oc = upgraded.forward_train_with_aux(swap_opp)
        assert torch.allclose(va, vc, atol=1e-5)
        assert torch.allclose(la, lc, atol=1e-5)
        assert torch.allclose(oa[0, 0], oc[0, 1], atol=1e-5)
        assert torch.allclose(oa[0, 1], oc[0, 0], atol=1e-5)

    # 3) 真实对局采样自动标注 opp_action（全信息与 fog_of_war 均不越界且对齐有效槽位）
    rosters, _ = build_roster_pool("meta_mirror", num_rosters=2, seed=42, team_size=3)
    factory = SimFactory()
    ev = TorchEvaluator(upgraded, "cpu")
    for fog in (False, True):
        task = {
            "model_path": "live",
            "pair": 0,
            "side": "A",
            "roster_idx": 0,
            "matchup": rosters[0],
            "lineup_hash": "h0",
            "battle_seed": 777,
            "policy_seed": 888,
            "max_turns": 15,
            "stochastic": False,
            "record": True,
            "opp_spec": ("rule_fast", "default"),
            "gamma": 0.99,
            "gae_lambda": 0.95,
            "pbrs_scale": 1.0,
            "lives_weight": 0.4,
            "hp_weight": 0.2,
            "fog_of_war": fog,
            "restart": None,
            "collect_restart": False,
        }
        _, recs, _ = _run_one_game_core(task, factory, lambda _ref: ev)
        assert len(recs) > 0
        labeled = [r["opp_action"] for r in recs if r.get("opp_action", -1) >= 0]
        if not fog:
            assert len(labeled) > 0
        for r in recs:
            oa_idx = int(r.get("opp_action", -1))
            assert -1 <= oa_idx < SpireBattleNet.NUM_OPP_ACTIONS
            if r.get("is_replacement"):
                assert oa_idx == -1

    # 4) 从全零出发执行 ppo_update：二次前向门控、回注投影与对手预测头均正常获得梯度并收敛，存取一致
    fresh = base.attach_second_pass(second_pass_layers=1)
    opt = torch.optim.AdamW(fresh.parameters(), lr=3e-3)
    act = int(np.flatnonzero(mask > 0)[0])
    # 选取一个肯定有效的对手动作（如聚能=15 或 0 号非空技能）
    valid_opp_act = 0 if int(raw["opp_skill_ids"][0]) > 0 else 15
    syn_recs = [
        {
            "state": raw,
            "mask": mask.astype(np.float32),
            "action": act,
            "old_logp": -1.2,
            "return": 0.9,
            "advantage": 0.5,
            "win_target": 1.0,
            "opp_action": valid_opp_act,
        }
        for _ in range(16)
    ]
    m_first = ppo_update(fresh, opt, syn_recs, device="cpu", epochs=1, batch_size=8, target_kl=0.0)
    m_last = m_first
    for _ in range(5):
        m_last = ppo_update(fresh, opt, syn_recs, device="cpu", epochs=2, batch_size=8, target_kl=0.0)
    assert m_last["opp_loss"] < m_first["opp_loss"]
    assert m_last["opp_acc"] >= 0.9
    assert abs(float(fresh.refine_layers[0].alpha_attn.item())) > 0.0
    assert fresh.opp_act_feedback.net[-1].weight.abs().max().item() > 0.0

    ckpt = tmp_path / "second_pass.pt"
    fresh.eval().save(str(ckpt))
    loaded = SpireBattleNet.load(str(ckpt), device="cpu")
    assert loaded.second_pass_layers == 1
    with torch.no_grad():
        vf, _, lf, _, of = fresh.forward_train_with_aux(batch)
        vl, _, ll, _, ol = loaded.forward_train_with_aux(batch)
    assert torch.allclose(vf, vl, atol=1e-5)
    assert torch.allclose(lf, ll, atol=1e-5)
    assert torch.allclose(of, ol, atol=1e-5)


def test_hl_gauss_ppo_update_reduces_value_error():
    """验证 51 桶 HL-Gauss 在 ppo_update 下能有效拟合异质回报并输出 value_mae / explained_var。"""
    from backend.ai.training.ppo.core import ppo_update

    _, b1 = _make_sample_battle(seed=101)
    _, b2 = _make_sample_battle(seed=202)
    s1 = encode_spire_state(b1, perspective="A")
    s2 = encode_spire_state(b2, perspective="A")
    _, m1 = get_valid_actions(b1.player_a, b1)
    _, m2 = get_valid_actions(b2.player_a, b2)
    a1 = int(np.flatnonzero(m1 > 0)[0])
    a2 = int(np.flatnonzero(m2 > 0)[0])

    torch.manual_seed(42)
    model = SpireBattleNet(d_model=64, num_layers=1, nhead=4, value_bins=51, use_symlog_inputs=True)
    opt = torch.optim.AdamW(model.parameters(), lr=3e-3)

    recs = []
    for _ in range(16):
        recs.append({
            "state": s1, "mask": m1.astype(np.float32), "action": a1,
            "old_logp": -1.5, "return": 1.4, "advantage": 0.5, "win_target": 1.0,
        })
        recs.append({
            "state": s2, "mask": m2.astype(np.float32), "action": a2,
            "old_logp": -1.5, "return": -1.3, "advantage": -0.5, "win_target": 0.0,
        })

    first = ppo_update(model, opt, recs, device="cpu", epochs=1, batch_size=16, target_kl=0.0)
    last = first
    for _ in range(6):
        last = ppo_update(model, opt, recs, device="cpu", epochs=2, batch_size=16, target_kl=0.0)

    assert "value_mae" in last and "explained_var" in last
    assert last["value_mae"] < first["value_mae"]
    assert last["value_mae"] < 0.25
    assert last["explained_var"] > 0.90


def test_dense_short_horizon_aux_heads_labeling_warmstart_and_ppo_convergence(tmp_path):
    """验证稠密短视距辅助头：桶边界、热启动零扰动、真实对局标注（含 turn_cap 过滤）与 PPO/Critic 收敛。"""
    from backend.ai.models.spire.spire_encoder import (
        NUM_TURNS_LEFT_BUCKETS,
        SHORT_HORIZON_DIM,
        turns_left_to_bucket,
    )
    from backend.ai.search.evaluator import TorchEvaluator
    from backend.ai.training.ppo.agents import build_roster_pool
    from backend.ai.training.ppo.core import critic_update, ppo_update
    from backend.ai.training.ppo.workers import _run_one_game_core
    from backend.sim.factory import SimFactory

    # 1) 剩余回合分桶边界校验：[1-2, 3-5, 6-10, 11-18, 19-30, 31+]
    expected = [
        (1, 0), (2, 0),
        (3, 1), (5, 1),
        (6, 2), (10, 2),
        (11, 3), (18, 3),
        (19, 4), (30, 4),
        (31, 5), (80, 5),
    ]
    for rem, bkt in expected:
        assert turns_left_to_bucket(rem) == bkt

    # 2) attach_dense_aux 热启动零扰动 & 推理 forward 与 forward_full 数值严格一致
    _, battle = _make_sample_battle(seed=27182)
    raw = encode_spire_state(battle, perspective="A")
    _, mask = get_valid_actions(battle.player_a, battle)
    batch = {k: torch.from_numpy(v).unsqueeze(0) for k, v in raw.items()}

    torch.manual_seed(654)
    base = SpireBattleNet(
        d_model=64,
        num_layers=1,
        nhead=4,
        value_bins=51,
        use_ir_catalog=True,
        second_pass_layers=1,
        use_dense_aux=False,
    ).eval()
    upgraded = base.attach_dense_aux().eval()
    assert not base.has_dense_aux and upgraded.has_dense_aux and upgraded.dense_aux_from_h1
    assert SpireBattleNet(d_model=64, num_layers=1, nhead=4).has_dense_aux is False

    with torch.no_grad():
        out0 = base.forward_train_aux(batch)
        out1 = upgraded.forward_train_aux(batch)
        vf_inf, lf_inf = upgraded.forward(batch)
        vf_full, lf_full, _ = upgraded.forward_full(batch)

    assert out0["short_horizon"] is None and out0["turns_left_logits"] is None
    assert out1["short_horizon"] is not None and out1["short_horizon"].shape == (1, SHORT_HORIZON_DIM)
    assert out1["turns_left_logits"] is not None and out1["turns_left_logits"].shape == (1, NUM_TURNS_LEFT_BUCKETS)
    for key in ("value", "value_logits", "policy_logits", "win_logit", "opp_logits"):
        assert torch.allclose(out0[key], out1[key], atol=1e-6)
    assert torch.allclose(vf_inf, vf_full, atol=1e-6)
    assert torch.allclose(lf_inf, lf_full, atol=1e-6)

    # 3) 真实对局自动标注：decisive 产生有效且单调非增的剩余回合桶；turn_cap 自动屏蔽剩余回合桶 (-1)
    rosters, _ = build_roster_pool("meta_mirror", num_rosters=2, seed=42, team_size=3)
    factory = SimFactory()
    ev = TorchEvaluator(upgraded, "cpu")
    for fog, max_t in ((False, 60), (True, 60), (False, 2)):
        task = {
            "model_path": "live",
            "pair": 0,
            "side": "A",
            "roster_idx": 0,
            "matchup": rosters[0],
            "lineup_hash": "h0",
            "battle_seed": 31415,
            "policy_seed": 27182,
            "max_turns": max_t,
            "stochastic": False,
            "record": True,
            "opp_spec": ("rule_fast", "default"),
            "gamma": 0.99,
            "gae_lambda": 0.95,
            "pbrs_scale": 1.0,
            "lives_weight": 0.4,
            "hp_weight": 0.2,
            "fog_of_war": fog,
            "restart": None,
            "collect_restart": False,
        }
        row, recs, _ = _run_one_game_core(task, factory, lambda _ref: ev)
        assert len(recs) > 0
        prev_bkt = NUM_TURNS_LEFT_BUCKETS
        for r in recs:
            assert "_hp_alive_snap" not in r
            assert r.get("short_horizon_valid") is True
            sh_t = np.asarray(r["short_horizon_target"], dtype=np.float32)
            assert sh_t.shape == (SHORT_HORIZON_DIM,) and np.isfinite(sh_t).all()
            bkt = int(r["turns_left_bucket"])
            if row["reason"] == "decisive":
                assert 0 <= bkt < NUM_TURNS_LEFT_BUCKETS
                assert bkt <= prev_bkt
                prev_bkt = bkt
            else:
                assert bkt == -1

    # 4) PPO 更新与 Asymmetric Critic 更新均可有效拟合短视距变化与剩余回合桶，存取完全一致
    fresh = base.attach_dense_aux()
    opt = torch.optim.AdamW(fresh.parameters(), lr=3e-3)
    act = int(np.flatnonzero(mask > 0)[0])
    target_delta = np.array([-0.45, -0.80, 0.0, -1.0, -0.90, -1.35, -1.0, -1.0], dtype=np.float32)
    syn_recs = [
        {
            "state": raw,
            "full_state": raw,
            "mask": mask.astype(np.float32),
            "action": act,
            "old_logp": -1.2,
            "return": 0.85,
            "advantage": 0.4,
            "win_target": 1.0,
            "opp_action": 15,
            "short_horizon_target": target_delta,
            "short_horizon_valid": True,
            "turns_left_bucket": 2,
        }
        for _ in range(16)
    ]
    m_first = ppo_update(fresh, opt, syn_recs, device="cpu", epochs=1, batch_size=8, target_kl=0.0)
    m_last = m_first
    for _ in range(6):
        m_last = ppo_update(fresh, opt, syn_recs, device="cpu", epochs=2, batch_size=8, target_kl=0.0)
    assert m_last["sh_loss"] < m_first["sh_loss"]
    assert m_last["sh_mae"] < 0.15
    assert m_last["tl_loss"] < m_first["tl_loss"]
    assert m_last["tl_acc"] >= 0.9

    c_opt = torch.optim.AdamW(fresh.parameters(), lr=1e-3)
    c_metrics = critic_update(fresh, c_opt, syn_recs, device="cpu", epochs=1, batch_size=8)
    assert np.isfinite(c_metrics["critic_value_loss"])

    ckpt = tmp_path / "dense_aux.pt"
    fresh.eval().save(str(ckpt))
    loaded = SpireBattleNet.load(str(ckpt), device="cpu")
    assert loaded.has_dense_aux is True
    with torch.no_grad():
        af = fresh.forward_train_aux(batch)
        al = loaded.forward_train_aux(batch)
    for key in ("value", "policy_logits", "opp_logits", "short_horizon", "turns_left_logits"):
        assert torch.allclose(af[key], al[key], atol=1e-5)
