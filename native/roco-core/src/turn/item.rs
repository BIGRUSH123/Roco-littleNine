//! 进化之力/愿力道具与特性加载/卸载（自 turn.rs 拆分）。

use super::*;

/// 进化之力可选的首领形态候选列表（对齐 battle_mechanics.py:item_variants）。
pub fn item_variants(state: &BattleState, pi: usize) -> &[crate::battle_state::LeaderForm] {
    let turn = state.turn;
    let item = match state.players[pi].item.as_ref() {
        Some(it) if it.can_use(turn) && it.name == "进化之力" => it,
        _ => return &[],
    };
    let _ = item;
    let ai = state.players[pi].active_index;
    if ai >= state.players[pi].team.len() {
        return &[];
    }
    let sp = &state.players[pi].team[ai];
    if sp.bloodline != "首领" || sp.species.is_leader_stage() || sp.species.number.is_empty() {
        return &[];
    }
    if sp.leader_forms.first().map(|f| f.species.number.as_str())
        != Some(sp.species.number.as_str())
    {
        return &[];
    }
    let n = sp.leader_forms.len().min(5);
    &sp.leader_forms[..n]
}

/// 构造血脉属性对应的「愿力冲击」临时 BattleSkill（对齐 battle_mechanics.py:_build_wish_impact_skill）。
pub fn build_wish_impact_skill(element: &str) -> BattleSkill {
    let mut base = crate::data::skills::skill_by_name("愿力冲击").unwrap_or_else(|| {
        crate::data::skills::SkillJson {
            id: 0,
            name: "愿力冲击".to_string(),
            element: element.to_string(),
            skill_type: "动态攻击".to_string(),
            power: 80,
            energy_cost: 2,
            counter: "状态".to_string(),
            priority: 0,
            combo: 1,
            combo_keyword: Some(false),
            effects: vec![serde_json::json!({
                "when": { "cond": "counter_succeeded" },
                "then": [{
                    "op": "mult_mod",
                    "target": "skill_off_0",
                    "attr": "power_mult",
                    "value": 2.5
                }]
            })],
            exclusive_to: String::new(),
            transmission: 0,
            description: "造成伤害，类型取决于精灵攻击最高的一项。应对状态：本次威力+150%。".to_string(),
            usable_while_charging: false,
            use_devotion: false,
            choices: Vec::new(),
            morph: None,
            qiaobian: None,
            tag: String::new(),
        }
    });
    base.id = 0;
    base.element = element.to_string();
    let mut bs = BattleSkill::from_base(base);
    bs.element_override = element.to_string();
    bs.is_temporary = true;
    bs
}

/// 当前场上精灵能否使用队伍道具（对齐 battle_mechanics.py:item_usable）。
pub fn item_usable(state: &BattleState, pi: usize) -> bool {
    let turn = state.turn;
    let item = match state.players[pi].item.as_ref() {
        Some(it) if it.can_use(turn) => it,
        _ => return false,
    };
    let ai = state.players[pi].active_index;
    if ai >= state.players[pi].team.len() {
        return false;
    }
    let sp = &state.players[pi].team[ai];
    if sp.is_fainted() {
        return false;
    }
    if item.name == "进化之力" {
        return !item_variants(state, pi).is_empty();
    }
    if item.name == "愿力" {
        return ELEMENTAL_BLOODLINES_RUST.contains(&sp.bloodline.as_str())
            && !sp.skills.is_empty();
    }
    if item.name == "光合治愈" {
        return true;
    }
    true
}

/// 道具使用（_resolve_item）：进化之力（支持多首领形态 variant 0..4） / 愿力 / 光合治愈。
pub fn resolve_item_variant(
    state: &mut BattleState,
    engine: &mut VmEngine,
    rng: &mut PyRandom,
    team: &'static str,
    variant: Option<usize>,
) -> String {
    let pi = if team == "A" { 0 } else { 1 };
    let turn = state.turn;
    if !item_usable(state, pi) {
        return String::new();
    }
    let item_name = state.players[pi].item.as_ref().unwrap().name.clone();
    let ai = state.players[pi].active_index;
    if item_name == "进化之力" {
        let variants = item_variants(state, pi);
        if variants.is_empty() {
            return String::new();
        }
        let idx = variant.filter(|&v| v < variants.len()).unwrap_or(0);
        let lf = variants[idx].clone();
        {
            let item = state.players[pi].item.as_mut().unwrap();
            item.uses += 1;
            item.last_use_turn = turn;
        }
        let sprite = &mut state.players[pi].team[ai];
        let hp_ratio = if sprite.max_hp > 0 {
            sprite.current_hp as f64 / sprite.max_hp as f64
        } else {
            0.0
        };
        sprite.species = lf.species;
        sprite.initial_stats = lf.initial_stats.clone();
        sprite.invalidate_stat_cache();
        sprite.max_hp = lf.max_hp;
        sprite.current_hp = crate::damage::py_round(lf.max_hp as f64 * hp_ratio).max(1);
        sprite.bloodline_skills = sprite.species.bloodline_skills.clone();
        sprite.first_action = true;
        sprite.moe_chain.clear();
        sprite.moe_position = 0;
        sprite.moe_origin = None;
        sprite.moe_origin_skills.clear();
        sprite.remove_effect("萌化", "abnormal");
        sprite.entry_turn = turn;
        load_traits(state, engine, rng, team, ai);
        fire_post_entry(state, engine, rng, team, ai);
        return "进化之力".into();
    }
    if item_name == "愿力" {
        let has_slot = !state.players[pi].team[ai].skills.is_empty();
        if !has_slot {
            return String::new();
        }
        let bl_element = state.players[pi].team[ai].bloodline.clone();
        {
            let item = state.players[pi].item.as_mut().unwrap();
            item.uses += 1;
            item.last_use_turn = turn;
        }
        let old = state.players[pi].team[ai].skills[0].clone();
        let key = format!("{}:0", team);
        state.wish_restore.insert(key, old);
        let bs_new = build_wish_impact_skill(&bl_element);
        state.players[pi].team[ai].skills[0] = bs_new;
        return "愿力".into();
    }
    if item_name == "光合治愈" {
        {
            let item = state.players[pi].item.as_mut().unwrap();
            item.uses += 1;
            item.last_use_turn = turn;
        }
        let sprite = &mut state.players[pi].team[ai];
        let amount = crate::damage::py_round(sprite.max_hp as f64 * 0.15);
        sprite.heal(amount);
        sprite.modifiers.insert("photosynthesis_turns".to_string(), 3.0);
        sprite.mod_scopes.insert("photosynthesis_turns".to_string(), "battlefield".to_string());
        return "光合治愈".into();
    }
    item_name
}

pub(crate) fn resolve_item(state: &mut BattleState, engine: &mut VmEngine, rng: &mut PyRandom, team: &'static str) -> String {
    resolve_item_variant(state, engine, rng, team, None)
}

/// trait_loader._remove_direct_mods：按 direct_mod_tracked / direct_mod_set_prev 回退旧的直改值。
pub(super) fn remove_direct_mods(state: &mut BattleState, pi: usize, idx: usize) {
    let tracked = std::mem::take(&mut state.players[pi].team[idx].direct_mod_tracked);
    let set_prev = std::mem::take(&mut state.players[pi].team[idx].direct_mod_set_prev);
    if tracked.is_empty() && set_prev.is_empty() {
        return;
    }
    for bs in state.players[pi].team[idx].skills.iter_mut() {
        let name = bs.name();
        if let Some(attrs) = tracked.get(&name) {
            for (attr, delta) in attrs {
                let cur = bs.modifiers.get(attr).copied().unwrap_or(0.0);
                bs.modifiers.insert(attr.clone(), cur - delta);
            }
        }
        if let Some(attrs) = set_prev.get(&name) {
            for (attr, prev) in attrs {
                match prev {
                    None => { bs.modifiers.remove(attr); }
                    Some(v) => { bs.modifiers.insert(attr.clone(), *v); }
                }
            }
        }
    }
}

/// trait 加载：ability → data/traits/{ability}.json → observer 注册 + 直改。
pub(super) fn load_traits(state: &mut BattleState, engine: &mut VmEngine, rng: &mut PyRandom, team: &'static str, idx: usize) {
    let pi = if team == "A" { 0 } else { 1 };
    let ability = state.players[pi].team[idx].species.ability.clone();
    if ability.is_empty() {
        return;
    }
    let Some(data) = engine.trait_json(&ability) else { return };
    // py trait_loader.py:54-64：仅当特性存在 JSON 定义时才执行 reload 注销
    engine.registry.unregister_by_owner((team, idx), "reload");
    let Some(effects) = data.get("effects").and_then(|x| x.as_array()) else { return };
    let trait_source = data
        .get("name")
        .and_then(|x| x.as_str())
        .unwrap_or(&ability)
        .to_string();
    // 去重：移除同 source 的 ObserverEffect/ModifierEffect（trait_loader 语义）
    {
        let sprite = &mut state.players[pi].team[idx];
        sprite.active_effects.retain(|e| {
            !(matches!(e.kind, EffectKind::Observer { .. } | EffectKind::Modifier { .. })
                && e.source == trait_source)
        });
    }

    let mut direct: Vec<J> = Vec::new();
    let mut active_effects_new: Vec<Effect> = Vec::new();
    for eff in effects {
        let op = eff.get("op").and_then(|x| x.as_str()).unwrap_or("");
        // effect_factory.from_dict：全部效果生成 EffectObject 副本
        if let Some(eff_obj) = effect_object_from_factory(eff, &trait_source) {
            active_effects_new.push(eff_obj);
        }
        match op {
            "observer" => {
                let Some(cond) = eff.get("cond") else { continue };
                let listen: Vec<String> = match eff.get("listen") {
                    Some(J::String(s)) => vec![s.clone()],
                    Some(J::Array(a)) => a
                        .iter()
                        .filter_map(|x| x.as_str().map(String::from))
                        .collect(),
                    _ => {
                        let s = crate::cond::infer_triggers(cond);
                        s.into_iter().collect()
                    }
                };
                let counter = eff.get("counter");
                let (name, threshold, reset_on_fire) = match counter.filter(|c| c.is_object()) {
                    Some(c) => (
                        c.get("name").and_then(|x| x.as_str()).unwrap_or("").to_string(),
                        c.get("threshold").and_then(|x| x.as_i64()).unwrap_or(1),
                        c.get("reset").and_then(|x| x.as_bool()).unwrap_or(true),
                    ),
                    None => (String::new(), 1, true),
                };
                let then = eff.get("then").and_then(|x| x.as_array()).cloned().unwrap_or_default();
                engine.registry.register(Observer {
                    cond: cond.clone(),
                    then,
                    scope: eff
                        .get("scope")
                        .and_then(|x| x.as_str())
                        .unwrap_or("persistent")
                        .to_string(),
                    name,
                    source: trait_source.clone(),
                    listen,
                    once: eff.get("once").and_then(|x| x.as_bool()).unwrap_or(false),
                    threshold,
                    reset_on_fire,
                    owner: Some((team, idx)),
                    owner_skill_id: None,
                    hit_count: 0,
                    fired_once: false,
                    reg_seq: 0,
                    source_baked: false,
                });
            }
            _ => direct.push(eff.clone()),
        }
    }
    // effect_factory 副本入 active_effects（与 trait_loader 一致）
    for eff_obj in active_effects_new {
        state.players[pi].team[idx].add_effect(eff_obj);
    }
    // 直改 mods：_apply_direct_mods 直接写入技能 modifiers + 登记
    if !direct.is_empty() {
        // py load_for_sprite(apply_state=True)：先移除旧直改值再重放
        remove_direct_mods(state, pi, idx);
        apply_direct_mods(state, team, idx, &direct, 0);
        state.players[pi].team[idx].trait_direct_effects = direct;
        state.direct_mod_sprite_ids.insert((team.to_string(), idx));
    } else {
        remove_direct_mods(state, pi, idx);
        state.players[pi].team[idx].trait_direct_effects.clear();
        state.direct_mod_sprite_ids.remove(&(team.to_string(), idx));
    }
}
