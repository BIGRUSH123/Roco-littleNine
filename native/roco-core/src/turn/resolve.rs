//! turn::resolve ? ??????????????/????????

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

pub(super) fn phase_turn_start(state: &mut BattleState, engine: &mut VmEngine, rng: &mut PyRandom) {
    // 入梦等下回合回复能量修正武装（对齐 battle.py:1255-1257）
    for pi in 0..2 {
        for sprite in state.players[pi].team.iter_mut() {
            sprite.arm_pending_energy_gain();
        }
    }
    // 延迟效果结算
    for team in ["A", "B"] {
        let pi = if team == "A" { 0 } else { 1 };
        let ai = state.players[pi].active_index;
        if !state.players[pi].team[ai].is_fainted() {
            state.players[pi].team[ai].process_pending_effects();
        }
    }
    // trait turn_start（逐方触发 turn_start 观察者）
    for team in ["A", "B"] {
        let pi = if team == "A" { 0 } else { 1 };
        let ai = state.players[pi].active_index;
        if state.players[pi].team[ai].is_fainted() {
            continue;
        }
        if state.players[pi].team[ai].trait_suppressed {
            continue;
        }
        let opp_team = if team == "A" { "B" } else { "A" };
        let opp_pi = if team == "A" { 1 } else { 0 };
        let opp_ai = state.players[opp_pi].active_index;
        let ctx = crate::snapshot::build_ctx(
            state,
            &crate::snapshot::BuildCtxOpts {
                team: team_key(team),
                self_idx: ai,
                opp_idx: opp_ai,
                turn: state.turn,
                ..Default::default()
            },
        );
        engine.fire_trigger("turn_start", state, &ctx, team_key(team), ai, opp_ai, None, rng);
    }
    // 传动（双方）——turn_start 路径：传动后按 "turn_start" 重新投影
    for team in ["A", "B"] {
        apply_transmission(state, engine, rng, team, "turn_start");
    }
    // 不朽：力竭后 3 回合复活
    for pi in 0..2 {
        let team_key_s = if pi == 0 { "A" } else { "B" };
        for i in 0..state.players[pi].team.len() {
            let sprite = &mut state.players[pi].team[i];
            if !sprite.is_fainted() {
                continue;
            }
            let faint_turn = sprite
                .counters
                .get("_faint_turn")
                .copied()
                .unwrap_or(0);
            if faint_turn <= 0 || state.turn - faint_turn < 3 {
                continue;
            }
            let sprite = &mut state.players[pi].team[i];
            sprite.current_hp = sprite.max_hp.max(1);
            sprite.energy = (sprite.energy + 3).min(5);
            sprite.counters.insert("_faint_turn".into(), 0);
            let ai = state.players[pi].active_index;
            if state.players[pi].team[ai].is_fainted() && i != ai {
                state.players[pi].active_index = i;
                let ni = state.players[pi].active_index;
                let new = &mut state.players[pi].team[ni];
                new.clear_effects("battlefield");
                new.entry_turn = state.turn;
                new.first_action = true;
                new.inc_counter("times_entered", 1);
            }
        }
        let _ = team_key_s;
    }
    // 变身（复写）每回合重掷 + aura 重算
    for team in ["A", "B"] {
        let pi = if team == "A" { 0 } else { 1 };
        let ai = state.players[pi].active_index;
        if !state.players[pi].team[ai].is_fainted() {
            crate::mechanisms::apply_henshin(state, team, rng);
        }
    }
    crate::mechanisms::refresh(state, engine, rng);
}

pub(super) fn team_key(t: &str) -> &'static str {
    if t == "A" { "A" } else { "B" }
}

// ── 阶段 3：行动结算 ──

#[allow(clippy::too_many_arguments)]
pub(super) fn phase_resolve(
    state: &mut BattleState,
    engine: &mut VmEngine,
    rng: &mut PyRandom,
    repl: &mut dyn ReplacementPolicy,
    action_a: Action,
    action_b: Action,
) {
    let a_kind = action_a.kind;
    let b_kind = action_b.kind;

    // 双方换宠 → 随机先后（py：第二换受 is_finished 门——winner 或回数上限）
    if a_kind == "switch" && b_kind == "switch" {
        let a_first = rng.random() < 0.5;
        if a_first {
            resolve_switch(state, engine, rng, repl, "A", action_a.switch_index);
            if state.winner.is_none() && state.turn < MAX_TURNS {
                resolve_switch(state, engine, rng, repl, "B", action_b.switch_index);
            }
        } else {
            resolve_switch(state, engine, rng, repl, "B", action_b.switch_index);
            if state.winner.is_none() && state.turn < MAX_TURNS {
                resolve_switch(state, engine, rng, repl, "A", action_a.switch_index);
            }
        }
        if state.winner.is_none() && state.turn < MAX_TURNS {
            resolve_swift_both(state, engine, rng, repl);
        }
        return;
    }
    if a_kind == "switch" {
        resolve_switch(state, engine, rng, repl, "A", action_a.switch_index);
        if state.winner.is_none() && state.turn < MAX_TURNS {
            let opp_pi = 1;
            let ai = state.players[opp_pi].active_index;
            if !state.players[opp_pi].team[ai].is_fainted() {
                resolve_after_switch(state, engine, rng, repl, "A", "B", action_b);
            }
        }
        return;
    }
    if b_kind == "switch" {
        resolve_switch(state, engine, rng, repl, "B", action_b.switch_index);
        if state.winner.is_none() && state.turn < MAX_TURNS {
            let opp_pi = 0;
            let ai = state.players[opp_pi].active_index;
            if !state.players[opp_pi].team[ai].is_fainted() {
                resolve_after_switch(state, engine, rng, repl, "B", "A", action_a);
            }
        }
        return;
    }
    resolve_both_skills(state, engine, rng, repl, action_a, action_b);
}

#[allow(clippy::too_many_arguments)]
pub(super) fn resolve_both_skills(
    state: &mut BattleState,
    engine: &mut VmEngine,
    rng: &mut PyRandom,
    repl: &mut dyn ReplacementPolicy,
    action_a: Action,
    action_b: Action,
) {
    let skill_a = get_skill(state, "A", &action_a);
    let skill_b = get_skill(state, "B", &action_b);
    // py battle.py 1381-1382：技能执行前预登记双方本回合技能名（供 skill_filter:"others" 等查询对手当前技能）
    state.turn_skills[0] = Some(crate::battle_state::TurnSkillInfo {
        name: skill_a.as_ref().map(|s| s.name()).unwrap_or_default(),
        element: String::new(),
        skill_type: String::new(),
        energy_cost: None,
    });
    state.turn_skills[1] = Some(crate::battle_state::TurnSkillInfo {
        name: skill_b.as_ref().map(|s| s.name()).unwrap_or_default(),
        element: String::new(),
        skill_type: String::new(),
        energy_cost: None,
    });
    // 回合开始时的在场精灵下标（py s_a/s_b 对象引用；post_counter 用）
    let a_idx0 = state.players[0].active_index;
    let b_idx0 = state.players[1].active_index;

    let mut counter_a = false;
    let mut counter_b = false;
    if let (Some(sa), Some(sb)) = (&skill_a, &skill_b) {
        if sa.cooldown <= 0 {
            counter_a = resolve_counter(sb, sa);
        }
        if sb.cooldown <= 0 {
            counter_b = resolve_counter(sa, sb);
        }
    }
    let countered = counter_a || counter_b;
    if std::env::var("ROCO_DEBUG_DMG").is_ok() {
        let info = |s: &Option<BattleSkill>| match s {
            Some(b) => format!(
                "id={} cd={} atk={} def={} sta={} counter_len={}",
                b.skill_id, b.cooldown, b.is_attack(), b.is_defense(), b.is_status(),
                b.counter().chars().count(),
            ),
            None => "-".into(),
        };
        eprintln!(
            "[rust counter] turn={} A=[{}] B=[{}] counter_a={} counter_b={}",
            state.turn, info(&skill_a), info(&skill_b), counter_a, counter_b,
        );
    }

    if countered {
        // 对齐 Python battle.py 1401-1460：应对成功 → 应对方先手（is_first=true），
        // 另一方后手（is_first=false）；双方同时应对成功则退回先手度/速度比较。
        let first_team: &'static str = if counter_a && !counter_b {
            "A"
        } else if counter_b && !counter_a {
            "B"
        } else {
            let priority_of = |state: &BattleState, team: &str, action: &Action| -> i64 {
                if action.kind == "gather" { return 0; }
                get_skill(state, team, action).map(|sk| sk.priority()).unwrap_or(0)
                    + priority_mod_of(state, team)
            };
            let pa = priority_of(state, "A", &action_a);
            let pb = priority_of(state, "B", &action_b);
            if pa > pb {
                "A"
            } else if pb > pa {
                "B"
            } else {
                let speed = |state: &BattleState, team: &str| -> i64 {
                    let pi = if team == "A" { 0 } else { 1 };
                    let sprite = state.players[pi].active();
                    let penalty: i64 = state.globals.mark_effects.get(team)
                        .map(|ms| ms.iter().filter(|m| m.speed_penalty > 0).map(|m| m.speed_penalty * m.stacks).sum())
                        .unwrap_or(0);
                    sprite.effective_stat("speed") - penalty
                };
                let sa = speed(state, "A");
                let sb = speed(state, "B");
                let is_dream = crate::cond::normalize_weather(&state.globals.weather) == "dream";
                if sa != sb {
                    if (is_dream && sa < sb) || (!is_dream && sa > sb) { "A" } else { "B" }
                } else if rng.random() < 0.5 {
                    "A"
                } else {
                    "B"
                }
            }
        };
        let second_team: &'static str = if first_team == "A" { "B" } else { "A" };
        let second_pi = if second_team == "A" { 0 } else { 1 };
        let second_before = state.players[second_pi].active_index;

        let (first_action, second_action) = if first_team == "A" {
            (&action_a, &action_b)
        } else {
            (&action_b, &action_a)
        };
        let first_is_countered = if first_team == "A" { counter_b } else { counter_a };
        let second_is_countered = if first_team == "A" { counter_a } else { counter_b };
        let first_countered_skill = if first_team == "A" {
            if counter_a { skill_b.clone() } else { None }
        } else {
            if counter_b { skill_a.clone() } else { None }
        };
        let second_countered_skill = if second_team == "A" {
            if counter_a { skill_b.clone() } else { None }
        } else {
            if counter_b { skill_a.clone() } else { None }
        };
        let first_countering_skill = if first_team == "A" {
            if counter_b { skill_b.clone() } else { None }
        } else {
            if counter_a { skill_a.clone() } else { None }
        };
        let second_countering_skill = if second_team == "A" {
            if counter_b { skill_b.clone() } else { None }
        } else {
            if counter_a { skill_a.clone() } else { None }
        };

        execute_skill_vm(
            state, engine, rng, first_team, first_action,
            first_is_countered, first_countered_skill, first_countering_skill,
            true, false, None,
        );
        check_faint_interrupt(state, engine, rng, repl, first_team);
        check_faint_interrupt(state, engine, rng, repl, second_team);
        if state.winner.is_none() && state.turn < MAX_TURNS {
            let second_now = state.players[second_pi].active_index;
            let second_fainted = state.players[second_pi].team[second_now].is_fainted();
            if !second_fainted && second_now == second_before {
                execute_skill_vm(
                    state, engine, rng, second_team, second_action,
                    second_is_countered, second_countered_skill, second_countering_skill,
                    false, false, None,
                );
                check_faint_interrupt(state, engine, rng, repl, second_team);
            }
        }
        if counter_a {
            fire_post_counter(state, engine, rng, "A", a_idx0, b_idx0, skill_a.as_ref().map(|s| s.skill_id));
        }
        if counter_b {
            fire_post_counter(state, engine, rng, "B", b_idx0, a_idx0, skill_b.as_ref().map(|s| s.skill_id));
        }
        return;
    }
    // 优先级 → 速度 → 随机
    let priority_of = |state: &BattleState, team: &str, action: &Action| -> i64 {
        if action.kind == "gather" {
            return 0;
        }
        get_skill(state, team, action)
            .map(|sk| sk.priority())
            .unwrap_or(0)
            + priority_mod_of(state, team)
    };
    let priority_a = priority_of(state, "A", &action_a);
    let priority_b = priority_of(state, "B", &action_b);

    let (first_team, first_action, second_team, second_action) = if priority_a > priority_b {
        ("A", action_a, "B", action_b)
    } else if priority_b > priority_a {
        ("B", action_b, "A", action_a)
    } else {
        let speed = |state: &BattleState, team: &str| -> i64 {
            let pi = if team == "A" { 0 } else { 1 };
            let sprite = state.players[pi].active();
            let penalty: i64 = state
                .globals
                .mark_effects
                .get(team)
                .map(|marks| {
                    marks
                        .iter()
                        .filter(|m| m.speed_penalty != 0)
                        .map(|m| m.speed_penalty * m.stacks)
                        .sum()
                })
                .unwrap_or(0);
            sprite.effective_stat("speed") - penalty
        };
        let speed_a = speed(state, "A");
        let speed_b = speed(state, "B");
        let is_dream = crate::cond::normalize_weather(&state.globals.weather) == "dream";
        if speed_a != speed_b {
            let a_first = if is_dream { speed_a < speed_b } else { speed_a > speed_b };
            if a_first {
                ("A", action_a, "B", action_b)
            } else {
                ("B", action_b, "A", action_a)
            }
        } else if rng.random() < 0.5 {
            ("A", action_a, "B", action_b)
        } else {
            ("B", action_b, "A", action_a)
        }
    };

    let second_pi = if second_team == "A" { 0 } else { 1 };
    let second_sprite_before = state.players[second_pi].active_index;

    // py：opp_skill_for_first = 对手（后手）的技能；反之亦然
    let opp_skill_for_first = if first_team == "A" { skill_b.clone() } else { skill_a.clone() };
    let opp_skill_for_second = if second_team == "A" { skill_b.clone() } else { skill_a.clone() };
    execute_skill_vm(
        state, engine, rng, first_team, &first_action,
        false, None, None, true, false, opp_skill_for_first,
    );
    // py 1150-1151：先手后双方各查一次
    check_faint_interrupt(state, engine, rng, repl, first_team);
    check_faint_interrupt(state, engine, rng, repl, second_team);

    // py 1159-1162：is_finished（winner 或回数上限）或后手已换/已倒 → 跳过；
    // 后手执行后仅查后手方
    let mut ran_second = false;
    if state.winner.is_none() && state.turn < MAX_TURNS {
        let second_now = state.players[second_pi].active_index;
        let second_fainted = state.players[second_pi].team[second_now].is_fainted();
        if !second_fainted && second_now == second_sprite_before {
            ran_second = true;
            execute_skill_vm(
                state, engine, rng, second_team, &second_action,
                false, None, None, false, false, opp_skill_for_second,
            );
            check_faint_interrupt(state, engine, rng, repl, second_team);
        }
    }
    if std::env::var("ROCO_DEBUG_DMG").is_ok() {
        eprintln!(
            "[rust resolve] turn={} first={} first_act={}/{:?} second={} second_act={}/{:?} \
             sec_before={} sec_now={} ran_second={} winner={:?}",
            state.turn,
            first_team,
            first_action.kind,
            first_action.skill_index,
            second_team,
            second_action.kind,
            second_action.skill_index,
            second_sprite_before,
            state.players[second_pi].active_index,
            ran_second,
            state.winner,
        );
    }
}

pub(super) fn resolve_after_switch(
    state: &mut BattleState,
    engine: &mut VmEngine,
    rng: &mut PyRandom,
    repl: &mut dyn ReplacementPolicy,
    switch_team: &'static str,
    opp_team: &'static str,
    opp_action: Action,
) {
    let switch_pi = if switch_team == "A" { 0 } else { 1 };
    let new_fainted = state.players[switch_pi].active().is_fainted();
    if new_fainted {
        return;
    }
    // 迅捷技能（对齐 battle.py::_find_first_swift_skill）
    let swift_idx = find_first_swift_skill(state.players[switch_pi].active());
    match swift_idx {
        None => {
            execute_skill_vm(
                state, engine, rng, opp_team, &opp_action,
                false, None, None, true, true, None,
            );
        }
        Some(si) => {
            let swift_bs = state.players[switch_pi].active().skills[si].clone();
            let opp_bs = if opp_action.kind == "skill" {
                get_skill(state, opp_team, &opp_action)
            } else {
                None
            };
            let swift_countered_opp = opp_bs
                .as_ref()
                .map(|ob| ob.cooldown <= 0 && resolve_counter(ob, &swift_bs))
                .unwrap_or(false);
            let swift_action =
                Action { kind: "skill", skill_index: Some(si), switch_index: None, branch: None };
            execute_skill_vm(
                state, engine, rng, switch_team, &swift_action,
                false,
                if swift_countered_opp { opp_bs.clone() } else { None },
                None,
                true, false, None,
            );
            check_faint_interrupt(state, engine, rng, repl, switch_team);
            check_faint_interrupt(state, engine, rng, repl, opp_team);
            if state.winner.is_none() {
                let opp_pi = if opp_team == "A" { 0 } else { 1 };
                let opp_active = state.players[opp_pi].active_index;
                let opp_fainted = state.players[opp_pi].team[opp_active].is_fainted();
                if !opp_fainted {
                    execute_skill_vm(
                        state, engine, rng, opp_team, &opp_action,
                        swift_countered_opp,
                        None,
                        if swift_countered_opp { Some(swift_bs) } else { None },
                        !swift_countered_opp, true, None,
                    );
                }
            }
        }
    }
}

pub(super) fn find_first_swift_skill(sprite: &crate::battle_state::Sprite) -> Option<usize> {
    for (i, bs) in sprite.skills.iter().enumerate() {
        if bs.sealed || bs.cooldown > 0 {
            continue;
        }
        let has_swift = bs.modifiers.get("swift").copied().unwrap_or(0.0) != 0.0
            || bs.base.tag == "迅捷";
        if !has_swift {
            continue;
        }
        if bs.energy_cost() > sprite.energy {
            continue;
        }
        return Some(i);
    }
    None
}

pub(super) fn resolve_swift_both(
    state: &mut BattleState,
    engine: &mut VmEngine,
    rng: &mut PyRandom,
    repl: &mut dyn ReplacementPolicy,
) {
    let sw_a = find_first_swift_skill(state.players[0].active());
    let sw_b = find_first_swift_skill(state.players[1].active());
    let mut order: Vec<(&'static str, usize)> = Vec::new();
    if let Some(ia) = sw_a { order.push(("A", ia)); }
    if let Some(ib) = sw_b { order.push(("B", ib)); }
    if order.is_empty() {
        return;
    }
    if order.len() == 2 {
        let speed_of = |st: &BattleState, t: &str| -> i64 {
            let pi = if t == "A" { 0 } else { 1 };
            let sp = st.players[pi].active();
            let pen: i64 = st.globals.mark_effects.get(t)
                .map(|ms| ms.iter().filter(|m| m.speed_penalty > 0).map(|m| m.speed_penalty * m.stacks).sum())
                .unwrap_or(0);
            sp.effective_stat("speed") - pen
        };
        let sa = speed_of(state, "A");
        let sb = speed_of(state, "B");
        if sb > sa {
            order.reverse();
        }
    }
    let mut first_bs: Option<BattleSkill> = None;
    let mut first_team: Option<&'static str> = None;
    for (team, idx) in order {
        let pi = if team == "A" { 0 } else { 1 };
        let other_team = if team == "A" { "B" } else { "A" };
        if state.winner.is_some() || state.players[pi].active().is_fainted() {
            break;
        }
        let bs = state.players[pi].active().skills[idx].clone();
        let countered = first_bs.as_ref().map(|fb| first_team != Some(team) && resolve_counter(fb, &bs)).unwrap_or(false);
        let countered_skill = first_bs.as_ref().and_then(|fb| {
            if first_team != Some(team) && resolve_counter(&bs, fb) { Some(bs.clone()) } else { None }
        });
        let act = Action { kind: "skill", skill_index: Some(idx), switch_index: None, branch: None };
        execute_skill_vm(
            state, engine, rng, team, &act,
            countered,
            countered_skill,
            if countered { first_bs.clone() } else { None },
            first_team.is_none() || first_team == Some(team),
            false,
            None,
        );
        check_faint_interrupt(state, engine, rng, repl, team);
        check_faint_interrupt(state, engine, rng, repl, other_team);
        if first_bs.is_none() {
            first_bs = Some(bs);
            first_team = Some(team);
        }
    }
}
