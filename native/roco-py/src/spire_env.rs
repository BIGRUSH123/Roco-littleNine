//! spire_env — 面向 Spire PPO 训练的交互式 Rust 对局环境与编码器 PyO3 绑定。

use numpy::{PyArray1, PyArray2};
use pyo3::prelude::*;
use pyo3::types::PyDict;
use roco_core::battle_state::{BattleSpec, BattleState};
use roco_core::engine::VmEngine;
use roco_core::mcts_actions::bench_to_team_index;
use roco_core::rng::PyRandom;
use roco_core::rule_agent::{Action, ReplacementPolicy};
use roco_core::spire_encoder::{
    encode_spire_state, hp_alive_snapshot, init_spire_vocabs, lookup_skill_id,
    spire_replacement_mask, spire_valid_actions_mask, state_potential, SpireEncoded,
    BENCH_CONSEQ_DIM, GLOBAL_FEAT_DIM, ITEM_VARIANT_SLOTS, OPP_SKILL_FEAT_DIM, OWN_SKILL_FEAT_DIM,
    SPIRE_NUM_ACTIONS, SPRITE_BASE_STATES_DIM, SPRITE_STATS_DIM,
};
use roco_core::turn::{begin_turn, resolve_item_variant, resolve_turn, state_from_spec_exact_seed};
use std::collections::BTreeSet;
use std::sync::Mutex;

#[pyfunction]
pub fn py_init_spire_vocabs(vocabs_json: &str) -> PyResult<()> {
    init_spire_vocabs(vocabs_json).map_err(pyo3::exceptions::PyValueError::new_err)
}

fn side_pi(side: &str) -> usize {
    if side == "A" { 0 } else { 1 }
}

fn spire_encoded_to_pydict<'py>(py: Python<'py>, enc: &SpireEncoded) -> PyResult<Bound<'py, PyDict>> {
    let d = PyDict::new(py);
    d.set_item("sprite_ids", PyArray1::from_slice(py, &enc.sprite_ids))?;
    d.set_item("trait_ids", PyArray1::from_slice(py, &enc.trait_ids))?;
    d.set_item(
        "sprite_elements",
        PyArray2::from_vec2(py, &enc.sprite_elements.iter().map(|r| r.to_vec()).collect::<Vec<_>>())?,
    )?;
    d.set_item(
        "sprite_stats",
        PyArray2::from_vec2(py, &enc.sprite_stats.iter().map(|r| r.to_vec()).collect::<Vec<_>>())?,
    )?;
    d.set_item(
        "sprite_states",
        PyArray2::from_vec2(py, &enc.sprite_states.iter().map(|r| r.to_vec()).collect::<Vec<_>>())?,
    )?;
    d.set_item("skill_ids", PyArray1::from_slice(py, &enc.skill_ids))?;
    d.set_item(
        "skill_elements",
        PyArray2::from_vec2(py, &enc.skill_elements.iter().map(|r| r.to_vec()).collect::<Vec<_>>())?,
    )?;
    d.set_item(
        "skill_features",
        PyArray2::from_vec2(py, &enc.skill_features.iter().map(|r| r.to_vec()).collect::<Vec<_>>())?,
    )?;
    d.set_item("opp_skill_ids", PyArray1::from_slice(py, &enc.opp_skill_ids))?;
    d.set_item(
        "opp_skill_elements",
        PyArray2::from_vec2(py, &enc.opp_skill_elements.iter().map(|r| r.to_vec()).collect::<Vec<_>>())?,
    )?;
    d.set_item(
        "opp_skill_features",
        PyArray2::from_vec2(py, &enc.opp_skill_features.iter().map(|r| r.to_vec()).collect::<Vec<_>>())?,
    )?;
    d.set_item(
        "bench_conseq",
        PyArray2::from_vec2(py, &enc.bench_conseq.iter().map(|r| r.to_vec()).collect::<Vec<_>>())?,
    )?;
    d.set_item(
        "form_elements",
        PyArray2::from_vec2(py, &enc.form_elements.iter().map(|r| r.to_vec()).collect::<Vec<_>>())?,
    )?;
    d.set_item("form_avail", PyArray1::from_slice(py, &enc.form_avail))?;
    d.set_item("global_features", PyArray1::from_slice(py, &enc.global_features))?;
    d.set_item("global_elements", PyArray1::from_slice(py, &enc.global_elements))?;
    // 静默使用常量以防未用警告
    let _ = (
        SPRITE_STATS_DIM,
        SPRITE_BASE_STATES_DIM,
        OWN_SKILL_FEAT_DIM,
        OPP_SKILL_FEAT_DIM,
        BENCH_CONSEQ_DIM,
        ITEM_VARIANT_SLOTS,
        GLOBAL_FEAT_DIM,
    );
    Ok(d)
}

fn action_from_index(state: &BattleState, pi: usize, action_idx: usize) -> Action {
    if action_idx < 10 {
        Action {
            kind: "skill",
            skill_index: Some(action_idx),
            switch_index: None,
            branch: Some(0),
        }
    } else if action_idx < 15 {
        let slot = action_idx - 10;
        let pl = &state.players[pi];
        let idx = bench_to_team_index(pl.active_index, slot, pl.team.len());
        Action {
            kind: "switch",
            skill_index: None,
            switch_index: idx,
            branch: None,
        }
    } else if (22..32).contains(&action_idx) {
        Action {
            kind: "skill",
            skill_index: Some(action_idx - 22),
            switch_index: None,
            branch: Some(1),
        }
    } else if action_idx == 32 {
        Action {
            kind: "gather",
            skill_index: None,
            switch_index: None,
            branch: Some(1),
        }
    } else {
        Action {
            kind: "gather",
            skill_index: None,
            switch_index: None,
            branch: Some(0),
        }
    }
}

struct ReplSideCfg {
    cb: Option<PyObject>,
    mask_opp_bench: bool,
    fog_of_war: bool,
    record_full_state: bool,
    lives_weight: f64,
    hp_weight: f64,
    seen_opp: BTreeSet<usize>,
}

struct PyReplPolicy {
    sides: [ReplSideCfg; 2],
}

impl ReplacementPolicy for PyReplPolicy {
    fn choose_replacement(&mut self, state: &BattleState, team: &str) -> i64 {
        let pi = side_pi(team);
        let opp_pi = 1 - pi;
        let alive: Vec<usize> = state.players[pi]
            .alive_sprites()
            .into_iter()
            .filter(|&i| i != state.players[pi].active_index)
            .collect();
        if alive.is_empty() {
            return -1;
        }
        let cfg = &mut self.sides[pi];
        let Some(cb) = cfg.cb.as_ref() else {
            return alive[0] as i64;
        };
        if cfg.fog_of_war {
            let opp_ai = state.players[opp_pi].active_index;
            if opp_ai < state.players[opp_pi].team.len() {
                cfg.seen_opp.insert(opp_ai);
            }
        }
        let seen_vec: Vec<usize> = cfg.seen_opp.iter().copied().collect();
        let mask = spire_replacement_mask(state, pi);
        let enc = encode_spire_state(state, pi, cfg.mask_opp_bench, cfg.fog_of_war, &seen_vec);
        let full_enc = if cfg.record_full_state {
            Some(encode_spire_state(state, pi, false, false, &[]))
        } else {
            None
        };
        let phi = state_potential(state, pi, cfg.lives_weight, cfg.hp_weight);
        let snap = hp_alive_snapshot(state, pi);
        let turn = state.turn;

        let chosen_action: Option<usize> = Python::with_gil(|py| {
            let mask_py = PyArray1::from_slice(py, &mask);
            let enc_py = spire_encoded_to_pydict(py, &enc).ok()?;
            let full_py: PyObject = match &full_enc {
                Some(fe) => spire_encoded_to_pydict(py, fe).ok()?.into_any().unbind(),
                None => py.None(),
            };
            let res = cb
                .call1(py, (mask_py, enc_py, full_py, phi, snap, turn))
                .ok()?;
            res.extract::<usize>(py).ok()
        });

        if let Some(act_idx) = chosen_action {
            if (10..15).contains(&act_idx) {
                let pl = &state.players[pi];
                if let Some(ti) = bench_to_team_index(pl.active_index, act_idx - 10, pl.team.len()) {
                    if alive.contains(&ti) {
                        return ti as i64;
                    }
                }
            } else if alive.contains(&act_idx) {
                return act_idx as i64;
            }
        }
        alive[0] as i64
    }
}

struct EnvInner {
    state: BattleState,
    engine: VmEngine,
    rng: PyRandom,
}

#[pyclass]
pub struct RustBattleEnv {
    inner: Mutex<EnvInner>,
}

#[pymethods]
impl RustBattleEnv {
    #[new]
    #[pyo3(signature = (spec_json, rng_seed = None))]
    fn new(spec_json: &str, rng_seed: Option<i64>) -> PyResult<Self> {
        let spec: BattleSpec = serde_json::from_str(spec_json)
            .map_err(|e| pyo3::exceptions::PyValueError::new_err(format!("spec parse: {e}")))?;
        let seed = rng_seed.unwrap_or(spec.seed + 1);
        let (mut state, engine, rng) = state_from_spec_exact_seed(&spec, seed);
        state.mcts_sim = true;
        Ok(RustBattleEnv {
            inner: Mutex::new(EnvInner { state, engine, rng }),
        })
    }

    #[getter]
    fn turn(&self) -> PyResult<i64> {
        let g = self.inner.lock().unwrap();
        Ok(g.state.turn)
    }

    #[getter]
    fn is_finished(&self) -> PyResult<bool> {
        let g = self.inner.lock().unwrap();
        Ok(g.state.winner.is_some())
    }

    #[getter]
    fn winner(&self) -> PyResult<Option<String>> {
        let g = self.inner.lock().unwrap();
        Ok(g.state.winner.clone())
    }

    fn active_index(&self, side: &str) -> PyResult<usize> {
        let g = self.inner.lock().unwrap();
        Ok(g.state.players[side_pi(side)].active_index)
    }

    fn lives(&self, side: &str) -> PyResult<i64> {
        let g = self.inner.lock().unwrap();
        Ok(g.state.players[side_pi(side)].lives)
    }

    fn team_len(&self, side: &str) -> PyResult<usize> {
        let g = self.inner.lock().unwrap();
        Ok(g.state.players[side_pi(side)].team.len())
    }

    fn consec_voluntary_switches(&self, side: &str) -> PyResult<i64> {
        let g = self.inner.lock().unwrap();
        Ok(g.state.players[side_pi(side)].consec_voluntary_switches)
    }

    fn last_switched_out_index(&self, side: &str) -> PyResult<i64> {
        let g = self.inner.lock().unwrap();
        Ok(g.state.players[side_pi(side)].last_switched_out_index)
    }

    fn bench_to_team_index(&self, side: &str, bench_slot: usize) -> PyResult<Option<usize>> {
        let g = self.inner.lock().unwrap();
        let pl = &g.state.players[side_pi(side)];
        Ok(bench_to_team_index(pl.active_index, bench_slot, pl.team.len()))
    }

    /// 返回动作的语义元信息：(kind, skill_index, skill_vocab_id, bench_slot, switch_species_vocab_id)
    fn action_meta(&self, side: &str, action_idx: usize) -> PyResult<(String, i64, i32, i64, i32)> {
        let g = self.inner.lock().unwrap();
        let pi = side_pi(side);
        let pl = &g.state.players[pi];
        if action_idx < 10 || (22..32).contains(&action_idx) {
            let sk_idx = if action_idx < 10 { action_idx } else { action_idx - 22 };
            let mut vid = 0i32;
            if let Some(sp) = pl.team.get(pl.active_index) {
                if let Some(sk) = sp.skills.get(sk_idx) {
                    vid = lookup_skill_id(&sk.name());
                }
            }
            Ok(("skill".into(), sk_idx as i64, vid, -1, 0))
        } else if action_idx < 15 {
            let slot = action_idx - 10;
            let mut sp_vid = 0i32;
            if let Some(ti) = bench_to_team_index(pl.active_index, slot, pl.team.len()) {
                if pl.team.get(ti).is_some() {
                    let enc = encode_spire_state(&g.state, pi, false, false, &[]);
                    sp_vid = enc.sprite_ids[1 + slot];
                }
            }
            Ok(("switch".into(), -1, 0, slot as i64, sp_vid))
        } else if action_idx == 15 || action_idx == 32 {
            Ok(("gather".into(), -1, 0, -1, 0))
        } else {
            Ok(("item".into(), -1, 0, -1, 0))
        }
    }

    fn begin_turn(&self, py: Python<'_>) -> PyResult<()> {
        py.allow_threads(|| {
            let mut g = self.inner.lock().unwrap();
            let EnvInner { state, engine, rng } = &mut *g;
            begin_turn(state, engine, rng);
        });
        Ok(())
    }

    #[pyo3(signature = (side, variant = None))]
    fn apply_item(&self, py: Python<'_>, side: &str, variant: Option<usize>) -> PyResult<String> {
        let team_s: &'static str = if side == "A" { "A" } else { "B" };
        let res = py.allow_threads(|| {
            let mut g = self.inner.lock().unwrap();
            let EnvInner { state, engine, rng } = &mut *g;
            resolve_item_variant(state, engine, rng, team_s, variant)
        });
        Ok(res)
    }

    fn valid_actions_mask<'py>(&self, py: Python<'py>, side: &str) -> PyResult<Bound<'py, PyArray1<f32>>> {
        let pi = side_pi(side);
        let mask: [f32; SPIRE_NUM_ACTIONS] = py.allow_threads(|| {
            let g = self.inner.lock().unwrap();
            spire_valid_actions_mask(&g.state, pi)
        });
        Ok(PyArray1::from_slice(py, &mask))
    }

    fn replacement_mask<'py>(&self, py: Python<'py>, side: &str) -> PyResult<Bound<'py, PyArray1<f32>>> {
        let pi = side_pi(side);
        let mask: [f32; SPIRE_NUM_ACTIONS] = py.allow_threads(|| {
            let g = self.inner.lock().unwrap();
            spire_replacement_mask(&g.state, pi)
        });
        Ok(PyArray1::from_slice(py, &mask))
    }

    #[pyo3(signature = (side, mask_opp_bench = false, fog_of_war = false, seen_opp_indices = None))]
    fn encode_spire<'py>(
        &self,
        py: Python<'py>,
        side: &str,
        mask_opp_bench: bool,
        fog_of_war: bool,
        seen_opp_indices: Option<Vec<usize>>,
    ) -> PyResult<Bound<'py, PyDict>> {
        let pi = side_pi(side);
        let seen = seen_opp_indices.unwrap_or_default();
        let enc = py.allow_threads(|| {
            let g = self.inner.lock().unwrap();
            encode_spire_state(&g.state, pi, mask_opp_bench, fog_of_war, &seen)
        });
        spire_encoded_to_pydict(py, &enc)
    }

    #[pyo3(signature = (side, lives_weight = 0.4, hp_weight = 0.2))]
    fn state_potential(&self, side: &str, lives_weight: f64, hp_weight: f64) -> PyResult<f64> {
        let g = self.inner.lock().unwrap();
        Ok(state_potential(&g.state, side_pi(side), lives_weight, hp_weight))
    }

    fn hp_alive_snapshot(&self, side: &str) -> PyResult<(f64, f64, f64, f64)> {
        let g = self.inner.lock().unwrap();
        Ok(hp_alive_snapshot(&g.state, side_pi(side)))
    }

    #[allow(clippy::too_many_arguments)]
    #[pyo3(signature = (
        action_a,
        action_b,
        repl_a = None,
        repl_b = None,
        fog_of_war = false,
        mask_opp_bench = false,
        record_full_state_a = false,
        record_full_state_b = false,
        lives_weight = 0.4,
        hp_weight = 0.2,
        seen_a_of_b = None,
        seen_b_of_a = None,
    ))]
    fn resolve_turn(
        &self,
        py: Python<'_>,
        action_a: usize,
        action_b: usize,
        repl_a: Option<PyObject>,
        repl_b: Option<PyObject>,
        fog_of_war: bool,
        mask_opp_bench: bool,
        record_full_state_a: bool,
        record_full_state_b: bool,
        lives_weight: f64,
        hp_weight: f64,
        seen_a_of_b: Option<Vec<usize>>,
        seen_b_of_a: Option<Vec<usize>>,
    ) -> PyResult<(Vec<usize>, Vec<usize>)> {
        let mut policy = PyReplPolicy {
            sides: [
                ReplSideCfg {
                    cb: repl_a,
                    mask_opp_bench,
                    fog_of_war,
                    record_full_state: record_full_state_a,
                    lives_weight,
                    hp_weight,
                    seen_opp: seen_a_of_b.unwrap_or_default().into_iter().collect(),
                },
                ReplSideCfg {
                    cb: repl_b,
                    mask_opp_bench,
                    fog_of_war,
                    record_full_state: record_full_state_b,
                    lives_weight,
                    hp_weight,
                    seen_opp: seen_b_of_a.unwrap_or_default().into_iter().collect(),
                },
            ],
        };
        py.allow_threads(|| {
            let mut g = self.inner.lock().unwrap();
            let EnvInner { state, engine, rng } = &mut *g;
            let act_a = action_from_index(state, 0, action_a);
            let act_b = action_from_index(state, 1, action_b);
            resolve_turn(state, engine, rng, &mut policy, act_a, act_b);
        });
        let sa: Vec<usize> = policy.sides[0].seen_opp.iter().copied().collect();
        let sb: Vec<usize> = policy.sides[1].seen_opp.iter().copied().collect();
        Ok((sa, sb))
    }
}
