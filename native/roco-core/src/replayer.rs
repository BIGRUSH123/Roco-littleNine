//! replayer — Journal → 可变状态回放（移植自 backend/engine/replayer.py，
//! headless 语义：不做 UI 显示串，状态变更全部镜像）。

use crate::battle_state::{BattleSkill, BattleState, Effect, EffectKind, Mark, PendingModifier, Sprite};
use crate::journal::Mutation;
use crate::resolve::Val;
use crate::rng::PyRandom;
use crate::statics;
use serde_json::Value as J;
use std::collections::{BTreeMap, BTreeSet};


#[path = "replayer/modifier.rs"]
mod modifier;
#[path = "replayer/combat.rs"]
mod combat;
#[path = "replayer/field.rs"]
mod field;
#[path = "replayer/display.rs"]
mod display;

pub use self::display::sync_stat_buff_effect;
use self::display::*;

const STAGE_STATS: &[&str] = &["atk", "def", "sp_atk", "sp_def", "speed"];
const RATIO_STATS: &[&str] = &[
    "power_mult", "damage_mult", "damage_reduction", "energy_cost_mult",
    "heal_reverse", "life_drain", "ignore_resistance", "ignore_mods", "survive",
];
const SKILL_DISTRIBUTE_STATS: &[&str] = &["energy_cost", "power", "combo", "priority"];
/// 修饰符存总量（1.0+加成）的比率型：display_mult = delta - 1.0。
const TOTAL_BASED_RATIO_STATS: &[&str] = &["power_mult", "damage_mult"];
const SPRITE_LEVEL_ATTRS: &[&str] =
    &["max_energy", "starfall_consume_ratio", "immune_abnormal", "immune_stat_down", "energy_gain_delta"];
const ATTACK_TYPES: &[&str] = &["物攻", "魔攻", "动态攻击"];

pub fn is_ratio_stat(stat: &str) -> bool {
    RATIO_STATS.contains(&stat)
}

pub fn matches_skill_type(skill_filter: &str, skill_type: &str) -> bool {
    match skill_filter {
        "" | "all" => true,
        "attack" => ATTACK_TYPES.contains(&skill_type),
        "defense" => skill_type == "防御",
        "status" => skill_type == "状态",
        "物攻" | "魔攻" | "动态攻击" | "防御" | "状态" => skill_type == skill_filter,
        _ => true,
    }
}

pub fn skill_has_extra_effects(bs: &BattleSkill) -> bool {
    let eff = bs.effective_base();
    !eff.effects.is_empty() || !eff.choices.is_empty()
}

pub fn matches_skill_filter(
    skill_filter: &str,
    bs: &BattleSkill,
    sprite: Option<&Sprite>,
    ref_skill_id: Option<u64>,
) -> bool {
    if skill_filter.is_empty() || skill_filter == "all" {
        return true;
    }
    let st = bs.skill_type();
    match skill_filter {
        "attack" => ATTACK_TYPES.contains(&st.as_str()),
        "defense" => st == "防御",
        "status" => st == "状态",
        "物攻" | "魔攻" | "动态攻击" | "防御" | "状态" => st == skill_filter,
        "others" => ref_skill_id.is_some_and(|rid| bs.skill_id != rid),
        "adjacent" => {
            let (Some(sp), Some(rid)) = (sprite, ref_skill_id) else { return false };
            let Some(ref_idx) = sp.skills.iter().position(|b| b.skill_id == rid) else { return false };
            let Some(idx) = sp.skills.iter().position(|b| b.skill_id == bs.skill_id) else { return false };
            ref_idx.abs_diff(idx) == 1
        }
        s if s.starts_with("bare_") => {
            let want = &s[5..];
            let type_ok = match want {
                "attack" => ATTACK_TYPES.contains(&st.as_str()),
                "defense" => st == "防御",
                "status" => st == "状态",
                _ => false,
            };
            type_ok && !skill_has_extra_effects(bs)
        }
        _ => true,
    }
}

/// eval_skill_where（engine/modifiers.py）。info: name/energy_cost/element/skill_type。
pub fn eval_skill_where(skill_where: Option<&J>, info: &BTreeMap<String, Val>) -> bool {
    let Some(sw) = skill_where else { return true };
    if !sw.is_object() {
        return true;
    }
    let obj = sw.as_object().unwrap();
    if !obj.contains_key("q") && !obj.contains_key("op") {
        for (field, expected) in obj {
            if expected.is_null() {
                return false;
            }
            let Some(actual) = info.get(field) else { return false };
            if let Some(arr) = expected.as_array() {
                let matched = arr
                    .iter()
                    .any(|item| crate::resolve::scalar_of(item).as_ref() == Some(actual));
                if !matched {
                    return false;
                }
            } else {
                let Some(ev) = crate::resolve::scalar_of(expected) else { return false };
                if actual != &ev {
                    return false;
                }
            }
        }
        return true;
    }
    let q = sw.get("q").and_then(|x| x.as_str()).unwrap_or("");
    let op = sw.get("op").and_then(|x| x.as_str()).unwrap_or("eq");
    let expected = sw.get("value").cloned().unwrap_or(J::Null);
    let Some(actual) = info.get(q) else { return false };
    let ev = crate::resolve::scalar_of(&expected);
    let pair = || (actual.as_num(), ev.as_ref().and_then(|e| e.as_num()));
    match op {
        "gt" => matches!(pair(), (Some(a), Some(e)) if a > e),
        "gte" => matches!(pair(), (Some(a), Some(e)) if a >= e),
        "lt" => matches!(pair(), (Some(a), Some(e)) if a < e),
        "lte" => matches!(pair(), (Some(a), Some(e)) if a <= e),
        "eq" => match ev.as_ref() {
            Some(e) => actual == e,
            None => false,
        },
        "neq" => match ev.as_ref() {
            Some(e) => actual != e,
            None => true,
        },
        _ => false,
    }
}

/// 统一技能槽位匹配（镜像 engine/modifiers.py::match_skill_slot）。
pub(crate) fn match_skill_slot(
    bs: &BattleSkill,
    skill_where: Option<&J>,
    skill_filter: &str,
    element: &str,
    _sprite: &Sprite,
    _ref_bs: Option<&BattleSkill>,
) -> bool {
    if !element.is_empty() && bs.element() != element {
        return false;
    }
    if !skill_filter.is_empty() && skill_filter != "all" {
        let ok = match skill_filter {
            "attack" => bs.is_attack(),
            "defense" => bs.is_defense(),
            "status" => bs.is_status(),
            "non_attack" => !bs.is_attack(),
            "combo" => bs.combo_keyword(),
            _ => true,
        };
        if !ok {
            return false;
        }
    }
    if let Some(sw) = skill_where {
        let mut info: BTreeMap<String, Val> = BTreeMap::new();
        info.insert("name".into(), Val::S(bs.name()));
        info.insert("element".into(), Val::S(bs.element()));
        info.insert("skill_type".into(), Val::S(bs.skill_type()));
        info.insert("energy_cost".into(), Val::I(bs.energy_cost()));
        info.insert("power".into(), Val::I(bs.power()));
        info.insert("priority".into(), Val::I(bs.priority()));
        info.insert("combo".into(), Val::I(bs.combo()));
        if !eval_skill_where(Some(sw), &info) {
            return false;
        }
    }
    true
}

#[derive(Clone, Copy, PartialEq)]
pub struct Loc(pub usize, pub usize); // (player_idx, sprite_idx)

/// 回放上下文（headless 语义）。
pub struct Replayer<'a> {
    pub state: &'a mut BattleState,
    pub team: &'static str,
    pub self_idx: usize,
    pub opp_idx: usize,
    /// py `self._self_skill`：以技能实例 id 持有（视角交换后仍指向原技能；
    /// 按下标会错误解析到交换后精灵的技能表——spec_0066 的 skill.压扁 键根因）
    pub self_skill_id: Option<u64>,
    /// py `self._leaving`：post_enemy_leave 的离场精灵（source=sprite_opp 用）
    pub leaving_loc: Option<Loc>,
    /// 视角交换（py post_damage/post_ko 的 owner 为防守方时仅换 self/opp
    /// 精灵对象，**team 不变**——lives/mark/inherit 等按 team 解析的都
    /// 仍用原 acting 方）
    pub swapped: bool,
    /// py `_trait_sourcing`：特性/观察者 then 回放期间为 true，
    /// StatChange 同步的 StatBuffEffect 标 is_inherent
    pub trait_sourcing: bool,
    /// py `_energy_deltas`：EnergyChange 的实际增量（受能量上限截断），
    /// 按 journal 中 EnergyChange 的出现顺序追加
    pub energy_actuals: Vec<i64>,
    pub dispel_actuals: Vec<i64>,
    pub rng: &'a mut PyRandom,
    cleared_position_stats: BTreeSet<String>,
    /// py replayer.is_headless（= battle._mcts_sim）：仿真模式跳过纯 UI 的
    /// 显示效果创建（StatBuff 展示用），战斗逻辑数据不受影响。
    pub headless: bool,
    /// py replayer_field.py:345-349：adjacent_skills 交换后位置变动的技能，回放后触发 skill_position_changed
    pub moved_skill_positions: Vec<(&'static str, usize, usize, u64)>,
}

impl<'a> Replayer<'a> {
    pub fn new(
        state: &'a mut BattleState,
        team: &'static str,
        self_idx: usize,
        opp_idx: usize,
        self_skill_idx: Option<usize>,
        rng: &'a mut PyRandom,
    ) -> Self {
        // 构造期把下标解析为技能实例 id（沿用原 self 精灵的技能表）
        let pi = if team == "A" { 0 } else { 1 };
        let self_skill_id = self_skill_idx
            .and_then(|i| state.players[pi].team[self_idx].skills.get(i))
            .map(|b| b.skill_id);
        let headless = state.mcts_sim;
        Replayer {
            state,
            team,
            self_idx,
            opp_idx,
            self_skill_id,
            leaving_loc: None,
            swapped: false,
            trait_sourcing: false,
            energy_actuals: Vec::new(),
            dispel_actuals: Vec::new(),
            headless,
            moved_skill_positions: Vec::new(),
            rng,
            cleared_position_stats: BTreeSet::new(),
        }
    }

    /// 显式指定技能实例 id（视角交换后的 post 事件用——下标属于原 acting
    /// 精灵，不能按交换后的 self 解析）。
    pub fn new_with_skill_id(
        state: &'a mut BattleState,
        team: &'static str,
        self_idx: usize,
        opp_idx: usize,
        self_skill_id: Option<u64>,
        rng: &'a mut PyRandom,
    ) -> Self {
        let headless = state.mcts_sim;
        Replayer {
            state,
            team,
            self_idx,
            opp_idx,
            self_skill_id,
            leaving_loc: None,
            swapped: false,
            trait_sourcing: false,
            energy_actuals: Vec::new(),
            dispel_actuals: Vec::new(),
            headless,
            moved_skill_positions: Vec::new(),
            rng,
            cleared_position_stats: BTreeSet::new(),
        }
    }

    /// 按实例 id 定位技能 → (player_idx, sprite_idx, skill_pos)。
    fn find_skill(&self, id: u64) -> Option<(usize, usize, usize)> {
        for (pi, p) in self.state.players.iter().enumerate() {
            for (si, sp) in p.team.iter().enumerate() {
                if let Some(pos) = sp.skills.iter().position(|b| b.skill_id == id) {
                    return Some((pi, si, pos));
                }
            }
        }
        None
    }

    fn self_player(&self) -> usize {
        let base = if self.team == "A" { 0 } else { 1 };
        if self.swapped { 1 - base } else { base }
    }
    fn opp_player(&self) -> usize {
        1 - self.self_player()
    }
    fn team_idx(&self, team: &str) -> usize {
        if team == "A" { 0 } else { 1 }
    }
    fn other_team_key(&self) -> &'static str {
        if self.team == "A" { "B" } else { "A" }
    }

    /// replayer._target_sprite。
    fn target_loc(&mut self, target: &str) -> Loc {
        if target.starts_with("skill_at_") {
            return Loc(self.self_player(), self.self_idx);
        }
        match target {
            "sprite_self" | "self" | "team_own" | "skill_off_0" => Loc(self.self_player(), self.self_idx),
            "ally_new" => {
                let p = self.self_player();
                let ai = self.state.players[p].active_index;
                Loc(p, ai)
            }
            "enemy_new" => {
                let p = self.opp_player();
                let ai = self.state.players[p].active_index;
                Loc(p, ai)
            }
            "sprite_bench" => {
                let p = self.self_player();
                let ai = self.state.players[p].active_index;
                let bench: Vec<usize> = self.state.players[p]
                    .team
                    .iter()
                    .enumerate()
                    .filter(|(i, s)| *i != ai && !s.is_fainted())
                    .map(|(i, _)| i)
                    .collect();
                if bench.is_empty() {
                    Loc(p, self.self_idx)
                } else {
                    let idx = *self.rng.choice(&bench);
                    Loc(p, idx)
                }
            }
            _ => Loc(self.opp_player(), self.opp_idx),
        }
    }

    fn sprite_mut(&mut self, loc: Loc) -> &mut Sprite {
        &mut self.state.players[loc.0].team[loc.1]
    }

    fn mark_coexist(&self, loc: Loc) -> bool {
        self.state.players[loc.0].team[loc.1]
            .modifiers
            .get("mark_coexist")
            .copied()
            .unwrap_or(0.0)
            != 0.0
    }

    pub fn replay(&mut self, journal: &[Mutation]) {
        self.cleared_position_stats.clear();
        for m in journal {
            if let Mutation::Damage { target, amount, element, attack_type, hits } = m {
                if *hits > 1 {
                    let n = (*hits).min(256);
                    let single = Mutation::Damage {
                        target: target.clone(),
                        amount: *amount,
                        element: element.clone(),
                        attack_type: attack_type.clone(),
                        hits: 1,
                    };
                    for _ in 0..n {
                        self.apply(&single);
                    }
                    continue;
                }
            }
            self.apply(m);
        }
    }

    pub fn apply(&mut self, m: &Mutation) {
        match m {
            Mutation::StatChange { .. } => self.apply_stat_change(m),
            Mutation::ModifierInjection { .. } => self.apply_modifier(m),
            Mutation::Damage { .. } => self.apply_damage(m),
            Mutation::Heal { .. } => self.apply_heal(m),
            Mutation::EnergyChange { .. } => self.apply_energy_change(m),
            Mutation::MarkChange { .. } => self.apply_mark_change(m),
            Mutation::AbnormalChange { .. } => self.apply_abnormal_change(m),
            Mutation::WeatherSet { weather, turns, extend } => {
                if *extend {
                    if self.state.globals.weather.is_empty() {
                        if !weather.is_empty() {
                            self.state.globals.weather = weather.clone();
                            self.state.globals.weather_turns = *turns;
                        }
                    } else if weather.is_empty() || self.state.globals.weather == *weather {
                        self.state.globals.weather_turns += *turns;
                    }
                } else {
                    self.state.globals.weather = weather.clone();
                    self.state.globals.weather_turns = *turns;
                }
            }
            Mutation::Dispel { .. } => self.apply_dispel(m),
            Mutation::Steal { .. } => self.apply_steal(m),
            Mutation::Tick { .. } => self.apply_tick(m),
            Mutation::Double { .. } => self.apply_double(m),
            Mutation::EffectDelta { .. } => self.apply_effect_delta(m),
            Mutation::Charge { target } => {
                let loc = self.target_loc(target);
                sync_state_effect(self.sprite_mut(loc), "charging");
            }
            Mutation::Escape { target, inherit, urgent, .. } => {
                // py replayer.py:1323-1333：user_name 取 _target_sprite(m.target) 的名字
                let loc = self.target_loc(target);
                if std::env::var("ROCO_DEBUG_DMG").is_ok() {
                    let nm = self.sprite_mut(loc).name();
                    eprintln!("[rust escape-pending] team={} self=({},{}) target={} name={} urgent={}",
                        self.team, self.self_player(), self.self_idx, target, nm, urgent);
                }
                let user_name = self.sprite_mut(loc).name();
                self.state.pending_escape = Some(crate::battle_state::PendingEscape {
                    team: self.team.to_string(),
                    sprite_idx: self.self_idx,
                    user_name,
                    inherit: *inherit,
                    urgent: *urgent,
                });
            }
            Mutation::Return { target } => {
                let loc = self.target_loc(target);
                self.sprite_mut(loc).pending_return = true;
            }
            Mutation::Lock { target, turns } => {
                let loc = self.target_loc(target);
                let sprite = self.sprite_mut(loc);
                if sprite.locked_turns <= 0 {
                    sprite.locked_turns = *turns;
                    sync_state_effect(sprite, "locked");
                }
            }
            Mutation::Interrupt { target } => {
                let loc = self.target_loc(target);
                let sprite = self.sprite_mut(loc);
                sprite.interrupted = true;
                sync_state_effect(sprite, "interrupted");
            }
            Mutation::Exchange { what, .. } => self.apply_exchange(what),
            Mutation::Reset { .. } => {}
            Mutation::Redirect { .. } => {}
            Mutation::Replay { .. } | Mutation::Borrow { .. } => {}
            Mutation::BurstGrant { .. } => self.apply_burst_grant(m),
            Mutation::TeamCounterDelta { target, key, delta } => {
                let t = if target == "opp" { self.other_team_key() } else { self.team };
                let counters = self.state.team_counters.entry(t.to_string()).or_default();
                *counters.entry(key.clone()).or_insert(0) += delta;
            }
            Mutation::LivesDelta { target_team, delta } => {
                let t = if target_team == "opp" { self.other_team_key() } else { self.team };
                let t_idx = self.team_idx(t);
                let player = &mut self.state.players[t_idx];
                if *delta < 0 && player.lives <= 0 {
                    return;
                }
                player.lives += delta;
            }
            Mutation::LevelChange { target, delta, .. } => {
                let loc = self.target_loc(target);
                self.sprite_mut(loc).change_level(*delta);
            }
            Mutation::DiceRoll { target, sides, key } => {
                let loc = self.target_loc(target);
                let n = (*sides).max(1);
                let faces: Vec<i64> = (1..=n).collect();
                let rolled = *self.rng.choice(&faces);
                self.sprite_mut(loc).counters.insert(key.clone(), rolled);
            }
            Mutation::ScheduleEntry { turns, at, then } => {
                self.state.scheduled_effects.push(crate::battle_state::ScheduledEffect {
                    turn: self.state.turn + turns,
                    phase: at.clone(),
                    effects: then.clone(),
                    source: None,
                    // py _apply_schedule_entry：ctx_snapshot 记录回放方 team，
                    // 回合末执行时按该队视角解析 sprite_opp/self
                    ctx_snapshot: serde_json::json!({ "team": self.team }),
                });
            }
            Mutation::InheritEffects { .. } => self.apply_inherit_effects(m),
            Mutation::Transform { .. } => self.apply_transform(m),
            Mutation::TraitInteraction { .. } => self.apply_trait_interaction(m),
            Mutation::GainSkills { .. } => self.apply_gain_skills(m),
            Mutation::CounterRegister { .. } => {}
            Mutation::CounterWrite { target, key, delta, mode } => {
                if !key.is_empty() {
                    let loc = self.target_loc(target);
                    let sp = self.sprite_mut(loc);
                    if mode == "set" {
                        sp.counters.insert(key.clone(), *delta);
                    } else {
                        sp.inc_counter(key, *delta);
                    }
                }
            }
            Mutation::MechanismGrant { target, mechanism, affects, payload, scope, source } => {
                let loc = self.target_loc(target);
                let sp = self.sprite_mut(loc);
                let mut updated = false;
                for e in sp.active_effects.iter_mut() {
                    if let EffectKind::Grant { mechanism: em, payload: ep, .. } = &e.kind {
                        if em == mechanism && e.source == *source && ep == payload {
                            if !scope.is_empty() {
                                e.scope = scope.clone();
                            }
                            e.ttl = 0;
                            updated = true;
                            break;
                        }
                    }
                }
                if !updated {
                    sp.active_effects.push(Effect {
                        name: format!("{}:{}", mechanism, source),
                        source: source.clone(),
                        scope: scope.clone(),
                        ttl: 0,
                        cooldown: 0,
                        kind: EffectKind::Grant {
                            mechanism: mechanism.clone(),
                            affects: affects.clone(),
                            payload: payload.clone(),
                        },
                    });
                }
            }
            Mutation::ReplaceSkill { skill, .. } => {
                let opp_pi = self.opp_player();
                let opp_team = if opp_pi == 0 { "A" } else { "B" };
                let used = self.state.turn_skills[opp_pi]
                    .as_ref()
                    .map(|ti| ti.name.clone())
                    .unwrap_or_default();
                if !used.is_empty() {
                    let opp_idx = self.opp_idx;
                    if let Some(slot) = self.state.players[opp_pi].team[opp_idx]
                        .skills
                        .iter()
                        .position(|bs| bs.name() == used)
                    {
                        if let Some(replaced) = crate::data::skills::skill_by_name(skill) {
                            self.state.players[opp_pi].team[opp_idx].skills[slot].replaced_by =
                                Some(replaced);
                            self.state.replaced_restore.insert((opp_team.to_string(), slot));
                        }
                    }
                }
            }
            Mutation::SkillRotate { target, offset } => {
                let t = if target == "team_opp" || target == "opp" || target == "sprite_opp" {
                    BattleState::opponent_of(self.team)
                } else {
                    self.team
                };
                crate::mechanisms::rotate_team_skills(self.state, t, *offset);
            }
            Mutation::StatRandom { .. } => self.apply_stat_random(m),
            Mutation::ReplayChoice { which } => self.apply_replay_choice(which),
            Mutation::StatConvert { .. }
            | Mutation::StarfallTrigger { .. } => {}
        }
    }

    /// py `_apply_replay_choice`（有求必应/一意孤行：重放本次「选择」技能的目标分支）。
    fn apply_replay_choice(&mut self, which: &str) {
        let Some(info) = self.state.last_choice_execution.clone() else {
            return;
        };
        if info.choices.is_empty() {
            return;
        }
        let idx = if which == "same" {
            info.branch % info.choices.len()
        } else {
            (info.branch + 1) % info.choices.len()
        };
        let chosen = &info.choices[idx];
        if chosen.get("cond").is_some_and(|v| !v.is_null()) {
            return;
        }
        let Some(effects) = chosen.get("effects").and_then(|v| v.as_array()) else {
            return;
        };
        if effects.is_empty() {
            return;
        }
        let sk_opt = crate::data::skills::skill_by_name(&info.skill_name);
        let self_skill_record = sk_opt.as_ref().map(|sk| {
            crate::snapshot::SelfSkillRecord {
                power: sk.power,
                combo: sk.combo,
                energy_cost: sk.energy_cost,
                element: sk.element.clone(),
                skill_type: sk.skill_type.clone(),
            }
        });
        let skill_header = sk_opt.as_ref().map(|sk| {
            serde_json::json!({
                "skill_type": sk.skill_type,
                "power": sk.power,
                "element": sk.element,
                "combo": sk.combo,
            })
        });
        let eff_team = if self.self_player() == 0 { "A" } else { "B" };
        let opts = crate::snapshot::BuildCtxOpts {
            team: eff_team,
            self_idx: self.self_idx,
            opp_idx: self.opp_idx,
            turn: self.state.turn,
            self_skill_record,
            ..Default::default()
        };
        let ctx = crate::snapshot::build_ctx(self.state, &opts);
        let mut sub_journal = crate::vm_exec::execute_with_skill_header(
            &ctx,
            effects,
            skill_header.as_ref(),
        );
        sub_journal = crate::engine::VmEngine::handle_borrow(&ctx, sub_journal);
        sub_journal = crate::engine::VmEngine::handle_redirect(sub_journal);
        sub_journal = crate::engine::adjust_damage_in_journal(sub_journal, &ctx);
        self.replay(&sub_journal);
    }

    /// py `_apply_inherit_effects_mutation`（洁癖类：离场后增益被换上的精灵继承）。
    fn apply_inherit_effects(&mut self, m: &Mutation) {
        let Mutation::InheritEffects {
            source_key,
            target_key,
            scope,
            via_pending,
            effects,
            inherit_stat_effects,
        } = m
        else {
            return;
        };
        // py replayer_field.py 490-511：若声明了 effects[]，则直接实例化为 EffectObject 列表
        let declared: Vec<Effect> = effects
            .iter()
            .filter_map(|raw| Self::effect_from_ir_dict(raw))
            .collect();
        let inherited: Vec<Effect> = if !declared.is_empty() {
            declared
        } else {
            // source：self → replayer.self；sprite_opp 且存在 leaving → leaving；
            // 其余 → opp（py _resolve_source）
            let src_loc = match source_key.as_str() {
                "self" => Loc(self.self_player(), self.self_idx),
                "sprite_opp" => self
                    .leaving_loc
                    .unwrap_or(Loc(self.opp_player(), self.opp_idx)),
                _ => Loc(self.opp_player(), self.opp_idx),
            };
            let src = &self.state.players[src_loc.0].team[src_loc.1];
            src.active_effects
                .iter()
                .filter(|e| {
                    if *inherit_stat_effects {
                        e.is_stat_buff()
                            && !matches!(
                                &e.kind,
                                EffectKind::StatBuff { is_inherent: true, .. }
                            )
                    } else {
                        e.scope == *scope
                    }
                })
                .cloned()
                .collect()
        };
        if inherited.is_empty() {
            return;
        }
        if *via_pending {
            let payloads: Vec<J> = inherited
                .iter()
                .filter_map(|e| serde_json::to_value(e).ok())
                .collect();
            self.state
                .pending_effects
                .entry(self.team.to_string())
                .or_default()
                .extend(payloads);
            return;
        }
        let target_loc = if target_key == "enemy_new" {
            Loc(self.opp_player(), self.opp_idx)
        } else {
            Loc(self.self_player(), self.self_idx)
        };
        for e in inherited {
            self.state.players[target_loc.0].team[target_loc.1].add_effect(e);
        }
    }

    fn effect_from_ir_dict(raw: &J) -> Option<Effect> {
        let obj = raw.as_object()?;
        let op = obj.get("op").and_then(|v| v.as_str()).unwrap_or("");
        let source = obj.get("source").and_then(|v| v.as_str()).unwrap_or("").to_string();
        let scope = obj.get("scope").and_then(|v| v.as_str()).unwrap_or("battlefield").to_string();
        let ttl = obj.get("ttl").and_then(|v| v.as_i64()).unwrap_or(0);
        let name = obj.get("name").and_then(|v| v.as_str()).unwrap_or("").to_string();
        match op {
            "abnormal" => {
                let tmpl_key = if !name.is_empty() {
                    name.as_str()
                } else {
                    obj.get("template").and_then(|v| v.as_str()).unwrap_or("")
                };
                if let Some(mut eff) = crate::statics::abnormal_template(tmpl_key) {
                    if !name.is_empty() {
                        eff.name = name;
                    }
                    eff.source = source;
                    if let Some(sc) = obj.get("scope").and_then(|v| v.as_str()) {
                        eff.scope = sc.to_string();
                    }
                    if let Some(t_val) = obj.get("ttl").and_then(|v| v.as_i64()) {
                        eff.ttl = t_val;
                    }
                    if let EffectKind::Abnormal {
                        stacks,
                        tick_damage_pct,
                        tick_element,
                        decay_on_tick,
                        max_stacks,
                        tick_per_stack,
                        ..
                    } = &mut eff.kind
                    {
                        *stacks = obj.get("stacks").and_then(|v| v.as_i64()).unwrap_or(0);
                        if let Some(v) = obj.get("tick_damage_pct").and_then(|v| v.as_f64()) {
                            *tick_damage_pct = v;
                        }
                        if let Some(v) = obj.get("tick_element").and_then(|v| v.as_str()) {
                            *tick_element = v.to_string();
                        }
                        if let Some(v) = obj.get("decay_on_tick").and_then(|v| v.as_bool()) {
                            *decay_on_tick = v;
                        }
                        if let Some(v) = obj.get("max_stacks").and_then(|v| v.as_i64()) {
                            *max_stacks = v;
                        }
                        if let Some(v) = obj.get("tick_per_stack").and_then(|v| v.as_bool()) {
                            *tick_per_stack = v;
                        }
                    }
                    Some(eff)
                } else {
                    Some(Effect {
                        name: if !name.is_empty() { name } else { source.clone() },
                        source,
                        scope,
                        ttl,
                        cooldown: 0,
                        kind: EffectKind::Abnormal {
                            stacks: obj.get("stacks").and_then(|v| v.as_i64()).unwrap_or(0),
                            tick_damage_pct: 0.0,
                            tick_element: String::new(),
                            decay_on_tick: false,
                            max_stacks: 0,
                            tick_per_stack: true,
                            absorb_to_source: false,
                            release_on_action: false,
                            release_on_damage: false,
                        },
                    })
                }
            }
            "observer" => {
                let listen = match obj.get("listen") {
                    Some(J::String(s)) => vec![s.clone()],
                    Some(J::Array(a)) => a.iter().filter_map(|v| v.as_str().map(|s| s.to_string())).collect(),
                    _ => Vec::new(),
                };
                Some(Effect {
                    name: if !name.is_empty() { name } else { source.clone() },
                    source,
                    scope: obj.get("scope").and_then(|v| v.as_str()).unwrap_or("persistent").to_string(),
                    ttl,
                    cooldown: 0,
                    kind: EffectKind::Observer {
                        cond: obj.get("cond").cloned().unwrap_or(J::Null),
                        then: obj.get("then").and_then(|v| v.as_array()).cloned().unwrap_or_default(),
                        listen,
                        threshold: obj.get("threshold").and_then(|v| v.as_i64()).unwrap_or(1),
                        reset_on_fire: obj.get("reset_on_fire").and_then(|v| v.as_bool()).unwrap_or(true),
                    },
                })
            }
            "power_mod" | "mult_mod" | "stat_stage" => {
                let attr = obj.get("attr").or_else(|| obj.get("stat")).and_then(|v| v.as_str()).unwrap_or("").to_string();
                let value = obj.get("value").or_else(|| obj.get("delta")).or_else(|| obj.get("steps")).and_then(|v| v.as_f64()).unwrap_or(0.0);
                let eff_name = if attr.starts_with("immune_") {
                    name
                } else if !name.is_empty() {
                    name
                } else {
                    format!("{source}-{attr}")
                };
                Some(Effect {
                    name: eff_name,
                    source,
                    scope,
                    ttl,
                    cooldown: 0,
                    kind: EffectKind::Modifier {
                        target: obj.get("target").and_then(|v| v.as_str()).unwrap_or("sprite_self").to_string(),
                        attr,
                        value,
                        mode: obj.get("mode").and_then(|v| v.as_str()).unwrap_or("add").to_string(),
                        skill_where: obj.get("skill_where").cloned(),
                    },
                })
            }
            _ => None,
        }
    }

}
