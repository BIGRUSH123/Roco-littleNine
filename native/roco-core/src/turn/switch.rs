//! 换宠、入场/离场、力竭与逃脱处理（自 turn.rs 拆分）。

use super::*;

// ── 换宠 / 力竭 ──

pub(super) fn resolve_switch(
    state: &mut BattleState,
    engine: &mut VmEngine,
    rng: &mut PyRandom,
    repl: &mut dyn ReplacementPolicy,
    team: &'static str,
    switch_index: Option<usize>,
) {
    let Some(new_index) = switch_index else { return };
    let pi = if team == "A" { 0 } else { 1 };
    let old_idx = state.players[pi].active_index;
    if new_index >= state.players[pi].team.len() {
        return;
    }
    if state.players[pi].team[new_index].is_fainted() {
        return;
    }
    // 换宠打断蓄力（py battle.py _cancel_charge：属性与 StateEffect("charging") 一起清）
    state.players[pi].team[old_idx].charging = false;
    state.players[pi].team[old_idx].charged_skill_ref = None;
    state.players[pi].team[old_idx].remove_effect("charging", "state");

    state.players[pi].active_index = new_index;
    // 特性顶层 `on_leave_exchange_hp_ratio`：离场者与换入者交换血量百分比
    if old_idx != new_index {
        let can_swap = {
            let old = &state.players[pi].team[old_idx];
            let new = &state.players[pi].team[new_index];
            !old.trait_suppressed
                && !old.is_fainted()
                && !new.is_fainted()
                && engine
                    .trait_json(&old.species.ability)
                    .and_then(|d| d.get("on_leave_exchange_hp_ratio").and_then(|x| x.as_bool()))
                    .unwrap_or(false)
        };
        if can_swap {
            let r1 = state.players[pi].team[old_idx].current_hp as f64
                / state.players[pi].team[old_idx].max_hp.max(1) as f64;
            let r2 = state.players[pi].team[new_index].current_hp as f64
                / state.players[pi].team[new_index].max_hp.max(1) as f64;
            let old_max = state.players[pi].team[old_idx].max_hp;
            let new_max = state.players[pi].team[new_index].max_hp;
            state.players[pi].team[old_idx].current_hp =
                crate::damage::py_round(old_max as f64 * r2).max(1);
            state.players[pi].team[new_index].current_hp =
                crate::damage::py_round(new_max as f64 * r1).max(1);
        }
    }
    enter_sprite(state, engine, rng, team, new_index, true);
    // team counter: enemy switch（搜刮 等 pre-entry accumulator）
    let opp_team_key = if team == "A" { "B" } else { "A" };
    let counters = state.team_counters.entry(opp_team_key.to_string()).or_default();
    *counters.entry("enemy_switch".into()).or_insert(0) += 1;
    *counters.entry("enemy_action".into()).or_insert(0) += 1;
    // post_leave（old 视角）
    let opp_pi = 1 - pi;
    let opp_ai = state.players[opp_pi].active_index;
    let ctx_leave = crate::snapshot::build_ctx(
        state,
        &crate::snapshot::BuildCtxOpts {
            team,
            self_idx: old_idx,
            opp_idx: opp_ai,
            turn: state.turn,
            self_switched: true,
            ..Default::default()
        },
    );
    // 临时自交换视角：post_leave 的 owner 是 old
    engine.fire_trigger("post_leave", state, &ctx_leave, team, old_idx, opp_ai, None, rng);
    apply_pending_entry(state, team, new_index);
    fire_post_entry(state, engine, rng, team, new_index);
    apply_transmission(state, engine, rng, team, "post_entry");
    if !state.players[opp_pi].team[opp_ai].is_fainted() {
        let opp_team = if team == "A" { "B" } else { "A" };
        let ctx_enemy = crate::snapshot::build_ctx(
            state,
            &crate::snapshot::BuildCtxOpts {
                team: opp_team,
                self_idx: opp_ai,
                opp_idx: new_index,
                turn: state.turn,
                opp_switched: true,
                ..Default::default()
            },
        );
        // py：post_enemy_leave 传 leaving_sprite=old（source=sprite_opp 的继承用）
        engine.leaving_loc = Some((pi, old_idx));
        engine.fire_trigger("post_enemy_leave", state, &ctx_enemy, opp_team, opp_ai, new_index, None, rng);
        engine.leaving_loc = None;
    }
    dispatch_leave(state, engine, team, old_idx, false);
    check_faint_interrupt(state, engine, rng, repl, team);
    crate::mechanisms::refresh(state, engine, rng);
}

pub(super) fn enter_sprite(
    state: &mut BattleState,
    engine: &mut VmEngine,
    rng: &mut PyRandom,
    team: &'static str,
    new_index: usize,
    apply_switch_marks: bool,
) {
    let pi = if team == "A" { 0 } else { 1 };
    let opp_pi = 1 - pi;
    let opp_ai = state.players[opp_pi].active_index;
    // 印记入场效果（棘刺/降灵/暗涌）：仅主动换宠入场触发，阵亡补位不触发（py battle_mechanics.py 231-250）
    let (dmg, lost, surge_total) = if apply_switch_marks {
        let new = &state.players[pi].team[new_index];
        let mut d = 0i64;
        let mut l = 0i64;
        let mut s = 0i64;
        if let Some(marks) = state.globals.mark_effects.get(team) {
            for mk in marks {
                if mk.switch_damage_pct != 0.0 {
                    d += crate::damage::py_round(
                        new.max_hp as f64 * mk.switch_damage_pct * mk.stacks as f64,
                    )
                    .max(0);
                }
                if mk.switch_energy_loss != 0 {
                    l += mk.switch_energy_loss * mk.stacks;
                }
                if mk.leave_random_debuffs != 0 {
                    s += mk.leave_random_debuffs * mk.stacks;
                }
            }
        }
        (d, l, s)
    } else {
        (0, 0, 0)
    };
    {
        let turn = state.turn;
        let new = &mut state.players[pi].team[new_index];
        if std::env::var("ROCO_DEBUG_DMG").is_ok() {
            eprintln!(
                "[rust enter] turn={} team={} idx={} name_len={} old_entry={}",
                turn, team, new_index, new.name().chars().count(), new.entry_turn,
            );
        }
        if dmg > 0 {
            new.take_damage(dmg);
        }
        if lost > 0 {
            new.lose_energy(lost);
        }
        new.clear_effects("battlefield");
        new.entry_turn = turn;
        new.first_action = true;
        new.inc_counter("times_entered", 1);
        // 暗涌印记：持有方精灵离场后，换入者获得确定性轮转的随机属性减益（py battle_mechanics.py 156-178）
        if surge_total > 0 && !new.is_fainted() {
            const ROTATION: [&str; 5] = ["atk", "def", "sp_atk", "sp_def", "speed"];
            let base_layers = surge_total / 5;
            let rem = surge_total % 5;
            for offset in 0..5i64 {
                let layers = base_layers + if offset < rem { 1 } else { 0 };
                if layers <= 0 {
                    continue;
                }
                let stat = ROTATION[((turn + offset).rem_euclid(5)) as usize];
                new.add_effect(Effect {
                    name: format!("暗涌·{}↓", stat),
                    source: "暗涌印记".into(),
                    scope: "battlefield".into(),
                    ttl: 0,
                    cooldown: 0,
                    kind: EffectKind::StatBuff {
                        stat_key: stat.into(),
                        steps: -layers,
                        display_mult: None,
                        display_value: None,
                        is_inherent: false,
                    },
                });
            }
        }
    }
    dispatch_entry(state, engine, rng, team);
}

pub(super) fn fire_post_entry(state: &mut BattleState, engine: &mut VmEngine, rng: &mut PyRandom, team: &'static str, idx: usize) {
    let pi = if team == "A" { 0 } else { 1 };
    let opp_pi = 1 - pi;
    let opp_ai = state.players[opp_pi].active_index;
    let ctx = crate::snapshot::build_ctx(
        state,
        &crate::snapshot::BuildCtxOpts {
            team,
            self_idx: idx,
            opp_idx: opp_ai,
            turn: state.turn,
            ..Default::default()
        },
    );
    engine.fire_trigger("post_entry", state, &ctx, team, idx, opp_ai, None, rng);
}

pub(super) fn apply_pending_entry(state: &mut BattleState, team: &str, idx: usize) {
    let pi = if team == "A" { 0 } else { 1 };
    let pending = state.pending_effects.entry(team.to_string()).or_default();
    if pending.is_empty() {
        return;
    }
    let pending = std::mem::take(pending);
    // 转 Effect 并应用
    for payload in pending {
        if let Ok(eff) = serde_json::from_value::<Effect>(payload) {
            state.players[pi].team[idx].add_effect(eff);
        }
    }
}

#[track_caller]
pub(super) fn dispatch_entry(state: &mut BattleState, engine: &mut VmEngine, rng: &mut PyRandom, team: &'static str) {
    if std::env::var("ROCO_DEBUG_DMG").is_ok() {
        let pi = if team == "A" { 0 } else { 1 };
        let ai = state.players[pi].active_index;
        let loc = std::panic::Location::caller();
        eprintln!("[rust dispatch_entry] team={team} idx={ai} caller={}", loc.file());
        eprintln!("[rust dispatch_entry]   line={}", loc.line());
    }
    let pi = if team == "A" { 0 } else { 1 };
    let ai = state.players[pi].active_index;
    apply_pending_entry(state, team, ai);
    {
        let sprite = &mut state.players[pi].team[ai];
        if sprite.entry_turn == 0 {
            sprite.entry_turn = state.turn;
        }
        // 特性顶层 `initial_hp_pct` / `initial_energy`：首次入场时按 IR 声明初始化
        let init_hp_info: Option<(String, f64)> = if !sprite.trait_suppressed {
            engine.trait_json(&sprite.species.ability).and_then(|d| {
                let pct = d.get("initial_hp_pct")?.as_f64()?;
                let name = d
                    .get("name")
                    .and_then(|x| x.as_str())
                    .unwrap_or(&sprite.species.ability)
                    .to_string();
                Some((name, pct))
            })
        } else {
            None
        };
        if let Some((trait_name, pct)) = init_hp_info {
            let hp_key = format!("{trait_name}_initialized");
            if sprite.counters.get(&hp_key).copied().unwrap_or(0) == 0 {
                sprite.inc_counter(&hp_key, 1);
                sprite.current_hp = crate::damage::py_round(sprite.max_hp as f64 * pct).max(1);
            }
        }
    }
    // trait 加载（observers + 直改）
    load_traits(state, engine, rng, team, ai);
    // post_energy_change 初始触发
    {
        let opp_pi = 1 - pi;
        let opp_ai = state.players[opp_pi].active_index;
        if engine.registry.has_candidates("post_energy_change") {
            let mut ctx = crate::snapshot::build_ctx(
                state,
                &crate::snapshot::BuildCtxOpts {
                    team,
                    self_idx: ai,
                    opp_idx: opp_ai,
                    turn: state.turn,
                    ..Default::default()
                },
            );
            ctx.event.energy_changed_of = "sprite_self".into();
            engine.fire_trigger("post_energy_change", state, &ctx, team, ai, opp_ai, None, rng);
        }
    }
}

pub(super) fn dispatch_leave(state: &mut BattleState, engine: &mut VmEngine, team: &'static str, idx: usize, is_faint: bool) {
    let pi = if team == "A" { 0 } else { 1 };
    let reason = if is_faint { "faint" } else { "leave" };
    {
        let sprite = &mut state.players[pi].team[idx];
        for bs in sprite.skills.iter_mut() {
            bs.mech_energy_reduction = 0;
        }
        sprite.clear_effects("battlefield");
        sprite.clear_effects("turn");
    }
    unload_traits(state, engine, team, idx, reason);
}

/// trait_loader.unload_for_sprite：注销观察者 + 移除直改登记 + 按
/// should_clear(reason) 清理效果对象（faint 清 persistent/battlefield）。
pub(super) fn unload_traits(state: &mut BattleState, engine: &mut VmEngine, team: &'static str, idx: usize, reason: &str) {
    let pi = if team == "A" { 0 } else { 1 };
    engine.registry.unregister_by_owner((team, idx), reason);
    state.direct_mod_sprite_ids.remove(&(team.to_string(), idx));
    let sprite = &mut state.players[pi].team[idx];
    // _remove_direct_mods：回退 tracked 增量与 set_prev 原值
    if !sprite.direct_mod_tracked.is_empty() || !sprite.direct_mod_set_prev.is_empty() {
        let tracked = std::mem::take(&mut sprite.direct_mod_tracked);
        let set_prev = std::mem::take(&mut sprite.direct_mod_set_prev);
        for bs in sprite.skills.iter_mut() {
            let nm = bs.name();
            if let Some(attrs) = tracked.get(&nm) {
                for (attr, delta) in attrs {
                    let cur = bs.modifiers.get(attr).copied().unwrap_or(0.0);
                    bs.modifiers.insert(attr.clone(), cur - delta);
                }
            }
            if let Some(attrs) = set_prev.get(&nm) {
                for (attr, prev) in attrs {
                    match prev {
                        None => { bs.modifiers.remove(attr); }
                        Some(v) => { bs.modifiers.insert(attr.clone(), *v); }
                    }
                }
            }
        }
    }
    // should_clear(reason) 过滤
    sprite.active_effects.retain(|e| !e.should_clear(reason));
}

pub(super) fn check_faint_interrupt(
    state: &mut BattleState,
    engine: &mut VmEngine,
    rng: &mut PyRandom,
    repl: &mut dyn ReplacementPolicy,
    team: &'static str,
) {
    let pi = if team == "A" { 0 } else { 1 };
    let ai = state.players[pi].active_index;
    if !state.players[pi].team[ai].is_fainted() {
        return;
    }
    let old = ai;
    let replacement = repl.choose_replacement(state, team);
    if replacement < 0 || replacement as usize >= state.players[pi].team.len() {
        state.players[pi].lives -= 1;
        state.winner = Some(if team == "A" { "B".into() } else { "A".into() });
        return;
    }
    let ri = replacement as usize;
    if state.players[pi].team[ri].is_fainted() {
        state.players[pi].lives -= 1;
        state.winner = Some(if team == "A" { "B".into() } else { "A".into() });
        return;
    }
    state.players[pi].active_index = ri;
    enter_sprite(state, engine, rng, team, ri, false);
    let opp_team_key = if team == "A" { "B" } else { "A" };
    *state.team_counters.entry(opp_team_key.into()).or_default().entry("enemy_action".into()).or_insert(0) += 1;
    // post_ko（old 视角；py battle_mechanics.py:381-390：target_fainted=false, self_switched=false）
    let opp_pi = 1 - pi;
    let opp_ai = state.players[opp_pi].active_index;
    let ctx_ko = crate::snapshot::build_ctx(
        state,
        &crate::snapshot::BuildCtxOpts {
            team,
            self_idx: old,
            opp_idx: opp_ai,
            turn: state.turn,
            target_fainted: false,
            self_switched: false,
            ..Default::default()
        },
    );
    engine.fire_trigger_ko_self(state, &ctx_ko, team, old, opp_ai, rng);
    state.players[pi].lives -= 1;
    if state.players[pi].lives <= 0 {
        state.winner = Some(if team == "A" { "B".into() } else { "A".into() });
        return;
    }
    let ctx_entry = crate::snapshot::build_ctx(
        state,
        &crate::snapshot::BuildCtxOpts {
            team,
            self_idx: ri,
            opp_idx: opp_ai,
            turn: state.turn,
            ..Default::default()
        },
    );
    // 力竭不发 post_leave / post_enemy_leave（3009）
    apply_pending_entry(state, team, ri);
    engine.fire_trigger("post_entry", state, &ctx_entry, team, ri, opp_ai, None, rng);
    apply_transmission(state, engine, rng, team, "post_entry");
    dispatch_leave(state, engine, team, old, true);
    // 特性顶层 `team_faint_revive`：队伍中存在其他存活持有者时，记录力竭回合
    {
        let revive_into: Option<String> = state.players[pi].team.iter().enumerate().find_map(|(i, sp)| {
            if i == old || sp.is_fainted() || sp.trait_suppressed {
                return None;
            }
            let d = engine.trait_json(&sp.species.ability)?;
            let rev = d.get("team_faint_revive")?.as_object()?;
            Some(
                rev.get("into")
                    .and_then(|x| x.as_str())
                    .unwrap_or("未完虫")
                    .to_string(),
            )
        });
        let old_sp = &mut state.players[pi].team[old];
        if let Some(into) = revive_into {
            if old_sp.species.name != into
                && old_sp.counters.get("specimen_faint_turn").copied().unwrap_or(0) == 0
            {
                old_sp.counters.insert("specimen_faint_turn".into(), state.turn);
            }
        }
    }
    crate::mechanisms::refresh(state, engine, rng);
}

pub(super) fn handle_escape(
    state: &mut BattleState,
    engine: &mut VmEngine,
    rng: &mut PyRandom,
    team: &'static str,
    user_idx: usize,
    inherit: bool,
    urgent: bool,
) {
    let pi = if team == "A" { 0 } else { 1 };
    let replacement: i64 = if urgent {
        let bench: Vec<usize> = state.players[pi]
            .team
            .iter()
            .enumerate()
            .filter(|(i, s)| !s.is_fainted() && *i != user_idx)
            .map(|(i, _)| i)
            .collect();
        let r = if bench.is_empty() { -1 } else { *rng.choice(&bench) as i64 };
        if std::env::var("ROCO_DEBUG_DMG").is_ok() {
            eprintln!("[rust escape] turn={} team={} user={} active={} bench={:?} -> {}",
                state.turn, team, user_idx, state.players[pi].active_index, bench, r);
        }
        r
    } else {
        -1
    };
    if replacement < 0 {
        return;
    }
    let ri = replacement as usize;
    let inherited: Vec<Effect> = if inherit {
        state.players[pi].team[user_idx]
            .active_effects
            .iter()
            .filter(|e| e.is_stat_buff() && e.steps() > 0)
            .cloned()
            .collect()
    } else {
        vec![]
    };
    state.players[pi].active_index = ri;
    {
        let new_sprite = &mut state.players[pi].team[ri];
        if std::env::var("ROCO_DEBUG_DMG").is_ok() {
            eprintln!(
                "[rust entry-set escape] turn={} team={} ri={} old_entry={}",
                state.turn, team, ri, new_sprite.entry_turn,
            );
        }
        new_sprite.clear_effects("battlefield");
        new_sprite.entry_turn = state.turn;
        new_sprite.first_action = true;
        new_sprite.inc_counter("times_entered", 1);
        for e in inherited {
            new_sprite.add_effect(e);
        }
    }
    dispatch_leave(state, engine, team, user_idx, false);
    dispatch_entry(state, engine, rng, team);
    // Observer: post_leave + post_entry（镜像 battle_mechanics 脱离路径）
    let opp_pi = 1 - pi;
    let opp_ai = state.players[opp_pi].active_index;
    let ctx_leave = crate::snapshot::build_ctx(
        state,
        &crate::snapshot::BuildCtxOpts {
            team,
            self_idx: user_idx,
            opp_idx: opp_ai,
            turn: state.turn,
            self_switched: true,
            ..Default::default()
        },
    );
    engine.fire_trigger("post_leave", state, &ctx_leave, team, user_idx, opp_ai, None, rng);
    apply_pending_entry(state, team, ri);
    let ctx_entry = crate::snapshot::build_ctx(
        state,
        &crate::snapshot::BuildCtxOpts {
            team,
            self_idx: ri,
            opp_idx: opp_ai,
            turn: state.turn,
            ..Default::default()
        },
    );
    engine.fire_trigger("post_entry", state, &ctx_entry, team, ri, opp_ai, None, rng);
    apply_transmission(state, engine, rng, team, "post_entry");
}
