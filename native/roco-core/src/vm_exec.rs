//! vm_exec — 效果解释器（移植自 backend/vm/executor.py + compiler/passes/
//! skill_parse.py 默认值 + backend/vm/ops/* 全部处理器）。
//!
//! Rust 直接解释原始 JSON 效果树；解析失败的效果静默丢弃——对应 Python
//! 编译期 SkillParsePass.process 的逐条 try/except（主技能路径用预编译
//! 效果，坏效果在加载期即被丢弃）。
//!
//! 语义规则：一律走「编译后 typed 路径」——op_xxx 内部的 dict 分支默认值
//! 是死代码（如 tick/interrupt/lock 的 sprite_opp、weather 的 turns=5）。

use crate::cond::eval_one;
use crate::damage::calc_damage;
use crate::journal::Mutation;
use crate::resolve::{resolve, Val};
use crate::vm_ctx::Ctx;
use serde_json::Value as J;

#[path = "vm_exec/combat_ops.rs"]
mod combat_ops;
#[path = "vm_exec/field_ops.rs"]
mod field_ops;
use self::combat_ops::*;
use self::field_ops::*;


// ── 排序（vm/sort.py）──

const PHASES: [(&str, i32); 6] = [
    ("cost", 0),
    ("power", 1),
    ("mult", 2),
    ("result", 3),
    ("counter", 4),
    ("turn_end", 5),
];
const DEFAULT_PHASE: i32 = 3;

pub(super) fn phase_of(effect: &J) -> i32 {
    let feeds = effect.get("feeds").and_then(|x| x.as_str()).unwrap_or("");
    if !feeds.is_empty() {
        if let Some((_, p)) = PHASES.iter().find(|(k, _)| *k == feeds) {
            return *p;
        }
    }
    let needs = effect.get("needs").and_then(|x| x.as_str()).unwrap_or("");
    if !needs.is_empty() {
        if let Some((_, p)) = PHASES.iter().find(|(k, _)| *k == needs) {
            return *p;
        }
    }
    DEFAULT_PHASE
}

pub(super) fn priority_of(effect: &J) -> i64 {
    match effect.get("priority") {
        Some(J::Number(n)) => n.as_i64().unwrap_or(0),
        _ => 0,
    }
}

/// 相位升序 → priority 降序 → 原序稳定。返回排序后的索引序列。
pub fn sort_effects(effects: &[J]) -> Vec<usize> {
    let mut tagged: Vec<(usize, i32, i64)> = (0..effects.len())
        .map(|i| (i, phase_of(&effects[i]), -priority_of(&effects[i])))
        .collect();
    tagged.sort_by(|a, b| a.1.cmp(&b.1).then(a.2.cmp(&b.2)).then(a.0.cmp(&b.0)));
    tagged.into_iter().map(|(i, _, _)| i).collect()
}

// ── 数值提取（Python int()/float() 语义）──

pub(super) fn val_i(v: Val) -> Option<i64> {
    match v {
        Val::I(i) => Some(i),
        Val::F(f) => Some(f.trunc() as i64),
        Val::B(b) => Some(if b { 1 } else { 0 }),
        _ => None,
    }
}

pub(super) fn val_f(v: Val) -> Option<f64> {
    match v {
        Val::I(i) => Some(i as f64),
        Val::F(f) => Some(f),
        Val::B(b) => Some(if b { 1.0 } else { 0.0 }),
        _ => None,
    }
}

pub(super) fn get_i(effect: &J, key: &str, default: i64) -> Option<i64> {
    match effect.get(key) {
        None | Some(J::Null) => Some(default),
        Some(v) => val_i(crate::resolve::scalar_of(v)?),
    }
}

pub(super) fn get_f(effect: &J, key: &str, default: f64) -> Option<f64> {
    match effect.get(key) {
        None | Some(J::Null) => Some(default),
        Some(v) => val_f(crate::resolve::scalar_of(v)?),
    }
}

pub(super) fn get_bool(effect: &J, key: &str, default: bool) -> Option<bool> {
    match effect.get(key) {
        None | Some(J::Null) => Some(default),
        Some(J::Bool(b)) => Some(*b),
        Some(v) => val_i(crate::resolve::scalar_of(v)?).map(|i| i != 0),
    }
}

pub(super) fn get_str<'a>(effect: &'a J, key: &str, default: &'a str) -> Option<&'a str> {
    match effect.get(key) {
        None | Some(J::Null) => Some(default),
        Some(J::String(s)) => Some(s.as_str()),
        Some(_) => None,
    }
}

pub(super) fn get_str_opt(effect: &J, key: &str) -> Option<Option<String>> {
    Some(match effect.get(key) {
        None | Some(J::Null) => None,
        Some(J::String(s)) => Some(s.clone()),
        Some(_) => return None,
    })
}

pub(super) fn per_hit_repeat(mut ms: Vec<Mutation>, per_hit: bool, combo: i64) -> Vec<Mutation> {
    let combo = combo.max(1).min(256);
    if per_hit && combo > 1 && !ms.is_empty() {
        let base = ms.clone();
        for _ in 1..combo {
            ms.extend(base.clone());
        }
    }
    ms
}

/// 直改效果 dict（trait JSON 非 observer 部分）→ ModifierInjection。
/// 支持 power_mod / mult_mod / flag_set / stat_stage 的常用键。
pub fn parse_direct_mod(d: &J, default_source: &str) -> Option<Mutation> {
    let obj = d.as_object()?;
    let op = obj.get("op").and_then(|x| x.as_str())?;
    let target = obj
        .get("target")
        .and_then(|x| x.as_str())
        .unwrap_or("sprite_self")
        .to_string();
    let scope = obj
        .get("scope")
        .and_then(|x| x.as_str())
        .unwrap_or("battlefield")
        .to_string();
    let source = obj
        .get("source")
        .and_then(|x| x.as_str())
        .map(String::from)
        .unwrap_or_else(|| default_source.to_string());
    let num = |k: &str| -> Option<f64> {
        obj.get(k).and_then(|x| x.as_f64())
    };
    let (stat, value, mode) = match op {
        "power_mod" => (
            obj.get("attr").and_then(|x| x.as_str())?.to_string(),
            num("delta").or_else(|| num("value")).unwrap_or(0.0),
            obj.get("mode").and_then(|x| x.as_str()).unwrap_or("add").to_string(),
        ),
        "mult_mod" => (
            obj.get("attr").and_then(|x| x.as_str())?.to_string(),
            num("value").unwrap_or(1.0),
            obj.get("mode").and_then(|x| x.as_str()).unwrap_or("set").to_string(),
        ),
        "flag_set" => (
            obj.get("flag").and_then(|x| x.as_str())?.to_string(),
            num("value").unwrap_or(1.0),
            "set".to_string(),
        ),
        "stat_stage" => (
            obj.get("stat").and_then(|x| x.as_str())?.to_string(),
            num("steps").unwrap_or(0.0),
            "add".to_string(),
        ),
        _ => return None,
    };
    Some(Mutation::ModifierInjection {
        target,
        stat,
        value: crate::resolve::Val::F(value),
        scope,
        mode,
        name: obj.get("name").and_then(|x| x.as_str()).map(String::from),
        source: Some(source),
        element: obj.get("element").and_then(|x| x.as_str()).map(String::from),
        per_element: obj.get("per_element").and_then(|x| x.as_i64()),
        on_next: obj.get("on_next").and_then(|x| x.as_bool()).unwrap_or(false),
        if_type: obj.get("if_type").and_then(|x| x.as_str()).map(String::from),
        skill_filter: obj.get("skill_filter").and_then(|x| x.as_str()).map(String::from),
        skill_where: obj.get("skill_where").cloned(),
        ttl: obj.get("ttl").and_then(|x| x.as_i64()).unwrap_or(0),
        then: None,
    })
}

// ── 主入口 ──

/// execute：排序 + 顺序执行（executor.execute，sort=True）。
pub fn execute(ctx: &Ctx, effects: &[J]) -> Vec<Mutation> {
    execute_with_skill_header(ctx, effects, None)
}

/// InjectHitPass：按技能头部补隐含 HitOp（攻击类型 + power>0 + 无顶层 hit）。
/// py 的隐式 hit 在【编译期】并入 vm_effects——burst 登记/skill_history
/// 存的都是带 hit 的列表；rust 主执行与登记必须共用此函数。
pub fn augment_with_header(effects: &[J], skill: Option<&J>) -> Vec<J> {
    let Some(sk) = skill else { return effects.to_vec() };
    let skill_type = sk.get("skill_type").and_then(|x| x.as_str()).unwrap_or("");
    let power = sk.get("power").and_then(|x| x.as_i64()).unwrap_or(0);
    let top_hit = effects
        .iter()
        .any(|e| e.get("op").and_then(|x| x.as_str()) == Some("hit"));
    if matches!(skill_type, "物攻" | "魔攻" | "动态攻击") && power > 0 && !top_hit {
        let combo = sk.get("combo").and_then(|x| x.as_i64()).unwrap_or(1);
        let mut v = effects.to_vec();
        let mut hit = serde_json::Map::new();
        hit.insert("op".into(), J::String("hit".into()));
        // 对齐 Python InjectHitPass：隐含 HitOp 的威力走 Query("power_self")（含技能级修正 & 重放时取当前技能威力）
        hit.insert("power".into(), serde_json::json!({"q": "power_base", "of": "skill_off_0"}));
        hit.insert("type".into(), J::String(skill_type.to_string()));
        if let Some(el) = sk.get("element") {
            hit.insert("element".into(), el.clone());
        }
        hit.insert("combo".into(), J::from(combo));
        v.push(J::Object(hit));
        v
    } else {
        effects.to_vec()
    }
}

/// execute_with_skill_header：镜像 InjectHitPass —— 攻击类型 + power>0 +
/// 无顶层 hit → 末尾追加隐含 HitOp（skill JSON 为头部上下文）。
pub fn execute_with_skill_header(ctx: &Ctx, effects: &[J], skill: Option<&J>) -> Vec<Mutation> {
    let owned = augment_with_header(effects, skill);
    let effects: &[J] = &owned;
    let mut journal = Vec::new();
    for i in sort_effects(effects) {
        if let Some(ms) = process_one(ctx, &effects[i]) {
            journal.extend(ms);
        }
    }
    journal
}

/// 不排序直接执行（executor.process_effects）。
pub fn process_effects(ctx: &Ctx, effects: &[J]) -> Vec<Mutation> {
    let mut journal = Vec::new();
    for e in effects {
        if let Some(ms) = process_one(ctx, e) {
            journal.extend(ms);
        }
    }
    journal
}

/// process_one：单效果。None = 解析失败/静默丢弃。
pub fn process_one(ctx: &Ctx, effect: &J) -> Option<Vec<Mutation>> {
    effect.as_object()?;
    if effect.get("when").is_some() && effect.get("op").is_none() {
        let cond = effect.get("when")?;
        if cond.is_object() && cond.get("cond").is_none() {
            return None; // legacy 死触发格式
        }
        return process_when_block(ctx, effect);
    }
    // 兼容缺 op 的 hit（如 指指点点：有 skill_type+power 无 op）
    if effect.get("op").is_none() {
        if effect.get("skill_type").is_some() && effect.get("power").is_some() {
            let mut e2 = effect.clone();
            e2["op"] = J::String("hit".into());
            let ty = effect.get("skill_type").and_then(|x| x.as_str()).unwrap_or("物攻");
            e2["type"] = J::String(ty.into());
            return op_hit(ctx, &e2);
        }
        return None; // 无 op/when → 解析失败丢弃
    }
    let op = get_str(effect, "op", "")?;
    match op {
        "when" | "branch" => process_when_block(ctx, effect),
        "mod" => op_mod(ctx, effect),
        "stat_stage" => op_stat_stage(ctx, effect),
        "stat_random" => op_stat_random(ctx, effect),
        "stat_convert" => op_stat_convert(ctx, effect),
        "power_mod" => op_power_mod(ctx, effect),
        "mult_mod" => op_mult_mod(ctx, effect),
        "flag_set" => op_flag_set(ctx, effect),
        "heal" => op_heal(ctx, effect),
        "energize" => op_energize(ctx, effect),
        "revive" => op_revive(ctx, effect),
        "devotion" => op_devotion(ctx, effect),
        "hit" => op_hit(ctx, effect),
        "mark" => op_mark(ctx, effect),
        "abnormal" => op_abnormal(ctx, effect),
        "weather" => op_weather(ctx, effect),
        "replace_skill" => op_replace_skill(ctx, effect),
        "dispel" => op_dispel(ctx, effect),
        "steal" => op_steal(ctx, effect),
        "tick" => op_tick(ctx, effect),
        "double" => op_double(ctx, effect),
        "starfall_trigger" => op_starfall_trigger(ctx, effect),
        "skill_rotate" => op_skill_rotate(ctx, effect),
        "effect_delta" => op_effect_delta(ctx, effect),
        "charge" => op_charge(ctx, effect),
        "escape" => op_escape(ctx, effect),
        "return" => op_return(ctx, effect),
        "lock" => op_lock(ctx, effect),
        "interrupt" => op_interrupt(ctx, effect),
        "exchange" => op_exchange(ctx, effect),
        "reset" => op_reset(ctx, effect),
        "redirect" => op_redirect(ctx, effect),
        "replay" => op_replay(ctx, effect),
        "replay_branch" => op_replay_branch(ctx, effect),
        "borrow" => op_borrow(ctx, effect),
        "count" => op_count(ctx, effect),
        "observer" => op_observer(ctx, effect),
        "aura" => op_aura(ctx, effect),
        "element_convert" => op_element_convert(ctx, effect),
        "morph" => op_morph(ctx, effect),
        "grant_choice" => op_grant_choice(ctx, effect),
        "counter" => op_counter(ctx, effect),
        "team_counter_write" | "team_counter" => op_team_counter_write(ctx, effect),
        "lives" | "lives_change" => op_lives_change(ctx, effect),
        "level_change" => op_level_change(ctx, effect),
        "dice_roll" => op_dice_roll(ctx, effect),
        "defer" | "schedule" => op_schedule(ctx, effect),
        "inherit" => op_inherit_effects(ctx, effect),
        "transform" => op_transform(ctx, effect),
        "trait_interaction" => op_trait_interaction(ctx, effect),
        "gain_skills" => op_gain_skills(ctx, effect),
        "burst_grant" => op_burst_grant(ctx, effect),
        _ => None,
    }
}

/// WhenBlock 递归。
pub(super) fn process_when_block(ctx: &Ctx, effect: &J) -> Option<Vec<Mutation>> {
    let cond = effect.get("when").or_else(|| effect.get("cond"))?;
    match eval_one(ctx, cond) {
        Ok(true) => process_list(ctx, effect.get("then")),
        Ok(false) => {
            if let Some(branches) = effect
                .get("elif")
                .or_else(|| effect.get("else_if"))
                .and_then(|x| x.as_array())
            {
                for branch in branches {
                    let bcond = branch.get("cond").or_else(|| branch.get("when"));
                    let hit = match bcond {
                        Some(c) => eval_one(ctx, c).ok()?,
                        None => false,
                    };
                    if hit {
                        return process_list(ctx, branch.get("then"));
                    }
                }
            }
            process_list(ctx, effect.get("else"))
        }
        Err(()) => None,
    }
}

pub(super) fn process_list(ctx: &Ctx, effects: Option<&J>) -> Option<Vec<Mutation>> {
    let arr = effects.and_then(|x| x.as_array())?;
    let mut out = Vec::new();
    for e in arr {
        out.extend(process_one(ctx, e)?);
    }
    Some(out)
}
