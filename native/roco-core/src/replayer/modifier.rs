//! replayer::modifier ? ??????apply_modifier + energy_cost_delta_mult??

use super::*;
use crate::battle_state::{BattleSkill, Effect, EffectKind, Mark, PendingModifier, Sprite};
use crate::journal::Mutation;
use crate::statics;
use serde_json::Value as J;
use std::collections::BTreeMap;

impl<'a> Replayer<'a> {
    pub(super) fn apply_modifier(&mut self, m: &Mutation) {
        let Mutation::ModifierInjection {
            target,
            stat,
            value,
            scope,
            mode,
            name,
            skill_filter,
            skill_where,
            if_type,
            element,
            source,
            on_next,
            ttl,
            ..
        } = m
        else {
            return;
        };
        let m_value = match value {
            Val::F(f) => *f,
            Val::I(i) => *i as f64,
            Val::B(b) => {
                if *b { 1.0 } else { 0.0 }
            }
            _ => return,
        };

        // devotion → player.devotion
        if stat == "devotion" {
            let t = if matches!(target.as_str(), "opp" | "sprite_opp" | "team_opp" | "enemy" | "opp_team") {
                self.other_team_key()
            } else {
                self.team
            };
            let t_idx = self.team_idx(t);
            let mut devotion_name = name.clone().unwrap_or_default();
            if devotion_name.is_empty() || devotion_name == "random" {
                let types: Vec<String> = statics::devotion_types().to_vec();
                if types.is_empty() {
                    return;
                }
                if mode == "add" {
                    let total = m_value as i64;
                    for _ in 0..total {
                        let pick = self.rng.choice(&types).clone();
                        *self.state.players[t_idx].devotion.entry(pick).or_insert(0) += 1;
                    }
                    return;
                }
                devotion_name = self.rng.choice(&types).clone();
            }
            let player = &mut self.state.players[t_idx];
            let cur = player.devotion.get(&devotion_name).copied().unwrap_or(0);
            let nv = match mode.as_str() {
                "add" => cur + m_value as i64,
                _ => m_value as i64,
            };
            player.devotion.insert(devotion_name, nv);
            return;
        }

        let loc = self.target_loc(target);
        let skill_scoped = target.starts_with("skill_");

        if *on_next {
            if stat == "energy_gain_delta" {
                let delta = m_value as i64;
                let src = source.clone().unwrap_or_default();
                self.sprite_mut(loc).queue_energy_gain_delta(delta, src);
                return;
            }
            let sprite = self.sprite_mut(loc);
            sprite.pending_modifiers.push(PendingModifier {
                stat: stat.clone(),
                value: m_value,
                mode: mode.clone(),
                if_type: if_type.clone(),
                name: name.clone(),
                source: source.clone(),
            });
            let skill_scoped_on = target.starts_with("skill_");
            if !skill_scoped_on && matches!(scope.as_str(), "turn" | "battlefield" | "persistent") {
                sprite.mod_scopes.insert(stat.clone(), scope.clone());
            }
            return;
        }

        // flag:"cooldown" → 写入 BattleSkill.cooldown（py replayer_stats.py 365-413）
        if stat == "cooldown" {
            let elem_f = element.as_deref().filter(|e| !e.is_empty());
            let mut target_slots: Vec<usize> = Vec::new();
            if target == "skill_opp_current" {
                let used = self.state.turn_skills[self.opp_player()]
                    .as_ref()
                    .map(|ts| ts.name.clone())
                    .unwrap_or_default();
                if !used.is_empty() {
                    for (si, bs) in self.state.players[loc.0].team[loc.1].skills.iter().enumerate() {
                        if bs.name() == used {
                            target_slots.push(si);
                        }
                    }
                }
            }
            if target_slots.is_empty() && (skill_where.is_some() || skill_filter.is_some() || elem_f.is_some()) {
                let ref_sid = if loc == Loc(self.self_player(), self.self_idx) { self.self_skill_id } else { None };
                let mark_mod = self.state.globals.mark_effects.get(self.team).map(|ms| ms.iter().filter(|mk| mk.energy_mod != 0).map(|mk| mk.energy_mod * mk.stacks).sum::<i64>()).unwrap_or(0) as f64;
                let sprite = &self.state.players[loc.0].team[loc.1];
                for (si, bs) in sprite.skills.iter().enumerate() {
                    let bs_elem = bs.element();
                    let mut info = BTreeMap::new();
                    info.insert("name".into(), Val::S(bs.name()));
                    info.insert("energy_cost".into(), Val::I(((bs.energy_cost() as f64) - mark_mod).max(0.0) as i64));
                    info.insert("element".into(), Val::S(bs_elem.clone()));
                    info.insert("skill_type".into(), Val::S(bs.skill_type()));
                    let mut ok = eval_skill_where(skill_where.as_ref(), &info);
                    if ok {
                        if let Some(f) = skill_filter.as_deref() {
                            if f != "all" && !matches_skill_filter(f, bs, Some(sprite), ref_sid) {
                                ok = false;
                            }
                        }
                    }
                    if ok {
                        if let Some(el) = elem_f {
                            if let Some(exp) = el.strip_prefix('!') {
                                if bs_elem == exp { ok = false; }
                            } else if bs_elem != el {
                                ok = false;
                            }
                        }
                    }
                    if ok {
                        target_slots.push(si);
                    }
                }
            }
            if target_slots.is_empty() && skill_scoped {
                if let Some(sid) = self.self_skill_id {
                    if let Some((spi, ssi, spos)) = self.find_skill(sid) {
                        if spi == loc.0 && ssi == loc.1 {
                            target_slots.push(spos);
                        }
                    }
                }
            }
            for si in target_slots {
                let bs = &mut self.state.players[loc.0].team[loc.1].skills[si];
                let before = bs.cooldown;
                match value {
                    Val::B(true) => bs.cooldown = (*ttl).max(1),
                    Val::B(false) => bs.cooldown = 0,
                    _ => {
                        let delta = m_value as i64;
                        bs.cooldown = if delta < 0 { (before + delta).max(0) } else { delta };
                    }
                }
            }
            return;
        }

        // speed_flat：速度点数通道（1 点 = 1 点）
        if stat == "speed_flat" && !skill_scoped {
            let steps = m_value as i64;
            let src = source.as_deref().unwrap_or("skill");
            let sprite = self.sprite_mut(loc);
            sync_stat_buff_effect(sprite, "speed_flat", steps, scope, src, false, mode);
            return;
        }

        // skill_filter=all → 分发到全部技能
        if !skill_scoped
            && skill_filter.as_deref() == Some("all")
            && SKILL_DISTRIBUTE_STATS.contains(&stat.as_str())
        {
            let mult = self.energy_cost_delta_mult(loc);
            let delta = if stat == "energy_cost" && mode != "set_base" { m_value * mult } else { m_value };
            let n = {
                let sprite = self.sprite_mut(loc);
                sprite.skills.len()
            };
            for i in 0..n {
                let (nv, bs_name) = {
                    let sprite = self.sprite_mut(loc);
                    let bs = &mut sprite.skills[i];
                    let cur = bs.modifiers.get(stat).copied().unwrap_or(0.0);
                    let nv = if mode == "set_base" {
                        let eb = bs.effective_base();
                        match stat.as_str() {
                            "energy_cost" => delta - eb.energy_cost as f64,
                            "power" => delta - eb.power as f64,
                            _ => delta,
                        }
                    } else {
                        mode_apply(cur, delta, mode)
                    };
                    (nv, bs.name())
                };
                let sprite = self.sprite_mut(loc);
                let bs = &mut sprite.skills[i];
                bs.modifiers.insert(stat.to_string(), nv);
                if scope == "permanent" && !bs_name.is_empty() {
                    sprite
                        .modifiers
                        .insert(format!("skill.{}.{}", bs_name, stat), nv);
                }
            }
            // display-only 效果（_apply_to_all_skills 尾部：source 非空时同步）
            if let Some(src) = source.as_deref().filter(|s| !s.is_empty()) {
                let delta_disp = delta; // 已含 energy_cost mult
                let sprite = self.sprite_mut(loc);
                sync_mult_display_effect(sprite, stat, 0.0, scope, src, Some(delta_disp), false);
            }
            return;
        }

        // skill_where / 非 all 过滤 / element → 匹配技能
        let elem_filter = element.as_deref().filter(|e| !e.is_empty());
        if !skill_scoped
            && (skill_where.is_some()
                || (skill_filter.is_some() && skill_filter.as_deref() != Some("all"))
                || elem_filter.is_some())
        {
            let mark_mod = self
                .state
                .globals
                .mark_effects
                .get(self.team)
                .map(|marks| {
                    marks
                        .iter()
                        .filter(|mk| mk.energy_mod != 0)
                        .map(|mk| mk.energy_mod * mk.stacks)
                        .sum::<i64>()
                })
                .unwrap_or(0) as f64;
            let mult = self.energy_cost_delta_mult(loc);
            let delta = if stat == "energy_cost" { m_value * mult } else { m_value };
            let mut applied = false;
            let ref_skill_id: Option<u64> = if loc == Loc(self.self_player(), self.self_idx) {
                self.self_skill_id
            } else if loc == Loc(self.opp_player(), self.opp_idx) {
                self.state.turn_skills[self.opp_player()]
                    .as_ref()
                    .filter(|ts| !ts.name.is_empty())
                    .and_then(|ts| {
                        self.state.players[loc.0].team[loc.1]
                            .skills
                            .iter()
                            .find(|b| b.name() == ts.name)
                            .map(|b| b.skill_id)
                    })
            } else {
                None
            };
            let n_skills = self.state.players[loc.0].team[loc.1].skills.len();
            for si in 0..n_skills {
                let matched = {
                    let sprite = &self.state.players[loc.0].team[loc.1];
                    let bs = &sprite.skills[si];
                    let bs_elem = bs.element();
                    let bs_stype = bs.skill_type();
                    let mut info = BTreeMap::new();
                    info.insert("name".into(), Val::S(bs.name()));
                    info.insert(
                        "energy_cost".into(),
                        Val::I(((bs.energy_cost() as f64) - mark_mod).max(0.0) as i64),
                    );
                    info.insert("element".into(), Val::S(bs_elem.clone()));
                    info.insert("skill_type".into(), Val::S(bs_stype));
                    let mut ok = eval_skill_where(skill_where.as_ref(), &info);
                    if ok {
                        if let Some(f) = skill_filter.as_deref() {
                            if f != "all" && !matches_skill_filter(f, bs, Some(sprite), ref_skill_id) {
                                ok = false;
                            }
                        }
                    }
                    if ok {
                        if let Some(el) = elem_filter {
                            if let Some(expected) = el.strip_prefix('!') {
                                if bs_elem == expected {
                                    ok = false;
                                }
                            } else if bs_elem != el {
                                ok = false;
                            }
                        }
                    }
                    ok
                };
                if !matched {
                    continue;
                }
                let bs = &mut self.state.players[loc.0].team[loc.1].skills[si];
                let cur = bs.modifiers.get(stat).copied().unwrap_or(0.0);
                let nv = mode_apply(cur, delta, mode);
                bs.modifiers.insert(stat.to_string(), nv);
                applied = true;
            }
            // 直改登记（_apply_to_matching_skills：跨回合持久化，
            // reapply_all_direct_mods 在每回合清理后恢复）
            if applied && scope != "turn" && (mode == "add" || mode == "set") {
                let mut dict = serde_json::Map::new();
                dict.insert("op".into(), J::from("power_mod"));
                dict.insert("attr".into(), J::from(stat.clone()));
                dict.insert("delta".into(), J::from(value.as_num().unwrap_or(0.0)));
                dict.insert("mode".into(), J::from(mode.clone()));
                if let Some(sw) = skill_where {
                    dict.insert("skill_where".into(), sw.clone());
                }
                if let Some(sf) = skill_filter {
                    dict.insert("skill_filter".into(), J::from(sf.clone()));
                }
                if let Some(el) = elem_filter {
                    dict.insert("element".into(), J::from(el));
                }
                if let Some(src) = source {
                    dict.insert("source".into(), J::from(src.clone()));
                }
                if *ttl > 0 {
                    dict.insert("ttl".into(), J::from(*ttl));
                }
                let entry = J::Object(dict);
                let sprite = self.sprite_mut(loc);
                if !sprite.trait_direct_effects.contains(&entry) {
                    sprite.trait_direct_effects.push(entry);
                }
                let team_key = if loc.0 == 0 { "A" } else { "B" };
                self.state
                    .direct_mod_sprite_ids
                    .insert((team_key.to_string(), loc.1));
            }
            // display-only 效果（_apply_to_matching_skills 尾部）
            if applied {
                if let Some(src) = source.as_deref().filter(|s| !s.is_empty()) {
                    let eff_scope = if scope.is_empty() { "battlefield" } else { scope.as_str() };
                    let (dv, dm) = if stat == "energy_cost" {
                        (Some(delta), None)
                    } else if stat == "power_mod" {
                        (Some(delta * 10.0), None)
                    } else if RATIO_STATS.contains(&stat.as_str()) {
                        let bonus = if TOTAL_BASED_RATIO_STATS.contains(&stat.as_str()) {
                            delta - 1.0
                        } else {
                            delta
                        };
                        (None, Some(bonus))
                    } else {
                        (Some(delta), None)
                    };
                    let disp_scope = if stat == "power_mod" { "battlefield" } else { eff_scope };
                    let sprite = self.sprite_mut(loc);
                    sync_matching_display_effect(sprite, stat, disp_scope, src, dv, dm, *ttl);
                }
            }
            return;
        }

        if skill_scoped {
            if let Some(pos) = target.strip_prefix("skill_at_") {
                if !self.cleared_position_stats.contains(stat) {
                    self.cleared_position_stats.insert(stat.clone());
                    let p = self.self_player();
                    let si = self.self_idx;
                    for bs in self.state.players[p].team[si].skills.iter_mut() {
                        bs.modifiers.remove(stat);
                        if stat == "drive" {
                            bs.transmission = bs.base.transmission;
                        } else if stat == "sealed" {
                            bs.sealed = false;
                        }
                    }
                }
                let pos_i: i64 = pos.rsplit('_').next().and_then(|x| x.parse().ok()).unwrap_or(0) - 1;
                let p = self.self_player();
                let si = self.self_idx;
                // py 575-576：add 模式 energy_cost 乘 energy_cost_delta_mult
                let m_value_eff = if stat == "energy_cost" && mode == "add" {
                    m_value * self.energy_cost_delta_mult(Loc(p, si))
                } else {
                    m_value
                };
                let sprite = &mut self.state.players[p].team[si];
                if pos_i >= 0 && (pos_i as usize) < sprite.skills.len() {
                    let bs = &mut sprite.skills[pos_i as usize];
                    if stat == "drive" {
                        bs.transmission = bs.base.transmission + m_value as i64;
                    } else if stat == "sealed" {
                        bs.sealed = m_value != 0.0;
                    }
                    let cur = bs.modifiers.get(stat).copied();
                    let nv = modifier_apply(cur, m_value_eff, mode, stat);
                    bs.modifiers.insert(stat.clone(), nv);
                } else {
                    apply_mode_with_defaults(&mut sprite.modifiers, stat, m_value_eff, mode);
                }
                return;
            }
            if let Some(sid) = self.self_skill_id {
                // py：target_mods = self._self_skill._modifiers（技能对象，
                // 与当前 self 精灵无关）；永久键写到 self 精灵的 _modifiers，
                // 键名取【技能对象】的名字
                // py 575-576：add 模式 energy_cost 乘 energy_cost_delta_mult
                // （仅技能级写入；永久键用原始值——py 549-555 不乘）
                let m_value_eff = if stat == "energy_cost" && mode == "add" {
                    m_value * self.energy_cost_delta_mult(loc)
                } else {
                    m_value
                };
                let located_dbg = self.find_skill(sid);
                if std::env::var("ROCO_DEBUG_DMG").is_ok() {
                    eprintln!(
                        "[rust skill-mod write] stat={stat} v={m_value_eff} sid={sid} found={}",
                        located_dbg.is_some()
                    );
                }
                let located = located_dbg;
                let located = self.find_skill(sid);
                if let Some((spi, ssi, spos)) = located {
                    let (bs_name, nv) = {
                        let bs = &mut self.state.players[spi].team[ssi].skills[spos];
                        let cur = bs.modifiers.get(stat).copied();
                        let nv = modifier_apply(cur, m_value_eff, mode, stat);
                        bs.modifiers.insert(stat.clone(), nv);
                        (bs.name(), nv)
                    };
                    if scope == "permanent" && !bs_name.is_empty() {
                        let key = format!("skill.{}.{}", bs_name, stat);
                        // 永久键写入 replayer.self（视角交换后为当前 self）
                        let sprite = self.sprite_mut(loc);
                        let cur = sprite.modifiers.get(&key).copied();
                        let nv = match mode.as_str() {
                            "set" => nv,
                            "add" => cur.unwrap_or(0.0) + m_value,
                            // py replayer.py:555 multiply：键 = (cur or 1.0) ×
                            // 【原始注入值 m.value】，不是技能修正计算后的 nv——
                            // 用 nv 会把技能本体的累积再乘进来（spec_0068：
                            // 山火 power_mult 键 py 2→4 vs rust 2→8）
                            "multiply" => {
                                let base = match cur {
                                    Some(c) if c != 0.0 => c,
                                    _ => 1.0,
                                };
                                base * m_value
                            }
                            _ => nv,
                        };
                        sprite.modifiers.insert(key.clone(), nv);
                        if std::env::var("ROCO_DEBUG_DMG").is_ok() {
                            eprintln!(
                                "[rust perm persist] turn={} key={key} +{m_value} -> {nv} (team={t} self={si})",
                                turn = self.state.turn,
                                t = self.team,
                                si = self.self_idx,
                            );
                        }
                    }
                    // py 589-592：skill 级写入走到 _apply_modifier 尾部时同样
                    // 使 target 精灵的属性缓存失效（不区分 skill_scoped）
                    if matches!(
                        stat.as_str(),
                        "atk" | "def" | "sp_atk" | "sp_def" | "damage_reduction"
                            | "power_mult" | "damage_mult" | "energy_cost_mult"
                            | "combo_mult" | "life_drain"
                    ) {
                        self.sprite_mut(loc).invalidate_stat_cache();
                    }
                    return;
                }
                let m_value_eff = if stat == "energy_cost" && mode == "add" {
                    m_value * self.energy_cost_delta_mult(loc)
                } else {
                    m_value
                };
                let sprite = self.sprite_mut(loc);
                apply_mode_with_defaults(&mut sprite.modifiers, stat, m_value_eff, mode);
                return;
            }
        }

        // 默认：sprite._modifiers
        {
            // py 575-576：add 模式 energy_cost 乘 energy_cost_delta_mult
            let m_value_eff = if stat == "energy_cost" && mode == "add" {
                m_value * self.energy_cost_delta_mult(loc)
            } else {
                m_value
            };
            let sprite = self.sprite_mut(loc);
            let cur = sprite.modifiers.get(stat).copied();
            let nv = modifier_apply(cur, m_value_eff, mode, stat);
            sprite.modifiers.insert(stat.clone(), nv);
            // py replayer 589-592：这些 stat 变更使属性缓存失效
            if matches!(
                stat.as_str(),
                "atk" | "def" | "sp_atk" | "sp_def" | "damage_reduction"
                    | "power_mult" | "damage_mult" | "energy_cost_mult"
                    | "combo_mult" | "life_drain"
            ) {
                sprite.invalidate_stat_cache();
            }
        }

        // sprite 级属性同步 ModifierEffect
        if !skill_scoped && SPRITE_LEVEL_ATTRS.contains(&stat.as_str()) {
            let source_str = source.clone().unwrap_or_else(|| "trait".into());
            let sprite = self.sprite_mut(loc);
            let existing = sprite
                .active_effects
                .iter_mut()
                .find(|e| matches!(&e.kind, EffectKind::Modifier { attr, .. } if attr == stat));
            match existing {
                Some(e) => {
                    if let EffectKind::Modifier { value: ev, .. } = &mut e.kind {
                        *ev = m_value;
                    }
                    if stat.starts_with("immune_") {
                        if let Some(n) = name {
                            e.name = n.clone();
                        }
                    }
                }
                None => {
                    let effect_name = if stat.starts_with("immune_") {
                        name.clone().unwrap_or_default()
                    } else {
                        format!("{}-{}", source.clone().unwrap_or_else(|| "trait".into()), stat)
                    };
                    sprite.active_effects.push(Effect {
                        name: effect_name,
                        source: source_str,
                        scope: scope.clone(),
                        ttl: 0,
                        cooldown: 0,
                        kind: EffectKind::Modifier {
                            target: target.clone(),
                            attr: stat.clone(),
                            value: m_value,
                            mode: mode.clone(),
                            skill_where: None,
                        },
                    });
                }
            }
        }

        // 不可见 modifier 的 scope 追踪
        if !skill_scoped && matches!(scope.as_str(), "turn" | "battlefield" | "persistent") {
            self.sprite_mut(loc)
                .mod_scopes
                .insert(stat.clone(), scope.clone());
        }

        // py _apply_modifier 630：`if self.is_headless: return ""` ——
        // 以下（可见 StatBuff + display-only StatBuff）为纯 UI 显示逻辑。
        if self.headless {
            return;
        }
        // 可见 StatBuff（py _apply_modifier 635-647）：combo/priority/
        // life_drain/power_mod 的 steps 型可见效果（_VISIBLE_MOD_STATS）
        if !skill_scoped && m_value != 0.0 {
            if matches!(stat.as_str(), "combo" | "priority" | "life_drain" | "power_mod") {
                let steps = if is_ratio_stat(stat) {
                    (m_value * step_unit(stat) as f64) as i64
                } else {
                    m_value as i64
                };
                if steps != 0 {
                    let src = source.clone().unwrap_or_else(|| "skill".into());
                    let sprite = self.sprite_mut(loc);
                    sync_stat_buff_effect(
                        sprite, stat, steps, scope, &src, false, mode.as_str(),
                    );
                }
            }
        }

        // display-only StatBuff（py _apply_modifier 尾部 648-669：
        // source 非空（特性注入）时创建 steps=0 显示效果。
        // 注意 py 此处【没有】skill_scoped 门——skill_off_0/skill_at_N
        // 的 mutation 也会在 acting 精灵上建显示效果）
        if let Some(src) = source.as_deref().filter(|s| !s.is_empty()) {
            if STAGE_STATS.contains(&stat.as_str()) {
                let sprite = self.sprite_mut(loc);
                sync_mult_display_effect(
                    sprite, stat, m_value, scope, src, None, mode == "add",
                );
            } else if matches!(stat.as_str(), "combo" | "priority" | "life_drain" | "power_mod") {
                if is_ratio_stat(stat) {
                    let sprite = self.sprite_mut(loc);
                    sync_mult_display_effect(sprite, stat, m_value, scope, src, None, false);
                } else if stat == "power_mod" {
                    let sprite = self.sprite_mut(loc);
                    sync_mult_display_effect(
                        sprite, stat, 0.0, scope, src, Some(m_value * 10.0), false,
                    );
                } else {
                    let sprite = self.sprite_mut(loc);
                    sync_mult_display_effect(
                        sprite, stat, 0.0, scope, src, Some(m_value), false,
                    );
                }
            }
        }
    }

    pub(super) fn energy_cost_delta_mult(&self, loc: Loc) -> f64 {
        self.state.players[loc.0].team[loc.1]
            .modifiers
            .get("energy_cost_delta_mult")
            .copied()
            .unwrap_or(1.0)
    }

}
