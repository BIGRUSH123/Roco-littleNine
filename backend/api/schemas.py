"""scripts/api/schemas.py — API 契约层

所有前后端通信的 Pydantic 模型集中于此。
API 层不应直接暴露 domain 对象（Sprite, BattleSkill 等），
而是通过这里的 schema 解耦内部模型与外部契约。
"""



from pydantic import BaseModel

# ═══════════════════════════════════════════════════════════════════
# 请求模型
# ═══════════════════════════════════════════════════════════════════

class SpriteSelection(BaseModel):
    name: str
    skills: list[str]
    bloodline: str | None = None
    form: str = ''


class InitRequest(BaseModel):
    team: list[SpriteSelection]
    opponent_team: list[SpriteSelection] | None = None
    lead_index: int = 0
    item: str | None = None
    ai_agent: str | None = None  # registered agent name (whitelist)
    model: str | None = None     # checkpoint path for neural agents, e.g. "checkpoints/modular_v3/model_rl_best.pt"


class ActionRequest(BaseModel):
    session_id: str
    action_type: str  # "skill" | "switch" | "gather" | "item"
    skill_name: str | None = None
    switch_index: int | None = None
    variant: int | None = None  # item: 进化之力的首领形态槽位（0-4）


class ResolveEscapeRequest(BaseModel):
    session_id: str
    switch_index: int


class DebugActionRequest(BaseModel):
    session_id: str
    action_a: dict  # {type, skill_name?, switch_index?}
    action_b: dict


# ═══════════════════════════════════════════════════════════════════
# 响应模型
# ═══════════════════════════════════════════════════════════════════

class SkillSummary(BaseModel):
    name: str
    skill_index: int            # 技能栏位置（0=1号位）
    base_power: int
    effective_power: int        # 含位置加成 / 印记加成
    position_power_bonus: int   # 当前位的威力加成（械斗等在X号位）
    base_energy_cost: int
    effective_energy_cost: int  # 含轴承支撑被动 / 印记减费
    cooldown: int
    sealed: bool = False        # 封印标记：此槽位不可选用（宝剑王牌）
    transmission: int           # 传动等级（0=不传动；-1=主轴）
    usable_while_charging: bool = False  # 蓄力期间是否可使用


class EffectSummary(BaseModel):
    name: str
    category: str
    stacks: int = 1
    steps: int = 0
    display_mult: float | None = None
    display_value: float | None = None  # absolute-value display (combo, priority, etc.)
    source: str = ''


class TraitInfo(BaseModel):
    name: str
    description: str
    display_effects: list[EffectSummary] = []


class SpriteState(BaseModel):
    name: str
    image_key: str = ''
    element: str
    bloodline: str
    bloodline_skills: dict[str, int]
    current_hp: int
    max_hp: int
    energy: int
    is_fainted: bool
    charging: str
    charge_any_skill: bool = False
    blood_price: float = 0.0
    trait: TraitInfo | None = None
    energy_cost_mod: int
    effects: list[EffectSummary]
    skills: list[SkillSummary]


class ItemState(BaseModel):
    name: str
    max_uses: int
    uses: int
    cooldown_turns: int
    last_use_turn: int
    is_exhausted: bool
    variants: list[str] = []  # 进化之力：可首领化的形态候选（按动作槽位排序）


class PlayerState(BaseModel):
    name: str
    active_index: int
    lives: int
    item: ItemState | None = None
    team: list[SpriteState]


class PendingEscape(BaseModel):
    team: str
    inherit: bool
    user_name: str
    bench_options: list[dict]  # [{index, name, current_hp, max_hp}]


class MarkSummary(BaseModel):
    name: str
    stacks: int
    type: str  # "positive" | "negative"


class BattleState(BaseModel):
    session_id: str
    turn: int
    is_finished: bool
    winner: str | None = None
    weather: str
    weather_turns: int
    player_a: PlayerState
    player_b: PlayerState
    marks_a: list[MarkSummary]
    marks_b: list[MarkSummary]
    mark_energy_mod_a: int
    mark_energy_mod_b: int
    pending_escape: PendingEscape | None = None


# ═══════════════════════════════════════════════════════════════════
# 回合快照（回放）
# ═══════════════════════════════════════════════════════════════════

class SnapshotSprite(BaseModel):
    name: str
    current_hp: int
    max_hp: int
    energy: int
    is_fainted: bool
    effects: list[EffectSummary]
    skills: list[SkillSummary]


class TurnSnapshot(BaseModel):
    turn: int
    self_sprite: SnapshotSprite
    opp_sprite: SnapshotSprite
    log_entries: list[str]


# ═══════════════════════════════════════════════════════════════════
# 杂项响应
# ═══════════════════════════════════════════════════════════════════

class SpriteEntry(BaseModel):
    name: str
    element: str
    number: int
    skills: list[str]


class SpriteListResponse(BaseModel):
    sprites: list[SpriteEntry]


class EvolutionResponse(BaseModel):
    sprite: str
    number: int
    can_evolve: bool
    leader_form: str = ''
    leader_species: dict | None = None


class BloodlineResponse(BaseModel):
    sprite: str
    default_bloodline: str
    available_bloodlines: list[str]
    bloodline_skills: dict[str, int]
    locked_bloodlines: list[str] = []


class ItemInfo(BaseModel):
    name: str
    description: str
    max_uses: int
    cooldown_turns: int
    cooldown_description: str
    requirement: str = ''
    bloodline_requirement: str = ''


class ItemListResponse(BaseModel):
    items: list[ItemInfo]


class TypeChartResponse(BaseModel):
    chart: dict[str, dict[str, float]]


class DebugInitResponse(BattleState):
    debug_skills_a: list[str] = []
    debug_skills_b: list[str] = []


# ═══════════════════════════════════════════════════════════════════
# 批处理
# ═══════════════════════════════════════════════════════════════════

class BatchRequest(BaseModel):
    team: list[SpriteSelection]
    ai_agent: str | None = None
    rounds: int = 10


class BatchResult(BaseModel):
    rounds: int
    wins: int
    losses: int
    draws: int
    win_rate: float
    avg_turns: float
    avg_duration_ms: float
    ai_agent: str


# ═══════════════════════════════════════════════════════════════════
# 回溯 & 导入导出
# ═══════════════════════════════════════════════════════════════════

class RestoreRequest(BaseModel):
    session_id: str
    turn: int


class ExportRequest(BaseModel):
    session_id: str
    name: str


class ImportRequest(BaseModel):
    name: str


class SnapshotsResponse(BaseModel):
    session_id: str
    turns: list[int]
    current_turn: int


class ExportsListResponse(BaseModel):
    exports: list[dict]  # [{name, type, path, size}]


# ═══════════════════════════════════════════════════════════════════
# 实战雾战副驾驶（SpireAdvisor + 实时影子对局）
# ═══════════════════════════════════════════════════════════════════

class AdvisorBenchUpdate(BaseModel):
    index: int | None = None
    name: str | None = None
    hp: int | None = None
    max_hp: int | None = None
    hp_pct: float | None = None
    energy: int | None = None
    is_fainted: bool | None = None


class AdvisorOwnSync(BaseModel):
    active_index: int | None = None
    active_name: str | None = None
    evolved_to: str | None = None
    hp: int | None = None
    max_hp: int | None = None
    hp_pct: float | None = None
    energy: int | None = None
    lives: int | None = None
    skills: list[str] | None = None
    abnormals: dict[str, int] | None = None
    bench_updates: list[AdvisorBenchUpdate] | None = None


class AdvisorOppSync(BaseModel):
    active_name: str | None = None
    active_form: str = ""
    active_bloodline: str | None = None
    hp: int | None = None
    hp_pct: float | None = None
    energy: int | None = None
    lives: int | None = None
    revealed_skills: list[str] | None = None
    revealed_skills_by_sprite: dict[str, list[str]] | None = None
    fainted_names: list[str] | None = None
    alive_count: int | None = None
    abnormals: dict[str, int] | None = None


class AdvisorSessionCreateRequest(BaseModel):
    team: list[SpriteSelection]
    lead_index: int = 0
    item: str | None = None
    opp_team_size: int = 6
    opp_lead: str | None = None
    opp_lead_form: str = ""
    opp_lead_bloodline: str | None = None
    opp_lead_skills: list[str] | None = None
    model_path: str | None = None
    device: str = "cpu"
    top_k: int = 3
    recommend: bool = True


class AdvisorSyncRequest(BaseModel):
    session_id: str
    turn: int | None = None
    advance_turn: bool = False
    own: AdvisorOwnSync | None = None
    opp: AdvisorOppSync | None = None
    weather: str | None = None
    weather_turns: int | None = None
    top_k: int = 3
    recommend: bool = True
    model_path: str | None = None


class AdvisorActionRecommendation(BaseModel):
    action_index: int
    kind: str
    label: str
    prob: float
    skill_slot: int | None = None
    skill_name: str | None = None
    branch: int | None = None
    branch_name: str | None = None
    switch_index: int | None = None
    switch_name: str | None = None
    variant: int | None = None


class AdvisorAdviceResponse(BaseModel):
    win_prob: float
    value: float
    fog_of_war: bool = True
    model_path: str = ""
    top_actions: list[AdvisorActionRecommendation] = []
    post_item: dict | None = None
    notes: list[str] = []


class AdvisorStepRequest(BaseModel):
    session_id: str
    own: AdvisorOwnSync | None = None
    opp: AdvisorOppSync | None = None
    weather: str | None = None
    weather_turns: int | None = None
    own_action_index: int | None = None
    own_kind: str | None = None
    own_skill_name: str | None = None
    own_switch_index: int | None = None
    own_branch: int | None = None
    own_variant: int | None = None
    opp_active_name: str | None = None
    opp_kind: str = "gather"
    opp_skill_name: str | None = None
    opp_switch_name: str | None = None
    opp_branch: int | None = None
    top_k: int = 3
    recommend: bool = True
    model_path: str | None = None


class AdvisorUndoRequest(BaseModel):
    session_id: str
    top_k: int = 3
    recommend: bool = True


class AdvisorAutoTrackStartRequest(BaseModel):
    target_title: str = "洛克王国"
    item: str | None = "进化之力"
    team: list[SpriteSelection] | None = None
    model_path: str | None = None
    device: str = "cpu"
    top_k: int = 24


class AdvisorBloodlineOverrideRequest(BaseModel):
    session_id: str
    sprite_index: int | None = None
    bloodline: str | None = None
    allow_leader: bool | None = None
    remember: bool = False
    top_k: int = 24
    recommend: bool = True


class AdvisorUserTeamImportRequest(BaseModel):
    name: str | None = None
    team_code: str


class AdvisorSessionResponse(BaseModel):
    session_id: str
    model_path: str
    state: dict
    advice: AdvisorAdviceResponse | None = None
    warnings: list[str] = []
    sim_events: list[str] = []

