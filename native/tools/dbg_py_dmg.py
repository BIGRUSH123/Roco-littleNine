"""dbg_py_dmg — 打印指定回合所有 take_damage 调用。

用法：env\\python.exe native/tools/dbg_py_dmg.py <spec_id> <turn>
"""

from __future__ import annotations

import json
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from backend.engine.tests.test_rust_gate import battle_from_spec  # noqa: E402
from backend.sim.agent import RuleAgent  # noqa: E402

sid, turn_s = sys.argv[1], sys.argv[2]
turn = int(turn_s)

spec = json.loads((ROOT / f"native/gate_specs/spec_{sid}.json").read_text(encoding="utf-8"))
random.seed(spec["seed"] + 1)
battle = battle_from_spec(spec)
a = RuleAgent("A", battle.player_a)
b = RuleAgent("B", battle.player_b)
battle.player_a.active_index = a.choose_lead(battle)
battle.player_b.active_index = b.choose_lead(battle)
battle._invalidate_ctx_team_cache()

import traceback  # noqa: E402

from backend.sim.sprite import Sprite  # noqa: E402

orig = Sprite.take_damage


def patched(self, dmg):
    r = orig(self, dmg)
    if battle.turn == turn:
        print(f"t{battle.turn} {self.name} take {dmg} (actual={r}) hp={r and self.current_hp}")
        st = "".join(traceback.format_stack(limit=8)[:-1])
        for line in st.splitlines():
            if "backend" in line and "test_rust_gate" not in line:
                print("    ", line.strip())
    return r


Sprite.take_damage = patched

while not battle.is_finished and battle.turn < turn:
    battle.execute_turn(a, b)
battle.execute_turn(a, b)
