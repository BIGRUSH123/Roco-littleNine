//! 传动、位置修饰符重投影与技能移位触发（自 turn.rs 拆分）。

use super::*;

// ── 传动 ──

/// py `_reapply_position_modifiers(trigger, team, sprite, opp)`：传动后把
/// 位置型特性的 skill_at_N 修饰符重新投影到当前槽位（向心力/翼轴等）。
/// 只回放 target.startswith("skill_at_") 的 ModifierInjection。
pub(super) fn reapply_position_modifiers(
    state: &mut BattleState,
    engine: &mut VmEngine,
    rng: &mut PyRandom,
    trigger: &str,
    team: &'static str,
    sprite_idx: usize,
    opp_idx: usize,
) {
    if !engine.registry.has_candidates(trigger) {
        return;
    }
    let candidates: Vec<Observer> = engine
        .registry
        .candidates(trigger, Some((team, sprite_idx)))
        .into_iter()
        .cloned()
        .collect();
    if candidates.is_empty() {
        return;
    }
    let ctx = crate::snapshot::build_ctx(
        state,
        &crate::snapshot::BuildCtxOpts {
            team,
            self_idx: sprite_idx,
            opp_idx,
            turn: state.turn,
            ..Default::default()
        },
    );
    let mut journal: Vec<Mutation> = Vec::new();
    for obs in &candidates {
        if obs.eval_cond(&ctx).unwrap_or(false) {
            for m in vm_exec::process_effects(&ctx, &obs.then) {
                if let Mutation::ModifierInjection { target, .. } = &m {
                    if target.starts_with("skill_at_") {
                        journal.push(m);
                    }
                }
            }
        }
    }
    if journal.is_empty() {
        return;
    }
    let mut r = crate::replayer::Replayer::new(
        state, team, sprite_idx, opp_idx, None, rng,
    );
    r.replay(&journal);
}

pub(super) fn apply_transmission(
    state: &mut BattleState,
    engine: &mut VmEngine,
    rng: &mut PyRandom,
    team: &'static str,
    reapply_trigger: &str,
) {
    let pi = if team == "A" { 0 } else { 1 };
    let ai = state.players[pi].active_index;
    let opp_pi = 1 - pi;
    let opp_ai = state.players[opp_pi].active_index;
    let n = state.players[pi].team[ai].skills.len();
    if n < 2 {
        return;
    }
    let max_lv = state.players[pi].team[ai]
        .skills
        .iter()
        .map(|bs| bs.transmission.max(0))
        .max()
        .unwrap_or(0);
    if std::env::var("ROCO_DEBUG_DMG").is_ok() {
        eprintln!(
            "[rust transmission] turn={} team={} active={} max_lv={} trans=[{}]",
            state.turn, team, ai, max_lv,
            state.players[pi].team[ai]
                .skills
                .iter()
                .map(|b| b.transmission.to_string())
                .collect::<Vec<_>>()
                .join(","),
        );
    }
    if max_lv <= 0 {
        return;
    }
    let mechanical = {
        let sprite = state.players[pi].active();
        !sprite.trait_suppressed
            && engine
                .trait_json(&sprite.species.ability)
                .and_then(|d| d.get("skill_shift_energy_delta").cloned())
                .map(|v| v.as_i64().unwrap_or(0) != 0)
                .unwrap_or(false)
    };
    let mut changed_any = false;
    let mut total_trans_steps: i64 = 0;
    for _pass in 0..max_lv {
        let skills = &mut state.players[pi].team[ai].skills;
        // 虚拟数组（排除主轴 -1）
        let mut active_map: Vec<usize> = Vec::new();
        for (i, bs) in skills.iter().enumerate() {
            if bs.transmission != -1 {
                active_map.push(i);
            }
        }
        let m = active_map.len();
        if m < 2 {
            continue;
        }
        // 收集块
        let mut blocks: Vec<(usize, usize)> = Vec::new();
        let mut i = 0;
        while i < m {
            let lv = skills[active_map[i]].transmission;
            if lv <= _pass {
                i += 1;
                continue;
            }
            let block_start = i;
            let mut block_end = i;
            while block_end + 1 < m && skills[active_map[block_end + 1]].transmission > _pass {
                block_end += 1;
            }
            blocks.push((block_start, block_end));
            i = block_end + 1;
        }
        // 合并循环边界块
        if blocks.len() >= 2 {
            let (f_start, f_end) = blocks[0];
            let (l_start, l_end) = *blocks.last().unwrap();
            if f_start == 0 && l_end == m - 1 {
                blocks[0] = (l_start, f_end);
                blocks.pop();
            }
        }
        if blocks.is_empty() {
            continue;
        }
        // 旋转：虚拟数组上的「技能值」轮转（active_map 固定；py 同序：
        // temp = list(active) 于块循环前快照一次）
        let mut active_skills: Vec<BattleSkill> = active_map
            .iter()
            .map(|&oi| state.players[pi].team[ai].skills[oi].clone())
            .collect();
        let temp = active_skills.clone();
        for (block_start, block_end) in &blocks {
            total_trans_steps += if block_start <= block_end {
                (*block_end - *block_start + 1) as i64
            } else {
                (m - *block_start + *block_end + 1) as i64
            };
            let displaced = (block_end + 1) % m;
            if block_start <= block_end {
                for pos in *block_start..=*block_end {
                    active_skills[(pos + 1) % m] = temp[pos].clone();
                }
            } else {
                for pos in *block_start..m {
                    active_skills[(pos + 1) % m] = temp[pos].clone();
                }
                for pos in 0..=*block_end {
                    active_skills[(pos + 1) % m] = temp[pos].clone();
                }
            }
            if displaced != *block_start {
                active_skills[*block_start] = temp[displaced].clone();
            }
        }
        // 写回原始槽位
        let skill_ids_before: Vec<u64> =
            state.players[pi].team[ai].skills.iter().map(|b| b.skill_id).collect();
        for (vi, &oi) in active_map.iter().enumerate() {
            state.players[pi].team[ai].skills[oi] = active_skills[vi].clone();
        }
        // 机械变式：位置发生变化的技能本回合能耗-1（py：pre_pos 对比）
        // py 第六步：moved_skills 按新下标序收集；机械变式减耗；随后
        // 对每个移动的技能 fire skill_position_changed 观察者
        // （齿轮扭矩类「位置变化时威力永久+20」）
        let mut moved_ids: Vec<u64> = Vec::new();
        let mut changed = false;
        {
            let sprite = &mut state.players[pi].team[ai];
            for (i, bs) in sprite.skills.iter_mut().enumerate() {
                let old_pos = skill_ids_before.iter().position(|id| *id == bs.skill_id);
                if old_pos != Some(i) {
                    moved_ids.push(bs.skill_id);
                    changed = true;
                    if mechanical {
                        bs.mech_energy_reduction -= 1;
                    }
                }
            }
        }
        if !moved_ids.is_empty() {
            for sid in &moved_ids {
                fire_skill_position_changed(state, engine, rng, team, ai, opp_ai, *sid);
            }
        }
        changed_any = changed_any || changed;
    }
    // py：reapply 在所有 pass 结束后由调用方执行【一次】
    // （pipeline / _apply_entry_transmission），不在每轮 pass 内——
    // pass 间重放 skill_at_ 注入会改写后续 pass 的传动分块
    // （翼轴 drive → 位置0 传动=1，spec_0065 t3 根因）
    if total_trans_steps > 0 {
        state.players[pi].team[ai].inc_counter("transmission_total", total_trans_steps);
        if engine.registry.has_candidates("post_transmission") {
            let ctx_tr = crate::snapshot::build_ctx(
                state,
                &crate::snapshot::BuildCtxOpts {
                    team,
                    self_idx: ai,
                    opp_idx: opp_ai,
                    turn: state.turn,
                    ..Default::default()
                },
            );
            for _ in 0..total_trans_steps {
                engine.fire_trigger("post_transmission", state, &ctx_tr, team, ai, opp_ai, None, rng);
            }
        }
    }
    if changed_any {
        reapply_position_modifiers(state, engine, rng, reapply_trigger, team, ai, opp_ai);
    }
}

/// py `battle.py fire_skill_position_changed`：传动后对单个移动技能
/// 触发其自身绑定的 skill_position_changed 观察者（齿轮扭矩类）。
/// 候选 = {无主 ∪ 该精灵拥有}（candidates 语义），
/// 过滤：cond 树含 skill_position_changed；owner_skill_id 绑定到本技能。
pub(crate) fn fire_skill_position_changed(
    state: &mut BattleState,
    engine: &mut VmEngine,
    rng: &mut PyRandom,
    team: &'static str,
    sprite_idx: usize,
    opp_idx: usize,
    moved_skill_id: u64,
) {
    if !engine.registry.has_candidates("post_skill") {
        return;
    }
    let candidates: Vec<crate::observers::Observer> = engine
        .registry
        .candidates("post_skill", Some((team, sprite_idx)))
        .into_iter()
        .cloned()
        .collect();
    if candidates.is_empty() {
        return;
    }
    let pi = if team == "A" { 0 } else { 1 };
    let pos = state.players[pi].team[sprite_idx]
        .skills
        .iter()
        .position(|b| b.skill_id == moved_skill_id);
    let opts = crate::snapshot::BuildCtxOpts {
        team,
        self_idx: sprite_idx,
        opp_idx,
        turn: state.turn,
        skill_position_changed: true,
        self_skill_idx: pos,
        skill_index: pos.map(|p| p as i64).unwrap_or(0),
        ..Default::default()
    };
    let ctx = crate::snapshot::build_ctx(state, &opts);
    for obs in &candidates {
        if !cond_contains(&obs.cond, "skill_position_changed") {
            continue;
        }
        if let Some(osid) = obs.owner_skill_id {
            if osid != moved_skill_id {
                continue;
            }
        }
        if obs.eval_cond(&ctx).unwrap_or(false) && engine.registry.hit_by_seq(obs.reg_seq) {
            let journal: Vec<Mutation> = vm_exec::process_effects(&ctx, &obs.then);
            let mut r = crate::replayer::Replayer::new(
                state, team, sprite_idx, opp_idx, pos, rng,
            );
            r.trait_sourcing = true;
            r.replay(&journal);
        }
    }
}

/// py battle.py `_cond_contains`：条件树是否引用指定 cond 名。
pub(super) fn cond_contains(cond: &J, name: &str) -> bool {
    let Some(obj) = cond.as_object() else { return false };
    let key = obj.get("cond").and_then(|x| x.as_str()).unwrap_or("");
    if key == name {
        return true;
    }
    match key {
        "and" | "or" => obj
            .get("conditions")
            .and_then(|x| x.as_array())
            .map(|a| a.iter().any(|c| cond_contains(c, name)))
            .unwrap_or(false),
        "not" => cond_contains(obj.get("condition").unwrap_or(&J::Null), name),
        _ => false,
    }
}
