"""TraitLoader — load trait JSON and register Observers with battle engine.

The entry point for the IR_GUIDE.md trait pipeline:
  data/traits/*.json → TraitToObserver.compile() → ObserverRegistry.register()
"""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING

from backend.vm.compiler.trait_to_observer import TraitToObserver
from backend.vm.effect_factory import from_dict as effect_from_dict

if TYPE_CHECKING:
    from backend.engine.observer import ObserverRegistry
    from backend.sim.sprite import Sprite


# Cache of loaded trait JSON (id → data)
_trait_cache: dict[int, dict] = {}
# Cache of parsed trait JSON files by filename (id-less traits re-read the
# file on every entry/switch otherwise) and the _ids.json index.
_trait_file_cache: dict[str, dict] = {}
_ids_json_cache: dict[str, dict] = {}
_compiler = TraitToObserver()


class TraitLoader:
    """Load trait JSON files and register their observers."""

    def __init__(self, registry: ObserverRegistry, data_dir: str | None = None):
        self.registry = registry
        self._data_dir = Path(data_dir) if data_dir else Path(__file__).parent.parent.parent / "data" / "traits"
        # Track which observers belong to which sprite for cleanup
        self._sprite_sources: dict[int, set[str]] = {}  # sprite_id → {source_name}
        self._direct_mod_sprite_ids: set[int] = set()

    # ── Loading ──

    def load_for_sprite(self, sprite: Sprite, *, apply_state: bool = True):
        """Load and register all observers from the sprite's trait.

        Safe to call multiple times — existing observers for this sprite
        are replaced rather than duplicated. ``apply_state=False`` is used
        while restoring a serialized battle: observers are rebuilt, but the
        already-restored effect and modifier state is left untouched.
        """
        species = getattr(sprite, 'species', None)
        trait_id = getattr(species, 'ability_id', 0) if species else 0
        trait_name = getattr(species, 'ability', '') if species else ''
        if not trait_id and not trait_name:
            return

        trait_data = self._load_trait_data(trait_id, trait_name)
        if not trait_data:
            return

        sprite_id = id(sprite)

        # Deduplicate: remove existing observers and direct modifiers before re-registering
        self.registry.unregister_by_owner(sprite_id, "reload")
        if apply_state:
            self._remove_direct_mods(sprite)

        trait_source = trait_data.get("name", trait_name)
        effects = trait_data.get("effects", [])

        from backend.engine.observer import Observer

        # Split effects: observer ops → compile to Observers; other ops → apply directly
        observer_effects = [e for e in effects if e.get("op") == "observer"]
        direct_effects = [deepcopy(e) for e in effects if e.get("op") != "observer"]

        # ── EffectObject construction (identity layer, IR-transparent) ──
        # Clear old ObserverEffect/ModifierEffect from same source (reload dedup).
        # Preserve StatBuffEffect — those are created by the battle replayer
        # during combat and must survive trait reload (e.g. permanent stat stages).
        from backend.vm.effect import ModifierEffect, ObserverEffect
        if apply_state:
            active = getattr(sprite, 'active_effects', None)
            if active:
                sprite.active_effects = [
                    e for e in active
                    if not (isinstance(e, (ObserverEffect, ModifierEffect)) and e.source == trait_source)
                ]
            else:
                sprite.active_effects = []
            for e in effects:
                obj = effect_from_dict(e, source=trait_source)
                if obj is not None:
                    sprite.active_effects.append(obj)

        sources: set[str] = set()

        if observer_effects:
            obs_params = _compiler.compile(observer_effects)
            if obs_params:
                for params in obs_params:
                    if not params.get("source"):
                        params["source"] = trait_source
                    obs = Observer(
                        cond=params["cond"],
                        then=params["then"],
                        scope=params["scope"],
                        name=params["name"],
                        source=params["source"],
                        listen=params["listen"],
                        threshold=params["threshold"],
                        reset_on_fire=params["reset_on_fire"],
                        reset=params.get("reset", ""),
                        once=params.get("once", False),
                        owner_sprite_id=sprite_id,
                    )
                    self.registry.register(obs)
                    sources.add(obs.source)

        # Apply non-observer effects as permanent modifiers to matching skills.
        # Also cache the raw effects so they can be re-applied after
        # _PER_TURN_KEYS cleanup each turn.
        if apply_state:
            if direct_effects:
                self._apply_direct_mods(sprite, direct_effects)
                sprite._trait_direct_effects = direct_effects
                self._direct_mod_sprite_ids.add(sprite_id)
            else:
                sprite._trait_direct_effects = None
                self._direct_mod_sprite_ids.discard(sprite_id)
        else:
            restored_direct_effects = getattr(sprite, '_trait_direct_effects', None)
            if restored_direct_effects is None and direct_effects:
                restored_direct_effects = direct_effects
                sprite._trait_direct_effects = direct_effects
            if restored_direct_effects:
                self._direct_mod_sprite_ids.add(sprite_id)
            else:
                self._direct_mod_sprite_ids.discard(sprite_id)

        self._sprite_sources[sprite_id] = sources

    # ── Unloading ──

    def unload_for_sprite(self, sprite, reason: str = "leave"):
        """Remove observers owned by a sprite.

        Args:
            sprite: The sprite being removed
            reason: 'leave' (switch out) or 'faint' (KO)
        """
        sprite_id = id(sprite)
        self.registry.unregister_by_owner(sprite_id, reason)
        self._sprite_sources.pop(sprite_id, None)
        self._direct_mod_sprite_ids.discard(sprite_id)
        self._remove_direct_mods(sprite)

        # Clear EffectObjects matching this reason
        active = getattr(sprite, 'active_effects', None)
        if active:
            remaining = [e for e in active if not e.should_clear(reason)]
            if len(remaining) != len(active):
                sprite.active_effects = remaining
                sprite._invalidate_effects_cache()

    def reapply_all_direct_mods(self, sprites: list, mark_mods: dict[int, int] | None = None):
        """Re-apply trait direct modifiers to all sprites (after _PER_TURN_KEYS cleanup)."""
        if not self._direct_mod_sprite_ids:
            return
        for sprite in sprites:
            sprite_id = id(sprite)
            if sprite_id not in self._direct_mod_sprite_ids:
                continue
            effects = getattr(sprite, '_trait_direct_effects', None)
            if effects:
                # Decrement ttl before re-applying; remove expired effects
                expired = []
                for e in effects:
                    ttl = e.get("ttl", 0)
                    if ttl > 0:
                        e["ttl"] = ttl - 1
                        if e["ttl"] <= 0:
                            expired.append(e)
                for e in expired:
                    effects.remove(e)
                    # Clean up display StatBuffEffect when modifier expires
                    self._remove_display_effect(sprite, e)
                if not effects:
                    self._direct_mod_sprite_ids.discard(sprite_id)
                    continue
                mark_mod = (mark_mods or {}).get(id(sprite), 0)
                self._apply_direct_mods(sprite, effects, mark_energy_mod=mark_mod)

    # ── Direct modifiers (non-observer effects like power_mod/mult_mod/burst_grant in effects[]) ──

    # Attrs that apply to sprite properties, not skills (consumed by property methods)
    # energy_gain_delta：每次回复能量的修正量（盗魂铃「在场时自己回复的能量-4」，
    # 由 Sprite.gain_energy 消费）
    _SPRITE_LEVEL_ATTRS = frozenset({
        'max_energy', 'starfall_consume_ratio', 'immune_abnormal', 'immune_stat_down',
        'energy_gain_delta',
    })

    # Shared read-only empty Ctx for static direct-mod execution through RISC VM
    _direct_ctx = None

    @classmethod
    def _compile_direct_ops(cls, effects: list[dict]) -> list:
        """Compile raw direct-mod effect dicts into IR ops, filtering to static direct ops.

        Keeps `BurstGrantOp` and static (`Literal`-valued) `PowerModOp` / `MultModOp`
        (excluding sprite-level attrs), sorted so `energy_cost` runs before other attrs
        that may filter on `skill_where={"energy_cost": 0}`.
        """
        from backend.vm.executor import compile_effects_batch
        from backend.vm.ir_skill import BurstGrantOp, MultModOp, PowerModOp
        from backend.vm.ir_values import Literal

        raw = [
            e for e in effects
            if isinstance(e, dict) and e.get("op") in ("power_mod", "mult_mod", "burst_grant")
        ]
        if not raw:
            return []

        compiled = compile_effects_batch(raw)
        ops: list = []
        for op in compiled:
            if isinstance(op, BurstGrantOp):
                ops.append(op)
            elif isinstance(op, (PowerModOp, MultModOp)):
                if op.attr in cls._SPRITE_LEVEL_ATTRS:
                    continue
                val_node = op.value if op.value is not None else getattr(op, "delta", None)
                if val_node is not None and not isinstance(val_node, Literal):
                    continue
                ops.append(op)

        ops.sort(key=lambda o: 0 if getattr(o, "attr", "") == "energy_cost" else 1)
        return ops

    def _apply_direct_mods(self, sprite, effects: list[dict], mark_energy_mod: int = 0):
        """Apply non-observer trait effects via the unified VM → Replayer pipeline.

        Compiles static direct effects (`power_mod` / `mult_mod` / `burst_grant`)
        to IR, runs `process_effects` to produce `ModifierInjection` / `BurstGrant`
        mutations, and applies them through `replayer._apply_to_matching_skills` and
        `replayer.apply_burst_grant_to_sprite` (eliminating duplicate JSON interpreters).

        mark_energy_mod: team-level mark energy reduction to include in
        skill_where energy_cost checks.
        """
        from backend.engine.replayer import (
            _SKILL_RATIO_BASE_STATS,
            _apply_to_matching_skills,
            apply_burst_grant_to_sprite,
        )
        from backend.vm.ctx import Ctx
        from backend.vm.executor import process_effects
        from backend.vm.journal import BurstGrant, ModifierInjection

        ops = self._compile_direct_ops(effects)
        if not ops:
            sprite._direct_mod_tracked = {}
            sprite._direct_mod_set_prev = None
            return

        if TraitLoader._direct_ctx is None:
            TraitLoader._direct_ctx = Ctx()

        mutations = process_effects(TraitLoader._direct_ctx, tuple(ops))

        tracked: dict[str, dict[str, float]] = {}
        set_prev: dict[str, dict[str, float | None]] = {}
        skills = sprite.skills or []

        for m in mutations:
            if isinstance(m, BurstGrant):
                apply_burst_grant_to_sprite(sprite, m, dedup_source=True)
            elif isinstance(m, ModifierInjection):
                before_vals = [
                    bs._modifiers.get(m.stat) if getattr(bs, '_modifiers', None) is not None else None
                    for bs in skills
                ]
                _apply_to_matching_skills(
                    sprite, m, mark_energy_mod=mark_energy_mod, persist=False,
                )
                for bs, before in zip(skills, before_vals, strict=True):
                    bs_mods = getattr(bs, '_modifiers', None)
                    if bs_mods is None:
                        continue
                    after = bs_mods.get(m.stat)
                    if after == before:
                        continue
                    bs_name = getattr(bs, 'name', '')
                    if m.mode == "add":
                        default = 1.0 if m.stat in _SKILL_RATIO_BASE_STATS else 0.0
                        before_val = default if before is None else before
                        delta = after - before_val
                        tracked.setdefault(bs_name, {})[m.stat] = (
                            tracked.get(bs_name, {}).get(m.stat, 0.0) + delta
                        )
                    else:
                        set_prev.setdefault(bs_name, {}).setdefault(m.stat, before)

        sprite._direct_mod_tracked = tracked
        sprite._direct_mod_set_prev = set_prev or None

    def _remove_direct_mods(self, sprite):
        """Remove direct modifiers previously applied to a sprite's skills."""
        tracked = getattr(sprite, '_direct_mod_tracked', None)
        set_prev = getattr(sprite, '_direct_mod_set_prev', None)
        if not tracked and not set_prev:
            return
        for bs in (sprite.skills or []):
            bs_mods = getattr(bs, '_modifiers', None)
            if bs_mods is None:
                continue
            bs_name = getattr(bs, 'name', '')
            if tracked and bs_name in tracked:
                for attr, delta in tracked[bs_name].items():
                    bs_mods[attr] = bs_mods.get(attr, 0.0) - delta
            if set_prev and bs_name in set_prev:
                for attr, prev in set_prev[bs_name].items():
                    if prev is None:
                        bs_mods.pop(attr, None)
                    else:
                        bs_mods[attr] = prev
        sprite._direct_mod_tracked = None
        sprite._direct_mod_set_prev = None

    def _remove_display_effect(self, sprite, effect: dict):
        """Remove the StatBuffEffect matching an expired effect_dict."""
        from backend.vm.effect import StatBuffEffect
        attr = effect.get("attr", "")
        source = effect.get("source", "")
        active = getattr(sprite, 'active_effects', None)
        if not active or not source:
            return
        to_remove = [
            e for e in active
            if isinstance(e, StatBuffEffect) and e.stat_key == attr
            and e.source == source and e.steps == 0
        ]
        for e in to_remove:
            if e in active:
                active.remove(e)
        if to_remove and hasattr(sprite, '_invalidate_effects_cache'):
            sprite._invalidate_effects_cache()

    # ── Internal ──

    def _load_trait_data(self, trait_id: int, trait_name: str) -> dict | None:
        """Load trait JSON from disk, using cache."""
        if trait_id and trait_id in _trait_cache:
            return _trait_cache[trait_id]

        # Try by ID first, then by name
        if trait_id:
            # Look up in _ids.json index
            ids_file = self._data_dir / "_ids.json"
            if ids_file.exists():
                try:
                    if str(ids_file) not in _ids_json_cache:
                        _ids_json_cache[str(ids_file)] = json.loads(
                            ids_file.read_text("utf-8"))
                    by_id = _ids_json_cache[str(ids_file)].get("by_id", {})
                    entry = by_id.get(str(trait_id))
                    if entry:
                        fname = entry.get("file", entry.get("filename", ""))
                        if fname:
                            fpath = self._data_dir / fname
                            if fpath.exists():
                                key = str(fpath)
                                if key not in _trait_file_cache:
                                    _trait_file_cache[key] = json.loads(
                                        fpath.read_text("utf-8"))
                                data = _trait_file_cache[key]
                                _trait_cache[trait_id] = data
                                return data
                except Exception:
                    pass

        # Try by name
        if trait_name:
            fpath = self._data_dir / f"{trait_name}.json"
            if fpath.exists():
                try:
                    key = str(fpath)
                    if key not in _trait_file_cache:
                        _trait_file_cache[key] = json.loads(
                            fpath.read_text("utf-8"))
                    data = _trait_file_cache[key]
                    if trait_id:
                        _trait_cache[trait_id] = data
                    return data
                except Exception:
                    pass

        return None


_DEFAULT_TRAITS_DIR = Path(__file__).parent.parent.parent / "data" / "traits"


def get_sprite_trait_data(sprite, data_dir: str | Path | None = None) -> dict | None:
    """读取精灵当前未受抑制特性的 JSON 数据（带全局缓存，供引擎规则读取）。"""
    if sprite is None or getattr(sprite, "_trait_suppressed", False):
        return None
    species = getattr(sprite, "species", None)
    if species is None:
        return None
    trait_id = getattr(species, "ability_id", 0) or 0
    trait_name = getattr(species, "ability", "") or ""
    if not trait_id and not trait_name:
        return None

    if trait_id and trait_id in _trait_cache:
        return _trait_cache[trait_id]

    traits_dir = Path(data_dir) if data_dir else _DEFAULT_TRAITS_DIR
    if trait_id:
        ids_file = traits_dir / "_ids.json"
        if ids_file.exists():
            try:
                ids_key = str(ids_file)
                if ids_key not in _ids_json_cache:
                    _ids_json_cache[ids_key] = json.loads(ids_file.read_text("utf-8"))
                entry = _ids_json_cache[ids_key].get("by_id", {}).get(str(trait_id))
                if entry:
                    fname = entry.get("file", entry.get("filename", ""))
                    if fname:
                        fpath = traits_dir / fname
                        if fpath.exists():
                            key = str(fpath)
                            if key not in _trait_file_cache:
                                _trait_file_cache[key] = json.loads(fpath.read_text("utf-8"))
                            data = _trait_file_cache[key]
                            _trait_cache[trait_id] = data
                            return data
            except Exception:
                pass

    if trait_name:
        fpath = traits_dir / f"{trait_name}.json"
        if fpath.exists():
            try:
                key = str(fpath)
                if key not in _trait_file_cache:
                    _trait_file_cache[key] = json.loads(fpath.read_text("utf-8"))
                data = _trait_file_cache[key]
                if trait_id:
                    _trait_cache[trait_id] = data
                return data
            except Exception:
                pass

    return None


_DEFAULT_TRAITS_DIR = Path(__file__).parent.parent.parent / "data" / "traits"


def get_sprite_trait_data(sprite, data_dir: str | Path | None = None) -> dict | None:
    """读取精灵当前未受抑制特性的 JSON 数据（带全局缓存，供引擎规则读取）。"""
    if sprite is None or getattr(sprite, "_trait_suppressed", False):
        return None
    species = getattr(sprite, "species", None)
    if species is None:
        return None
    trait_id = getattr(species, "ability_id", 0) or 0
    trait_name = getattr(species, "ability", "") or ""
    if not trait_id and not trait_name:
        return None

    if trait_id and trait_id in _trait_cache:
        return _trait_cache[trait_id]

    traits_dir = Path(data_dir) if data_dir else _DEFAULT_TRAITS_DIR
    if trait_id:
        ids_file = traits_dir / "_ids.json"
        if ids_file.exists():
            try:
                ids_key = str(ids_file)
                if ids_key not in _ids_json_cache:
                    _ids_json_cache[ids_key] = json.loads(ids_file.read_text("utf-8"))
                entry = _ids_json_cache[ids_key].get("by_id", {}).get(str(trait_id))
                if entry:
                    fname = entry.get("file", entry.get("filename", ""))
                    if fname:
                        fpath = traits_dir / fname
                        if fpath.exists():
                            key = str(fpath)
                            if key not in _trait_file_cache:
                                _trait_file_cache[key] = json.loads(fpath.read_text("utf-8"))
                            data = _trait_file_cache[key]
                            _trait_cache[trait_id] = data
                            return data
            except Exception:
                pass

    if trait_name:
        fpath = traits_dir / f"{trait_name}.json"
        if fpath.exists():
            try:
                key = str(fpath)
                if key not in _trait_file_cache:
                    _trait_file_cache[key] = json.loads(fpath.read_text("utf-8"))
                data = _trait_file_cache[key]
                if trait_id:
                    _trait_cache[trait_id] = data
                return data
            except Exception:
                pass

    return None
