//! turn::mods ? ??????????????/?????????

use super::*;
use crate::battle_state::{BattleSkill, BattleState, Effect, EffectKind};
use crate::engine::{ExecParams, VmEngine};
use crate::journal::Mutation;
use crate::rng::PyRandom;
use crate::rule_agent::Action;
use crate::statics;
use crate::vm_exec;
use serde_json::Value as J;
use std::collections::BTreeMap;

pub(super) fn per_turn_cleanup(state: &mut BattleState) {
    const PER_TURN_KEYS: &[&str] = &[
        "power", "power_mult", "damage_mult", "damage_reduction",
        "energy_cost", "energy_cost_mult", "priority", "combo_set",
    ];
    const SKILL_PER_TURN_KEYS: &[&str] = &[
        "power", "power_mult", "damage_mult", "damage_reduction",
        "energy_cost", "energy_cost_mult", "priority", "combo_set",
        "combo", "combo_mult",
    ];
    for pi in 0..2 {
        let ai = state.players[pi].active_index;
        for slot in 0..state.players[pi].team.len() {
            let sprite = &mut state.players[pi].team[slot];
            sprite.interrupted = false;
            for key in PER_TURN_KEYS {
                sprite.modifiers.remove(*key);
            }
            for skill in sprite.skills.iter_mut() {
                for key in SKILL_PER_TURN_KEYS {
                    skill.modifiers.remove(*key);
                }
            }
        }
    }
    // 直改重放（trait_loader.reapply_all_direct_mods）
    let mark_mod_a = mark_energy_mod(state, "A");
    let mark_mod_b = mark_energy_mod(state, "B");
    reapply_all_direct_mods(state, mark_mod_a, mark_mod_b);
    // 永久技能修正恢复（battle.py 845-847：双方全部精灵逐一恢复）
    for pi in 0..2 {
        load_permanent_skill_mods(state, pi);
    }
}

pub(super) fn mark_energy_mod(state: &BattleState, team: &str) -> i64 {
    state
        .globals
        .mark_effects
        .get(team)
        .map(|marks| {
            marks
                .iter()
                .filter(|m| m.energy_mod != 0)
                .map(|m| m.energy_mod * m.stacks)
                .sum()
        })
        .unwrap_or(0)
}

/// trait_loader.reapply_all_direct_mods。
pub(super) fn reapply_all_direct_mods(state: &mut BattleState, mark_mod_a: i64, mark_mod_b: i64) {
    if state.direct_mod_sprite_ids.is_empty() {
        return;
    }
    let ids: Vec<(String, usize)> = state.direct_mod_sprite_ids.iter().cloned().collect();
    for (team, idx) in ids {
        if !state.direct_mod_sprite_ids.contains(&(team.clone(), idx)) {
            continue;
        }
        let pi = if team == "A" { 0 } else { 1 };
        let mark_mod = if team == "A" { mark_mod_a } else { mark_mod_b };
        // ttl 递减 + 过期移除（过期时同步移除对应显示效果：
        // py trait_loader.reapply_all_direct_mods → _remove_display_effect）
        let mut expired_keys: Vec<usize> = Vec::new();
        let mut expired_effects: Vec<J> = Vec::new();
        for (i, e) in state.players[pi].team[idx].trait_direct_effects.iter_mut().enumerate() {
            if let Some(obj) = e.as_object_mut() {
                let ttl = obj.get("ttl").and_then(|x| x.as_i64()).unwrap_or(0);
                if ttl > 0 {
                    obj.insert("ttl".into(), J::from(ttl - 1));
                    if ttl - 1 <= 0 {
                        expired_keys.push(i);
                        expired_effects.push(e.clone());
                    }
                }
            }
        }
        for i in expired_keys.into_iter().rev() {
            state.players[pi].team[idx].trait_direct_effects.remove(i);
        }
        for eff in &expired_effects {
            let attr = eff.get("attr").and_then(|x| x.as_str()).unwrap_or("").to_string();
            let source = eff.get("source").and_then(|x| x.as_str()).unwrap_or("").to_string();
            if attr.is_empty() || source.is_empty() {
                continue;
            }
            let sprite = &mut state.players[pi].team[idx];
            sprite.active_effects.retain(|e| {
                !(e.is_stat_buff()
                    && matches!(&e.kind, EffectKind::StatBuff { stat_key: k, steps: 0, .. } if k == &attr)
                    && e.source == source)
            });
        }
        let effects = state.players[pi].team[idx].trait_direct_effects.clone();
        if effects.is_empty() {
            state.direct_mod_sprite_ids.remove(&(team.clone(), idx));
            continue;
        }
        apply_direct_mods(state, &team, idx, &effects, mark_mod);
    }
}

/// trait_loader._apply_direct_mods：power_mod 直改 → 匹配技能 modifiers。
pub(super) fn apply_direct_mods(
    state: &mut BattleState,
    team: &str,
    idx: usize,
    effects: &[J],
    mark_energy_mod: i64,
) {
    let pi = if team == "A" { 0 } else { 1 };
    const SPRITE_LEVEL: &[&str] =
        &["max_energy", "starfall_consume_ratio", "immune_abnormal", "immune_stat_down", "energy_gain_delta"];
    const RATIO_BASE: &[&str] = &[
        "power_mult", "damage_mult", "energy_cost_mult",
        "heal_reverse", "ignore_resistance", "ignore_mods", "survive",
    ];
    // energy_cost 排最前
    let mut sorted_effects: Vec<&J> = effects.iter().collect();
    sorted_effects.sort_by_key(|e| {
        if e.get("attr").and_then(|x| x.as_str()) == Some("energy_cost") { 0 } else { 1 }
    });

    let mut tracked: BTreeMap<String, BTreeMap<String, f64>> = BTreeMap::new();
    let mut set_prev: BTreeMap<String, BTreeMap<String, Option<f64>>> = BTreeMap::new();
    for effect in sorted_effects {
        let op = effect.get("op").and_then(|x| x.as_str()).unwrap_or("");
        if op == "burst_grant" {
            apply_burst_grant_direct(state, pi, idx, effect);
            continue;
        }
        if op != "power_mod" && op != "mult_mod" {
            continue;
        }
        let attr = effect.get("attr").and_then(|x| x.as_str()).unwrap_or("");
        if SPRITE_LEVEL.contains(&attr) {
            continue;
        }
        // delta / value 为 dict（查询）时跳过（Python continue）
        let delta_raw = effect.get("value").filter(|v| !v.is_null()).or_else(|| effect.get("delta"));
        if delta_raw.map(|d| d.is_object()).unwrap_or(false) {
            continue;
        }
        let mut delta = delta_raw.and_then(|x| x.as_f64()).unwrap_or(0.0);
        let energy_mult = state.players[pi].team[idx]
            .modifiers
            .get("energy_cost_delta_mult")
            .copied()
            .unwrap_or(1.0);
        if attr == "energy_cost" {
            delta *= energy_mult;
        }
        let skill_where = effect.get("skill_where").cloned();
        let skill_filter = effect.get("skill_filter").and_then(|x| x.as_str()).map(String::from);
        let elem_filter = effect
            .get("element")
            .and_then(|x| x.as_str())
            .filter(|s| !s.is_empty())
            .map(String::from);
        let n = state.players[pi].team[idx].skills.len();
        for si in 0..n {
            let (bs_name, bs_energy_cost, bs_element, bs_skill_type, cur) = {
                let sprite = &state.players[pi].team[idx];
                let bs = &sprite.skills[si];
                (
                    bs.name(),
                    bs.energy_cost(),
                    bs.element(),
                    bs.skill_type(),
                    bs.modifiers.get(attr).copied(),
                )
            };
            if skill_where.is_some() || skill_filter.is_some() || elem_filter.is_some() {
                let mut info = BTreeMap::new();
                info.insert("name".into(), Val::S(bs_name.clone()));
                info.insert(
                    "energy_cost".into(),
                    Val::I(((bs_energy_cost as f64) - mark_energy_mod as f64).max(0.0) as i64),
                );
                info.insert("element".into(), Val::S(bs_element.clone()));
                info.insert("skill_type".into(), Val::S(bs_skill_type.clone()));
                if !crate::replayer::eval_skill_where(skill_where.as_ref(), &info) {
                    continue;
                }
                if let Some(f) = &skill_filter {
                    let bs_ref = &state.players[pi].team[idx].skills[si];
                    if f != "all" && !crate::replayer::matches_skill_filter(f, bs_ref, Some(&state.players[pi].team[idx]), None) {
                        continue;
                    }
                }
                if let Some(el) = elem_filter.as_deref() {
                    if let Some(expected) = el.strip_prefix('!') {
                        if bs_element == expected {
                            continue;
                        }
                    } else if bs_element != el {
                        continue;
                    }
                }
            }
            let default = if RATIO_BASE.contains(&attr) { 1.0 } else { 0.0 };
            let cur_v = cur.unwrap_or(default);
            let is_set = match effect.get("mode").and_then(|x| x.as_str()) {
                Some(m) => m == "set",
                None => op == "mult_mod",
            };
            let nv = if is_set { delta } else { cur_v + delta };
            let sprite = &mut state.players[pi].team[idx];
            let bs = &mut sprite.skills[si];
            if is_set {
                set_prev
                    .entry(bs_name)
                    .or_default()
                    .entry(attr.to_string())
                    .or_insert(cur);
            } else {
                *tracked
                    .entry(bs_name)
                    .or_default()
                    .entry(attr.to_string())
                    .or_insert(0.0) += delta;
            }
            bs.modifiers.insert(attr.to_string(), nv);
        }
    }
    let sprite = &mut state.players[pi].team[idx];
    if !tracked.is_empty() {
        sprite.direct_mod_tracked = tracked;
    }
    if !set_prev.is_empty() {
        sprite.direct_mod_set_prev = set_prev;
    }
}

pub(super) fn apply_burst_grant_direct(state: &mut BattleState, pi: usize, idx: usize, effect: &J) {
    let skill_where = effect.get("skill_where");
    let skill_filter = effect.get("skill_filter").and_then(|x| x.as_str()).map(String::from);
    let then_effects = effect.get("then").and_then(|x| x.as_array()).cloned().unwrap_or_default();
    if then_effects.is_empty() {
        return;
    }
    let source = effect.get("source").and_then(|x| x.as_str()).unwrap_or("").to_string();
    let sprite = &mut state.players[pi].team[idx];
    for bs in sprite.skills.iter_mut() {
        if let Some(sw) = skill_where {
            let mut info = BTreeMap::new();
            info.insert("name".into(), Val::S(bs.name()));
            info.insert("energy_cost".into(), Val::I(bs.energy_cost()));
            info.insert("element".into(), Val::S(bs.base.element.clone()));
            info.insert("skill_type".into(), Val::S(bs.base.skill_type.clone()));
            if !crate::replayer::eval_skill_where(Some(sw), &info) {
                continue;
            }
        }
        if let Some(f) = &skill_filter {
            if f != "all" && !crate::replayer::matches_skill_filter(f, bs, None, None) {
                continue;
            }
        }
        bs.burst_effects.retain(|e| {
            e.get("source").and_then(|x| x.as_str()).unwrap_or("") != source
        });
        bs.burst_effects.extend(then_effects.iter().cloned());
        bs.modifiers
            .insert("burst".into(), if !bs.burst_effects.is_empty() { 1.0 } else { 0.0 });
    }
}

/// battle.py::_load_permanent_skill_mods_for_sprite。
pub(super) fn load_permanent_skill_mods(state: &mut BattleState, pi: usize) {
    // battle.py：对双方队伍的每一个精灵都恢复（非仅 active）
    for sprite in state.players[pi].team.iter_mut() {
        let keys: Vec<(String, f64)> = sprite
            .modifiers
            .iter()
            .filter(|(k, _)| k.starts_with("skill."))
            .map(|(k, v)| (k[6..].to_string(), *v))
            .collect();
        if keys.is_empty() {
            continue;
        }
        for (key, value) in keys {
            let (skill_name, stat) = match key.rsplit_once('.') {
                Some((sn, st)) if !sn.is_empty() && !st.is_empty() => {
                    (sn.to_string(), st.to_string())
                }
                _ => continue,
            };
            for bs in sprite.skills.iter_mut() {
                if bs.base.name == skill_name {
                    bs.modifiers.insert(stat.clone(), value);
                }
            }
        }
    }
}

