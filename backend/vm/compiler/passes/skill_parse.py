"""Pass 1: SkillParsePass — parse skill JSON effects into SkillIROp list."""
from __future__ import annotations

from backend.vm.compiler.context import CompileError, CompilerContext
from backend.vm.ctx import ADDRESS_MAP
from backend.vm.ir_skill import (
    AbnormalOp,
    AndCond,
    AuraOp,
    BorrowOp,
    BurstGrantOp,
    ChargeOp,
    CondExpr,
    CounterOp,
    CountOp,
    DevotionOp,
    DiceRollOp,
    DispelOp,
    DoubleOp,
    EffectDeltaOp,
    ElementConvertOp,
    EnergizeOp,
    EscapeOp,
    ExchangeOp,
    FlagSetOp,
    GainSkills,
    GrantChoiceOp,
    HealOp,
    HitOp,
    InheritEffects,
    InterruptOp,
    LevelChangeOp,
    LivesChange,
    LockOp,
    MarkOp,
    MorphOp,
    MultModOp,
    NotCond,
    OrCond,
    PowerModOp,
    RedirectOp,
    ReplaceSkillOp,
    ReplayChoiceOp,
    ReplayOp,
    ResetOp,
    ReturnOp,
    ReviveOp,
    Schedule,
    SkillCondition,
    SkillIROp,
    SkillRotateOp,
    StarfallTriggerOp,
    StatConvertOp,
    StatRandomOp,
    StatStageOp,
    StealOp,
    TeamCounterWrite,
    TickOp,
    TraitInteraction,
    Transform,
    WeatherOp,
    WhenBlock,
    WhenBranch,
)
from backend.vm.ir_values import IRValue, Literal, Query


class SkillParsePass:
    """Parse skill JSON effects array into SkillIROp intermediate representation."""

    def process(self, ctx: CompilerContext) -> None:
        effects = ctx.raw.get("effects", [])
        for i, effect in enumerate(effects):
            try:
                op = self._parse_effect(effect)
                ctx.ir.append(op)
            except Exception as e:
                ctx.errors.append(CompileError(
                    op_index=i,
                    message=f"Parse error: {e}",
                    field=effect.get("op", effect.get("when", {}).get("cond", ""))
                ))

    # ── effect dispatcher ──

    def _parse_effect(self, effect: dict) -> SkillIROp:
        if "when" in effect and "op" not in effect:
            return self._parse_when_block(effect)
        if "op" in effect:
            op_type = effect["op"]
            method_name = f"_parse_{op_type}"
            method = getattr(self, method_name, None)
            if method is None:
                raise ValueError(f"Unknown op type: {op_type}")
            return method(effect)
        # Graceful fallback for common JSON data bugs
        if "effects" in effect:
            # Nested effects container without op/when — parse inner effects
            # (seen in malformed skill JSONs like 岩脉崩毁)
            raise ValueError(
                "Effect contains nested 'effects' without 'op'/'when' — "
                "likely a copy-paste error in skill JSON"
            )
        if "skill_type" in effect and "power" in effect:
            # Looks like a HitOp missing the "op" key (seen in 指指点点)
            effect_with_op = {**effect, "op": "hit", "type": effect.get("skill_type", "物攻")}
            return self._parse_hit(effect_with_op)
        raise ValueError(f"Effect must have 'op' or 'when' key: {effect}")

    # ── when block parser ──

    def _parse_when_block(self, effect: dict) -> WhenBlock:
        cond = self._parse_condition(effect["when"])
        then = tuple(self._parse_effect(e) for e in effect.get("then", []))
        else_ = tuple(self._parse_effect(e) for e in effect.get("else", []))
        # Support both "elif" (legacy) and "else_if" (RISC branch)
        elif_list = effect.get("elif", []) or effect.get("else_if", [])
        elif_ = tuple(
            WhenBranch(
                cond=self._parse_condition(branch.get("cond", branch.get("when", {}))),
                then=tuple(self._parse_effect(e) for e in branch.get("then", [])),
            )
            for branch in elif_list
        )
        return WhenBlock(
            cond=cond,
            then=then,
            else_=else_,
            elif_=elif_,
            feeds=self._str_or(effect, "feeds", ""),
            needs=self._str_or(effect, "needs", ""),
            priority=self._int_or(effect, "priority", 0),
        )

    # ── condition parser ──

    def _parse_condition(self, cond_dict) -> SkillCondition:
        # 简写：纯字符串条件（"always" / "turn_start" 等），eval_one 直接支持
        if isinstance(cond_dict, str):
            return CondExpr(cond=cond_dict, params={})
        cond = cond_dict.get("cond", "")
        if cond in ("and", "or"):
            conditions = tuple(
                self._parse_condition(c) for c in cond_dict.get("conditions", [])
            )
            if cond == "and":
                return AndCond(conditions=conditions)
            return OrCond(conditions=conditions)
        if cond == "not":
            return NotCond(condition=self._parse_condition(cond_dict["condition"]))
        # Simple condition: extra keys become params
        params = {k: v for k, v in cond_dict.items() if k != "cond"}
        return CondExpr(cond=cond, params=params)

    # ── value / query resolution ──

    def _parse_value(self, raw) -> IRValue:
        """Convert a JSON value to Literal or Query.

        Dicts with a 'q' key are resolved to Query via ADDRESS_MAP.
        Everything else becomes a Literal.
        """
        if isinstance(raw, dict) and "q" in raw:
            return self._parse_query(raw)
        if isinstance(raw, bool):
            return Literal(value=raw)
        if isinstance(raw, (int, float, str)):
            return Literal(value=raw)
        return Literal(value=raw)

    def _parse_query(self, value: dict) -> Query:
        """Resolve a query dict to a Query IR node.

        Looks up ADDRESS_MAP[(of, q)] for O(1) field resolution at runtime.
        Derived queries (hp_missing_ratio, mark_count_both) are translated
        to equivalent queries on base fields.
        """
        q = value.get("q", "")
        of = value.get("of", "sprite_self")

        # ── Derived queries ──
        if q == "hp_missing_ratio":
            # hp_missing_ratio = 1.0 - hp_ratio, then apply user transforms.
            # Use pre_scale/pre_offset so the derived (1-x) is computed BEFORE
            # per/scale/offset — otherwise int(x/per) quantises the wrong value.
            base_of = of
            map_key = (base_of, "hp_ratio")
            if map_key not in ADDRESS_MAP:
                raise KeyError(f"Unknown query address (of={of}, q=hp_ratio)")
            field = ADDRESS_MAP[map_key]
            return Query(
                field=field,
                scale=value.get("scale", 1.0),
                offset=value.get("offset", 0),
                per=value.get("per"),
                pre_scale=-1.0,
                pre_offset=1.0,
                default=value.get("default"),
            )
        if q == "mark_count_both":
            # mark_count_own + mark_count_opp — handled by runtime resolve
            # Use mark_count_own as primary, resolve.py adds mark_count_opp
            own_key = ("team_own", "mark_count")
            if own_key not in ADDRESS_MAP:
                raise KeyError("Unknown query address (of=team_own, q=mark_count)")
            field = ADDRESS_MAP[own_key]
            return Query(
                field=field,
                name=value.get("name"),
                scale=value.get("scale", 1.0),
                offset=value.get("offset", 0),
                per=value.get("per"),
                default=value.get("default"),
                sub_key_field="mark_count_both",
            )

        if q == "element_count":
            # len(team_elements_*) — frozenset 的元数，由 resolve 的派生查询计算
            # （分光「队伍中精灵每有1个不同的系别，额外获得魔攻+10%」）
            key = ("team_opp", "elements") if of == "team_opp" else ("team_own", "elements")
            if key not in ADDRESS_MAP:
                raise KeyError(f"Unknown query address (of={of}, q=elements)")
            return Query(
                field=ADDRESS_MAP[key],
                scale=value.get("scale", 1.0),
                offset=value.get("offset", 0),
                per=value.get("per"),
                default=value.get("default"),
                sub_key_field="element_count",
            )

        map_key = (of, q)
        if map_key not in ADDRESS_MAP:
            raise KeyError(
                f"Unknown query address (of={of}, q={q}) — not in ADDRESS_MAP"
            )
        field = ADDRESS_MAP[map_key]
        # energy_cost_sum indexes {skill_type|element|tag: total}, not "name"
        sub_name = value.get("name")
        if q == "energy_cost_sum":
            sub_name = (
                value.get("skill_type")
                or value.get("element")
                or value.get("tag")
                or sub_name
            )
        return Query(
            field=field,
            name=sub_name,
            scale=value.get("scale", 1.0),
            offset=value.get("offset", 0),
            per=value.get("per"),
            default=value.get("default"),
        )

    def _parse_value_optional(self, effect: dict, key: str = "value") -> IRValue:
        """Parse a value field, returning Literal(0) if absent."""
        if key not in effect:
            return Literal(value=0)
        return self._parse_value(effect[key])

    # ── shared helpers ──

    def _str_or(self, d: dict, key: str, default: str) -> str:
        v = d.get(key)
        if v is None:
            return default
        return str(v)

    def _int_or(self, d: dict, key: str, default: int) -> int:
        v = d.get(key)
        if v is None:
            return default
        if isinstance(v, dict) and "q" in v:
            return 0
        return int(v)

    def _float_or(self, d: dict, key: str, default: float) -> float:
        v = d.get(key)
        if v is None:
            return default
        if isinstance(v, dict) and "q" in v:
            return 0.0
        return float(v)

    def _bool_or(self, d: dict, key: str, default: bool) -> bool:
        v = d.get(key)
        if v is None:
            return default
        return bool(v)

    def _parse_then(self, effect: dict) -> tuple[SkillIROp, ...]:
        then_list = effect.get("then", [])
        if not then_list:
            return ()
        return tuple(self._parse_effect(e) for e in then_list)

    def _common_fields(self, effect: dict) -> dict:
        """Extract feeds/needs/priority common to all ops."""
        return {
            "feeds": effect.get("feeds", ""),
            "needs": effect.get("needs", ""),
            "priority": effect.get("priority", 0),
        }

    # ── per-op parsers (21) ──

    def _parse_devotion(self, e: dict) -> DevotionOp:
        value = self._parse_value_optional(e, "value")
        return DevotionOp(
            target=self._str_or(e, "target", "team_own"),
            value=value if value is not None else Literal(1),
            mode=self._str_or(e, "mode", "add"),
            scope=self._str_or(e, "scope", "battlefield"),
            name=e.get("name"),
            then=e.get("then"),
            ttl=self._int_or(e, "ttl", 0),
            **self._common_fields(e),
        )

    def _parse_aura(self, e: dict) -> AuraOp:
        """RISC: aura → AuraOp（计数源驱动的持续属性修饰）。"""
        return AuraOp(
            target=self._str_or(e, "target", "sprite_self"),
            stat=self._str_or(e, "stat", ""),
            per_unit=self._int_or(e, "per_unit", 1),
            count=self._str_or(e, "count", ""),
            count_params=e.get("count_params"),
            scope=self._str_or(e, "scope", "battlefield"),
            affects=self._str_or(e, "affects", "self"),
            source=e.get("source"),
            **self._common_fields(e),
        )

    def _parse_counter(self, e: dict) -> CounterOp:
        """RISC: counter → CounterOp（精灵级计数器，add/set）。"""
        return CounterOp(
            target=self._str_or(e, "target", "sprite_self"),
            key=self._str_or(e, "key", ""),
            value=self._parse_value_optional(e, "value"),
            delta=self._parse_value_optional(e, "delta"),
            mode=self._str_or(e, "mode", "add"),
            scope=self._str_or(e, "scope", "persistent"),
            source=e.get("source"),
            **self._common_fields(e),
        )

    def _parse_element_convert(self, e: dict) -> ElementConvertOp:
        """RISC: element_convert → ElementConvertOp（在场技能属性转换）。"""
        return ElementConvertOp(
            target=self._str_or(e, "target", "sprite_self"),
            from_element=self._str_or(e, "from", self._str_or(e, "from_element", "")),
            to_element=self._str_or(e, "to", self._str_or(e, "to_element", "")),
            skill_filter=e.get("skill_filter"),
            skill_where=e.get("skill_where"),
            scope=self._str_or(e, "scope", "battlefield"),
            affects=self._str_or(e, "affects", "self"),
            source=e.get("source"),
            **self._common_fields(e),
        )

    def _parse_morph(self, e: dict) -> MorphOp:
        """RISC: morph → MorphOp（巧变授予）。category 可为内置池名或 spec dict。"""
        category = e.get("category", "same_element")
        if not isinstance(category, (str, dict)):
            category = str(category)
        return MorphOp(
            target=self._str_or(e, "target", "sprite_self"),
            category=category,
            skill_filter=e.get("skill_filter"),
            skill_where=e.get("skill_where"),
            scope=self._str_or(e, "scope", "battlefield"),
            affects=self._str_or(e, "affects", "self"),
            source=e.get("source"),
            **self._common_fields(e),
        )

    def _parse_grant_choice(self, e: dict) -> GrantChoiceOp:
        """RISC: grant_choice → GrantChoiceOp（分支授予）。"""
        choices = []
        for c in e.get("choices", []) or ():
            choices.append({
                "name": c.get("name", ""),
                "cond": self._parse_condition(c["cond"]) if c.get("cond") else None,
                "effects": tuple(self._parse_effect(sub) for sub in c.get("effects", [])),
            })
        return GrantChoiceOp(
            target=self._str_or(e, "target", "sprite_self"),
            action=self._str_or(e, "action", ""),
            name=self._str_or(e, "name", ""),
            choices=tuple(choices),
            skill_filter=e.get("skill_filter"),
            skill_where=e.get("skill_where"),
            element=e.get("element"),
            scope=self._str_or(e, "scope", "battlefield"),
            affects=self._str_or(e, "affects", "self"),
            source=e.get("source"),
            **self._common_fields(e),
        )

    def _parse_hit(self, e: dict) -> HitOp:
        power = self._parse_value_optional(e, "power")
        return HitOp(
            power=power,
            type=self._str_or(e, "type", "物攻"),
            element=e.get("element"),
            combo=self._int_or(e, "combo", 1),
            **self._common_fields(e),
        )

    def _parse_mark(self, e: dict) -> MarkOp:
        value = None
        if "value" in e:
            value = self._parse_value(e["value"])
        return MarkOp(
            target=self._str_or(e, "target", "sprite_self"),
            name=self._str_or(e, "name", ""),
            stacks=self._int_or(e, "stacks", 1),
            value=value,
            action=self._str_or(e, "action", "apply"),
            ratio=self._float_or(e, "ratio", 1.0),
            target_team=self._str_or(e, "target_team", ""),
            source=e.get("source"),
            then=self._parse_then(e),
            **self._common_fields(e),
        )

    def _parse_abnormal(self, e: dict) -> AbnormalOp:
        raw_stacks = e.get("stacks", 1)
        stacks = 1
        value = self._parse_value(e["value"]) if "value" in e else None
        if isinstance(raw_stacks, dict) and "q" in raw_stacks or isinstance(raw_stacks, str) and str(raw_stacks).startswith("="):
            value = self._parse_value(raw_stacks)
            stacks = 0
        elif isinstance(raw_stacks, str) and raw_stacks.lstrip("-").isdigit():
            stacks = int(raw_stacks)
        else:
            stacks = int(raw_stacks)
        return AbnormalOp(
            target=self._str_or(e, "target", "sprite_self"),
            name=self._str_or(e, "name", ""),
            stacks=stacks,
            value=value,
            scope=self._str_or(e, "scope", "battlefield"),
            heal_pct=self._float_or(e, "heal_pct", 0.0),
            energy_gain=self._int_or(e, "energy_gain", 0),
            then=self._parse_then(e),
            **self._common_fields(e),
        )

    def _parse_weather(self, e: dict) -> WeatherOp:
        return WeatherOp(
            weather=self._str_or(e, "weather", ""),
            turns=self._int_or(e, "turns", 8),
            extend=self._bool_or(e, "extend", False),
            **self._common_fields(e),
        )

    def _parse_replace_skill(self, e: dict) -> ReplaceSkillOp:
        return ReplaceSkillOp(
            target=self._str_or(e, "target", "skill_opp_current"),
            skill=self._str_or(e, "skill", ""),
            scope=self._str_or(e, "scope", "turn"),
            **self._common_fields(e),
        )

    def _parse_skill_rotate(self, e: dict) -> SkillRotateOp:
        return SkillRotateOp(
            target=self._str_or(e, "target", "team_own"),
            offset=self._int_or(e, "offset", 1),
            **self._common_fields(e),
        )

    def _parse_starfall_trigger(self, e: dict) -> StarfallTriggerOp:        return StarfallTriggerOp(
            target=self._str_or(e, "target", "sprite_opp"),
            damage_type=self._str_or(e, "damage_type", "魔攻"),
            **self._common_fields(e),
        )

    def _parse_dispel(self, e: dict) -> DispelOp:
        return DispelOp(
            target=self._str_or(e, "target", "sprite_self"),
            what=self._str_or(e, "what", ""),
            name=e.get("name"),
            limit=e.get("limit"),
            type_limit=e.get("type_limit"),
            **self._common_fields(e),
        )

    def _parse_steal(self, e: dict) -> StealOp:
        return StealOp(
            target=self._str_or(e, "target", "sprite_self"),
            what=self._str_or(e, "what", ""),
            name=e.get("name"),
            amount=self._int_or(e, "amount", 0),
            action=e.get("action", "steal"),
            **self._common_fields(e),
        )

    def _parse_tick(self, e: dict) -> TickOp:
        return TickOp(
            target=self._str_or(e, "target", "sprite_self"),
            name=self._str_or(e, "name", ""),
            **self._common_fields(e),
        )

    def _parse_double(self, e: dict) -> DoubleOp:
        return DoubleOp(
            target=self._str_or(e, "target", "sprite_self"),
            what=self._str_or(e, "what", ""),
            name=e.get("name"),
            **self._common_fields(e),
        )

    def _parse_effect_delta(self, e: dict) -> EffectDeltaOp:
        return EffectDeltaOp(
            target=self._str_or(e, "target", "sprite_opp"),
            what=self._str_or(e, "what", "negative"),
            delta=self._int_or(e, "delta", 1),
            **self._common_fields(e),
        )

    def _parse_charge(self, e: dict) -> ChargeOp:
        return ChargeOp(
            target=self._str_or(e, "target", "sprite_self"),
            **self._common_fields(e),
        )

    def _parse_escape(self, e: dict) -> EscapeOp:
        return EscapeOp(
            target=self._str_or(e, "target", "sprite_self"),
            inherit=self._bool_or(e, "inherit", False),
            urgent=self._bool_or(e, "urgent", False),
            then=self._parse_then(e),
            **self._common_fields(e),
        )

    def _parse_return(self, e: dict) -> ReturnOp:
        return ReturnOp(
            target=self._str_or(e, "target", "sprite_self"),
            **self._common_fields(e),
        )

    def _parse_lock(self, e: dict) -> LockOp:
        return LockOp(
            target=self._str_or(e, "target", "sprite_self"),
            turns=self._int_or(e, "turns", 1),
            **self._common_fields(e),
        )

    def _parse_interrupt(self, e: dict) -> InterruptOp:
        return InterruptOp(
            target=self._str_or(e, "target", "sprite_self"),
            **self._common_fields(e),
        )

    def _parse_exchange(self, e: dict) -> ExchangeOp:
        return ExchangeOp(
            what=self._str_or(e, "what", ""),
            target=self._str_or(e, "target", "sprite_opp"),
            **self._common_fields(e),
        )

    def _parse_reset(self, e: dict) -> ResetOp:
        return ResetOp(
            target=self._str_or(e, "target", "sprite_self"),
            stat=self._str_or(e, "stat", ""),
            **self._common_fields(e),
        )

    def _parse_redirect(self, e: dict) -> RedirectOp:
        return RedirectOp(
            target=self._str_or(e, "target", "sprite_self"),
            **self._common_fields(e),
        )

    def _parse_replay(self, e: dict) -> ReplayOp:
        from_ = e.get("from") or e.get("from_", "")
        return ReplayOp(
            from_=str(from_),
            skill_filter=e.get("skill_filter"),
            what=self._str_or(e, "what", ""),
            **self._common_fields(e),
        )

    def _parse_borrow(self, e: dict) -> BorrowOp:
        from_ = e.get("from") or e.get("from_", "")
        return BorrowOp(
            from_=str(from_),
            **self._common_fields(e),
        )

    def _parse_gain_skills(self, e: dict) -> GainSkills:
        return GainSkills(
            count=self._int_or(e, "count", 1),
            exclude_carried=self._bool_or(e, "exclude_carried", True),
            source=self._str_or(e, "source", "learnset"),
            target=self._str_or(e, "target", "sprite_self"),
            energy_delta=self._int_or(e, "energy_delta", 0),
            **self._common_fields(e),
        )

    # ── RISC IR opcode parsers (compatibility shim: RISC JSON → internal IR) ──

    def _parse_stat_random(self, e: dict) -> StatRandomOp:
        """RISC: stat_random → StatRandomOp（随机 N 层属性增益/减益）。"""
        raw_layers = e.get("layers", e.get("steps", 0))
        value = None
        layers = 0
        if isinstance(raw_layers, dict) and "q" in raw_layers or (
                isinstance(raw_layers, str) and raw_layers.startswith("=")):
            value = self._parse_value(raw_layers)
        else:
            layers = self._int_or(e, "layers", self._int_or(e, "steps", 0))
        stats = e.get("stats") or ()
        return StatRandomOp(
            target=self._str_or(e, "target", "sprite_self"),
            layers=layers,
            value=value,
            direction=self._str_or(e, "direction", "positive"),
            stats=tuple(str(s) for s in stats),
            scope=self._str_or(e, "scope", "battlefield"),
            source=e.get("source"),
            **self._common_fields(e),
        )

    def _parse_stat_convert(self, e: dict) -> StatConvertOp:
        """RISC: stat_convert → StatConvertOp（属性增益 ⇄ 属性减益）。"""
        return StatConvertOp(
            target=self._str_or(e, "target", "sprite_opp"),
            from_=self._str_or(e, "from", "positive"),
            to=self._str_or(e, "to", ""),
            name=e.get("name"),
            source=e.get("source"),
            **self._common_fields(e),
        )

    def _parse_stat_stage(self, e: dict) -> StatStageOp:
        """RISC: stat_stage → StatStageOp (stage changes only, 1 step = 10%)."""
        stat = self._str_or(e, "stat", "")
        raw_steps = e.get("steps", 0)
        value = None
        steps = 0
        if isinstance(raw_steps, dict) and "q" in raw_steps or isinstance(raw_steps, str) and raw_steps.startswith("="):
            value = self._parse_value(raw_steps)
        elif isinstance(raw_steps, str) and raw_steps.lstrip("-").isdigit():
            steps = int(raw_steps)
        else:
            steps = int(raw_steps)
        return StatStageOp(
            target=self._str_or(e, "target", "sprite_self"),
            stat=stat,
            steps=steps,
            value=value,
            scope=self._str_or(e, "scope", "battlefield"),
            source=e.get("source"),
            **self._common_fields(e),
        )

    def _parse_power_mod(self, e: dict) -> PowerModOp:
        """RISC: power_mod → PowerModOp."""
        attr = self._str_or(e, "attr", "")
        delta = self._parse_value_optional(e, "delta")
        # Only parse "value" if explicitly present — _parse_value_optional
        # returns Literal(0) for missing keys, which shadows delta for
        # JSON that only provides delta (the majority case).
        value = self._parse_value(e["value"]) if "value" in e else None
        mode = self._str_or(e, "mode", "add")
        if delta is None and value is None:
            delta_val = e.get("delta", 0)
            delta = self._parse_value(delta_val) if isinstance(delta_val, dict) else Literal(value=int(delta_val))
        return PowerModOp(
            target=self._str_or(e, "target", "sprite_self"),
            attr=attr,
            delta=delta,
            value=value,
            mode=mode,
            scope=self._str_or(e, "scope", "battlefield"),
            skill_where=e.get("skill_where"),
            skill_filter=e.get("skill_filter"),
            element=e.get("element"),
            ttl=self._int_or(e, "ttl", 0),
            source=e.get("source") or e.get("name"),
            name=e.get("name"),
            on_next=self._bool_or(e, "on_next", False),
            **self._common_fields(e),
        )

    def _parse_mult_mod(self, e: dict) -> MultModOp:
        """RISC: mult_mod → MultModOp."""
        attr = self._str_or(e, "attr", "")
        value = self._parse_value_optional(e, "value")
        if value is None:
            val = e.get("value", 1.0)
            value = Literal(value=float(val))
        return MultModOp(
            target=self._str_or(e, "target", "sprite_self"),
            attr=attr,
            value=value,
            mode=self._str_or(e, "mode", "set"),
            scope=self._str_or(e, "scope", "battlefield"),
            skill_where=e.get("skill_where"),
            skill_filter=e.get("skill_filter"),
            element=e.get("element"),
            source=e.get("source") or e.get("name"),
            on_next=self._bool_or(e, "on_next", False),
            if_type=e.get("if_type"),
            name=e.get("name"),
            **self._common_fields(e),
        )

    def _parse_flag_set(self, e: dict) -> FlagSetOp:
        """RISC: flag_set → FlagSetOp."""
        flag = self._str_or(e, "flag", "")
        value = self._parse_value_optional(e, "value")
        if value is None:
            val = e.get("value", True)
            value = Literal(value=val)
        return FlagSetOp(
            target=self._str_or(e, "target", "sprite_self"),
            flag=flag,
            value=value,
            scope=self._str_or(e, "scope", "battlefield"),
            name=e.get("name"),
            source=e.get("source"),
            skill_filter=e.get("skill_filter"),
            skill_where=e.get("skill_where"),
            ttl=self._int_or(e, "ttl", 0),
            **self._common_fields(e),
        )

    def _parse_burst_grant(self, e: dict) -> BurstGrantOp:
        """RISC: burst_grant → BurstGrantOp."""
        then_effects = tuple(self._parse_effect(sub) for sub in e.get("then", []))
        return BurstGrantOp(
            target=self._str_or(e, "target", "sprite_self"),
            skill_where=e.get("skill_where"),
            skill_filter=e.get("skill_filter"),
            then=then_effects,
            source=e.get("source"),
            from_=str(e.get("from") or e.get("from_", "explicit")),
            count=e.get("count", 1),
            **self._common_fields(e),
        )

    def _parse_heal(self, e: dict) -> HealOp:
        """RISC: heal → HealOp."""
        ratio = None
        value = None
        if "ratio" in e:
            ratio = e["ratio"]
        elif "value" in e:
            value = self._parse_value(e["value"])
        else:
            ratio = 0.5
        return HealOp(
            target=self._str_or(e, "target", "sprite_self"),
            ratio=ratio,
            value=value,
            **self._common_fields(e),
        )

    def _parse_energize(self, e: dict) -> EnergizeOp:
        """RISC: energize → EnergizeOp."""
        delta = self._parse_value_optional(e, "delta")
        if delta is None:
            d = e.get("delta", 0)
            delta = self._parse_value(d) if isinstance(d, dict) else Literal(value=int(d))
        return EnergizeOp(
            target=self._str_or(e, "target", "sprite_self"),
            delta=delta,
            overflow=self._bool_or(e, "overflow", False),
            **self._common_fields(e),
        )

    def _parse_revive(self, e: dict) -> ReviveOp:
        """RISC: revive → ReviveOp."""
        hp_ratio = self._parse_value_optional(e, "hp_ratio")
        if hp_ratio is None:
            r = e.get("hp_ratio", 1.0)
            hp_ratio = Literal(value=float(r))
        return ReviveOp(
            target=self._str_or(e, "target", "sprite_self"),
            hp_ratio=hp_ratio,
            **self._common_fields(e),
        )

    def _parse_observer(self, e: dict) -> CountOp:
        """RISC: observer → CountOp (persistent condition→action binding)."""
        cond = None
        if "cond" in e:
            cond = self._parse_condition(e["cond"])
        counter = e.get("counter")
        name = ""
        threshold = 1
        reset_on_fire = True
        if counter and isinstance(counter, dict):
            name = counter.get("name", "")
            threshold = counter.get("threshold", 1)
            reset_on_fire = counter.get("reset", True)
        listen_raw = e.get("listen")
        listen: tuple[str, ...] | None = None
        if isinstance(listen_raw, str) and listen_raw:
            listen = (listen_raw,)
        elif isinstance(listen_raw, (list, tuple)):
            items = tuple(str(x) for x in listen_raw if x)
            if items:
                listen = items
        return CountOp(
            name=name,
            when=cond,
            then=self._parse_then(e),
            scope=self._str_or(e, "scope", "persistent"),
            listen=listen,
            once=bool(e.get("once", False)),
            threshold=threshold,
            reset_on_fire=reset_on_fire,
            **self._common_fields(e),
        )

    def _parse_defer(self, e: dict) -> Schedule:
        """RISC: defer → Schedule (delayed execution)."""
        then_effects = []
        then_list = e.get("then", [])
        for item in then_list:
            then_effects.append(self._parse_effect(item))
        return Schedule(
            turns=self._int_or(e, "turns", 0),
            at=e.get("at", "turn_start"),
            then=tuple(then_effects),
            **self._common_fields(e),
        )

    def _parse_replay_branch(self, e: dict) -> ReplayChoiceOp:
        """RISC: replay_branch → ReplayChoiceOp（重放选择技能分支）。"""
        return ReplayChoiceOp(
            which=self._str_or(e, "which", "other"),
            **self._common_fields(e),
        )

    def _parse_inherit(self, e: dict) -> InheritEffects:
        """RISC: inherit → InheritEffects (pass effects to incoming sprite)."""
        effects = []
        eff_list = e.get("effects", [])
        for item in eff_list:
            effects.append(self._parse_effect(item))
        return InheritEffects(
            source=e.get("source", "self"),
            inherit_target=e.get("target", "enemy_new"),
            effects=tuple(effects),
            scope=self._str_or(e, "scope", "battlefield"),
            via_pending=self._bool_or(e, "via_pending", False),
            inherit_stat_effects=self._bool_or(e, "inherit_stat_effects", False),
            **self._common_fields(e),
        )

    def _parse_branch(self, e: dict) -> WhenBlock:
        """RISC: branch → WhenBlock (conditional branch)."""
        cond = self._parse_condition(e["cond"])
        then = tuple(self._parse_effect(item) for item in e.get("then", []))
        else_ = tuple(self._parse_effect(item) for item in e.get("else", []))
        elif_list = e.get("else_if", [])
        elif_ = tuple(
            WhenBranch(
                cond=self._parse_condition(branch["cond"]),
                then=tuple(self._parse_effect(item) for item in branch.get("then", [])),
            )
            for branch in elif_list
        )
        return WhenBlock(
            cond=cond,
            then=then,
            else_=else_,
            elif_=elif_,
            **self._common_fields(e),
        )

    # ── Engine-level ops (lives / transform / team_counter / trait_interaction) ──

    def _parse_lives(self, e: dict) -> LivesChange:
        return LivesChange(
            target_team=self._str_or(e, "target_team", "own"),
            delta=self._int_or(e, "delta", 1),
            **self._common_fields(e),
        )

    def _parse_level_change(self, e: dict) -> LevelChangeOp:
        return LevelChangeOp(
            target=self._str_or(e, "target", "sprite_self"),
            delta=self._parse_value(e.get("delta", 0)),
            source=e.get("source"),
            **self._common_fields(e),
        )

    def _parse_dice_roll(self, e: dict) -> DiceRollOp:
        return DiceRollOp(
            target=self._str_or(e, "target", "sprite_self"),
            sides=self._int_or(e, "sides", 6),
            key=self._str_or(e, "key", "dice_roll"),
            **self._common_fields(e),
        )


    def _parse_team_counter(self, e: dict) -> TeamCounterWrite:
        """RISC: team_counter → TeamCounterWrite（队伍计数器写入）。"""
        return TeamCounterWrite(
            target=self._str_or(e, "target", "own"),
            key=self._str_or(e, "key", ""),
            delta=self._int_or(e, "delta", 1),
            **self._common_fields(e),
        )

    # 兼容别名：实现文件名为 team_counter_write，数据面统一用 team_counter
    _parse_team_counter_write = _parse_team_counter

    def _parse_transform(self, e: dict) -> Transform:
        skills = e.get("skills")
        return Transform(
            species=self._str_or(e, "species", ""),
            skills=tuple(skills) if skills else None,
            reset_hp=self._bool_or(e, "reset_hp", False),
            reset_energy=self._bool_or(e, "reset_energy", False),
            **self._common_fields(e),
        )

    def _parse_trait_interaction(self, e: dict) -> TraitInteraction:
        return TraitInteraction(
            action=self._str_or(e, "action", ""),
            target=self._str_or(e, "target", "sprite_self"),
            copy_from=e.get("copy_from"),
            new_ability=e.get("new_ability"),
            **self._common_fields(e),
        )
