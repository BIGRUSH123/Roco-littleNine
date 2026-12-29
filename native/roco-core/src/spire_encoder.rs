//! spire_encoder — SpireNet/AlphaDefect 状态编码器与 22 维动作掩码（移植自
//! backend/ai/models/spire/spire_encoder.py + backend/ai/search/mcts_actions.py）。
//!
//! 词表（species / skill / trait）与公开本系先验（stab_priors）由 Python 侧
//! 首次初始化时一次性注入 `init_spire_vocabs`，确保与 Python 100% 确定性一致。

use crate::battle_state::{BattleSkill, BattleState, EffectKind, Sprite};
use crate::damage::py_round;
use crate::encoder::{type_advantage, ELEMENT_ORDER};
use crate::rule_agent::{can_pay_skill, estimate_damage_bs_ex, would_charge, would_redirect_to_self};
use crate::turn::{item_usable, item_variants, skill_energy_cost};
use serde::Deserialize;
use std::collections::{BTreeSet, HashMap};
use std::sync::OnceLock;

pub const SPIRE_NUM_ACTIONS: usize = 33;
pub const ITEM_ACTION_IDX: usize = 16;
pub const ITEM_VARIANT_ACTION_BASE: usize = 17;
pub const ITEM_VARIANT_SLOTS: usize = 5;
pub const SKILL_BRANCH1_ACTION_BASE: usize = 22;
pub const SKILL_BRANCH1_SLOTS: usize = 10;
pub const GATHER_BRANCH1_ACTION_IDX: usize = 32;

pub const SPRITE_STATS_DIM: usize = 7;
pub const SPRITE_BASE_STATES_DIM: usize = 25;
pub const OWN_SKILL_FEAT_DIM: usize = 25;
pub const OPP_SKILL_FEAT_DIM: usize = 14;
pub const BENCH_CONSEQ_DIM: usize = 11;
pub const GLOBAL_FEAT_DIM: usize = 34;

const STAT_CLIP: f32 = 50000.0;
const FOG_SKILL_SLOTS_CAP: usize = 4;

const ABNORMAL_ORDER: [&str; 7] = ["灼烧", "冻结", "中毒", "寄生", "萌化", "晕眩", "眩晕"];
const ABNORMAL_MAX: [f64; 7] = [50.0, 20.0, 10.0, 10.0, 3.0, 1.0, 1.0];
const WEATHER_ORDER: [&str; 5] = ["none", "rain", "sand", "snow", "thunder"];
const DEVOTION_ORDER: [&str; 5] = ["奉献1", "奉献2", "奉献3", "奉献4", "奉献5"];

#[derive(Debug, Clone, Deserialize)]
pub struct StabPrior {
    pub cost: i64,
    pub power: i64,
    pub cat: u8, // 0=phys, 1=mag, 2=dyn
    pub element: String,
}

#[derive(Debug, Clone, Default, Deserialize)]
pub struct SpireVocabs {
    #[serde(default)]
    pub species: HashMap<String, i32>,
    #[serde(default)]
    pub skill: HashMap<String, i32>,
    #[serde(default)]
    pub trait_map: HashMap<String, i32>,
    #[serde(default)]
    pub stab_priors: HashMap<String, Vec<StabPrior>>,
}

static SPIRE_VOCABS: OnceLock<SpireVocabs> = OnceLock::new();

pub fn init_spire_vocabs(json_str: &str) -> Result<(), String> {
    if SPIRE_VOCABS.get().is_some() {
        return Ok(());
    }
    let parsed: SpireVocabs =
        serde_json::from_str(json_str).map_err(|e| format!("invalid spire vocabs json: {e}"))?;
    let _ = SPIRE_VOCABS.set(parsed);
    Ok(())
}

pub fn vocabs_initialized() -> bool {
    SPIRE_VOCABS.get().is_some()
}

fn get_vocabs() -> &'static SpireVocabs {
    SPIRE_VOCABS.get_or_init(SpireVocabs::default)
}

#[inline]
fn safe_clip(v: f64, lo: f64, hi: f64) -> f32 {
    if !v.is_finite() {
        return (if v > 0.0 { hi } else { lo }) as f32;
    }
    v.clamp(lo, hi) as f32
}

#[inline]
fn element_id(el: &str) -> i32 {
    ELEMENT_ORDER
        .iter()
        .position(|&e| e == el)
        .map(|i| i as i32 + 1)
        .unwrap_or(0)
}

#[inline]
fn default_normal_elem_id() -> i32 {
    element_id("普通")
}

#[inline]
fn weather_id(w: &str) -> i32 {
    let norm = crate::cond::normalize_weather(w);
    let key = if norm.is_empty() { "none" } else { norm };
    WEATHER_ORDER
        .iter()
        .position(|&x| x == key)
        .map(|i| i as i32)
        .unwrap_or(0)
}

#[inline]
fn skill_type_idx(st: &str) -> usize {
    match st {
        "物攻" => 0,
        "魔攻" => 1,
        "动态攻击" => 2,
        "防御" => 3,
        "状态" => 4,
        _ => 0,
    }
}

fn lookup_species_id(sp: &Sprite) -> i32 {
    let vocabs = get_vocabs();
    let dname = sp.species.display_name();
    if let Some(&id) = vocabs.species.get(&dname) {
        if id != 0 {
            return id;
        }
    }
    vocabs.species.get(&sp.species.name).copied().unwrap_or(0)
}

fn lookup_trait_id(sp: &Sprite) -> i32 {
    if sp.trait_suppressed || sp.species.ability.is_empty() {
        return 0;
    }
    get_vocabs()
        .trait_map
        .get(&sp.species.ability)
        .copied()
        .unwrap_or(0)
}

pub fn lookup_skill_id(name: &str) -> i32 {
    if name.is_empty() {
        return 0;
    }
    get_vocabs().skill.get(name).copied().unwrap_or(0)
}

pub fn element_mult_vs_sprite(atk_el: &str, defender: &Sprite) -> f64 {
    if atk_el.is_empty() {
        return 1.0;
    }
    let mut mult = 1.0;
    for def_el in defender.species.elements() {
        mult *= type_advantage(atk_el, &def_el);
    }
    if mult > 3.0 { 3.0 } else { mult }
}

fn element_mult_log2(atk_el: &str, defender: Option<&Sprite>) -> f32 {
    if atk_el.is_empty() {
        return 0.0;
    }
    let Some(def) = defender else { return 0.0 };
    let mult = element_mult_vs_sprite(atk_el, def);
    if mult <= 0.0 || !mult.is_finite() {
        return -1.0;
    }
    safe_clip(mult.log2() * 0.5, -1.0, 1.0)
}

fn mark_speed_penalty(state: &BattleState, team: &str) -> i64 {
    state
        .globals
        .mark_effects
        .get(team)
        .map(|ms| {
            ms.iter()
                .filter(|m| m.stacks > 0 && m.speed_penalty > 0)
                .map(|m| m.speed_penalty * m.stacks)
                .sum()
        })
        .unwrap_or(0)
}

fn mark_switch_damage(state: &BattleState, team: &str, sprite: &Sprite) -> i64 {
    let Some(marks) = state.globals.mark_effects.get(team) else {
        return 0;
    };
    let mut total = 0i64;
    for m in marks {
        if m.switch_damage_pct > 0.0 && m.stacks > 0 {
            total += py_round(sprite.max_hp as f64 * m.switch_damage_pct * m.stacks as f64).max(0);
        }
    }
    total
}

fn tick_multiplier(sprite: &Sprite, eff_name: &str, tick_el: &str) -> f64 {
    if !tick_el.is_empty() {
        return element_mult_vs_sprite(tick_el, sprite);
    }
    match eff_name {
        "灼烧" => element_mult_vs_sprite("火", sprite),
        "中毒" => element_mult_vs_sprite("毒", sprite),
        "寄生" => element_mult_vs_sprite("草", sprite),
        _ => 1.0,
    }
}

fn predict_turn_end_damage(state: &BattleState, sprite: &Sprite, team: &str) -> i64 {
    let mut total = 0i64;
    for e in &sprite.active_effects {
        if let EffectKind::Abnormal {
            stacks,
            tick_damage_pct,
            tick_element,
            tick_per_stack,
            ..
        } = &e.kind
        {
            if *tick_damage_pct > 0.0 && *stacks > 0 {
                let raw = if *tick_per_stack {
                    py_round(sprite.max_hp as f64 * tick_damage_pct * (*stacks as f64)).max(1)
                } else {
                    py_round(sprite.max_hp as f64 * tick_damage_pct).max(1)
                };
                let mult = tick_multiplier(sprite, &e.name, tick_element);
                total += py_round(raw as f64 * mult).max(1);
            }
        }
    }
    if let Some(marks) = state.globals.mark_effects.get(team) {
        for m in marks {
            if m.turn_end_damage_pct > 0.0 && m.stacks > 0 {
                total += py_round(sprite.max_hp as f64 * m.turn_end_damage_pct * m.stacks as f64).max(1);
            }
        }
    }
    total
}

fn starfall_bonus(
    state: &BattleState,
    attacker: &Sprite,
    defender: &Sprite,
    bs: &BattleSkill,
    defender_team: &str,
) -> i64 {
    if bs.element() == "幻" {
        return 0;
    }
    let st = bs.skill_type();
    if !matches!(st.as_str(), "物攻" | "魔攻" | "动态攻击") {
        return 0;
    }
    let Some(marks) = state.globals.mark_effects.get(defender_team) else {
        return 0;
    };
    for m in marks {
        if m.name != "星陨印记" || m.stacks <= 0 {
            continue;
        }
        let s = m.stacks;
        let power = s * s + 24 * s - 24;
        if power <= 0 {
            return 0;
        }
        let (atk_key, def_key) = match st.as_str() {
            "物攻" => ("atk", "def"),
            "魔攻" => ("sp_atk", "sp_def"),
            "动态攻击" => {
                if attacker.effective_stat("sp_atk") > attacker.effective_stat("atk") {
                    ("sp_atk", "sp_def")
                } else {
                    ("atk", "def")
                }
            }
            _ => return 0,
        };
        let atk = attacker.effective_stat(atk_key) as f64;
        let def = defender.effective_stat(def_key).max(1) as f64;
        let type_mult = element_mult_vs_sprite("幻", defender);
        let red = defender
            .modifiers
            .get("damage_reduction")
            .copied()
            .unwrap_or(0.0)
            .clamp(0.0, 1.0);
        if red >= 1.0 {
            return 0;
        }
        let raw = py_round(power as f64 * atk / def * (37.0 / 41.0) * type_mult * (1.0 - red));
        return raw.max(1);
    }
    0
}

fn attack_priority(sprite: &Sprite, bs: &BattleSkill) -> i64 {
    bs.priority() + sprite.priority_mod()
}

fn best_attack_priority(sprite: &Sprite) -> i64 {
    let mut best = 0i64;
    for sk in &sprite.skills {
        if !sk.is_attack() || sk.cooldown > 0 || sk.sealed {
            continue;
        }
        best = best.max(attack_priority(sprite, sk));
    }
    best
}

fn gather_is_noop(sprite: &Sprite) -> bool {
    let me = sprite.max_energy();
    me > 0 && sprite.energy >= me
}

fn charged_index(active: &Sprite) -> i64 {
    let idx = if let Some(id) = active.charged_skill_ref {
        active
            .skills
            .iter()
            .position(|sk| sk.skill_id == id)
            .map(|i| i as i64)
            .unwrap_or(-1)
    } else {
        active.charged_skill_index
    };
    if idx < 0 {
        return -1;
    }
    match active.skills.get(idx as usize) {
        Some(sk) if !sk.sealed && sk.replaced_by.is_none() && !sk.is_temporary => idx,
        _ => -1,
    }
}

fn estimate_skill_damage(
    state: &BattleState,
    atk_pi: usize,
    atk_si: usize,
    def_pi: usize,
    def_si: usize,
    bs: &BattleSkill,
    skill_index: usize,
    def_team: &str,
    skip_pay_check: bool,
    skip_charge_check: bool,
    has_starfall: bool,
) -> (i64, i64) {
    if !bs.is_attack() {
        return (0, 0);
    }
    let attacker = &state.players[atk_pi].team[atk_si];
    let defender = &state.players[def_pi].team[def_si];
    let atk_team = if atk_pi == 0 { "A" } else { "B" };
    if !skip_charge_check && would_charge(bs, attacker) {
        return (0, 0);
    }
    if would_redirect_to_self(state, atk_pi, atk_si, bs, Some(skill_index), def_pi, def_si) {
        return (0, 0);
    }
    if !skip_pay_check && !can_pay_skill(state, atk_team, atk_si, bs, Some(skill_index)) {
        return (0, 0);
    }
    let dmg = estimate_damage_bs_ex(
        state,
        atk_pi,
        atk_si,
        bs,
        Some(skill_index),
        def_pi,
        def_si,
        false,
    )
    .max(0);
    if dmg <= 0 {
        return (0, 0);
    }
    if !has_starfall {
        return (dmg, dmg);
    }
    let bonus = starfall_bonus(state, attacker, defender, bs, def_team).max(0);
    (dmg, dmg + bonus)
}

fn estimate_public_prior_damage(attacker: &Sprite, defender: &Sprite) -> i64 {
    if attacker.is_fainted() || defender.is_fainted() || attacker.get_stacks("眩晕") > 0 {
        return 0;
    }
    if attacker.charging
        && (attacker.modifiers.get("charge_any_skill").copied().unwrap_or(0.0) as i64) <= 0
    {
        return 0;
    }
    let vocabs = get_vocabs();
    let dname = attacker.species.display_name();
    let fallback_profiles: Vec<StabPrior>;
    let profiles: &[StabPrior] = if let Some(p) = vocabs
        .stab_priors
        .get(&dname)
        .or_else(|| vocabs.stab_priors.get(&attacker.species.name))
    {
        p.as_slice()
    } else {
        let elems = attacker.species.elements();
        if !elems.is_empty() {
            fallback_profiles = elems
                .into_iter()
                .map(|e| StabPrior {
                    cost: 2,
                    power: 75,
                    cat: 2,
                    element: e,
                })
                .collect();
        } else {
            fallback_profiles = vec![StabPrior {
                cost: 2,
                power: 65,
                cat: 2,
                element: "普通".into(),
            }];
        }
        &fallback_profiles
    };

    let atk_en = attacker.energy;
    let en_mod = attacker.modifiers.get("energy_cost").copied().unwrap_or(0.0) as i64;
    let raw_atk = attacker.initial_stats.get("atk").copied().unwrap_or(1).max(1) as f64;
    let raw_spa = attacker.initial_stats.get("sp_atk").copied().unwrap_or(1).max(1) as f64;
    let raw_def = defender.initial_stats.get("def").copied().unwrap_or(1).max(1) as f64;
    let raw_spd = defender.initial_stats.get("sp_def").copied().unwrap_or(1).max(1) as f64;

    let atk_s = attacker.sum_steps("atk") as f64;
    let spa_s = attacker.sum_steps("sp_atk") as f64;
    let def_s = defender.sum_steps("def") as f64;
    let spd_s = defender.sum_steps("sp_def") as f64;

    let phys_ratio = (raw_atk / raw_def) * (1.0 + (atk_s - def_s) * 0.1).max(0.1);
    let mag_ratio = (raw_spa / raw_spd) * (1.0 + (spa_s - spd_s) * 0.1).max(0.1);
    let dyn_ratio = if raw_spa * (1.0 + spa_s * 0.1) > raw_atk * (1.0 + atk_s * 0.1) {
        mag_ratio
    } else {
        phys_ratio
    };

    let mut best = 0i64;
    for p in profiles {
        let eff_cost = (p.cost + en_mod).max(0);
        if eff_cost > atk_en {
            continue;
        }
        let type_mult = element_mult_vs_sprite(&p.element, defender);
        if type_mult <= 0.0 || !type_mult.is_finite() {
            continue;
        }
        let ratio = match p.cat {
            1 => mag_ratio,
            0 => phys_ratio,
            _ => dyn_ratio,
        };
        let dmg = py_round((37.0 / 41.0) * ratio * (p.power as f64) * 1.25 * type_mult);
        if dmg > best {
            best = dmg;
        }
    }
    best
}

/// 22 维 Spire 合法动作掩码（对齐 backend/ai/search/mcts_actions.py:get_valid_actions）。
pub fn spire_valid_actions_mask(state: &BattleState, pi: usize) -> [f32; SPIRE_NUM_ACTIONS] {
    let mut mask = [0f32; SPIRE_NUM_ACTIONS];
    let team = if pi == 0 { "A" } else { "B" };
    let player = &state.players[pi];
    let ai = player.active_index;
    if ai >= player.team.len() {
        return mask;
    }
    let active = &player.team[ai];

    let fill_bench = |mask: &mut [f32; SPIRE_NUM_ACTIONS], allow: bool| {
        let mut bench_slot = 0usize;
        for (i, s) in player.team.iter().enumerate() {
            if i == ai {
                continue;
            }
            if bench_slot < 5 {
                mask[10 + bench_slot] = if !s.is_fainted() && allow { 1.0 } else { 0.0 };
                bench_slot += 1;
            }
        }
    };

    // 力竭 → 仅换宠
    if active.is_fainted() {
        fill_bench(&mut mask, true);
        return mask;
    }

    // 眩晕 → 无法执行任何行动（mask 全 0，触发 forced_skip）
    if active.get_stacks("眩晕") > 0 {
        return mask;
    }

    let branch1_usable = |sk: &BattleSkill, i: usize| -> bool {
        let mut choices = sk
            .replaced_by
            .as_ref()
            .map(|r| r.choices.clone())
            .unwrap_or_else(|| sk.base.choices.clone());
        choices.extend(crate::mechanisms::choices_for(state, pi, ai, "", Some(sk)));
        if choices.len() < 2 {
            return false;
        }
        let mut cost_delta: i64 = 0;
        if let Some(effs) = choices[1].get("effects").and_then(|v| v.as_array()) {
            for e in effs {
                let is_cost_add = e.get("attr").and_then(|x| x.as_str()) == Some("energy_cost")
                    && e.get("target").and_then(|x| x.as_str()) == Some("skill_off_0")
                    && e.get("mode").and_then(|x| x.as_str()).unwrap_or("add") == "add";
                if is_cost_add {
                    if let Some(d) = e.get("delta").and_then(|x| x.as_i64()) {
                        cost_delta += d;
                    }
                }
            }
        }
        if cost_delta == 0 {
            return can_pay_skill(state, team, ai, sk, Some(i));
        }
        let cost = (skill_energy_cost(state, team, ai, sk, i) + cost_delta).max(0);
        if cost <= 0 || active.energy >= cost {
            return true;
        }
        let blood_price = active.modifiers.get("blood_price").copied().unwrap_or(0.0);
        if blood_price <= 0.0 {
            return false;
        }
        let deficit = cost - active.energy;
        let hp_cost = py_round(active.max_hp as f64 * blood_price * deficit as f64);
        active.current_hp > hp_cost
    };

    // 蓄力中
    if active.charging {
        let c_idx = charged_index(active);
        let charge_any = (active.modifiers.get("charge_any_skill").copied().unwrap_or(0.0) as i64) > 0;
        for (i, sk) in active.skills.iter().take(10).enumerate() {
            let releases = c_idx == i as i64 && sk.replaced_by.is_none() && !sk.is_temporary;
            let usable = sk.base.usable_while_charging || charge_any;
            if (releases || usable) && !sk.sealed && sk.cooldown <= 0 {
                if can_pay_skill(state, team, ai, sk, Some(i)) {
                    mask[i] = 1.0;
                }
                if branch1_usable(sk, i) {
                    mask[SKILL_BRANCH1_ACTION_BASE + i] = 1.0;
                }
            }
        }
        fill_bench(&mut mask, active.locked_turns <= 0);
        return mask;
    }

    for (i, sk) in active.skills.iter().take(10).enumerate() {
        if !sk.sealed && sk.cooldown <= 0 {
            if can_pay_skill(state, team, ai, sk, Some(i)) {
                mask[i] = 1.0;
            }
            if branch1_usable(sk, i) {
                mask[SKILL_BRANCH1_ACTION_BASE + i] = 1.0;
            }
        }
    }
    fill_bench(&mut mask, active.locked_turns <= 0);
    mask[15] = 1.0; // gather branch 0
    if !crate::mechanisms::choices_for(state, pi, ai, "gather", None).is_empty() {
        mask[GATHER_BRANCH1_ACTION_IDX] = 1.0;
    }

    if let Some(it) = &player.item {
        if it.uses < it.max_uses {
            if it.name == "进化之力" {
                let n = item_variants(state, pi).len().min(ITEM_VARIANT_SLOTS);
                for k in 0..n {
                    mask[ITEM_VARIANT_ACTION_BASE + k] = 1.0;
                }
            } else if item_usable(state, pi) {
                mask[ITEM_ACTION_IDX] = 1.0;
            }
        }
    }
    mask
}

/// 22 维力竭换宠掩码（仅 10..14 存活板凳槽为 1）。
pub fn spire_replacement_mask(state: &BattleState, pi: usize) -> [f32; SPIRE_NUM_ACTIONS] {
    let mut mask = [0f32; SPIRE_NUM_ACTIONS];
    let player = &state.players[pi];
    let ai = player.active_index;
    let mut bench_slot = 0usize;
    for (i, s) in player.team.iter().enumerate() {
        if i == ai {
            continue;
        }
        if bench_slot < 5 {
            if !s.is_fainted() {
                mask[10 + bench_slot] = 1.0;
            }
            bench_slot += 1;
        }
    }
    mask
}

/// 势能函数 Φ(s)（对齐 spire_encoder.py:state_potential）。
pub fn state_potential(
    state: &BattleState,
    pi: usize,
    lives_weight: f64,
    hp_weight: f64,
) -> f64 {
    let own = &state.players[pi];
    let opp = &state.players[1 - pi];
    let lives_diff = (own.lives as f64 - opp.lives as f64) / 4.0;
    let own_hp: i64 = own.team.iter().map(|s| s.current_hp.max(0)).sum();
    let own_max: i64 = own.team.iter().map(|s| s.max_hp.max(1)).sum::<i64>().max(1);
    let opp_hp: i64 = opp.team.iter().map(|s| s.current_hp.max(0)).sum();
    let opp_max: i64 = opp.team.iter().map(|s| s.max_hp.max(1)).sum::<i64>().max(1);
    let hp_diff = (own_hp as f64 / own_max as f64) - (opp_hp as f64 / opp_max as f64);
    safe_clip(lives_weight * lives_diff + hp_weight * hp_diff, -1.0, 1.0) as f64
}

/// 血量与存活数快照（对齐 agents.py:battle_hp_alive_snapshot）。
pub fn hp_alive_snapshot(state: &BattleState, pi: usize) -> (f64, f64, f64, f64) {
    let own = &state.players[pi];
    let opp = &state.players[1 - pi];
    let snap = |team: &[Sprite]| -> (f64, f64) {
        let mut hp_frac = 0.0f64;
        let mut alive = 0.0f64;
        for s in team {
            if !s.is_fainted() {
                alive += 1.0;
                hp_frac += (s.current_hp.max(0) as f64) / (s.max_hp.max(1) as f64);
            }
        }
        (hp_frac, alive)
    };
    let (oh, oa) = snap(&own.team);
    let (eh, ea) = snap(&opp.team);
    (oh, eh, oa, ea)
}

#[derive(Debug, Clone)]
pub struct SpireEncoded {
    pub sprite_ids: [i32; 12],
    pub trait_ids: [i32; 12],
    pub sprite_elements: [[i32; 2]; 12],
    pub sprite_stats: [[f32; SPRITE_STATS_DIM]; 12],
    pub sprite_states: [[f32; SPRITE_BASE_STATES_DIM]; 12],
    pub skill_ids: [i32; 10],
    pub skill_elements: [[i32; 2]; 10],
    pub skill_features: [[f32; OWN_SKILL_FEAT_DIM]; 10],
    pub opp_skill_ids: [i32; 10],
    pub opp_skill_elements: [[i32; 2]; 10],
    pub opp_skill_features: [[f32; OPP_SKILL_FEAT_DIM]; 10],
    pub bench_conseq: [[f32; BENCH_CONSEQ_DIM]; 5],
    pub form_elements: [[i32; 2]; ITEM_VARIANT_SLOTS],
    pub form_avail: [f32; ITEM_VARIANT_SLOTS],
    pub global_features: [f32; GLOBAL_FEAT_DIM],
    pub global_elements: [i32; 1],
}

impl Default for SpireEncoded {
    fn default() -> Self {
        SpireEncoded {
            sprite_ids: [0; 12],
            trait_ids: [0; 12],
            sprite_elements: [[0; 2]; 12],
            sprite_stats: [[0.0; SPRITE_STATS_DIM]; 12],
            sprite_states: [[0.0; SPRITE_BASE_STATES_DIM]; 12],
            skill_ids: [0; 10],
            skill_elements: [[0; 2]; 10],
            skill_features: [[0.0; OWN_SKILL_FEAT_DIM]; 10],
            opp_skill_ids: [0; 10],
            opp_skill_elements: [[0; 2]; 10],
            opp_skill_features: [[0.0; OPP_SKILL_FEAT_DIM]; 10],
            bench_conseq: [[0.0; BENCH_CONSEQ_DIM]; 5],
            form_elements: [[0; 2]; ITEM_VARIANT_SLOTS],
            form_avail: [0.0; ITEM_VARIANT_SLOTS],
            global_features: [0.0; GLOBAL_FEAT_DIM],
            global_elements: [0; 1],
        }
    }
}

fn fill_sprite_base(state: &BattleState, idx: usize, sp: &Sprite, out: &mut SpireEncoded) {
    out.sprite_ids[idx] = lookup_species_id(sp);
    out.trait_ids[idx] = lookup_trait_id(sp);
    let elems = sp.species.elements();
    if let Some(e0) = elems.first() {
        out.sprite_elements[idx][0] = element_id(e0);
    } else {
        out.sprite_elements[idx][0] = default_normal_elem_id();
    }
    if let Some(e1) = elems.get(1) {
        out.sprite_elements[idx][1] = element_id(e1);
    }

    let cur_hp = sp.current_hp as f64;
    let max_hp = sp.max_hp.max(1) as f64;
    out.sprite_stats[idx][0] = safe_clip(cur_hp, 0.0, STAT_CLIP as f64);
    out.sprite_stats[idx][1] = safe_clip(max_hp, 1.0, STAT_CLIP as f64);

    let atk_s = sp.sum_steps("atk");
    let def_s = sp.sum_steps("def");
    let spa_s = sp.sum_steps("sp_atk");
    let spd_s = sp.sum_steps("sp_def");
    let spe_s = sp.sum_steps("speed");
    let spe_flat = sp.sum_steps("speed_flat");

    let init_get = |k: &str| sp.initial_stats.get(k).copied().unwrap_or(0) as f64;
    out.sprite_stats[idx][2] = safe_clip(py_round(init_get("atk") * (1.0 + atk_s as f64 / 10.0)).max(0) as f64, 0.0, STAT_CLIP as f64);
    out.sprite_stats[idx][3] = safe_clip(py_round(init_get("def") * (1.0 + def_s as f64 / 10.0)).max(0) as f64, 0.0, STAT_CLIP as f64);
    out.sprite_stats[idx][4] = safe_clip(py_round(init_get("sp_atk") * (1.0 + spa_s as f64 / 10.0)).max(0) as f64, 0.0, STAT_CLIP as f64);
    out.sprite_stats[idx][5] = safe_clip(py_round(init_get("sp_def") * (1.0 + spd_s as f64 / 10.0)).max(0) as f64, 0.0, STAT_CLIP as f64);

    let mut total_spe = init_get("speed") + (spe_s * 10 + spe_flat) as f64;
    let spe_ratio = sp.modifiers.get("speed").copied().unwrap_or(0.0);
    if spe_ratio != 0.0 {
        total_spe *= 1.0 + spe_ratio;
    }
    out.sprite_stats[idx][6] = safe_clip(py_round(total_spe).max(0) as f64, 0.0, STAT_CLIP as f64);

    let s = &mut out.sprite_states[idx];
    let max_en = sp.max_energy().max(1) as f64;
    s[0] = safe_clip(sp.energy as f64 / max_en, 0.0, 2.0);
    s[1] = if sp.is_fainted() { 1.0 } else { 0.0 };
    s[2] = safe_clip(cur_hp / max_hp, 0.0, 1.0);
    s[3] = safe_clip(sp.locked_turns as f64 / 3.0, 0.0, 1.0);
    let charging = sp.active_effects.iter().any(|e| {
        matches!(&e.kind, EffectKind::State { state_type, .. } if state_type == "charging" || state_type == "charged")
            || e.name == "charging"
            || e.name == "charged"
    });
    s[4] = if charging { 1.0 } else { 0.0 };
    s[5] = if sp.pending_return { 1.0 } else { 0.0 };
    s[6] = if sp.first_action { 1.0 } else { 0.0 };
    s[7] = if sp.extra_skill_use { 1.0 } else { 0.0 };
    s[8] = if sp.interrupted { 1.0 } else { 0.0 };
    s[9] = safe_clip((state.turn - sp.entry_turn) as f64 / 20.0, 0.0, 1.0);
    s[10] = if sp.trait_suppressed { 1.0 } else { 0.0 };

    for (i, &an) in ABNORMAL_ORDER.iter().enumerate() {
        let stacks = sp.get_stacks(an);
        if stacks > 0 {
            s[11 + i] = safe_clip(stacks as f64 / ABNORMAL_MAX[i], 0.0, 1.0);
        }
    }
    s[18] = safe_clip(atk_s as f64 / 10.0, -1.0, 1.0);
    s[19] = safe_clip(def_s as f64 / 10.0, -1.0, 1.0);
    s[20] = safe_clip(spa_s as f64 / 10.0, -1.0, 1.0);
    s[21] = safe_clip(spd_s as f64 / 10.0, -1.0, 1.0);
    s[22] = safe_clip(spe_s as f64 / 10.0, -1.0, 1.0);

    let pm = sp.modifiers.get("power").copied().unwrap_or(0.0) as i64;
    if pm != 0 {
        s[23] = safe_clip(pm as f64 / 10.0, -1.0, 1.0);
    }
    let em = sp.modifiers.get("energy_cost").copied().unwrap_or(0.0) as i64;
    if em != 0 {
        s[24] = safe_clip(em as f64 / 10.0, -1.0, 1.0);
    }
}

fn revealed_opp_skill_names(opp_active: &Sprite) -> BTreeSet<String> {
    let mut rev = BTreeSet::new();
    for (k, &v) in &opp_active.counters {
        if v > 0 {
            if let Some(name) = k.strip_prefix("skill_used:") {
                rev.insert(name.to_string());
            }
        }
    }
    if opp_active.charging {
        let ci = charged_index(opp_active);
        if ci >= 0 && (ci as usize) < opp_active.skills.len() {
            let n = opp_active.skills[ci as usize].name();
            if !n.is_empty() {
                rev.insert(n);
            }
        }
    }
    rev
}

pub fn encode_spire_state(
    state: &BattleState,
    own_pi: usize,
    mask_opp_bench: bool,
    fog_of_war: bool,
    seen_opp_indices: &[usize],
) -> SpireEncoded {
    let mut out = SpireEncoded::default();
    let opp_pi = 1 - own_pi;
    let own_team = if own_pi == 0 { "A" } else { "B" };
    let opp_team = if opp_pi == 0 { "A" } else { "B" };
    let own = &state.players[own_pi];
    let opp = &state.players[opp_pi];

    let own_ai = own.active_index;
    let opp_ai = opp.active_index;
    let own_active = own.team.get(own_ai);
    let opp_active = opp.team.get(opp_ai);

    // 1. 精灵实体 0..11
    if let Some(sp) = own_active {
        fill_sprite_base(state, 0, sp, &mut out);
    }
    let mut own_bench: Vec<(usize, usize)> = Vec::with_capacity(5);
    {
        let mut slot = 0usize;
        for (ti, sp) in own.team.iter().enumerate() {
            if ti == own_ai {
                continue;
            }
            if slot >= 5 {
                break;
            }
            fill_sprite_base(state, 1 + slot, sp, &mut out);
            own_bench.push((slot, ti));
            slot += 1;
        }
    }

    if let Some(sp) = opp_active {
        fill_sprite_base(state, 6, sp, &mut out);
    }
    let mut opp_revealed_indices: BTreeSet<usize> = BTreeSet::new();
    if fog_of_war {
        let mut rev_bench: Vec<(i32, i32, usize)> = Vec::new();
        for (ti, sp) in opp.team.iter().enumerate() {
            let is_rev = ti == opp_ai
                || seen_opp_indices.contains(&ti)
                || sp.is_fainted()
                || sp.entry_turn > 0
                || sp.counters.get("times_entered").copied().unwrap_or(0) > 0;
            if is_rev {
                opp_revealed_indices.insert(ti);
                if ti != opp_ai {
                    rev_bench.push((
                        lookup_species_id(sp),
                        if sp.is_fainted() { 1 } else { 0 },
                        ti,
                    ));
                }
            }
        }
        rev_bench.sort_by_key(|&(sid, faint, _)| (sid, faint));
        for (slot, (_, _, ti)) in rev_bench.into_iter().take(5).enumerate() {
            fill_sprite_base(state, 7 + slot, &opp.team[ti], &mut out);
        }
    } else if !mask_opp_bench {
        let mut slot = 0usize;
        for (ti, sp) in opp.team.iter().enumerate() {
            if ti == opp_ai {
                continue;
            }
            if slot >= 5 {
                break;
            }
            fill_sprite_base(state, 7 + slot, sp, &mut out);
            slot += 1;
        }
    }

    // 2. 速度、先手与星陨印记基准
    let own_spe_pen = mark_speed_penalty(state, own_team);
    let opp_spe_pen = mark_speed_penalty(state, opp_team);
    let own_eff_spe = own_active
        .map(|s| s.effective_stat("speed") - own_spe_pen)
        .unwrap_or(0);
    let opp_eff_spe = opp_active
        .map(|s| s.effective_stat("speed") - opp_spe_pen)
        .unwrap_or(0);
    let own_best_prio = own_active.map(best_attack_priority).unwrap_or(0);

    let revealed_opp_skills: Option<BTreeSet<String>> = if fog_of_war {
        Some(opp_active.map(revealed_opp_skill_names).unwrap_or_default())
    } else {
        None
    };

    let opp_best_prio = if fog_of_war {
        let mut best = 0i64;
        if let (Some(oa), Some(rev)) = (opp_active, &revealed_opp_skills) {
            for sk in &oa.skills {
                if !rev.contains(&sk.name()) || !sk.is_attack() || sk.sealed || sk.cooldown > 0 {
                    continue;
                }
                if oa.energy >= sk.energy_cost().max(0) {
                    best = best.max(attack_priority(oa, sk));
                }
            }
        }
        best
    } else {
        opp_active.map(best_attack_priority).unwrap_or(0)
    };

    let has_starfall = |team: &str| -> bool {
        state
            .globals
            .mark_effects
            .get(team)
            .map(|ms| ms.iter().any(|m| m.name == "星陨印记" && m.stacks > 0))
            .unwrap_or(false)
    };
    let has_starfall_own = has_starfall(own_team);
    let has_starfall_opp = has_starfall(opp_team);

    // 3. 己方 10 技能槽
    let mut own_best_dmg = 0i64;
    if let Some(oa) = own_active {
        let own_elems = oa.species.elements();
        let opp_cur_hp = opp_active.map(|s| s.current_hp.max(1)).unwrap_or(1) as f64;
        let opp_max_hp = opp_active.map(|s| s.max_hp.max(1)).unwrap_or(1) as f64;
        let opp_alive_active = opp_active.map(|s| !s.is_fainted()).unwrap_or(false);
        let own_not_fainted = !oa.is_fainted();
        let own_can_act = own_not_fainted && oa.get_stacks("眩晕") <= 0;
        let own_is_charging = oa.charging;
        let own_charged_idx = if own_is_charging { charged_index(oa) } else { -1 };
        let own_charge_any =
            (oa.modifiers.get("charge_any_skill").copied().unwrap_or(0.0) as i64) > 0;

        for (i, sk) in oa.skills.iter().take(10).enumerate() {
            let sk_name = sk.name();
            let sk_elem = sk.element();
            out.skill_ids[i] = lookup_skill_id(&sk_name);
            out.skill_elements[i][0] = element_id(&sk_elem);

            let f = &mut out.skill_features[i];
            f[0] = safe_clip(sk.power() as f64 / 200.0, 0.0, 5.0);
            f[1] = safe_clip(sk.energy_cost() as f64 / 10.0, 0.0, 3.0);
            f[2] = if sk.sealed { 1.0 } else { 0.0 };
            f[3] = safe_clip(sk.cooldown as f64 / 5.0, 0.0, 2.0);
            let ti = skill_type_idx(&sk.skill_type());
            if ti < 5 {
                f[4 + ti] = 1.0;
            }
            f[9] = safe_clip(sk.combo() as f64 / 5.0, 0.0, 3.0);
            f[10] = safe_clip(sk.transmission as f64 / 3.0, -1.0, 2.0);

            let eff_cost = skill_energy_cost(state, own_team, own_ai, sk, i) as f64;
            let can_pay = can_pay_skill(state, own_team, own_ai, sk, Some(i));
            let is_legal = if !own_can_act || sk.sealed || sk.cooldown > 0 || !can_pay {
                false
            } else if own_is_charging {
                own_charged_idx == i as i64 || sk.base.usable_while_charging || own_charge_any
            } else {
                true
            };

            f[11] = if is_legal { 1.0 } else { 0.0 };
            f[12] = safe_clip(eff_cost / 10.0, 0.0, 3.0);
            f[13] = safe_clip((oa.energy as f64 - eff_cost) / 10.0, -1.0, 2.0);

            let will_charge = would_charge(sk, oa);
            let (raw_dmg, total_dmg) = if can_pay
                && !will_charge
                && opp_alive_active
                && own_not_fainted
                && sk.is_attack()
            {
                estimate_skill_damage(
                    state,
                    own_pi,
                    own_ai,
                    opp_pi,
                    opp_ai,
                    sk,
                    i,
                    opp_team,
                    true,
                    true,
                    has_starfall_opp,
                )
            } else {
                (0, 0)
            };

            if is_legal && total_dmg > own_best_dmg {
                own_best_dmg = total_dmg;
            }
            f[14] = safe_clip(raw_dmg as f64 / opp_cur_hp, 0.0, 2.0);
            f[15] = safe_clip(total_dmg as f64 / opp_max_hp, 0.0, 2.0);
            f[16] = if is_legal && total_dmg as f64 >= opp_cur_hp && opp_alive_active {
                1.0
            } else {
                0.0
            };
            f[17] = if is_legal && (2 * total_dmg) as f64 >= opp_cur_hp && opp_alive_active {
                1.0
            } else {
                0.0
            };
            f[18] = element_mult_log2(&sk_elem, opp_active);
            f[19] = if !sk_elem.is_empty() && own_elems.iter().any(|e| e == &sk_elem) {
                1.0
            } else {
                0.0
            };

            let sk_prio = attack_priority(oa, sk);
            let sk_faster = (sk_prio > opp_best_prio)
                || (sk_prio == opp_best_prio && own_eff_spe >= opp_eff_spe);
            f[20] = if sk_faster { 1.0 } else { 0.0 };
            f[21] = safe_clip(sk_prio as f64 / 4.0, -1.0, 1.0);
            let cnt = sk.counter();
            f[22] = if cnt == "攻击" { 1.0 } else { 0.0 };
            f[23] = if cnt == "防御" { 1.0 } else { 0.0 };
            f[24] = if will_charge { 1.0 } else { 0.0 };
        }
    }

    // 4. 对方 10 技能槽
    let mut opp_best_dmg = 0i64;
    let mut opp_legal_attacks: Vec<usize> = Vec::new();
    let mut has_unrevealed_opp_skills = false;

    if let Some(oppa) = opp_active {
        let own_cur_hp = own_active.map(|s| s.current_hp.max(1)).unwrap_or(1) as f64;
        let own_alive_active = own_active.map(|s| !s.is_fainted()).unwrap_or(false);
        let opp_not_fainted = !oppa.is_fainted();
        let opp_can_act = opp_not_fainted && oppa.get_stacks("眩晕") <= 0;
        let opp_is_charging = oppa.charging;
        let opp_charged_idx = if opp_is_charging { charged_index(oppa) } else { -1 };
        let opp_charge_any =
            (oppa.modifiers.get("charge_any_skill").copied().unwrap_or(0.0) as i64) > 0;

        let entries: Vec<usize> = if fog_of_war {
            let rev = revealed_opp_skills.as_ref().unwrap();
            has_unrevealed_opp_skills = rev.len() < FOG_SKILL_SLOTS_CAP;
            let mut v: Vec<(i32, String, usize)> = oppa
                .skills
                .iter()
                .enumerate()
                .filter(|(_, sk)| rev.contains(&sk.name()))
                .map(|(i, sk)| {
                    let n = sk.name();
                    (lookup_skill_id(&n), n, i)
                })
                .collect();
            v.sort_by(|a, b| a.0.cmp(&b.0).then_with(|| a.1.cmp(&b.1)));
            v.into_iter().map(|(_, _, i)| i).collect()
        } else {
            (0..oppa.skills.len()).collect()
        };

        for (out_idx, i) in entries.into_iter().enumerate() {
            let sk = &oppa.skills[i];
            let eff_cost = skill_energy_cost(state, opp_team, opp_ai, sk, i) as f64;
            let can_pay = can_pay_skill(state, opp_team, opp_ai, sk, Some(i));
            let is_atk = sk.is_attack();
            let opp_will_charge = if is_atk && can_pay {
                would_charge(sk, oppa)
            } else {
                false
            };

            if is_atk
                && can_pay
                && !opp_will_charge
                && opp_can_act
                && !sk.sealed
                && sk.cooldown <= 0
            {
                if !opp_is_charging
                    || opp_charged_idx == i as i64
                    || sk.base.usable_while_charging
                    || opp_charge_any
                {
                    opp_legal_attacks.push(i);
                }
            }

            let slot_i = if fog_of_war { out_idx } else { i };
            if slot_i >= 10 {
                continue;
            }
            let sk_name = sk.name();
            let sk_elem = sk.element();
            out.opp_skill_ids[slot_i] = lookup_skill_id(&sk_name);
            out.opp_skill_elements[slot_i][0] = element_id(&sk_elem);

            let f = &mut out.opp_skill_features[slot_i];
            f[0] = safe_clip(sk.power() as f64 / 200.0, 0.0, 5.0);
            f[1] = safe_clip(eff_cost / 10.0, 0.0, 3.0);
            let usable_now = can_pay && !sk.sealed && sk.cooldown <= 0;
            f[2] = if usable_now { 1.0 } else { 0.0 };
            f[3] = if sk.sealed || sk.cooldown > 0 { 1.0 } else { 0.0 };
            let ti = skill_type_idx(&sk.skill_type());
            if ti < 5 {
                f[4 + ti] = 1.0;
            }

            let total_dmg = if is_atk
                && can_pay
                && !opp_will_charge
                && own_alive_active
                && opp_not_fainted
            {
                estimate_skill_damage(
                    state,
                    opp_pi,
                    opp_ai,
                    own_pi,
                    own_ai,
                    sk,
                    i,
                    own_team,
                    true,
                    true,
                    has_starfall_own,
                )
                .1
            } else {
                0
            };

            if usable_now && total_dmg > opp_best_dmg {
                opp_best_dmg = total_dmg;
            }
            f[9] = safe_clip(total_dmg as f64 / own_cur_hp, 0.0, 2.0);
            f[10] = if usable_now && total_dmg as f64 >= own_cur_hp && own_alive_active {
                1.0
            } else {
                0.0
            };
            let opp_prio = attack_priority(oppa, sk);
            f[11] = safe_clip((opp_prio - own_best_prio) as f64 / 4.0, -1.0, 1.0);
            let cnt = sk.counter();
            f[12] = match cnt.as_str() {
                "攻击" => 1.0,
                "防御" => -1.0,
                "状态" => 0.5,
                _ => 0.0,
            };
            f[13] = element_mult_log2(&sk_elem, own_active);
        }

        if has_unrevealed_opp_skills && own_alive_active && opp_can_act {
            if let Some(oa) = own_active {
                let prior_dmg = estimate_public_prior_damage(oppa, oa);
                if prior_dmg > opp_best_dmg {
                    opp_best_dmg = prior_dmg;
                }
            }
        }
    }

    // 5. 己方 5 个板凳槽位换宠预计算后果
    let opp_cur_hp = opp_active.map(|s| s.current_hp.max(1)).unwrap_or(1) as f64;
    let opp_alive_active = opp_active.map(|s| !s.is_fainted()).unwrap_or(false);
    let can_switch_base = match own_active {
        None => false,
        Some(oa) if oa.is_fainted() => true,
        Some(oa) => oa.get_stacks("眩晕") <= 0 && oa.locked_turns <= 0,
    };

    for &(b_slot, team_idx) in &own_bench {
        let sp = &own.team[team_idx];
        if sp.is_fainted() {
            continue;
        }
        let sp_hp = sp.current_hp.max(1) as f64;
        let in_dmg = mark_switch_damage(state, own_team, sp);

        let mut dmg_to_opp = 0i64;
        if opp_alive_active {
            for (si, ssk) in sp.skills.iter().enumerate() {
                if !ssk.is_attack() || ssk.sealed || ssk.cooldown > 0 {
                    continue;
                }
                let (_, total) = estimate_skill_damage(
                    state,
                    own_pi,
                    team_idx,
                    opp_pi,
                    opp_ai,
                    ssk,
                    si,
                    opp_team,
                    false,
                    false,
                    has_starfall_opp,
                );
                if total > dmg_to_opp {
                    dmg_to_opp = total;
                }
            }
        }

        let mut dmg_from_opp = 0i64;
        if opp_alive_active {
            if let Some(oppa) = opp_active {
                for &oi in &opp_legal_attacks {
                    let osk = &oppa.skills[oi];
                    let (_, total) = estimate_skill_damage(
                        state,
                        opp_pi,
                        opp_ai,
                        own_pi,
                        team_idx,
                        osk,
                        oi,
                        own_team,
                        true,
                        true,
                        has_starfall_own,
                    );
                    if total > dmg_from_opp {
                        dmg_from_opp = total;
                    }
                }
                if has_unrevealed_opp_skills {
                    let prior_b = estimate_public_prior_damage(oppa, sp);
                    if prior_b > dmg_from_opp {
                        dmg_from_opp = prior_b;
                    }
                }
            }
        }

        let b_first = if opp_active.is_some() {
            let sp_p = best_attack_priority(sp);
            if sp_p != opp_best_prio {
                sp_p > opp_best_prio
            } else {
                (sp.effective_stat("speed") - own_spe_pen) >= opp_eff_spe
            }
        } else {
            true
        };

        let row = &mut out.bench_conseq[b_slot];
        row[0] = if can_switch_base { 1.0 } else { 0.0 };
        row[1] = safe_clip(in_dmg as f64 / sp_hp, 0.0, 2.0);
        row[2] = if in_dmg as f64 >= sp_hp { 1.0 } else { 0.0 };
        row[3] = safe_clip(dmg_to_opp as f64 / opp_cur_hp, 0.0, 2.0);
        row[4] = if opp_alive_active && dmg_to_opp as f64 >= opp_cur_hp {
            1.0
        } else {
            0.0
        };
        row[5] = safe_clip(dmg_from_opp as f64 / sp_hp, 0.0, 2.0);
        row[6] = if dmg_from_opp >= (sp.current_hp.max(1) - in_dmg).max(1) {
            1.0
        } else {
            0.0
        };
        row[7] = if b_first { 1.0 } else { 0.0 };
        row[8] = safe_clip(sp.current_hp as f64 / sp.max_hp.max(1) as f64, 0.0, 1.0);
        row[9] = safe_clip(sp.energy as f64 / sp.max_energy().max(1) as f64, 0.0, 2.0);
        row[10] = if team_idx as i64 == own.last_switched_out_index {
            1.0
        } else {
            0.0
        };
    }

    // 6. 首领形态候选块 (动作 17-21)
    let candidates = item_variants(state, own_pi);
    for (k, lf) in candidates.iter().take(ITEM_VARIANT_SLOTS).enumerate() {
        out.form_avail[k] = 1.0;
        let elems = lf.species.elements();
        if let Some(e0) = elems.first() {
            out.form_elements[k][0] = element_id(e0);
        }
        if let Some(e1) = elems.get(1) {
            out.form_elements[k][1] = element_id(e1);
        }
    }

    // 7. 全局特征 (34 维)
    let gf = &mut out.global_features;
    gf[0] = safe_clip(state.turn as f64 / 150.0, 0.0, 2.0);
    gf[1] = safe_clip(state.globals.weather_turns as f64 / 8.0, 0.0, 1.0);
    gf[2] = safe_clip(own.lives as f64 / 6.0, 0.0, 2.0);
    gf[3] = safe_clip(opp.lives as f64 / 6.0, 0.0, 2.0);
    let mark_sums = |team: &str| -> (f64, f64) {
        let mut pos = 0i64;
        let mut neg = 0i64;
        if let Some(ms) = state.globals.mark_effects.get(team) {
            for m in ms {
                if m.category == "positive" {
                    pos += m.stacks;
                } else {
                    neg += m.stacks;
                }
            }
        }
        (pos as f64, neg as f64)
    };
    let (own_pos, own_neg) = mark_sums(own_team);
    let (opp_pos, opp_neg) = mark_sums(opp_team);
    gf[4] = safe_clip(own_pos / 50.0, 0.0, 2.0);
    gf[5] = safe_clip(own_neg / 50.0, 0.0, 2.0);
    gf[6] = safe_clip(opp_pos / 50.0, 0.0, 2.0);
    gf[7] = safe_clip(opp_neg / 50.0, 0.0, 2.0);

    if let Some(it) = &own.item {
        gf[8] = 1.0;
        gf[9] = (it.uses as f64 / it.max_uses.max(1) as f64) as f32;
        gf[10] = if it.uses >= it.max_uses { 1.0 } else { 0.0 };
    }
    let opp_item_visible = opp
        .item
        .as_ref()
        .map(|it| !fog_of_war || it.uses > 0 || it.uses >= it.max_uses)
        .unwrap_or(false);
    if opp_item_visible {
        if let Some(it) = &opp.item {
            gf[11] = 1.0;
            gf[12] = (it.uses as f64 / it.max_uses.max(1) as f64) as f32;
            gf[13] = if it.uses >= it.max_uses { 1.0 } else { 0.0 };
        }
    }

    let max_dev = DEVOTION_ORDER
        .iter()
        .map(|&dn| own.devotion.get(dn).copied().unwrap_or(0))
        .max()
        .unwrap_or(0);
    gf[14] = safe_clip(max_dev as f64 / 5.0, 0.0, 2.0);

    let own_cur_hp = own_active.map(|s| s.current_hp.max(1)).unwrap_or(1) as f64;
    let own_tick = own_active
        .filter(|s| !s.is_fainted())
        .map(|s| predict_turn_end_damage(state, s, own_team))
        .unwrap_or(0);
    let opp_tick = opp_active
        .filter(|s| !s.is_fainted())
        .map(|s| predict_turn_end_damage(state, s, opp_team))
        .unwrap_or(0);

    let own_first = if own_active.is_some() && opp_active.is_some() {
        if own_best_prio != opp_best_prio {
            own_best_prio > opp_best_prio
        } else {
            own_eff_spe >= opp_eff_spe
        }
    } else {
        false
    };

    let mut own_alive = 0i64;
    let mut own_hp_sum = 0i64;
    let mut own_max_sum = 0i64;
    for s in &own.team {
        if !s.is_fainted() {
            own_alive += 1;
        }
        if s.current_hp > 0 {
            own_hp_sum += s.current_hp;
        }
        own_max_sum += s.max_hp.max(1);
    }
    own_max_sum = own_max_sum.max(1);

    let mut opp_alive = 0i64;
    let mut opp_hp_sum = 0i64;
    let mut opp_max_sum = 0i64;
    let mut opp_has_bench_alive = false;
    let mut opp_fog_ratio_sum = 0.0f64;
    for (ti, s) in opp.team.iter().enumerate() {
        if !s.is_fainted() {
            opp_alive += 1;
            if ti != opp_ai {
                opp_has_bench_alive = true;
            }
        }
        if fog_of_war {
            if !s.is_fainted() {
                if opp_revealed_indices.contains(&ti) {
                    opp_fog_ratio_sum += (s.current_hp.max(0) as f64) / (s.max_hp.max(1) as f64);
                } else {
                    opp_fog_ratio_sum += 1.0;
                }
            }
        } else {
            if s.current_hp > 0 {
                opp_hp_sum += s.current_hp;
            }
            opp_max_sum += s.max_hp.max(1);
        }
    }
    opp_max_sum = opp_max_sum.max(1);
    let opp_hp_ratio = if fog_of_war {
        opp_fog_ratio_sum / (opp.team.len().max(1) as f64)
    } else {
        opp_hp_sum as f64 / opp_max_sum as f64
    };

    let opp_likely_sw = opp_has_bench_alive
        && opp_active
            .map(|s| s.current_hp > 0 && (own_best_dmg >= s.current_hp || opp_tick >= s.current_hp))
            .unwrap_or(false);

    gf[15] = if own_first { 1.0 } else { 0.0 };
    gf[16] = safe_clip((own_eff_spe - opp_eff_spe) as f64 / 200.0, -2.0, 2.0);
    gf[17] = safe_clip(own_best_dmg as f64 / opp_cur_hp, 0.0, 2.0);
    gf[18] = safe_clip(opp_best_dmg as f64 / own_cur_hp, 0.0, 2.0);
    gf[19] = safe_clip(own_tick as f64 / own_cur_hp, 0.0, 2.0);
    gf[20] = safe_clip(opp_tick as f64 / opp_cur_hp, 0.0, 2.0);
    gf[21] = if own_active.map(|s| !s.is_fainted()).unwrap_or(false) && own_tick as f64 >= own_cur_hp {
        1.0
    } else {
        0.0
    };
    gf[22] = if opp_active.map(|s| !s.is_fainted()).unwrap_or(false) && opp_tick as f64 >= opp_cur_hp {
        1.0
    } else {
        0.0
    };
    gf[23] = if opp_likely_sw { 1.0 } else { 0.0 };
    gf[24] = if own_active.map(gather_is_noop).unwrap_or(false) {
        1.0
    } else {
        0.0
    };
    gf[25] = if own_active.map(|s| s.is_fainted()).unwrap_or(true) {
        1.0
    } else {
        0.0
    };
    gf[26] = (own_alive as f64 / 6.0) as f32;
    gf[27] = (opp_alive as f64 / 6.0) as f32;
    gf[28] = safe_clip((own_hp_sum as f64 / own_max_sum as f64) - opp_hp_ratio, -1.0, 1.0);
    gf[29] = safe_clip((own.lives as f64 - opp.lives as f64) / 4.0, -1.5, 1.5);
    gf[30] = own_active
        .map(|s| safe_clip(s.energy as f64 / s.max_energy().max(1) as f64, 0.0, 2.0))
        .unwrap_or(0.0);
    gf[31] = safe_clip(own.consec_voluntary_switches as f64 / 4.0, 0.0, 2.0);
    gf[32] = safe_clip(opp.consec_voluntary_switches as f64 / 4.0, 0.0, 2.0);
    gf[33] = if own
        .item
        .as_ref()
        .map(|it| it.uses > 0 && it.last_use_turn == state.turn)
        .unwrap_or(false)
    {
        1.0
    } else {
        0.0
    };

    out.global_elements[0] = weather_id(&state.globals.weather);
    out
}
