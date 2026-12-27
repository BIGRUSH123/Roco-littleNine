//! vm_exec::field_ops ? ???????????????????? VM ???

use super::*;
use crate::cond;
use crate::journal::{IrPayload, Mutation};
use crate::resolve::{self, Val};
use crate::vm_ctx::Ctx;
use serde_json::{json, Value as J};

/// mark：apply/dispel/steal/convert。
pub(super) fn op_mark(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let target = get_str(e, "target", "sprite_self")?;
    let action = get_str(e, "action", "apply")?.to_string();
    let delta = if let Some(v) = e.get("value").filter(|v| !v.is_null()) {
        val_i(resolve(ctx, v)?)?
    } else if let Some(s) = e.get("stacks").filter(|v| !v.is_null()) {
        val_i(resolve(ctx, s)?)?
    } else {
        1
    };
    let mut team = if target == "team_both" {
        "both"
    } else if matches!(target, "team_own" | "own_team" | "sprite_self") {
        "own"
    } else {
        "opp"
    };
    let explicit = get_str(e, "target_team", "")?;
    if !explicit.is_empty() {
        team = if matches!(explicit, "own" | "own_team" | "team_own") {
            "own"
        } else {
            "opp"
        };
    }
    let ms = vec![Mutation::MarkChange {
        target_team: team.to_string(),
        name: get_str(e, "name", "")?.to_string(),
        delta,
        action,
        ratio: get_f(e, "ratio", 1.0)?,
        source_abnormal: get_str_opt(e, "source_abnormal")?,
    }];
    Some(per_hit_repeat(ms, true, ctx.combo_self))
}

/// abnormal：施加异常层数。
pub(super) fn op_abnormal(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let target = get_str(e, "target", "sprite_self")?.to_string();
    let name = get_str(e, "name", "")?.to_string();
    let delta = if let Some(v) = e.get("value").filter(|v| !v.is_null()) {
        val_i(resolve(ctx, v)?)?
    } else if let Some(sv) = e.get("stacks").filter(|v| !v.is_null()) {
        if (sv.is_object() && sv.get("q").is_some())
            || (sv.is_string() && sv.as_str().unwrap_or("").starts_with('='))
        {
            val_i(resolve(ctx, sv)?)?
        } else if let Some(s) = sv.as_str() {
            s.parse::<i64>().ok()?
        } else {
            get_i(e, "stacks", 1)?
        }
    } else {
        1
    };
    let scope = get_str(e, "scope", "battlefield")?.to_string();
    let ms = vec![Mutation::AbnormalChange {
        target,
        name,
        delta,
        scope,
    }];
    Some(per_hit_repeat(ms, true, ctx.combo_self))
}

pub(super) fn op_weather(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let _ = ctx;
    Some(vec![Mutation::WeatherSet {
        weather: get_str(e, "weather", "")?.to_string(),
        turns: get_i(e, "turns", 8)?,
        extend: get_bool(e, "extend", false)?,
    }])
}

pub(super) fn op_dispel(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let _ = ctx;
    Some(vec![Mutation::Dispel {
        target: get_str(e, "target", "sprite_self")?.to_string(),
        what: get_str(e, "what", "")?.to_string(),
        name: get_str_opt(e, "name")?,
        limit: match e.get("limit").filter(|v| !v.is_null()) {
            None => None,
            Some(v) => Some(val_i(crate::resolve::scalar_of(v)?)?),
        },
        type_limit: match e.get("type_limit").filter(|v| !v.is_null()) {
            None => None,
            Some(v) => Some(val_i(crate::resolve::scalar_of(v)?)?),
        },
        source: None,
    }])
}

pub(super) fn op_steal(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let _ = ctx;
    Some(vec![Mutation::Steal {
        from_target: get_str(e, "target", "sprite_self")?.to_string(),
        what: get_str(e, "what", "")?.to_string(),
        name: get_str_opt(e, "name")?,
        amount: Some(get_i(e, "amount", 0)?),
        action: get_str(e, "action", "steal")?.to_string(),
    }])
}

pub(super) fn op_tick(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let _ = ctx;
    Some(vec![Mutation::Tick {
        target: get_str(e, "target", "sprite_self")?.to_string(),
        abnormal_name: get_str(e, "name", "")?.to_string(),
    }])
}

pub(super) fn op_double(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let _ = ctx;
    Some(vec![Mutation::Double {
        target: get_str(e, "target", "sprite_self")?.to_string(),
        what: get_str(e, "what", "")?.to_string(),
        name: get_str_opt(e, "name")?,
    }])
}

pub(super) fn op_effect_delta(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let _ = ctx;
    Some(vec![Mutation::EffectDelta {
        target: get_str(e, "target", "sprite_opp")?.to_string(),
        what: get_str(e, "what", "negative")?.to_string(),
        delta: get_i(e, "delta", 1)?,
    }])
}

pub(super) fn op_charge(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let _ = ctx;
    Some(vec![Mutation::Charge {
        target: get_str(e, "target", "sprite_self")?.to_string(),
    }])
}

pub(super) fn op_escape(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let _ = ctx;
    Some(vec![Mutation::Escape {
        target: get_str(e, "target", "sprite_self")?.to_string(),
        inherit: get_bool(e, "inherit", false)?,
        urgent: get_bool(e, "urgent", false)?,
        then: match e.get("then").filter(|v| !v.is_null()) {
            Some(J::Array(a)) => Some(a.clone()),
            _ => None,
        },
    }])
}

pub(super) fn op_return(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let _ = ctx;
    Some(vec![Mutation::Return {
        target: get_str(e, "target", "sprite_self")?.to_string(),
    }])
}

pub(super) fn op_lock(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let _ = ctx;
    Some(vec![Mutation::Lock {
        target: get_str(e, "target", "sprite_self")?.to_string(),
        turns: get_i(e, "turns", 1)?,
    }])
}

pub(super) fn op_interrupt(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let _ = ctx;
    Some(vec![Mutation::Interrupt {
        target: get_str(e, "target", "sprite_self")?.to_string(),
    }])
}

pub(super) fn op_exchange(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let _ = ctx;
    Some(vec![Mutation::Exchange {
        target: get_str(e, "target", "sprite_opp")?.to_string(),
        what: get_str(e, "what", "")?.to_string(),
    }])
}

pub(super) fn op_reset(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let _ = ctx;
    Some(vec![Mutation::Reset {
        target: get_str(e, "target", "skill_off_0")?.to_string(),
        stat: get_str(e, "stat", "")?.to_string(),
    }])
}

pub(super) fn op_redirect(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let _ = ctx;
    Some(vec![Mutation::Redirect {
        target: get_str(e, "target", "sprite_self")?.to_string(),
    }])
}

pub(super) fn op_replay(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let _ = ctx;
    let from_ = match e.get("from").filter(|v| !v.is_null()) {
        Some(J::String(s)) => s.clone(),
        _ => match e.get("from_").filter(|v| !v.is_null()) {
            Some(J::String(s)) => s.clone(),
            _ => String::new(),
        },
    };
    Some(vec![Mutation::Replay {
        from_,
        skill_filter: e.get("skill_filter").filter(|v| !v.is_null()).cloned(),
    }])
}

pub(super) fn op_borrow(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let _ = ctx;
    let from_ = match e.get("from").filter(|v| !v.is_null()) {
        Some(J::String(s)) => s.clone(),
        _ => match e.get("from_").filter(|v| !v.is_null()) {
            Some(J::String(s)) => s.clone(),
            _ => String::new(),
        },
    };
    Some(vec![Mutation::Borrow { from_skill: from_ }])
}

/// count / observer：注册持久计数器。
pub(super) fn op_count_inner(ctx: &Ctx, e: &J, from_observer: bool) -> Option<Vec<Mutation>> {
    let _ = ctx;
    let cond = if from_observer { e.get("cond") } else { e.get("cond").or_else(|| e.get("when")) };
    let (name, threshold, reset_on_fire) = if from_observer {
        let counter = e.get("counter");
        match counter.filter(|c| c.is_object()) {
            Some(c) => (
                c.get("name").and_then(|x| x.as_str()).unwrap_or("").to_string(),
                c.get("threshold").and_then(|x| x.as_i64()).unwrap_or(1),
                c.get("reset").and_then(|x| x.as_bool()).unwrap_or(true),
            ),
            None => (String::new(), 1, true),
        }
    } else {
        (
            get_str(e, "name", "")?.to_string(),
            get_i(e, "threshold", 1)?,
            get_bool(e, "reset_on_fire", true)?,
        )
    };
    let listen = match e.get("listen").filter(|v| !v.is_null()) {
        None => None,
        Some(J::String(s)) => Some(vec![s.clone()]),
        Some(J::Array(a)) => {
            let mut out = Vec::new();
            for item in a {
                out.push(item.as_str()?.to_string());
            }
            Some(out)
        }
        _ => return None,
    };
    let once = e.get("once").and_then(|v| v.as_bool()).unwrap_or(false);
    Some(vec![Mutation::CounterRegister {
        name: Some(name),
        cond: cond.cloned(),
        then: match e.get("then") {
            Some(J::Array(a)) => a.clone(),
            _ => vec![],
        },
        scope: get_str(e, "scope", "persistent")?.to_string(),
        listen,
        once,
        threshold,
        reset_on_fire,
    }])
}

pub(super) fn op_count(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    op_count_inner(ctx, e, false)
}

pub(super) fn op_observer(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    op_count_inner(ctx, e, true)
}

pub(super) fn op_team_counter_write(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let _ = ctx;
    Some(vec![Mutation::TeamCounterDelta {
        target: get_str(e, "target", "own")?.to_string(),
        key: get_str(e, "key", "")?.to_string(),
        delta: get_i(e, "delta", 1)?,
    }])
}

pub(super) fn op_lives_change(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let _ = ctx;
    Some(vec![Mutation::LivesDelta {
        target_team: get_str(e, "target_team", "own")?.to_string(),
        delta: get_i(e, "delta", 1)?,
    }])
}

pub(super) fn op_level_change(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let delta_f = match e.get("delta") {
        Some(v) => val_f(resolve(ctx, v)?)?,
        None => 0.0,
    };
    let delta = crate::damage::py_round(delta_f);
    if delta == 0 {
        return Some(vec![]);
    }
    Some(vec![Mutation::LevelChange {
        target: get_str(e, "target", "sprite_self")?.to_string(),
        delta,
        source: e.get("source").and_then(|x| x.as_str()).map(|s| s.to_string()),
    }])
}

pub(super) fn op_dice_roll(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let _ = ctx;
    let sides = get_i(e, "sides", 6)?.max(1);
    let key = get_str(e, "key", "dice_roll")?.to_string();
    Some(vec![Mutation::DiceRoll {
        target: get_str(e, "target", "sprite_self")?.to_string(),
        sides,
        key,
    }])
}

/// schedule/defer：延迟效果登记（含 freeze）。
pub(super) fn op_schedule(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let turns = match e.get("turns").filter(|v| !v.is_null()) {
        Some(v) => val_i(crate::resolve::scalar_of(v)?)?,
        None => get_i(e, "delay_turns", 1)?,
    };
    let at_raw = e
        .get("at")
        .and_then(|x| x.as_str())
        .or_else(|| e.get("phase").and_then(|x| x.as_str()))
        .unwrap_or("start");
    let at = match at_raw {
        "turn_end" => "end",
        "turn_start" => "start",
        other => other,
    };
    let then = match e.get("then").filter(|v| !v.is_null()) {
        Some(J::Array(a)) => a.clone(),
        _ => match e.get("effects").filter(|v| !v.is_null()) {
            Some(J::Array(a)) => a.clone(),
            _ => vec![],
        },
    };
    let frozen: Vec<J> = then.iter().map(|eff| freeze_one(eff, ctx)).collect();
    Some(vec![Mutation::ScheduleEntry {
        turns,
        at: at.to_string(),
        then: frozen,
    }])
}

/// schedule.py::_freeze_one：冻结键 delta/value/ratio/power/hp_ratio/stacks
/// 的查询/公式为当场 resolve 的字面量；then/effects 递归。
pub(super) fn freeze_one(effect: &J, ctx: &Ctx) -> J {
    if !effect.is_object() {
        return effect.clone();
    }
    let mut out = serde_json::Map::new();
    for (k, v) in effect.as_object().unwrap() {
        if matches!(k.as_str(), "then" | "effects") {
            if let Some(arr) = v.as_array() {
                out.insert(k.clone(), J::Array(arr.iter().map(|x| freeze_one(x, ctx)).collect()));
            } else {
                out.insert(k.clone(), v.clone());
            }
        } else if matches!(k.as_str(), "delta" | "value" | "ratio" | "power" | "hp_ratio" | "stacks") {
            let frozen: Option<J> = match v {
                J::Object(o) if o.contains_key("q") => {
                    resolve(ctx, v).map(|x| val_to_json(&x))
                }
                J::String(s) if s.starts_with('=') => {
                    resolve(ctx, v).map(|x| val_to_json(&x))
                }
                _ => None,
            };
            match frozen {
                Some(j) => {
                    out.insert(k.clone(), j);
                }
                None => {
                    out.insert(k.clone(), v.clone());
                }
            }
        } else {
            out.insert(k.clone(), v.clone());
        }
    }
    J::Object(out)
}

pub(super) fn val_to_json(v: &Val) -> J {
    v.to_json()
}

pub(super) fn op_inherit_effects(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let _ = ctx;
    let effects = match e.get("effects").filter(|v| !v.is_null()) {
        Some(J::Array(a)) => a.clone(),
        _ => vec![],
    };
    Some(vec![Mutation::InheritEffects {
        source_key: get_str(e, "source", "self")?.to_string(),
        target_key: get_str(e, "target", "enemy_new")?.to_string(),
        scope: get_str(e, "scope", "battlefield")?.to_string(),
        via_pending: get_bool(e, "via_pending", false)?,
        effects,
        inherit_stat_effects: get_bool(e, "inherit_stat_effects", false)?,
    }])
}

pub(super) fn op_transform(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let _ = ctx;
    let skills = match e.get("skills").filter(|v| !v.is_null()) {
        Some(J::Array(a)) => {
            let mut out = Vec::new();
            for s in a {
                out.push(s.as_str()?.to_string());
            }
            Some(out)
        }
        _ => None,
    };
    Some(vec![Mutation::Transform {
        species: get_str(e, "species", "")?.to_string(),
        skills,
        reset_hp: get_bool(e, "reset_hp", false)?,
        reset_energy: get_bool(e, "reset_energy", false)?,
    }])
}

pub(super) fn op_trait_interaction(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let _ = ctx;
    Some(vec![Mutation::TraitInteraction {
        action: get_str(e, "action", "")?.to_string(),
        target: get_str(e, "target", "sprite_self")?.to_string(),
        copy_from: get_str_opt(e, "copy_from")?,
        new_ability: get_str_opt(e, "new_ability")?,
    }])
}

pub(super) fn op_gain_skills(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let _ = ctx;
    Some(vec![Mutation::GainSkills {
        count: get_i(e, "count", 1)?,
        exclude_carried: get_bool(e, "exclude_carried", true)?,
        source: get_str(e, "source", "learnset")?.to_string(),
        target: get_str(e, "target", "sprite_self")?.to_string(),
        energy_delta: get_i(e, "energy_delta", 0)?,
    }])
}

pub(super) fn op_burst_grant(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let _ = ctx;
    let then = match e.get("then").filter(|v| !v.is_null()) {
        Some(J::Array(a)) => a.clone(),
        _ => vec![],
    };
    let from_ = e
        .get("from")
        .or_else(|| e.get("from_"))
        .and_then(|x| x.as_str())
        .unwrap_or("explicit")
        .to_string();
    let count = match e.get("count").filter(|v| !v.is_null()) {
        Some(v) => crate::resolve::scalar_of(v).unwrap_or(Val::I(1)),
        None => Val::I(1),
    };
    Some(vec![Mutation::BurstGrant {
        target: get_str(e, "target", "sprite_self")?.to_string(),
        skill_where: e.get("skill_where").filter(|v| !v.is_null()).cloned(),
        skill_filter: get_str_opt(e, "skill_filter")?,
        effects: then,
        source: get_str_opt(e, "source")?.unwrap_or_default(),
        from_,
        count,
    }])
}

pub(super) fn op_replay_branch(_ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let which = get_str(e, "which", "other")?;
    let which = if which.is_empty() { "other" } else { which };
    Some(vec![Mutation::ReplayChoice {
        which: which.to_string(),
    }])
}

pub(super) fn op_replace_skill(_ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let skill = get_str(e, "skill", "")?;
    if skill.is_empty() {
        return Some(vec![]);
    }
    Some(vec![Mutation::ReplaceSkill {
        target: get_str(e, "target", "skill_opp_current")?.to_string(),
        skill: skill.to_string(),
        scope: get_str(e, "scope", "turn")?.to_string(),
    }])
}

pub(super) fn op_skill_rotate(_ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let offset = get_i(e, "offset", 1).unwrap_or(1);
    Some(vec![Mutation::SkillRotate {
        target: get_str(e, "target", "team_own")?.to_string(),
        offset,
    }])
}

pub(super) fn op_starfall_trigger(_ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let dt = get_str(e, "damage_type", "魔攻")?;
    let dt = if dt.is_empty() { "魔攻" } else { dt };
    Some(vec![Mutation::StarfallTrigger {
        target: get_str(e, "target", "sprite_opp")?.to_string(),
        damage_type: dt.to_string(),
    }])
}

pub(super) fn op_grant_mechanism(e: &J, mechanism: &str, payload: J) -> Option<Vec<Mutation>> {
    Some(vec![Mutation::MechanismGrant {
        target: get_str(e, "target", "sprite_self")?.to_string(),
        mechanism: mechanism.to_string(),
        payload,
        affects: get_str(e, "affects", "self")?.to_string(),
        scope: get_str(e, "scope", "battlefield")?.to_string(),
        source: get_str_opt(e, "source")?.unwrap_or_default(),
    }])
}

pub(super) fn op_aura(_ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let per_unit = get_i(e, "per_unit", 1)?;
    let per_unit = if per_unit == 0 { 1 } else { per_unit };
    let payload = serde_json::json!({
        "stat": get_str(e, "stat", "")?,
        "count": get_str(e, "count", "")?,
        "per_unit": per_unit,
        "count_params": e.get("count_params").cloned().unwrap_or(J::Null),
    });
    op_grant_mechanism(e, "aura", payload)
}

pub(super) fn op_element_convert(_ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let from_el = e.get("from").or_else(|| e.get("from_element")).and_then(|x| x.as_str()).unwrap_or("");
    let to_el = e.get("to").or_else(|| e.get("to_element")).and_then(|x| x.as_str()).unwrap_or("");
    let payload = serde_json::json!({
        "from": from_el,
        "to": to_el,
        "skill_filter": e.get("skill_filter").cloned().unwrap_or(J::Null),
        "skill_where": e.get("skill_where").cloned().unwrap_or(J::Null),
    });
    op_grant_mechanism(e, "element_convert", payload)
}

pub(super) fn op_morph(_ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let category = e
        .get("category")
        .filter(|v| !v.is_null())
        .cloned()
        .unwrap_or_else(|| J::String("same_element".into()));
    let payload = serde_json::json!({
        "category": category,
        "skill_filter": e.get("skill_filter").cloned().unwrap_or(J::Null),
        "skill_where": e.get("skill_where").cloned().unwrap_or(J::Null),
    });
    op_grant_mechanism(e, "morph", payload)
}

pub(super) fn op_grant_choice(_ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let choices = match e.get("choices") {
        Some(J::Array(a)) => J::Array(a.clone()),
        _ => J::Array(vec![]),
    };
    let payload = serde_json::json!({
        "choices": choices,
        "action": get_str(e, "action", "")?,
        "name": get_str(e, "name", "")?,
        "skill_filter": e.get("skill_filter").cloned().unwrap_or(J::Null),
        "skill_where": e.get("skill_where").cloned().unwrap_or(J::Null),
        "element": e.get("element").cloned().unwrap_or(J::Null),
    });
    op_grant_mechanism(e, "grant_choice", payload)
}

pub(super) fn op_counter(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let mode = get_str(e, "mode", "add")?.to_string();
    let raw = if mode == "set" {
        e.get("value").filter(|v| !v.is_null()).or_else(|| e.get("delta").filter(|v| !v.is_null()))
    } else {
        e.get("delta").filter(|v| !v.is_null()).or_else(|| e.get("value").filter(|v| !v.is_null()))
    };
    let delta = match raw {
        Some(v) => val_i(resolve(ctx, v)?)?,
        None => 0,
    };
    Some(vec![Mutation::CounterWrite {
        target: get_str(e, "target", "sprite_self")?.to_string(),
        key: get_str(e, "key", "")?.to_string(),
        delta,
        mode,
    }])
}
