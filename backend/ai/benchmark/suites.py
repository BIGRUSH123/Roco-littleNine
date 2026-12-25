"""backend/ai/benchmark/suites.py — 确定性分层阵容套件生成器（V1）。

把对阵拆成四个互不混算的套件，避免“镜像随机稀释差异”或“训练集过拟合”掩盖真实实力：
  - `meta_asymmetric`: 全量 Meta 队跨体系非对称对位（覆盖全部主流体系与专精专家队）
  - `meta_holdout`:    固定封存留出 Meta 队跨体系非对称对位（默认取最后 8 支队）
  - `meta_mirror`:     留出/主流 Meta 队镜像对位（消除阵容克制方差，测纯决策与资源操作）
  - `ood_random`:      纯随机精灵池 + 抽样非最优配装（测未见组合的 OOD 泛化）

每个配对（MatchupPair）都带：
  - 确定性 `roster_seed` / `battle_seed` / `lineup_hash`
  - 双方队伍名 `team_name_a` / `team_name_b`（供 `team_expert` 激活对应专精专家）
  - 建局时强制 `deepcopy` 队伍与 `Item`（杜绝 `Item.uses` 跨局泄漏）
"""
from __future__ import annotations

import copy
import hashlib
import json
import random
from dataclasses import asdict, dataclass
from typing import Any

from backend.ai.datasets.meta_teams import (
    item_from_team,
    load_meta_teams,
    perturb_team_specs,
    spec_from_team,
    split_meta_teams,
)
from backend.ai.training.az.selfplay import _load_sprite_skills, _random_teams
from backend.sim.player import Item

# 基准套件与固定留出边界（v1 契约，改默认值需升级 benchmark 版本号）
DEFAULT_BENCH_ROSTER_SEED = 20261225
DEFAULT_BENCH_GAME_SEED = 20261226
DEFAULT_HOLDOUT_META_COUNT = 8

ALL_SUITES: tuple[str, ...] = (
    "meta_asymmetric",
    "meta_holdout",
    "meta_mirror",
    "meta_perturbed",
    "ood_random",
)

SUITE_PRESETS: dict[str, dict[str, Any]] = {
    "smoke": {
        "suites": ALL_SUITES,
        "pairs_per_suite": 2,
    },
    "quick": {
        "suites": ALL_SUITES,
        "pairs_per_suite": 8,
    },
    "standard": {
        "suites": ALL_SUITES,
        "pairs_per_suite": 16,
    },
    "full": {
        "suites": ALL_SUITES,
        "pairs_per_suite": 32,
    },
}

# 每个套件使用独立固定偏移，增删其他套件不会改变同一套件的配对内容
_SUITE_SEED_OFFSET: dict[str, int] = {
    "meta_asymmetric": 10007,
    "meta_holdout": 20011,
    "meta_mirror": 30013,
    "ood_random": 40009,
    "meta_perturbed": 50021,
}


@dataclass(frozen=True)
class MatchupPair:
    """一对确定性阵容（将打 A/B 互换两局，消除先后手与阵容不对称偏差）。"""

    pair_id: int
    suite: str
    suite_index: int
    roster_seed: int
    battle_seed: int
    lineup_hash: str
    team_name_a: str
    team_name_b: str
    team_a: list[dict]
    team_b: list[dict]
    item_a: Item
    item_b: Item
    mirror: bool = False


def compute_lineup_hash(
    team_a: list[dict],
    team_b: list[dict],
    item_a: Item,
    item_b: Item,
) -> str:
    payload = json.dumps(
        [team_a, team_b, asdict(item_a), asdict(item_b)],
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _build_meta_side(team_def: dict, rng: random.Random, team_size: int) -> tuple[list[dict], Item, str]:
    specs, _ = spec_from_team(team_def, rng=rng)
    specs = specs[:team_size]
    item = item_from_team(team_def, specs=specs) or Item.wish()
    return specs, item, str(team_def.get("name", ""))


def _asymmetric_index_pairs(n: int, count: int, rng: random.Random) -> list[tuple[int, int]]:
    """生成尽量覆盖不同队伍组合的跨队下标对 (i, j), i != j。"""
    if n < 2:
        raise ValueError(f"Need at least 2 distinct meta teams for asymmetric suite, got {n}")
    # 枚举所有无序不同队伍对，洗牌后按需取用（超过组合数时循环补齐并再次打乱）
    base = [(i, j) for i in range(n) for j in range(i + 1, n)]
    out: list[tuple[int, int]] = []
    while len(out) < count:
        chunk = list(base)
        rng.shuffle(chunk)
        for i, j in chunk:
            if rng.random() < 0.5:
                i, j = j, i
            out.append((i, j))
            if len(out) >= count:
                break
    return out


def build_benchmark_suites(
    factory,
    *,
    suites: tuple[str, ...] | list[str] = ALL_SUITES,
    pairs_per_suite: int = 16,
    roster_seed: int = DEFAULT_BENCH_ROSTER_SEED,
    game_seed: int = DEFAULT_BENCH_GAME_SEED,
    holdout_meta_count: int = DEFAULT_HOLDOUT_META_COUNT,
    team_size: int = 6,
) -> tuple[list[MatchupPair], dict[str, Any]]:
    """构造完整确定性基准套件列表与可审计 manifest 摘要。"""
    if pairs_per_suite <= 0:
        raise ValueError("pairs_per_suite must be positive")
    team_size = max(1, min(6, int(team_size)))

    meta_teams = load_meta_teams()
    if len(meta_teams) < 4:
        raise ValueError(f"Expected at least 4 meta teams for V1 benchmark, got {len(meta_teams)}")

    use_explicit = int(holdout_meta_count) == DEFAULT_HOLDOUT_META_COUNT
    core_teams, holdout_teams, holdout_indices, split_mode = split_meta_teams(
        meta_teams,
        fallback_holdout_count=holdout_meta_count,
        use_explicit_split=use_explicit,
    )
    holdout_idx_set = set(holdout_indices)
    core_indices = [i for i in range(len(meta_teams)) if i not in holdout_idx_set]
    sprite_skills = _load_sprite_skills()

    pairs: list[MatchupPair] = []
    global_pair_id = 0
    suite_meta: dict[str, Any] = {}

    for suite in suites:
        if suite not in _SUITE_SEED_OFFSET:
            raise ValueError(f"Unknown suite '{suite}'. Valid suites: {', '.join(ALL_SUITES)}")
        offset = _SUITE_SEED_OFFSET[suite]
        s_rng = random.Random(int(roster_seed) + offset)
        g_rng = random.Random(int(game_seed) + offset)

        suite_pairs: list[MatchupPair] = []
        if suite == "meta_asymmetric":
            idx_pairs = _asymmetric_index_pairs(len(core_teams), pairs_per_suite, s_rng)
            for s_idx, (ia_idx, ib_idx) in enumerate(idx_pairs):
                p_seed = s_rng.randrange(1, 2**30)
                b_seed = g_rng.randrange(1, 2**30)
                prng = random.Random(p_seed)
                team_a, item_a, name_a = _build_meta_side(core_teams[ia_idx], prng, team_size)
                team_b, item_b, name_b = _build_meta_side(core_teams[ib_idx], prng, team_size)
                suite_pairs.append(
                    MatchupPair(
                        pair_id=global_pair_id,
                        suite=suite,
                        suite_index=s_idx,
                        roster_seed=p_seed,
                        battle_seed=b_seed,
                        lineup_hash=compute_lineup_hash(team_a, team_b, item_a, item_b),
                        team_name_a=name_a,
                        team_name_b=name_b,
                        team_a=team_a,
                        team_b=team_b,
                        item_a=item_a,
                        item_b=item_b,
                        mirror=False,
                    )
                )
                global_pair_id += 1

        elif suite == "meta_holdout":
            idx_pairs = _asymmetric_index_pairs(len(holdout_teams), pairs_per_suite, s_rng)
            for s_idx, (ia_idx, ib_idx) in enumerate(idx_pairs):
                p_seed = s_rng.randrange(1, 2**30)
                b_seed = g_rng.randrange(1, 2**30)
                prng = random.Random(p_seed)
                team_a, item_a, name_a = _build_meta_side(holdout_teams[ia_idx], prng, team_size)
                team_b, item_b, name_b = _build_meta_side(holdout_teams[ib_idx], prng, team_size)
                suite_pairs.append(
                    MatchupPair(
                        pair_id=global_pair_id,
                        suite=suite,
                        suite_index=s_idx,
                        roster_seed=p_seed,
                        battle_seed=b_seed,
                        lineup_hash=compute_lineup_hash(team_a, team_b, item_a, item_b),
                        team_name_a=name_a,
                        team_name_b=name_b,
                        team_a=team_a,
                        team_b=team_b,
                        item_a=item_a,
                        item_b=item_b,
                        mirror=False,
                    )
                )
                global_pair_id += 1

        elif suite == "meta_mirror":
            # 优先轮询留出队再覆盖全量队，保证每套镜像都不重复堆同一支队
            holdout_order = list(holdout_indices)
            core_order = list(core_indices)
            s_rng.shuffle(holdout_order)
            s_rng.shuffle(core_order)
            order = holdout_order + core_order
            for s_idx in range(pairs_per_suite):
                t_def = meta_teams[order[s_idx % len(order)]]
                p_seed = s_rng.randrange(1, 2**30)
                b_seed = g_rng.randrange(1, 2**30)
                prng = random.Random(p_seed)
                team_a, item_a, name_a = _build_meta_side(t_def, prng, team_size)
                team_b = copy.deepcopy(team_a)
                item_b = copy.deepcopy(item_a)
                suite_pairs.append(
                    MatchupPair(
                        pair_id=global_pair_id,
                        suite=suite,
                        suite_index=s_idx,
                        roster_seed=p_seed,
                        battle_seed=b_seed,
                        lineup_hash=compute_lineup_hash(team_a, team_b, item_a, item_b),
                        team_name_a=name_a,
                        team_name_b=name_a,
                        team_a=team_a,
                        team_b=team_b,
                        item_a=item_a,
                        item_b=item_b,
                        mirror=True,
                    )
                )
                global_pair_id += 1

        elif suite == "meta_perturbed":
            # 熟悉精灵 + 陌生合法配招/性格/努力值微扰动（优先覆盖留出队与全量 Meta 队）
            idx_pairs = _asymmetric_index_pairs(len(meta_teams), pairs_per_suite, s_rng)
            for s_idx, (ia_idx, ib_idx) in enumerate(idx_pairs):
                p_seed = s_rng.randrange(1, 2**30)
                b_seed = g_rng.randrange(1, 2**30)
                prng = random.Random(p_seed)
                raw_a, _, name_a = _build_meta_side(meta_teams[ia_idx], prng, team_size)
                raw_b, _, name_b = _build_meta_side(meta_teams[ib_idx], prng, team_size)
                team_a = perturb_team_specs(raw_a, sprite_skills, prng)
                team_b = perturb_team_specs(raw_b, sprite_skills, prng)
                item_a = item_from_team(meta_teams[ia_idx], specs=team_a) or Item.wish()
                item_b = item_from_team(meta_teams[ib_idx], specs=team_b) or Item.wish()
                suite_pairs.append(
                    MatchupPair(
                        pair_id=global_pair_id,
                        suite=suite,
                        suite_index=s_idx,
                        roster_seed=p_seed,
                        battle_seed=b_seed,
                        lineup_hash=compute_lineup_hash(team_a, team_b, item_a, item_b),
                        team_name_a=f"{name_a} [perturbed]" if name_a else "",
                        team_name_b=f"{name_b} [perturbed]" if name_b else "",
                        team_a=team_a,
                        team_b=team_b,
                        item_a=item_a,
                        item_b=item_b,
                        mirror=False,
                    )
                )
                global_pair_id += 1

        elif suite == "ood_random":
            for s_idx in range(pairs_per_suite):
                p_seed = s_rng.randrange(1, 2**30)
                b_seed = g_rng.randrange(1, 2**30)
                team_a, team_b, item_a, item_b = _random_teams(
                    factory,
                    sprite_skills,
                    rng=random.Random(p_seed),
                    meta_frac=0.0,
                    optimal_frac=0.0,
                )
                team_a = team_a[:team_size]
                team_b = team_b[:team_size]
                suite_pairs.append(
                    MatchupPair(
                        pair_id=global_pair_id,
                        suite=suite,
                        suite_index=s_idx,
                        roster_seed=p_seed,
                        battle_seed=b_seed,
                        lineup_hash=compute_lineup_hash(team_a, team_b, item_a, item_b),
                        team_name_a="",
                        team_name_b="",
                        team_a=team_a,
                        team_b=team_b,
                        item_a=item_a,
                        item_b=item_b,
                        mirror=False,
                    )
                )
                global_pair_id += 1

        pairs.extend(suite_pairs)
        suite_meta[suite] = {
            "pairs": len(suite_pairs),
            "games": len(suite_pairs) * 2,
            "mirror": suite == "meta_mirror",
        }

    suite_fingerprint = hashlib.sha256(
        "\n".join(
            f"{p.pair_id}:{p.suite}:{p.lineup_hash}:{p.battle_seed}" for p in pairs
        ).encode("utf-8")
    ).hexdigest()

    manifest = {
        "suites": list(suites),
        "pairs_per_suite": pairs_per_suite,
        "total_pairs": len(pairs),
        "total_games_per_matchup": len(pairs) * 2,
        "roster_seed": int(roster_seed),
        "game_seed": int(game_seed),
        "team_size": team_size,
        "holdout_split_mode": split_mode,
        "holdout_meta_indices": list(holdout_indices),
        "holdout_meta_names": [str(t.get("name", "")) for t in holdout_teams],
        "suite_breakdown": suite_meta,
        "suite_fingerprint_sha256": suite_fingerprint,
    }
    return pairs, manifest


def build_battle_from_pair(factory, pair: MatchupPair):
    """基于 MatchupPair 构造全新 Battle（严格 deepcopy 防 Item.uses 跨局泄漏）。"""
    p1 = factory.build_player(
        "A", copy.deepcopy(pair.team_a), item=copy.deepcopy(pair.item_a)
    )
    p2 = factory.build_player(
        "B", copy.deepcopy(pair.team_b), item=copy.deepcopy(pair.item_b)
    )
    battle = factory.build_battle(p1, p2)
    n_a = len(battle.player_a.team)
    n_b = len(battle.player_b.team)
    if n_a < 6:
        battle.player_a.lives = min(4, n_a)
    if n_b < 6:
        battle.player_b.lives = min(4, n_b)
    return battle


__all__ = [
    "ALL_SUITES",
    "DEFAULT_BENCH_GAME_SEED",
    "DEFAULT_BENCH_ROSTER_SEED",
    "DEFAULT_HOLDOUT_META_COUNT",
    "MatchupPair",
    "SUITE_PRESETS",
    "build_battle_from_pair",
    "build_benchmark_suites",
    "compute_lineup_hash",
]
