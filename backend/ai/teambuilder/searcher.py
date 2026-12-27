"""backend/ai/teambuilder/searcher.py — 基于胜率代理模型与剪枝表的局外构筑搜索器 + Rust 真机回测。

核心流程：
  1. 预编码目标环境对手池 M（如 53 支 train 环境队或特定克制目标），在 GPU 上批量前向计算 V_phi(C, T_m)；
  2. 适应度目标采用稳健混合指标：`(1 - λ) * mean(WR) + λ * CVaR_alpha(WR)`，
     避免搜出“极端偏科赌运气”的脆弱阵容，鼓励全环境均衡高胜率；
  3. 在 `build_pruning_table.json` 合法剪枝空间内执行「多样性精英演化 + 交叉变异 + 局部单步精修」；
  4. 内置 `verify_candidates_rust`：调用多环境批推理 `RustBattleEnv` 对 Top-K 候选阵容做真机回测，
     并支持将回测对局写回 `.jsonl` 用于主动学习（Active Learning）迭代微调代理模型。
"""
from __future__ import annotations

import copy
import json
import random
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import torch

from backend.ai.datasets.meta_teams import resolve_entry_name
from backend.ai.datasets.pruning_table import load_pruning_table, pruned_skills_with_bloodline
from backend.ai.teambuilder.encoding import (
    TeamBuildVocab,
    _sample_single_sprite_from_table,
    encode_team,
    perturb_cultivation_only,
    perturb_team_from_pruning_table,
    sample_team_from_pruning_table,
)
from backend.ai.teambuilder.sampler import (
    _make_matchup_game_tasks,
    _run_games_batched,
    _strip_team_for_jsonl,
    _summarize_matchup,
    load_frozen_spire_evaluator,
)
from backend.ai.teambuilder.surrogate import TeamMatchupSurrogate, collate_encoded_teams
from backend.sim.factory import SimFactory


@dataclass
class SearchConfig:
    mode: str = "hybrid"  # "hybrid" | "scratch" | "polish"
    generations: int = 25
    pop_size: int = 48
    elite_k: int = 12
    top_k: int = 5
    cvar_alpha: float = 0.25
    cvar_weight: float = 0.25
    opponent_weight_mode: str = "uniform"  # "uniform" | "dirichlet"（随机生态位加权防坍缩）
    dirichlet_alpha: float = 1.0
    immigrant_ratio: float = 0.15  # 每代演化注入全新随机合法队的比例（Random Immigrants）
    min_species_jaccard_dist: float = 0.34  # Top-K 多样性阈值（至少 ~2 宠不同）
    polish_steps: int = 12
    polish_neighbors: int = 8
    cultivation_polish_steps: int = 8  # Phase B 锁宠精细培养精修轮数（技能/血脉/性格/个体）
    lock_species: bool = False  # True 时全程锁死 6 宠物种，仅优化培养配置
    tier1_only: bool = True
    batch_size: int = 256
    seed: int = 42


@dataclass
class CandidateEvaluation:
    team: dict[str, Any]
    fitness: float
    mean_wr: float
    cvar_wr: float
    min_wr: float
    win_share: float
    per_opponent_wr: list[float] = field(default_factory=list)
    worst_matchups: list[tuple[str, float]] = field(default_factory=list)
    best_matchups: list[tuple[str, float]] = field(default_factory=list)


def _species_set(team: dict[str, Any]) -> set[str]:
    return {resolve_entry_name(str(s["name"]))[0] for s in team["sprites"]}


def _species_jaccard_dist(team_a: dict[str, Any], team_b: dict[str, Any]) -> float:
    sa, sb = _species_set(team_a), _species_set(team_b)
    union = len(sa | sb)
    if union == 0:
        return 0.0
    return 1.0 - (len(sa & sb) / union)


def _sanitize_team_constraints(
    team: dict[str, Any],
    table: dict[str, Any],
    rng: random.Random,
    *,
    tier1_only: bool = True,
) -> dict[str, Any]:
    """强约束修复：确保 6 宠图鉴编号唯一、全队最多 1 首领血脉、技能与血脉兼容、道具一致。"""
    out = {
        "name": str(team.get("name", "searched_team")),
        "item": str(team.get("item", "愿力")),
        "sprites": [],
    }
    used_nums: set[str] = set()
    tier_pool = [
        nm
        for nm, e in table["sprites"].items()
        if (not tier1_only) or int(e.get("tier", 2)) == 1
    ]
    chief_seen = False

    for raw_sp in team["sprites"]:
        sp = copy.deepcopy(raw_sp)
        nm = resolve_entry_name(str(sp["name"]))[0]
        sp["name"] = nm
        t_entry = table["sprites"].get(nm)
        num = str(t_entry.get("number", "")) if t_entry else nm

        # 若图鉴编号重复或不在剪枝表，替换为未占用的合法精灵
        if t_entry is None or (num and num in used_nums):
            cands = [
                c
                for c in tier_pool
                if str(table["sprites"][c].get("number", "")) not in used_nums
            ]
            if not cands:
                continue
            new_nm = rng.choice(cands)
            sp = _sample_single_sprite_from_table(
                new_nm, table, rng, allow_chief=(not chief_seen)
            )
            nm = new_nm
            t_entry = table["sprites"][nm]
            num = str(t_entry.get("number", ""))

        if num:
            used_nums.add(num)

        # 全队最多 1 个首领血脉
        bl = str(sp.get("bloodline", "") or "")
        if bl == "首领":
            if chief_seen:
                non_chief = [b for b in t_entry["bloodlines"] if b != "首领"]
                bl = rng.choice(non_chief) if non_chief else t_entry["bloodlines"][0]
                sp["bloodline"] = bl
            else:
                chief_seen = True
        elif bl not in t_entry["bloodlines"]:
            avail = [b for b in t_entry["bloodlines"] if b != "首领" or not chief_seen]
            bl = rng.choice(avail) if avail else t_entry["bloodlines"][0]
            sp["bloodline"] = bl
            if bl == "首领":
                chief_seen = True

        # 确保技能在当前血脉允许集合内且无重复
        allowed = pruned_skills_with_bloodline(table, nm, bl)
        allowed_set = set(allowed)
        clean_skills: list[str] = []
        for sk in sp.get("skills", []):
            if sk in allowed_set and sk not in clean_skills:
                clean_skills.append(sk)
        while len(clean_skills) < min(4, len(allowed)):
            rem = [x for x in allowed if x not in clean_skills]
            if not rem:
                break
            clean_skills.append(rng.choice(rem))
        sp["skills"] = clean_skills[:4]
        out["sprites"].append(sp)
        if len(out["sprites"]) == 6:
            break

    # 补足到 6 宠
    while len(out["sprites"]) < 6:
        cands = [
            c
            for c in tier_pool
            if str(table["sprites"][c].get("number", "")) not in used_nums
        ]
        if not cands:
            break
        new_nm = rng.choice(cands)
        sp = _sample_single_sprite_from_table(
            new_nm, table, rng, allow_chief=(not chief_seen)
        )
        if sp["bloodline"] == "首领":
            chief_seen = True
        num = str(table["sprites"][new_nm].get("number", ""))
        if num:
            used_nums.add(num)
        out["sprites"].append(sp)

    has_chief = any(s.get("bloodline") == "首领" for s in out["sprites"])
    out["item"] = "进化之力" if has_chief else "愿力"
    return out


def crossover_teams(
    parent_a: dict[str, Any],
    parent_b: dict[str, Any],
    table: dict[str, Any],
    rng: random.Random,
    *,
    tier1_only: bool = True,
) -> dict[str, Any]:
    """双亲交叉：从父代 A/B 各抽取若干精灵拼合，并做强合法性修复。"""
    k_a = rng.choice([2, 3, 4])
    sp_a = rng.sample(parent_a["sprites"], min(k_a, len(parent_a["sprites"])))
    sp_b = rng.sample(parent_b["sprites"], min(6 - len(sp_a), len(parent_b["sprites"])))
    child = {
        "name": "xover_team",
        "item": "愿力",
        "sprites": [copy.deepcopy(s) for s in (sp_a + sp_b)],
    }
    return _sanitize_team_constraints(child, table, rng, tier1_only=tier1_only)


class SurrogateMetaEvaluator:
    """面向目标环境池的批量 GPU 胜率评估器。"""

    def __init__(
        self,
        model: TeamMatchupSurrogate,
        vocab: TeamBuildVocab,
        factory: SimFactory,
        opponent_pool: list[dict[str, Any]],
        *,
        device: str = "cuda",
        cvar_alpha: float = 0.25,
        cvar_weight: float = 0.25,
        opponent_weights: np.ndarray | None = None,
        batch_size: int = 256,
    ):
        self.model = model
        self.model.eval()
        self.vocab = vocab
        self.factory = factory
        self.opponent_pool = opponent_pool
        self.opponent_names = [str(t.get("name", f"opp_{i}")) for i, t in enumerate(opponent_pool)]
        self.device = device
        self.cvar_alpha = float(cvar_alpha)
        self.cvar_weight = float(cvar_weight)
        self.batch_size = max(16, int(batch_size))
        self._enc_opps = [encode_team(t, vocab, factory) for t in opponent_pool]
        if opponent_weights is not None and len(opponent_weights) == len(opponent_pool):
            w = np.asarray(opponent_weights, dtype=np.float64)
            w = np.clip(w, 1e-8, None)
            self.opponent_weights: np.ndarray | None = w / float(w.sum())
        else:
            self.opponent_weights = None

    def evaluate_candidates(self, candidates: list[dict[str, Any]]) -> list[CandidateEvaluation]:
        if not candidates or not self._enc_opps:
            return []
        enc_cands = [encode_team(c, self.vocab, self.factory) for c in candidates]
        n_c = len(enc_cands)
        n_o = len(self._enc_opps)

        # 展平为 (n_c * n_o) 对并分批在 GPU 上一次性前向
        pair_a = []
        pair_b = []
        for ci in range(n_c):
            for oi in range(n_o):
                pair_a.append(enc_cands[ci])
                pair_b.append(self._enc_opps[oi])

        preds_chunks: list[np.ndarray] = []
        with torch.inference_mode():
            for start in range(0, len(pair_a), self.batch_size):
                ta = collate_encoded_teams(pair_a[start : start + self.batch_size], self.device)
                tb = collate_encoded_teams(pair_b[start : start + self.batch_size], self.device)
                probs = self.model(ta, tb).detach().cpu().numpy()
                preds_chunks.append(probs)

        mat = np.concatenate(preds_chunks, axis=0).reshape(n_c, n_o)
        k_cvar = max(1, int(np.ceil(n_o * self.cvar_alpha)))

        results: list[CandidateEvaluation] = []
        for ci, team in enumerate(candidates):
            wrs = mat[ci]
            mean_wr = float(wrs.mean())
            weighted_wr = float(np.dot(wrs, self.opponent_weights)) if self.opponent_weights is not None else mean_wr
            sorted_idx = np.argsort(wrs)
            cvar_wr = float(wrs[sorted_idx[:k_cvar]].mean())
            min_wr = float(wrs[sorted_idx[0]])
            win_share = float((wrs > 0.5).mean())
            fitness = (1.0 - self.cvar_weight) * weighted_wr + self.cvar_weight * cvar_wr

            worst = [(self.opponent_names[int(j)], round(float(wrs[j]), 4)) for j in sorted_idx[:3]]
            best = [(self.opponent_names[int(j)], round(float(wrs[j]), 4)) for j in sorted_idx[-3:][::-1]]
            results.append(
                CandidateEvaluation(
                    team=team,
                    fitness=round(fitness, 5),
                    mean_wr=round(mean_wr, 4),
                    cvar_wr=round(cvar_wr, 4),
                    min_wr=round(min_wr, 4),
                    win_share=round(win_share, 4),
                    per_opponent_wr=[round(float(x), 4) for x in wrs],
                    worst_matchups=worst,
                    best_matchups=best,
                )
            )
        return results


def _select_diverse_top_k(
    evals: list[CandidateEvaluation],
    k: int,
    min_dist: float,
) -> list[CandidateEvaluation]:
    """按适应度降序挑选 Top-K，并强制物种集合 Jaccard 距离 >= min_dist 保证流派多样性。"""
    ranked = sorted(evals, key=lambda e: e.fitness, reverse=True)
    chosen: list[CandidateEvaluation] = []
    for cand in ranked:
        if all(_species_jaccard_dist(cand.team, prev.team) >= min_dist for prev in chosen):
            chosen.append(cand)
            if len(chosen) >= k:
                return chosen
    # 若严格阈值下不足 k 支，放宽补齐（跳过完全相同阵容）
    for cand in ranked:
        if cand in chosen:
            continue
        if all(_species_jaccard_dist(cand.team, prev.team) > 0.0 for prev in chosen):
            chosen.append(cand)
            if len(chosen) >= k:
                break
    return chosen


def search_teams_with_surrogate(
    model: TeamMatchupSurrogate,
    vocab: TeamBuildVocab,
    factory: SimFactory,
    opponent_pool: list[dict[str, Any]],
    *,
    cfg: SearchConfig | None = None,
    seed_pool: list[dict[str, Any]] | None = None,
    seed_team: dict[str, Any] | None = None,
    table: dict[str, Any] | None = None,
    device: str = "cuda",
    verbose: bool = True,
) -> list[CandidateEvaluation]:
    """在剪枝表约束下用演化搜索 + 局部精修发现高胜率局外构筑。"""
    cfg = cfg or SearchConfig()
    table = table or load_pruning_table()
    rng = random.Random(cfg.seed)
    opp_weights: np.ndarray | None = None
    if cfg.opponent_weight_mode == "dirichlet" and len(opponent_pool) > 1:
        np_rng = np.random.default_rng(cfg.seed + 31337)
        alpha = max(0.05, float(cfg.dirichlet_alpha))
        opp_weights = np_rng.dirichlet(np.full(len(opponent_pool), alpha, dtype=np.float64))

    meta_eval = SurrogateMetaEvaluator(
        model,
        vocab,
        factory,
        opponent_pool,
        device=device,
        cvar_alpha=cfg.cvar_alpha,
        cvar_weight=cfg.cvar_weight,
        opponent_weights=opp_weights,
        batch_size=cfg.batch_size,
    )

    # 1) 初始化种群
    population: list[dict[str, Any]] = []
    if cfg.mode == "polish" and seed_team is not None:
        base = _sanitize_team_constraints(seed_team, table, rng, tier1_only=cfg.tier1_only)
        population.append(base)
        for i in range(cfg.pop_size - 1):
            if cfg.lock_species:
                mut, _ = perturb_cultivation_only(base, table, rng, n_edits=rng.choice([1, 1, 2]))
                population.append(mut)
            else:
                mut = perturb_team_from_pruning_table(base, table, rng, n_edits=rng.choice([1, 1, 2]))
                population.append(_sanitize_team_constraints(mut, table, rng, tier1_only=cfg.tier1_only))
    elif cfg.mode == "hybrid" and seed_pool:
        n_seed = cfg.pop_size // 2
        for i in range(n_seed):
            base = rng.choice(seed_pool)
            mut = perturb_team_from_pruning_table(base, table, rng, n_edits=rng.choice([1, 2, 3]))
            population.append(_sanitize_team_constraints(mut, table, rng, tier1_only=cfg.tier1_only))
        for i in range(cfg.pop_size - n_seed):
            population.append(
                sample_team_from_pruning_table(table, rng, tier1_only=cfg.tier1_only, name=f"init_{i}")
            )
    else:
        for i in range(cfg.pop_size):
            population.append(
                sample_team_from_pruning_table(table, rng, tier1_only=cfg.tier1_only, name=f"scratch_{i}")
            )

    t0 = time.perf_counter()
    evals = meta_eval.evaluate_candidates(population)
    archive: list[CandidateEvaluation] = list(evals)

    if verbose:
        best0 = max(evals, key=lambda e: e.fitness)
        print(
            f"[search:gen 0/{cfg.generations}] best_fit={best0.fitness:.4f} "
            f"mean_wr={best0.mean_wr:.3f} cvar={best0.cvar_wr:.3f} min={best0.min_wr:.3f}",
            flush=True,
        )

    # 2) 演化主循环
    for gen in range(1, cfg.generations + 1):
        if cfg.lock_species:
            elites = sorted(evals, key=lambda e: e.fitness, reverse=True)[: cfg.elite_k]
        else:
            elites = _select_diverse_top_k(evals, cfg.elite_k, min_dist=0.17)
        next_pop: list[dict[str, Any]] = [copy.deepcopy(e.team) for e in elites]

        imm_ratio = max(0.0, min(0.5, float(cfg.immigrant_ratio)))
        n_immigrants = (
            max(1, int(round(cfg.pop_size * imm_ratio)))
            if (imm_ratio > 0.0 and cfg.mode != "polish" and not cfg.lock_species)
            else 0
        )
        n_immigrants = min(n_immigrants, max(0, cfg.pop_size - len(next_pop)))
        while len(next_pop) < cfg.pop_size - n_immigrants:
            if cfg.lock_species:
                parent = rng.choice(elites).team
                n_ed = 1 if rng.random() < 0.70 else 2
                child, _ = perturb_cultivation_only(parent, table, rng, n_edits=n_ed)
            elif len(elites) >= 2 and rng.random() < 0.35 and cfg.mode != "polish":
                pa, pb = rng.sample(elites, 2)
                child = crossover_teams(pa.team, pb.team, table, rng, tier1_only=cfg.tier1_only)
                if rng.random() < 0.5:
                    child = perturb_team_from_pruning_table(child, table, rng, n_edits=1)
                    child = _sanitize_team_constraints(child, table, rng, tier1_only=cfg.tier1_only)
            else:
                parent = rng.choice(elites).team
                n_ed = 1 if (cfg.mode == "polish" or rng.random() < 0.65) else 2
                child = perturb_team_from_pruning_table(parent, table, rng, n_edits=n_ed)
                child = _sanitize_team_constraints(child, table, rng, tier1_only=cfg.tier1_only)
            next_pop.append(child)

        for i in range(n_immigrants):
            next_pop.append(
                sample_team_from_pruning_table(
                    table, rng, tier1_only=cfg.tier1_only, name=f"imm_g{gen}_{i}"
                )
            )

        evals = meta_eval.evaluate_candidates(next_pop)
        archive.extend(evals)

        if verbose and (gen % 5 == 0 or gen == cfg.generations):
            best_g = max(evals, key=lambda e: e.fitness)
            print(
                f"[search:gen {gen:2d}/{cfg.generations}] best_fit={best_g.fitness:.4f} "
                f"mean_wr={best_g.mean_wr:.3f} cvar={best_g.cvar_wr:.3f} "
                f"min={best_g.min_wr:.3f} win_share={best_g.win_share:.2%}",
                flush=True,
            )

    # 3) 对 Top-K 精英执行局部坐标精修 + Phase B 锁宠精细培养精修
    if cfg.lock_species:
        top_elites = sorted(archive, key=lambda e: e.fitness, reverse=True)[: cfg.top_k]
    else:
        top_elites = _select_diverse_top_k(archive, cfg.top_k, min_dist=cfg.min_species_jaccard_dist)

    polished: list[CandidateEvaluation] = []
    for rank_idx, cur in enumerate(top_elites, start=1):
        best_ev = cur
        if not cfg.lock_species:
            for _ in range(cfg.polish_steps):
                neighbors = [
                    _sanitize_team_constraints(
                        perturb_team_from_pruning_table(best_ev.team, table, rng, n_edits=1),
                        table,
                        rng,
                        tier1_only=cfg.tier1_only,
                    )
                    for _ in range(cfg.polish_neighbors)
                ]
                nb_evals = meta_eval.evaluate_candidates(neighbors)
                top_nb = max(nb_evals, key=lambda e: e.fitness)
                if top_nb.fitness > best_ev.fitness + 1e-5:
                    best_ev = top_nb

        # Phase B：锁死 6 宠物种，专项精修技能 / 血脉 / 个体 / 性格
        c_steps = cfg.polish_steps if cfg.lock_species else cfg.cultivation_polish_steps
        for _ in range(max(0, c_steps)):
            neighbors = [
                perturb_cultivation_only(best_ev.team, table, rng, n_edits=1)[0]
                for _ in range(cfg.polish_neighbors)
            ]
            nb_evals = meta_eval.evaluate_candidates(neighbors)
            top_nb = max(nb_evals, key=lambda e: e.fitness)
            if top_nb.fitness > best_ev.fitness + 1e-5:
                best_ev = top_nb

        tag = f"{cfg.mode}_lock" if cfg.lock_species else cfg.mode
        best_ev.team["name"] = f"searched_{tag}_top{rank_idx}"
        polished.append(best_ev)

    polished.sort(key=lambda e: e.fitness, reverse=True)
    if verbose:
        dt = time.perf_counter() - t0
        print(f"搜索完成（耗时 {dt:.2f}s），产出 {len(polished)} 支去重高胜率构筑。", flush=True)
    return polished


def verify_candidates_rust(
    candidates: list[CandidateEvaluation],
    opponent_pool: list[dict[str, Any]],
    *,
    model_path: str | Path,
    factory: SimFactory,
    games_per_opponent: int = 4,
    num_envs: int = 64,
    device: str = "cuda",
    seed: int = 2026,
    max_turns: int = 80,
    save_backtest_jsonl: str | Path | None = None,
    split_tag: str = "backtest",
) -> list[dict[str, Any]]:
    """用真实 RustBattleEnv + 冻结 PPO 对候选阵容批量回测，对比代理预测与真机胜率。"""
    evaluator = load_frozen_spire_evaluator(model_path, device=device)
    t0 = time.perf_counter()

    tasks = []
    pair_meta: dict[int, dict[str, Any]] = {}
    mid = 0
    for ci, cand in enumerate(candidates):
        for oi, opp in enumerate(opponent_pool):
            pair_meta[mid] = {
                "ci": ci,
                "oi": oi,
                "opp_name": str(opp.get("name", f"opp_{oi}")),
                "team_a": _strip_team_for_jsonl(cand.team),
                "team_b": _strip_team_for_jsonl(opp),
                "scores": [],
                "turns": [],
            }
            tasks.extend(
                _make_matchup_game_tasks(
                    mid,
                    cand.team,
                    opp,
                    factory=factory,
                    num_games=games_per_opponent,
                    seed=seed * 1000 + mid,
                )
            )
            mid += 1

    def _on_done(m_id: int, score_a: float, turns: int) -> None:
        pair_meta[m_id]["scores"].append(score_a)
        pair_meta[m_id]["turns"].append(turns)

    _run_games_batched(
        tasks,
        evaluator=evaluator,
        num_envs=num_envs,
        max_turns=max_turns,
        stochastic=True,
        on_game_done=_on_done,
    )

    jsonl_records: list[dict[str, Any]] = []
    per_cand_wrs: dict[int, list[tuple[str, float]]] = {ci: [] for ci in range(len(candidates))}
    for m_id, meta in pair_meta.items():
        res = _summarize_matchup(meta["scores"], meta["turns"])
        per_cand_wrs[meta["ci"]].append((meta["opp_name"], res["win_rate_a"]))
        jsonl_records.append(
            {
                "team_a": meta["team_a"],
                "team_b": meta["team_b"],
                "regime": "search_backtest",
                "split": split_tag,
                "model_path": str(model_path),
                **res,
            }
        )

    if save_backtest_jsonl is not None:
        out_p = Path(save_backtest_jsonl)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        with out_p.open("a", encoding="utf-8") as f:
            for rec in jsonl_records:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    elapsed = time.perf_counter() - t0
    total_games = len(tasks)
    summaries: list[dict[str, Any]] = []
    for ci, cand in enumerate(candidates):
        wrs = [w for _, w in per_cand_wrs[ci]]
        rust_mean = float(np.mean(wrs)) if wrs else 0.0
        rust_min = float(np.min(wrs)) if wrs else 0.0
        rust_win_share = float(np.mean([w > 0.5 for w in wrs])) if wrs else 0.0
        summaries.append(
            {
                "name": cand.team["name"],
                "surrogate_mean_wr": cand.mean_wr,
                "surrogate_cvar_wr": cand.cvar_wr,
                "rust_mean_wr": round(rust_mean, 4),
                "rust_min_wr": round(rust_min, 4),
                "rust_win_share": round(rust_win_share, 4),
                "num_opponents": len(wrs),
                "games_per_opponent": games_per_opponent,
                "elapsed_s": round(elapsed, 2),
                "games_per_sec": round(total_games / max(1e-6, elapsed), 2),
                "per_opponent": per_cand_wrs[ci],
            }
        )
    return summaries


def verify_cultivation_delta_rust(
    base_team: dict[str, Any],
    polished_team: dict[str, Any],
    opponent_pool: list[dict[str, Any]],
    *,
    model_path: str | Path,
    factory: SimFactory,
    games_per_opponent: int = 8,
    num_envs: int = 64,
    device: str = "cuda",
    seed: int = 2026,
    max_turns: int = 80,
) -> dict[str, Any]:
    """用 CRN（共用随机种子）真机回测对比同一套 6 宠「培养精修前 vs 精修后」的真实胜率增益。"""
    evaluator = load_frozen_spire_evaluator(model_path, device=device)
    t0 = time.perf_counter()

    tasks = []
    opp_meta: dict[int, dict[str, Any]] = {}
    for oi, opp in enumerate(opponent_pool):
        pair_seed = seed * 1000 + oi
        opp_meta[oi] = {
            "opp_name": str(opp.get("name", f"opp_{oi}")),
            "base_scores": [],
            "base_turns": [],
            "pol_scores": [],
            "pol_turns": [],
        }
        tasks.extend(
            _make_matchup_game_tasks(
                2 * oi,
                base_team,
                opp,
                factory=factory,
                num_games=games_per_opponent,
                seed=pair_seed,
            )
        )
        tasks.extend(
            _make_matchup_game_tasks(
                2 * oi + 1,
                polished_team,
                opp,
                factory=factory,
                num_games=games_per_opponent,
                seed=pair_seed,
            )
        )

    def _on_done(mid: int, score_a: float, turns: int) -> None:
        oi = mid // 2
        if mid % 2 == 0:
            opp_meta[oi]["base_scores"].append(score_a)
            opp_meta[oi]["base_turns"].append(turns)
        else:
            opp_meta[oi]["pol_scores"].append(score_a)
            opp_meta[oi]["pol_turns"].append(turns)

    _run_games_batched(
        tasks,
        evaluator=evaluator,
        num_envs=num_envs,
        max_turns=max_turns,
        stochastic=True,
        on_game_done=_on_done,
    )

    per_opp = []
    base_wrs, pol_wrs = [], []
    improved = 0
    for oi in range(len(opponent_pool)):
        m = opp_meta[oi]
        rb = _summarize_matchup(m["base_scores"], m["base_turns"])["win_rate_a"]
        rp = _summarize_matchup(m["pol_scores"], m["pol_turns"])["win_rate_a"]
        base_wrs.append(rb)
        pol_wrs.append(rp)
        if rp > rb + 1e-6:
            improved += 1
        per_opp.append((m["opp_name"], rb, rp, round(rp - rb, 4)))

    base_mean = float(np.mean(base_wrs)) if base_wrs else 0.0
    pol_mean = float(np.mean(pol_wrs)) if pol_wrs else 0.0
    elapsed = time.perf_counter() - t0
    return {
        "base_mean_wr": round(base_mean, 4),
        "polished_mean_wr": round(pol_mean, 4),
        "delta_wr": round(pol_mean - base_mean, 4),
        "improved_opponents": improved,
        "num_opponents": len(opponent_pool),
        "games_per_opponent": games_per_opponent,
        "elapsed_s": round(elapsed, 2),
        "games_per_sec": round(len(tasks) / max(1e-6, elapsed), 2),
        "per_opponent": per_opp,
    }
