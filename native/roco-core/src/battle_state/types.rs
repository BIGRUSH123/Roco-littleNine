//! battle_state::types ? ???????????????????

use super::*;
use serde::{Deserialize, Serialize};
use serde_json::Value as J;
use std::collections::BTreeMap;
use std::sync::atomic::{AtomicU64, Ordering};

#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq)]
pub struct Species {
    #[serde(default)]
    pub name: String,
    #[serde(default)]
    pub number: String,
    #[serde(default)]
    pub form: String,
    #[serde(default)]
    pub appearance: String,
    #[serde(default)]
    pub attributes: String, // 逗号分隔元素，如 "火,翼"
    #[serde(default)]
    pub bloodline: String,
    #[serde(default)]
    pub ability: String,
    #[serde(default)]
    pub ability_id: i64,
    #[serde(default)]
    pub pre_species: String,
    #[serde(default)]
    pub bloodline_skills: IMap,
    // 六维（base；effective_stat 用 initial_stats 而非这里）
    #[serde(default)]
    pub base: BTreeMap<String, i64>,
}

impl Species {
    pub fn elements(&self) -> Vec<String> {
        self.attributes
            .split(',')
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .collect()
    }
    pub fn display_name(&self) -> String {
        if !self.appearance.is_empty() {
            format!("{}（{}）", self.name, self.appearance)
        } else if !self.form.is_empty() {
            format!("{}（{}）", self.name, self.form)
        } else {
            self.name.clone()
        }
    }
    pub fn is_leader_stage(&self) -> bool {
        self.form.contains("首领")
    }
}

// ── 技能 ──

pub fn next_skill_id() -> u64 {
    use std::sync::atomic::{AtomicU64, Ordering};
    static COUNTER: AtomicU64 = AtomicU64::new(1);
    COUNTER.fetch_add(1, Ordering::Relaxed)
}

/// 战斗中技能槽 = 静态 SkillJson + 可变状态。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct BattleSkill {
    #[serde(default)]
    pub skill_id: u64,
    pub base: crate::data::skills::SkillJson,
    #[serde(default)]
    pub modifiers: FMap,
    #[serde(default)]
    pub replaced_by: Option<crate::data::skills::SkillJson>,
    #[serde(default)]
    pub cooldown: i64,
    #[serde(default = "one_f")]
    pub next_attack_mult: f64,
    #[serde(default)]
    pub nullified: bool,
    #[serde(default)]
    pub sealed: bool,
    #[serde(default)]
    pub is_temporary: bool,
    #[serde(default)]
    pub transmission: i64,
    #[serde(default)]
    pub element_override: String,
    #[serde(default)]
    pub mech_energy_reduction: i64,
    #[serde(default)]
    pub burst_effects: Vec<IrPayload>,
    #[serde(default)]
    pub morph_temp: bool,
}

fn one_f() -> f64 { 1.0 }

impl BattleSkill {
    pub fn from_base(base: crate::data::skills::SkillJson) -> Self {
        let transmission = base.transmission;
        BattleSkill {
            skill_id: next_skill_id(),
            base,
            modifiers: BTreeMap::new(),
            replaced_by: None,
            cooldown: 0,
            next_attack_mult: 1.0,
            nullified: false,
            sealed: false,
            is_temporary: false,
            transmission,
            element_override: String::new(),
            mech_energy_reduction: 0,
            burst_effects: vec![],
            morph_temp: false,
        }
    }

    pub fn effective_base(&self) -> &crate::data::skills::SkillJson {
        self.replaced_by.as_ref().unwrap_or(&self.base)
    }

    /// 变身产物的能耗修正（如 复写 energy_delta = -2）；非变身槽位返回 0。
    pub fn henshin_cost_delta(&self) -> i64 {
        if self.morph_temp || self.replaced_by.is_none() {
            return 0;
        }
        self.base
            .morph
            .as_ref()
            .and_then(|v| v.get("energy_delta"))
            .and_then(|v| v.as_i64())
            .unwrap_or(0)
    }

    pub fn name(&self) -> String {
        if self.nullified {
            return "(打断)".into();
        }
        self.effective_base().name.clone()
    }

    pub fn element(&self) -> String {
        if !self.element_override.is_empty() {
            return self.element_override.clone();
        }
        if self.nullified {
            return String::new();
        }
        self.effective_base().element.clone()
    }

    pub fn skill_type(&self) -> String {
        if self.nullified {
            return "物攻".into();
        }
        self.effective_base().skill_type.clone()
    }

    pub fn counter(&self) -> String {
        if self.nullified {
            return "无".into();
        }
        self.effective_base().counter.clone()
    }

    pub fn priority(&self) -> i64 {
        if self.nullified {
            return 0;
        }
        self.effective_base().priority
            + self.modifiers.get("priority").copied().unwrap_or(0.0) as i64
    }

    pub fn combo(&self) -> i64 {
        let base_combo = if self.nullified { -1 } else { self.effective_base().combo };
        let combo_set = self.modifiers.get("combo_set").copied().unwrap_or(0.0) as i64;
        if combo_set > 0 {
            return combo_set;
        }
        base_combo + self.modifiers.get("combo").copied().unwrap_or(0.0) as i64
    }

    pub fn combo_keyword(&self) -> bool {
        let b = self.effective_base();
        match b.combo_keyword {
            Some(flag) => flag,
            None => b.combo >= 2,
        }
    }

    pub fn power(&self) -> i64 {
        let base_power = if self.nullified { 0 } else { self.effective_base().power };
        base_power + self.modifiers.get("power").copied().unwrap_or(0.0) as i64
    }

    pub fn energy_cost(&self) -> i64 {
        let base_cost = if self.nullified { 0 } else { self.effective_base().energy_cost };
        base_cost
            + self.modifiers.get("energy_cost").copied().unwrap_or(0.0) as i64
            + self.mech_energy_reduction
    }

    pub fn is_attack(&self) -> bool {
        if self.nullified {
            return true;
        }
        matches!(self.effective_base().skill_type.as_str(), "物攻" | "魔攻" | "动态攻击")
    }

    /// 技能自带声明的 `flag:"blood_price"` 兑换率（py declared_hp_energy_price）。
    pub fn declared_hp_energy_price(&self) -> f64 {
        fn scan(effects: &[serde_json::Value]) -> f64 {
            for e in effects {
                let Some(obj) = e.as_object() else { continue };
                let op = obj.get("op").and_then(|v| v.as_str()).unwrap_or("");
                if op == "flag_set" {
                    if obj.get("flag").and_then(|v| v.as_str()) == Some("blood_price") {
                        if let Some(val) = obj.get("value").and_then(|v| v.as_f64()) {
                            if val > 0.0 {
                                return val;
                            }
                        }
                    }
                }
                for key in ["then", "else", "effects"] {
                    if let Some(arr) = obj.get(key).and_then(|v| v.as_array()) {
                        let v = scan(arr);
                        if v > 0.0 {
                            return v;
                        }
                    }
                }
            }
            0.0
        }
        scan(&self.effective_base().effects)
    }

    pub fn is_defense(&self) -> bool {
        if self.nullified {
            return false;
        }
        self.effective_base().skill_type == "防御"
    }

    pub fn is_status(&self) -> bool {
        if self.nullified {
            return false;
        }
        self.effective_base().skill_type == "状态"
    }

    pub fn load_permanent_mods(&mut self, sprite_modifiers: &FMap) {
        if self.base.name.is_empty() {
            return;
        }
        let prefix = format!("skill.{}.", self.base.name);
        for (key, value) in sprite_modifiers {
            if let Some(stat) = key.strip_prefix(&prefix) {
                self.modifiers.insert(stat.to_string(), *value);
            }
        }
    }
}

// ── 效果对象（vm/effect.py 层级）──

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct Effect {
    pub name: String,
    #[serde(default)]
    pub source: String,
    #[serde(default = "default_scope")]
    pub scope: String,
    #[serde(default)]
    pub ttl: i64,
    #[serde(default)]
    pub cooldown: i64,
    #[serde(rename = "kind")]
    pub kind: EffectKind,
}

pub(super) fn default_scope() -> String { "battlefield".into() }

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(tag = "effect_type", rename_all = "snake_case")]
pub enum EffectKind {
    Observer {
        #[serde(default)]
        cond: IrPayload,
        #[serde(default)]
        then: Vec<IrPayload>,
        #[serde(default)]
        listen: Vec<String>,
        #[serde(default = "one_i")]
        threshold: i64,
        #[serde(default = "default_true")]
        reset_on_fire: bool,
    },
    Modifier {
        #[serde(default = "default_sprite_self")]
        target: String,
        #[serde(default)]
        attr: String,
        #[serde(default)]
        value: f64,
        #[serde(default = "default_add")]
        mode: String,
        #[serde(default)]
        skill_where: Option<IrPayload>,
    },
    Abnormal {
        #[serde(default)]
        stacks: i64,
        #[serde(default)]
        tick_damage_pct: f64,
        #[serde(default)]
        tick_element: String,
        #[serde(default)]
        decay_on_tick: bool,
        #[serde(default)]
        max_stacks: i64,
        #[serde(default = "default_true")]
        tick_per_stack: bool,
        #[serde(default)]
        absorb_to_source: bool,
        #[serde(default)]
        release_on_action: bool,
        #[serde(default)]
        release_on_damage: bool,
    },
    StatBuff {
        #[serde(default)]
        stat_key: String,
        #[serde(default)]
        steps: i64,
        #[serde(default)]
        display_mult: Option<f64>,
        #[serde(default)]
        display_value: Option<f64>,
        #[serde(default)]
        is_inherent: bool,
    },
    State {
        #[serde(default)]
        state_type: String,
        #[serde(default)]
        params: IrPayload,
    },
    /// MarkEffect 的精灵级副本（印记本体在 GlobalState）
    Mark,
    /// GrantEffect：机制授予声明（aura / element_convert / morph / grant_choice）
    Grant {
        #[serde(default)]
        mechanism: String,
        #[serde(default = "default_self_affects")]
        affects: String,
        #[serde(default)]
        payload: IrPayload,
    },
}

fn one_i() -> i64 { 1 }
fn default_true() -> bool { true }
fn default_add() -> String { "add".into() }
fn default_sprite_self() -> String { "sprite_self".into() }
fn default_self_affects() -> String { "self".into() }

impl Effect {
    pub fn is_stat_buff(&self) -> bool { matches!(self.kind, EffectKind::StatBuff { .. }) }
    pub fn is_abnormal(&self) -> bool { matches!(self.kind, EffectKind::Abnormal { .. }) }
    pub fn is_state(&self) -> bool { matches!(self.kind, EffectKind::State { .. }) }
    pub fn is_modifier(&self) -> bool { matches!(self.kind, EffectKind::Modifier { .. }) }
    pub fn is_grant(&self) -> bool { matches!(self.kind, EffectKind::Grant { .. }) }

    pub fn steps(&self) -> i64 {
        match &self.kind {
            EffectKind::StatBuff { steps, .. } => *steps,
            _ => 0,
        }
    }

    pub fn set_steps(&mut self, steps: i64) {
        if let EffectKind::StatBuff { steps: s, .. } = &mut self.kind {
            *s = steps;
        }
    }

    pub fn stacks(&self) -> i64 {
        match &self.kind {
            EffectKind::Abnormal { stacks, .. } => *stacks,
            _ => 0,
        }
    }

    /// EffectObject.should_clear。
    pub fn should_clear(&self, reason: &str) -> bool {
        if reason == "reload" {
            return true;
        }
        match self.scope.as_str() {
            "turn" => reason == "turn_end",
            "battlefield" => reason == "leave" || reason == "faint",
            "persistent" => reason == "faint",
            _ => false,
        }
    }
}

// ── 精灵 ──

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct PendingModifier {
    #[serde(default)]
    pub stat: String,
    #[serde(default)]
    pub value: f64,
    #[serde(default = "default_set_pm")]
    pub mode: String,
    #[serde(default)]
    pub if_type: Option<String>,
    #[serde(default)]
    pub name: Option<String>,
    #[serde(default)]
    pub source: Option<String>,
}

fn default_set_pm() -> String { "set".into() }

/// 进化之力的首领形态数据（由 Python 导出器预计算）。
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct LeaderForm {
    #[serde(flatten)]
    pub species: Species,
    #[serde(default)]
    pub initial_stats: IMap,
    #[serde(default)]
    pub max_hp: i64,
}
