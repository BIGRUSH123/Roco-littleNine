"""backend/sim/traits/_hooks.py — 引擎级 hook 回调注册（数据驱动）。

被 backend/sim/traits/__init__.py import 以完成注册。
当前 hook 点：on_fatal_damage（backend/engine/replayer_combat.py:_apply_damage 落地前触发）。
"""

from __future__ import annotations

from .trait_engine import fire_hook_first, register_hook  # noqa: F401


def _ir_on_fatal_damage(sprite, damage, battle, team) -> bool:
    """通用致命伤害拦截器：读取特性 JSON 顶层 `on_fatal_damage` 声明。

    返回 True 表示伤害已被拦截（引擎跳过 take_damage）。
    """
    from backend.engine.trait_loader import get_sprite_trait_data
    data = get_sprite_trait_data(sprite)
    if not data:
        return False
    cfg = data.get("on_fatal_damage")
    if not isinstance(cfg, dict):
        return False

    trait_name = data.get("name") or getattr(getattr(sprite, "species", None), "ability", "") or "trait"
    once_key = f"{trait_name}_used"
    if cfg.get("once", False):
        if sprite.get_counter(once_key) > 0:
            return False
        sprite.inc_counter(once_key)

    keep_hp = int(cfg.get("keep_hp", 1))
    sprite.current_hp = max(1, keep_hp)

    apply_opp = cfg.get("apply_opponent")
    if isinstance(apply_opp, dict) and battle is not None:
        # 敌方 = 持有者（sprite）的对面，而非传入的行动方 team
        if sprite is battle.player_a.active:
            attacker = battle.player_b.active
        elif sprite is battle.player_b.active:
            attacker = battle.player_a.active
        else:
            attacker = battle.get_opponent(team).active
        if attacker is not None:
            from backend.engine.abnormal_config import ABNORMAL_TEMPLATES
            from backend.vm.effect import AbnormalEffect
            ab_name = apply_opp.get("name", "")
            template = ABNORMAL_TEMPLATES.get(ab_name)
            if ab_name:
                eff = AbnormalEffect(
                    name=ab_name,
                    source=trait_name,
                    scope=template.scope if template else "persistent",
                    stacks=int(apply_opp.get("stacks", 1)),
                    tick_damage_pct=float(apply_opp.get(
                        "tick_damage_pct",
                        template.tick_damage_pct if template else 0.02,
                    )),
                    tick_element=apply_opp.get(
                        "tick_element",
                        template.tick_element if template else "",
                    ),
                    decay_on_tick=template.decay_on_tick if template else False,
                )
                attacker.add_effect(eff)
    return True


register_hook("on_fatal_damage", _ir_on_fatal_damage, "ir_on_fatal_damage")
