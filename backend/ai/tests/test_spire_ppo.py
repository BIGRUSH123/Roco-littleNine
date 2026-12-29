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
    assert torch.allclose(logits1[0, 2:22], logits2[0, 2:22], atol=1e-5)
    assert torch.allclose(logits1[0, 22], logits2[0, 23], atol=1e-5)
    assert torch.allclose(logits1[0, 23], logits2[0, 22], atol=1e-5)
    assert torch.allclose(logits1[0, 24:], logits2[0, 24:], atol=1e-5)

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


def test_pfsp_diverse_and_multi_style_eval(tmp_path):
    """验证多风格 PFSP 对手池（adaptive_counter / turtle_counter / rule_v2_plan）与多风格选模评估。"""
    import random

    from backend.ai.training.ppo.core import (
        MULTI_STYLE_EVAL_OPPONENTS,
        PFSPPool,
        evaluate_suite,
        parse_rule_opponent_list,
    )
    from backend.ai.training.ppo.workers import _make_opponent, _run_one_game_core

    # 1) 解析预设与别名
    assert parse_rule_opponent_list("multi_style") == MULTI_STYLE_EVAL_OPPONENTS
    assert parse_rule_opponent_list("style_adaptive_counter, style_turtle_counter, rule_v2_plan") == (
        "adaptive_counter",
        "turtle_counter",
        "rule_v2_plan",
    )
    with pytest.raises(ValueError):
        parse_rule_opponent_list("unknown_opp")

    # 2) PFSPPool 多风格慢规则配额封顶与自适应采样
    pool = PFSPPool(rule_kinds=MULTI_STYLE_EVAL_OPPONENTS)
    pool.add_checkpoint("snap_1")
    pool.win_ema["rule_v2_plan:default"] = 0.0
    pool.win_ema["turtle_counter:default"] = 0.0
    pool.win_ema["rule_fast:default"] = 1.0
    pool.win_ema["adaptive_counter:default"] = 1.0
    rng = random.Random(123)
    for _ in range(20):
        plan = pool.sample_update_plan(20, rng, slow_rule_cap_frac=0.35)
        rule_opp, rule_cnt = plan[0]
        if rule_opp[0] in ("rule_v2_plan", "turtle_counter"):
            assert rule_cnt <= 7

    # 3) 三种新对手可在 _run_one_game_core 中正常跑通，且 adaptive_counter 收到在线因果观测
    factory = SimFactory()
    rosters, _ = build_roster_pool("meta_mirror", num_rosters=2, seed=7, team_size=3)
    net = SpireBattleNet(d_model=32, num_layers=1, nhead=2).eval()
    ev = TorchEvaluator(net, "cpu")
    for kind in ("rule_v2_plan", "turtle_counter", "adaptive_counter"):
        task = {
            "model_path": "live",
            "pair": 0,
            "side": "A",
            "roster_idx": 0,
            "matchup": rosters[0],
            "lineup_hash": "h0",
            "battle_seed": 2026,
            "policy_seed": 999,
            "max_turns": 10,
            "stochastic": False,
            "record": False,
            "opp_spec": (kind, "default"),
            "gamma": 0.99,
            "gae_lambda": 0.95,
            "pbrs_scale": 1.0,
            "lives_weight": 0.4,
            "hp_weight": 0.2,
            "fog_of_war": False,
            "restart": None,
            "collect_restart": False,
        }
        row, _, _ = _run_one_game_core(task, factory, lambda _ref: ev)
        assert row["opp_key"] == f"{kind}:default"
        assert row["turns"] >= 1

    # 4) evaluate_suite 多风格分层验证返回 per_opponent、worst_opponent_score 与等权总分
    class _InlinePool:
        def map(self, _fn, tasks):
            return [_run_one_game_core(t, factory, lambda _ref: ev) for t in tasks]

    eval_seeds = [(0, 100 + i, 200 + i) for i in range(4)]
    opp_specs = [(k, "default") for k in MULTI_STYLE_EVAL_OPPONENTS]
    rows, summary = evaluate_suite(
        _InlinePool(),
        "live",
        rosters,
        ["h0", "h1"],
        eval_seeds,
        opp_specs=opp_specs,
        stochastic=False,
        max_turns=8,
        gamma=0.99,
        gae_lambda=0.95,
        pbrs_scale=1.0,
        lives_weight=0.4,
        hp_weight=0.2,
    )
    assert len(rows) == 8
    assert set(summary["per_opponent"].keys()) == set(MULTI_STYLE_EVAL_OPPONENTS)
    assert summary["score"] == pytest.approx(float(np.mean(list(summary["per_opponent"].values()))))
    assert summary["worst_opponent_score"] == pytest.approx(min(summary["per_opponent"].values()))

    # 5) 慢规则权重切分覆盖 rule_v2_plan / turtle_counter，且 adaptive_counter 在线观测计数 > 0
    from backend.ai.training.ppo.workers import SpireVecWorkerPool, _ScenarioObserver

    dummy_tasks = [
        {"opp_spec": ("rule_v2_plan", "default")},
        {"opp_spec": ("turtle_counter", "default")},
        {"opp_spec": ("adaptive_counter", "default")},
        {"opp_spec": ("rule_fast", "default")},
    ]
    chunks = SpireVecWorkerPool._partition_weighted_chunks(dummy_tasks, 2)
    assert sum(len(c) for c in chunks) == 4

    b = factory.build_battle(
        factory.build_player("A", rosters[0][0], item=rosters[0][2]),
        factory.build_player("B", rosters[0][1], item=rosters[0][3]),
    )
    opp_adap = _make_opponent(("adaptive_counter", "default"), "B", b.player_b, 123, lambda _r: ev)
    learner_a = SpirePolicyAgent("A", b.player_a, ev, stochastic=False, record=False)
    obs_a = _ScenarioObserver(learner_a, b.player_a)
    for _ in range(3):
        if b.is_finished:
            break
        b.execute_turn_headless(obs_a, opp_adap)
        if obs_a.last_turn_scenario:
            opp_adap.on_turn_observed(int(b.turn), obs_a.last_turn_scenario)
    assert opp_adap._total_obs >= 1


def test_switch_history_encoding_and_serializer():
    """验证主动换宠历史跟踪、Spire 编码器新维度及序列化往返兼容。"""
    from backend.ai.models.spire.spire_encoder import (
        BENCH_CONSEQ_DIM,
        GLOBAL_FEAT_DIM,
        encode_spire_state,
    )
    from backend.engine.serializer import player_from_dict, player_to_dict
    from backend.sim.action import Action
    from backend.sim.agent import RuleAgent
    from backend.sim.factory import SimFactory

    factory = SimFactory()
    rosters, _ = build_roster_pool("meta_mirror", num_rosters=1, seed=101, team_size=6)
    battle = factory.build_battle(
        factory.build_player("A", rosters[0][0], item=rosters[0][2]),
        factory.build_player("B", rosters[0][1], item=rosters[0][3]),
    )
    dummy_a = RuleAgent("A", battle.player_a)
    dummy_b = RuleAgent("B", battle.player_b)

    assert battle.player_a.consec_voluntary_switches == 0
    assert battle.player_a.last_switched_out_index == -1

    # Turn 1: A 主动从 0 换到 1，B 聚能
    battle.execute_turn_headless(
        dummy_a,
        dummy_b,
        fixed_action_a=Action(kind="switch", switch_index=1),
        fixed_action_b=Action(kind="gather"),
    )
    assert battle.player_a.active_index == 1
    assert battle.player_a.consec_voluntary_switches == 1
    assert battle.player_a.last_switched_out_index == 0
    assert battle.player_b.consec_voluntary_switches == 0
    assert battle.player_b.last_switched_out_index == -1

    # 编码验证：global_features[31]=1/4, [32]=0, 且板凳中 team_idx==0 的槽位 row[10]==1.0
    st = encode_spire_state(battle, perspective="A")
    assert st["global_features"].shape == (GLOBAL_FEAT_DIM,)
    assert st["bench_conseq"].shape == (5, BENCH_CONSEQ_DIM)
    assert st["global_features"][31] == pytest.approx(0.25)
    assert st["global_features"][32] == pytest.approx(0.0)
    # 活跃为 team_idx=1，板凳顺序为 [0, 2, 3, 4, 5] -> b_slot=0 对应 team_idx=0
    assert st["bench_conseq"][0, 10] == pytest.approx(1.0)
    assert float(st["bench_conseq"][1:, 10].sum()) == pytest.approx(0.0)

    # 序列化往返 + 旧字典缺省字段兼容
    ser = player_to_dict(battle.player_a)
    assert ser["consec_voluntary_switches"] == 1
    assert ser["last_switched_out_index"] == 0
    ser_min = {**ser, "team": []}
    restored = player_from_dict(ser_min, lambda _k: None, lambda _k: None)
    assert restored.consec_voluntary_switches == 1
    assert restored.last_switched_out_index == 0

    legacy_ser = dict(ser_min)
    legacy_ser.pop("consec_voluntary_switches")
    legacy_ser.pop("last_switched_out_index")
    restored_legacy = player_from_dict(legacy_ser, lambda _k: None, lambda _k: None)
    assert restored_legacy.consec_voluntary_switches == 0
    assert restored_legacy.last_switched_out_index == -1

    # 快照回滚（1-ply 规划/MCTS 仿真）必须保存并还原双方切换历史，防止规划模拟写坏真实局面
    snap = battle.save_mutable_state()
    battle.execute_turn_headless(
        dummy_a,
        dummy_b,
        fixed_action_a=Action(kind="gather"),
        fixed_action_b=Action(kind="switch", switch_index=2),
    )
    assert battle.player_a.consec_voluntary_switches == 0
    assert battle.player_b.consec_voluntary_switches == 1
    battle.restore_mutable_state(snap)
    assert battle.player_a.consec_voluntary_switches == 1
    assert battle.player_a.last_switched_out_index == 0
    assert battle.player_b.consec_voluntary_switches == 0
    assert battle.player_b.last_switched_out_index == -1

    # Turn 2: A 聚能（非换宠）应重置连续换宠计数和上回合换下索引
    battle.execute_turn_headless(
        dummy_a,
        dummy_b,
        fixed_action_a=Action(kind="gather"),
        fixed_action_b=Action(kind="gather"),
    )
    assert battle.player_a.consec_voluntary_switches == 0
    assert battle.player_a.last_switched_out_index == -1


def test_legacy_checkpoint_zero_pad_invariance(tmp_path):
    """验证旧版 31/10 维权重加载时天气列不移位、新增列全零且第 0 步输出严格不变。"""
    from backend.ai.models.spire.spire_encoder import (
        BENCH_CONSEQ_DIM,
        GLOBAL_FEAT_DIM,
        encode_spire_state,
    )
    from backend.ai.models.spire.spire_model import SpireBattleNet
    from backend.sim.factory import SimFactory

    torch.manual_seed(42)
    net = SpireBattleNet(d_model=64, num_layers=1, nhead=4, value_bins=11, second_pass_layers=1)
    ckpt_path = tmp_path / "legacy_spire.pt"
    net.save(str(ckpt_path))

    # 手工裁回旧版维度：sprite_proj.0.weight 少 1 列 (bench_conseq 10)，global_proj.0.weight 少 3 列 (global 31 + weather 8)
    raw = torch.load(str(ckpt_path), map_location="cpu", weights_only=False)
    sd = raw["state_dict"]
    emb_wt = int(net.weather_emb.embedding_dim)
    old_sp_w = sd["sprite_proj.0.weight"][:, :-1].clone()
    old_gl_full = sd["global_proj.0.weight"].clone()
    old_g_dim = GLOBAL_FEAT_DIM - 3
    old_gl_w = torch.cat([old_gl_full[:, :old_g_dim], old_gl_full[:, GLOBAL_FEAT_DIM:]], dim=1)
    sd["sprite_proj.0.weight"] = old_sp_w
    sd["global_proj.0.weight"] = old_gl_w
    torch.save(raw, str(ckpt_path))

    loaded = SpireBattleNet.load(str(ckpt_path), device="cpu")
    w_sp = loaded.sprite_proj[0].weight.detach()
    w_gl = loaded.global_proj[0].weight.detach()

    # 1) 旧列与 weather_emb 列严格保位，新增列严格全零
    assert torch.equal(w_sp[:, :-1], old_sp_w)
    assert torch.equal(w_sp[:, -1:], torch.zeros_like(w_sp[:, -1:]))
    assert torch.equal(w_gl[:, :old_g_dim], old_gl_w[:, :old_g_dim])
    assert torch.equal(w_gl[:, old_g_dim:GLOBAL_FEAT_DIM], torch.zeros(w_gl.shape[0], 3))
    assert torch.equal(w_gl[:, GLOBAL_FEAT_DIM:], old_gl_w[:, old_g_dim:])
    assert w_gl.shape[1] == GLOBAL_FEAT_DIM + emb_wt

    # 2) 改动新特征维度对旧权重前向输出严格 bit-for-bit 无影响
    factory = SimFactory()
    rosters, _ = build_roster_pool("meta_mirror", num_rosters=1, seed=201, team_size=6)
    b = factory.build_battle(
        factory.build_player("A", rosters[0][0], item=rosters[0][2]),
        factory.build_player("B", rosters[0][1], item=rosters[0][3]),
    )
    st0 = encode_spire_state(b, perspective="A")
    st1 = {k: v.copy() for k, v in st0.items()}
    st1["global_features"][31] = 1.75
    st1["global_features"][32] = 1.25
    st1["global_features"][33] = 1.0
    st1["bench_conseq"][:, BENCH_CONSEQ_DIM - 1] = 1.0

    def _to_batch(st):
        return {k: torch.from_numpy(v).unsqueeze(0) for k, v in st.items()}

    with torch.no_grad():
        v0, p0, _ = loaded.forward_full(_to_batch(st0))
        v1, p1, _ = loaded.forward_full(_to_batch(st1))
    assert torch.equal(v0, v1)
    assert torch.equal(p0, p1)


def test_switch_ping_pong_penalty_gae_and_agent():
    """验证 A->B->A 往返乒乓标记与 GAE 轻度惩罚仅作用于往返步、不改 win_target。"""
    from backend.ai.training.ppo.agents import (
        SpirePolicyAgent,
        compute_episode_gae,
        recompute_batch_gae_with_values,
    )
    from backend.sim.factory import SimFactory

    # 1) GAE 计算：仅 is_switch_ping_pong=True 的步骤扣罚，单次换宠与非换宠零惩罚
    def _make_recs():
        return [
            {"value": 0.1, "potential": 0.0, "is_switch_ping_pong": False},
            {"value": 0.1, "potential": 0.0, "is_switch_ping_pong": True},
            {"value": 0.1, "potential": 0.0, "is_switch_ping_pong": False},
        ]

    r_base = _make_recs()
    r_pen = _make_recs()
    compute_episode_gae(r_base, 1.0, gamma=0.99, gae_lambda=0.95, pbrs_scale=1.0, switch_ping_pong_penalty=0.0)
    compute_episode_gae(r_pen, 1.0, gamma=0.99, gae_lambda=0.95, pbrs_scale=1.0, switch_ping_pong_penalty=0.02)

    assert r_pen[0]["reward"] == pytest.approx(r_base[0]["reward"])
    assert r_pen[1]["reward"] == pytest.approx(r_base[1]["reward"] - 0.02)
    assert r_pen[2]["reward"] == pytest.approx(r_base[2]["reward"])
    assert all(r_pen[i]["win_target"] == pytest.approx(1.0) for i in range(3))
    assert r_pen[1]["advantage"] < r_base[1]["advantage"]

    # Asymmetric Critic 重算同样遵守乒乓惩罚
    recompute_batch_gae_with_values(
        r_pen,
        np.array([0.1, 0.1, 0.1], dtype=np.float32),
        gamma=0.99,
        gae_lambda=0.95,
        pbrs_scale=1.0,
        switch_ping_pong_penalty=0.02,
    )
    assert r_pen[1]["reward"] == pytest.approx(r_base[1]["reward"] - 0.02)
    assert r_pen[0]["reward"] == pytest.approx(r_base[0]["reward"])

    # 2) SpirePolicyAgent 仅当主动切回 last_switched_out_index 时标 True
    class _FixedSwitchEval:
        def __init__(self, target_action_idx: int):
            self.target = target_action_idx

        def evaluate(self, state, mask):
            probs = np.zeros_like(mask, dtype=np.float64)
            probs[self.target] = 1.0
            return 0.0, probs

    factory = SimFactory()
    rosters, _ = build_roster_pool("meta_mirror", num_rosters=1, seed=301, team_size=6)
    b = factory.build_battle(
        factory.build_player("A", rosters[0][0], item=rosters[0][2]),
        factory.build_player("B", rosters[0][1], item=rosters[0][3]),
    )
    # 设当前活跃为 1，上回合刚换下 0（板凳 slot 0 -> action idx 10）
    b.player_a.active_index = 1
    b.player_a.last_switched_out_index = 0
    ag_pp = SpirePolicyAgent("A", b.player_a, _FixedSwitchEval(10), stochastic=False, record=True)
    act1 = ag_pp.choose_action(b)
    assert act1.kind == "switch" and act1.switch_index == 0
    assert ag_pp.records[-1]["is_switch_ping_pong"] is True

    # 切到其他板凳宠（slot 1 -> team_idx 2 != 0）不应标乒乓
    ag_other = SpirePolicyAgent("A", b.player_a, _FixedSwitchEval(11), stochastic=False, record=True)
    act2 = ag_other.choose_action(b)
    assert act2.kind == "switch" and act2.switch_index == 2
    assert ag_other.records[-1]["is_switch_ping_pong"] is False
    assert ag_other.records[-1]["is_switch_streak"] is False
    assert ag_other.records[-1]["is_voluntary_switch"] is True


def test_turn_cap_truncation_bootstrap_and_win_mask():
    """验证 turn_cap 截断用 Critic bootstrap 消除 ±Φ 悬崖奖励，并跳过 win_prob_head 监督。"""
    from backend.ai.training.ppo.agents import (
        compute_episode_gae,
        recompute_batch_gae_with_values,
    )
    from backend.ai.training.ppo.core import spire_ppo_loss
    from backend.ai.training.ppo.workers import _run_one_game_core
    from backend.sim.factory import SimFactory

    # 1) 劣势截断局（Φ=-0.45, V(s_T)=-0.40）：旧硬终局给 +0.45 悬崖，新 bootstrap 保持真实负回报
    recs_hard = [
        {"value": -0.40, "potential": -0.45},
        {"value": -0.40, "potential": -0.45},
    ]
    recs_trunc = [
        {"value": -0.40, "potential": -0.45},
        {"value": -0.40, "potential": -0.45},
    ]
    compute_episode_gae(recs_hard, 0.0, gamma=0.99, gae_lambda=0.95, pbrs_scale=1.0, truncated=False)
    compute_episode_gae(
        recs_trunc,
        0.0,
        gamma=0.99,
        gae_lambda=0.95,
        pbrs_scale=1.0,
        truncated=True,
        bootstrap_value=-0.40,
        final_potential=-0.45,
    )
    assert recs_hard[-1]["reward"] == pytest.approx(+0.45)  # 旧硬终局悬崖
    expected_r_last = 1.0 * (0.99 * (-0.45) - (-0.45))
    assert recs_trunc[-1]["reward"] == pytest.approx(expected_r_last)
    assert recs_trunc[-1]["return"] == pytest.approx(expected_r_last + 0.99 * (-0.40))
    assert recs_trunc[-1]["return"] < -0.35
    assert all(r["win_valid"] is False and r["truncated"] is True for r in recs_trunc)

    # Asymmetric Critic 重算同样遵守 bootstrap_values
    recompute_batch_gae_with_values(
        recs_trunc,
        np.array([-0.38, -0.38], dtype=np.float32),
        gamma=0.99,
        gae_lambda=0.95,
        pbrs_scale=1.0,
        bootstrap_values={1: -0.42},
    )
    assert recs_trunc[-1]["return"] == pytest.approx(expected_r_last + 0.99 * (-0.42))

    # 2) spire_ppo_loss 在 win_valid 全 False 时 win_loss=0 且 win_logits 梯度严格为 0
    B, A = 4, 22
    logits = torch.zeros(B, A, requires_grad=True)
    values = torch.zeros(B, 1, requires_grad=True)
    win_logits = torch.full((B, 1), 2.5, requires_grad=True)
    mask = torch.ones(B, A)
    actions = torch.zeros(B, dtype=torch.long)
    old_logp = torch.full((B,), -float(np.log(A)))
    adv = torch.zeros(B)
    ret = torch.zeros(B)
    win_t = torch.full((B,), 0.5)
    loss, m = spire_ppo_loss(
        logits, values, win_logits, mask, actions, old_logp, adv, ret, win_t,
        win_valid=torch.zeros(B, dtype=torch.bool),
    )
    assert m["win_loss"] == pytest.approx(0.0)
    assert m["win_acc"] == pytest.approx(0.0)
    loss.backward()
    assert win_logits.grad is None or float(win_logits.grad.abs().max().item()) == 0.0

    # 3) 端到端 _run_one_game_core 在 max_turns=2 强制截断时自动写入 truncated/win_valid=False
    factory = SimFactory()
    rosters, _ = build_roster_pool("meta_mirror", num_rosters=1, seed=401, team_size=6)
    net = SpireBattleNet(d_model=32, num_layers=1, nhead=2).eval()
    ev = TorchEvaluator(net, "cpu")
    task = {
        "model_path": "live",
        "pair": 0,
        "side": "A",
        "roster_idx": 0,
        "matchup": rosters[0],
        "lineup_hash": "h0",
        "battle_seed": 2026,
        "policy_seed": 77,
        "max_turns": 2,
        "stochastic": False,
        "record": True,
        "opp_spec": ("rule_fast", "default"),
        "gamma": 0.99,
        "gae_lambda": 0.95,
        "pbrs_scale": 1.0,
        "switch_ping_pong_penalty": 0.02,
        "switch_streak_penalty": 0.015,
        "switch_penalty_cap": 0.5,
        "lives_weight": 0.4,
        "hp_weight": 0.2,
        "fog_of_war": False,
        "record_full_state": True,
        "restart": None,
        "collect_restart": False,
    }
    row, recs, _ = _run_one_game_core(task, factory, lambda _ref: ev)
    if row["reason"] == "turn_cap":
        assert recs[-1]["truncated"] is True
        assert recs[-1]["win_valid"] is False
        assert "final_potential" in recs[-1]
        assert "final_full_state" in recs[-1]
        assert np.isfinite(recs[-1]["return"])


def test_switch_streak_penalty_cap_and_turn_end_bounce_guard():
    """验证 3 宠连续换宠惩罚、单局惩罚封顶及回合末弹回/阵亡时的切换历史保护。"""
    from backend.ai.training.ppo.agents import SpirePolicyAgent, compute_episode_gae
    from backend.sim.action import Action
    from backend.sim.agent import RuleAgent
    from backend.sim.factory import SimFactory

    # 1) 3 宠轮转 (consec>=2 -> is_switch_streak=True) 触发 0.75*pp_pen，且 pp+streak 取 max 不双扣，并遵守 cap
    recs = [
        {"value": 0.0, "potential": 0.0, "is_switch_ping_pong": False, "is_switch_streak": False},
        {"value": 0.0, "potential": 0.0, "is_switch_ping_pong": True, "is_switch_streak": False},   # 0.02
        {"value": 0.0, "potential": 0.0, "is_switch_ping_pong": False, "is_switch_streak": True},   # 0.015
        {"value": 0.0, "potential": 0.0, "is_switch_ping_pong": True, "is_switch_streak": True},    # max=0.02 -> capped to 0.015
        {"value": 0.0, "potential": 0.0, "is_switch_ping_pong": True, "is_switch_streak": True},    # capped to 0.0
    ]
    compute_episode_gae(
        recs,
        1.0,
        gamma=0.99,
        gae_lambda=0.95,
        pbrs_scale=0.0,
        switch_ping_pong_penalty=0.02,
        switch_streak_penalty=None,
        switch_penalty_cap=0.05,
    )
    assert recs[0]["switch_penalty"] == pytest.approx(0.0)
    assert recs[1]["switch_penalty"] == pytest.approx(0.02)
    assert recs[2]["switch_penalty"] == pytest.approx(0.015)
    assert recs[3]["switch_penalty"] == pytest.approx(0.015)
    assert recs[4]["switch_penalty"] == pytest.approx(0.0)
    assert sum(r["switch_penalty"] for r in recs) == pytest.approx(0.05)

    # 2) SpirePolicyAgent 在 consec_voluntary_switches>=2 时标记 is_switch_streak=True（即使切第三只宠）
    class _FixedSwitchEval:
        def __init__(self, target_action_idx: int):
            self.target = target_action_idx

        def evaluate(self, state, mask):
            probs = np.zeros_like(mask, dtype=np.float64)
            probs[self.target] = 1.0
            return 0.0, probs

    factory = SimFactory()
    rosters, _ = build_roster_pool("meta_mirror", num_rosters=1, seed=402, team_size=6)
    b = factory.build_battle(
        factory.build_player("A", rosters[0][0], item=rosters[0][2]),
        factory.build_player("B", rosters[0][1], item=rosters[0][3]),
    )
    b.player_a.active_index = 1
    b.player_a.last_switched_out_index = 0
    b.player_a.consec_voluntary_switches = 2
    ag = SpirePolicyAgent("A", b.player_a, _FixedSwitchEval(11), stochastic=False, record=True)
    act = ag.choose_action(b)
    assert act.kind == "switch" and act.switch_index == 2  # 第三只宠，不是乒乓
    assert ag.records[-1]["is_switch_ping_pong"] is False
    assert ag.records[-1]["is_switch_streak"] is True

    # 3) 回合末弹回原宠时，last_switched_out_index 禁止等于 active_index
    b2 = factory.build_battle(
        factory.build_player("A", rosters[0][0], item=rosters[0][2]),
        factory.build_player("B", rosters[0][1], item=rosters[0][3]),
    )
    dummy_a = RuleAgent("A", b2.player_a)
    dummy_b = RuleAgent("B", b2.player_b)
    orig_turn_end = b2._phase_turn_end

    def _bounce_turn_end():
        evts = orig_turn_end()
        # 模拟回合末机制把 A 从 1 弹回 0
        b2.player_a.active_index = 0
        return evts

    b2._phase_turn_end = _bounce_turn_end
    b2.execute_turn_headless(
        dummy_a,
        dummy_b,
        fixed_action_a=Action(kind="switch", switch_index=1),
        fixed_action_b=Action(kind="gather"),
    )
    assert b2.player_a.active_index == 0
    assert b2.player_a.last_switched_out_index == -1
    assert b2.player_a.consec_voluntary_switches == 1

    # 4) 若本回合己方发生掉命补位，切换历史必须重置清零
    b3 = factory.build_battle(
        factory.build_player("A", rosters[0][0], item=rosters[0][2]),
        factory.build_player("B", rosters[0][1], item=rosters[0][3]),
    )
    b3.player_a.consec_voluntary_switches = 2
    b3.player_a.last_switched_out_index = 2
    orig_te3 = b3._phase_turn_end

    def _ko_turn_end():
        evts = orig_te3()
        b3.player_a.lives -= 1
        return evts

    b3._phase_turn_end = _ko_turn_end
    b3.execute_turn_headless(
        RuleAgent("A", b3.player_a),
        RuleAgent("B", b3.player_b),
        fixed_action_a=Action(kind="switch", switch_index=1),
        fixed_action_b=Action(kind="gather"),
    )
    assert b3.player_a.consec_voluntary_switches == 0
    assert b3.player_a.last_switched_out_index == -1


def test_unified_pointer_head_second_pass_equivariance_and_candidates(tmp_path):
    """验证 SpireNet 风格统一候选指针头：置换等变、阶段解耦、二次前向零扰动挂载、任意候选表与持久化。"""
    from backend.ai.models.spire.spire_encoder import encode_spire_state
    from backend.ai.models.spire.spire_model import (
        CAND_FEAT_DIM,
        CAND_TYPE_LEAD_SELECT,
        CAND_TYPE_PAD,
        POLICY_HEAD_UNIFIED,
        SpireBattleNet,
    )
    from backend.ai.search.mcts_actions import get_valid_actions
    from backend.ai.training.ppo.core import spire_ppo_loss
    from backend.sim.factory import SimFactory

    factory = SimFactory()
    rosters, _ = build_roster_pool("meta_mirror", num_rosters=1, seed=501, team_size=6)
    b = factory.build_battle(
        factory.build_player("A", rosters[0][0], item=rosters[0][2]),
        factory.build_player("B", rosters[0][1], item=rosters[0][3]),
    )
    st_np = encode_spire_state(b, perspective="A")
    _, mask_np = get_valid_actions(b.player_a, b)
    st = {k: torch.from_numpy(v).unsqueeze(0) for k, v in st_np.items()}
    mask = torch.from_numpy(mask_np).unsqueeze(0)

    # 1) 零扰动挂接二次前向：unified_pointer 下 Step-0 输出严格不变
    torch.manual_seed(77)
    base_net = SpireBattleNet(
        d_model=64,
        num_layers=2,
        nhead=4,
        value_bins=11,
        second_pass_layers=0,
        policy_head=POLICY_HEAD_UNIFIED,
    ).eval()
    assert base_net.is_unified_pointer is True
    upgraded = base_net.attach_second_pass(1).eval()
    assert upgraded.is_unified_pointer is True
    assert upgraded.second_pass_layers == 1
    with torch.no_grad():
        v0, l0, w0 = base_net.forward_full(st)
        v1, l1, w1 = upgraded.forward_full(st)
    assert torch.allclose(v0, v1, atol=1e-6)
    assert torch.allclose(l0, l1, atol=1e-6)
    assert torch.allclose(w0, w1, atol=1e-6)

    # 2) 槽位置换等变：交换 2 个己方技能槽（避开槽 0，因愿力 target=13 固定指向 1 技能）与 2 个己方板凳槽
    net = SpireBattleNet(
        d_model=64,
        num_layers=2,
        nhead=4,
        value_bins=11,
        second_pass_layers=1,
        policy_head=POLICY_HEAD_UNIFIED,
    ).eval()
    # 打开精炼门控与反馈权重以同时验证二次前向 scatter_add 的置换等变性
    with torch.no_grad():
        torch.nn.init.normal_(net.own_act_feedback.net[-1].weight, std=0.05)
        torch.nn.init.normal_(net.opp_act_feedback.net[-1].weight, std=0.05)
        torch.nn.init.normal_(net.global_act_feedback.net[-1].weight, std=0.05)
        net.refine_layers[0].alpha_attn.fill_(0.2)
        net.refine_layers[0].alpha_ffn.fill_(0.2)

    st_perm = {k: v.clone() for k, v in st.items()}
    # 交换己方技能槽 1 和 2
    for key in ("skill_ids", "skill_elements", "skill_features"):
        tmp = st_perm[key][:, 1].clone()
        st_perm[key][:, 1] = st_perm[key][:, 2]
        st_perm[key][:, 2] = tmp
    # 交换己方板凳槽 0 和 1（对应 sprite 索引 1 和 2）
    for key in ("sprite_ids", "trait_ids", "sprite_elements", "sprite_stats", "sprite_states"):
        tmp = st_perm[key][:, 1].clone()
        st_perm[key][:, 1] = st_perm[key][:, 2]
        st_perm[key][:, 2] = tmp
    tmp_bc = st_perm["bench_conseq"][:, 0].clone()
    st_perm["bench_conseq"][:, 0] = st_perm["bench_conseq"][:, 1]
    st_perm["bench_conseq"][:, 1] = tmp_bc

    with torch.no_grad():
        _, orig_l = net.forward(st)
        _, perm_l = net.forward(st_perm)
    assert torch.allclose(orig_l[0, 1], perm_l[0, 2], atol=1e-5)
    assert torch.allclose(orig_l[0, 2], perm_l[0, 1], atol=1e-5)
    assert torch.allclose(orig_l[0, 10], perm_l[0, 11], atol=1e-5)
    assert torch.allclose(orig_l[0, 11], perm_l[0, 10], atol=1e-5)

    # 3) 主动换宠 vs 阵亡补位阶段解耦：global_features[25] 翻转会切换 cand_type 并改变换宠打分
    st_repl = {k: v.clone() for k, v in st.items()}
    st_repl["global_features"][0, 25] = 1.0
    with torch.no_grad():
        _, repl_l = net.forward(st_repl)
    assert not torch.allclose(orig_l[0, 10:15], repl_l[0, 10:15], atol=1e-6)

    # 4) 任意候选表接口 forward_candidates：6 选首发 + 2 Padding 槽（M=8 != 22）
    cand_type = torch.tensor(
        [[CAND_TYPE_LEAD_SELECT] * 6 + [CAND_TYPE_PAD, CAND_TYPE_PAD]], dtype=torch.long
    )
    cand_src = torch.tensor([[1, 2, 3, 4, 5, 6, 0, 0]], dtype=torch.long)
    cand_tgt = torch.zeros((1, 8), dtype=torch.long)
    cand_feat = torch.zeros((1, 8, CAND_FEAT_DIM), dtype=torch.float32)
    cand_mask = torch.tensor([[1.0] * 6 + [0.0, 0.0]], dtype=torch.float32)
    with torch.no_grad():
        cv, cl, cp = net.forward_candidates(st, cand_type, cand_src, cand_tgt, cand_feat, cand_mask)
    assert cv.shape == (1, 1) and cl.shape == (1, 8) and cp.shape == (1, 8)
    assert torch.isfinite(cv).all() and torch.isfinite(cl).all() and torch.isfinite(cp).all()
    assert cp[0, :6].sum().item() == pytest.approx(1.0, abs=1e-5)
    assert cp[0, 6:].abs().max().item() == 0.0

    # 5) 训练反向传播：unified_pointer 与二次前向 scatter 反馈模块均可正常收到非零梯度
    net.train()
    aux = net.forward_train_aux(st)
    assert aux["policy_logits"].shape == (1, NUM_ACTIONS)
    assert aux["opp_logits"].shape == (1, 16)
    valid_a = int(torch.nonzero(mask[0] > 0.5, as_tuple=False)[0].item())
    loss, _ = spire_ppo_loss(
        aux["policy_logits"],
        aux["value"],
        aux["win_logit"],
        mask,
        torch.tensor([valid_a], dtype=torch.long),
        torch.tensor([-1.0]),
        torch.tensor([0.5]),
        torch.tensor([0.6]),
        torch.tensor([1.0]),
        value_logits=aux["value_logits"],
        value_bin_edges=net._value_bin_edges,
        value_sigma=net.value_sigma,
        opp_logits=aux["opp_logits"],
        opp_targets=torch.tensor([15], dtype=torch.long),
        opp_aux_coef=0.2,
    )
    loss.backward()
    assert net.unified_pointer.net[0].weight.grad is not None
    assert float(net.unified_pointer.net[0].weight.grad.abs().sum()) > 0.0
    assert net.own_act_feedback.net[-1].weight.grad is not None
    assert float(net.own_act_feedback.net[-1].weight.grad.abs().sum()) > 0.0
    assert net.refine_layers[0].alpha_attn.grad is not None

    # 6) save / load 持久化往返逐位一致
    ckpt_path = tmp_path / "unified_spire.pt"
    net.eval()
    net.save(str(ckpt_path))
    reloaded = SpireBattleNet.load(str(ckpt_path), device="cpu")
    assert reloaded.policy_head == POLICY_HEAD_UNIFIED
    assert reloaded.is_unified_pointer is True
    with torch.no_grad():
        va, pa = net.forward_with_mask(st, mask)
        vb, pb = reloaded.forward_with_mask(st, mask)
    assert torch.equal(va, vb)
    assert torch.equal(pa, pb)


def test_same_turn_multi_action_item_encoding_and_gae_zero_discount():
    """验证同回合道具子步编码 global_features[33]、is_free_step 标记与同回合 GAE 零折现。"""
    from backend.ai.models.spire.spire_encoder import encode_spire_state
    from backend.ai.training.ppo.agents import (
        SpirePolicyAgent,
        compute_episode_gae,
        recompute_batch_gae_with_values,
    )
    from backend.sim.factory import SimFactory
    from backend.sim.player import Item

    factory = SimFactory()
    rosters, _ = build_roster_pool("meta_mirror", num_rosters=1, seed=502, team_size=6)
    b = factory.build_battle(
        factory.build_player("A", rosters[0][0], item=Item.wish()),
        factory.build_player("B", rosters[0][1], item=Item.wish()),
    )
    b.turn = 3
    st_before = encode_spire_state(b, perspective="A")
    assert st_before["global_features"][33] == pytest.approx(0.0)

    # 模拟本回合使用愿力后，同一回合内第 2 步编码必须置位 global_features[33]=1.0
    b.player_a.item.use(b.turn)
    st_after = encode_spire_state(b, perspective="A")
    assert st_after["global_features"][33] == pytest.approx(1.0)
    # 进入下一回合后归零
    b.turn = 4
    st_next = encode_spire_state(b, perspective="A")
    assert st_next["global_features"][33] == pytest.approx(0.0)

    # 2) Agent 选择 item 时写入 is_free_step=True，选择普通技能/聚能时写入 False
    class _PickIdxEval:
        def __init__(self, idx: int):
            self.idx = idx

        def evaluate(self, state, mask):
            probs = np.zeros_like(mask, dtype=np.float64)
            probs[self.idx] = 1.0
            return 0.0, probs

    b2 = factory.build_battle(
        factory.build_player("A", rosters[0][0], item=Item.wish()),
        factory.build_player("B", rosters[0][1], item=Item.wish()),
    )
    # 强制让 active 具备元素血脉以便愿力合法
    b2.player_a.active.bloodline = "火"
    ag = SpirePolicyAgent("A", b2.player_a, _PickIdxEval(16), stochastic=False, record=True)
    act_item = ag.choose_action(b2)
    assert act_item.kind == "item"
    assert ag.records[-1]["is_free_step"] is True
    ag.evaluator = _PickIdxEval(15)
    act_ga = ag.choose_action(b2)
    assert act_ga.kind == "gather"
    assert ag.records[-1]["is_free_step"] is False

    # 3) compute_episode_gae 与 recompute_batch_gae_with_values 在同回合免费子步间不乘 γ=0.99
    # t=0: turn=2 免费道具 (phi=0.10, v=0.20)
    # t=1: turn=2 紧接出招 (phi=0.10, v=0.35)
    # t=2: turn=3 终局获胜 (phi=0.40, v=0.50, R=+1.0)
    recs = [
        {"value": 0.20, "potential": 0.10, "turn": 2, "is_free_step": True},
        {"value": 0.35, "potential": 0.10, "turn": 2, "is_free_step": False},
        {"value": 0.50, "potential": 0.40, "turn": 3, "is_free_step": False},
    ]
    compute_episode_gae(recs, terminal_reward=1.0, gamma=0.99, gae_lambda=1.0, pbrs_scale=1.0)
    # t=0 与 t=1 同回合且 is_free_step=True → step_gamma=1.0，r_0 = 1.0*0.10 - 0.10 = 0.0，
    # return_0 应严格等于 return_1（零人工折现！）
    assert recs[0]["reward"] == pytest.approx(0.0, abs=1e-7)
    assert recs[0]["return"] == pytest.approx(recs[1]["return"], abs=1e-6)
    # 而 t=1 → t=2 跨回合（turn 2 → 3），仍按 γ=0.99 折现
    expected_ret_1 = 0.99 * (1.0 - 0.40) + (0.99 * 0.40 - 0.10)
    assert recs[1]["return"] == pytest.approx(expected_ret_1, abs=1e-6)

    # 特权 Critic 重算同样保持同回合零折现
    recompute_batch_gae_with_values(
        recs,
        np.array([0.25, 0.30, 0.45], dtype=np.float32),
        gamma=0.99,
        gae_lambda=1.0,
        pbrs_scale=1.0,
    )
    assert recs[0]["reward"] == pytest.approx(0.0, abs=1e-7)
    assert recs[0]["return"] == pytest.approx(recs[1]["return"], abs=1e-6)
    assert recs[1]["return"] == pytest.approx(expected_ret_1, abs=1e-6)


def test_vec_server_deadlock_guards_timeout_crash_and_worker_death():
    """验证 VecEnv IPC 防死锁保护：超时唤醒、服务端崩溃关闭全管道、worker 意外死亡秒级报错。"""
    import multiprocessing as mp
    import queue as py_queue
    import threading
    import time

    from backend.ai.models.spire.spire_encoder import encode_spire_state
    from backend.ai.models.spire.spire_vec_server import SpireSharedBuffer
    from backend.ai.search.mcts_actions import get_valid_actions
    from backend.sim.factory import SimFactory

    factory = SimFactory()
    rosters, _ = build_roster_pool("meta_mirror", num_rosters=1, seed=601, team_size=6)
    b = factory.build_battle(
        factory.build_player("A", rosters[0][0], item=rosters[0][2]),
        factory.build_player("B", rosters[0][1], item=rosters[0][3]),
    )
    st = encode_spire_state(b, perspective="A")
    _, mask = get_valid_actions(b.player_a, b)

    # 1) CooperativeVecBatcher 回复超时：同进程全部并发线程应在 ~0.5s 内收到 TimeoutError，绝不死锁
    shm = SpireSharedBuffer(1, 2, create=True)
    r_conn, s_conn = mp.Pipe(duplex=False)
    try:
        req_q: py_queue.Queue = py_queue.Queue()
        batcher = CooperativeVecBatcher(0, shm, req_q, r_conn, active_count=2, reply_timeout_s=0.5)
        errs: list[BaseException] = []

        def _call(slot: int):
            batcher.acquire_exec()
            try:
                batcher.evaluate(slot, "m", st, mask)
            except BaseException as exc:
                errs.append(exc)
            finally:
                batcher.release_exec()
                batcher.mark_thread_done()

        t0 = time.monotonic()
        ts = [threading.Thread(target=_call, args=(s,)) for s in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(timeout=5.0)
        elapsed = time.monotonic() - t0
        assert all(not t.is_alive() for t in ts)
        assert elapsed < 3.0
        assert len(errs) == 2 and all(isinstance(e, TimeoutError) for e in errs)

        # 2) 服务端关闭管道（模拟异常退出）：worker 立即收到 RuntimeError 而非阻塞
        s_conn.close()
        batcher2 = CooperativeVecBatcher(0, shm, req_q, r_conn, active_count=1, reply_timeout_s=5.0)
        batcher2.acquire_exec()
        try:
            with pytest.raises(RuntimeError, match="pipe closed"):
                batcher2.evaluate(0, "m", st, mask)
        finally:
            batcher2.release_exec()
    finally:
        r_conn.close()
        s_conn.close()
        shm.close(unlink=True)

    # 3) SpireVecWorkerPool：服务端推理异常（未注册 model_id）与 worker 强杀均在数秒内抛错退出
    task_bad = {
        "model_path": "nonexistent_model_id",
        "pair": 0,
        "side": "A",
        "roster_idx": 0,
        "matchup": rosters[0],
        "lineup_hash": "h0",
        "battle_seed": 11,
        "policy_seed": 22,
        "max_turns": 6,
        "stochastic": True,
        "record": False,
        "opp_spec": ("rule_fast", "default"),
        "gamma": 0.99,
        "gae_lambda": 0.95,
        "pbrs_scale": 1.0,
        "lives_weight": 0.4,
        "hp_weight": 0.2,
    }
    t0 = time.monotonic()
    with (
        SpireVecWorkerPool(2, 2, "cpu", reply_timeout_s=3.0, collect_timeout_s=10.0) as pool,
        pytest.raises(RuntimeError),
    ):
        pool.collect([dict(task_bad, pair=i) for i in range(4)])
    assert time.monotonic() - t0 < 15.0

    # 4) 强杀 worker 进程：collect 必须立刻检测 is_alive()==False 抛错，不得死等
    net = SpireBattleNet(d_model=32, num_layers=1, nhead=2, value_bins=11, second_pass_layers=0)
    t0 = time.monotonic()
    with SpireVecWorkerPool(1, 2, "cpu", reply_timeout_s=3.0, collect_timeout_s=10.0) as pool:
        pool.register_model("m", net)
        pool._procs[0].terminate()
        pool._procs[0].join(timeout=3.0)
        with pytest.raises(RuntimeError, match="died unexpectedly"):
            pool.collect([dict(task_bad, model_path="m")])
    assert time.monotonic() - t0 < 10.0

