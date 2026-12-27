//! battle_state::sprite_impl ? Sprite ??????????????????????

use super::*;
use serde_json::Value as J;
use std::collections::BTreeMap;

impl Sprite {
    pub fn is_fainted(&self) -> bool { self.current_hp <= 0 }
    pub fn name(&self) -> String { self.species.name.clone() }
    pub fn priority_mod(&self) -> i64 { self.sum_steps("priority") }

    /// stat_key 的总步数（StatBuffEffect 求和）。
    pub fn sum_steps(&self, stat_key: &str) -> i64 {
        self.active_effects
            .iter()
            .filter(|e| e.is_stat_buff())
            .filter_map(|e| match &e.kind {
                EffectKind::StatBuff { stat_key: k, steps, .. } if k == stat_key => Some(*steps),
                _ => None,
            })
            .sum()
    }

    /// 六维/非六维属性经效果修正后的有效值。
    pub fn effective_stat(&self, stat_key: &str) -> i64 {
        let total_steps = self.sum_steps(stat_key);
        if NON_PCT_KEYS.contains(&stat_key) {
            return total_steps;
        }
        let base = self.initial_stats.get(stat_key).copied().unwrap_or(0);
        if stat_key == "speed" {
            let mut total = (base + total_steps * SPEED_STEP + self.sum_steps("speed_flat")) as f64;
            let ratio = self.modifiers.get("speed").copied().unwrap_or(0.0);
            if ratio != 0.0 {
                total *= 1.0 + ratio;
            }
            crate::damage::py_round(total).max(0)
        } else {
            crate::damage::py_round(base as f64 * (1.0 + total_steps as f64 / STEP_PCT)).max(0)
        }
    }

    pub fn take_damage(&mut self, amount: i64) -> i64 {
        let actual = self.current_hp.min(amount);
        self.current_hp -= actual;
        if self.current_hp > 0 {
            self.check_freeze_death();
        }
        actual
    }

    pub fn heal(&mut self, amount: i64) -> i64 {
        let actual = (self.max_hp - self.current_hp).min(amount);
        self.current_hp += actual;
        actual
    }

    pub fn max_energy(&self) -> i64 {
        for e in &self.active_effects {
            if let EffectKind::Modifier { attr, value, .. } = &e.kind {
                if attr == "max_energy" {
                    return *value as i64;
                }
            }
        }
        10
    }

    pub fn energy_gain_delta(&self) -> i64 {
        for e in &self.active_effects {
            if let EffectKind::Modifier { attr, value, .. } = &e.kind {
                if attr == "energy_gain_delta" {
                    return *value as i64 + self.energy_gain_delta_turn;
                }
            }
        }
        if let Some(&v) = self.modifiers.get("energy_gain_delta") {
            return v as i64 + self.energy_gain_delta_turn;
        }
        self.energy_gain_delta_turn
    }

    pub fn queue_energy_gain_delta(&mut self, delta: i64, source: String) {
        if delta != 0 {
            self.pending_energy_gain_delta.push((delta, source));
        }
    }

    pub fn arm_pending_energy_gain(&mut self) -> i64 {
        if self.pending_energy_gain_delta.is_empty() {
            return 0;
        }
        let total: i64 = self.pending_energy_gain_delta.iter().map(|(d, _)| *d).sum();
        self.pending_energy_gain_delta.clear();
        self.energy_gain_delta_turn += total;
        total
    }

    pub fn clear_turn_energy_gain(&mut self) {
        self.energy_gain_delta_turn = 0;
    }

    pub fn gain_energy(&mut self, amount: i64) -> i64 {
        self.gain_energy_opt(amount, false)
    }

    pub fn gain_energy_opt(&mut self, amount: i64, overflow: bool) -> i64 {
        if amount <= 0 {
            return 0;
        }
        let adj = (amount + self.energy_gain_delta()).max(0);
        if adj <= 0 {
            return 0;
        }
        let actual = if overflow {
            adj
        } else {
            (self.max_energy() - self.energy).max(0).min(adj)
        };
        self.energy += actual;
        actual
    }

    pub fn lose_energy(&mut self, amount: i64) -> i64 {
        let actual = self.energy.min(amount);
        self.energy -= actual;
        actual
    }

    /// 局内动态等级变动（基准 60，范围 1..=100），等比例重算六维并保留 HP 比例。
    pub fn change_level(&mut self, delta: i64) -> i64 {
        if self.base_level_stats.is_empty() {
            self.base_level_stats = self.initial_stats.clone();
        }
        let old_lv = self.level;
        let new_lv = (old_lv + delta).clamp(1, 100);
        let actual = new_lv - old_lv;
        if actual == 0 {
            return 0;
        }
        let hp_ratio = if self.max_hp > 0 {
            self.current_hp as f64 / self.max_hp as f64
        } else {
            1.0
        };
        self.level = new_lv;
        let scale = new_lv as f64 / 60.0;
        for (k, v) in &self.base_level_stats {
            self.initial_stats.insert(k.clone(), crate::damage::py_round(*v as f64 * scale).max(1));
        }
        let new_max_hp = self.initial_stats.get("hp").copied().unwrap_or(self.max_hp);
        self.max_hp = new_max_hp;
        if self.current_hp > 0 {
            self.current_hp = crate::damage::py_round(new_max_hp as f64 * hp_ratio).clamp(1, new_max_hp);
        }
        self.invalidate_stat_cache();
        if actual > 0 {
            self.inc_counter("level_gained", actual);
        }
        actual
    }

    /// py Sprite.transform：替换 species + skills，保留 HP 比例/能量/效果/计数器。
    pub fn transform(&mut self, new_species: Species, new_skills: Vec<BattleSkill>) {
        let hp_ratio = self.current_hp as f64 / self.max_hp.max(1) as f64;
        self.species = new_species.clone();
        let final_stats = crate::species_db::compute_final_stats(
            &new_species.base,
            self.nature.as_deref(),
            &self.iv,
        );
        self.initial_stats = final_stats.clone();
        // 注意：py transform 不失效 _stat_cache（旧缓存会一直用到下次显式失效），
        // 此处必须保持一致——spec_0141 的差异在 rust 提前填充了缓存，见
        // rule_agent::estimate_damage 的绕行。
        self.max_hp = final_stats.get("hp").copied().unwrap_or(self.max_hp);
        self.current_hp =
            crate::damage::py_round(self.max_hp as f64 * hp_ratio).max(1);
        if !new_skills.is_empty() {
            self.skills = new_skills;
        }
        self.first_action = true;
        if std::env::var("ROCO_DEBUG_DMG").is_ok() {
            eprintln!(
                "[rust transform] -> {} no={} nature={:?} iv={:?} stats={:?}",
                self.name(), new_species.number, self.nature, self.iv, self.initial_stats
            );
        }
    }

    /// py Sprite._build_moe_chain：沿 pre_species 向下走到最低形态（带外观匹配与环检测）。
    pub fn build_moe_chain(&mut self) {
        let mut chain = vec![self.species.clone()];
        let mut seen: std::collections::BTreeSet<(String, String, String)> =
            std::collections::BTreeSet::new();
        seen.insert((
            self.species.number.clone(),
            self.species.name.clone(),
            self.species.appearance.clone(),
        ));
        let mut current = self.species.clone();
        while !current.pre_species.is_empty() {
            let Some(pre) =
                crate::species_db::lookup_by_number(&current.pre_species, &current.appearance)
            else {
                break;
            };
            let sp = pre.to_species();
            let key = (sp.number.clone(), sp.name.clone(), sp.appearance.clone());
            if !seen.insert(key) {
                break;
            }
            chain.push(sp.clone());
            current = sp;
        }
        self.moe_chain = chain;
    }

    fn reset_moe_state(&mut self) {
        self.moe_chain.clear();
        self.moe_position = 0;
        self.moe_origin = None;
        self.moe_origin_skills.clear();
    }

    /// py Sprite._sync_moe_status_effect。
    fn sync_moe_status_effect(&mut self) {
        self.remove_effect("萌化", "abnormal");
        if self.moe_position > 0 {
            if let Some(mut tpl) = crate::statics::abnormal_template("萌化") {
                if let EffectKind::Abnormal { stacks, .. } = &mut tpl.kind {
                    *stacks = self.moe_position;
                }
                self.active_effects.push(tpl);
            }
        }
    }

    /// py Sprite._seal_exclusive_skills。
    fn seal_exclusive_skills(&mut self) -> Vec<String> {
        let species_name = self.species.name.clone();
        let mut events = Vec::new();
        for bs in self.skills.iter_mut() {
            let ex = bs.base.exclusive_to.clone();
            if !ex.is_empty() && ex != species_name && !bs.sealed {
                bs.sealed = true;
                events.push(format!("{} 专属技能锁定(需{})", bs.name(), ex));
            }
        }
        events
    }

    /// py Sprite._unseal_exclusive_skills。
    fn unseal_exclusive_skills(&mut self) -> Vec<String> {
        let mut events = Vec::new();
        for bs in self.skills.iter_mut() {
            if !bs.base.exclusive_to.is_empty() && bs.sealed {
                bs.sealed = false;
                events.push(format!("{} 专属技能解锁", bs.name()));
            }
        }
        events
    }

    /// py Sprite.apply_moe：施加萌化，沿进化链向下退化。
    pub fn apply_moe(&mut self, stacks: i64, uncapped_moe: bool) -> Vec<String> {
        if stacks <= 0 {
            return vec![];
        }
        if !self.moe_chain.is_empty() && (self.moe_position as usize) < self.moe_chain.len() {
            let expected = self.moe_chain[self.moe_position as usize].number.clone();
            if self.species.number != expected {
                self.reset_moe_state();
            }
        }
        if self.moe_chain.is_empty() {
            self.moe_origin = Some(self.species.clone());
            self.moe_origin_skills = self.skills.clone();
            self.build_moe_chain();
            self.moe_position = 0;
        }
        let max_pos = self.moe_chain.len() as i64 - 1;
        let new_pos = self.moe_position + stacks;
        let no_worry = uncapped_moe;
        if self.moe_position >= max_pos {
            if no_worry {
                self.moe_position = new_pos;
                self.sync_moe_status_effect();
                let tname = self.species.ability.clone();
                return vec![format!(
                    "{} 萌化层数+{stacks}(共{}层，{tname})",
                    self.name(), self.moe_position
                )];
            }
            return vec![format!("{} 已是最低形态，免疫萌化", self.name())];
        }
        let actual_new = new_pos.min(max_pos);
        let target = self.moe_chain[actual_new as usize].clone();
        let old_name = self.name();
        self.transform(target, vec![]);
        self.moe_position = actual_new;
        self.sync_moe_status_effect();
        self.remove_effect("首领化", "");
        let mut events = vec![format!(
            "{old_name} 萌化 → 变为{}({}层)",
            self.name(), self.moe_position
        )];
        events.extend(self.seal_exclusive_skills());
        if new_pos > max_pos && no_worry {
            self.moe_position = new_pos;
            self.sync_moe_status_effect();
            let tname = self.species.ability.clone();
            events.push(format!(
                "{} 萌化层数+{}(共{}层，{tname})",
                self.name(), new_pos - max_pos, self.moe_position
            ));
        }
        events
    }

    /// py Sprite.remove_moe：沿进化链向上恢复。
    pub fn remove_moe(&mut self, stacks: i64) -> i64 {
        if stacks <= 0 || self.moe_position <= 0 {
            return 0;
        }
        let removed = stacks.min(self.moe_position);
        let new_pos = self.moe_position - removed;
        let (target_species, target_skills) = if new_pos == 0 {
            let sp = self.moe_origin.clone().unwrap_or_else(|| self.species.clone());
            let sk = self.moe_origin_skills.clone();
            self.moe_chain.clear();
            self.moe_origin = None;
            self.moe_origin_skills.clear();
            (sp, sk)
        } else {
            (self.moe_chain[new_pos as usize].clone(), vec![])
        };
        self.transform(target_species, target_skills);
        self.moe_position = new_pos;
        self.sync_moe_status_effect();
        self.unseal_exclusive_skills();
        removed
    }

    pub fn frozen_hp(&self) -> i64 {        let stacks = self.get_stacks("冻结");
        if stacks > 0 {
            crate::damage::py_round(self.max_hp as f64 * 0.05 * stacks as f64)
        } else {
            0
        }
    }

    pub fn check_freeze_death(&mut self) -> bool {
        if self.is_fainted() {
            return false;
        }
        let fhp = self.frozen_hp();
        if fhp > 0 && self.current_hp < fhp {
            self.current_hp = 0;
            return true;
        }
        false
    }

    pub fn get_stacks(&self, name: &str) -> i64 {
        self.active_effects
            .iter()
            .filter(|e| e.is_abnormal() && e.name == name)
            .map(|e| e.stacks())
            .sum()
    }

    pub fn find_abnormal(&mut self, name: &str) -> Option<&mut Effect> {
        self.active_effects
            .iter_mut()
            .find(|e| e.is_abnormal() && e.name == name)
    }

    /// sprite.add_effect：StatBuff 按 (stat_key, scope) 合并；Abnormal 按名合并。
    pub fn add_effect(&mut self, mut effect: Effect) {
        // StatBuff：同名同 scope 合并步数
        if effect.is_stat_buff() {
            let (sk, sc, st) = match &effect.kind {
                EffectKind::StatBuff { stat_key, steps, .. } => {
                    (stat_key.clone(), effect.scope.clone(), *steps)
                }
                _ => unreachable!(),
            };
            for existing in self.active_effects.iter_mut() {
                if existing.is_stat_buff() && existing.scope == sc {
                    if let EffectKind::StatBuff { stat_key: ek, steps: es, .. } = &mut existing.kind
                    {
                        if *ek == sk {
                            *es += st;
                            return;
                        }
                    }
                }
            }
            self.active_effects.push(effect);
            return;
        }
        // Abnormal：同名合并层数
        if effect.is_abnormal() {
            let aname = effect.name.clone();
            for existing in self.active_effects.iter_mut() {
                if existing.is_abnormal() && existing.name == aname {
                    if let EffectKind::Abnormal { stacks, .. } = &mut existing.kind {
                        *stacks += effect.stacks();
                    }
                    self.check_freeze_death();
                    return;
                }
            }
            let is_freeze = aname == "冻结";
            self.active_effects.push(effect);
            if is_freeze {
                self.check_freeze_death();
            }
            return;
        }
        // State / Modifier / Observer / 其他：直接追加
        self.active_effects.push(effect);
    }

    pub fn remove_effect(&mut self, name: &str, category: &str) {
        self.active_effects
            .retain(|e| !(e.name == name && (category.is_empty() || effect_is_category(e, category))));
    }

    pub fn update_stacks(&mut self, name: &str, stacks: i64) {
        if let Some(ae) = self.find_abnormal(name) {
            if stacks > 0 {
                if let EffectKind::Abnormal { stacks: s, .. } = &mut ae.kind {
                    *s = stacks;
                }
            } else {
                self.active_effects.retain(|e| !(e.is_abnormal() && e.name == name));
            }
        } else if stacks > 0 {
            // 从模板创建
            if let Some(tpl) = crate::statics::abnormal_template(name) {
                let mut eff = tpl;
                if let EffectKind::Abnormal { stacks: s, .. } = &mut eff.kind {
                    *s = stacks;
                }
                self.active_effects.push(eff);
            }
        }
    }

    /// 清除指定 scope 的全部效果 + 同步 _modifiers。
    pub fn clear_effects(&mut self, scope: &str) {
        let scopes: Vec<&str> = if scope == "battlefield" || scope == "turn" {
            vec![scope, "aura"]
        } else {
            vec![scope]
        };
        let len_before = self.active_effects.len();
        let mut changed = false;
        let had_grant_removed = self.active_effects.iter().any(|e| {
            e.is_grant() && scopes.contains(&e.scope.as_str())
        });
        self.active_effects
            .retain(|e| !scopes.contains(&e.scope.as_str()));
        if len_before != self.active_effects.len() {
            changed = true;
        }
        if had_grant_removed {
            let has_aura = self.active_effects.iter().any(|e| {
                matches!(&e.kind, EffectKind::Grant { mechanism, .. } if mechanism == "aura")
            });
            if !has_aura {
                self.aura_applied.retain(|(prefix, _, _), _| prefix != "aura");
            }
        }
        let mod_scopes = self.mod_scopes.clone();
        for (mod_key, mod_scope) in &mod_scopes {
            if *mod_scope == scope || ((scope == "battlefield" || scope == "turn") && mod_scope == "aura")
            {
                self.modifiers.remove(mod_key);
                self.mod_scopes.remove(mod_key);
                changed = true;
            }
        }
        // py clear_effects：changed 时 _invalidate_stat_cache
        if changed {
            if std::env::var("ROCO_DEBUG_DMG").is_ok() {
                eprintln!(
                    "[rust clear] {} scope={} changed=true mod_scopes_before={:?}",
                    self.name(),
                    scope, mod_scopes
                );
            }
            self.invalidate_stat_cache();
        }
    }

    pub fn dispel_positive(&mut self, count: i64) -> usize {
        let targets: Vec<usize> = self
            .active_effects
            .iter()
            .enumerate()
            .filter(|(_, e)| {
                e.is_stat_buff()
                    && e.steps() > 0
                    && e.scope != "permanent"
                    && e.scope != "aura"
            })
            .map(|(i, _)| i)
            .take(if count >= 0 { count as usize } else { usize::MAX })
            .collect();
        let n = targets.len();
        for i in targets.into_iter().rev() {
            self.active_effects.remove(i);
        }
        n
    }

    pub fn dispel_negative(&mut self, count: i64) -> usize {
        let targets: Vec<usize> = self
            .active_effects
            .iter()
            .enumerate()
            .filter(|(_, e)| {
                e.is_stat_buff()
                    && e.steps() < 0
                    && e.scope != "permanent"
                    && e.scope != "aura"
            })
            .map(|(i, _)| i)
            .take(if count >= 0 { count as usize } else { usize::MAX })
            .collect();
        let n = targets.len();
        for i in targets.into_iter().rev() {
            self.active_effects.remove(i);
        }
        n
    }

    pub fn double_positive(&mut self) -> usize {
        let mut n = 0;
        for e in self.active_effects.iter_mut() {
            if let EffectKind::StatBuff { steps, .. } = &mut e.kind {
                if *steps > 0 {
                    *steps *= 2;
                    n += 1;
                }
            }
        }
        n
    }

    pub fn double_negative(&mut self) -> usize {
        let mut n = 0;
        for e in self.active_effects.iter_mut() {
            if let EffectKind::StatBuff { steps, .. } = &mut e.kind {
                if *steps < 0 {
                    *steps *= 2;
                    n += 1;
                }
            }
        }
        n
    }

    /// 回合末 TTL 衰减。返回被移除的效果。
    pub fn decrement_ttl(&mut self) -> Vec<Effect> {
        let mut removed = Vec::new();
        let mut surviving = Vec::new();
        for mut e in self.active_effects.drain(..) {
            if e.ttl > 0 {
                e.ttl -= 1;
                if e.ttl <= 0 {
                    removed.push(e);
                    continue;
                }
            }
            surviving.push(e);
        }
        self.active_effects = surviving;
        removed
    }

    pub fn process_pending_effects(&mut self) -> Vec<Effect> {
        let mut activated = Vec::new();
        let mut remaining = Vec::new();
        let pending = std::mem::take(&mut self.pending_effects);
        for (mut eff, delay) in pending {
            let delay = delay - 1;
            if delay <= 0 {
                self.add_effect(eff.clone());
                activated.push(eff);
            } else {
                remaining.push((eff, delay));
            }
        }
        self.pending_effects = remaining;
        activated
    }

    /// consume_pending_modifiers：消耗匹配 if_type 的 pending modifiers。
    pub fn consume_pending_modifiers(&mut self, skill_type: &str) -> Vec<PendingModifier> {
        let mut consumed = Vec::new();
        let mut remaining = Vec::new();
        let pending = std::mem::take(&mut self.pending_modifiers);
        for m in pending {
            let matched = match &m.if_type {
                None => true,
                Some(t) if t.is_empty() => true,
                Some(t) => skill_type_matches(skill_type, t),
            };
            if matched {
                let cur = self.modifiers.get(&m.stat).copied();
                let nv = match m.mode.as_str() {
                    "set" => m.value,
                    "add" => cur.unwrap_or(0.0) + m.value,
                    "multiply" => {
                        if cur.is_some() {
                            cur.unwrap() * m.value
                        } else {
                            m.value
                        }
                    }
                    _ => m.value,
                };
                self.modifiers.insert(m.stat.clone(), nv);
                consumed.push(m);
            } else {
                remaining.push(m);
            }
        }
        self.pending_modifiers = remaining;
        consumed
    }

    pub fn inc_counter(&mut self, key: &str, delta: i64) -> i64 {
        let v = self.counters.get(key).copied().unwrap_or(0) + delta;
        self.counters.insert(key.to_string(), v);
        v
    }

    /// atk_with_modifiers 等：round(initial * (1 + _modifiers[stat]))。
    /// Python _rebuild_stat_cache：base 缺省 100。
    /// py Sprite.{atk,def,sp_atk,sp_def}_with_modifiers：带缓存的读
    /// （缓存仅在 _invalidate_stat_cache 时失效——transform 后保持旧值，
    /// 属 py 既有行为，必须镜像）。其他 stat 无缓存，按需计算。
    pub fn stat_with_modifiers(&self, stat: &str) -> i64 {
        match stat {
            "atk" | "def" | "sp_atk" | "sp_def" => {
                let mut cache = self.stat_cache.borrow_mut();
                if cache.is_none() {
                    *cache = Some(self.compute_stat_cache());
                }
                let c = cache.as_ref().unwrap();
                match stat {
                    "atk" => c[0],
                    "def" => c[1],
                    "sp_atk" => c[2],
                    _ => c[3],
                }
            }
            _ => {
                let base = self.initial_stats.get(stat).copied().unwrap_or(100);
                let m = self.modifiers.get(stat).copied().unwrap_or(0.0);
                crate::damage::py_round(base as f64 * (1.0 + m))
            }
        }
    }

    /// py Sprite._invalidate_stat_cache。
    pub fn invalidate_stat_cache(&self) {
        *self.stat_cache.borrow_mut() = None;
    }

    /// py Sprite._rebuild_stat_cache。
    fn compute_stat_cache(&self) -> [i64; 4] {
        if std::env::var("ROCO_DEBUG_DMG").is_ok() {
            eprintln!(
                "[rust stat-cache] {} atk_mod={:?} base={:?}",
                self.name(),
                self.modifiers.get("atk"),
                self.initial_stats.get("atk")
            );
        }        let atk_base = self.initial_stats.get("atk").copied().unwrap_or(100);
        let def_base = self.initial_stats.get("def").copied().unwrap_or(100);
        let sp_atk_base = self.initial_stats.get("sp_atk").copied().unwrap_or(100);
        let sp_def_base = self.initial_stats.get("sp_def").copied().unwrap_or(100);
        let atk_mod = self.modifiers.get("atk").copied().unwrap_or(0.0);
        let def_mod = self.modifiers.get("def").copied().unwrap_or(0.0);
        let sp_atk_mod = self.modifiers.get("sp_atk").copied().unwrap_or(0.0);
        let sp_def_mod = self.modifiers.get("sp_def").copied().unwrap_or(0.0);
        [
            crate::damage::py_round(atk_base as f64 * (1.0 + atk_mod)),
            crate::damage::py_round(def_base as f64 * (1.0 + def_mod)),
            crate::damage::py_round(sp_atk_base as f64 * (1.0 + sp_atk_mod)),
            crate::damage::py_round(sp_def_base as f64 * (1.0 + sp_def_mod)),
        ]
    }

    /// _modifiers 直读修正。
    pub fn modifier(&self, key: &str, default: f64) -> f64 {
        self.modifiers.get(key).copied().unwrap_or(default)
    }

    /// 混血判定（bloodline.py::is_mixed_blood）。
    pub fn is_mixed_blood(&self) -> bool {
        let bl = self.bloodline.trim();
        if bl.is_empty() {
            return false;
        }
        if matches!(bl, "首领" | "污染" | "奇异") {
            return true;
        }
        !self.species.elements().iter().any(|e| e == bl)
    }

    /// 解除情报遮蔽状态（木桶状态 / 月陨星状态）。
    pub fn release_intel_states(&mut self, on: &str) {
        self.active_effects.retain(|e| !crate::statics::is_intel_state(&e.name, on));
    }
}

