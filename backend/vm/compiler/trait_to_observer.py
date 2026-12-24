"""TraitToObserver — compile trait JSON effects[] into Observer params.

Converts each {op: observer, cond, then, scope, listen, counter} entry
into a dict that TraitLoader can construct an Observer from.

Also provides compile-time validation (`validate_effects` / `validate_all`)
sharing `SkillParsePass` + `SkillValidatePass(trait_mode=True)` with skills.

This module MUST NOT import from backend.engine to avoid circular imports.
"""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

from backend.vm.compiler.context import CompilationError, CompileError, CompilerContext
from backend.vm.compiler.passes.skill_parse import SkillParsePass
from backend.vm.compiler.passes.skill_validate import VALID_SCOPES, SkillValidatePass
from backend.vm.cond import infer_triggers


class TraitToObserver:
    """Compile a trait's effects[] array into Observer parameter dicts."""

    def __init__(self) -> None:
        self._parser = SkillParsePass()
        self._validator = SkillValidatePass(trait_mode=True)

    def compile(self, effects: list[dict], *, validate: bool = False) -> list[dict]:
        """Convert a list of effect dicts to Observer param dicts.

        Each effect with op='observer' becomes one Observer spec dict.
        Non-observer effects are skipped.

        When ``validate=True``, runs the full ``SkillParsePass`` +
        ``SkillValidatePass(trait_mode=True)`` pipeline on all direct effects
        and every observer's ``then`` block, raising ``CompilationError`` on
        any schema violation.
        """
        if validate:
            errors = self.validate_effects(effects)
            if errors:
                raise CompilationError(errors)

        results: list[dict] = []
        for effect in effects:
            if not isinstance(effect, dict):
                continue
            if effect.get("op") != "observer":
                continue
            results.append(self._compile_one(effect))
        return results

    def validate_effects(self, effects: list[dict]) -> list[CompileError]:
        """Validate a trait's top-level effects[] and all observer.then blocks.

        Reuses `SkillParsePass` + `SkillValidatePass(trait_mode=True)` so traits
        and skills share the same compile-time IR schema constraints.
        """
        errors: list[CompileError] = []
        for idx, effect in enumerate(effects):
            if not isinstance(effect, dict):
                errors.append(CompileError(
                    op_index=idx,
                    message=f"Trait effect must be a dict, got {type(effect).__name__}",
                ))
                continue
            if effect.get("op") == "observer":
                scope = effect.get("scope", "persistent")
                if isinstance(scope, str) and scope and scope not in VALID_SCOPES:
                    errors.append(CompileError(
                        op_index=idx,
                        message=f"Invalid observer scope '{scope}'",
                        field="scope",
                    ))
                then_list = effect.get("then", [])
                if not isinstance(then_list, list):
                    errors.append(CompileError(
                        op_index=idx,
                        message="Observer 'then' must be a list",
                        field="then",
                    ))
                    continue
                sub_ctx = CompilerContext(raw={"effects": then_list})
                self._parser.process(sub_ctx)
                if not sub_ctx.errors:
                    self._validator.process(sub_ctx)
                for err in sub_ctx.errors:
                    errors.append(CompileError(
                        op_index=idx,
                        message=f"observer[{idx}].then[{err.op_index}]: {err.message}",
                        field=err.field,
                    ))
            else:
                sub_ctx = CompilerContext(raw={"effects": [effect]})
                self._parser.process(sub_ctx)
                if not sub_ctx.errors:
                    self._validator.process(sub_ctx)
                for err in sub_ctx.errors:
                    errors.append(CompileError(
                        op_index=idx,
                        message=f"effects[{idx}]: {err.message}",
                        field=err.field,
                    ))
        return errors

    def validate_all(self, data_dir: str | Path) -> dict[str, list[CompileError]]:
        """Validate all trait JSON files in a directory.

        Returns a dict mapping filename -> list[CompileError] for traits with errors.
        Skips index files starting with '_'.
        """
        failed: dict[str, list[CompileError]] = {}
        path = Path(data_dir)
        for file_path in sorted(path.glob("*.json")):
            if file_path.name.startswith("_"):
                continue
            try:
                data = json.loads(file_path.read_text(encoding="utf-8"))
            except Exception as e:
                failed[file_path.name] = [CompileError(op_index=-1, message=f"JSON error: {e}")]
                continue
            errs = self.validate_effects(data.get("effects", []))
            if errs:
                failed[file_path.name] = errs
        return failed

    def _compile_one(self, effect: dict) -> dict:
        cond = effect.get("cond", {})
        # `then` 必须**拷贝**：注册时 `ObserverRegistry._index` 会往效果树里原地注入
        # source/scope（`_bake_observer_defaults` 会重建节点）。直接引用的话改的是**共享的 trait JSON**，
        # 第二个持有者（或任何读原始数据的地方）看到的就是被注入过的树
        # —— 今天幂等（source/scope 都取自同一份 JSON），但这是随时会烂的耦合（2026-09-23 审计）。
        then = deepcopy(effect.get("then", []))
        scope = effect.get("scope", "persistent")
        source = effect.get("source", "")
        name = effect.get("name", "")

        # listen: explicit or inferred from cond
        listen = effect.get("listen")
        if listen is None:
            listen = infer_triggers(cond)
        elif isinstance(listen, str):
            listen = frozenset({listen})
        elif isinstance(listen, list):
            listen = frozenset(listen)
        else:
            listen = frozenset()

        # counter (threshold counting)
        counter = effect.get("counter")
        threshold = 1
        reset_on_fire = True
        if isinstance(counter, dict):
            name = counter.get("name", name)
            threshold = counter.get("threshold", 1)
            reset_on_fire = counter.get("reset", True)

        return {
            "cond": cond,
            "then": then,
            "scope": scope,
            "name": name,
            "source": source,
            "listen": listen,
            "threshold": threshold,
            "reset_on_fire": reset_on_fire,
            "reset": effect.get("reset", ""),
            "once": bool(effect.get("once", False)),  # 每场战斗仅触发一次（安眠 等）
        }
