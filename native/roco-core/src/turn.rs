//! turn — 回合管线（移植自 sim/battle.py 四阶段 + battle_mechanics.py
//! 换宠/传动 + pipeline.py 回合开始 + resolver.py 回合末）。
//!
//! headless 语义：不产事件串（事件串在阶段5 完整路径补齐）。

use crate::battle_state::{BattleSpec, BattleState, BattleSkill, Effect, EffectKind};
use crate::engine::{ExecParams, VmEngine};
use crate::journal::Mutation;
use crate::observers::Observer;
use crate::resolve::Val;
use crate::rng::PyRandom;
use crate::rule_agent::{Action, ReplacementPolicy, RuleAgent, RuleReplPair};
use crate::statics;
use crate::vm_exec;
use serde_json::Value as J;
use std::collections::BTreeMap;

#[path = "turn/switch.rs"]
mod switch;
#[path = "turn/transmission.rs"]
mod transmission;
#[path = "turn/end.rs"]
mod end;
#[path = "turn/item.rs"]
mod item;

use self::switch::*;
use self::transmission::{apply_transmission, cond_contains, reapply_position_modifiers};
pub(crate) use self::transmission::fire_skill_position_changed;
use self::end::*;
pub use self::item::{item_usable, item_variants, resolve_item_variant};
pub(crate) use self::item::resolve_item;
use self::item::{load_traits, remove_direct_mods};


/// effect_factory.from_dict：JSON 效果 → EffectObject 副本（None = 跳过）。
pub(super) fn effect_object_from_factory(d: &J, source: &str) -> Option<Effect> {
    let obj = d.as_object()?;
    let op = obj.get("op").and_then(|x| x.as_str())?;
    let scope = obj
        .get("scope")
        .and_then(|x| x.as_str())
        .unwrap_or("battlefield")
        .to_string();
    let ttl = obj.get("ttl").and_then(|x| x.as_i64()).unwrap_or(0);
    let name = obj.get("name").and_then(|x| x.as_str()).unwrap_or("").to_string();

    match op {
        "observer" => Some(Effect {
            name: if name.is_empty() { source.to_string() } else { name },
            source: source.to_string(),
            scope: obj
                .get("scope")
                .and_then(|x| x.as_str())
                .unwrap_or("persistent")
                .to_string(),
            ttl,
            cooldown: 0,
            kind: EffectKind::Observer {
                cond: obj.get("cond").cloned().unwrap_or(J::Null),
                then: obj.get("then").and_then(|x| x.as_array()).cloned().unwrap_or_default(),
                listen: match obj.get("listen") {
                    Some(J::String(s)) => vec![s.clone()],
                    Some(J::Array(a)) => a.iter().filter_map(|x| x.as_str().map(String::from)).collect(),
                    _ => vec![],
                },
                threshold: obj.get("threshold").and_then(|x| x.as_i64()).unwrap_or(1),
                reset_on_fire: obj.get("reset_on_fire").and_then(|x| x.as_bool()).unwrap_or(true),
            },
        }),
        "power_mod" | "mult_mod" | "stat_stage" => {
            let attr = obj
                .get("attr")
                .and_then(|x| x.as_str())
                .or_else(|| obj.get("stat").and_then(|x| x.as_str()))
                .unwrap_or("")
                .to_string();
            let value = obj
                .get("value")
                .and_then(|x| x.as_f64())
                .or_else(|| obj.get("delta").and_then(|x| x.as_f64()))
                .or_else(|| obj.get("steps").and_then(|x| x.as_f64()))
                .unwrap_or(0.0);
            let effective_name = if attr.starts_with("immune_") {
                name
            } else if !name.is_empty() {
                name
            } else {
                format!("{source}-{attr}")
            };
            Some(Effect {
                name: effective_name,
                source: source.to_string(),
                scope,
                ttl,
                cooldown: 0,
                kind: EffectKind::Modifier {
                    target: obj
                        .get("target")
                        .and_then(|x| x.as_str())
                        .unwrap_or("sprite_self")
                        .to_string(),
                    attr,
                    value,
                    mode: obj
                        .get("mode")
                        .and_then(|x| x.as_str())
                        .unwrap_or("add")
                        .to_string(),
                    skill_where: obj.get("skill_where").cloned(),
                },
            })
        }
        "abnormal" => {
            let tname = obj.get("name").and_then(|x| x.as_str()).unwrap_or("");
            let tpl = statics::abnormal_template(tname);
            Some(match tpl {
                Some(mut e) => {
                    e.name = if name.is_empty() { e.name.clone() } else { name };
                    e.source = source.to_string();
                    if let Some(s) = obj.get("scope").and_then(|x| x.as_str()) {
                        e.scope = s.to_string();
                    }
                    e.ttl = obj.get("ttl").and_then(|x| x.as_i64()).unwrap_or(e.ttl);
                    if let EffectKind::Abnormal { stacks, tick_damage_pct, tick_element, decay_on_tick, max_stacks, tick_per_stack, .. } = &mut e.kind {
                        *stacks = obj.get("stacks").and_then(|x| x.as_i64()).unwrap_or(0);
                        if let Some(v) = obj.get("tick_damage_pct").and_then(|x| x.as_f64()) {
                            *tick_damage_pct = v;
                        }
                        if let Some(v) = obj.get("tick_element").and_then(|x| x.as_str()) {
                            *tick_element = v.to_string();
                        }
                        if let Some(v) = obj.get("decay_on_tick").and_then(|x| x.as_bool()) {
                            *decay_on_tick = v;
                        }
                        if let Some(v) = obj.get("max_stacks").and_then(|x| x.as_i64()) {
                            *max_stacks = v;
                        }
                        if let Some(v) = obj.get("tick_per_stack").and_then(|x| x.as_bool()) {
                            *tick_per_stack = v;
                        }
                    }
                    e
                }
                None => Effect {
                    name: if name.is_empty() { source.to_string() } else { name },
                    source: source.to_string(),
                    scope,
                    ttl,
                    cooldown: 0,
                    kind: EffectKind::Abnormal {
                        stacks: obj.get("stacks").and_then(|x| x.as_i64()).unwrap_or(0),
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
            })
        }
        "mark" => {
            let tname = obj.get("name").and_then(|x| x.as_str()).unwrap_or("");
            let tpl = statics::mark_template(tname);
            Some(match tpl {
                Some(mut t) => {
                    t.name = if name.is_empty() { t.name.clone() } else { name };
                    t.source = source.to_string();
                    if let Some(s) = obj.get("scope").and_then(|x| x.as_str()) {
                        t.scope = s.to_string();
                    }
                    t.ttl = obj.get("ttl").and_then(|x| x.as_i64()).unwrap_or(t.ttl);
                    t.stacks = obj.get("stacks").and_then(|x| x.as_i64()).unwrap_or(0);
                    if let Some(v) = obj.get("category").and_then(|x| x.as_str()) {
                        t.category = v.to_string();
                    }
                    Effect {
                        name: t.name.clone(),
                        source: t.source.clone(),
                        scope: t.scope.clone(),
                        ttl: t.ttl,
                        cooldown: 0,
                        kind: EffectKind::Mark,
                    }
                }
                None => Effect {
                    name: if name.is_empty() { source.to_string() } else { name },
                    source: source.to_string(),
                    scope,
                    ttl,
                    cooldown: 0,
                    kind: EffectKind::Mark,
                },
            })
        }
        _ => None,
    }
}

pub const MAX_TURNS: i64 = 150;

pub(super) const ELEMENTAL_BLOODLINES_RUST: &[&str] = &[
    "普通", "火", "水", "草", "电", "冰", "地", "石", "武", "虫", "翼", "萌",
    "毒", "幽", "恶", "幻", "光", "龙", "机械",
];

/// 对局驱动入口：双方 RuleAgent 自博弈。
pub fn run_battle(state: &mut BattleState, engine: &mut VmEngine, rng: &mut PyRandom) -> Option<String> {
    // 构造期入场（Python Battle.__init__：仅对 index-0 首发 dispatch，
    // 换首发不补载 —— 已确认的 Python 怪癖，必须镜像）
    dispatch_entry(state, engine, rng, "A");
    dispatch_entry(state, engine, rng, "B");
    fire_post_entry(state, engine, rng, "A", state.players[0].active_index);
    fire_post_entry(state, engine, rng, "B", state.players[1].active_index);

    let agent_a = RuleAgent::new("A");
    let agent_b = RuleAgent::new("B");
    let lead_a = agent_a.choose_lead(state);
    state.players[0].active_index = lead_a;
    let lead_b = agent_b.choose_lead(state);
    state.players[1].active_index = lead_b;

    while state.winner.is_none() && state.turn < MAX_TURNS {
        execute_turn(state, engine, rng, &agent_a, &agent_b);
    }
    state.winner.clone()
}

/// 规范化逐回合状态摘要（与 Python 门驱动器同构）。
pub fn state_digest(state: &BattleState) -> J {
    use serde_json::json;
    let sprites_of = |pi: usize| -> Vec<J> {
        state.players[pi]
            .team
            .iter()
            .map(|s| {
                json!({
                    "name": s.name(),
                    "hp": s.current_hp,
                    "max_hp": s.max_hp,
                    "energy": s.energy,
                    "entry_turn": s.entry_turn,
                    "charging": s.charging,
                    "first_action": s.first_action,
                    "effects": s.active_effects.iter().map(|e| {
                        let n = match &e.kind {
                            EffectKind::StatBuff { steps, .. } => J::from(*steps),
                            EffectKind::Abnormal { stacks, .. } => J::from(*stacks),
                            _ => J::from(0),
                        };
                        vec![J::String(e.name.clone()), J::String(e.scope.clone()), n]
                    }).collect::<Vec<_>>(),
                    "modifiers": s.modifiers,
                    "skills": s.skills.iter().map(|b| serde_json::json!({
                        "name": b.name(),
                        "cooldown": b.cooldown,
                        "sealed": b.sealed,
                        "modifiers": b.modifiers,
                    })).collect::<Vec<_>>(),
                })
            })
            .collect()
    };
    json!({
        "turn": state.turn,
        "winner": state.winner,
        "weather": state.globals.weather,
        "weather_turns": state.globals.weather_turns,
        "players": [
            {
                "lives": state.players[0].lives,
                "active_index": state.players[0].active_index,
                "devotion": state.players[0].devotion,
                "sprites": sprites_of(0),
            },
            {
                "lives": state.players[1].lives,
                "active_index": state.players[1].active_index,
                "devotion": state.players[1].devotion,
                "sprites": sprites_of(1),
            },
        ],
        "marks": {
            "A": state.globals.mark_effects.get("A").map(|ms| {
                ms.iter().map(|m| vec![J::String(m.name.clone()), J::from(m.stacks)]).collect::<Vec<_>>()
            }).unwrap_or_default(),
            "B": state.globals.mark_effects.get("B").map(|ms| {
                ms.iter().map(|m| vec![J::String(m.name.clone()), J::from(m.stacks)]).collect::<Vec<_>>()
            }).unwrap_or_default(),
        },
        "team_counters": state.team_counters,
        "counter_values": state.counter_values,
    })
}

/// 精确 RNG 种子构造入口（PPO `_build_battle_with_lives` 用 `random.seed(battle_seed)`）。
pub fn state_from_spec_exact_seed(spec: &BattleSpec, rng_seed: i64) -> (BattleState, VmEngine, PyRandom) {
    let mut state = BattleState::from_spec(spec);
    let mut engine = VmEngine::new(std::path::PathBuf::from("data"));
    let mut rng = PyRandom::seed_i64(rng_seed);
    dispatch_entry(&mut state, &mut engine, &mut rng, "A");
    dispatch_entry(&mut state, &mut engine, &mut rng, "B");
    let a0 = state.players[0].active_index;
    fire_post_entry(&mut state, &mut engine, &mut rng, "A", a0);
    let b0 = state.players[1].active_index;
    fire_post_entry(&mut state, &mut engine, &mut rng, "B", b0);
    for pi in 0..2 {
        for sp in state.players[pi].team.iter_mut() {
            crate::mechanisms::register_skill_morphs(sp);
        }
    }
    crate::mechanisms::refresh(&mut state, &mut engine, &mut rng);
    (state, engine, rng)
}

/// 自对弈 worker 入口：构造期入场，不做 RuleAgent 选首发
/// （py _play_one_rl_battle 不选首发，active=队伍首位）。
pub fn state_from_spec_selfplay(spec: &BattleSpec) -> (BattleState, VmEngine, PyRandom) {
    state_from_spec_exact_seed(spec, spec.seed + 1)
}

/// spec → 初始对局状态（构造期入场 + 双方 RuleAgent 定首发）。
/// 种子协议：spec.seed 生成阵容；对局内 RNG = seed+1。
/// 与 py（Battle 初始化 + choose_lead）同序，供整局对拍与 MCTS 对拍复用。
pub fn state_from_spec(spec: &BattleSpec) -> (BattleState, VmEngine, PyRandom) {
    let mut state = BattleState::from_spec(spec);
    let mut engine = VmEngine::new(std::path::PathBuf::from("data"));
    let mut rng = PyRandom::seed_i64(spec.seed + 1);
    // 构造期入场（turn=0，index 0 首发）
    dispatch_entry(&mut state, &mut engine, &mut rng, "A");
    dispatch_entry(&mut state, &mut engine, &mut rng, "B");
    let a0 = state.players[0].active_index;
    fire_post_entry(&mut state, &mut engine, &mut rng, "A", a0);
    let b0 = state.players[1].active_index;
    fire_post_entry(&mut state, &mut engine, &mut rng, "B", b0);
    for pi in 0..2 {
        for sp in state.players[pi].team.iter_mut() {
            crate::mechanisms::register_skill_morphs(sp);
        }
    }
    crate::mechanisms::refresh(&mut state, &mut engine, &mut rng);

    let agent_a = RuleAgent::new("A");
    let agent_b = RuleAgent::new("B");
    // py 顺序：A 先定首发，B 针对 A 的首发选人
    let lead_a = agent_a.choose_lead(&state);
    state.players[0].active_index = lead_a;
    let lead_b = agent_b.choose_lead(&state);
    state.players[1].active_index = lead_b;
    (state, engine, rng)
}

/// pyo3 对拍入口：从 spec 构建 + 双方 RuleAgent 完整对局 → 逐回合摘要。
pub fn run_battle_from_spec(spec: &BattleSpec) -> (Vec<J>, Option<String>) {
    let (mut state, mut engine, mut rng) = state_from_spec(spec);
    let mut digests = Vec::new();
    let agent_a = RuleAgent::new("A");
    let agent_b = RuleAgent::new("B");
    digests.push(state_digest(&state));

    while state.winner.is_none() && state.turn < MAX_TURNS {
        execute_turn(&mut state, &mut engine, &mut rng, &agent_a, &agent_b);
        digests.push(state_digest(&state));
    }
    (digests, state.winner.clone())
}

/// run_battle_from_spec 的掩码采集版：与 py 探针同点（每次 execute_turn
/// 之前 = digest[i] 状态）采集双方 17 维合法动作掩码，供阶段4 对拍。
/// run_battle_from_spec 的编码采集版：与 py 探针同点（digest[i] 状态）对
/// 指定视角做 encode_battle_state，供阶段4-5 编码器对拍。
pub fn run_battle_from_spec_encoded(
    spec: &BattleSpec,
    perspective: usize,
    mask_opp_bench: bool,
) -> (Vec<J>, Vec<crate::encoder::EncodedState>, Option<String>) {
    let (mut state, mut engine, mut rng) = state_from_spec(spec);
    let mut digests = Vec::new();
    let mut encodings = Vec::new();
    let agent_a = RuleAgent::new("A");
    let agent_b = RuleAgent::new("B");
    digests.push(state_digest(&state));
    encodings.push(crate::encoder::encode_battle_state(&state, perspective, mask_opp_bench));
    while state.winner.is_none() && state.turn < MAX_TURNS {
        execute_turn(&mut state, &mut engine, &mut rng, &agent_a, &agent_b);
        digests.push(state_digest(&state));
        encodings.push(crate::encoder::encode_battle_state(&state, perspective, mask_opp_bench));
    }
    (digests, encodings, state.winner.clone())
}

pub fn run_battle_from_spec_masks(
    spec: &BattleSpec,
) -> (Vec<J>, Vec<[[f32; 17]; 2]>, Option<String>) {
    let (mut state, mut engine, mut rng) = state_from_spec(spec);
    let mut digests = Vec::new();
    let agent_a = RuleAgent::new("A");
    let agent_b = RuleAgent::new("B");
    digests.push(state_digest(&state));

    let mut masks: Vec<[[f32; 17]; 2]> = Vec::new();
    // masks[i] 与 digests[i] 同状态（该回合决策点、执行前的掩码）
    while state.winner.is_none() && state.turn < MAX_TURNS {
        masks.push([
            crate::mcts_actions::valid_actions_mask(&state, "A"),
            crate::mcts_actions::valid_actions_mask(&state, "B"),
        ]);
        execute_turn(&mut state, &mut engine, &mut rng, &agent_a, &agent_b);
        digests.push(state_digest(&state));
    }
    (digests, masks, state.winner.clone())
}

pub fn execute_turn(
    state: &mut BattleState,
    engine: &mut VmEngine,
    rng: &mut PyRandom,
    agent_a: &RuleAgent,
    agent_b: &RuleAgent,
) {
    state.turn += 1;
    per_turn_cleanup(state);
    phase_turn_start(state, engine, rng);
    // 注意：py _execute_turn_core 在阶段之间没有 winner 短路——
    // winner 只停外层 while 循环；turn_end 阶段无条件执行。

    // 行动选择（含道具循环 ≤8）
    let mut action_a = select_action(state, engine, rng, agent_a, "A");
    let mut action_b = select_action(state, engine, rng, agent_b, "B");
    if std::env::var("ROCO_DEBUG_DMG").is_ok() {
        let b0 = &state.players[1].team[0];
        eprintln!(
            "[rust actions] turn={} A={:?}{}{:?} B={:?}{}{:?} | B0 hp={}/{} ratio={:.3} bloodline_len={}",
            state.turn,
            action_a.kind,
            action_a.skill_index.map(|i| format!(":{i}")).unwrap_or_default(),
            action_a.switch_index.map(|i| format!(":{i}")).unwrap_or_default(),
            action_b.kind,
            action_b.skill_index.map(|i| format!(":{i}")).unwrap_or_default(),
            action_b.switch_index.map(|i| format!(":{i}")).unwrap_or_default(),
            b0.current_hp,
            b0.max_hp,
            if b0.max_hp > 0 { b0.current_hp as f64 / b0.max_hp as f64 } else { 0.0 },
            b0.bloodline.chars().count(),
        );
    }

    let mut repl = RuleReplPair { a: agent_a, b: agent_b };
    resolve_turn(state, engine, rng, &mut repl, action_a, action_b);
}

/// 更新连续主动换宠计数与上次换下索引（对齐 battle.py:1152-1168）。
pub(super) fn update_voluntary_switch_streak(
    state: &mut BattleState,
    prev_active: [usize; 2],
    resolved_active: [usize; 2],
    prev_lives: [i64; 2],
    action_a: &Action,
    action_b: &Action,
) {
    let acts = [action_a, action_b];
    for pi in 0..2 {
        let pl = &mut state.players[pi];
        let act = acts[pi];
        let is_vol_sw = act.kind == "switch"
            && act.switch_index.is_some()
            && act.switch_index.unwrap() != prev_active[pi]
            && resolved_active[pi] != prev_active[pi]
            && pl.lives == prev_lives[pi];
        if is_vol_sw {
            pl.consec_voluntary_switches += 1;
            pl.last_switched_out_index = if pl.active_index != prev_active[pi] {
                prev_active[pi] as i64
            } else {
                -1
            };
        } else {
            pl.consec_voluntary_switches = 0;
            pl.last_switched_out_index = -1;
        }
    }
}

/// MCTS 仿真步进（py execute_turn_headless + fixed_action_a/b）：
/// 双方动作给定，力竭换人走 `repl`（网络策略头 / 首只存活兜底）。
pub fn execute_turn_fixed(
    state: &mut BattleState,
    engine: &mut VmEngine,
    rng: &mut PyRandom,
    action_a: Action,
    action_b: Action,
    repl: &mut dyn ReplacementPolicy,
) {
    state.turn += 1;
    per_turn_cleanup(state);
    phase_turn_start(state, engine, rng);
    resolve_turn(state, engine, rng, repl, action_a, action_b);
}

/// 阶段5a（自对弈循环）：回合开始段——py execute_turn 里 agent 的搜索/
/// 编码发生在本段之后（turn 已自增、清理与回合开始效果已结算）。
pub fn begin_turn(state: &mut BattleState, engine: &mut VmEngine, rng: &mut PyRandom) {
    state.turn += 1;
    per_turn_cleanup(state);
    phase_turn_start(state, engine, rng);
}

/// 阶段5a：回合结算段（begin_turn 之后、双侧决策完成后调用）。
pub fn resolve_turn(
    state: &mut BattleState,
    engine: &mut VmEngine,
    rng: &mut PyRandom,
    repl: &mut dyn ReplacementPolicy,
    action_a: Action,
    action_b: Action,
) {
    let prev_active = [state.players[0].active_index, state.players[1].active_index];
    let prev_lives = [state.players[0].lives, state.players[1].lives];
    let act_a_clone = action_a.clone();
    let act_b_clone = action_b.clone();
    phase_resolve(state, engine, rng, repl, action_a, action_b);
    let resolved_active = [state.players[0].active_index, state.players[1].active_index];
    phase_turn_end(state, engine, rng, repl);
    update_voluntary_switch_streak(state, prev_active, resolved_active, prev_lives, &act_a_clone, &act_b_clone);
}

/// py execute_turn_headless(fixed_action_a=...) + agent_b=RuleAgent：
/// A 侧动作给定，B 侧由 agent 现选（含道具循环）——非网络对手的搜索路径。
pub fn execute_turn_a_fixed_b_agent(
    state: &mut BattleState,
    engine: &mut VmEngine,
    rng: &mut PyRandom,
    action_a: Action,
    agent_b: &RuleAgent,
    repl: &mut dyn ReplacementPolicy,
) {
    state.turn += 1;
    per_turn_cleanup(state);
    phase_turn_start(state, engine, rng);
    let action_b = select_action(state, engine, rng, agent_b, "B");
    resolve_turn(state, engine, rng, repl, action_a, action_b);
}

/// 每回合开始清理（battle.py 817-847）：interrupted、每回合键弹出、
/// 直改重放、永久技能修正恢复。
pub(super) fn per_turn_cleanup(state: &mut BattleState) {
    const PER_TURN_KEYS: &[&str] = &[
        "power", "power_mult", "damage_mult", "damage_reduction",
        "energy_cost", "energy_cost_mult", "priority", "combo_set",
    ];
    const SKILL_PER_TURN_KEYS: &[&str] = &[
        "power", "power_mult", "damage_mult", "damage_reduction",
        "energy_cost", "energy_cost_mult", "priority", "combo_set",
        "combo", "combo_mult",
    ];
    for pi in 0..2 {
        let ai = state.players[pi].active_index;
        for slot in 0..state.players[pi].team.len() {
            let sprite = &mut state.players[pi].team[slot];
            sprite.interrupted = false;
            for key in PER_TURN_KEYS {
                sprite.modifiers.remove(*key);
            }
            for skill in sprite.skills.iter_mut() {
                for key in SKILL_PER_TURN_KEYS {
                    skill.modifiers.remove(*key);
                }
            }
        }
    }
    // 直改重放（trait_loader.reapply_all_direct_mods）
    let mark_mod_a = mark_energy_mod(state, "A");
    let mark_mod_b = mark_energy_mod(state, "B");
    reapply_all_direct_mods(state, mark_mod_a, mark_mod_b);
    // 永久技能修正恢复（battle.py 845-847：双方全部精灵逐一恢复）
    for pi in 0..2 {
        load_permanent_skill_mods(state, pi);
    }
}

pub(super) fn mark_energy_mod(state: &BattleState, team: &str) -> i64 {
    state
        .globals
        .mark_effects
        .get(team)
        .map(|marks| {
            marks
                .iter()
                .filter(|m| m.energy_mod != 0)
                .map(|m| m.energy_mod * m.stacks)
                .sum()
        })
        .unwrap_or(0)
}

/// trait_loader.reapply_all_direct_mods。
pub(super) fn reapply_all_direct_mods(state: &mut BattleState, mark_mod_a: i64, mark_mod_b: i64) {
    if state.direct_mod_sprite_ids.is_empty() {
        return;
    }
    let ids: Vec<(String, usize)> = state.direct_mod_sprite_ids.iter().cloned().collect();
    for (team, idx) in ids {
        if !state.direct_mod_sprite_ids.contains(&(team.clone(), idx)) {
            continue;
        }
        let pi = if team == "A" { 0 } else { 1 };
        let mark_mod = if team == "A" { mark_mod_a } else { mark_mod_b };
        // ttl 递减 + 过期移除（过期时同步移除对应显示效果：
        // py trait_loader.reapply_all_direct_mods → _remove_display_effect）
        let mut expired_keys: Vec<usize> = Vec::new();
        let mut expired_effects: Vec<J> = Vec::new();
        for (i, e) in state.players[pi].team[idx].trait_direct_effects.iter_mut().enumerate() {
            if let Some(obj) = e.as_object_mut() {
                let ttl = obj.get("ttl").and_then(|x| x.as_i64()).unwrap_or(0);
                if ttl > 0 {
                    obj.insert("ttl".into(), J::from(ttl - 1));
                    if ttl - 1 <= 0 {
                        expired_keys.push(i);
                        expired_effects.push(e.clone());
                    }
                }
            }
        }
        for i in expired_keys.into_iter().rev() {
            state.players[pi].team[idx].trait_direct_effects.remove(i);
        }
        for eff in &expired_effects {
            let attr = eff.get("attr").and_then(|x| x.as_str()).unwrap_or("").to_string();
            let source = eff.get("source").and_then(|x| x.as_str()).unwrap_or("").to_string();
            if attr.is_empty() || source.is_empty() {
                continue;
            }
            let sprite = &mut state.players[pi].team[idx];
            sprite.active_effects.retain(|e| {
                !(e.is_stat_buff()
                    && matches!(&e.kind, EffectKind::StatBuff { stat_key: k, steps: 0, .. } if k == &attr)
                    && e.source == source)
            });
        }
        let effects = state.players[pi].team[idx].trait_direct_effects.clone();
        if effects.is_empty() {
            state.direct_mod_sprite_ids.remove(&(team.clone(), idx));
            continue;
        }
        apply_direct_mods(state, &team, idx, &effects, mark_mod);
    }
}

/// trait_loader._apply_direct_mods：power_mod 直改 → 匹配技能 modifiers。
pub(super) fn apply_direct_mods(
    state: &mut BattleState,
    team: &str,
    idx: usize,
    effects: &[J],
    mark_energy_mod: i64,
) {
    let pi = if team == "A" { 0 } else { 1 };
    const SPRITE_LEVEL: &[&str] =
        &["max_energy", "starfall_consume_ratio", "immune_abnormal", "immune_stat_down", "energy_gain_delta"];
    const RATIO_BASE: &[&str] = &[
        "power_mult", "damage_mult", "energy_cost_mult",
        "heal_reverse", "ignore_resistance", "ignore_mods", "survive",
    ];
    // energy_cost 排最前
    let mut sorted_effects: Vec<&J> = effects.iter().collect();
    sorted_effects.sort_by_key(|e| {
        if e.get("attr").and_then(|x| x.as_str()) == Some("energy_cost") { 0 } else { 1 }
    });

    let mut tracked: BTreeMap<String, BTreeMap<String, f64>> = BTreeMap::new();
    let mut set_prev: BTreeMap<String, BTreeMap<String, Option<f64>>> = BTreeMap::new();
    for effect in sorted_effects {
        let op = effect.get("op").and_then(|x| x.as_str()).unwrap_or("");
        if op == "burst_grant" {
            apply_burst_grant_direct(state, pi, idx, effect);
            continue;
        }
        if op != "power_mod" && op != "mult_mod" {
            continue;
        }
        let attr = effect.get("attr").and_then(|x| x.as_str()).unwrap_or("");
        if SPRITE_LEVEL.contains(&attr) {
            continue;
        }
        // delta / value 为 dict（查询）时跳过（Python continue）
        let delta_raw = effect.get("value").filter(|v| !v.is_null()).or_else(|| effect.get("delta"));
        if delta_raw.map(|d| d.is_object()).unwrap_or(false) {
            continue;
        }
        let mut delta = delta_raw.and_then(|x| x.as_f64()).unwrap_or(0.0);
        let energy_mult = state.players[pi].team[idx]
            .modifiers
            .get("energy_cost_delta_mult")
            .copied()
            .unwrap_or(1.0);
        if attr == "energy_cost" {
            delta *= energy_mult;
        }
        let skill_where = effect.get("skill_where").cloned();
        let skill_filter = effect.get("skill_filter").and_then(|x| x.as_str()).map(String::from);
        let elem_filter = effect
            .get("element")
            .and_then(|x| x.as_str())
            .filter(|s| !s.is_empty())
            .map(String::from);
        let n = state.players[pi].team[idx].skills.len();
        for si in 0..n {
            let (bs_name, bs_energy_cost, bs_element, bs_skill_type, cur) = {
                let sprite = &state.players[pi].team[idx];
                let bs = &sprite.skills[si];
                (
                    bs.name(),
                    bs.energy_cost(),
                    bs.element(),
                    bs.skill_type(),
                    bs.modifiers.get(attr).copied(),
                )
            };
            if skill_where.is_some() || skill_filter.is_some() || elem_filter.is_some() {
                let mut info = BTreeMap::new();
                info.insert("name".into(), Val::S(bs_name.clone()));
                info.insert(
                    "energy_cost".into(),
                    Val::I(((bs_energy_cost as f64) - mark_energy_mod as f64).max(0.0) as i64),
                );
                info.insert("element".into(), Val::S(bs_element.clone()));
                info.insert("skill_type".into(), Val::S(bs_skill_type.clone()));
                if !crate::replayer::eval_skill_where(skill_where.as_ref(), &info) {
                    continue;
                }
                if let Some(f) = &skill_filter {
                    let bs_ref = &state.players[pi].team[idx].skills[si];
                    if f != "all" && !crate::replayer::matches_skill_filter(f, bs_ref, Some(&state.players[pi].team[idx]), None) {
                        continue;
                    }
                }
                if let Some(el) = elem_filter.as_deref() {
                    if let Some(expected) = el.strip_prefix('!') {
                        if bs_element == expected {
                            continue;
                        }
                    } else if bs_element != el {
                        continue;
                    }
                }
            }
            let default = if RATIO_BASE.contains(&attr) { 1.0 } else { 0.0 };
            let cur_v = cur.unwrap_or(default);
            let is_set = match effect.get("mode").and_then(|x| x.as_str()) {
                Some(m) => m == "set",
                None => op == "mult_mod",
            };
            let nv = if is_set { delta } else { cur_v + delta };
            let sprite = &mut state.players[pi].team[idx];
            let bs = &mut sprite.skills[si];
            if is_set {
                set_prev
                    .entry(bs_name)
                    .or_default()
                    .entry(attr.to_string())
                    .or_insert(cur);
            } else {
                *tracked
                    .entry(bs_name)
                    .or_default()
                    .entry(attr.to_string())
                    .or_insert(0.0) += delta;
            }
            bs.modifiers.insert(attr.to_string(), nv);
        }
    }
    let sprite = &mut state.players[pi].team[idx];
    if !tracked.is_empty() {
        sprite.direct_mod_tracked = tracked;
    }
    if !set_prev.is_empty() {
        sprite.direct_mod_set_prev = set_prev;
    }
}

pub(super) fn apply_burst_grant_direct(state: &mut BattleState, pi: usize, idx: usize, effect: &J) {
    let skill_where = effect.get("skill_where");
    let skill_filter = effect.get("skill_filter").and_then(|x| x.as_str()).map(String::from);
    let then_effects = effect.get("then").and_then(|x| x.as_array()).cloned().unwrap_or_default();
    if then_effects.is_empty() {
        return;
    }
    let source = effect.get("source").and_then(|x| x.as_str()).unwrap_or("").to_string();
    let sprite = &mut state.players[pi].team[idx];
    for bs in sprite.skills.iter_mut() {
        if let Some(sw) = skill_where {
            let mut info = BTreeMap::new();
            info.insert("name".into(), Val::S(bs.name()));
            info.insert("energy_cost".into(), Val::I(bs.energy_cost()));
            info.insert("element".into(), Val::S(bs.base.element.clone()));
            info.insert("skill_type".into(), Val::S(bs.base.skill_type.clone()));
            if !crate::replayer::eval_skill_where(Some(sw), &info) {
                continue;
            }
        }
        if let Some(f) = &skill_filter {
            if f != "all" && !crate::replayer::matches_skill_filter(f, bs, None, None) {
                continue;
            }
        }
        bs.burst_effects.retain(|e| {
            e.get("source").and_then(|x| x.as_str()).unwrap_or("") != source
        });
        bs.burst_effects.extend(then_effects.iter().cloned());
        bs.modifiers
            .insert("burst".into(), if !bs.burst_effects.is_empty() { 1.0 } else { 0.0 });
    }
}

/// battle.py::_load_permanent_skill_mods_for_sprite。
pub(super) fn load_permanent_skill_mods(state: &mut BattleState, pi: usize) {
    // battle.py：对双方队伍的每一个精灵都恢复（非仅 active）
    for sprite in state.players[pi].team.iter_mut() {
        let keys: Vec<(String, f64)> = sprite
            .modifiers
            .iter()
            .filter(|(k, _)| k.starts_with("skill."))
            .map(|(k, v)| (k[6..].to_string(), *v))
            .collect();
        if keys.is_empty() {
            continue;
        }
        for (key, value) in keys {
            let (skill_name, stat) = match key.rsplit_once('.') {
                Some((sn, st)) if !sn.is_empty() && !st.is_empty() => {
                    (sn.to_string(), st.to_string())
                }
                _ => continue,
            };
            for bs in sprite.skills.iter_mut() {
                if bs.base.name == skill_name {
                    bs.modifiers.insert(stat.clone(), value);
                }
            }
        }
    }
}

pub(super) fn select_action(
    state: &mut BattleState,
    engine: &mut VmEngine,
    rng: &mut PyRandom,
    agent: &RuleAgent,
    team: &'static str,
) -> Action {
    for _ in 0..8 {
        let action = agent.choose_action(state);
        if action.kind == "item" {
            resolve_item(state, engine, rng, team);
            continue;
        }
        return action;
    }
    Action { kind: "gather", skill_index: None, switch_index: None }
}

// ── 阶段 1：回合开始 ──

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
                Action { kind: "skill", skill_index: Some(si), switch_index: None };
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
        let act = Action { kind: "skill", skill_index: Some(idx), switch_index: None };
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

// ── 技能执行（含全部门 + 额外使用次数）──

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
        let gained = state.players[pi].team[user_idx].gain_energy(5);
        let user = &mut state.players[pi].team[user_idx];
        user.first_action = false;
        user.first_action_battle = false;
        user.inc_counter("times_gathered", 1);
        user.inc_counter("times_gathered_turn", 1);
        let opp_team_key = if opp_pi == 0 { "A" } else { "B" };
        let tc = state.team_counters.entry(opp_team_key.into()).or_default();
        *tc.entry("enemy_gather".into()).or_insert(0) += 1;
        *tc.entry("enemy_action".into()).or_insert(0) += 1;
        let _ = gained;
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
            let mut branch_idx = 0usize;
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
