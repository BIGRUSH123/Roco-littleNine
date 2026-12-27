//! mechanisms — 授予型机制（aura / element_convert / morph / grant_choice）+
//! 巧变/变身（morph.py）+ 全队技能轮转（rotate_team_skills）。
//! 镜像 backend/engine/mechanisms.py 与 backend/engine/morph.py。

use crate::battle_state::{BattleSkill, BattleState, Effect, EffectKind, Sprite};
use crate::damage::calc_damage;
use crate::data::skills::{all_skills, skill_by_name};
use crate::engine::VmEngine;
use crate::journal::Mutation;
use crate::replayer::Replayer;
use crate::rng::PyRandom;
use crate::statics;
use serde_json::{json, Value as J};
use std::collections::BTreeSet;

fn team_pi(team: &str) -> usize {
    if team == "A" { 0 } else { 1 }
}

fn opp_team_str(team: &str) -> &'static str {
    if team == "A" { "B" } else { "A" }
}

// ═══════════════════════════════════════════════════════════════
// 计数源（aura COUNT_SOURCES）
// ═══════════════════════════════════════════════════════════════

fn count_mark_kinds_both(state: &BattleState) -> i64 {
    let mut names: BTreeSet<&str> = BTreeSet::new();
    for team in ["A", "B"] {
        if let Some(marks) = state.globals.mark_effects.get(team) {
            for mk in marks {
                if mk.stacks > 0 && !mk.name.is_empty() {
                    names.insert(mk.name.as_str());
                }
            }
        }
    }
    names.len() as i64
}

fn count_positive_kinds_both(state: &BattleState) -> i64 {
    let mut kinds: BTreeSet<(&str, String)> = BTreeSet::new();
    for pi in 0..2 {
        let ai = state.players[pi].active_index;
        let Some(active) = state.players[pi].team.get(ai) else { continue };
        for e in &active.active_effects {
            if e.source.starts_with("aura:") {
                continue;
            }
            match &e.kind {
                EffectKind::StatBuff { stat_key, steps, .. } if *steps > 0 => {
                    kinds.insert(("stat", stat_key.clone()));
                }
                _ => {}
            }
        }
    }
    kinds.len() as i64
}

fn effective_combo_for(bs: &BattleSkill, sprite: &Sprite) -> i64 {
    let mut c = bs.combo().max(1);
    if bs.combo_keyword() {
        let sprite_combo = sprite.sum_steps("combo");
        if sprite_combo != 0 {
            c = (c + sprite_combo).max(1);
        }
        if let Some(&cm) = sprite.modifiers.get("combo_mult") {
            if cm > 0.0 {
                c = crate::damage::py_round(c as f64 * (1.0 + cm)).max(1);
            }
        }
    }
    c
}

/// 镜像 mechanisms.py::forecast_lethal。
fn forecast_lethal(enemy: &Sprite, me: &Sprite) -> bool {
    let hp = me.current_hp;
    if hp <= 0 {
        return false;
    }
    let my_elems = me.species.elements();
    let reduction = me.modifiers.get("damage_reduction").copied().unwrap_or(0.0);
    for bs in &enemy.skills {
        if bs.sealed || bs.nullified || bs.cooldown > 0 {
            continue;
        }
        if !bs.is_attack() || bs.power() <= 0 {
            continue;
        }
        let st = bs.skill_type();
        let (atk_key, def_key) = match st.as_str() {
            "物攻" => ("atk", "def"),
            "魔攻" => ("sp_atk", "sp_def"),
            "动态攻击" => {
                if enemy.effective_stat("atk") >= enemy.effective_stat("sp_atk") {
                    ("atk", "def")
                } else {
                    ("sp_atk", "sp_def")
                }
            }
            _ => continue,
        };
        let atk = enemy.effective_stat(atk_key);
        let dfn = me.effective_stat(def_key);
        if atk <= 0 || dfn <= 0 {
            continue;
        }
        let elem = bs.element();
        let type_mult = if elem.is_empty() || my_elems.is_empty() {
            1.0
        } else {
            statics::element_mult(&elem, &my_elems)
        };
        let single = calc_damage(
            bs.power(),
            atk,
            dfn,
            0.0,
            0.0,
            1.0,
            type_mult,
            1.0,
            reduction,
            1.0,
            1.0,
            0,
            1.0,
            1,
            0.0,
        );
        let amount = single * effective_combo_for(bs, enemy);
        if amount >= hp {
            return true;
        }
    }
    false
}

fn count_source(state: &BattleState, pi: usize, si: usize, name: &str, params: Option<&J>) -> Option<i64> {
    match name {
        "mark_kinds_both" => Some(count_mark_kinds_both(state)),
        "positive_kinds_both" => Some(count_positive_kinds_both(state)),
        "lethal_forecast" => {
            let me = state.players[pi].team.get(si)?;
            if me.is_fainted() {
                return Some(0);
            }
            let opp_pi = 1 - pi;
            let opp_ai = state.players[opp_pi].active_index;
            let Some(enemy) = state.players[opp_pi].team.get(opp_ai) else {
                return Some(0);
            };
            Some(if forecast_lethal(enemy, me) { 1 } else { 0 })
        }
        "counter_eq" => {
            let me = state.players[pi].team.get(si)?;
            if me.is_fainted() {
                return Some(0);
            }
            let obj = params.and_then(|v| v.as_object())?;
            let key = obj.get("key").and_then(|v| v.as_str()).unwrap_or("");
            if key.is_empty() {
                return Some(0);
            }
            let val = obj.get("value").and_then(|v| v.as_i64()).unwrap_or(0);
            Some(if me.counters.get(key).copied().unwrap_or(0) == val { 1 } else { 0 })
        }
        _ => None,
    }
}

// ═══════════════════════════════════════════════════════════════
// 声明查询（grantors / element_for / morph_category / choices_for）
// ═══════════════════════════════════════════════════════════════

fn grantors<'a>(
    state: &'a BattleState,
    pi: usize,
    si: usize,
    mechanism: &str,
) -> Vec<&'a Effect> {
    let mut out = Vec::new();
    if let Some(sp) = state.players[pi].team.get(si) {
        for e in &sp.active_effects {
            if let EffectKind::Grant { mechanism: m, .. } = &e.kind {
                if m == mechanism {
                    out.push(e);
                }
            }
        }
    }
    for (mi, mate) in state.players[pi].team.iter().enumerate() {
        if mi == si {
            continue;
        }
        for e in &mate.active_effects {
            if let EffectKind::Grant { mechanism: m, affects, .. } = &e.kind {
                if m == mechanism && affects == "team" {
                    out.push(e);
                }
            }
        }
    }
    let opp_pi = 1 - pi;
    let opp_ai = state.players[opp_pi].active_index;
    if let Some(opp) = state.players[opp_pi].team.get(opp_ai) {
        for e in &opp.active_effects {
            if let EffectKind::Grant { mechanism: m, affects, .. } = &e.kind {
                if m == mechanism && affects == "both" {
                    out.push(e);
                }
            }
        }
    }
    out
}

fn matches_grant_payload(bs: &BattleSkill, payload: &J, sprite: &Sprite) -> bool {
    let skill_where = payload.get("skill_where");
    let skill_filter = payload.get("skill_filter").and_then(|v| v.as_str()).unwrap_or("");
    let element = payload.get("element").and_then(|v| v.as_str()).unwrap_or("");
    crate::replayer::match_skill_slot(bs, skill_where, skill_filter, element, sprite, None)
}

pub fn element_for(state: &BattleState, pi: usize, si: usize, bs: &BattleSkill) -> String {
    let Some(sprite) = state.players[pi].team.get(si) else { return String::new() };
    for e in grantors(state, pi, si, "element_convert") {
        let EffectKind::Grant { payload, .. } = &e.kind else { continue };
        if !matches_grant_payload(bs, payload, sprite) {
            continue;
        }
        if let Some(from) = payload.get("from").and_then(|v| v.as_str()) {
            if !from.is_empty() && bs.element() != from {
                continue;
            }
        }
        if let Some(to) = payload.get("to").and_then(|v| v.as_str()) {
            if !to.is_empty() {
                return to.to_string();
            }
        }
    }
    String::new()
}

pub fn morph_category(state: &BattleState, pi: usize, si: usize, bs: &BattleSkill) -> Option<J> {
    let sprite = state.players[pi].team.get(si)?;
    for e in grantors(state, pi, si, "morph") {
        let EffectKind::Grant { payload, .. } = &e.kind else { continue };
        if matches_grant_payload(bs, payload, sprite) {
            let cat = payload.get("category").cloned().unwrap_or_else(|| json!("same_element"));
            return Some(cat);
        }
    }
    None
}

pub fn choices_for(
    state: &BattleState,
    pi: usize,
    si: usize,
    action: &str,
    bs: Option<&BattleSkill>,
) -> Vec<J> {
    let Some(sprite) = state.players[pi].team.get(si) else { return vec![] };
    let mut out = Vec::new();
    for e in grantors(state, pi, si, "grant_choice") {
        let EffectKind::Grant { payload, .. } = &e.kind else { continue };
        let act = payload.get("action").and_then(|v| v.as_str()).unwrap_or("");
        if act != action {
            continue;
        }
        if action.is_empty() {
            if let Some(skill) = bs {
                if !matches_grant_payload(skill, payload, sprite) {
                    continue;
                }
            }
        }
        if let Some(arr) = payload.get("choices").and_then(|v| v.as_array()) {
            out.extend(arr.iter().cloned());
        }
    }
    out
}

// ═══════════════════════════════════════════════════════════════
// aura 重算（幂等；mirrors mechanisms.py::refresh）
// ═══════════════════════════════════════════════════════════════

pub fn refresh(state: &mut BattleState, _engine: &mut VmEngine, rng: &mut PyRandom) {
    for pi in 0..2 {
        let team = if pi == 0 { "A" } else { "B" };
        let opp_pi = 1 - pi;
        let opp_ai = state.players[opp_pi].active_index;
        let opp_both_decls: Vec<(String, String, J)> = state.players[opp_pi]
            .team
            .get(opp_ai)
            .filter(|sp| !sp.is_fainted())
            .map(|sp| {
                sp.active_effects
                    .iter()
                    .filter_map(|e| match &e.kind {
                        EffectKind::Grant { mechanism, payload, affects } if mechanism == "aura" && affects == "both" => {
                            Some((e.source.clone(), e.scope.clone(), payload.clone()))
                        }
                        _ => None,
                    })
                    .collect()
            })
            .unwrap_or_default();
        let active_idx = state.players[pi].active_index;
        let n_sprites = state.players[pi].team.len();
        for si in 0..n_sprites {
            let is_active = si == active_idx && !state.players[pi].team[si].is_fainted();
            let mut declarations: Vec<(String, String, J, usize, usize, &str)> = {
                let sp = &state.players[pi].team[si];
                sp.active_effects
                    .iter()
                    .filter_map(|e| match &e.kind {
                        EffectKind::Grant { mechanism, payload, .. } if mechanism == "aura" => {
                            Some((e.source.clone(), e.scope.clone(), payload.clone(), pi, si, "aura"))
                        }
                        _ => None,
                    })
                    .collect()
            };
            if is_active {
                for (src, sc, pl) in &opp_both_decls {
                    declarations.push((src.clone(), sc.clone(), pl.clone(), opp_pi, opp_ai, "aura_both"));
                }
            }
            let mut live_keys: BTreeSet<String> = BTreeSet::new();
            for (source, scope, payload, owner_pi, owner_si, prefix) in declarations {
                let stat = payload.get("stat").and_then(|v| v.as_str()).unwrap_or("").to_string();
                let count_name = payload.get("count").and_then(|v| v.as_str()).unwrap_or("");
                if stat.is_empty() || count_name.is_empty() {
                    continue;
                }
                let Some(cnt) = count_source(state, owner_pi, owner_si, count_name, payload.get("count_params")) else {
                    continue;
                };
                let per_unit = payload.get("per_unit").and_then(|v| v.as_i64()).unwrap_or(1);
                let key = format!("{}:{}:{}", prefix, source, stat);
                live_keys.insert(key.clone());
                let want = per_unit * cnt;
                let applied = state.players[pi].team[si].counters.get(&key).copied().unwrap_or(0);
                if want == applied {
                    continue;
                }
                let eff_scope = if scope.is_empty() { "battlefield".to_string() } else { scope };
                let eff_source = if source.is_empty() { "aura".to_string() } else { source };
                let mut replayer = Replayer::new(state, team, si, opp_ai, None, rng);
                replayer.replay(&[Mutation::StatChange {
                    target: "sprite_self".into(),
                    stat,
                    steps: want - applied,
                    scope: eff_scope,
                    source: Some(eff_source),
                    element: None,
                    per_element: None,
                    on_next: false,
                    if_type: None,
                    skill_filter: None,
                    skill_where: None,
                }]);
                state.players[pi].team[si].counters.insert(key, want);
            }
            let stale: Vec<(String, i64)> = state.players[pi].team[si]
                .counters
                .iter()
                .filter(|(k, v)| **v != 0 && (k.starts_with("aura:") || k.starts_with("aura_both:")) && !live_keys.contains(k.as_str()))
                .map(|(k, v)| (k.clone(), *v))
                .collect();
            for (k, v) in stale {
                if k.starts_with("aura_both:") && !state.players[pi].team[si].is_fainted() {
                    let mut parts = k.splitn(3, ':');
                    let _ = parts.next();
                    if let (Some(src), Some(st)) = (parts.next(), parts.next()) {
                        let mut replayer = Replayer::new(state, team, si, opp_ai, None, rng);
                        replayer.replay(&[Mutation::StatChange {
                            target: "sprite_self".into(),
                            stat: st.to_string(),
                            steps: -v,
                            scope: "battlefield".into(),
                            source: Some(if src.is_empty() { "aura".into() } else { src.to_string() }),
                            element: None,
                            per_element: None,
                            on_next: false,
                            if_type: None,
                            skill_filter: None,
                            skill_where: None,
                        }]);
                    }
                }
                state.players[pi].team[si].counters.insert(k, 0);
            }
        }
    }
}

// ═══════════════════════════════════════════════════════════════
// morph — 变身（复写）与巧变（qiaobian）
// ═══════════════════════════════════════════════════════════════

fn effective_skill_names(sprite: &Sprite) -> Vec<String> {
    sprite
        .skills
        .iter()
        .map(|bs| {
            if let Some(ref rep) = bs.replaced_by {
                rep.name.clone()
            } else {
                bs.base.name.clone()
            }
        })
        .collect()
}

fn build_pool(
    state: &BattleState,
    pi: usize,
    si: usize,
    bs: &BattleSkill,
    pool_name: &str,
    params: Option<&J>,
) -> Vec<String> {
    let index = all_skills();
    match pool_name {
        "same_element" => {
            let elem = bs.element();
            let current = bs.name();
            if elem.is_empty() {
                return vec![];
            }
            let mut pool: Vec<(i64, String)> = index
                .values()
                .filter(|s| s.element == elem && s.name != current && s.exclusive_to.is_empty())
                .map(|s| (s.id, s.name.clone()))
                .collect();
            pool.sort();
            pool.into_iter().map(|(_, n)| n).collect()
        }
        "filter" => {
            let current = bs.name();
            let exact_name = params.and_then(|p| p.get("name")).and_then(|v| v.as_str()).unwrap_or("");
            let element = params.and_then(|p| p.get("element")).and_then(|v| v.as_str()).unwrap_or("");
            let skill_type = params.and_then(|p| p.get("skill_type")).and_then(|v| v.as_str()).unwrap_or("");
            let contains = params.and_then(|p| p.get("contains")).and_then(|v| v.as_str()).unwrap_or("");
            let mut pool: Vec<(i64, String)> = index
                .values()
                .filter(|s| {
                    if s.name == current || !s.exclusive_to.is_empty() {
                        return false;
                    }
                    if !exact_name.is_empty() && s.name != exact_name {
                        return false;
                    }
                    if !element.is_empty() {
                        if let Some(neg) = element.strip_prefix('!') {
                            if s.element == neg {
                                return false;
                            }
                        } else if s.element != element {
                            return false;
                        }
                    }
                    if !skill_type.is_empty() {
                        match skill_type {
                            "attack" => {
                                if !matches!(s.skill_type.as_str(), "物攻" | "魔攻" | "动态攻击") {
                                    return false;
                                }
                            }
                            "defense" => {
                                if s.skill_type != "防御" {
                                    return false;
                                }
                            }
                            "status" => {
                                if s.skill_type != "状态" {
                                    return false;
                                }
                            }
                            other => {
                                if s.skill_type != other {
                                    return false;
                                }
                            }
                        }
                    }
                    if !contains.is_empty() && !s.description.contains(contains) {
                        return false;
                    }
                    true
                })
                .map(|s| (s.id, s.name.clone()))
                .collect();
            pool.sort();
            pool.into_iter().map(|(_, n)| n).collect()
        }
        "team_own" => {
            let exclude_owned = params
                .and_then(|p| p.get("exclude_owned"))
                .and_then(|v| v.as_bool())
                .unwrap_or(false);
            let own: BTreeSet<String> = if exclude_owned {
                effective_skill_names(&state.players[pi].team[si]).into_iter().collect()
            } else {
                BTreeSet::new()
            };
            let mut names: BTreeSet<String> = BTreeSet::new();
            for (oi, other) in state.players[pi].team.iter().enumerate() {
                if oi == si {
                    continue;
                }
                for nm in effective_skill_names(other) {
                    if !nm.is_empty() && !own.contains(&nm) {
                        names.insert(nm);
                    }
                }
            }
            let mut pool: Vec<(i64, String)> = names
                .into_iter()
                .filter_map(|n| index.get(&n).map(|s| (s.id, n)))
                .collect();
            pool.sort();
            pool.into_iter().map(|(_, n)| n).collect()
        }
        _ => vec![],
    }
}

fn pick_from_pool(
    state: &BattleState,
    pi: usize,
    si: usize,
    bs: &BattleSkill,
    category: &J,
    params: Option<&J>,
    rng: &mut PyRandom,
) -> Option<String> {
    let (pool_name, eff_params) = if let Some(s) = category.as_str() {
        (s, params)
    } else if category.is_object() {
        ("filter", params.or(Some(category)))
    } else {
        return None;
    };
    let pool = build_pool(state, pi, si, bs, pool_name, eff_params);
    if pool.is_empty() {
        return None;
    }
    Some(rng.choice(&pool).clone())
}

/// 回合开始重掷变身槽位（如 复写）。镜像 morph.py::apply_henshin。
pub fn apply_henshin(state: &mut BattleState, team: &str, rng: &mut PyRandom) {
    let pi = team_pi(team);
    let ai = state.players[pi].active_index;
    let n_skills = state.players[pi].team[ai].skills.len();
    for slot in 0..n_skills {
        let spec = match state.players[pi].team[ai].skills[slot].base.morph.clone() {
            Some(v) if v.is_object() => v,
            _ => continue,
        };
        if spec.get("from").and_then(|v| v.as_str()) != Some("team_own") {
            continue;
        }
        if spec.get("mode").and_then(|v| v.as_str()).unwrap_or("random") != "random" {
            continue;
        }
        let bs_clone = state.players[pi].team[ai].skills[slot].clone();
        let cat = json!("team_own");
        let Some(target) = pick_from_pool(state, pi, ai, &bs_clone, &cat, Some(&spec), rng) else {
            continue;
        };
        let Some(new_skill) = skill_by_name(&target) else {
            continue;
        };
        let cur_rep = state.players[pi].team[ai].skills[slot]
            .replaced_by
            .as_ref()
            .map(|s| s.name.as_str());
        if cur_rep == Some(new_skill.name.as_str()) {
            continue;
        }
        state.players[pi].team[ai].skills[slot].replaced_by = Some(new_skill);
    }
}

/// 登记技能自带的「巧变：X」元数据。镜像 morph.py::register_skill_morphs。
pub fn register_skill_morphs(sprite: &mut Sprite) {
    let to_add: Vec<(String, J)> = sprite
        .skills
        .iter()
        .filter_map(|bs| {
            let spec = bs.base.qiaobian.as_ref()?;
            if spec.is_null() {
                return None;
            }
            let payload = json!({
                "category": spec,
                "skill_where": { "name": bs.base.name }
            });
            Some((bs.base.name.clone(), payload))
        })
        .collect();
    for (skill_name, payload) in to_add {
        let exists = sprite.active_effects.iter().any(|e| {
            matches!(
                &e.kind,
                EffectKind::Grant { mechanism, payload: p, .. }
                if mechanism == "morph" && p == &payload
            )
        });
        if exists {
            continue;
        }
        sprite.active_effects.push(Effect {
            name: format!("morph:巧变:{}", skill_name),
            source: "巧变".into(),
            scope: "persistent".into(),
            ttl: 0,
            cooldown: 0,
            kind: EffectKind::Grant {
                mechanism: "morph".into(),
                affects: "self".into(),
                payload,
            },
        });
    }
}

/// 技能结算完成后巧变/还原。镜像 morph.py::apply_after_use。
pub fn apply_after_use(
    state: &mut BattleState,
    team: &str,
    si: usize,
    slot: usize,
    rng: &mut PyRandom,
) {
    let pi = team_pi(team);
    let Some(bs) = state.players[pi].team.get(si).and_then(|sp| sp.skills.get(slot)) else {
        return;
    };
    if bs.morph_temp {
        let bs_mut = &mut state.players[pi].team[si].skills[slot];
        bs_mut.replaced_by = None;
        bs_mut.morph_temp = false;
        return;
    }
    let Some(category) = morph_category(state, pi, si, bs) else {
        return;
    };
    let bs_clone = bs.clone();
    let Some(target_name) = pick_from_pool(state, pi, si, &bs_clone, &category, None, rng) else {
        return;
    };
    let Some(new_skill) = skill_by_name(&target_name) else {
        return;
    };
    let bs_mut = &mut state.players[pi].team[si].skills[slot];
    bs_mut.replaced_by = Some(new_skill);
    bs_mut.morph_temp = true;
    register_skill_morphs(&mut state.players[pi].team[si]);
}

// ═══════════════════════════════════════════════════════════════
// 全队技能轮转（过山车；mirrors battle_mechanics.py::rotate_team_skills）
// ═══════════════════════════════════════════════════════════════

fn skill_slot_locked(bs: &BattleSkill) -> bool {
    bs.transmission == -1 || bs.replaced_by.is_some() || bs.is_temporary
}

pub fn rotate_team_skills(
    state: &mut BattleState,
    team: &str,
    offset: i64,
) -> Vec<(usize, usize)> {
    if offset == 0 {
        return vec![];
    }
    let pi = team_pi(team);
    let mut slots: Vec<(usize, usize)> = Vec::new();
    for (si, sp) in state.players[pi].team.iter().enumerate() {
        for (bi, bs) in sp.skills.iter().enumerate() {
            if !skill_slot_locked(bs) {
                slots.push((si, bi));
            }
        }
    }
    let n = slots.len();
    if n < 2 {
        return vec![];
    }
    let step = (offset.rem_euclid(n as i64)) as usize;
    if step == 0 {
        return vec![];
    }
    let values: Vec<BattleSkill> = slots
        .iter()
        .map(|&(si, bi)| state.players[pi].team[si].skills[bi].clone())
        .collect();
    let mut new_values: Vec<BattleSkill> = Vec::with_capacity(n);
    new_values.extend_from_slice(&values[n - step..]);
    new_values.extend_from_slice(&values[..n - step]);
    let mut moved: Vec<(usize, usize)> = Vec::new();
    for (&(si, bi), new_bs) in slots.iter().zip(new_values.into_iter()) {
        if state.players[pi].team[si].skills[bi].skill_id != new_bs.skill_id {
            state.players[pi].team[si].skills[bi] = new_bs;
            moved.push((si, bi));
        }
    }
    moved
}

#[allow(dead_code)]
pub fn other_team(team: &str) -> &'static str {
    opp_team_str(team)
}
