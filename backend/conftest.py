"""backend/conftest.py — 全局测试配置与共享构造夹具。

确保项目根目录在 sys.path 中，使 from backend.xxx import ... 可用，
并提供高频使用的 SpeciesStats / Sprite / BattleSkill / GlobalEffects 工厂 fixture。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

_PROJ_ROOT = Path(__file__).resolve().parent.parent
if str(_PROJ_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJ_ROOT))


@pytest.fixture
def make_species():
    """构造测试用 SpeciesStats 的工厂 fixture。"""
    from backend.common.models import SpeciesStats

    def _factory(**overrides: Any) -> SpeciesStats:
        defaults: dict[str, Any] = {
            "name": "测试精灵",
            "hp": 200,
            "atk": 120,
            "def_": 100,
            "sp_atk": 110,
            "sp_def": 95,
            "speed": 100,
        }
        defaults.update(overrides)
        return SpeciesStats(**defaults)

    return _factory


@pytest.fixture
def make_sprite(make_species):
    """构造测试用 Sprite 的工厂 fixture。"""
    from backend.sim.sprite import Sprite

    def _factory(
        *,
        species=None,
        name: str = "测试精灵",
        hp: int = 200,
        current_hp: int | None = None,
        max_hp: int | None = None,
        energy: int = 8,
        atk: int = 120,
        def_: int = 100,
        sp_atk: int = 110,
        sp_def: int = 95,
        speed: int = 100,
        **kwargs: Any,
    ) -> Sprite:
        sp = species or make_species(
            name=name,
            hp=hp,
            atk=atk,
            def_=def_,
            sp_atk=sp_atk,
            sp_def=sp_def,
            speed=speed,
        )
        resolved_max_hp = max_hp if max_hp is not None else sp.hp
        resolved_hp = current_hp if current_hp is not None else resolved_max_hp
        initial_stats = kwargs.pop(
            "initial_stats",
            {
                "atk": sp.atk,
                "def": sp.def_,
                "sp_atk": sp.sp_atk,
                "sp_def": sp.sp_def,
                "speed": sp.speed,
            },
        )
        return Sprite(
            species=sp,
            current_hp=resolved_hp,
            max_hp=resolved_max_hp,
            energy=energy,
            initial_stats=initial_stats,
            **kwargs,
        )

    return _factory


@pytest.fixture
def make_battle_skill():
    """构造测试用 BattleSkill 的工厂 fixture。"""
    from backend.sim.battleskill import BattleSkill
    from backend.sim.skill import Skill

    def _factory(**overrides: Any) -> BattleSkill:
        skill_data: dict[str, Any] = {
            "name": "测试技能",
            "element": "火",
            "skill_type": "物攻",
            "power": 100,
            "energy_cost": 3,
        }
        skill_data.update(overrides)
        return BattleSkill(base=Skill.load(skill_data))

    return _factory


@pytest.fixture
def make_globals():
    """构造干净的 GlobalEffects 实例。"""
    from backend.sim.globals import GlobalEffects

    def _factory() -> GlobalEffects:
        return GlobalEffects()

    return _factory
