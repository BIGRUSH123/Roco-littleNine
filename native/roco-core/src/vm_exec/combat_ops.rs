//! vm_exec::combat_ops ? ????????????????? VM ???

use super::*;
use crate::cond;
use crate::journal::{IrPayload, Mutation};
use crate::resolve::{self, Val};
use crate::vm_ctx::Ctx;
use serde_json::{json, Value as J};

/// RISC stat_stage → StatChange（仅 source 元数据）。
pub(super) fn op_stat_stage(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let mut stat = get_str(e, "stat", "")?.to_string();
    if stat.starts_with('=') {
        // Python: stat = str(resolve(ctx, stat))
        let r = resolve(ctx, &J::String(stat.clone()))?;
        stat = match &r {
            Val::S(s) => s.clone(),
            Val::I(i) => i.to_string(),
            Val::F(f) => py_str_f64(*f),
            _ => return None,
        };
    }
    let steps;
    if let Some(v) = e.get("value").filter(|v| !v.is_null()) {
        steps = val_i(resolve(ctx, v)?)?;
    } else {
        // parse 只认 "steps" 字段（美拉德案例：delta 被忽略 → steps=0）
        match e.get("steps") {
            None => steps = 0,
            Some(raw)
                if raw.is_object() && raw.get("q").is_some()
                    || (raw.is_string() && raw.as_str().unwrap_or("").starts_with('=')) =>
            {
                steps = val_i(resolve(ctx, raw)?)?;
            }
            Some(_) => steps = get_i(e, "steps", 0)?,
        }
    }
    let ms = vec![Mutation::StatChange {
        target: get_str(e, "target", "sprite_self")?.to_string(),
        stat,
        steps,
        scope: get_str(e, "scope", "battlefield")?.to_string(),
        source: get_str_opt(e, "source")?,
        element: None,
        per_element: None,
        on_next: false,
        if_type: None,
        skill_filter: None,
        skill_where: None,
    }];
    Some(per_hit_repeat(ms, true, ctx.combo_self))
}

/// RISC stat_random → StatRandom。
pub(super) fn op_stat_random(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let raw = if let Some(v) = e.get("value").filter(|v| !v.is_null()) {
        resolve(ctx, v)?
    } else if let Some(l) = e.get("layers").filter(|v| !v.is_null()) {
        resolve(ctx, l)?
    } else {
        Val::I(1)
    };
    let mut layers = val_i(raw)?;
    let dir_raw = get_str(e, "direction", "positive")?;
    let mut direction = if matches!(dir_raw, "positive" | "negative") {
        dir_raw.to_string()
    } else {
        "positive".to_string()
    };
    if layers < 0 {
        layers = -layers;
        direction = if direction == "positive" { "negative".into() } else { "positive".into() };
    }
    let stats: Vec<String> = match e.get("stats").and_then(|x| x.as_array()) {
        Some(arr) if !arr.is_empty() => arr.iter().filter_map(|x| x.as_str().map(String::from)).collect(),
        _ => vec!["atk".into(), "def".into(), "sp_atk".into(), "sp_def".into(), "speed".into()],
    };
    Some(vec![Mutation::StatRandom {
        target: get_str(e, "target", "sprite_self")?.to_string(),
        layers,
        direction,
        stats,
        scope: get_str(e, "scope", "battlefield")?.to_string(),
        source: get_str_opt(e, "source")?.unwrap_or_default(),
    }])
}

/// RISC stat_convert → StatConvert。
pub(super) fn op_stat_convert(_ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let from_raw = e.get("from").or_else(|| e.get("from_")).and_then(|x| x.as_str()).unwrap_or("positive");
    let from_ = if matches!(from_raw, "positive" | "negative") { from_raw } else { "positive" };
    let to_raw = get_str(e, "to", "")?;
    let to = if matches!(to_raw, "positive" | "negative") {
        to_raw
    } else if from_ == "positive" {
        "negative"
    } else {
        "positive"
    };
    Some(vec![Mutation::StatConvert {
        target: get_str(e, "target", "sprite_opp")?.to_string(),
        from_: from_.to_string(),
        to: to.to_string(),
        name: get_str_opt(e, "name")?.unwrap_or_default(),
        source: get_str_opt(e, "source")?.unwrap_or_default(),
    }])
}

pub(super) fn is_self_param_mod(target: &str, stat: &str) -> bool {
    target == "skill_off_0"
        && matches!(
            stat,
            "power" | "power_mult" | "energy_cost" | "priority" | "combo" | "combo_set" | "combo_mult" | "use_count_bonus"
        )
}

/// RISC power_mod → ModifierInjection。
pub(super) fn op_power_mod(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let value = match e.get("value").filter(|v| !v.is_null()) {
        Some(v) => resolve(ctx, v)?,
        None => match e.get("delta").filter(|v| !v.is_null()) {
            Some(d) => resolve(ctx, d)?,
            None => Val::I(0),
        },
    };
    let target = get_str(e, "target", "sprite_self")?.to_string();
    let attr = get_str(e, "attr", "")?;
    let mode = get_str(e, "mode", "add")?.to_string();
    let stat = if attr == "combo" && mode == "set" {
        "combo_set".to_string()
    } else {
        attr.to_string()
    };
    let self_param = is_self_param_mod(&target, &stat);
    let ms = vec![Mutation::ModifierInjection {
        target,
        stat,
        value: Val::F(val_f(value)?),
        scope: get_str(e, "scope", "battlefield")?.to_string(),
        mode,
        name: get_str_opt(e, "name")?,
        source: get_str_opt(e, "source")?,
        element: get_str_opt(e, "element")?,
        per_element: None,
        on_next: get_bool(e, "on_next", false)?,
        if_type: None,
        skill_filter: get_str_opt(e, "skill_filter")?,
        skill_where: e.get("skill_where").filter(|v| !v.is_null()).cloned(),
        ttl: get_i(e, "ttl", 0)?,
        then: None,
    }];
    Some(per_hit_repeat(ms, !self_param, ctx.combo_self))
}

/// RISC mult_mod → ModifierInjection。
pub(super) fn op_mult_mod(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let value = match e.get("value").filter(|v| !v.is_null()) {
        Some(v) => resolve(ctx, v)?,
        None => Val::F(1.0),
    };
    let target = get_str(e, "target", "sprite_self")?.to_string();
    let stat = get_str(e, "attr", "")?.to_string();
    let self_param = is_self_param_mod(&target, &stat);
    let ms = vec![Mutation::ModifierInjection {
        target,
        stat,
        value: Val::F(val_f(value)?),
        scope: get_str(e, "scope", "battlefield")?.to_string(),
        mode: get_str(e, "mode", "set")?.to_string(),
        name: get_str_opt(e, "name")?,
        source: match e.get("source").filter(|v| !v.is_null()) {
            Some(s) => Some(s.as_str()?.to_string()),
            None => get_str_opt(e, "name")?,
        },
        element: get_str_opt(e, "element")?,
        per_element: None,
        on_next: get_bool(e, "on_next", false)?,
        if_type: get_str_opt(e, "if_type")?,
        skill_filter: get_str_opt(e, "skill_filter")?,
        skill_where: e.get("skill_where").filter(|v| !v.is_null()).cloned(),
        ttl: get_i(e, "ttl", 0)?,
        then: None,
    }];
    Some(per_hit_repeat(ms, !self_param, ctx.combo_self))
}

/// RISC flag_set → ModifierInjection。
pub(super) fn op_flag_set(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let value = match e.get("value").filter(|v| !v.is_null()) {
        Some(v) => resolve(ctx, v)?,
        None => Val::B(true),
    };
    let value_out = match &value {
        Val::I(_) | Val::F(_) | Val::B(_) => value.clone(),
        other => Val::F(val_f(other.clone())?),
    };
    Some(vec![Mutation::ModifierInjection {
        target: get_str(e, "target", "sprite_self")?.to_string(),
        stat: get_str(e, "flag", "")?.to_string(),
        value: value_out,
        scope: get_str(e, "scope", "battlefield")?.to_string(),
        mode: "set".into(),
        name: get_str_opt(e, "name")?,
        source: get_str_opt(e, "source")?,
        element: None,
        per_element: None,
        on_next: false,
        if_type: None,
        skill_filter: get_str_opt(e, "skill_filter")?,
        skill_where: e.get("skill_where").filter(|v| !v.is_null()).cloned(),
        ttl: get_i(e, "ttl", 0)?,
        then: None,
    }])
}

/// RISC heal → Heal / Damage。
pub(super) fn op_heal(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let target = get_str(e, "target", "sprite_self")?.to_string();
    let amount = if let Some(ratio) = e.get("ratio").filter(|v| !v.is_null()) {
        let ratio = val_f(crate::resolve::scalar_of(ratio)?)?;
        let hp_max = hp_max_of(ctx, &target);
        crate::damage::py_round(ratio * hp_max as f64).max(1)
    } else if let Some(v) = e.get("value").filter(|v| !v.is_null()) {
        let raw = resolve(ctx, v)?;
        match raw {
            Val::F(f) if f > 0.0 && f <= 1.0 => {
                let hp_max = hp_max_of(ctx, &target);
                crate::damage::py_round(f * hp_max as f64).max(1)
            }
            other => val_i(other)?,
        }
    } else {
        0
    };
    let ms = if amount > 0 {
        vec![Mutation::Heal { target, amount }]
    } else if amount < 0 {
        vec![Mutation::Damage {
            target,
            amount: -amount,
            element: ctx.element_self.clone(),
            attack_type: ctx.skill_type_self.clone(),
            hits: 0,
        }]
    } else {
        vec![]
    };
    Some(per_hit_repeat(ms, true, ctx.combo_self))
}

/// RISC energize → EnergyChange。
pub(super) fn op_energize(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let delta = match e.get("delta").filter(|v| !v.is_null()) {
        Some(d) => val_i(resolve(ctx, d)?)?,
        None => 0,
    };
    let overflow = get_bool(e, "overflow", false)?;
    if delta != 0 {
        Some(vec![Mutation::EnergyChange {
            target: get_str(e, "target", "sprite_self")?.to_string(),
            delta,
            overflow: overflow && delta > 0,
        }])
    } else {
        Some(vec![])
    }
}

/// RISC devotion → ModifierInjection(stat="devotion")。
pub(super) fn op_devotion(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let value = match e.get("value").filter(|v| !v.is_null()) {
        Some(v) => val_f(resolve(ctx, v)?)?,
        None => 1.0,
    };
    Some(vec![Mutation::ModifierInjection {
        target: get_str(e, "target", "sprite_self")?.to_string(),
        stat: "devotion".into(),
        value: Val::F(value),
        scope: get_str(e, "scope", "battlefield")?.to_string(),
        mode: get_str(e, "mode", "add")?.to_string(),
        name: get_str_opt(e, "name")?,
        source: get_str_opt(e, "source")?,
        element: None,
        per_element: None,
        on_next: false,
        if_type: None,
        skill_filter: None,
        skill_where: None,
        ttl: get_i(e, "ttl", 0)?,
        then: match e.get("then").filter(|v| !v.is_null()) {
            Some(J::Array(a)) => Some(a.clone()),
            _ => None,
        },
    }])
}

/// RISC revive → ModifierInjection(stat="revive")。
pub(super) fn op_revive(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let hp_ratio = match e.get("hp_ratio").filter(|v| !v.is_null()) {
        Some(v) => val_f(resolve(ctx, v)?)?,
        None => 1.0,
    };
    Some(vec![Mutation::ModifierInjection {
        target: get_str(e, "target", "sprite_self")?.to_string(),
        stat: "revive".into(),
        value: Val::F(hp_ratio),
        scope: "battlefield".into(),
        mode: "set".into(),
        name: None,
        source: None,
        element: None,
        per_element: None,
        on_next: false,
        if_type: None,
        skill_filter: None,
        skill_where: None,
        ttl: 0,
        then: None,
    }])
}

/// legacy mod 大码（op_mod，typed 语义）。
pub(super) fn op_mod(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    use Mutation::*;
    let target = get_str(e, "target", "sprite_self")?.to_string();
    let stat = get_str(e, "stat", "")?.to_string();
    let mode = get_str(e, "mode", "set")?.to_string();
    let scope = get_str(e, "scope", "battlefield")?.to_string();
    let on_next = get_bool(e, "on_next", false)?;
    let per_hit = get_bool(e, "per_hit", false)?;

    // parse：steps 为 "=/dict" 时 → value=steps、steps=0；value 缺省 Literal(0)
    let mut value: Option<Val> = match e.get("value").filter(|v| !v.is_null()) {
        Some(v) => Some(resolve(ctx, v)?),
        None => None,
    };
    let mut steps = get_i(e, "steps", 0)?;
    if let Some(sv) = e.get("steps") {
        if (sv.is_object() && sv.get("q").is_some())
            || (sv.is_string() && sv.as_str().unwrap_or("").starts_with('='))
        {
            value = Some(resolve(ctx, sv)?);
            steps = 0;
        }
    }
    if on_next {
        return Some(vec![]); // _defer_mod
    }

    // _resolve_value（typed）：steps != 0 优先，否则 value（缺省 0）
    let raw = if steps != 0 {
        Val::I(steps)
    } else {
        value.clone().unwrap_or(Val::I(0))
    };
    let value_f = val_f(raw.clone())?;

    let meta_element = get_str_opt(e, "element")?;
    // ModOp.per_element 经 parse 后恒为 int（默认 0）——meta 只跳过 None
    let meta_per_element = Some(get_i(e, "per_element", 0)?);
    let meta_skill_filter = get_str_opt(e, "skill_filter")?;
    let meta_skill_where = e.get("skill_where").filter(|v| !v.is_null()).cloned();
    // _parse_mod 无 source 字段；_metadata 循环不含 on_next → 恒 None/False
    let meta_source: Option<String> = None;
    let meta_if_type = get_str_opt(e, "if_type")?;
    let meta_on_next = false;

    let is_steps = steps != 0;
    let mut result: Vec<Mutation> = if is_steps {
        vec![StatChange {
            target: target.clone(),
            stat: stat.clone(),
            steps: val_i(raw.clone())?,
            scope: scope.clone(),
            source: meta_source.clone(),
            element: meta_element.clone(),
            per_element: meta_per_element,
            on_next: meta_on_next,
            if_type: meta_if_type.clone(),
            skill_filter: meta_skill_filter.clone(),
            skill_where: meta_skill_where.clone(),
        }]
    } else if stat == "hp" {
        let hp_max = hp_max_of(ctx, &target);
        if value_f >= 0.0 {
            let amount = if matches!(raw, Val::F(f) if f > 0.0 && f <= 1.0) {
                crate::damage::py_round(value_f * hp_max as f64).max(1)
            } else {
                crate::damage::py_round(value_f).max(1)
            };
            if amount > 0 {
                vec![Heal { target: target.clone(), amount }]
            } else {
                vec![]
            }
        } else {
            let amount = (value_f.round() as i64).abs();
            if amount > 0 {
                vec![Damage {
                    target: target.clone(),
                    amount,
                    element: ctx.element_self.clone(),
                    attack_type: ctx.skill_type_self.clone(),
                    hits: 0,
                }]
            } else {
                vec![]
            }
        }
    } else if stat == "energy" {
        let delta = val_i(Val::F(value_f))?;
        if delta != 0 {
            vec![EnergyChange { target: target.clone(), delta, overflow: false }]
        } else {
            vec![]
        }
    } else if stat == "devotion" {
        // devotion 分支不透传 meta（Python 只传 name/then/ttl）
        vec![ModifierInjection {
            target: target.clone(),
            stat: stat.clone(),
            value: Val::F(value_f),
            scope: scope.clone(),
            mode: mode.clone(),
            name: get_str_opt(e, "name")?,
            source: None,
            element: None,
            per_element: None,
            on_next: false,
            if_type: None,
            skill_filter: None,
            skill_where: None,
            ttl: get_i(e, "ttl", 0)?,
            then: match e.get("then").filter(|v| !v.is_null()) {
                Some(J::Array(a)) => Some(a.clone()),
                _ => None,
            },
        }]
    } else {
        // stage / skill mod / flag / 未知 stat → ModifierInjection（带 meta）
        vec![ModifierInjection {
            target: target.clone(),
            stat: stat.clone(),
            value: Val::F(value_f),
            scope: scope.clone(),
            mode: mode.clone(),
            name: get_str_opt(e, "name")?,
            source: meta_source.clone(),
            element: meta_element.clone(),
            per_element: meta_per_element,
            on_next: meta_on_next,
            if_type: meta_if_type.clone(),
            skill_filter: meta_skill_filter.clone(),
            skill_where: meta_skill_where.clone(),
            ttl: get_i(e, "ttl", 0)?,
            then: None,
        }]
    };

    let combo = ctx.combo_self.max(1).min(256);
    if per_hit && combo > 1 && !result.is_empty() {
        let base = result.clone();
        for _ in 1..combo {
            result.extend(base.clone());
        }
    }
    Some(result)
}

/// hit：独立伤害（ops/hit.py）。
pub(super) fn op_hit(ctx: &Ctx, e: &J) -> Option<Vec<Mutation>> {
    let power = resolve(ctx, e.get("power").unwrap_or(&J::from(0)))?;
    let type_ = match e.get("type") {
        Some(J::String(s)) => s.clone(),
        _ => String::new(), // parse 默认 "物攻"——但 raw JSON 无 type 时
                            // parser 已填；此处兜底空串（dict 直入路径）
    };
    if std::env::var("ROCO_DEBUG_DMG").is_ok() {
        let elem_len = e
            .get("element")
            .and_then(|v| v.as_str())
            .map(|s| s.chars().count());
        eprintln!(
            "[rust op_hit] power={:?} type={} elem_len={:?} atk_self={} def_opp={} sp_atk_self={} sp_def_opp={} dr_opp={}",
            power, type_, elem_len, ctx.atk_self, ctx.def_opp,
            ctx.sp_atk_self, ctx.sp_def_opp, ctx.damage_reduction_opp
        );
    }
    let element = match e.get("element").filter(|v| !v.is_null()) {
        Some(J::String(s)) => s.clone(),
        _ => ctx.element_self.clone(),
    };
    let resolved_type: &str = if type_ == "动态攻击" {
        let atk_st = stage_mult(ctx.stat_stages_self.get("atk").copied().unwrap_or(0));
        let sp_atk_st = stage_mult(ctx.stat_stages_self.get("sp_atk").copied().unwrap_or(0));
        let eff_atk = if atk_st >= 0.0 {
            ctx.atk_self as f64 * (1.0 + atk_st)
        } else {
            ctx.atk_self as f64 / (1.0 - atk_st)
        };
        let eff_sp_atk = if sp_atk_st >= 0.0 {
            ctx.sp_atk_self as f64 * (1.0 + sp_atk_st)
        } else {
            ctx.sp_atk_self as f64 / (1.0 - sp_atk_st)
        };
        if eff_atk >= eff_sp_atk { "物攻" } else { "魔攻" }
    } else {
        type_.as_str()
    };
    let (atk_base, def_base, atk_stage, def_stage) = if resolved_type == "物攻" {
        (
            ctx.atk_self,
            ctx.def_opp,
            stage_mult(ctx.stat_stages_self.get("atk").copied().unwrap_or(0)),
            stage_mult(ctx.stat_stages_opp.get("def").copied().unwrap_or(0)),
        )
    } else {
        (
            ctx.sp_atk_self,
            ctx.sp_def_opp,
            stage_mult(ctx.stat_stages_self.get("sp_atk").copied().unwrap_or(0)),
            stage_mult(ctx.stat_stages_opp.get("sp_def").copied().unwrap_or(0)),
        )
    };
    let stab_mult = if !element.is_empty() && ctx.elements_self.iter().any(|e| e == &element) {
        1.25
    } else {
        1.0
    };
    let type_mult = crate::statics::element_mult(&element, &ctx.elements_opp);
    let weather_mult = if crate::cond::normalize_weather(&ctx.weather) == "rain" && element.contains('水') {
        1.75
    } else {
        1.0
    };
    let amount = calc_damage(
        val_i(power)?,
        atk_base,
        def_base,
        atk_stage,
        def_stage,
        stab_mult,
        type_mult,
        weather_mult,
        ctx.damage_reduction_opp,
        ctx.power_mult_self,
        1.0,
        0,
        ctx.damage_mult_self,
        1,
        ctx.mark_bonus_own,
    );
    Some(vec![Mutation::Damage {
        target: "sprite_opp".into(),
        amount,
        element,
        attack_type: type_,
        hits: ctx.combo_self.max(1).min(256),
    }])
}

pub(super) fn stage_mult(steps: i64) -> f64 {
    steps as f64 * 0.1
}

pub(super) fn hp_max_of(ctx: &Ctx, target: &str) -> i64 {
    match target {
        "sprite_opp" => ctx.hp_opp_max,
        _ => ctx.hp_self_max,
    }
}

/// Python str(float)：repr 形式（14.0 → "14.0"）。
pub(super) fn py_str_f64(f: f64) -> String {
    let s = format!("{f}");
    s
}
