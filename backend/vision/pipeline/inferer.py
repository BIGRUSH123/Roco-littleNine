"""backend/vision/pipeline/inferer.py — 纯函数游戏语义推断器（TransitionInferer）。

将原本散落在 battle_fsm.py 和 auto_tracker.py 多处的跨信号业务规则集中收口：
1. 播报行解析（技能/换宠/特性/道具）与主动作提取；
2. 首领化检测（合并 toast / 名称查表 / 「王」后缀 / 无 HUD 动画+满血上限变化 4 处逻辑）；
3. 显著血量/能量变动检测（屏蔽 1%~2% OCR 抖动）；
4. 回合内道具（进化之力/愿力）与己方阵亡检测；
5. 影子对局 step_payload 动作归类（skill / switch / gather）。
"""

from __future__ import annotations

from typing import Any, Literal

from backend.vision.pipeline.types import (
    CommittedBaseline,
    MidturnStateChanged,
    SideSnapshot,
    SideVitals,
    TurnEventBuffer,
)
from scripts import hud_ocr


def pick_primary_skill(
    skills: list[hud_ocr.RecognizedActionToast],
    *,
    has_switch: bool = False,
) -> tuple[hud_ocr.RecognizedActionToast | None, list[str]]:
    """提取带星标能耗的主动技能；若同回合存在换宠且只有无星标触发技，归为附加触发而不覆盖换宠主动作。"""
    if not skills:
        return None, []
    priced = [s for s in skills if s.energy_cost is not None]
    passive_names = [s.skill_name for s in skills if s.energy_cost is None and s.skill_name]
    if priced:
        return priced[0], passive_names
    if has_switch:
        return None, passive_names
    return skills[0], []


def parse_toast_lines(
    side: str,
    lines: list[str],
    known_sprites: list[str],
    known_skills: list[str],
    base_map: dict[str, str],
    *,
    unmatched_out: list[str] | None = None,
) -> list[hud_ocr.RecognizedActionToast]:
    """将顶栏下方播报区域的 OCR 文本行解析为结构化播报事件。"""
    if not lines:
        return []
    merged: list[str] = []
    i = 0
    while i < len(lines):
        cur = lines[i]
        if cur in ("特性：", "特性:") and i + 1 < len(lines):
            merged.append(cur + lines[i + 1])
            i += 2
        elif i + 1 < len(lines) and lines[i + 1] in ("特性：", "特性:"):
            merged.append(lines[i + 1] + cur)
            i += 2
        else:
            merged.append(cur)
            i += 1

    events: list[hud_ocr.RecognizedActionToast] = []
    for raw in merged:
        norm = hud_ocr._normalize_energy_text(raw)
        if "愿力" in norm:
            events.append(hud_ocr.RecognizedActionToast(side=side, kind="item", skill_name="愿力", raw_text=raw))
            continue
        if "进化之力" in norm or "首领化" in norm:
            events.append(hud_ocr.RecognizedActionToast(side=side, kind="item", skill_name="进化之力", raw_text=raw))
            continue
        tm = hud_ocr._RE_TOAST_TRAIT.search(norm)
        if tm:
            tname = hud_ocr._clean_cjk(tm.group(1))
            if tname:
                events.append(hud_ocr.RecognizedActionToast(side=side, kind="trait", trait_name=tname, raw_text=raw))
            continue

        sw_m = hud_ocr._RE_TOAST_SWITCH.search(norm)
        if sw_m:
            target = hud_ocr._match_sprite_suffix(sw_m.group(1), known_sprites, base_map)
            if target:
                events.append(hud_ocr.RecognizedActionToast(side=side, kind="switch", switch_target=target, raw_text=raw))
            continue

        sk_m = hud_ocr._RE_TOAST_SKILL.search(norm)
        if sk_m:
            actor_raw, cost_s, skill_raw = sk_m.group(1), sk_m.group(2), sk_m.group(3)
            is_counter = bool(hud_ocr._RE_COUNTER_PREFIX.search(skill_raw))
            skill_clean = hud_ocr._clean_cjk(hud_ocr._RE_COUNTER_PREFIX.sub("", skill_raw))
            matched_sk, sk_score = hud_ocr._fuzzy_match(skill_clean, known_skills, cutoff=0.72)
            final_skill = matched_sk if (matched_sk and sk_score >= 0.72) else skill_clean
            if len(final_skill) < 2 and final_skill not in known_skills:
                if unmatched_out is not None:
                    unmatched_out.append(raw)
                continue
            actor = hud_ocr._match_sprite_suffix(actor_raw, known_sprites, base_map)
            events.append(
                hud_ocr.RecognizedActionToast(
                    side=side,
                    kind="skill",
                    actor_name=actor,
                    skill_name=final_skill,
                    energy_cost=int(cost_s) if cost_s is not None else None,
                    is_counter=is_counter,
                    raw_text=raw,
                )
            )
            continue

        if unmatched_out is not None:
            unmatched_out.append(raw)
    return events


class TransitionInferer:
    """无副作用的跨帧语义推断器，集中封装全部游戏规则判定。"""

    def __init__(self, leader_sprite_names: set[str] | None = None) -> None:
        self._leader_sprite_names: set[str] = set(leader_sprite_names or ())

    def is_leader_toast(self, toast: hud_ocr.RecognizedActionToast) -> bool:
        """播报是否明确指示某一方触发了首领化/进化之力。"""
        if toast.kind == "item" and toast.skill_name == "进化之力":
            return True
        if toast.actor_name and (
            toast.actor_name in self._leader_sprite_names
            or "首领" in toast.actor_name
            or "首领" in (toast.raw_text or "")
        ):
            return True
        return False

    def is_leader_vitals(
        self,
        side: Literal["own", "opp"],
        vitals: SideVitals,
        baseline: CommittedBaseline | None,
    ) -> bool:
        """顶栏物种名/标签是否直接表现为首领形态。"""
        if not vitals.name:
            return False
        if vitals.name in self._leader_sprite_names or vitals.is_leader_tag or ("首领" in vitals.name):
            return True
        if (
            side == "own"
            and baseline is not None
            and baseline.own.raw_name
            and vitals.raw_name.endswith("王")
            and vitals.raw_name.startswith(baseline.own.raw_name)
        ):
            return True
        return False

    def detect_leader_evolution(
        self,
        side: Literal["own", "opp"],
        vitals: SideVitals,
        baseline: CommittedBaseline | None,
        *,
        already_evolved: bool,
        no_hud_gap_s: float = 0.0,
        has_switch: bool = False,
        fainted_unchanged: bool = True,
    ) -> tuple[bool, str | None]:
        """统一首领化检测，返回 (is_leader_now, newly_evolved_to_name)。"""
        if self.is_leader_vitals(side, vitals, baseline):
            prev_name = (baseline.own.name if side == "own" else baseline.opp.name) if baseline else None
            changed = bool(prev_name and (vitals.name != prev_name or vitals.is_leader_tag))
            return True, (vitals.name if changed else None)

        # 仅我方支持通过「长无 HUD 首领化动画 + 未换宠 + 满血上限真实变化」反推首领化
        if (
            side == "own"
            and not already_evolved
            and baseline is not None
            and baseline.turn > 0
            and no_hud_gap_s >= 5.5
            and not has_switch
            and fainted_unchanged
            and baseline.own.max_hp is not None
            and vitals.max_hp is not None
            and abs(int(vitals.max_hp) - int(baseline.own.max_hp)) >= 8
        ):
            return True, None

        return already_evolved, None

    @staticmethod
    def is_own_fainted(own: SideSnapshot, baseline: CommittedBaseline | None) -> bool:
        """己方在场精灵是否阵亡（血量归零，或阵亡球数增加且场上物种名尚未切换）。"""
        if own.hp == 0:
            return True
        if (
            baseline is not None
            and own.fainted_count > baseline.own.fainted_count
            and own.name == baseline.own.name
        ):
            return True
        return False

    @staticmethod
    def is_major_vitals_change(
        cur_own: SideSnapshot,
        cur_opp: SideSnapshot,
        baseline: CommittedBaseline | None,
        *,
        ignore_own_hp_and_name: bool = False,
    ) -> bool:
        """判断双方核心状态是否发生显著变化（过滤敌方 1%~2% 血量 OCR 抖动）。"""
        if baseline is None:
            return False
        b_own, b_opp = baseline.own, baseline.opp
        opp_hp_shifted = (
            cur_opp.hp_pct is not None
            and b_opp.hp_pct is not None
            and abs(float(cur_opp.hp_pct) - float(b_opp.hp_pct)) >= 3.0
        )
        own_hp_shifted = (
            cur_own.hp is not None
            and b_own.hp is not None
            and abs(int(cur_own.hp) - int(b_own.hp)) >= 5
        )
        own_e_shifted = (
            cur_own.energy is not None
            and b_own.energy is not None
            and int(cur_own.energy) != int(b_own.energy)
        )
        opp_e_shifted = (
            cur_opp.energy is not None
            and b_opp.energy is not None
            and int(cur_opp.energy) != int(b_opp.energy)
        )
        return (
            cur_opp.name != b_opp.name
            or opp_hp_shifted
            or own_e_shifted
            or opp_e_shifted
            or cur_opp.fainted_count != b_opp.fainted_count
            or cur_own.fainted_count != b_own.fainted_count
            or (not ignore_own_hp_and_name and (own_hp_shifted or cur_own.name != b_own.name))
        )

    @staticmethod
    def detect_midturn_item_or_wish(
        cur_own: SideSnapshot,
        cur_opp: SideSnapshot,
        advised_own: tuple[str | None, int | None, int | None],
        advised_opp: tuple[str | None, float | None, int | None],
        *,
        saw_decision_ui_gone: bool,
        opp_leader_evolved: bool,
    ) -> MidturnStateChanged | None:
        """决策阶段内检测我方道具（愿力等）或敌方愿力引起的血量/能量正向跳变。

        安全约束：若我方血量明显下降或敌方血量/能量发生战斗变动，说明已经过真实回合结算（如聚能+挨打），
        绝不能误判为中盘道具而吞掉回合推进。
        """
        if saw_decision_ui_gone:
            return None

        own_hp_dropped = (
            cur_own.hp is not None
            and advised_own[1] is not None
            and (advised_own[1] - cur_own.hp) >= 5
        )
        opp_combat_changed = (
            (cur_opp.name is not None and advised_opp[0] is not None and cur_opp.name != advised_opp[0])
            or (
                cur_opp.hp_pct is not None
                and advised_opp[1] is not None
                and (float(advised_opp[1]) - float(cur_opp.hp_pct)) >= 3.0
            )
            or (
                cur_opp.energy is not None
                and advised_opp[2] is not None
                and int(cur_opp.energy) < int(advised_opp[2])
            )
        )

        if (
            not own_hp_dropped
            and not opp_combat_changed
            and cur_own.name is not None
            and cur_own.name == advised_own[0]
            and advised_own[2] is None
            and cur_own.energy is not None
        ):
            return MidturnStateChanged(reason="补读能量后重算", mark_item_used=False)

        if (
            not own_hp_dropped
            and not opp_combat_changed
            and cur_own.name is not None
            and cur_own.name == advised_own[0]
            and (
                (cur_own.energy is not None and advised_own[2] is not None and cur_own.energy > advised_own[2])
                or (cur_own.hp is not None and advised_own[1] is not None and cur_own.hp > advised_own[1])
            )
        ):
            return MidturnStateChanged(reason="道具后重算", mark_item_used=True)

        if (
            not opp_leader_evolved
            and not own_hp_dropped
            and cur_opp.name is not None
            and cur_opp.name == advised_opp[0]
            and (
                (
                    cur_opp.hp_pct is not None
                    and advised_opp[1] is not None
                    and (float(cur_opp.hp_pct) - float(advised_opp[1])) >= 10.0
                )
                or (
                    cur_opp.energy is not None
                    and advised_opp[2] is not None
                    and (int(cur_opp.energy) - int(advised_opp[2])) >= 2
                )
            )
        ):
            return MidturnStateChanged(reason="敌方愿力后重算", mark_opp_wish_used=True)

        return None

    @staticmethod
    def infer_step_actions(
        buf: TurnEventBuffer,
        *,
        own_faint_delta: int,
        opp_faint_delta: int,
        baseline_opp_name: str | None,
        cur_opp_name: str | None,
    ) -> tuple[
        hud_ocr.RecognizedActionToast | None,
        list[str],
        hud_ocr.RecognizedActionToast | None,
        list[str],
        str | None,
        str | None,
        dict[str, Any],
    ]:
        """从本回合播报缓冲与阵亡差值推断双方主动作，产出 step_payload。"""
        own_sw = buf.own_switches[-1] if buf.own_switches else None
        opp_sw = buf.opp_switches[-1] if buf.opp_switches else None
        own_primary, own_passives = pick_primary_skill(buf.own_skills, has_switch=bool(own_sw))
        opp_primary, opp_passives = pick_primary_skill(buf.opp_skills, has_switch=bool(opp_sw))

        own_voluntary_sw = bool(own_sw and own_faint_delta == 0 and own_primary is None)
        opp_voluntary_sw = bool(opp_sw and opp_faint_delta == 0 and opp_primary is None)

        if own_primary and own_primary.skill_name and own_primary.skill_name != "聚能":
            own_kind = "skill"
        elif own_voluntary_sw:
            own_kind = "switch"
        else:
            own_kind = "gather"

        if opp_primary and opp_primary.skill_name and opp_primary.skill_name != "聚能":
            opp_kind = "skill"
        elif opp_voluntary_sw:
            opp_kind = "switch"
        else:
            opp_kind = "gather"

        step_payload = {
            "own_kind": own_kind,
            "own_skill_name": own_primary.skill_name if own_kind == "skill" and own_primary else None,
            "own_switch_name": own_sw if own_kind == "switch" else None,
            "opp_active_name": baseline_opp_name or cur_opp_name,
            "opp_kind": opp_kind,
            "opp_skill_name": opp_primary.skill_name if opp_kind == "skill" and opp_primary else None,
            "opp_switch_name": opp_sw if opp_kind == "switch" else None,
        }
        return own_primary, own_passives, opp_primary, opp_passives, own_sw, opp_sw, step_payload
