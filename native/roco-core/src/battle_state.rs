//! battle_state — 可变战斗状态层（移植自 sim/sprite.py + globals.py +
//! player.py + battleskill.py 的状态字段；效果对象层级来自 vm/effect.py）。
//!
//! 设计：
//! - 效果统一为 `Effect { identity, kind }`，kind 对应 EffectObject 子类；
//! - Python 的效果/属性缓存（dirty 重建）不移植——按需重算，行为等价；
//! - save/restore = `BattleState::clone()`（廉价结构体克隆，MCTS 回滚）；
//! - 技能引用用 `skill_id`（构造期唯一编号），镜像 Python 对象引用语义
//!   （换位后引用跟随技能对象）。

use crate::journal::IrPayload;
use crate::resolve::Val;
use serde::{Deserialize, Serialize};
use serde_json::Value as J;
use std::collections::{BTreeMap, BTreeSet};

pub type IMap = BTreeMap<String, i64>;
pub type FMap = BTreeMap<String, f64>;

#[path = "battle_state/types.rs"]
mod types;
#[path = "battle_state/sprite_impl.rs"]
mod sprite_impl;
pub use self::types::*;

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct Sprite {
    pub species: Species,
    #[serde(default)]
    pub bloodline: String,
    #[serde(default)]
    pub bloodline_skills: IMap,
    pub skills: Vec<BattleSkill>,
    #[serde(default)]
    pub initial_stats: IMap,
    #[serde(default)]
    pub nature: Option<String>,
    #[serde(default)]
    pub iv: IMap,
    #[serde(default)]
    pub current_hp: i64,
    #[serde(default)]
    pub max_hp: i64,
    #[serde(default = "ten_i")]
    pub energy: i64,
    #[serde(default = "sixty_i")]
    pub level: i64,
    #[serde(default)]
    pub base_level_stats: IMap,
    #[serde(default)]
    pub active_effects: Vec<Effect>,
    #[serde(default)]
    pub entry_turn: i64,
    #[serde(default)]
    pub counters: IMap,
    /// 光环已应用步数内部追踪（键：(prefix, source, stat)，与业务 counters 分离）
    #[serde(skip)]
    pub aura_applied: BTreeMap<(String, String, String), i64>,
    #[serde(default = "default_true2")]
    pub first_action: bool,
    #[serde(default = "default_true2")]
    pub first_action_battle: bool,
    #[serde(default)]
    pub pending_return: bool,
    #[serde(default)]
    pub interrupted: bool,
    #[serde(default)]
    pub locked_turns: i64,
    #[serde(default)]
    pub extra_skill_use: bool,
    #[serde(default)]
    pub charging: bool,
    #[serde(default)]
    pub charged_skill_index: i64,
    /// 引用跟随技能对象（用 skill_id 而非位置）
    #[serde(default)]
    pub charged_skill_ref: Option<u64>,
    #[serde(default)]
    pub modifiers: FMap,
    #[serde(default)]
    pub mod_scopes: BTreeMap<String, String>,
    #[serde(default)]
    pub last_abnormal_dmg: IMap,
    #[serde(default)]
    pub pending_effects: Vec<(Effect, i64)>,
    #[serde(default)]
    pub pending_modifiers: Vec<PendingModifier>,
    #[serde(default)]
    pub pending_energy_gain_delta: Vec<(i64, String)>,
    #[serde(default)]
    pub energy_gain_delta_turn: i64,
    #[serde(default)]
    pub trait_suppressed: bool,
    /// 属性缓存（py Sprite._stat_cache_dirty / _cached_*）：None=脏。
    /// 仅 invalidate_stat_cache 时清空——transform 后保持旧值（py 既有行为）
    #[serde(skip)]
    pub stat_cache: std::cell::RefCell<Option<[i64; 4]>>,
    #[serde(default)]
    pub moe_chain: Vec<Species>,
    #[serde(default)]
    pub moe_position: i64,
    #[serde(default)]
    pub moe_origin: Option<Species>,
    #[serde(default)]
    pub moe_origin_skills: Vec<BattleSkill>,
    /// 进化之力目标形态候选列表（动作 17-21，Python 导出器预计算）
    #[serde(default)]
    pub leader_forms: Vec<LeaderForm>,
    /// 进化之力目标形态（兼容旧单候选字段；None = 无可用进化）
    #[serde(default)]
    pub leader_form: Option<LeaderForm>,
    /// 愿力血脉技能（Python 导出器按血脉预查；None = 无）
    #[serde(default)]
    pub bloodline_skill: Option<crate::data::skills::SkillJson>,
    /// 特性直改效果（原始 dict，供每回合重放）
    #[serde(default)]
    pub trait_direct_effects: Vec<J>,
    /// 直改修正追踪：技能名 → {attr: 累计 delta}（_remove_direct_mods 用）
    #[serde(default)]
    pub direct_mod_tracked: BTreeMap<String, BTreeMap<String, f64>>,
    /// 直改 set 模式原值追踪：技能名 → {attr: Option<prev>}（_remove_direct_mods 用）
    #[serde(default)]
    pub direct_mod_set_prev: BTreeMap<String, BTreeMap<String, Option<f64>>>,
}

fn ten_i() -> i64 { 10 }
fn sixty_i() -> i64 { 60 }
fn default_true2() -> bool { true }

// 步数换算常量（sprite.py）
const SPEED_STEP: i64 = 10;
const STEP_PCT: f64 = 10.0;

/// 非百分比型 stat_key
const NON_PCT_KEYS: &[&str] = &["power", "priority", "energy_cost", "combo", "life_drain", "combo_mult"];


fn effect_is_category(e: &Effect, category: &str) -> bool {
    match category {
        "stat" => e.is_stat_buff(),
        "abnormal" => e.is_abnormal(),
        "state" => e.is_state(),
        _ => true,
    }
}

/// sprite._skill_type_matches
pub fn skill_type_matches(skill_type: &str, if_type: &str) -> bool {
    match if_type {
        "attack" => matches!(skill_type, "物攻" | "魔攻" | "动态攻击"),
        "defense" => skill_type == "防御",
        "status" => skill_type == "状态",
        _ => false,
    }
}

// ── 道具 / 玩家 ──

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct Item {
    pub name: String,
    pub max_uses: i64,
    #[serde(default)]
    pub cooldown_turns: i64,
    #[serde(default)]
    pub uses: i64,
    #[serde(default)]
    pub last_use_turn: i64,
}

impl Item {
    pub fn can_use(&self, current_turn: i64) -> bool {
        if self.uses >= self.max_uses {
            return false;
        }
        !(self.cooldown_turns != 0
            && self.uses > 0
            && current_turn - self.last_use_turn < self.cooldown_turns)
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct PlayerState {
    pub name: String,
    pub team: Vec<Sprite>,
    #[serde(default = "four_i")]
    pub lives: i64,
    #[serde(default)]
    pub active_index: usize,
    #[serde(default)]
    pub item: Option<Item>,
    #[serde(default)]
    pub devotion: IMap,
    #[serde(default)]
    pub consec_voluntary_switches: i64,
    #[serde(default = "neg_one_i")]
    pub last_switched_out_index: i64,
}

fn four_i() -> i64 { 4 }
fn neg_one_i() -> i64 { -1 }

impl PlayerState {
    pub fn active(&self) -> &Sprite {
        &self.team[self.active_index]
    }
    pub fn active_mut(&mut self) -> &mut Sprite {
        &mut self.team[self.active_index]
    }
    pub fn alive_sprites(&self) -> Vec<usize> {
        self.team
            .iter()
            .enumerate()
            .filter(|(_, s)| !s.is_fainted())
            .map(|(i, _)| i)
            .collect()
    }
    pub fn find_replacement(&self) -> Option<usize> {
        for i in self.alive_sprites() {
            if i != self.active_index {
                return Some(i);
            }
        }
        None
    }
}

// ── 印记（GlobalEffects）──

#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq)]
pub struct Mark {
    pub name: String,
    #[serde(default)]
    pub source: String,
    #[serde(default = "default_scope")]
    pub scope: String,
    #[serde(default)]
    pub ttl: i64,
    #[serde(default)]
    pub stacks: i64,
    #[serde(default = "default_positive")]
    pub category: String,
    #[serde(default)]
    pub power_bonus: i64,
    #[serde(default)]
    pub power_mult: f64,
    #[serde(default)]
    pub damage_mult: f64,
    #[serde(default)]
    pub speed_penalty: i64,
    #[serde(default)]
    pub energy_mod: i64,
    #[serde(default)]
    pub turn_end_energy: i64,
    #[serde(default)]
    pub turn_end_damage_pct: f64,
    #[serde(default)]
    pub turn_end_damage_element: String,
    #[serde(default)]
    pub switch_damage_pct: f64,
    #[serde(default)]
    pub switch_energy_loss: i64,
    #[serde(default)]
    pub starfall_damage: i64,
    #[serde(default)]
    pub leave_random_debuffs: i64,
    #[serde(default)]
    pub buff_bonus_layers: i64,
    #[serde(default)]
    pub trigger_energy_cost: i64,
    #[serde(default)]
    pub trigger_dual_atk_steps: i64,
    #[serde(default)]
    pub condition: String,
}

fn default_positive() -> String { "positive".into() }

impl Mark {
    pub fn is_positive(&self) -> bool { self.category == "positive" }
}

#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq)]
pub struct GlobalState {
    #[serde(default)]
    pub weather: String,
    #[serde(default)]
    pub weather_turns: i64,
    #[serde(default)]
    pub is_night: bool,
    #[serde(default)]
    pub mark_effects: BTreeMap<String, Vec<Mark>>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq)]
pub struct TurnSkillInfo {
    pub name: String,
    pub element: String,
    pub skill_type: String,
    pub energy_cost: Option<i64>,
}

// ── 延迟 / 调度 ──

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct PendingEffect {
    #[serde(default)]
    pub team: String,
    #[serde(default)]
    pub effect: IrPayload,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Default)]
pub struct PendingEscape {
    #[serde(default)]
    pub team: String,
    #[serde(default)]
    pub sprite_idx: usize,
    /// py 存的是 user_name（replayer.py:1331 / battle.py:1525），urgent 的
    /// 即时结算按【在场精灵名字】校验（battle_mechanics.py:460），按下标会
    /// 在双重脱离时误匹配新登场者（spec_0164 sim19 多脱离一次）。
    #[serde(default)]
    pub user_name: String,
    #[serde(default)]
    pub inherit: bool,
    /// py：仅 urgent 的 pending escape 会被 _resolve_pending_escape_if_urgent
    /// 即时结算；普通脱离等玩家/agent 选择（headless 下保持挂起）
    #[serde(default)]
    pub urgent: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ScheduledEffect {
    pub turn: i64,
    #[serde(default = "default_turn_start_s")]
    pub phase: String,
    #[serde(default)]
    pub effects: Vec<IrPayload>,
    #[serde(default)]
    pub source: Option<String>,
    #[serde(default)]
    pub ctx_snapshot: IrPayload,
}

fn default_turn_start_s() -> String { "turn_start".into() }

// ── 对局规格输入（Python 侧构建）──

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct SpriteSpec {
    pub name: String,
    #[serde(default)]
    pub form: String,
    #[serde(default)]
    pub appearance: String,
    #[serde(default)]
    pub number: String,
    #[serde(default)]
    pub attributes: String,
    #[serde(default)]
    pub ability: String,
    #[serde(default)]
    pub ability_id: i64,
    #[serde(default)]
    pub pre_species: String,
    #[serde(default)]
    pub bloodline: String,
    #[serde(default)]
    pub bloodline_skills: IMap,
    #[serde(default)]
    pub base: IMap,
    #[serde(default)]
    pub initial_stats: IMap,
    #[serde(default)]
    pub nature: Option<String>,
    #[serde(default)]
    pub iv: IMap,
    #[serde(default = "ten_i")]
    pub energy: i64,
    pub skills: Vec<crate::data::skills::SkillJson>,
    /// 进化之力目标形态候选列表（动作 17-21）
    #[serde(default)]
    pub leader_forms: Vec<LeaderForm>,
    /// 进化之力目标形态（兼容旧单候选字段）
    #[serde(default)]
    pub leader_form: Option<LeaderForm>,
    /// 愿力血脉技能
    #[serde(default)]
    pub bloodline_skill: Option<crate::data::skills::SkillJson>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct PlayerSpec {
    pub name: String,
    #[serde(default = "four_i")]
    pub lives: i64,
    #[serde(default)]
    pub item: Option<Item>,
    #[serde(default)]
    pub devotion: IMap,
    pub sprites: Vec<SpriteSpec>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct BattleSpec {
    #[serde(default)]
    pub weather: String,
    #[serde(default = "four_i2")]
    pub lives: i64,
    #[serde(default)]
    pub seed: i64,
    pub players: [PlayerSpec; 2],
}

fn four_i2() -> i64 { 4 }

// ── 对局可变状态 ──

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct LastChoiceExecution {
    pub choices: Vec<IrPayload>,
    pub branch: usize,
    pub skill_name: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct BattleState {
    pub players: [PlayerState; 2], // [A, B]
    #[serde(default)]
    pub globals: GlobalState,
    #[serde(default)]
    pub turn: i64,
    #[serde(default)]
    pub winner: Option<String>,
    #[serde(default)]
    pub team_counters: BTreeMap<String, IMap>,
    #[serde(default)]
    pub last_skill_used: [String; 2],
    /// 引擎级 pending_effects：team → effects（borrowed_restore 等共用）
    #[serde(default)]
    pub pending_effects: BTreeMap<String, Vec<IrPayload>>,
    #[serde(default)]
    pub scheduled_effects: Vec<ScheduledEffect>,
    #[serde(default)]
    pub pending_escape: Option<PendingEscape>,
    /// 借用/愿力还原：键 "team:slot"
    #[serde(default)]
    pub borrowed_restore: BTreeMap<String, BattleSkill>,
    #[serde(default)]
    pub wish_restore: BTreeMap<String, BattleSkill>,
    // ── VM 引擎级状态 ──
    #[serde(default)]
    pub burst_effects: BTreeMap<String, Vec<(String, Vec<IrPayload>)>>,
    #[serde(default)]
    pub burst_names: BTreeMap<String, BTreeSet<String>>,
    #[serde(default)]
    pub counter_values: IMap,
    /// 直改修正生效中的精灵集合（team, sprite_index）
    #[serde(default)]
    pub direct_mod_sprite_ids: BTreeSet<(String, usize)>,
    /// skill_history：skill_id → [(技能名, IR 载荷数组, tag)]
    #[serde(default)]
    pub skill_history: BTreeMap<u64, Vec<(String, Vec<IrPayload>, IrPayload)>>,
    #[serde(default)]
    pub skill_tags: BTreeMap<u64, IMap>,
    #[serde(default)]
    pub devotion_effect_cache: BTreeMap<String, Vec<IrPayload>>,
    // ── 上回合/本回合系别与能耗寄存器 ──
    #[serde(default)]
    pub last_turn_elements: [IMap; 2],
    #[serde(default)]
    pub last_turn_energy: [i64; 2],
    #[serde(default)]
    pub turn_elements: [IMap; 2],
    #[serde(default)]
    pub turn_energy: [i64; 2],
    #[serde(default)]
    pub turn_skills: [Option<TurnSkillInfo>; 2],
    #[serde(default)]
    pub replaced_restore: BTreeSet<(String, usize)>,
    /// py battle._mcts_sim：MCTS 仿真模式（跳过 UI 显示效果创建与事件字符串）。
    /// 不参与序列化与摘要——只影响 replayer 的显示效果分支。
    #[serde(skip)]
    pub mcts_sim: bool,
    /// py battle._last_choice_execution：最近一次「选择」技能执行记录（供 ReplayChoice 重放分支）
    #[serde(skip)]
    pub last_choice_execution: Option<LastChoiceExecution>,
}

pub const TEAM_A: &str = "A";
pub const TEAM_B: &str = "B";

impl BattleState {
    pub fn opponent_of(team: &str) -> &str {
        if team == TEAM_A { TEAM_B } else { TEAM_A }
    }

    /// py restore_mutable_state 尾部对全部精灵 `_invalidate_stat_cache()`
    /// （battle.py:493-497）：MCTS 回滚用整状态克隆还原，克隆会把旧缓存
    /// 一起带回来——必须在还原后显式清空，否则 transform（萌化换形态）
    /// 之后的四维一直是退化前旧值（spec_0141：晕晕鸡 192 vs py 176）。
    pub fn invalidate_all_stat_caches(&mut self) {
        for pi in 0..2 {
            for sprite in self.players[pi].team.iter_mut() {
                sprite.invalidate_stat_cache();
            }
        }
    }

    pub fn player(&self, team: &str) -> &PlayerState {
        if team == TEAM_A { &self.players[0] } else { &self.players[1] }
    }

    pub fn player_mut(&mut self, team: &str) -> &mut PlayerState {
        if team == TEAM_A { &mut self.players[0] } else { &mut self.players[1] }
    }

    pub fn self_opp_mut(&mut self, team: &str) -> (&mut Sprite, &mut Sprite) {
        let (p0, p1) = self.players.split_at_mut(1);
        let (self_p, opp_p) = if team == TEAM_A {
            (&mut p0[0], &mut p1[0])
        } else {
            (&mut p1[0], &mut p0[0])
        };
        let si = self_p.active_index;
        let oi = opp_p.active_index;
        (&mut self_p.team[si], &mut opp_p.team[oi])
    }

    /// 从规格构建（Python 侧已计算好 initial_stats/HP）。
    pub fn from_spec(spec: &BattleSpec) -> BattleState {
        let mut players = Vec::new();
        for ps in &spec.players {
            let team = Vec::new();
            let mut player = PlayerState {
                name: ps.name.clone(),
                team,
                lives: ps.lives,
                active_index: 0,
                item: ps.item.clone(),
                devotion: ps.devotion.clone(),
                consec_voluntary_switches: 0,
                last_switched_out_index: -1,
            };
            for ss in &ps.sprites {
                let species = Species {
                    name: ss.name.clone(),
                    number: ss.number.clone(),
                    form: ss.form.clone(),
                    appearance: ss.appearance.clone(),
                    attributes: ss.attributes.clone(),
                    bloodline: ss.bloodline.clone(),
                    ability: ss.ability.clone(),
                    ability_id: ss.ability_id,
                    pre_species: ss.pre_species.clone(),
                    bloodline_skills: ss.bloodline_skills.clone(),
                    base: ss.base.clone(),
                };
                let hp = ss.initial_stats.get("hp").copied().unwrap_or(0);
                let skills: Vec<BattleSkill> = ss
                    .skills
                    .iter()
                    .cloned()
                    .map(|mut sk| {
                        // 对齐 Python battle_from_spec + SkillCompiler：
                        // Skill.load(d) 保留 spec 内的元数据，仅从 data/skills/<name>.json 刷新 effects/choices/use_devotion
                        if let Some(live) = crate::data::skills::skill_by_name(&sk.name) {
                            sk.effects = live.effects;
                            sk.choices = live.choices;
                            sk.use_devotion = live.use_devotion;
                        }
                        BattleSkill::from_base(sk)
                    })
                    .collect();
                let bloodline = ss.bloodline.clone();
                let sprite = Sprite {
                    species,
                    bloodline,
                    bloodline_skills: ss.bloodline_skills.clone(),
                    skills,
                    initial_stats: ss.initial_stats.clone(),
                    nature: ss.nature.clone(),
                    iv: ss.iv.clone(),
                    current_hp: hp,
                    max_hp: hp,
                    energy: ss.energy,
                    level: 60,
                    base_level_stats: BTreeMap::new(),
                    active_effects: vec![],
                    entry_turn: 0,
                    counters: BTreeMap::new(),
                    aura_applied: BTreeMap::new(),
                    first_action: true,
                    first_action_battle: true,
                    pending_return: false,
                    interrupted: false,
                    locked_turns: 0,
                    extra_skill_use: false,
                    charging: false,
                    charged_skill_index: -1,
                    charged_skill_ref: None,
                    modifiers: BTreeMap::new(),
                    mod_scopes: BTreeMap::new(),
                    last_abnormal_dmg: BTreeMap::new(),
                    pending_effects: vec![],
                    pending_modifiers: vec![],
                    pending_energy_gain_delta: vec![],
                    energy_gain_delta_turn: 0,
                    trait_suppressed: false,
                    stat_cache: std::cell::RefCell::new(None),
                    moe_chain: vec![],
                    moe_position: 0,
                    moe_origin: None,
                    moe_origin_skills: vec![],
                    leader_forms: if !ss.leader_forms.is_empty() {
                        ss.leader_forms.clone()
                    } else {
                        ss.leader_form.clone().into_iter().collect()
                    },
                    leader_form: ss.leader_form.clone(),
                    bloodline_skill: ss.bloodline_skill.clone(),
                    trait_direct_effects: vec![],
                    direct_mod_tracked: BTreeMap::new(),
                    direct_mod_set_prev: BTreeMap::new(),
                };
                player.team.push(sprite);
            }
            players.push(player);
        }
        let norm_weather = crate::cond::normalize_weather(&spec.weather).to_string();
        let init_weather_turns = if norm_weather.is_empty() { 0 } else { 8 };
        BattleState {
            players: [players.remove(0), players.remove(0)],
            globals: GlobalState {
                weather: norm_weather,
                weather_turns: init_weather_turns,
                is_night: false,
                mark_effects: BTreeMap::new(),
            },
            turn: 0,
            winner: None,
            team_counters: BTreeMap::from([
                (TEAM_A.to_string(), IMap::new()),
                (TEAM_B.to_string(), IMap::new()),
            ]),
            last_skill_used: [String::new(), String::new()],
            pending_effects: BTreeMap::new(),
            scheduled_effects: vec![],
            pending_escape: None,
            borrowed_restore: BTreeMap::new(),
            wish_restore: BTreeMap::new(),
            replaced_restore: BTreeSet::new(),
            last_choice_execution: None,
            burst_effects: BTreeMap::new(),
            burst_names: BTreeMap::new(),
            counter_values: IMap::new(),
            direct_mod_sprite_ids: BTreeSet::new(),
            skill_history: BTreeMap::new(),
            skill_tags: BTreeMap::new(),
            devotion_effect_cache: BTreeMap::new(),
            last_turn_elements: [IMap::new(), IMap::new()],
            last_turn_energy: [0, 0],
            turn_elements: [IMap::new(), IMap::new()],
            turn_energy: [0, 0],
            turn_skills: [None, None],
            mcts_sim: false,
        }
    }
}

// Val 未直接使用但保留导入以备扩展
#[allow(unused)]
fn _assert_val_use(_: std::marker::PhantomData<Val>) {}
