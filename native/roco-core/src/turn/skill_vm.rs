//! turn::skill_vm ? ?? VM ????????????/?????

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

#[allow(clippy::too_many_arguments)]
pub(super) fn execute_skill_vm(
    state: &mut BattleState,
    engine: &mut VmEngine,
    rng: &mut PyRandom,
    team: &'static str,
    action: &Action,
    is_countered: bool,
    countered_skill: Option<BattleSkill>,
    countering_skill: Option<BattleSkill>,
    is_first: bool,
    opponent_switched: bool,
    opp_skill: Option<BattleSkill>,
) {
    execute_skill_vm_once(
        state, engine, rng, team, action,
        is_countered, countered_skill, countering_skill,
        is_first, opponent_switched, opp_skill.clone(),
    );
    // 使用次数+1（extra_action / 返场 extra_skill_use，对齐 battle.py:1616-1632）
    if action.kind == "skill" && !is_countered {
        let pi = if team == "A" { 0 } else { 1 };
        let ai = state.players[pi].active_index;
        let mut extra = state.players[pi].team[ai]
            .modifiers
            .remove("extra_action")
            .map(|v| v as i64)
            .unwrap_or(0);
        if state.players[pi].team[ai].extra_skill_use {
            extra += 1;
            state.players[pi].team[ai].extra_skill_use = false;
        }
        let loops = extra.clamp(0, 16) as usize;
        for _ in 0..loops {
            if state.winner.is_some() || state.turn >= MAX_TURNS {
                break;
            }
            let cur_ai = state.players[pi].active_index;
            if state.players[pi].team[cur_ai].is_fainted() {
                break;
            }
            let Some(bs) = get_skill(state, team, action) else { break };
            if bs.sealed || bs.cooldown > 0 {
                break;
            }
            execute_skill_vm_once(
                state, engine, rng, team, action,
                false, None, None,
                false, false, opp_skill.clone(),
            );
        }
    }
}

#[allow(clippy::too_many_arguments)]
pub(super) fn execute_skill_vm_once(
    state: &mut BattleState,
    engine: &mut VmEngine,
    rng: &mut PyRandom,
    team: &'static str,
    action: &Action,
    _is_countered: bool,
    _countered_skill: Option<BattleSkill>,
    countering_skill: Option<BattleSkill>,
    is_first: bool,
    opponent_switched: bool,
    _opp_skill: Option<BattleSkill>,
) {
    let pi = if team == "A" { 0 } else { 1 };
    let opp_pi = 1 - pi;
    let user_idx = state.players[pi].active_index;
    let target_idx = state.players[opp_pi].active_index;

    if state.players[pi].team[user_idx].is_fainted() {
        return;
    }
    // 眩晕：每层抵挡一次行动（py battle.py 1694-1699）
    if state.players[pi].team[user_idx].get_stacks("眩晕") > 0 {
        state.players[pi].team[user_idx].remove_effect("眩晕", "abnormal");
        return;
    }
    // 蓄力中仅阻断聚能；技能释放由下方 gate_charge 判定
    if state.players[pi].team[user_idx].charging && action.kind != "skill" {
        return;
    }

    if action.kind == "gather" {
        let opp_team_key = if opp_pi == 0 { "A" } else { "B" };
        let tc = state.team_counters.entry(opp_team_key.into()).or_default();
        *tc.entry("enemy_gather".into()).or_insert(0) += 1;
        *tc.entry("enemy_action".into()).or_insert(0) += 1;
        state.players[pi].team[user_idx].modifiers.remove("use_count_bonus");
        let gather_choices = crate::mechanisms::choices_for(state, pi, user_idx, "gather", None);
        if !gather_choices.is_empty() {
            let b_idx = action.branch.unwrap_or(0);
            if b_idx >= 1 && b_idx <= gather_choices.len() {
                let chosen = &gather_choices[b_idx - 1];
                let branch_effects: Vec<J> = chosen
                    .get("effects")
                    .and_then(|v| v.as_array())
                    .cloned()
                    .unwrap_or_default();
                let opp_ai = state.players[opp_pi].active_index;
                let ctx = crate::snapshot::build_ctx(
                    state,
                    &crate::snapshot::BuildCtxOpts {
                        team,
                        self_idx: user_idx,
                        opp_idx: opp_ai,
                        turn: state.turn,
                        ..Default::default()
                    },
                );
                let journal = crate::vm_exec::execute(&ctx, &branch_effects);
                crate::replayer::Replayer::new(state, team, user_idx, opp_ai, None, rng).replay(&journal);
                let user = &mut state.players[pi].team[user_idx];
                user.first_action = false;
                user.first_action_battle = false;
                user.inc_counter("times_gathered", 1);
                user.inc_counter("times_gathered_turn", 1);
                return;
            }
        }
        let gained = state.players[pi].team[user_idx].gain_energy(5);
        let user = &mut state.players[pi].team[user_idx];
        user.first_action = false;
        user.first_action_battle = false;
        user.inc_counter("times_gathered", 1);
        user.inc_counter("times_gathered_turn", 1);
        // post_energy_change（囤积等）
        let opp_ai = state.players[opp_pi].active_index;
        if gained > 0 && engine.registry.has_candidates("post_energy_change") {
            let mut ctx = crate::snapshot::build_ctx(
                state,
                &crate::snapshot::BuildCtxOpts {
                    team,
                    self_idx: user_idx,
                    opp_idx: opp_ai,
                    turn: state.turn,
                    ..Default::default()
                },
            );
            ctx.event.energy_changed_of = "sprite_self".into();
            ctx.energy_delta_self = gained;
            engine.fire_trigger("post_energy_change", state, &ctx, team, user_idx, opp_ai, None, rng);
        }
        return;
    }

    if action.kind != "skill" {
        return;
    }
    let Some(skill_idx) = action.skill_index else { return };
    let Some(bs) = state.players[pi].team[user_idx].skills.get(skill_idx).cloned() else {
        return;
    };

    // 冷却门
    if bs.cooldown > 0 {
        return;
    }

    // 蓄力门
    match gate_charge(state, pi, user_idx, &bs, skill_idx) {
        GateCharge::EnterCharge => {
            let opp_ai = state.players[opp_pi].active_index;
            let ctx = crate::snapshot::build_ctx(
                state,
                &crate::snapshot::BuildCtxOpts {
                    team,
                    self_idx: user_idx,
                    opp_idx: opp_ai,
                    turn: state.turn,
                    ..Default::default()
                },
            );
            engine.fire_trigger("post_charge", state, &ctx, team, user_idx, opp_ai, None, rng);
            return;
        }
        GateCharge::Blocked => return,
        GateCharge::Pass => {}
    }

    // on_next pending modifiers 消耗
    {
        let skill_type = bs.base.skill_type.clone();
        let user = &mut state.players[pi].team[user_idx];
        if !user.pending_modifiers.is_empty() {
            user.consume_pending_modifiers(&skill_type);
        }
    }

    // 奉献消耗（py battle.py 1341-1386：仅 use_devotion 技能触发；
    // 触发时消耗全部层数并清空）
    let mut devotion_triggered = false;
    let mut devotion_saved: Vec<(String, f64)> = Vec::new();
    let use_devotion = crate::data::skills::skill_by_name(&bs.name())
        .map(|s| s.use_devotion)
        .unwrap_or(false);
    let devotion_stacks: Vec<(String, i64)> = state.players[pi]
        .devotion
        .iter()
        .map(|(k, v)| (k.clone(), *v))
        .filter(|(_, v)| use_devotion && *v > 0)
        .collect();
    if !devotion_stacks.is_empty() {
        let user = &mut state.players[pi].team[user_idx];
        for key in ["combo", "power", "life_drain", "energy_cost"] {
            if let Some(v) = user.modifiers.get(key).copied() {
                devotion_saved.push((key.to_string(), v));
            }
        }
        let mut abnormal_mods: Vec<Mutation> = Vec::new();
        for (dname, dcount) in &devotion_stacks {
            if let Some(dtype) = crate::statics::devotion_effect(dname) {
                if let Some(c) = dtype.get("combo").and_then(|x| x.as_i64()) {
                    let cur = user.modifiers.get("combo").copied().unwrap_or(0.0);
                    user.modifiers.insert("combo".into(), cur + (c * dcount) as f64);
                }
                if let Some(c) = dtype.get("energy_cost").and_then(|x| x.as_i64()) {
                    let cur = user.modifiers.get("energy_cost").copied().unwrap_or(0.0);
                    user.modifiers.insert("energy_cost".into(), cur + (c * dcount) as f64);
                }
                if let Some(c) = dtype.get("power").and_then(|x| x.as_i64()) {
                    let cur = user.modifiers.get("power").copied().unwrap_or(0.0);
                    user.modifiers.insert("power".into(), cur + (c * dcount) as f64);
                }
                if let Some(c) = dtype.get("life_drain").and_then(|x| x.as_f64()) {
                    let cur = user.modifiers.get("life_drain").copied().unwrap_or(0.0);
                    user.modifiers.insert("life_drain".into(), cur + c * *dcount as f64);
                }
                if let Some(ab) = dtype.get("abnormal") {
                    let name = ab.get("name").and_then(|x| x.as_str()).unwrap_or("").to_string();
                    let stacks = ab.get("stacks").and_then(|x| x.as_i64()).unwrap_or(0);
                    abnormal_mods.push(Mutation::AbnormalChange {
                        target: "sprite_opp".into(),
                        name,
                        delta: stacks * dcount,
                        scope: "battlefield".into(),
                    });
                }
            }
        }
        if !abnormal_mods.is_empty() {
            let mut r = crate::replayer::Replayer::new(
                state, team, user_idx, target_idx, Some(skill_idx), rng,
            );
            r.replay(&abnormal_mods);
        }
        state.players[pi].devotion.clear();
        devotion_triggered = true;
    }

    // 迸发
    if state.players[pi].team[user_idx].first_action && !bs.burst_effects.is_empty() {
        let burst_effects = bs.burst_effects.clone();
        let opp_ai = state.players[opp_pi].active_index;
        let ctx = crate::snapshot::build_ctx(
            state,
            &crate::snapshot::BuildCtxOpts {
                team,
                self_idx: user_idx,
                opp_idx: opp_ai,
                turn: state.turn,
                ..Default::default()
            },
        );
        let burst_journal = vm_exec::execute(&ctx, &burst_effects);
        let mut r = crate::replayer::Replayer::new(
            state, team, user_idx, target_idx, Some(skill_idx), rng,
        );
        r.replay(&burst_journal);
        let moved_pos = std::mem::take(&mut r.moved_skill_positions);
        drop(r);
        for (mt, msi, moi, msid) in moved_pos {
            fire_skill_position_changed(state, engine, rng, mt, msi, moi, msid);
        }
    }

    // 选择分支解析（技能自带 choices + mechanisms::choices_for，对齐 battle.py:1787-1836）
    let mut branch_effects: Vec<J> = Vec::new();
    let mut branch_cost_delta: i64 = 0;
    let mut chosen_branch_name = String::new();
    let mut choice_names: Vec<String> = Vec::new();
    let mut saved_choices: Vec<J> = Vec::new();
    let mut chosen_branch_idx: usize = 0;
    {
        let mut choices: Vec<J> = bs
            .replaced_by
            .as_ref()
            .map(|r| r.choices.clone())
            .unwrap_or_else(|| bs.base.choices.clone());
        choices.extend(crate::mechanisms::choices_for(state, pi, user_idx, "", Some(&bs)));
        if !choices.is_empty() {
            choice_names = choices
                .iter()
                .enumerate()
                .map(|(i, c)| {
                    c.get("name")
                        .and_then(|v| v.as_str())
                        .map(|s| s.to_string())
                        .unwrap_or_else(|| format!("branch{i}"))
                })
                .collect();
            let mut branch_idx = action.branch.unwrap_or(0).min(choices.len() - 1);
            let mut chosen = &choices[branch_idx];
            if let Some(cond) = chosen.get("cond").filter(|v| !v.is_null()) {
                let probe_opp_idx = _countered_skill
                    .as_ref()
                    .or(countering_skill.as_ref())
                    .or(_opp_skill.as_ref())
                    .and_then(|sk| {
                        state.players[opp_pi].team[target_idx]
                            .skills
                            .iter()
                            .position(|b| b.skill_id == sk.skill_id)
                    });
                let probe_ctx = crate::snapshot::build_ctx(
                    state,
                    &crate::snapshot::BuildCtxOpts {
                        team,
                        self_idx: user_idx,
                        opp_idx: target_idx,
                        self_skill_idx: Some(skill_idx),
                        opp_skill_idx: probe_opp_idx,
                        turn: state.turn,
                        was_countered: _is_countered,
                        counter_succeeded: _countered_skill.is_some(),
                        ..Default::default()
                    },
                );
                if !crate::cond::eval_one(&probe_ctx, cond).unwrap_or(false) {
                    let fb = choices
                        .iter()
                        .position(|c| c.get("cond").map(|v| v.is_null()).unwrap_or(true))
                        .unwrap_or(0);
                    branch_idx = fb;
                    chosen = &choices[fb];
                }
            }
            chosen_branch_idx = branch_idx;
            saved_choices = choices.clone();
            chosen_branch_name = chosen
                .get("name")
                .and_then(|v| v.as_str())
                .unwrap_or("")
                .to_string();
            if let Some(effs) = chosen.get("effects").and_then(|v| v.as_array()) {
                for e in effs {
                    let is_cost_add = e.get("attr").and_then(|x| x.as_str()) == Some("energy_cost")
                        && e.get("target").and_then(|x| x.as_str()) == Some("skill_off_0")
                        && e.get("mode").and_then(|x| x.as_str()).unwrap_or("add") == "add";
                    if is_cost_add {
                        let c_ctx = crate::snapshot::build_ctx(
                            state,
                            &crate::snapshot::BuildCtxOpts {
                                team,
                                self_idx: user_idx,
                                opp_idx: target_idx,
                                self_skill_idx: Some(skill_idx),
                                turn: state.turn,
                                ..Default::default()
                            },
                        );
                        if let Some(dv) = e.get("delta") {
                            if let Some(v) = crate::resolve::resolve(&c_ctx, dv) {
                                let d = match v {
                                    crate::resolve::Val::I(i) => i,
                                    crate::resolve::Val::F(f) => f as i64,
                                    _ => 0,
                                };
                                branch_cost_delta += d;
                            }
                        }
                    } else {
                        branch_effects.push(e.clone());
                    }
                }
            }
        }
    }

    // 能量支付
    let cost = (skill_energy_cost(state, team, user_idx, &bs, skill_idx) + branch_cost_delta).max(0);
    if std::env::var("ROCO_DEBUG_DMG").is_ok() {
        eprintln!(
            "[rust energy] turn={} team={} name_len={} cost={cost} e={}",
            state.turn,
            team,
            bs.name().chars().count(),
            state.players[pi].team[user_idx].energy
        );
    }
    if cost > 0 {
        let mut paid_energy = false;
        {
            let user = &mut state.players[pi].team[user_idx];
            if user.energy >= cost {
                user.lose_energy(cost);
                user.inc_counter("energy_spent", cost);
                user.inc_counter("energy_spent_turn", cost);
                paid_energy = true;
            }
        }
        if paid_energy {
            *state.counter_values.entry("energy_spent".into()).or_insert(0) += cost;
        } else {
            let user = &mut state.players[pi].team[user_idx];
            let blood_price = user
                .modifiers
                .get("blood_price")
                .copied()
                .unwrap_or(0.0)
                .max(bs.declared_hp_energy_price());
            if blood_price > 0.0 {
                let deficit = cost - user.energy;
                let hp_cost = crate::damage::py_round(user.max_hp as f64 * blood_price * deficit as f64);
                if user.current_hp > hp_cost {
                    user.lose_energy(user.energy);
                    user.take_damage(hp_cost);
                } else {
                    return;
                }
            } else {
                return;
            }
        }
    }
    if cost == 3 {
        *state.team_counters.entry(team.into()).or_default().entry("energy3_skill_used".into()).or_insert(0) += 1;
    }
    state.last_skill_used[pi] = bs.base.name.clone();
    state.players[pi].team[user_idx].modifiers.remove("energy_cost");

    // 技能耗能后的 post_energy_change（py battle.py 1432-1442）
    if cost > 0 && engine.registry.has_candidates("post_energy_change") {
        let opp_ai2 = state.players[opp_pi].active_index;
        let mut ctx = crate::snapshot::build_ctx(
            state,
            &crate::snapshot::BuildCtxOpts {
                team,
                self_idx: user_idx,
                opp_idx: opp_ai2,
                turn: state.turn,
                ..Default::default()
            },
        );
        ctx.event.energy_changed_of = "sprite_self".into();
        engine.fire_trigger("post_energy_change", state, &ctx, team, user_idx, opp_ai2, None, rng);
    }

    // 打断门
    if state.players[pi].team[user_idx].interrupted {
        if let Some(b) = state.players[pi].team[user_idx].skills.get_mut(skill_idx) {
            b.nullified = true;
        }
        return;
    }

    {
        let user = &mut state.players[pi].team[user_idx];
        user.inc_counter(&format!("skill_used:{}", bs.name()), 1);
        user.inc_counter("skills_used", 1);
        if let Some(use_bonus) = user.modifiers.remove("use_count_bonus") {
            let ub = use_bonus as i64;
            if ub != 0 {
                user.inc_counter(&format!("skill_used:{}", bs.name()), ub);
            }
        }
    }
    let _ = (&_is_countered, &countering_skill);

    // 17 步管线
    // 对手当前技能下标（py：opp_skill = countered_skill or countering_skill
    // or opp_skill）——ctx.skill_type_opp / opp_is_attack 等条件依赖
    let opp_skill_idx = _countered_skill
        .as_ref()
        .or(countering_skill.as_ref())
        .or(_opp_skill.as_ref())
        .and_then(|sk| {
            state.players[opp_pi].team[target_idx]
                .skills
                .iter()
                .position(|b| b.skill_id == sk.skill_id)
        });
    let mut combined_effects = skill_effects_of(state, pi, user_idx, skill_idx);
    if !branch_effects.is_empty() {
        combined_effects.extend(branch_effects);
    }
    let params = ExecParams {
        team,
        self_idx: user_idx,
        opp_idx: target_idx,
        self_skill_idx: skill_idx,
        opp_skill_idx,
        effects: combined_effects,
        turn: state.turn,
        is_first,
        opp_switched: opponent_switched,
        was_countered: _is_countered,
        counter_succeeded: _countered_skill.is_some(),
        skill_index: skill_idx as i64,
        devotion_triggered,
        damage_taken_this_turn: 0,
        prev_skill_type: String::new(),
        prev_damage_taken_self: false,
        prev_damage_taken_opp: false,
        skill_name: bs.name(),
        skill: skill_header_of(state, pi, user_idx, skill_idx),
    };
    if std::env::var("ROCO_DEBUG_DMG").is_ok() {
        eprintln!(
            "[rust exec-vm] turn={} team={} skill={} opp_switched={} first={}",
            state.turn, team, bs.name(), opponent_switched, is_first,
        );
    }
    if !saved_choices.is_empty() {
        state.last_choice_execution = Some(crate::battle_state::LastChoiceExecution {
            choices: saved_choices,
            branch: chosen_branch_idx,
            skill_name: bs.name(),
        });
    }
    let journal = engine.execute_skill(state, rng, &params);

    // 「选择」分支使用计数（对齐 battle.py:2048-2057）
    if !choice_names.is_empty() {
        let tc = state.team_counters.entry(team.to_string()).or_default();
        *tc.entry(format!("choice_used:{chosen_branch_name}")).or_insert(0) += 1;
        *state.players[pi].team[user_idx]
            .counters
            .entry("choice_skill_used".to_string())
            .or_insert(0) += 1;
        if choice_names.len() > 1
            && choice_names
                .iter()
                .all(|n| tc.get(&format!("choice_used:{n}")).copied().unwrap_or(0) > 0)
        {
            *tc.entry("choice_pair".to_string()).or_insert(0) += 1;
            for n in &choice_names {
                tc.insert(format!("choice_used:{n}"), 0);
            }
        }
    }

    // 恢复奉献 modifiers
    if devotion_triggered {
        let user = &mut state.players[pi].team[user_idx];
        for (key, v) in &devotion_saved {
            user.modifiers.insert(key.clone(), *v);
        }
        for key in ["combo", "life_drain", "power", "energy_cost"] {
            if !devotion_saved.iter().any(|(k, _)| k == key) {
                user.modifiers.remove(key);
            }
        }
    }

    // Escape 处理（py battle.py 1509-1529：urgent → 立即随机换；否则挂起）
    for m in &journal {
        if let Mutation::Escape { inherit, urgent, .. } = m {
            if std::env::var("ROCO_DEBUG_DMG").is_ok() {
                eprintln!("[rust escape-immediate] turn={} team={} user={} urgent={}",
                    state.turn, team, user_idx, urgent);
            }
            if *urgent {
                handle_escape(state, engine, rng, team, user_idx, *inherit, true);
            } else {
                let user_name = state.players[pi].team[user_idx].name();
                state.pending_escape = Some(crate::battle_state::PendingEscape {
                    team: team.to_string(),
                    sprite_idx: user_idx,
                    user_name,
                    inherit: *inherit,
                    urgent: false,
                });
            }
            break;
        }
    }

    // 后处理
    {
        let user = &mut state.players[pi].team[user_idx];
        user.first_action = false;
        user.first_action_battle = false;
        let remaining = user.modifiers.get("_burst_extended").copied().unwrap_or(0.0);
        if remaining > 0.0 {
            user.first_action = true;
            user.modifiers.insert("_burst_extended".into(), remaining - 1.0);
        }
        user.remove_effect("charged", "state");
        user.release_intel_states("action");
    }

    // 防御技能冷却
    if bs.base.skill_type == "防御" {
        if let Some(b) = state.players[pi].team[user_idx].skills.get_mut(skill_idx) {
            b.cooldown = 2;
        }
    }

    // counters（按生效属性计数）
    let eff_element = bs.element();
    let eff_name = bs.name();
    if !eff_element.is_empty() {
        let c = state.team_counters.entry(team.to_string()).or_default();
        *c.entry(format!("element:{eff_element}")).or_insert(0) += 1;
        let seen_key = format!("elem_seen:{eff_element}:{eff_name}");
        let first_seen = state.players[pi].team[user_idx].counters.get(&seen_key).copied().unwrap_or(0) == 0;
        if first_seen {
            state.players[pi].team[user_idx].inc_counter(&seen_key, 1);
            let c2 = state.team_counters.entry(team.to_string()).or_default();
            *c2.entry(format!("distinct_elem:{eff_element}")).or_insert(0) += 1;
        }
        let el_key = format!("used_elem:{eff_element}");
        if state.players[pi].team[user_idx].counters.get(&el_key).copied().unwrap_or(0) == 0 {
            state.players[pi].team[user_idx].inc_counter(&el_key, 1);
        }
        *state.turn_elements[pi].entry(eff_element.clone()).or_insert(0) += 1;
    }
    let st = record_skill_type(&engine.data_dir, &eff_name)
        .unwrap_or_else(|| bs.effective_base().skill_type.clone());
    if st == "防御" {
        let c = state.team_counters.entry(team.to_string()).or_default();
        *c.entry("defense_skill".into()).or_insert(0) += 1;
    } else if !matches!(st.as_str(), "物攻" | "魔攻" | "动态攻击") {
        let c = state.team_counters.entry(team.to_string()).or_default();
        *c.entry("status_skill".into()).or_insert(0) += 1;
    }

    // 龙噬印记等「释放指定能耗技能后获得双攻增益」印记触发
    if !state.players[pi].team[user_idx].is_fainted() {
        let marks = state.globals.mark_effects.get(team).cloned().unwrap_or_default();
        let user = &mut state.players[pi].team[user_idx];
        for mk in &marks {
            if mk.stacks > 0 && mk.trigger_energy_cost > 0 && cost == mk.trigger_energy_cost && mk.trigger_dual_atk_steps != 0 {
                let steps = mk.trigger_dual_atk_steps * mk.stacks;
                user.add_effect(Effect {
                    name: format!("{}·物攻↑", mk.name),
                    source: mk.name.clone(),
                    scope: "battlefield".into(),
                    ttl: 0,
                    cooldown: 0,
                    kind: EffectKind::StatBuff {
                        stat_key: "atk".into(),
                        steps,
                        display_mult: None,
                        display_value: None,
                        is_inherent: false,
                    },
                });
                user.add_effect(Effect {
                    name: format!("{}·魔攻↑", mk.name),
                    source: mk.name.clone(),
                    scope: "battlefield".into(),
                    ttl: 0,
                    cooldown: 0,
                    kind: EffectKind::StatBuff {
                        stat_key: "sp_atk".into(),
                        steps,
                        display_mult: None,
                        display_value: None,
                        is_inherent: false,
                    },
                });
            }
        }
    }

    state.turn_skills[pi] = Some(crate::battle_state::TurnSkillInfo {
        name: eff_name,
        element: eff_element,
        skill_type: st,
        energy_cost: Some(cost),
    });
    state.turn_energy[pi] += cost.max(0);
    if let Some(si) = action.skill_index {
        // 过山车等技能轮转可能已移动本技能槽位，按 skill_id 找实际位置
        let actual_slot = state.players[pi].team[user_idx]
            .skills
            .iter()
            .position(|s| s.skill_id == bs.skill_id)
            .unwrap_or(si);
        crate::mechanisms::apply_after_use(state, team, user_idx, actual_slot, rng);
    }
    crate::mechanisms::refresh(state, engine, rng);
}

pub(super) fn record_skill_type(data_dir: &std::path::Path, name: &str) -> Option<String> {
    use std::collections::HashMap;
    use std::sync::{Mutex, OnceLock};
    static CACHE: OnceLock<Mutex<HashMap<String, Option<String>>>> = OnceLock::new();
    let map = CACHE.get_or_init(|| Mutex::new(HashMap::new()));
    if let Ok(guard) = map.lock() {
        if let Some(v) = guard.get(name) {
            return v.clone();
        }
    }
    let path = data_dir.join("skills").join(format!("{name}.json"));
    let val = std::fs::read_to_string(&path)
        .ok()
        .and_then(|s| serde_json::from_str::<J>(&s).ok())
        .and_then(|j| j.get("skill_type").and_then(|x| x.as_str()).map(String::from));
    if let Ok(mut guard) = map.lock() {
        guard.insert(name.to_string(), val.clone());
    }
    val
}

pub(super) fn skill_effects_of(state: &BattleState, pi: usize, si: usize, skill_i: usize) -> Vec<J> {
    // Rust 解释器直接吃原始 JSON；Replaced-by 场景取替换技能的效果
    if let Some(bs) = state.players[pi].team[si].skills.get(skill_i) {
        return bs.replaced_by.as_ref().map(|r| r.effects.clone()).unwrap_or_else(|| bs.base.effects.clone());
    }
    vec![]
}

pub(super) fn skill_header_of(state: &BattleState, pi: usize, si: usize, skill_i: usize) -> Option<J> {
    // InjectHitPass 需要的技能级字段：使用 BattleSkill 含 modifiers 后的有效值
    let bs = state.players[pi].team[si].skills.get(skill_i)?;
    Some(serde_json::json!({
        "skill_type": bs.skill_type(),
        "power": bs.power(),
        "element": bs.element(),
        "combo": bs.combo(),
    }))
}

pub(super) fn bs_is_defense_of(state: &BattleState, pi: usize, si: usize, skill_i: usize) -> bool {
    state.players[pi].team[si].skills.get(skill_i).map(|b| b.is_defense()).unwrap_or(false)
}

pub(super) fn gate_charge(
    state: &mut BattleState,
    pi: usize,
    user_idx: usize,
    bs: &BattleSkill,
    skill_idx: usize,
) -> GateCharge {
    let effects_iter = bs
        .base
        .effects
        .iter()
        .chain(bs.replaced_by.iter().flat_map(|r| r.effects.iter()));
    let mut has_charge_iter = effects_iter;
    let has_charge = has_charge_iter.any(json_has_charge);

    let user = &state.players[pi].team[user_idx];
    let is_charging = user.charging;
    let charged_idx = user.charged_skill_ref.and_then(|sid| {
        user.skills.iter().position(|b| b.skill_id == sid)
    });

    if is_charging && has_charge && charged_idx == Some(skill_idx) {
        // 释放蓄力
        let user = &mut state.players[pi].team[user_idx];
        user.charging = false;
        user.charged_skill_ref = None;
        user.remove_effect("charging", "state");
        user.add_effect(Effect {
            name: "charged".into(),
            source: "charge".into(),
            scope: "battlefield".into(),
            ttl: 0,
            cooldown: 0,
            kind: EffectKind::State {
                state_type: "charged".into(),
                params: J::Null,
            },
        });
        return GateCharge::Pass;
    }
    if is_charging {
        let usable_while = bs.base.usable_while_charging;
        let any_skill = user
            .modifiers
            .get("charge_any_skill")
            .copied()
            .unwrap_or(0.0)
            > 0.0;
        if usable_while || any_skill {
            let user = &mut state.players[pi].team[user_idx];
            user.charging = false;
            user.charged_skill_ref = None;
            user.remove_effect("charging", "state");
            return GateCharge::Pass;
        }
        return GateCharge::Blocked;
    }
    if has_charge {
        let pre_charged = user
            .modifiers
            .get("pre_charged")
            .copied()
            .unwrap_or(0.0);
        if pre_charged > 0.0 {
            let user = &mut state.players[pi].team[user_idx];
            let left = pre_charged - 1.0;
            if left <= 0.0 {
                user.modifiers.remove("pre_charged");
            } else {
                user.modifiers.insert("pre_charged".into(), left);
            }
            user.add_effect(Effect {
                name: "charged".into(),
                source: "charge".into(),
                scope: "battlefield".into(),
                ttl: 0,
                cooldown: 0,
                kind: EffectKind::State {
                    state_type: "charged".into(),
                    params: J::Null,
                },
            });
            return GateCharge::Pass;
        }
        let user = &mut state.players[pi].team[user_idx];
        user.charging = true;
        user.charged_skill_ref = Some(bs.skill_id);
        user.charged_skill_index = skill_idx as i64;
        user.add_effect(Effect {
            name: "charging".into(),
            source: "charge".into(),
            scope: "persistent".into(),
            ttl: 0,
            cooldown: 0,
            kind: EffectKind::State {
                state_type: "charging".into(),
                params: J::Null,
            },
        });
        return GateCharge::EnterCharge;
    }
    GateCharge::Pass
}

pub(super) fn json_has_charge(e: &J) -> bool {
    match e {
        J::Object(o) => {
            if o.get("op").and_then(|x| x.as_str()) == Some("charge") {
                return true;
            }
            o.values().any(json_has_charge)
        }
        J::Array(a) => a.iter().any(json_has_charge),
        _ => false,
    }
}

pub(super) enum GateCharge {
    EnterCharge,
    Blocked,
    Pass,
}

pub(super) fn get_skill(state: &BattleState, team: &str, action: &Action) -> Option<BattleSkill> {
    if action.kind != "skill" {
        return None;
    }
    let i = action.skill_index?;
    let pi = if team == "A" { 0 } else { 1 };
    state.players[pi].active().skills.get(i).cloned()
}

pub(super) fn priority_mod_of(state: &BattleState, team: &str) -> i64 {
    let pi = if team == "A" { 0 } else { 1 };
    let sprite = state.players[pi].active();
    sprite.sum_steps("priority")
}

pub(super) fn resolve_counter(atk: &BattleSkill, def: &BattleSkill) -> bool {
    match def.counter().as_str() {
        "攻击" => atk.is_attack(),
        "防御" => atk.is_defense(),
        "状态" => atk.is_status(),
        _ => false,
    }
}

pub(crate) fn skill_energy_cost(
    state: &BattleState,
    team: &str,
    user_idx: usize,
    skill: &BattleSkill,
    skill_index: usize,
) -> i64 {
    let pi = if team == "A" { 0 } else { 1 };
    let user = &state.players[pi].team[user_idx];
    let mut cost = skill.energy_cost();
    let ec_mod = user.modifiers.get("energy_cost").copied().unwrap_or(0.0);
    if ec_mod != 0.0 {
        cost += crate::damage::py_round(ec_mod);
    }
    let ec_mult = user.modifiers.get("energy_cost_mult").copied().unwrap_or(0.0);
    if ec_mult != 0.0 {
        cost = crate::damage::py_round(cost as f64 * (1.0 + ec_mult));
    }
    // 轴承支撑（相邻同名技能）
    for offset in [-1i64, 1i64] {
        let ni = skill_index as i64 + offset;
        if ni >= 0 && (ni as usize) < user.skills.len()
            && user.skills[ni as usize].name() == "轴承支撑"
        {
            cost -= 1;
            break;
        }
    }
    // 天气能耗修正（沙暴地系 ×0.5）
    if !skill.base.element.is_empty() && !state.globals.weather.is_empty() {
        let w = crate::cond::normalize_weather(&state.globals.weather);
        if w == "sand" && skill.base.element.contains('地') {
            cost = crate::damage::py_round(cost as f64 * 0.5);
        }
    }
    let is_atk = skill.is_attack();
    let mark_mod: i64 = state
        .globals
        .mark_effects
        .get(team)
        .map(|marks| {
            marks
                .iter()
                .filter(|mk| mk.energy_mod != 0 && (mk.condition != "is_attack" || is_atk))
                .map(|mk| mk.energy_mod * mk.stacks)
                .sum()
        })
        .unwrap_or(0);
    cost -= mark_mod;
    if skill.morph_temp {
        cost -= 1;
    } else if skill.replaced_by.is_some() {
        cost += skill.henshin_cost_delta();
    }
    cost.max(0)
}
