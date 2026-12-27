//! replayer::display ? ???????? StatBuff/State ??????????

use super::*;
use crate::battle_state::{BattleSkill, Effect, EffectKind, Sprite};
use std::collections::BTreeMap;


pub(super) fn mode_apply(cur: f64, delta: f64, mode: &str) -> f64 {
    match mode {
        "add" => cur + delta,
        "set" => delta,
        "multiply" => {
            if cur != 0.0 {
                cur * delta
            } else {
                delta
            }
        }
        _ => delta,
    }
}

/// _modifiers 写入（add 模式 cur 缺省：damage_reduction/life_drain=0.0，
/// ratio=1.0，其他=0.0；multiply cur None → value）。
pub(super) fn apply_mode_with_defaults(mods: &mut BTreeMap<String, f64>, stat: &str, value: f64, mode: &str) {
    let cur = mods.get(stat).copied();
    let nv = match mode {
        "set" => value,
        "add" => {
            let base = cur.unwrap_or_else(|| {
                if stat == "damage_reduction" || stat == "life_drain" {
                    0.0
                } else if is_ratio_stat(stat) {
                    1.0
                } else {
                    0.0
                }
            });
            base + value
        }
        "multiply" => {
            if let Some(c) = cur {
                c * value
            } else {
                value
            }
        }
        _ => value,
    };
    mods.insert(stat.to_string(), nv);
}

pub(super) fn modifier_apply(cur: Option<f64>, value: f64, mode: &str, stat: &str) -> f64 {
    match mode {
        "set" => value,
        "add" => {
            let base = cur.unwrap_or_else(|| {
                if stat == "damage_reduction" || stat == "life_drain" {
                    0.0
                } else if is_ratio_stat(stat) {
                    1.0
                } else {
                    0.0
                }
            });
            base + value
        }
        "multiply" => {
            if let Some(c) = cur {
                c * value
            } else {
                value
            }
        }
        _ => value,
    }
}

pub(super) fn sync_state_effect(sprite: &mut Sprite, state_type: &str) {
    sprite.active_effects.retain(
        |e| !(e.is_state() && matches!(&e.kind, EffectKind::State { state_type: st, .. } if st == state_type)),
    );
    sprite.active_effects.push(Effect {
        name: state_type.to_string(),
        source: "skill".into(),
        scope: "turn".into(),
        ttl: 0,
        cooldown: 0,
        kind: EffectKind::State {
            state_type: state_type.to_string(),
            params: J::Null,
        },
    });
}

pub(super) fn dispel_by_source(sprite: &mut Sprite, source: &str, positive_only: bool) -> usize {
    let before = sprite.active_effects.len();
    sprite.active_effects.retain(|e| {
        !(e.is_stat_buff()
            && e.source == source
            && ((positive_only && e.steps() > 0) || (!positive_only && e.steps() < 0)))
    });
    before.saturating_sub(sprite.active_effects.len())
}

/// _sync_stat_buff_effect：按 (stat_key, scope) 合并或新建 StatBuffEffect。
/// mode="set" 时替换 steps，否则累加（py 默认 "add"）。
pub fn sync_stat_buff_effect(
    sprite: &mut Sprite,
    stat_key: &str,
    steps: i64,
    scope: &str,
    source: &str,
    is_inherent: bool,
    mode: &str,
) {
    if let Some(existing) = sprite.active_effects.iter_mut().find(|e| {
        e.is_stat_buff()
            && matches!(&e.kind, EffectKind::StatBuff { stat_key: k, .. } if k == stat_key)
            && e.scope == scope
    }) {
        if let EffectKind::StatBuff { steps: es, is_inherent: inh, .. } = &mut existing.kind {
            if mode == "set" {
                *es = steps;
            } else {
                *es += steps;
            }
            if is_inherent && !*inh {
                *inh = true;
            }
        }
        return;
    }
    sprite.active_effects.push(Effect {
        name: stat_key.to_string(),
        source: source.to_string(),
        scope: scope.to_string(),
        ttl: 0,
        cooldown: 0,
        kind: EffectKind::StatBuff {
            stat_key: stat_key.to_string(),
            steps,
            display_mult: None,
            display_value: None,
            is_inherent,
        },
    });
}

// ── display-only 效果（replayer.py _sync_mult_display_effect /
//    _apply_to_matching_skills 尾部）──

/// vm/effect.py _STEP_UNITS（步进单位）。
pub(super) fn step_unit(stat: &str) -> i64 {
    match stat {
        "power" | "speed" | "life_drain" => 10,
        _ => 1,
    }
}

/// vm/effect.py _STAT_LABELS（效果显示名）。
pub(super) fn stat_label(stat: &str) -> String {
    match stat {
        "atk" => "物攻", "sp_atk" => "魔攻", "def" => "物防", "sp_def" => "魔防",
        "speed" => "速度", "power" => "威力", "priority" => "先手",
        "energy_cost" => "能耗", "combo" => "连击", "life_drain" => "吸血",
        "power_mod" => "威力", "power_mult" => "威力倍率", "damage_mult" => "伤害倍率",
        "damage_reduction" => "减伤", "energy_cost_mult" => "能耗倍率",
        "heal_reverse" => "回复反转", "ignore_resistance" => "无视抗性",
        "ignore_mods" => "无视修正", "survive" => "不屈", "combo_set" => "连击固定",
        "swift" => "迅捷", "drive" => "传动",
        other => return other.to_string(),
    }
    .to_string()
}

/// _sync_mult_display_effect：按 (stat_key, source, steps==0) 合并或新建
/// 纯显示 StatBuff（mult_value 进 display_mult，display_value 携带绝对值；
/// additive=true 时累加而非替换——累计式 stat_stage 触发用）。
pub(super) fn sync_mult_display_effect(
    sprite: &mut Sprite,
    stat_key: &str,
    mult_value: f64,
    scope: &str,
    source: &str,
    display_value: Option<f64>,
    additive: bool,
) {
    if let Some(existing) = sprite.active_effects.iter_mut().find(|e| {
        e.is_stat_buff()
            && matches!(&e.kind, EffectKind::StatBuff { stat_key: k, steps: 0, .. } if k == stat_key)
            && e.source == source
    }) {
        if let EffectKind::StatBuff { display_mult: dm, display_value: dv, .. } = &mut existing.kind {
            if additive {
                *dm = Some(dm.unwrap_or(0.0) + mult_value);
                if let Some(d) = display_value {
                    *dv = Some(dv.unwrap_or(0.0) + d);
                }
            } else {
                *dm = Some(mult_value);
                if let Some(d) = display_value {
                    *dv = Some(d);
                }
            }
        }
        existing.scope = scope.to_string();
        return;
    }
    sprite.active_effects.push(Effect {
        name: stat_label(stat_key),
        source: source.to_string(),
        scope: scope.to_string(),
        ttl: 0,
        cooldown: 0,
        kind: EffectKind::StatBuff {
            stat_key: stat_key.to_string(),
            steps: 0,
            display_mult: Some(mult_value),
            display_value,
            is_inherent: false,
        },
    });
}

/// _apply_to_matching_skills 尾部的显示效果：energy_cost/power_mod/
/// 比率型/普通值各有分支；已有同 (stat_key, source, steps==0) 效果时
/// 更新 display 字段与 scope（ttl 取 max）。
pub(super) fn sync_matching_display_effect(
    sprite: &mut Sprite,
    stat_key: &str,
    scope: &str,
    source: &str,
    display_value: Option<f64>,
    display_mult: Option<f64>,
    ttl: i64,
) {
    if let Some(existing) = sprite.active_effects.iter_mut().find(|e| {
        e.is_stat_buff()
            && matches!(&e.kind, EffectKind::StatBuff { stat_key: k, steps: 0, .. } if k == stat_key)
            && e.source == source
    }) {
        if let EffectKind::StatBuff { display_mult: dm, display_value: dv, .. } = &mut existing.kind {
            if display_mult.is_some() {
                *dm = display_mult;
            }
            if let Some(d) = display_value {
                *dv = Some(d);
            }
        }
        existing.scope = scope.to_string();
        if ttl > 0 {
            existing.ttl = existing.ttl.max(ttl);
        }
        return;
    }
    sprite.active_effects.push(Effect {
        name: stat_label(stat_key),
        source: source.to_string(),
        scope: scope.to_string(),
        ttl,
        cooldown: 0,
        kind: EffectKind::StatBuff {
            stat_key: stat_key.to_string(),
            steps: 0,
            display_mult,
            display_value,
            is_inherent: false,
        },
    });
}

// BattleSkill 引用保持（后续 execute_skill 桥使用）
#[allow(unused)]
pub(super) fn _keep(_bs: &BattleSkill) {}
