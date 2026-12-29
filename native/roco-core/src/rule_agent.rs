//! rule_agent — RuleAgent 移植（backend/sim/agent.py + backend/ai/heuristic/item_policy.py
//! + backend/sim/resolver.py），确定性规则 AI。
//! PlayStyle 默认 balanced（aggression 0.5 / switch_hp_threshold 0.3 /
//! gather_energy_threshold 2）。

use crate::battle_state::{BattleSkill, BattleState};
use crate::cond::eval_one;
use crate::damage::{calc_damage, py_round};
use crate::journal::Mutation;
use crate::resolve::{resolve, Val};
use crate::snapshot::{build_ctx, BuildCtxOpts, SelfSkillRecord};
use crate::statics;
use crate::vm_ctx::Ctx;
use crate::vm_exec;
use serde_json::Value as J;
use std::cell::Cell;

#[derive(Debug, Clone)]
pub struct Action {
    pub kind: &'static str, // "skill" | "gather" | "switch" | "item"
    pub skill_index: Option<usize>,
    pub switch_index: Option<usize>,
    pub branch: Option<usize>,
}

const AGGRESSION: f64 = 0.5;
const SWITCH_HP_THRESHOLD: f64 = 0.3;
const GATHER_ENERGY_THRESHOLD: i64 = 2;
const MAX_CONSECUTIVE_SWITCHES: i64 = 5;

const ELEMENTAL_BLOODLINES: &[&str] = &[
    "普通", "火", "水", "草", "电", "冰", "地", "石", "武", "虫", "翼", "萌",
    "毒", "幽", "恶", "幻", "光", "龙", "机械",
];

/// 连续换人计数（决策层状态，不进战斗快照）。
#[derive(Debug, Default)]
struct SwitchStreak {
    streak: Cell<i64>,
    turn: Cell<i64>,
}

impl SwitchStreak {
    fn new() -> Self {
        SwitchStreak {
            streak: Cell::new(0),
            turn: Cell::new(-1),
        }
    }

    fn note(&self, turn: i64, action_kind: &str, forced: bool) {
        if turn == self.turn.get() {
            return;
        }
        self.turn.set(turn);
        if forced {
            self.streak.set(0);
        } else if action_kind == "switch" {
            self.streak.set(self.streak.get() + 1);
        } else {
            self.streak.set(0);
        }
    }

    fn blocked(&self, limit: i64) -> bool {
        if limit <= 0 {
            return false;
        }
        self.streak.get() >= limit
    }
}

pub struct RuleAgent {
    pub team: &'static str,
    switches: SwitchStreak,
}

/// 力竭换人策略：引擎在精灵倒下时询问该策略选谁上场。
pub trait ReplacementPolicy {
    fn choose_replacement(&mut self, state: &BattleState, team: &str) -> i64;
}

impl ReplacementPolicy for RuleAgent {
    fn choose_replacement(&mut self, state: &BattleState, _team: &str) -> i64 {
        RuleAgent::choose_replacement(self, state)
    }
}

/// A/B 各自规则 AI 的组合策略（execute_turn 的双方各自 RuleAgent）。
pub struct RuleReplPair<'a> {
    pub a: &'a RuleAgent,
    pub b: &'a RuleAgent,
}

impl ReplacementPolicy for RuleReplPair<'_> {
    fn choose_replacement(&mut self, state: &BattleState, team: &str) -> i64 {
        if team == "A" {
            RuleAgent::choose_replacement(self.a, state)
        } else {
            RuleAgent::choose_replacement(self.b, state)
        }
    }
}

/// 首只存活兜底（py `alive[0]` / `find_replacement` 语义，无替补返回 -1）。
pub struct FirstAliveRepl;

impl ReplacementPolicy for FirstAliveRepl {
    fn choose_replacement(&mut self, state: &BattleState, team: &str) -> i64 {
        let pi = pi(team);
        let p = &state.players[pi];
        p.team
            .iter()
            .enumerate()
            .find(|(i, s)| !s.is_fainted() && *i != p.active_index)
            .map(|(i, _)| i as i64)
            .unwrap_or(-1)
    }
}

fn pi(team: &str) -> usize {
    if team == "A" { 0 } else { 1 }
}

fn team_str(p_idx: usize) -> &'static str {
    if p_idx == 0 { "A" } else { "B" }
}

// ── 伤害估算辅助（镜像 backend/sim/resolver.py）──

fn json_has_op(e: &J, target_op: &str) -> bool {
    match e {
        J::Object(o) => {
            if o.get("op").and_then(|v| v.as_str()) == Some(target_op) {
                return true;
            }
            o.values().any(|v| json_has_op(v, target_op))
        }
        J::Array(a) => a.iter().any(|v| json_has_op(v, target_op)),
        _ => false,
    }
}

pub(crate) fn would_charge(bs: &BattleSkill, attacker: &crate::battle_state::Sprite) -> bool {
    let effs = &bs.effective_base().effects;
    if !effs.iter().any(|e| json_has_op(e, "charge")) {
        return false;
    }
    if attacker.charging {
        return false;
    }
    (attacker.modifiers.get("pre_charged").copied().unwrap_or(0.0) as i64) <= 0
}

pub(crate) fn can_pay_skill(
    state: &BattleState,
    team: &str,
    user_idx: usize,
    bs: &BattleSkill,
    skill_index: Option<usize>,
) -> bool {
    let p_idx = pi(team);
    let user = &state.players[p_idx].team[user_idx];
    let idx_arg = skill_index.unwrap_or(1000);
    let cost = crate::turn::skill_energy_cost(state, team, user_idx, bs, idx_arg);
    if cost <= 0 || user.energy >= cost {
        return true;
    }
    let blood_price = user
        .modifiers
        .get("blood_price")
        .copied()
        .unwrap_or(0.0)
        .max(bs.declared_hp_energy_price());
    if blood_price <= 0.0 {
        return false;
    }
    let deficit = (cost - user.energy) as f64;
    let hp_cost = py_round(user.max_hp as f64 * blood_price * deficit);
    user.current_hp > hp_cost
}

fn build_estimate_ctx(
    state: &BattleState,
    atk_pi: usize,
    atk_si: usize,
    bs: &BattleSkill,
    skill_index: Option<usize>,
    def_pi: usize,
    def_si: usize,
    pay_cost: bool,
) -> Ctx {
    let atk_team = team_str(atk_pi);
    let mut opts = BuildCtxOpts::default();
    opts.team = atk_team;
    opts.self_idx = atk_si;
    opts.opp_idx = def_si;
    opts.turn = state.turn;
    opts.is_first = false;
    if let Some(si) = skill_index {
        opts.self_skill_idx = Some(si);
        opts.skill_index = si as i64;
    } else {
        opts.self_skill_idx = None;
        opts.skill_index = -1;
        opts.self_skill_record = Some(SelfSkillRecord {
            power: bs.power(),
            combo: bs.combo(),
            energy_cost: bs.energy_cost(),
            element: bs.element(),
            skill_type: bs.skill_type(),
        });
    }
    let mut ctx = build_ctx(state, &opts);
    if pay_cost {
        let idx_arg = skill_index.unwrap_or(1000);
        let cost = crate::turn::skill_energy_cost(state, atk_team, atk_si, bs, idx_arg);
        if cost > 0 {
            ctx.energy_self = (ctx.energy_self - cost).max(0);
        }
    }
    ctx
}

pub(crate) fn would_redirect_to_self(
    state: &BattleState,
    atk_pi: usize,
    atk_si: usize,
    bs: &BattleSkill,
    skill_index: Option<usize>,
    def_pi: usize,
    def_si: usize,
) -> bool {
    let effs = &bs.effective_base().effects;
    if !effs.iter().any(|e| json_has_op(e, "redirect")) {
        return false;
    }
    let ctx = build_estimate_ctx(state, atk_pi, atk_si, bs, skill_index, def_pi, def_si, false);
    let journal = vm_exec::execute(&ctx, effs);
    journal.iter().any(|m| {
        matches!(m, Mutation::Redirect { target, .. } if target == "sprite_self" || target == "self")
    })
}

#[derive(Clone)]
struct SameTurnOp {
    reqs: Vec<(J, bool)>,
    kind: &'static str, // "add_power" | "power_mult" | "damage_mult" | "combo_add" | "combo_set" | "combo_mult"
    val: J,
    mode: String,
}

fn is_self_skill_target(t: &str) -> bool {
    matches!(t, "skill_off_0" | "skill_self" | "self_skill")
}

fn cond_name_of(c: &J) -> &str {
    c.get("cond").and_then(|v| v.as_str()).unwrap_or("")
}

fn collect_same_turn(nodes: &[J], reqs: &[(J, bool)], out: &mut Vec<SameTurnOp>) {
    for item in nodes {
        let Some(obj) = item.as_object() else { continue };
        let op = obj.get("op").and_then(|v| v.as_str()).unwrap_or("");
        if op == "when" || obj.contains_key("when") {
            let cond = obj
                .get("when")
                .or_else(|| obj.get("cond"))
                .cloned()
                .unwrap_or(J::Null);
            if cond_name_of(&cond) != "counter_succeeded" {
                let mut r = reqs.to_vec();
                r.push((cond.clone(), true));
                if let Some(then_arr) = obj.get("then").and_then(|v| v.as_array()) {
                    collect_same_turn(then_arr, &r, out);
                }
            }
            if let Some(elif_arr) = obj
                .get("elif")
                .or_else(|| obj.get("else_if"))
                .and_then(|v| v.as_array())
            {
                for branch in elif_arr {
                    let bcond = branch.get("cond").cloned().unwrap_or(J::Null);
                    if cond_name_of(&bcond) == "counter_succeeded" {
                        continue;
                    }
                    let mut r = reqs.to_vec();
                    r.push((bcond, true));
                    if let Some(bthen) = branch.get("then").and_then(|v| v.as_array()) {
                        collect_same_turn(bthen, &r, out);
                    }
                }
            }
            if let Some(else_arr) = obj.get("else").and_then(|v| v.as_array()) {
                let mut r = reqs.to_vec();
                r.push((cond, false));
                collect_same_turn(else_arr, &r, out);
            }
        } else if op == "power_mod" {
            let target = obj.get("target").and_then(|v| v.as_str()).unwrap_or("");
            if !is_self_skill_target(target) {
                continue;
            }
            let attr = obj.get("attr").and_then(|v| v.as_str()).unwrap_or("");
            let mode = obj
                .get("mode")
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
                .unwrap_or("add")
                .to_string();
            let val = obj
                .get("value")
                .filter(|v| !v.is_null())
                .or_else(|| obj.get("delta"))
                .cloned()
                .unwrap_or(J::Null);
            if attr == "power" && mode == "add" {
                out.push(SameTurnOp { reqs: reqs.to_vec(), kind: "add_power", val, mode });
            } else if attr == "combo" || attr == "combo_set" {
                let kind = if mode == "set" { "combo_set" } else { "combo_add" };
                out.push(SameTurnOp { reqs: reqs.to_vec(), kind, val, mode });
            } else if attr == "combo_mult" {
                out.push(SameTurnOp { reqs: reqs.to_vec(), kind: "combo_mult", val, mode });
            }
        } else if op == "mult_mod" {
            let target = obj.get("target").and_then(|v| v.as_str()).unwrap_or("");
            if !is_self_skill_target(target) {
                continue;
            }
            let attr = obj.get("attr").and_then(|v| v.as_str()).unwrap_or("");
            let mode = obj
                .get("mode")
                .and_then(|v| v.as_str())
                .filter(|s| !s.is_empty())
                .unwrap_or("set")
                .to_string();
            let val = obj.get("value").cloned().unwrap_or(J::Null);
            match attr {
                "power_mult" => out.push(SameTurnOp { reqs: reqs.to_vec(), kind: "power_mult", val, mode }),
                "damage_mult" => out.push(SameTurnOp { reqs: reqs.to_vec(), kind: "damage_mult", val, mode }),
                "combo_mult" => out.push(SameTurnOp { reqs: reqs.to_vec(), kind: "combo_mult", val, mode }),
                _ => {}
            }
        }
    }
}

struct SameTurnMods {
    power_add: f64,
    power_mult: f64,
    damage_mult: f64,
    combo_add: i64,
    combo_set: i64,
    combo_mult: f64,
}

fn eval_same_turn_mods(
    state: &BattleState,
    atk_pi: usize,
    atk_si: usize,
    bs: &BattleSkill,
    skill_index: Option<usize>,
    def_pi: usize,
    def_si: usize,
) -> Option<SameTurnMods> {
    let base = bs.effective_base();
    let mut ops: Vec<SameTurnOp> = Vec::new();
    collect_same_turn(&base.effects, &[], &mut ops);

    // 收集 choices 分支里的同回合修正
    let mut choice_items: Vec<(Option<J>, Vec<SameTurnOp>)> = Vec::new();
    for c in &base.choices {
        let mut bops = Vec::new();
        if let Some(arr) = c.get("effects").and_then(|v| v.as_array()) {
            collect_same_turn(arr, &[], &mut bops);
        }
        let raw_cond = c.get("cond").filter(|v| !v.is_null()).cloned();
        choice_items.push((raw_cond, bops));
    }
    let has_choice_ops = choice_items.iter().any(|(_, b)| !b.is_empty());

    if ops.is_empty() && !has_choice_ops {
        return None;
    }

    let need_ctx = has_choice_ops
        || ops.iter().any(|o| !o.reqs.is_empty() || !o.val.is_number());
    let ctx_opt = if need_ctx {
        Some(build_estimate_ctx(state, atk_pi, atk_si, bs, skill_index, def_pi, def_si, true))
    } else {
        None
    };

    if has_choice_ops {
        if let Some(ctx) = ctx_opt.as_ref() {
            let (ref cond0, ref bops0) = choice_items[0];
            let chosen = if let Some(c0) = cond0 {
                if eval_one(ctx, c0).unwrap_or(false) {
                    bops0
                } else {
                    choice_items
                        .iter()
                        .find(|(c, _)| c.is_none())
                        .map(|(_, b)| b)
                        .unwrap_or(bops0)
                }
            } else {
                bops0
            };
            ops.extend(chosen.iter().cloned());
        }
    }

    if ops.is_empty() {
        return None;
    }

    let mut out = SameTurnMods {
        power_add: 0.0,
        power_mult: 1.0,
        damage_mult: 1.0,
        combo_add: 0,
        combo_set: 0,
        combo_mult: 0.0,
    };

    for op in &ops {
        let mut met = true;
        for (cond, expected) in &op.reqs {
            let Some(ctx) = ctx_opt.as_ref() else {
                met = false;
                break;
            };
            if eval_one(ctx, cond).unwrap_or(false) != *expected {
                met = false;
                break;
            }
        }
        if !met {
            continue;
        }
        let resolved_num: Option<f64> = if let Some(n) = op.val.as_f64() {
            Some(n)
        } else if let Some(ctx) = ctx_opt.as_ref() {
            match resolve(ctx, &op.val) {
                Some(Val::I(i)) => Some(i as f64),
                Some(Val::F(f)) => Some(f),
                Some(Val::B(b)) => Some(if b { 1.0 } else { 0.0 }),
                _ => None,
            }
        } else {
            None
        };
        let Some(v) = resolved_num else { continue };
        match op.kind {
            "add_power" => out.power_add += v,
            "combo_set" => out.combo_set += v as i64,
            "combo_add" => out.combo_add += v as i64,
            "power_mult" => {
                if op.mode == "add" {
                    out.power_mult += v;
                } else {
                    out.power_mult *= v;
                }
            }
            "combo_mult" => {
                if op.mode == "add" {
                    out.combo_mult += v;
                } else if op.mode == "multiply" {
                    out.combo_mult = (1.0 + out.combo_mult) * v - 1.0;
                } else {
                    out.combo_mult = v;
                }
            }
            "damage_mult" => out.damage_mult *= v,
            _ => {}
        }
    }

    Some(out)
}

/// resolver.calc_damage 的完整规则评估版（对齐 backend/sim/resolver.py）。
pub(crate) fn estimate_damage_bs(
    state: &BattleState,
    atk_pi: usize,
    atk_si: usize,
    bs: &BattleSkill,
    skill_index: Option<usize>,
    def_pi: usize,
    def_si: usize,
) -> i64 {
    estimate_damage_bs_ex(state, atk_pi, atk_si, bs, skill_index, def_pi, def_si, true)
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn estimate_damage_bs_ex(
    state: &BattleState,
    atk_pi: usize,
    atk_si: usize,
    bs: &BattleSkill,
    skill_index: Option<usize>,
    def_pi: usize,
    def_si: usize,
    apply_gates: bool,
) -> i64 {
    let attacker = &state.players[atk_pi].team[atk_si];
    let defender = &state.players[def_pi].team[def_si];
    if !bs.is_attack() {
        return 0;
    }
    let atk_team = team_str(atk_pi);

    if apply_gates {
        // 1. 蓄力门控：未蓄力的蓄力技本回合 0 伤
        if would_charge(bs, attacker) {
            return 0;
        }
        // 2. redirect 到自己：对敌方估伤为 0
        if would_redirect_to_self(state, atk_pi, atk_si, bs, skill_index, def_pi, def_si) {
            return 0;
        }
        // 3. 付不起能量：估伤 0
        if !can_pay_skill(state, atk_team, atk_si, bs, skill_index) {
            return 0;
        }
    }

    // get_atk_def_keys
    let st = bs.skill_type();
    let (atk_key, def_key) = match st.as_str() {
        "物攻" => ("atk", "def"),
        "魔攻" => ("sp_atk", "sp_def"),
        "动态攻击" => {
            if attacker.effective_stat("atk") >= attacker.effective_stat("sp_atk") {
                ("atk", "def")
            } else {
                ("sp_atk", "sp_def")
            }
        }
        _ => return 0,
    };
    let atk_base = attacker.initial_stats.get(atk_key).copied().unwrap_or(0);
    let def_base = defender.initial_stats.get(def_key).copied().unwrap_or(0);
    if atk_base <= 0 || def_base <= 0 {
        return 0;
    }
    let atk_steps = attacker.sum_steps(atk_key);
    let def_steps = defender.sum_steps(def_key);
    let atk_stage = atk_steps as f64 / 10.0;
    let def_stage = def_steps as f64 / 10.0;

    // 技能级 / 精灵级倍率 + 印记威力倍率
    let mut mark_pm = 0.0f64;
    let mut additive_power = 0i64;
    if let Some(marks) = state.globals.mark_effects.get(atk_team) {
        for mk in marks {
            if mk.is_positive() && mk.power_bonus != 0 {
                if mk.condition != "is_attack" || bs.is_attack() {
                    additive_power += mk.power_bonus * mk.stacks;
                }
            }
            if mk.power_mult != 0.0 {
                let cond = mk.condition.as_str();
                if cond.is_empty() || (cond == "is_attack" && bs.is_attack()) {
                    mark_pm += mk.power_mult * mk.stacks as f64;
                }
            }
        }
    }

    let skill_pm = bs.modifiers.get("power_mult").copied().unwrap_or(1.0);
    let skill_pm = if skill_pm == 0.0 { 1.0 } else { skill_pm };
    let power_mult = 1.0
        + (attacker.modifier("power_mult", 1.0) - 1.0)
        + (skill_pm - 1.0)
        + mark_pm;

    let skill_dm = bs.modifiers.get("damage_mult").copied().unwrap_or(1.0);
    let skill_dm = if skill_dm == 0.0 { 1.0 } else { skill_dm };
    let damage_mult = 1.0
        + (attacker.modifier("damage_mult", 1.0) - 1.0)
        + (skill_dm - 1.0);

    let damage_reduction = defender.modifier("damage_reduction", 0.0).max(0.0);

    let elem = bs.element();
    let def_elems = defender.species.elements();
    let type_mult = if elem.is_empty() || def_elems.is_empty() {
        1.0
    } else {
        statics::element_mult(&elem, &def_elems)
    };
    let attrs = attacker.species.elements();
    let stab = if !elem.is_empty() && attrs.iter().any(|a| a == &elem) { 1.25 } else { 1.0 };
    let weather_mult = if crate::cond::normalize_weather(&state.globals.weather) == "rain"
        && elem.contains('水')
    {
        1.75
    } else {
        1.0
    };

    let mark_bonus = mark_bonus_of(state, atk_team, false);

    // combo_base_count(bs, attacker)
    let mut hits = {
        let base_combo = bs.combo();
        if bs.combo_keyword() {
            let cm = attacker.modifiers.get("combo").copied().unwrap_or(0.0) as i64;
            let cs = attacker.modifiers.get("combo_set").copied().unwrap_or(0.0) as i64;
            if cs > 0 { cs.max(1) } else { (base_combo + cm).max(1) }
        } else {
            base_combo.max(1)
        }
    };

    let mut damage = calc_damage(
        bs.power(),
        atk_base,
        def_base,
        atk_stage,
        def_stage,
        stab,
        type_mult,
        weather_mult,
        damage_reduction,
        power_mult,
        1.0,
        additive_power,
        damage_mult,
        1,
        mark_bonus,
    );

    // 同回合修正（effects + choices 分支 0）
    let mut combo_mult = 0.0f64;
    if let Some(st_mods) = eval_same_turn_mods(state, atk_pi, atk_si, bs, skill_index, def_pi, def_si) {
        let mut st_pm = st_mods.power_mult;
        if st_mods.power_add > 0.0 && bs.power() > 0 {
            st_pm *= (bs.power() as f64 + st_mods.power_add) / bs.power() as f64;
        }
        if st_pm != 1.0 || st_mods.damage_mult != 1.0 {
            let d = py_round(damage as f64 * st_pm * st_mods.damage_mult);
            damage = if d > 0 { d.max(1) } else { 0 };
        }
        if st_mods.combo_set > 0 {
            hits = (st_mods.combo_set + st_mods.combo_add).max(1);
        } else if st_mods.combo_add != 0 {
            hits = (hits + st_mods.combo_add).max(1);
        }
        combo_mult = st_mods.combo_mult;
    }

    if bs.combo_keyword() {
        combo_mult += attacker.modifiers.get("combo_mult").copied().unwrap_or(0.0);
    }
    if combo_mult > 0.0 {
        hits = py_round(hits as f64 * (1.0 + combo_mult)).max(1);
    }

    damage * hits
}

fn estimate_damage(
    state: &BattleState,
    atk_pi: usize,
    atk_si: usize,
    skill_i: usize,
    pass_skill_index: bool,
    def_pi: usize,
    def_si: usize,
) -> i64 {
    let Some(bs) = state.players[atk_pi].team[atk_si].skills.get(skill_i) else {
        return 0;
    };
    let idx_opt = if pass_skill_index { Some(skill_i) } else { None };
    estimate_damage_bs(state, atk_pi, atk_si, bs, idx_opt, def_pi, def_si)
}

// 印记伤害倍率 bonus（mark_damage_mult - 1.0）
fn mark_bonus_of(state: &BattleState, team: &str, is_first: bool) -> f64 {
    let mut mult = 1.0f64;
    if let Some(marks) = state.globals.mark_effects.get(team) {
        for mk in marks {
            if mk.damage_mult == 0.0 {
                continue;
            }
            let cond = mk.condition.as_str();
            if cond.is_empty()
                || (cond == "is_first" && is_first)
                || (cond == "not_first" && !is_first)
            {
                mult += mk.damage_mult * mk.stacks as f64;
            }
        }
    }
    mult - 1.0
}

// ── item_policy.py 对齐 ──

fn item_usable(state: &BattleState, team: &str) -> bool {
    let p = &state.players[pi(team)];
    let Some(item) = &p.item else { return false };
    if !item.can_use(state.turn) {
        return false;
    }
    let s = p.active();
    if s.is_fainted() {
        return false;
    }
    match item.name.as_str() {
        "进化之力" => s.bloodline == "首领" && s.leader_form.is_some(),
        "愿力" => {
            ELEMENTAL_BLOODLINES.contains(&s.bloodline.as_str())
                && !s.skills.is_empty()
        }
        "光合治愈" => true,
        _ => false,
    }
}

fn bloodline_skill_of(sprite: &crate::battle_state::Sprite) -> Option<BattleSkill> {
    if !ELEMENTAL_BLOODLINES.contains(&sprite.bloodline.as_str()) {
        return None;
    }
    Some(crate::turn::build_wish_impact_skill(&sprite.bloodline))
}

fn should_use_photosynthesis(state: &BattleState, team: &str) -> bool {
    let p_idx = pi(team);
    let p = &state.players[p_idx];
    let Some(item) = &p.item else { return false };
    if item.name != "光合治愈" || !item_usable(state, team) {
        return false;
    }
    let s = p.active();
    s.max_hp > 0 && (s.current_hp as f64 / s.max_hp as f64) <= 0.75
}

fn should_evolve(state: &BattleState, team: &str) -> bool {
    let s = state.players[pi(team)].active();
    s.bloodline == "首领" && item_usable(state, team)
}

fn should_use_wish(state: &BattleState, team: &str) -> bool {
    let p_idx = pi(team);
    let opp_pi = 1 - p_idx;
    let p = &state.players[p_idx];
    let Some(item) = &p.item else { return false };
    if item.name != "愿力" || !item_usable(state, team) {
        return false;
    }
    let ai = p.active_index;
    let s = &p.team[ai];
    let opp_ai = state.players[opp_pi].active_index;
    let opp = &state.players[opp_pi].team[opp_ai];

    let Some(wish) = bloodline_skill_of(s) else { return false };
    if !wish.is_attack() || wish.energy_cost() > s.energy {
        return false;
    }
    let wish_dmg = estimate_damage_bs(state, p_idx, ai, &wish, None, opp_pi, opp_ai);
    if opp.current_hp > 0 && wish_dmg >= opp.current_hp {
        return true;
    }
    let mut best_atk = 0i64;
    for (i, sk) in s.skills.iter().enumerate() {
        if !sk.is_attack() || sk.cooldown > 0 || sk.sealed {
            continue;
        }
        if sk.energy_cost() > s.energy {
            continue;
        }
        let d = estimate_damage(state, p_idx, ai, i, false, opp_pi, opp_ai);
        if d > best_atk {
            best_atk = d;
        }
    }
    wish_dmg > best_atk
}

impl RuleAgent {
    pub fn new(team: &'static str) -> Self {
        RuleAgent {
            team,
            switches: SwitchStreak::new(),
        }
    }

    fn opp_pi(&self) -> usize {
        if self.team == "A" { 1 } else { 0 }
    }

    pub fn choose_lead(&self, state: &BattleState) -> usize {
        let p = &state.players[pi(self.team)];
        let opp_pi = self.opp_pi();
        let opp_ai = state.players[opp_pi].active_index;
        let mut best_idx = 0usize;
        let mut best_score = -1.0f64;
        for (i, sprite) in p.team.iter().enumerate() {
            if sprite.is_fainted() {
                continue;
            }
            let mut max_dmg = 0i64;
            for sk_i in 0..sprite.skills.len() {
                let dmg = estimate_damage(state, pi(self.team), i, sk_i, false, opp_pi, opp_ai);
                max_dmg = max_dmg.max(dmg);
            }
            let score = max_dmg as f64 + sprite.current_hp as f64 * 0.05;
            if score > best_score {
                best_score = score;
                best_idx = i;
            }
        }
        best_idx
    }

    pub fn choose_replacement(&self, state: &BattleState) -> i64 {
        let p = &state.players[pi(self.team)];
        let opp_pi = self.opp_pi();
        let alive: Vec<usize> = p
            .team
            .iter()
            .enumerate()
            .filter(|(i, s)| !s.is_fainted() && *i != p.active_index)
            .map(|(i, _)| i)
            .collect();
        let mut best_idx = -1i64;
        let mut best_score = -1.0f64;
        let opp_ai = state.players[opp_pi].active_index;
        for &idx in &alive {
            let sprite = &p.team[idx];
            let mut max_dmg = 0i64;
            for sk_i in 0..sprite.skills.len() {
                let dmg = estimate_damage(state, pi(self.team), idx, sk_i, false, opp_pi, opp_ai);
                max_dmg = max_dmg.max(dmg);
            }
            let score = max_dmg as f64 + sprite.current_hp as f64 * 0.1;
            if score > best_score {
                best_score = score;
                best_idx = idx as i64;
            }
        }
        if best_idx < 0 && !alive.is_empty() {
            return alive[0] as i64;
        }
        best_idx
    }

    pub fn choose_action(&self, state: &BattleState) -> Action {
        let forced = state.players[pi(self.team)].active().is_fainted();
        let action = self.decide(state);
        self.switches.note(state.turn, action.kind, forced);
        action
    }

    fn decide(&self, state: &BattleState) -> Action {
        let p = &state.players[pi(self.team)];
        let s = p.active();
        let may_switch = !self.switches.blocked(MAX_CONSECUTIVE_SWITCHES);

        // 已力竭 → 强制换宠
        if s.is_fainted() {
            return match p.find_replacement() {
                Some(r) => Action { kind: "switch", skill_index: None, switch_index: Some(r), branch: None },
                None => Action { kind: "gather", skill_index: None, switch_index: None, branch: None },
            };
        }

        // 道具·进化之力（不消耗回合，能变就变）
        if let Some(item) = &p.item {
            if item.can_use(state.turn)
                && item.name == "进化之力"
                && should_evolve(state, self.team)
            {
                return Action { kind: "item", skill_index: None, switch_index: None, branch: None };
            }
        }

        // 低 HP → 可能换宠
        let hp_ratio = if s.max_hp > 0 { s.current_hp as f64 / s.max_hp as f64 } else { 0.0 };
        if may_switch && hp_ratio < SWITCH_HP_THRESHOLD {
            if let Some(r) = p.find_replacement() {
                return Action { kind: "switch", skill_index: None, switch_index: Some(r), branch: None };
            }
        }

        // 低能量 → 聚能（蓄力中除外）
        let has_charging = s.charging;
        if s.energy <= GATHER_ENERGY_THRESHOLD && !has_charging {
            return Action { kind: "gather", skill_index: None, switch_index: None, branch: None };
        }

        // 蓄力中：强制释放蓄力技能（游弋/嫉妒 可任选）
        if has_charging {
            let free_charge = matches!(s.species.ability.as_str(), "游弋" | "嫉妒");
            let charged_idx = s.charged_skill_ref.and_then(|sid| {
                s.skills.iter().position(|bs| bs.skill_id == sid)
            }).filter(|&i| {
                let bs = &s.skills[i];
                !(bs.sealed || bs.replaced_by.is_some() || bs.is_temporary)
            });
            if free_charge && charged_idx.is_none() {
                // fall through to normal skill selection
            } else if let Some(i) = charged_idx {
                return Action { kind: "skill", skill_index: Some(i), switch_index: None, branch: None };
            } else if may_switch {
                return match p.find_replacement() {
                    Some(r) => Action { kind: "switch", skill_index: None, switch_index: Some(r), branch: None },
                    None => Action { kind: "gather", skill_index: None, switch_index: None, branch: None },
                };
            }
        }

        // 道具·愿力 / 光合治愈（放在换宠/聚能/蓄力之后）
        if let Some(item) = &p.item {
            if item.can_use(state.turn)
                && (should_use_wish(state, self.team)
                    || should_use_photosynthesis(state, self.team))
            {
                return Action { kind: "item", skill_index: None, switch_index: None, branch: None };
            }
        }

        let opp_pi = self.opp_pi();
        let opp_si = state.players[opp_pi].active_index;

        // 评分所有技能
        let mut best_idx: i64 = -1;
        let mut best_score = -1.0f64;
        for (i, skill) in s.skills.iter().enumerate() {
            if skill.cooldown > 0 || skill.sealed {
                continue;
            }
            if skill.energy_cost() > s.energy {
                continue;
            }
            let score = if skill.is_attack() {
                let dmg = estimate_damage(state, pi(self.team), p.active_index, i, true, opp_pi, opp_si);
                dmg as f64 * AGGRESSION
            } else {
                0.0
            };
            if score > best_score {
                best_score = score;
                best_idx = i as i64;
            }
        }

        if best_idx >= 0 {
            return Action { kind: "skill", skill_index: Some(best_idx as usize), switch_index: None, branch: None };
        }

        if s.energy < 10 {
            return Action { kind: "gather", skill_index: None, switch_index: None, branch: None };
        }
        if may_switch {
            if let Some(r) = p.find_replacement() {
                return Action { kind: "switch", skill_index: None, switch_index: Some(r), branch: None };
            }
        }
        Action { kind: "gather", skill_index: None, switch_index: None, branch: None }
    }
}
