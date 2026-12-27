//! replayer::combat ? ?????????????????????

use super::*;
use crate::battle_state::{BattleSkill, Effect, EffectKind, Mark, PendingModifier, Sprite};
use crate::journal::Mutation;
use crate::statics;
use serde_json::Value as J;
use std::collections::BTreeMap;

impl<'a> Replayer<'a> {
    pub(super) fn apply_stat_change(&mut self, m: &Mutation) {
        let Mutation::StatChange { target, stat, steps, scope, source, .. } = m else { return };
        let loc = self.target_loc(target);
        let immune = *steps < 0
            && STAGE_STATS.contains(&stat.as_str())
            && self.check_immune(loc, "immune_stat_down", stat);
        if immune {
            return;
        }
        let mut eff_steps = *steps;
        // 萌芽印记：携带方获得增益时，额外获得 buff_bonus_layers×层数 层
        if eff_steps > 0 && STAGE_STATS.contains(&stat.as_str()) {
            let target_team = if loc.0 == 0 { "A" } else { "B" };
            if let Some(marks) = self.state.globals.mark_effects.get(target_team) {
                if let Some(sprout) = marks
                    .iter()
                    .find(|mk| mk.name == "萌芽印记" && mk.buff_bonus_layers != 0)
                {
                    eff_steps += sprout.buff_bonus_layers * sprout.stacks;
                }
            }
        }
        let src = source.clone().unwrap_or_else(|| "skill".into());
        let inherent = self.trait_sourcing;
        sync_stat_buff_effect(self.sprite_mut(loc), stat, eff_steps, scope, &src, inherent, "add");
        if eff_steps < 0 && STAGE_STATS.contains(&stat.as_str()) && matches!(target.as_str(), "sprite_opp" | "opp" | "team_opp" | "opp_team" | "enemy") {
            let self_loc = Loc(self.self_player(), self.self_idx);
            self.sprite_mut(self_loc).inc_counter("opp_debuff_applied_count", 1);
        }
        // py _apply_stat_change 421：`if self.is_headless: return ""` ——
        // 以下为纯 UI 显示逻辑，MCTS 仿真模式整体跳过（stages/非 stage 两块）。
        if self.headless {
            return;
        }
        // display-only 效果（py _apply_stat_change 尾部）：_STAGE_STATS 且有
        // source 时创建 steps=0 显示 StatBuff（速度用 display_value，其余
        // 用 display_mult=steps×10%，additive 累计）
        if STAGE_STATS.contains(&stat.as_str()) {
            if let Some(src_opt) = source.as_deref().filter(|s| !s.is_empty()) {
                let sprite = self.sprite_mut(loc);
                if stat == "speed" {
                    sync_mult_display_effect(
                        sprite, stat, 0.0, scope, src_opt, Some(*steps as f64 * 10.0), true,
                    );
                } else {
                    sync_mult_display_effect(
                        sprite, stat, *steps as f64 * 0.1, scope, src_opt, None, true,
                    );
                }
            }
        }
        // py 443-445：非舞台属性（power/energy_cost/priority/combo）且有
        // source、steps≠0 → display_value = steps×单位 的显示效果
        else if let Some(src_opt) = source.as_deref().filter(|s| !s.is_empty()) {
            if *steps != 0
                && matches!(stat.as_str(), "power" | "energy_cost" | "priority" | "combo")
            {
                let sprite = self.sprite_mut(loc);
                sync_mult_display_effect(
                    sprite,
                    stat,
                    0.0,
                    scope,
                    src_opt,
                    Some(*steps as f64 * step_unit(stat) as f64),
                    false,
                );
            }
        }
    }

    pub(super) fn check_immune(&self, loc: Loc, immune_type: &str, target_name: &str) -> bool {
        let sprite = &self.state.players[loc.0].team[loc.1];
        for e in &sprite.active_effects {
            if let EffectKind::Modifier { attr, .. } = &e.kind {
                if attr == immune_type && (e.name.is_empty() || e.name == target_name) {
                    return true;
                }
            }
        }
        false
    }


    pub(super) fn apply_damage(&mut self, m: &Mutation) {
        let Mutation::Damage { target, amount, .. } = m else { return };
        if std::env::var("ROCO_DEBUG_DMG").is_ok() {
            eprintln!("[rust dmg] target={target} amount={amount}");
        }
        let loc = self.target_loc(target);
        // on_fatal_damage hook：通用读取特性 JSON 顶层 `on_fatal_damage` 声明
        let fatal_cfg: Option<(String, serde_json::Value)> = {
            let sp = &self.state.players[loc.0].team[loc.1];
            if *amount >= sp.current_hp && !sp.trait_suppressed {
                crate::engine::trait_json_global(&sp.species.ability).and_then(|d| {
                    let cfg = d.get("on_fatal_damage")?.clone();
                    if !cfg.is_object() {
                        return None;
                    }
                    let name = d
                        .get("name")
                        .and_then(|x| x.as_str())
                        .unwrap_or(&sp.species.ability)
                        .to_string();
                    Some((name, cfg))
                })
            } else {
                None
            }
        };
        if let Some((trait_name, cfg)) = fatal_cfg {
            let once = cfg.get("once").and_then(|x| x.as_bool()).unwrap_or(false);
            let once_key = format!("{trait_name}_used");
            let can_trigger = !once
                || self.state.players[loc.0].team[loc.1]
                    .counters
                    .get(&once_key)
                    .copied()
                    .unwrap_or(0)
                    == 0;
            if can_trigger {
                let keep_hp = cfg.get("keep_hp").and_then(|x| x.as_i64()).unwrap_or(1).max(1);
                {
                    let sp = self.sprite_mut(loc);
                    if once {
                        sp.inc_counter(&once_key, 1);
                    }
                    sp.current_hp = keep_hp;
                }
                if let Some(app) = cfg.get("apply_opponent").and_then(|x| x.as_object()) {
                    if let Some(ab_name) = app.get("name").and_then(|x| x.as_str()) {
                        let opp_pi = 1 - loc.0;
                        let opp_ai = self.state.players[opp_pi].active_index;
                        let req_stacks = app.get("stacks").and_then(|x| x.as_i64()).unwrap_or(1);
                        let mut eff = statics::abnormal_template(ab_name).unwrap_or(Effect {
                            name: ab_name.into(),
                            source: trait_name.clone(),
                            scope: "persistent".into(),
                            ttl: 0,
                            cooldown: 0,
                            kind: EffectKind::Abnormal {
                                stacks: req_stacks,
                                tick_damage_pct: app
                                    .get("tick_damage_pct")
                                    .and_then(|x| x.as_f64())
                                    .unwrap_or(0.02),
                                tick_element: app
                                    .get("tick_element")
                                    .and_then(|x| x.as_str())
                                    .unwrap_or("")
                                    .to_string(),
                                decay_on_tick: false,
                                max_stacks: 0,
                                tick_per_stack: true,
                                absorb_to_source: false,
                                release_on_action: false,
                                release_on_damage: false,
                            },
                        });
                        eff.source = trait_name;
                        if let EffectKind::Abnormal { stacks, .. } = &mut eff.kind {
                            *stacks = req_stacks;
                        }
                        self.state.players[opp_pi].team[opp_ai].add_effect(eff);
                    }
                }
                return;
            }
        }
        let actual = self.sprite_mut(loc).take_damage(*amount);

        if target != "sprite_self" {
            self.sprite_mut(loc).release_intel_states("damage");
            let self_loc = Loc(self.self_player(), self.self_idx);
            let mut drain_pct = self.state.players[self_loc.0].team[self_loc.1]
                .modifiers
                .get("life_drain")
                .copied()
                .unwrap_or(0.0);
            if let Some(sid) = self.self_skill_id {
                let bs_drain = self
                    .find_skill(sid)
                    .map(|(spi, ssi, spos)| {
                        self.state.players[spi].team[ssi].skills[spos]
                            .modifiers
                            .get("life_drain")
                            .copied()
                            .unwrap_or(0.0)
                    })
                    .unwrap_or(0.0);
                drain_pct = drain_pct.max(bs_drain);
            }
            if drain_pct > 0.0 {
                let healed = crate::damage::py_round(actual as f64 * drain_pct);
                self.sprite_mut(self_loc).heal(healed);
            }
        }
        let _ = loc;
    }

    pub(super) fn apply_heal(&mut self, m: &Mutation) {
        let Mutation::Heal { target, amount } = m else { return };
        let loc = self.target_loc(target);
        let sp = self.sprite_mut(loc);
        let actual = sp.heal(*amount);
        if actual > 0 && sp.max_hp > 0 {
            let milli = (actual * 1000) / sp.max_hp;
            sp.inc_counter("heal_pct_milli", milli);
        }
    }

    pub(super) fn apply_energy_change(&mut self, m: &Mutation) {
        let Mutation::EnergyChange { target, delta, overflow } = m else { return };
        if matches!(target.as_str(), "team_own_all" | "team_opp_all") {
            let pi = if target == "team_own_all" { self.self_player() } else { 1 - self.self_player() };
            let mut total = 0i64;
            for sp in self.state.players[pi].team.iter_mut() {
                let actual = if *delta > 0 {
                    sp.gain_energy_opt(*delta, *overflow)
                } else {
                    sp.lose_energy(-*delta)
                };
                total += actual;
            }
            self.energy_actuals.push(if *delta > 0 { total } else { -total });
            return;
        }
        if matches!(target.as_str(), "team_own" | "team_own_benched" | "team_both") {
            let own_pi = self.self_player();
            let opp_pi = 1 - own_pi;
            let own_ai = self.state.players[own_pi].active_index;
            let mut total = 0i64;
            for (i, sp) in self.state.players[own_pi].team.iter_mut().enumerate() {
                if target == "team_own_benched" && i == own_ai {
                    continue;
                }
                if sp.is_fainted() {
                    continue;
                }
                let actual = if *delta > 0 {
                    sp.gain_energy_opt(*delta, *overflow)
                } else {
                    sp.lose_energy(-*delta)
                };
                total += actual;
            }
            if target == "team_both" {
                for sp in self.state.players[opp_pi].team.iter_mut() {
                    if sp.is_fainted() {
                        continue;
                    }
                    let actual = if *delta > 0 {
                        sp.gain_energy_opt(*delta, *overflow)
                    } else {
                        sp.lose_energy(-*delta)
                    };
                    total += actual;
                }
            }
            self.energy_actuals.push(if *delta > 0 { total } else { -total });
            return;
        }
        let loc = self.target_loc(target);
        let sprite = self.sprite_mut(loc);
        let actual = if *delta > 0 {
            sprite.gain_energy_opt(*delta, *overflow)
        } else {
            sprite.lose_energy(-*delta)
        };
        self.energy_actuals.push(actual);
    }

    pub(super) fn apply_gain_skills(&mut self, m: &Mutation) {
        let Mutation::GainSkills { count, exclude_carried, source, target, energy_delta } = m else { return };
        let loc = self.target_loc(target);
        if source == "opp_last_used" {
            let opp_pi = 1 - loc.0;
            let last_name = self.state.last_skill_used[opp_pi].clone();
            if last_name.is_empty() {
                return;
            }
            let sp = self.sprite_mut(loc);
            sp.skills.retain(|bs| !bs.is_temporary);
            let missing = 4usize.saturating_sub(sp.skills.len());
            if missing == 0 {
                return;
            }
            if let Some(sj) = crate::data::skills::skill_by_name(&last_name) {
                for _ in 0..missing {
                    let mut bs = BattleSkill::from_base(sj.clone());
                    bs.is_temporary = true;
                    if *energy_delta != 0 {
                        *bs.modifiers.entry("energy_cost".into()).or_insert(0.0) += *energy_delta as f64;
                    }
                    sp.skills.push(bs);
                }
            }
            return;
        }
        let all = crate::data::skills::all_skills();
        if all.is_empty() {
            return;
        }
        let mut all_names: Vec<String> = all.keys().cloned().collect();
        all_names.sort_by(|a, b| format!("{a}.json").cmp(&format!("{b}.json")));
        let (carried, species_elements): (std::collections::HashSet<String>, std::collections::HashSet<String>) = {
            let sp = self.sprite_mut(loc);
            let c = sp.skills.iter().map(|bs| bs.base.name.clone()).collect();
            let elems = sp.species.elements().into_iter().map(|s| s.to_string()).collect();
            (c, elems)
        };
        let mut candidates: Vec<String> = if *exclude_carried {
            all_names.into_iter().filter(|n| !carried.contains(n)).collect()
        } else {
            all_names
        };
        if source == "learnset" && !species_elements.is_empty() {
            candidates.retain(|n| {
                all.get(n)
                    .map(|sj| !sj.element.is_empty() && species_elements.contains(&sj.element))
                    .unwrap_or(false)
            });
        }
        if candidates.is_empty() {
            return;
        }
        let k = (*count).max(0) as usize;
        let k = k.min(candidates.len());
        if k == 0 {
            return;
        }
        let chosen = self.rng.sample(&candidates, k);
        let mut new_skills: Vec<BattleSkill> = Vec::with_capacity(chosen.len());
        for name in chosen {
            if let Some(sj) = crate::data::skills::skill_by_name(&name) {
                let mut bs = BattleSkill::from_base(sj);
                bs.is_temporary = true;
                new_skills.push(bs);
            }
        }
        self.sprite_mut(loc).skills.extend(new_skills);
    }

    pub(super) fn apply_stat_random(&mut self, m: &Mutation) {
        let Mutation::StatRandom { target, direction, layers, stats, scope, source } = m else { return };
        if *layers <= 0 {
            return;
        }
        let pool: Vec<&str> = if stats.is_empty() {
            vec!["atk", "def", "sp_atk", "sp_def", "speed"]
        } else {
            stats.iter().map(|s| s.as_str()).collect()
        };
        let sign: i64 = if direction == "positive" { 1 } else { -1 };
        let n = (*layers).min(256) as usize;
        let mut order: Vec<String> = Vec::new();
        let mut tally: BTreeMap<String, i64> = BTreeMap::new();
        for _ in 0..n {
            let pick = (*self.rng.choice(&pool)).to_string();
            if !tally.contains_key(&pick) {
                order.push(pick.clone());
            }
            *tally.entry(pick).or_insert(0) += sign;
        }
        let src = if source.is_empty() { Some("skill".to_string()) } else { Some(source.clone()) };
        for st in order {
            if let Some(&steps) = tally.get(&st) {
                let sm = Mutation::StatChange {
                    target: target.clone(),
                    stat: st,
                    steps,
                    scope: scope.clone(),
                    source: src.clone(),
                    element: None,
                    per_element: None,
                    on_next: false,
                    if_type: None,
                    skill_filter: None,
                    skill_where: None,
                };
                self.apply_stat_change(&sm);
            }
        }
    }

}
