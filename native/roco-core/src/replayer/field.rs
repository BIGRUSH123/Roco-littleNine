//! replayer::field ? ????????????????????????????

use super::*;
use crate::battle_state::{BattleSkill, Effect, EffectKind, Mark, PendingModifier, Sprite};
use crate::journal::Mutation;
use crate::statics;
use serde_json::Value as J;
use std::collections::BTreeMap;

impl<'a> Replayer<'a> {
    pub(super) fn apply_mark_change(&mut self, m: &Mutation) {
        let Mutation::MarkChange { target_team, name, delta, action, ratio, source_abnormal } = m
        else {
            return;
        };
        let resolved_name = if action == "apply" && (name == "random_positive" || name == "random_negative") {
            let mut cands: Vec<String> = if name == "random_positive" {
                statics::positive_mark_names().to_vec()
            } else {
                statics::negative_mark_names().to_vec()
            };
            cands.sort();
            if cands.is_empty() {
                return;
            }
            self.rng.choice(&cands).clone()
        } else {
            name.clone()
        };
        let cname = statics::canonical_mark_name(&resolved_name).to_string();
        let name = &cname;
        let self_loc = Loc(self.self_player(), self.self_idx);
        match action.as_str() {
            "apply" => {
                let category = statics::classify_mark(name).to_string();
                let coexist = self.mark_coexist(self_loc);
                let opp_team = self.other_team_key();
                if target_team == "both" {
                    let own = self.team;
                    self.apply_mark_to(own, name, &category, *delta, coexist);
                    self.apply_mark_to(opp_team, name, &category, *delta, coexist);
                    if name == "星陨印记" && *delta > 0 {
                        self.sprite_mut(self_loc).inc_counter("opp_starfall_stacks", *delta);
                    }
                } else {
                    let team = if target_team == "own" { self.team } else { opp_team };
                    self.apply_mark_to(team, name, &category, *delta, coexist);
                    if team == opp_team && name == "星陨印记" && *delta > 0 {
                        self.sprite_mut(self_loc).inc_counter("opp_starfall_stacks", *delta);
                    }
                }
            }
            "dispel" => {
                let team = if target_team == "own" { self.team } else { self.other_team_key() };
                let count = if *delta != 0 { *delta } else { 1 };
                if let Some(marks) = self.state.globals.mark_effects.get_mut(team) {
                    if let Some(mark) = marks.iter_mut().find(|mk| mk.name == *name && mk.stacks > 0) {
                        let removed = mark.stacks.min(count);
                        mark.stacks -= removed;
                    }
                    marks.retain(|mk| mk.stacks > 0);
                }
            }
            "steal" => {
                let opp_team = self.other_team_key();
                let team = if target_team == "own" { self.team } else { opp_team };
                let from_team = if team == self.team { opp_team } else { self.team };
                let count = if *delta != 0 { *delta } else { 1 };
                let mut moved: Option<(String, i64, String)> = None;
                if !name.is_empty() {
                    if let Some(marks) = self.state.globals.mark_effects.get_mut(from_team) {
                        if let Some(mark) = marks.iter_mut().find(|mk| mk.name == *name && mk.stacks > 0) {
                            let removed = mark.stacks.min(count);
                            mark.stacks -= removed;
                            moved = Some((mark.name.clone(), removed, mark.category.clone()));
                        }
                        marks.retain(|mk| mk.stacks > 0);
                    }
                } else {
                    // 对齐 py replayer_field.py:236-248：pos + neg 顺序中随机偷取 1 种有层数的印记
                    let avail_indices: Vec<usize> = self
                        .state
                        .globals
                        .mark_effects
                        .get(from_team)
                        .map(|ms| {
                            let mut pos_idx = Vec::new();
                            let mut neg_idx = Vec::new();
                            for (i, mk) in ms.iter().enumerate() {
                                if mk.stacks > 0 {
                                    if mk.is_positive() {
                                        pos_idx.push(i);
                                    } else {
                                        neg_idx.push(i);
                                    }
                                }
                            }
                            pos_idx.extend(neg_idx);
                            pos_idx
                        })
                        .unwrap_or_default();
                    if !avail_indices.is_empty() {
                        let pick_i = *self.rng.choice(&avail_indices);
                        if let Some(marks) = self.state.globals.mark_effects.get_mut(from_team) {
                            if let Some(mark) = marks.get_mut(pick_i) {
                                let removed = mark.stacks.min(count);
                                mark.stacks -= removed;
                                moved = Some((mark.name.clone(), removed, mark.category.clone()));
                            }
                            marks.retain(|mk| mk.stacks > 0);
                        }
                    }
                }
                if let Some((mname, removed, category)) = moved {
                    let coexist = self.mark_coexist(self_loc);
                    self.apply_mark_to(team, &mname, &category, removed, coexist);
                }
            }
            "convert" => {
                let Some(source_name) = source_abnormal else { return };
                let total_stacks: i64 = self.state.players[self_loc.0].team[self_loc.1]
                    .active_effects
                    .iter()
                    .filter(|e| e.is_abnormal() && e.name == *source_name)
                    .map(|e| e.stacks())
                    .sum();
                if total_stacks <= 0 {
                    return;
                }
                let marks = ((total_stacks as f64 * *ratio) as i64).max(1);
                let mut consumed = if *ratio > 0.0 { (marks as f64 / *ratio) as i64 } else { total_stacks };
                let sprite = self.sprite_mut(self_loc);
                for e in sprite.active_effects.iter_mut() {
                    if e.is_abnormal() && e.name == *source_name {
                        if let EffectKind::Abnormal { stacks, .. } = &mut e.kind {
                            let remove = (*stacks).min(consumed);
                            *stacks -= remove;
                            consumed -= remove;
                        }
                        if consumed <= 0 {
                            break;
                        }
                    }
                }
                let team = if target_team == "own" { self.team } else { self.other_team_key() };
                let category = statics::classify_mark(name).to_string();
                let coexist = self.mark_coexist(self_loc);
                self.apply_mark_to(team, name, &category, marks, coexist);
            }
            _ => {}
        }
    }

    pub(super) fn apply_mark_to(&mut self, team: &str, name: &str, category: &str, stacks: i64, coexist: bool) {
        let me_list = self.state.globals.mark_effects.entry(team.to_string()).or_default();
        if let Some(existing) = me_list.iter_mut().find(|e| e.name == name) {
            existing.stacks += stacks;
            return;
        }
        let new_mark = match statics::mark_template(name) {
            Some(mut tpl) => {
                tpl.stacks = stacks;
                tpl
            }
            None => Mark {
                name: name.to_string(),
                source: "skill".into(),
                scope: "persistent".into(),
                stacks,
                category: category.to_string(),
                ..Mark::default()
            },
        };
        if !coexist {
            me_list.retain(|e| e.category != category);
        }
        me_list.push(new_mark);
    }

    pub(super) fn apply_transform(&mut self, m: &Mutation) {
        let Mutation::Transform { species, skills, reset_hp, reset_energy } = m else {
            return;
        };
        let loc = Loc(self.self_player(), self.self_idx);
        // py：lookup_species(name)；查不到则用当前物种数值套新名
        let new_species = match crate::species_db::get(species, "") {
            Some(entry) => entry.to_species(),
            None => {
                let cur = &self.state.players[loc.0].team[loc.1].species;
                let mut sp = cur.clone();
                sp.name = species.clone();
                sp
            }
        };
        let new_skills: Vec<BattleSkill> = skills
            .as_ref()
            .map(|names| crate::data::skills::build_skills(names))
            .unwrap_or_default();
        let sprite = self.sprite_mut(loc);
        if *reset_hp {
            sprite.current_hp = sprite.max_hp;
        }
        if *reset_energy {
            let me = sprite.max_energy();
            sprite.energy = me;
            let _ = me;
        }
        sprite.transform(new_species, new_skills);
    }

    pub(super) fn apply_abnormal_change(&mut self, m: &Mutation) {
        let Mutation::AbnormalChange { target, name, delta, scope } = m else { return };
        let loc = self.target_loc(target);
        // py replayer 844-846：萌化（delta>0）走 apply_moe 形态退化
        // （不经过免疫门与普通 abnormal 叠加）
        if name == "萌化" && *delta > 0 {
            let uncapped_moe = {
                let sp = &self.state.players[loc.0].team[loc.1];
                !sp.trait_suppressed
                    && crate::engine::trait_json_global(&sp.species.ability)
                        .and_then(|d| d.get("uncapped_moe").and_then(|x| x.as_bool()))
                        .unwrap_or(false)
            };
            let removed = {
                let sprite = self.sprite_mut(loc);
                sprite.apply_moe(*delta, uncapped_moe);
                sprite.moe_position
            };
            let _ = removed;
            return;
        }
        if *delta > 0 {
            let elems = self.state.players[loc.0].team[loc.1].species.elements();
            if statics::is_element_immune(&elems, name) {
                return;
            }
            if self.check_immune(loc, "immune_abnormal", name) {
                return;
            }
        }
        self.sync_abnormal_effect(loc, name, *delta, scope);
    }

    pub(super) fn sync_abnormal_effect(&mut self, loc: Loc, name: &str, delta: i64, scope: &str) {
        let sprite = self.sprite_mut(loc);
        let existing = sprite
            .active_effects
            .iter_mut()
            .find(|e| e.is_abnormal() && e.name == name);
        if let Some(existing) = existing {
            if let EffectKind::Abnormal { stacks, .. } = &mut existing.kind {
                *stacks += delta;
            }
            let cur_stacks = existing.stacks();
            if cur_stacks <= 0 {
                sprite.active_effects.retain(|e| !(e.is_abnormal() && e.name == name));
            } else if name == "引电" && cur_stacks >= 2 {
                let elems = sprite.species.elements();
                if !statics::is_element_immune(&elems, "引电") {
                    let mult = statics::element_mult("电", &elems);
                    let dmg = crate::damage::py_round(sprite.max_hp as f64 * 0.25 * mult).max(1);
                    sprite.take_damage(dmg);
                }
                sprite.update_stacks("引电", cur_stacks - 2);
            }
            return;
        }
        if delta <= 0 {
            return;
        }
        let new_effect = match statics::abnormal_template(name) {
            Some(mut tpl) => {
                if !scope.is_empty() {
                    tpl.scope = scope.to_string();
                }
                if let EffectKind::Abnormal { stacks, tick_per_stack, .. } = &mut tpl.kind {
                    *stacks = delta;
                    // py replayer.py:886-896 从模板构造时【没有】拷贝 tick_per_stack
                    // ——实际生效的是 dataclass 默认 True（寄生模板是 False，
                    // 但回合末 tick 仍按层数算，spec_0149 小皮球 44 vs 22 即此）。
                    // 必须复刻这个 quirk，不能"修正"它。
                    *tick_per_stack = true;
                }
                tpl
            }
            None => Effect {
                name: name.to_string(),
                source: "skill".into(),
                scope: scope.to_string(),
                ttl: 0,
                cooldown: 0,
                kind: EffectKind::Abnormal {
                    stacks: delta,
                    tick_damage_pct: 0.0,
                    tick_element: String::new(),
                    decay_on_tick: false,
                    max_stacks: 0,
                    tick_per_stack: true,
                    absorb_to_source: false,
                    release_on_action: false,
                    release_on_damage: false,
                },
            },
        };
        sprite.active_effects.push(new_effect);
        if name == "引电" && delta >= 2 {
            let elems = sprite.species.elements();
            if !statics::is_element_immune(&elems, "引电") {
                let mult = statics::element_mult("电", &elems);
                let dmg = crate::damage::py_round(sprite.max_hp as f64 * 0.25 * mult).max(1);
                sprite.take_damage(dmg);
            }
            sprite.update_stacks("引电", delta - 2);
        }
    }

    pub(super) fn apply_dispel(&mut self, m: &Mutation) {
        let Mutation::Dispel { target, what, name, limit, source, .. } = m else { return };
        let loc = self.target_loc(target);
        match what.as_str() {
            "positive" => {
                if let Some(src) = source {
                    dispel_by_source(self.sprite_mut(loc), src, true);
                } else {
                    let n = limit.unwrap_or(-1);
                    self.sprite_mut(loc).dispel_positive(n);
                }
            }
            "negative" => {
                let removed = if let Some(src) = source {
                    dispel_by_source(self.sprite_mut(loc), src, false)
                } else {
                    let n = limit.unwrap_or(-1);
                    self.sprite_mut(loc).dispel_negative(n)
                };
                self.dispel_actuals.push(removed as i64);
                if removed > 0 {
                    self.sprite_mut(loc).inc_counter("self_neg_dispel_count", 1);
                }
            }
            "abnormal" => {
                if let Some(src) = source {
                    let sprite = self.sprite_mut(loc);
                    sprite.active_effects.retain(|e| !(e.source == *src && e.is_abnormal()));
                } else {
                    let nm = name.clone().unwrap_or_default();
                    // py replayer 931-938：驱散萌化异常 → 解除形态退化
                    if nm == "萌化" && self.sprite_mut(loc).moe_position > 0 {
                        let pos = self.sprite_mut(loc).moe_position;
                        self.sprite_mut(loc).remove_moe(pos);
                    } else {
                        self.sprite_mut(loc).remove_effect(&nm, "abnormal");
                    }
                }
            }
            "mark" => {
                // py replayer_stats.py 787-850：支持 team_both / _OWN_TARGET_ALIASES / 敌方，limit=None 时驱散全部
                let teams: Vec<&str> = if target == "team_both" {
                    vec!["A", "B"]
                } else if matches!(
                    target.as_str(),
                    "self" | "sprite_self" | "team_own" | "own" | "own_team"
                ) {
                    vec![self.team]
                } else {
                    vec![self.other_team_key()]
                };
                for t in teams {
                    let Some(all_marks) = self.state.globals.mark_effects.get_mut(t) else {
                        continue;
                    };
                    let mut matching_indices: Vec<usize> = all_marks
                        .iter()
                        .enumerate()
                        .filter(|(_, mk)| {
                            mk.stacks > 0
                                && match name {
                                    Some(nm) if !nm.is_empty() => mk.name == *nm,
                                    _ => true,
                                }
                        })
                        .map(|(i, _)| i)
                        .collect();
                    if matching_indices.is_empty() {
                        continue;
                    }
                    if let Some(lim) = *limit {
                        if lim > 0 {
                            let mut remaining = lim;
                            while remaining > 0 && !matching_indices.is_empty() {
                                let idx = *self.rng.choice(&matching_indices);
                                let removed = all_marks[idx].stacks.min(remaining);
                                all_marks[idx].stacks -= removed;
                                remaining -= removed;
                                if all_marks[idx].stacks <= 0 {
                                    matching_indices.retain(|&i| i != idx);
                                }
                            }
                            all_marks.retain(|mk| mk.stacks > 0);
                            continue;
                        }
                    }
                    for idx in matching_indices {
                        all_marks[idx].stacks = 0;
                    }
                    all_marks.retain(|mk| mk.stacks > 0);
                }
            }
            _ => {}
        }
    }

    pub(super) fn apply_steal(&mut self, m: &Mutation) {
        let Mutation::Steal { from_target, what, name, amount, action } = m else { return };
        match what.as_str() {
            "positive" => {
                let from_loc = self.target_loc(from_target);
                let self_loc = Loc(self.self_player(), self.self_idx);
                let positives: Vec<Effect> = self.state.players[from_loc.0].team[from_loc.1]
                    .active_effects
                    .iter()
                    .filter(|e| e.is_stat_buff() && e.steps() > 0)
                    .cloned()
                    .collect();
                if action == "copy" {
                    let sprite = self.sprite_mut(self_loc);
                    for e in positives {
                        sprite.add_effect(e);
                    }
                } else {
                    self.state.players[from_loc.0].team[from_loc.1]
                        .active_effects
                        .retain(|e| !(e.is_stat_buff() && e.steps() > 0));
                    let sprite = self.sprite_mut(self_loc);
                    for e in positives {
                        sprite.add_effect(e);
                    }
                }
            }
            "energy" => {
                let amount = amount.unwrap_or(0);
                if std::env::var("ROCO_DEBUG_DMG").is_ok() {
                    let sl = Loc(self.self_player(), self.self_idx);
                    let fl = self.target_loc(from_target);
                    eprintln!(
                        "[rust steal] from_target={from_target} amount={amount} swapped={} self=({},{})e={} from=({},{})e={}",
                        self.swapped,
                        sl.0,
                        sl.1,
                        self.state.players[sl.0].team[sl.1].energy,
                        fl.0,
                        fl.1,
                        self.state.players[fl.0].team[fl.1].energy,
                    );
                }
                if from_target == "team_opp" {
                    let opp_p = self.opp_player();
                    let mut total_stolen = 0;
                    for s in self.state.players[opp_p].team.iter_mut() {
                        if s.energy <= 0 {
                            continue;
                        }
                        let s_stolen = s.energy.min(amount);
                        s.lose_energy(s_stolen);
                        total_stolen += s_stolen;
                    }
                    let self_loc = Loc(self.self_player(), self.self_idx);
                    self.sprite_mut(self_loc).gain_energy(total_stolen);
                    if total_stolen > 0 {
                        self.sprite_mut(self_loc).inc_counter("energy_stolen_count", 1);
                    }
                } else {
                    let from_loc = self.target_loc(from_target);
                    let stolen = self.state.players[from_loc.0].team[from_loc.1].energy.min(amount);
                    self.state.players[from_loc.0].team[from_loc.1].lose_energy(stolen);
                    let self_loc = Loc(self.self_player(), self.self_idx);
                    self.sprite_mut(self_loc).gain_energy(stolen);
                    if stolen > 0 {
                        self.sprite_mut(self_loc).inc_counter("energy_stolen_count", 1);
                    }
                }
            }
            "mark" => {
                let from_team = if from_target == "team_own" { "A" } else { "B" };
                let to_team = self.team;
                if let Some(nm) = name {
                    let found = self.state.globals.mark_effects.get(from_team).and_then(|ms| {
                        ms.iter().find(|mk| mk.name == *nm && mk.stacks > 0).map(|mk| {
                            (mk.stacks, mk.category.clone())
                        })
                    });
                    if let Some((stacks, category)) = found {
                        if let Some(ms) = self.state.globals.mark_effects.get_mut(from_team) {
                            ms.retain(|mk| !(mk.name == *nm && mk.stacks <= 0));
                            ms.retain(|mk| mk.stacks > 0);
                        }
                        let coexist = self.mark_coexist(Loc(self.self_player(), self.self_idx));
                        self.apply_mark_to(to_team, nm, &category, stacks, coexist);
                    }
                }
            }
            _ => {}
        }
    }

    pub(super) fn apply_tick(&mut self, m: &Mutation) {
        let Mutation::Tick { target, abnormal_name } = m else { return };
        let loc = self.target_loc(target);
        let sprite = self.sprite_mut(loc);
        let stacks = sprite.get_stacks(abnormal_name);
        if stacks <= 0 {
            return;
        }
        let mut dmg_pct = 0.03f64;
        let mut tick_element = String::new();
        let mut tick_per_stack = true;
        for e in &sprite.active_effects {
            if e.is_abnormal() && e.name == *abnormal_name {
                if let EffectKind::Abnormal {
                    tick_damage_pct: p,
                    tick_element: el,
                    tick_per_stack: ps,
                    ..
                } = &e.kind
                {
                    if *p != 0.0 {
                        dmg_pct = *p;
                    }
                    tick_element = el.clone();
                    tick_per_stack = *ps;
                    break;
                }
            }
        }
        let raw = if tick_per_stack {
            crate::damage::py_round(sprite.max_hp as f64 * dmg_pct * stacks as f64).max(1)
        } else {
            crate::damage::py_round(sprite.max_hp as f64 * dmg_pct).max(1)
        };
        let attrs = sprite.species.elements();
        let mult = statics::element_mult(&tick_element, &attrs);
        let dmg = crate::damage::py_round(raw as f64 * mult).max(1);
        sprite.take_damage(dmg);
    }

    pub(super) fn apply_double(&mut self, m: &Mutation) {
        let Mutation::Double { target, what, name } = m else { return };
        let loc = self.target_loc(target);
        match what.as_str() {
            "positive" => {
                self.sprite_mut(loc).double_positive();
            }
            "negative" => {
                self.sprite_mut(loc).double_negative();
            }
            "abnormal" => {
                let nm = name.clone().unwrap_or_default();
                let sprite = self.sprite_mut(loc);
                let stacks = sprite.get_stacks(&nm);
                if stacks > 0 {
                    sprite.update_stacks(&nm, stacks * 2);
                }
            }
            _ => {}
        }
    }

    /// Exchange：HP 比例 / 效果 / 技能 / 相邻技能换位。
    pub(super) fn apply_exchange(&mut self, what: &str) {
        let a = Loc(self.self_player(), self.self_idx);
        let b = Loc(self.opp_player(), self.opp_idx);
        match what {
            "hp_ratio" => {
                let (a_hp, a_max) = {
                    let sa = self.sprite_mut(a);
                    (sa.current_hp, sa.max_hp)
                };
                let (b_hp, b_max) = {
                    let sb = self.sprite_mut(b);
                    (sb.current_hp, sb.max_hp)
                };
                let new_a = if b_max != 0 {
                    crate::damage::py_round(b_hp as f64 / b_max as f64 * a_max as f64)
                } else {
                    0
                };
                let new_b = if a_max != 0 {
                    crate::damage::py_round(a_hp as f64 / a_max as f64 * b_max as f64)
                } else {
                    0
                };
                self.sprite_mut(a).current_hp = new_a;
                self.sprite_mut(b).current_hp = new_b;
            }
            "effects" => {
                let ea = self.sprite_mut(a).active_effects.clone();
                let eb = self.sprite_mut(b).active_effects.clone();
                self.sprite_mut(a).active_effects = eb;
                self.sprite_mut(b).active_effects = ea;
            }
            "skills" => {
                let sa = self.sprite_mut(a).skills.clone();
                let sb = self.sprite_mut(b).skills.clone();
                self.sprite_mut(a).skills = sb;
                self.sprite_mut(b).skills = sa;
            }
            "adjacent_skills" => {
                let pre_ids: Vec<u64> = {
                    let sprite = self.sprite_mut(a);
                    let ids: Vec<u64> = sprite.skills.iter().map(|b| b.skill_id).collect();
                    let n = sprite.skills.len();
                    let mut i = 0;
                    while i + 1 < n {
                        if i % 2 == 0 {
                            sprite.skills.swap(i, i + 1);
                        }
                        i += 2;
                    }
                    ids
                };
                let moved: Vec<u64> = self.state.players[a.0].team[a.1]
                    .skills
                    .iter()
                    .enumerate()
                    .filter_map(|(i, bs)| {
                        if pre_ids.get(i).copied() != Some(bs.skill_id) {
                            Some(bs.skill_id)
                        } else {
                            None
                        }
                    })
                    .collect();
                let team_a = if a.0 == 0 { "A" } else { "B" };
                let opp_ai = self.state.players[1 - a.0].active_index;
                for sid in moved {
                    self.moved_skill_positions.push((team_a, a.1, opp_ai, sid));
                }
            }
            _ => {}
        }
    }

    pub(super) fn apply_effect_delta(&mut self, m: &Mutation) {        let Mutation::EffectDelta { target, what, delta } = m else { return };
        let loc = self.target_loc(target);
        let sprite = self.sprite_mut(loc);
        for e in sprite.active_effects.iter_mut() {
            match &mut e.kind {
                EffectKind::Abnormal { stacks, max_stacks, .. } if what == "negative" => {
                    let mut new_stacks = *stacks + delta;
                    if *max_stacks != 0 && new_stacks > *max_stacks {
                        new_stacks = *max_stacks;
                    }
                    *stacks = new_stacks;
                }
                EffectKind::StatBuff { stat_key, steps, .. } => {
                    let direction = if stat_key == "energy_cost" {
                        if what == "negative" && *steps > 0 {
                            1
                        } else if what == "positive" && *steps < 0 {
                            -1
                        } else {
                            0
                        }
                    } else if what == "positive" && *steps > 0 {
                        1
                    } else if what == "negative" && *steps < 0 {
                        -1
                    } else {
                        0
                    };
                    *steps += direction * delta;
                }
                _ => {}
            }
        }
        if what == "positive" {
            for key in ["combo", "power", "priority"] {
                let val = sprite.modifiers.get(key).copied().unwrap_or(0.0);
                if val > 0.0 {
                    sprite.modifiers.insert(key.to_string(), val + *delta as f64);
                }
            }
            for key in ["energy_cost"] {
                let val = sprite.modifiers.get(key).copied().unwrap_or(0.0);
                if val < 0.0 {
                    sprite.modifiers.insert(key.to_string(), val - *delta as f64);
                }
            }
        }
    }

    pub(super) fn apply_burst_grant(&mut self, m: &Mutation) {
        let Mutation::BurstGrant { target, skill_where, skill_filter, effects, .. } = m else {
            return;
        };
        let loc = self.target_loc(target);
        let sprite = self.sprite_mut(loc);
        for bs in sprite.skills.iter_mut() {
            if let Some(sw) = skill_where {
                let mut info = BTreeMap::new();
                info.insert("name".into(), Val::S(bs.name()));
                info.insert("energy_cost".into(), Val::I(bs.energy_cost()));
                info.insert("element".into(), Val::S(bs.base.element.clone()));
                info.insert("skill_type".into(), Val::S(bs.base.skill_type.clone()));
                if !eval_skill_where(Some(sw), &info) {
                    continue;
                }
            }
            if let Some(f) = skill_filter {
                if f != "all" && !matches_skill_filter(f, bs, None, None) {
                    continue;
                }
            }
            bs.burst_effects.extend(effects.iter().cloned());
            bs.modifiers
                .insert("burst".into(), if !bs.burst_effects.is_empty() { 1.0 } else { 0.0 });
        }
    }

    pub(super) fn apply_trait_interaction(&mut self, m: &Mutation) {
        let Mutation::TraitInteraction { action, target, copy_from, new_ability } = m else {
            return;
        };
        let loc = if matches!(target.as_str(), "sprite_self" | "self") {
            Loc(self.self_player(), self.self_idx)
        } else {
            Loc(self.opp_player(), self.opp_idx)
        };
        match action.as_str() {
            "suppress" => {
                self.sprite_mut(loc).trait_suppressed = true;
            }
            "remove" => {
                let sprite = self.sprite_mut(loc);
                sprite.trait_suppressed = true;
                if let Some(ab) = new_ability {
                    sprite.species.ability = ab.clone();
                    sprite.species.ability_id = 0;
                    sprite.trait_suppressed = false;
                }
            }
            "copy" => {
                let from_loc = if copy_from.as_deref() == Some("sprite_opp") {
                    Loc(self.opp_player(), self.opp_idx)
                } else {
                    Loc(self.self_player(), self.self_idx)
                };
                if from_loc == loc {
                    return;
                }
                let (ability, ability_id) = {
                    let src = self.sprite_mut(from_loc);
                    (src.species.ability.clone(), src.species.ability_id)
                };
                if ability.is_empty() && ability_id == 0 {
                    return;
                }
                let sprite = self.sprite_mut(loc);
                sprite.species.ability = ability;
                sprite.species.ability_id = ability_id;
                sprite.trait_suppressed = false;
            }
            _ => {}
        }
    }
}
