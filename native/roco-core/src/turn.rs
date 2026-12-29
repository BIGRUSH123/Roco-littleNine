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
pub use self::item::{build_wish_impact_skill, item_usable, item_variants, resolve_item_variant};
pub(crate) use self::item::resolve_item;
use self::item::{load_traits, remove_direct_mods};

#[path = "turn/mods.rs"]
mod mods;
#[path = "turn/resolve.rs"]
mod resolve;
#[path = "turn/skill_vm.rs"]
mod skill_vm;
use self::mods::*;
use self::resolve::*;
use self::skill_vm::*;
pub(crate) use self::skill_vm::skill_energy_cost;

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
    Action { kind: "gather", skill_index: None, switch_index: None, branch: None }
}

// ── 阶段 1：回合开始 ──

