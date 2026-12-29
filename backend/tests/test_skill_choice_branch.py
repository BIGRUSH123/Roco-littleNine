"""技能与聚能「二选一」分支动作空间（33 维）端到端测试。

覆盖：
  1. Python 引擎 `Battle.action_legality` 与 `Battle.skill_choices` 分支校验；
  2. `mcts_actions.get_valid_actions` / `action_index_to_action` 33 维掩码与解码；
  3. `SpireBattleNet`（unified_pointer & legacy）33 维输出及旧 22 动作检查点无缝加载；
  4. `advisor.describe_action` 与 `spire_advisor._build_action_recommendation` 分支标注。
"""

from __future__ import annotations

import glob
import json
import os

import pytest
import torch

from backend.ai.models.spire.spire_encoder import encode_spire_state
from backend.ai.models.spire.spire_model import (
    POLICY_HEAD_LEGACY,
    POLICY_HEAD_UNIFIED,
    SpireBattleNet,
)
from backend.ai.search.mcts_actions import (
    NUM_ACTIONS,
    action_index_to_action,
    get_valid_actions,
)
from backend.ai.service.advisor import describe_action
from backend.ai.service.spire_advisor import _build_action_recommendation
from backend.common.constants import (
    GATHER_BRANCH1_ACTION_IDX,
    SKILL_BRANCH1_ACTION_BASE,
)
from backend.sim.action import Action
from backend.sim.battle import Battle
from backend.sim.factory import SimFactory
from backend.sim.player import Player


def _first_plain_skill() -> str:
    for path in sorted(glob.glob("data/skills/*.json")):
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict) and raw.get("name") and not raw.get("choices"):
            return str(raw["name"])
    raise RuntimeError("No non-choice skill found in data/skills/")


def _make_choice_battle() -> tuple[Battle, Player, Player]:
    fac = SimFactory()
    plain = _first_plain_skill()
    sp_a = fac.build_sprite("迪莫", skills=["振翅", plain])
    sp_b = fac.build_sprite("火花", skills=[plain])
    pa = Player("A", [sp_a])
    pb = Player("B", [sp_b])
    battle = Battle(pa, pb)
    sp_a.energy = 10
    sp_b.energy = 10
    return battle, pa, pb


def test_action_legality_and_mask_for_choice_skills() -> None:
    battle, pa, _ = _make_choice_battle()

    assert NUM_ACTIONS == 33
    assert battle.action_legality("A", Action(kind="skill", skill_index=0, branch=0)).ok
    assert battle.action_legality("A", Action(kind="skill", skill_index=0, branch=1)).ok

    chk_b2 = battle.action_legality("A", Action(kind="skill", skill_index=0, branch=2))
    assert not chk_b2.ok and chk_b2.code == "no_such_branch"

    chk_plain_b1 = battle.action_legality("A", Action(kind="skill", skill_index=1, branch=1))
    assert not chk_plain_b1.ok and chk_plain_b1.code == "no_such_branch"

    chk_gather_b1 = battle.action_legality("A", Action(kind="gather", branch=1))
    assert not chk_gather_b1.ok and chk_gather_b1.code == "no_such_branch"

    valid, mask = get_valid_actions(pa, battle)
    assert mask.shape == (33,)
    assert mask[0] == 1.0
    assert mask[SKILL_BRANCH1_ACTION_BASE + 0] == 1.0
    assert mask[SKILL_BRANCH1_ACTION_BASE + 1] == 0.0
    assert mask[GATHER_BRANCH1_ACTION_IDX] == 0.0
    assert (SKILL_BRANCH1_ACTION_BASE + 0) in valid

    act_b1 = action_index_to_action(pa, SKILL_BRANCH1_ACTION_BASE + 0)
    assert act_b1 == Action(kind="skill", skill_index=0, branch=1)

    act_g1 = action_index_to_action(pa, GATHER_BRANCH1_ACTION_IDX)
    assert act_g1 == Action(kind="gather", branch=1)


def test_advisor_describes_choice_branches() -> None:
    battle, pa, _ = _make_choice_battle()
    label0 = describe_action(pa, 0)
    label1 = describe_action(pa, SKILL_BRANCH1_ACTION_BASE + 0)
    assert "振翅" in label0 and "连击+1" in label0
    assert "振翅" in label1 and "威力+20" in label1

    rec0 = _build_action_recommendation(pa, 0, 0.4)
    rec1 = _build_action_recommendation(pa, SKILL_BRANCH1_ACTION_BASE + 0, 0.6)
    assert rec0.branch == 0 and rec0.branch_name == "连击+1"
    assert rec1.branch == 1 and rec1.branch_name == "威力+20"
    assert rec1.skill_slot == 0 and rec1.skill_name == "振翅"


@pytest.mark.parametrize("policy_head", [POLICY_HEAD_UNIFIED, POLICY_HEAD_LEGACY])
def test_spire_model_33_actions_and_legacy_22_compat(policy_head: str) -> None:
    battle, _, _ = _make_choice_battle()
    obs_np = encode_spire_state(battle)
    obs_t = {k: torch.as_tensor(v).unsqueeze(0) for k, v in obs_np.items()}

    model = SpireBattleNet(
        d_model=64,
        num_layers=1,
        nhead=4,
        policy_head=policy_head,
        second_pass_layers=1,
    )
    model.eval()
    with torch.no_grad():
        val, logits = model(obs_t)
    assert val.shape == (1, 1)
    assert logits.shape == (1, 33)

    # 模拟旧版 22 动作检查点：裁剪 type_emb 或移除 branch1 指针后应可无缝加载
    legacy_sd = {k: v.clone() for k, v in model.state_dict().items()}
    if policy_head == POLICY_HEAD_UNIFIED:
        legacy_sd["unified_pointer.type_emb.weight"] = legacy_sd["unified_pointer.type_emb.weight"][:8].clone()
    else:
        for k in list(legacy_sd.keys()):
            if k.startswith("skill_branch1_pointer.") or k.startswith("gather_branch1_head."):
                del legacy_sd[k]

    expanded = SpireBattleNet._expand_legacy_input_proj(legacy_sd, model)
    model.load_state_dict(expanded)
    with torch.no_grad():
        _, logits_after = model(obs_t)
    assert logits_after.shape == (1, 33)
