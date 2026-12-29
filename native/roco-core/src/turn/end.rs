//! 延时效果、回合末结算与反制触发（自 turn.rs 拆分）。

use super::*;

// ── 延时效果 ──

pub(super) fn execute_scheduled(state: &mut BattleState, engine: &mut VmEngine, rng: &mut PyRandom, phase: &str) {
    let due: Vec<crate::battle_state::ScheduledEffect> = state
        .scheduled_effects
        .iter()
        .filter(|s| s.turn <= state.turn && s.phase == phase)
        .cloned()
        .collect();
    if due.is_empty() {
        return;
    }
    for sched in due {
        state.scheduled_effects.retain(|s| {
            !(s.turn == sched.turn && s.phase == sched.phase && s.effects == sched.effects)
        });
        let team = match &sched.ctx_snapshot {
            J::Object(o) => o
                .get("team")
                .and_then(|x| x.as_str())
                .unwrap_or("A")
                .to_string(),
            _ => "A".to_string(),
        };
        let team_s: &'static str = if team == "B" { "B" } else { "A" };
        let pi = if team_s == "A" { 0 } else { 1 };
        let ai = state.players[pi].active_index;
        let opp_pi = 1 - pi;
        let opp_ai = state.players[opp_pi].active_index;
        if sched.effects.is_empty() {
            continue;
        }
        let ctx = crate::snapshot::build_ctx(
            state,
            &crate::snapshot::BuildCtxOpts {
                team: team_s,
                self_idx: ai,
                opp_idx: opp_ai,
                turn: state.turn,
                ..Default::default()
            },
        );
        let journal = vm_exec_process(&ctx, &sched.effects);
        let mut r = crate::replayer::Replayer::new(state, team_s, ai, opp_ai, None, rng);
        r.replay(&journal);
    }
}

pub(super) fn vm_exec_process(ctx: &crate::vm_ctx::Ctx, effects: &[J]) -> Vec<Mutation> {
    crate::vm_exec::process_effects(ctx, effects)
}

// ── 阶段 4：回合结束 ──

pub(super) fn phase_turn_end(
    state: &mut BattleState,
    engine: &mut VmEngine,
    rng: &mut PyRandom,
    repl: &mut dyn ReplacementPolicy,
) {
    execute_scheduled(state, engine, rng, "end");

    // turn scope 清理 + TTL
    for pi in 0..2 {
        for sprite in state.players[pi].team.iter_mut() {
            if sprite.is_fainted() {
                continue;
            }
            if !sprite.active_effects.is_empty() || !sprite.mod_scopes.is_empty() {
                sprite.clear_effects("turn");
                sprite.decrement_ttl();
            }
        }
    }

    // 本回合武装的回复能量修正归零（对齐 battle.py:2440-2442）
    for pi in 0..2 {
        for sprite in state.players[pi].team.iter_mut() {
            sprite.clear_turn_energy_gain();
        }
    }

    // 正模标本：力竭 1 回合后的队友变为未完虫并复活
    for pi in 0..2 {
        for sprite in state.players[pi].team.iter_mut() {
            if !sprite.is_fainted() {
                continue;
            }
            let ft = sprite.counters.get("specimen_faint_turn").copied().unwrap_or(0);
            if ft > 0 && state.turn >= ft + 1 {
                sprite.counters.remove("specimen_faint_turn");
                if let Some(entry) = crate::species_db::lookup_by_number("454", "") {
                    sprite.transform(entry.to_species(), vec![]);
                    sprite.current_hp = sprite.max_hp;
                    sprite.energy = 10;
                }
            }
        }
    }

    // 借用还原（借用替换技能槽）
    if !state.borrowed_restore.is_empty() {
        let borrowed = std::mem::take(&mut state.borrowed_restore);
        for (key, mut original) in borrowed {
            let (team, slot) = parse_restore_key(&key);
            let pi = if team == "A" { 0 } else { 1 };
            let ai = state.players[pi].active_index;
            if slot < state.players[pi].team[ai].skills.len() {
                let bs = &mut state.players[pi].team[ai].skills[slot];
                bs.replaced_by = None;
                let _ = original;
            }
        }
    }

    // 愿力还原（一回合后换回原技能；仅当 active 未力竭）
    if !state.wish_restore.is_empty() {
        let wish = std::mem::take(&mut state.wish_restore);
        for (key, original) in wish {
            let (team, slot) = parse_restore_key(&key);
            let pi = if team == "A" { 0 } else { 1 };
            let ai = state.players[pi].active_index;
            if !state.players[pi].team[ai].is_fainted()
                && slot < state.players[pi].team[ai].skills.len()
            {
                state.players[pi].team[ai].skills[slot] = original;
            }
        }
    }

    // 返场结算（py _resolve_return：清 battlefield 效果 + 完整入场管线——
    // dispatch_entry + post_entry 观察者 + 入场传动，缺一不可：
    // 轴承支撑类 sprite_entered 观察者的 power 写入与传动旋转都挂在这）
    for pi in 0..2 {
        let team_s: &'static str = if pi == 0 { "A" } else { "B" };
        let ai = state.players[pi].active_index;
        let pending = state.players[pi].team[ai].pending_return;
        if !state.players[pi].team[ai].is_fainted() && pending {
            state.players[pi].team[ai].pending_return = false;
            state.players[pi].team[ai].extra_skill_use = true;
            let sprite = &mut state.players[pi].team[ai];
            if std::env::var("ROCO_DEBUG_DMG").is_ok() {
                eprintln!(
                    "[rust entry-set return] turn={} team={} ai={} old_entry={}",
                    state.turn, pi, ai, sprite.entry_turn,
                );
            }
            sprite.clear_effects("battlefield");
            sprite.entry_turn = state.turn;
            sprite.first_action = true;
            sprite.inc_counter("times_entered", 1);
            let opp_pi = 1 - pi;
            let opp_ai = state.players[opp_pi].active_index;
            let _ = opp_ai;
            dispatch_entry(state, engine, rng, team_s);
            fire_post_entry(state, engine, rng, team_s, ai);
            apply_transmission(state, engine, rng, team_s, "post_entry");
        }
    }

    // py battle.py 1797-1801：sprites dict 在 turn_end 结算【之前】按存活在场
    // 精灵快照（只排除此刻已力竭者）。结算（异常 tick/暴风雪/印记）过程中
    // 力竭的精灵仍留在列表里，其 turn_end / post_abnormal_tick 观察者照常
    // 触发——spec_0019 sim2 的 毒蘑菇 turn_end 偷能量缺口即此根因；
    // 同时也解释了 spec_0182（结算前已力竭者不参与 extra_turn 判定）。
    let sprites: Vec<(usize, &'static str, usize)> = (0..2)
        .filter_map(|pi| {
            let ai = state.players[pi].active_index;
            if state.players[pi].team[ai].is_fainted() {
                None
            } else {
                Some((pi, if pi == 0 { "A" } else { "B" }, ai))
            }
        })
        .collect();

    // 陨落：turn_end_block 标记（任意一方场上精灵携带）→ 本回合末双方效果全部不触发
    let turn_end_blocked = sprites.iter().any(|&(pi, _, ai)| {
        state.players[pi].team[ai]
            .modifiers
            .get("turn_end_block")
            .copied()
            .unwrap_or(0.0)
            > 0.0
    });

    // resolver.turn_end（tick + 冷却 + 暴风雪 + 天气 + 印记）
    if !turn_end_blocked {
        turn_end_settlement(state, engine, rng, false);
        // 光合治愈：回合结束时恢复 15% 最大生命，持续 3 回合（换下场已随 battlefield scope 清除）
        for &(pi, _, ai) in &sprites {
            let sp = &mut state.players[pi].team[ai];
            if sp.is_fainted() {
                continue;
            }
            let rem = sp.modifiers.get("photosynthesis_turns").copied().unwrap_or(0.0) as i64;
            if rem > 0 {
                let amount = crate::damage::py_round(sp.max_hp as f64 * 0.15);
                sp.heal(amount);
                if rem <= 1 {
                    sp.modifiers.remove("photosynthesis_turns");
                    sp.mod_scopes.remove("photosynthesis_turns");
                } else {
                    sp.modifiers.insert("photosynthesis_turns".to_string(), (rem - 1) as f64);
                }
            }
        }
    }

    // extra_turn 判定同样基于结算前的 sprites 快照（py 1806-1809）
    let extra_turn = !turn_end_blocked && sprites.iter().any(|&(pi, _, ai)| {
        state.players[pi].team[ai]
            .modifiers
            .get("extra_turn_end")
            .copied()
            .unwrap_or(0.0)
            > 0.0
    });
    if extra_turn {
        turn_end_settlement(state, engine, rng, true);
    }

    // post_abnormal_tick（双方视角，灼烧/中毒；遍历结算前的快照列表）
    if !turn_end_blocked {
        for &(pi, team_s, ai) in &sprites {
            let opp_pi = 1 - pi;
            let opp_ai = state.players[opp_pi].active_index;
            if !engine.registry.has_candidates("post_abnormal_tick") {
                continue;
            }
            let names: Vec<String> = state.players[pi].team[ai]
                .active_effects
                .iter()
                .filter(|e| e.is_abnormal() && matches!(e.name.as_str(), "灼烧" | "中毒"))
                .map(|e| e.name.clone())
                .collect();
            for name in names {
                let dmg = state.players[pi].team[ai]
                    .last_abnormal_dmg
                    .get(&name)
                    .copied()
                    .unwrap_or(0);
                let ctx_self = crate::snapshot::build_ctx(
                    state,
                    &crate::snapshot::BuildCtxOpts {
                        team: team_s,
                        self_idx: ai,
                        opp_idx: opp_ai,
                        turn: state.turn,
                        ..Default::default()
                    },
                );
                let mut c = ctx_self.clone();
                c.event.last_tick_abnormal = name.clone();
                c.event.last_tick_target = "sprite_self".into();
                c.last_tick_damage_self = dmg;
                engine.fire_trigger("post_abnormal_tick", state, &c, team_s, ai, opp_ai, None, rng);
                let ctx_opp = crate::snapshot::build_ctx(
                    state,
                    &crate::snapshot::BuildCtxOpts {
                        team: if pi == 0 { "B" } else { "A" },
                        self_idx: opp_ai,
                        opp_idx: ai,
                        turn: state.turn,
                        ..Default::default()
                    },
                );
                let mut c2 = ctx_opp;
                c2.event.last_tick_abnormal = name;
                c2.event.last_tick_target = "sprite_opp".into();
                c2.last_tick_damage_opp = dmg;
                engine.fire_trigger("post_abnormal_tick", state, &c2, if pi == 0 { "B" } else { "A" }, opp_ai, ai, None, rng);
            }
        }
    }

    write_turn_match_counters(state);

    // turn_end 观察者（遍历结算前的快照列表——py 不在此处重查力竭；陨落抑制时跳过）
    for &(pi, team_s, ai) in &sprites {
        if turn_end_blocked {
            break;
        }
        let opp_pi = 1 - pi;
        let opp_ai = state.players[opp_pi].active_index;
        // py 1836：`has_candidates("turn_end", id(sprite))` 为假直接 continue——
        // urgent pending escape 的结算在这个门【之内】，双方都无 turn_end
        // 候选时 pending 不结算（spec_0164 sim19：掩护的应对注入又挂了一份
        // urgent pending，rust 曾无门结算 → 多脱离一次/多抽一次随机）
        if !engine.registry.has_candidates_for("turn_end", (team_s, ai)) {
            continue;
        }
        let mut ctx = crate::snapshot::build_ctx(
            state,
            &crate::snapshot::BuildCtxOpts {
                team: team_s,
                self_idx: ai,
                opp_idx: opp_ai,
                turn: state.turn,
                ..Default::default()
            },
        );
        ctx.event.turn_end = true;
        engine.fire_trigger("turn_end", state, &ctx, team_s, ai, opp_ai, None, rng);
        // urgent escape 即时结算（py _resolve_pending_escape_if_urgent：
        // 仅 urgent；pending 【无条件清除】后再校验逃离者是否仍在场——
        // 不匹配也丢弃，否则滞留的 urgent pending 会在逃离者恰好回到
        // 该槽位时二次触发（spec_0196 t11 根因）
        if let Some(pe) = state.pending_escape.clone() {
            if pe.urgent {
                state.pending_escape = None;
                let eteam_s: &'static str = if pe.team == "A" { "A" } else { "B" };
                let epi = if eteam_s == "A" { 0 } else { 1 };
                let cur = state.players[epi].active_index;
                // py battle_mechanics.py:458-461：取【当前在场精灵】与 pending 里的
                // user_name 比对（名字，非下标）——立即脱离已换人后，滞留的
                // urgent pending 在此被丢弃（spec_0164 sim19 多脱离一次的根因）
                if state.players[epi].team[cur].name() == pe.user_name {
                    handle_escape(state, engine, rng, eteam_s, cur, pe.inherit, true);
                }
            }
        }
    }

    // 回合末清理单回合计数器（储备金 / 银头寸）
    for pi in 0..2 {
        for sp in state.players[pi].team.iter_mut() {
            sp.counters.remove("times_gathered_turn");
            sp.counters.remove("energy_spent_turn");
        }
    }

    // 特性顶层 `bench_swap_on_zero_energy`：回合末己方在场能量=0 → 板凳持有者替换上场
    for pi in 0..2 {
        let team_s: &'static str = if pi == 0 { "A" } else { "B" };
        let ai = state.players[pi].active_index;
        if state.players[pi].team[ai].is_fainted() {
            continue;
        }
        if state.players[pi].team[ai].energy > 0 {
            continue;
        }
        let swap_index = state.players[pi]
            .team
            .iter()
            .enumerate()
            .find(|(i, s)| {
                *i != ai
                    && !s.is_fainted()
                    && !s.trait_suppressed
                    && engine
                        .trait_json(&s.species.ability)
                        .and_then(|d| d.get("bench_swap_on_zero_energy").and_then(|x| x.as_bool()))
                        .unwrap_or(false)
            })
            .map(|(i, _)| i);
        let Some(ri) = swap_index else { continue };
        if ri == ai {
            continue;
        }
        state.players[pi].active_index = ri;
        {
            let new_sprite = &mut state.players[pi].team[ri];
            if std::env::var("ROCO_DEBUG_DMG").is_ok() {
                eprintln!(
                    "[rust entry-set bench] turn={} team={} ri={} old_entry={}",
                    state.turn, team_s, ri, new_sprite.entry_turn,
                );
            }
            new_sprite.clear_effects("battlefield");
            new_sprite.entry_turn = state.turn;
            new_sprite.first_action = true;
            new_sprite.inc_counter("times_entered", 1);
        }
        dispatch_leave(state, engine, team_s, ai, false);
        dispatch_entry(state, engine, rng, team_s);
        // Observer: post_leave + post_entry
        let opp_pi = 1 - pi;
        let opp_ai = state.players[opp_pi].active_index;
        let ctx_leave = crate::snapshot::build_ctx(
            state,
            &crate::snapshot::BuildCtxOpts {
                team: team_s,
                self_idx: ai,
                opp_idx: opp_ai,
                turn: state.turn,
                self_switched: true,
                ..Default::default()
            },
        );
        engine.fire_trigger("post_leave", state, &ctx_leave, team_s, ai, opp_ai, None, rng);
        apply_pending_entry(state, team_s, ri);
        let ctx_entry = crate::snapshot::build_ctx(
            state,
            &crate::snapshot::BuildCtxOpts {
                team: team_s,
                self_idx: ri,
                opp_idx: opp_ai,
                turn: state.turn,
                ..Default::default()
            },
        );
        engine.fire_trigger("post_entry", state, &ctx_entry, team_s, ri, opp_ai, None, rng);
        apply_transmission(state, engine, rng, team_s, "post_entry");
    }

    // 冻结斩杀
    for pi in 0..2 {
        let ai = state.players[pi].active_index;
        let sprite = &mut state.players[pi].team[ai];
        if !sprite.is_fainted() && sprite.get_stacks("冻结") > 0 {
            sprite.check_freeze_death();
        }
    }

    // 回合结束力竭检查（battle.py 1911-1914：对双方各调一次）
    check_faint_interrupt(state, engine, rng, repl, "A");
    check_faint_interrupt(state, engine, rng, repl, "B");
}

/// 回合末结算前写入 turn_match 与上回合系别/能耗覆盖写寄存器（对齐 battle.py::_write_turn_match_counters）。
pub(super) fn write_turn_match_counters(state: &mut BattleState) {
    let mut m = 0i64;
    if let (Some(a), Some(b)) = (&state.turn_skills[0], &state.turn_skills[1]) {
        if !a.element.is_empty() && a.element == b.element {
            m += 1;
        }
        if !a.skill_type.is_empty() && a.skill_type == b.skill_type {
            m += 1;
        }
        if a.energy_cost.is_some() && a.energy_cost == b.energy_cost {
            m += 1;
        }
    }
    for (pi, team) in [(0usize, "A"), (1usize, "B")] {
        let counters = state.team_counters.entry(team.to_string()).or_default();
        counters.insert("turn_match".into(), m);
        let stale: Vec<String> = counters
            .keys()
            .filter(|k| k.starts_with("last_turn_element:"))
            .cloned()
            .collect();
        for k in stale {
            counters.remove(&k);
        }
        let elements = std::mem::take(&mut state.turn_elements[pi]);
        for (el, cnt) in &elements {
            counters.insert(format!("last_turn_element:{el}"), *cnt);
        }
        state.last_turn_elements[pi] = elements;
        let energy = state.turn_energy[pi].max(0);
        counters.insert("last_turn_energy_sum".into(), energy);
        state.last_turn_energy[pi] = energy;
        state.turn_energy[pi] = 0;
        state.turn_skills[pi] = None;
    }
}

/// resolver.turn_end（双向光速 extra 由调用方控制重复调用）。
pub(super) fn turn_end_settlement(state: &mut BattleState, engine: &mut VmEngine, rng: &mut PyRandom, _extra: bool) {
    if std::env::var("ROCO_DEBUG_DMG").is_ok() {
        eprintln!("[rust tick] settlement entered, turn={}", state.turn);
    }
    // tick 伤害
    let mut cinder_grass_active: Option<bool> = None;
    for pi in 0..2 {
        let team_s: &'static str = if pi == 0 { "A" } else { "B" };
        let ai = state.players[pi].active_index;
        if state.players[pi].team[ai].is_fainted() {
            continue;
        }
        let names: Vec<String> = state.players[pi].team[ai]
            .active_effects
            .iter()
            .filter(|e| e.is_abnormal())
            .map(|e| e.name.clone())
            .collect();
        for name in names {
            let (stacks, pct, elem, decay, per_stack, max_stacks, absorb) = {
                let sprite = &state.players[pi].team[ai];
                let e = sprite
                    .active_effects
                    .iter()
                    .find(|e| e.is_abnormal() && e.name == name)
                    .unwrap();
                match &e.kind {
                    EffectKind::Abnormal {
                        stacks,
                        tick_damage_pct,
                        tick_element,
                        decay_on_tick,
                        max_stacks,
                        tick_per_stack,
                        absorb_to_source,
                        ..
                    } => (*stacks, *tick_damage_pct, tick_element.clone(), *decay_on_tick, *tick_per_stack, *max_stacks, *absorb_to_source),
                    _ => (0, 0.0, String::new(), false, true, 0, false),
                }
            };
            if std::env::var("ROCO_DEBUG_DMG").is_ok() {
                eprintln!("[rust tick] name={name} stacks={stacks} pct={pct}");
            }
            if stacks <= 0 || pct <= 0.0 {
                continue;
            }
            let (actual, self_koed) = {
                let sprite = &mut state.players[pi].team[ai];
                let raw = if per_stack {
                    crate::damage::py_round(sprite.max_hp as f64 * pct * stacks as f64).max(1)
                } else {
                    crate::damage::py_round(sprite.max_hp as f64 * pct).max(1)
                };
                let attrs = sprite.species.elements();
                let mult = statics::element_mult(&elem, &attrs);
                let dmg = crate::damage::py_round(raw as f64 * mult).max(1);
                let actual = sprite.take_damage(dmg);
                if std::env::var("ROCO_DEBUG_DMG").is_ok() {
                    eprintln!(
                        "[rust tick-dmg] name={name} hp_max={} per_stack={per_stack} raw={raw} elem={elem} mult={mult} dmg={dmg} actual={actual}",
                        sprite.max_hp
                    );
                }
                sprite.last_abnormal_dmg.insert(name.clone(), actual);
                (actual, sprite.is_fainted())
            };
            if absorb && actual > 0 {
                let opp_pi = 1 - pi;
                let opp_ai = state.players[opp_pi].active_index;
                if !state.players[opp_pi].team[opp_ai].is_fainted() {
                    state.players[opp_pi].team[opp_ai].heal(actual);
                }
            }

            if decay {
                if name == "灼烧" && cinder_grass_active.is_none() {
                    cinder_grass_active = Some(state.players.iter().enumerate().any(|(ppi, p)| {
                        p.team.iter().enumerate().any(|(sidx, s)| {
                            if ppi == pi && sidx == ai && self_koed {
                                return false;
                            }
                            !s.is_fainted()
                                && s.modifiers.get("_cinder_grass").copied().unwrap_or(0.0) != 0.0
                        })
                    }));
                }
                if name == "灼烧" && cinder_grass_active == Some(true) {
                    let growth = stacks / 2;
                    let new_stacks = stacks + growth;
                    state.players[pi].team[ai].update_stacks(&name, new_stacks);
                } else {
                    let new_stacks = stacks / 2;
                    state.players[pi].team[ai].update_stacks(&name, new_stacks);
                    // 特性顶层 `abnormal_decay_convert`：仅双方在场精灵触发，衰减异常层数转化为目标异常
                    if new_stacks < stacks {
                        let conv_hit: Option<(String, String, f64, String)> = (0..2).find_map(|ppi| {
                            let pai = state.players[ppi].active_index;
                            if ppi == pi && pai == ai && self_koed {
                                return None;
                            }
                            let sp = state.players[ppi].team.get(pai)?;
                            if sp.is_fainted() || sp.trait_suppressed {
                                return None;
                            }
                            let d = engine.trait_json(&sp.species.ability)?;
                            let conv = d.get("abnormal_decay_convert")?.as_object()?;
                            if conv.get("from").and_then(|x| x.as_str()) != Some(name.as_str()) {
                                return None;
                            }
                            let to_name = conv.get("to").and_then(|x| x.as_str())?.to_string();
                            let src_name = d
                                .get("name")
                                .and_then(|x| x.as_str())
                                .unwrap_or(&sp.species.ability)
                                .to_string();
                            let pct = conv.get("tick_damage_pct").and_then(|x| x.as_f64()).unwrap_or(0.03);
                            let elem = conv.get("tick_element").and_then(|x| x.as_str()).unwrap_or("毒").to_string();
                            Some((to_name, src_name, pct, elem))
                        });
                        if let Some((to_name, src_name, tick_damage_pct, tick_element)) = conv_hit {
                            let lost = stacks - new_stacks;
                            state.players[pi].team[ai].add_effect(Effect {
                                name: to_name,
                                source: src_name,
                                scope: "persistent".into(),
                                ttl: 0,
                                cooldown: 0,
                                kind: EffectKind::Abnormal {
                                    stacks: lost,
                                    tick_damage_pct,
                                    tick_element,
                                    decay_on_tick: false,
                                    max_stacks: 0,
                                    tick_per_stack: true,
                                    absorb_to_source: false,
                                    release_on_action: false,
                                    release_on_damage: false,
                                },
                            });
                        }
                    }
                }
            }
            let _ = max_stacks;
        }
        // 冷却递减 + 禁足回合数递减（py resolver.py 682-692）
        let sprite = &mut state.players[pi].team[ai];
        for bs in sprite.skills.iter_mut() {
            if bs.cooldown > 0 {
                bs.cooldown -= 1;
            }
        }
        if sprite.locked_turns > 0 {
            sprite.locked_turns -= 1;
            if sprite.locked_turns < 0 {
                sprite.locked_turns = 0;
            }
        }
    }

    // 天气回合末效果（暴风雪→冻结+2，雷鸣→引电+1，按系别免疫过滤）
    let norm_w = crate::cond::normalize_weather(&state.globals.weather).to_string();
    let weather_abn: Option<(&str, i64, &str)> = match norm_w.as_str() {
        "snow" => Some(("冻结", 2, "暴风雪")),
        "thunder" => Some(("引电", 1, "雷鸣")),
        _ => None,
    };
    if let Some((abn_name, abn_n, abn_src)) = weather_abn {
        for pi in 0..2 {
            let ai = state.players[pi].active_index;
            if state.players[pi].team[ai].is_fainted() {
                continue;
            }
            if norm_w == "snow" {
                let opp_pi = 1 - pi;
                let opp_ai = state.players[opp_pi].active_index;
                let opp_sp = &state.players[opp_pi].team[opp_ai];
                if !opp_sp.is_fainted()
                    && opp_sp.modifiers.get("snow_override_starfall").copied().unwrap_or(0.0) > 0.0
                {
                    let team_s = if pi == 0 { "A" } else { "B" };
                    let coexist = opp_sp.modifiers.get("mark_coexist").copied().unwrap_or(0.0) > 0.0;
                    let category = statics::classify_mark("星陨印记").to_string();
                    let list = state.globals.mark_effects.entry(team_s.into()).or_default();
                    if let Some(mk) = list.iter_mut().find(|m| m.name == "星陨印记") {
                        mk.stacks += 3;
                    } else {
                        if !coexist {
                            list.retain(|m| m.category != category);
                        }
                        let mut mk = statics::mark_template("星陨印记").unwrap_or_else(|| crate::battle_state::Mark {
                            name: "星陨印记".into(),
                            source: "环天顶弧".into(),
                            scope: "persistent".into(),
                            stacks: 0,
                            category: category.clone(),
                            ..crate::battle_state::Mark::default()
                        });
                        mk.stacks = 3;
                        list.push(mk);
                    }
                    continue;
                }
            }
            let sp = &state.players[pi].team[ai];
            if statics::is_element_immune(&sp.species.elements(), abn_name) {
                continue;
            }
            if let Some(mut tpl) = statics::abnormal_template(abn_name) {
                if let EffectKind::Abnormal { stacks, .. } = &mut tpl.kind {
                    *stacks = abn_n;
                }
                tpl.source = abn_src.into();
                state.players[pi].team[ai].add_effect(tpl);
            }
        }
    }
    // 天气递减
    if state.globals.weather_turns > 0 {
        state.globals.weather_turns -= 1;
        if state.globals.weather_turns == 0 {
            state.globals.weather = String::new();
        }
    }
    // 印记回合末效果（能量/伤害，中毒印记走毒系克制）
    for pi in 0..2 {
        let team_s = if pi == 0 { "A" } else { "B" };
        let ai = state.players[pi].active_index;
        if state.players[pi].team[ai].is_fainted() {
            continue;
        }
        let marks = state.globals.mark_effects.get(team_s).cloned().unwrap_or_default();
        let sprite = &mut state.players[pi].team[ai];
        for mk in &marks {
            if mk.turn_end_energy != 0 {
                sprite.gain_energy(mk.turn_end_energy * mk.stacks);
            }
            if mk.turn_end_damage_pct != 0.0 {
                let raw = crate::damage::py_round(
                    sprite.max_hp as f64 * mk.turn_end_damage_pct * mk.stacks as f64,
                )
                .max(1);
                let dmg = if !mk.turn_end_damage_element.is_empty() {
                    let attrs = sprite.species.elements();
                    let mult = statics::element_mult(&mk.turn_end_damage_element, &attrs);
                    crate::damage::py_round(raw as f64 * mult).max(1)
                } else {
                    raw
                };
                sprite.take_damage(dmg);
            }
        }
        let _ = rng;
        let _ = engine;
    }
    // 还原本回合被 replace_skill 临时替换的技能槽
    let to_restore: Vec<(String, usize)> = state.replaced_restore.iter().cloned().collect();
    state.replaced_restore.clear();
    for (t, slot) in to_restore {
        let pi = if t == "A" { 0 } else { 1 };
        let ai = state.players[pi].active_index;
        if let Some(bs) = state.players[pi].team[ai].skills.get_mut(slot) {
            bs.replaced_by = None;
        }
    }
}

pub(super) fn parse_restore_key(key: &str) -> (&'static str, usize) {
    let (t, s) = key.split_once(':').unwrap_or(("A", "0"));
    let team: &'static str = if t == "B" { "B" } else { "A" };
    (team, s.parse().unwrap_or(0))
}

pub(super) fn m_stacks_of(_state: &BattleState, _team: &str) -> i64 {
    0
}

/// 应对成功 → post_counter 观察者 + team counter。
/// `self_idx`/`opp_idx` 为【回合开始时】的在场精灵下标（py 用 s_a/s_b
/// 对象引用——中途脱离换人后仍指向原精灵，spec_0196 t6 思维之盾误触发
/// 的根因）；`self_skill_id` 同理为应对技能的实例 id。
#[allow(clippy::too_many_arguments)]
pub(super) fn fire_post_counter(
    state: &mut BattleState,
    engine: &mut VmEngine,
    rng: &mut PyRandom,
    team: &'static str,
    self_idx: usize,
    opp_idx: usize,
    self_skill_id: Option<u64>,
) {
    let pi = if team == "A" { 0 } else { 1 };
    let opp_pi = 1 - pi;
    let self_skill_idx = self_skill_id.and_then(|id| {
        state.players[pi].team[self_idx]
            .skills
            .iter()
            .position(|b| b.skill_id == id)
    });
    let counters = state.team_counters.entry(team.to_string()).or_default();
    *counters.entry("counter_success".into()).or_insert(0) += 1;
    // py battle.py 1093：counter_succeeded=True + self_skill=skill
    let mut ctx = crate::snapshot::build_ctx(
        state,
        &crate::snapshot::BuildCtxOpts {
            team,
            self_idx,
            opp_idx,
            self_skill_idx,
            turn: state.turn,
            ..Default::default()
        },
    );
    ctx.event.counter_succeeded = true;
    engine.fire_trigger("post_counter", state, &ctx, team, self_idx, opp_idx, self_skill_idx, rng);
}
