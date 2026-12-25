# PVP Benchmark V1 口径（异构对手池 + 分层套件 + 纳什评分）

> 实现位置：`backend/ai/benchmark/`（CLI 入口 `python -m backend.ai.benchmark`），单测 `backend/ai/tests/test_benchmark_v1.py`（21 项回归测试）。
> 起因：单纯自博弈容易陷入“换血赛”退化均衡、掩盖非传递博弈（应对三角 / 换人先读）短板，而离线 `top-1` / loss 又与真实棋力脱节。

---

## 0. 核心铁律：胜负唯一标准（Outcome-Only Scoring）

1. **只看输赢，不给风格打分**：所有主分（`pool_nash_score` / `nash_score` / `mean_score` / `worst_case_score` / `elo`）**100% 由真实对局胜负决定**（真实胜负 1.0 / 0.0，平局与回合上限默认计 0.5；超时局单列记账，所属半对从主配对分中剔除；基线配对差值在非对称超时场景下自动降级为双方完整配对交集）。
2. **“只按最高伤害键”是一等公民基线**：内置 `max_damage` 放进默认对手池。如果纯猛攻在面对防御反制、轮转、专精体系和在线读牌反制时依然能赢，Benchmark 会如实给它高分与高 Nash 权重，绝不因“攻防比例不像人类”人为扣分。
3. **诊断与战术考题严格零主分权重（`scoring_weight = 0.0`）**：动作分布、胜/负局对比、单步耗时、神经模型价值校准/策略熵诊断以及独立战术残局考题仅作只读诊断，用于解释“靠什么赢、输在哪里”，绝不参与主榜排序或打分。

---

## 1. 异构对手池与可配置神经锚点池

| 选手名 | 类型 / 风格 | 算力档 | 设计意图 |
|---|---|---|---|
| `max_damage` | 纯最高即时伤害键 | `0-sim` | 验证“纯猛攻”的真实水位与下限标杆 |
| `rule_v2_greedy` | `RuleAgentV2(plan_depth=0)` | `0-sim` | 旧启发式快版（斩杀/换人/道具/状态反制，无搜索） |
| `rule_v2_plan` | `RuleAgentV2(plan_depth=1)` | `1-ply` | 出厂主力规则专家（比贪心强 ~15 pt） |
| `rule_v3_tactic` | `RuleAgentV3` | `1-ply` | 社区攻略战术层（清强化/能量压制/主动轮转候选） |
| `style_turtle_counter` | `RuleAgentV2(defend=0.30, status_counter=True, plan=1)` | `1-ply` | 打破“双方不举盾”的退化均衡，专测应对三角 |
| `style_ev_switch` | `RuleAgentV2(ev_decide=True, defend=0.25, switch_hp=0.45, plan=0)` | `0-sim` | 信念×收益矩阵轮转风格 |
| `style_adaptive_counter` | `AdaptiveCounterAgent`（严格因果在线读牌 + EV 反制） | `0-sim` | V1 轻量抗剥削测试：实时观测已完成回合的对手出招分布并调整反制 |
| `team_expert` | 命中 `backend/ai/heuristic/experts` 9 套专精专家，余者回落 V2 | `1-ply` | 测对体系套路运营（星陨/雨天/毒/新地武/翼王等）的应对 |

内置池预设（`--pool`）：
- `v1_fast`（4 个全 0-sim 对手）：`max_damage`, `rule_v2_greedy`, `style_ev_switch`, `style_adaptive_counter`
- `v1_default`（7 个主力异构对手）：`max_damage`, `rule_v2_greedy`, `rule_v2_plan`, `rule_v3_tactic`, `style_turtle_counter`, `style_adaptive_counter`, `team_expert`
- `v1_full`（8 个全部内置对手）

### 可配置神经锚点池（`--pool-file`）
当模型强度突破规则池天花板后，可通过 `--pool-file <path.json>` 维护包含历史强检查点（Spire / AZ / AZ-MCTS）的冻结锚点池：
- 支持 `"base_pool"` 继承内置池，并在 `"opponents"` 中混合字符串 spec 或对象配置（`name` / `kind` / `ref` / `params` / `optional`）；
- 相对路径自动以池配置文件所在目录为基准解析；必需锚点缺失直接报 `FileNotFoundError`（严禁静默降级），标记 `"optional": true` 的缺失锚点则记录到 `skipped_optional` 并跳过。

候选与额外对手均支持**自动识别检查点类型**：
- `checkpoints/.../model_best.pt`（自动识别 `SpireBattleNet` 或 `ModularBattleNet`）
- 别名与参数覆盖：`alias=spire:path.pt;stochastic=false`、`alias=az:path.pt`、`alias=az_mcts:path.pt;sims=64;leaf_value_weight=0.0`

---

## 2. 分层确定性套件（5 套）与严格留出隔离

每个配对均执行 **A/B 互换两局**（复用同一阵容、道具与逐局种子，道具每局 `deepcopy`），以**整对均值**作为最小独立统计单元（4096 次 Pair Bootstrap 95% CI + 保守 Hoeffding 95% CI）：

| 套件 | 口径 | 测什么 |
|---|---|---|
| `meta_asymmetric` | 训练集 Meta 队（`split="train"`，33 队）跨体系非对称对位 | 主流体系实战与专精专家对位 |
| `meta_holdout` | 严格隔离留出 Meta 队（`split="holdout"`，8 队）跨队对位 | 跨体系真实泛化（零训练泄漏） |
| `meta_mirror` | 镜像 Meta 队对位（优先轮询留出队再覆盖全量队） | 剥离阵容克制方差，测纯决策与资源操作 |
| `meta_perturbed` | Meta 队合法配招/性格/努力值微扰动（保持物种与首领血脉合法） | 熟面孔陌生配招泛化（防死记固定 Meta 套路） |
| `ood_random` | 纯随机池 + 非最优抽样配装（`meta_frac=0, optimal_frac=0`） | OOD 鲁棒性（防背板） |

### 训练 / 评测严格零泄漏隔离
- `backend/engine/ai/data/meta_teams.json`（41 队）已为每支队伍写入显式 `"split": "train" | "holdout"` 标注（33 支训练队 / 8 支留出队）；
- 8 支留出队覆盖首领进化流、龙火/雨天体系、高速娱乐、星陨/印记与长线运营（`[2] 恶魔狼队`、`[34] 新地武`、`[35] 新版本龙火队`、`[36] 雨天平衡队`、`[37] 风起高速队`、`[38] 星陨慕星辰`、`[39] 萌芽印记`、`[40] 粉粉钥鹿鹤`），跨 `train` / `holdout` 零重名且任意跨集队伍对的基础物种重合度均 `<= 4/6`；
- 训练采样入口（`backend/ai/training/az/selfplay.py`、`backend/ai/training/ppo/agents.py`）统一调用 `load_meta_teams(split="train")`，评测侧通过 `split_meta_teams()` 按 `explicit_tag` 严格切分。

规模预设（`--preset`，按全部 5 套件计）：
- `smoke`：2 对/套 = 10 对 = **20 局/对决**
- `quick`：8 对/套 = 40 对 = **80 局/对决**
- `standard`：16 对/套 = 80 对 = **160 局/对决**
- `full`：32 对/套 = 160 对 = **320 局/对决**

---

## 3. 评分指标、非传递博弈聚合与诊断报表

### 主榜指标（Outcome-Only）
- **Mean WR (95% CI)**：对池内各对手配对胜率的等权均值及总分配对 Bootstrap 95% CI（`mean_score_ci95`）。
- **Worst-Case (Nemesis)**：池内最低胜率及对应克星对手（一眼暴露短板）。
- **Pool Nash WR (95% CI)**（Gauntlet 模式，需 `--include-pool-matrix` 或 `--pool-matrix`）：先对冻结对手池求对称零和纳什均衡权重 $p^*_{\text{pool}}$，再算候选对 $p^*_{\text{pool}}$ 的期望胜率与 95% CI（`pool_nash_score_ci95`）。跨运行严格可比，且弱克隆对手权重自动趋近 0。
- **Candidate Head-to-Head（`--include-cand-h2h`）**：在 Gauntlet 模式下额外执行候选间两两交手，独立产出候选间 H2H 胜率矩阵、局部 Nash 均衡与 Bradley-Terry Elo，**绝不漂移主榜对固定对手池的锚定分**。
- **Δ vs Base（`--baseline`）**：逐对核对 `(suite, pair_id, side, lineup_hash, battle_seed)` 对齐后，输出总分配对差值与 95% Bootstrap CI（`mean_delta_ci95`）。

### 只读诊断指标（`scoring_weight = 0.0`）
- **先后手偏差（Side-A vs Side-B Bias）**：全局与按套件统计 Side-A / Side-B 均分差，用于校验引擎与评测对称性。
- **动作分布与胜/负局对比（Win vs Loss Contrast）**：对比各选手赢局与输局的 `Atk% / Def% / Sta% / Sw% / Gath% / CounterSkill% / NoopGath% / Item/Dec`。
- **单步延迟与神经模型价值校准/策略熵诊断**：通过只读 `TelemetryEvaluatorProxy` 零额外前向开销地记录每个根节点决策（`az_mcts` 自动跳过树内 rollout），汇总：
  - 单步耗时 `Mean / Max ms/step`（规则与神经全覆盖）；
  - `Value Brier Score`、5 桶 `ECE`、前期（`turn <= 5`）/中后期（`turn > 5`）符号准确率、`Win-Loss ΔP`（胜局与败局的平均预测胜率差）；
  - `Policy H (Norm)`（策略香农熵及归一化熵）与 `Top-1 Prob`（定位策略塌缩或欠拟合）。
- **典型败局导出（`--dump-losses N`）**：按“爆冷程度（对手总胜率越高越优先）+ 套件/对手轮询覆盖 + 最短崩盘回合数”筛选代表性败局，写入 `losses.json`（含 `battle_seed`、`lineup_hash`、双方队伍与 `action_trace`）并在报告第 7 节索引。

---

## 4. 边级 SQLite 缓存与断点续跑（`--cache`）

- 传入 `--cache <path.sqlite | dir>` 启用基于 SQLite WAL 模式的边级/配对级结果缓存（`backend/ai/benchmark/cache.py`）；
- 缓存主键绑定 `(agent_a_fp, agent_b_fp, pair_fp, rules_fp)`：
  - 检查点权重内容（流式 SHA256 缓存）、参数覆盖、套件阵容/种子、规则口径（`max_turns` / `adjudicate_cap` / `draw_margin`）或 `benchmark_version` 任一变化均自动失效重算；
  - 对称方向 `(A, B)` 与 `(B, A)` 自动镜像复用；
- 支持进程中断后零损失续跑，以及**增量追加新候选**时直接复用历史候选与对手池矩阵的全部结果，仅执行新增边；调度侧使用 LPT（重任务优先）+ `imap_unordered` 消除多进程长尾等待。

---

## 5. 独立战术残局与关键局面考题套件（`--tactics` / `--tactics-only`）

`backend/ai/benchmark/tactics.py` 提供基于真实 Meta 精灵与 `SimFactory` 构造的 **6 大维度 12 道确定性关键局面考题**（零主分权重，生成期自动通过克隆 `Battle` 执行 1 回合结算验证“正解必过、失误必败”）：

| 维度 | 考察能力 |
|---|---|
| `lethal_finish` | 残局一击斩杀（对手最后 1 条命残血，立即终结） |
| `priority_lethal` | 1v1 双残血落后速度时识别先制攻击反杀 |
| `no_noop_gather` | 能量纪律（满能且有合法攻防技时拒绝无效聚能） |
| `defensive_survival` | 最后 1 条命面临致死快攻时用防御技存活 |
| `tactical_switch` | 低血零能落后速度时主动换出健康替补保人头 |
| `replacement_selection` | 战后选宠（在满血满能替补与 `1 HP` 零能替补间正确换上） |

- `--tactics`：随主榜一起运行，结果写入报告第 8 节与 `tactics.json`；
- `--tactics-only`：仅跑战术考题（秒级出结果），适合训练中途快速体检检查点，产物保存为 `tactics.json` / `tactics.md`。

---

## 6. 常用命令（PowerShell 7 / 项目解释器）

```powershell
# 查看内置对手与池
env\python.exe -m backend.ai.benchmark --list-opponents

# 1) 首次为标准对手池生成缓存 + 交叉矩阵（后续增量加新候选零重跑历史边）
env\python.exe -m backend.ai.benchmark `
  --mode round_robin --pool v1_default --preset quick --workers 8 `
  --cache backend/engine/ai/log/bench_v1.sqlite `
  --out backend/engine/ai/log/bench_v1_pool_quick

# 2) 用缓存 + 池矩阵 + 候选间 H2H + 典型败局 + 战术考题做完整评测
env\python.exe -m backend.ai.benchmark `
  --mode gauntlet `
  --candidates base=checkpoints/spire_ppo_phase2_6m_strong/baseline.pt `
               best=checkpoints/spire_ppo_phase2_6m_strong/model_best.pt `
  --baseline base `
  --pool v1_default `
  --pool-matrix backend/engine/ai/log/bench_v1_pool_quick/pool_matrix.json `
  --include-cand-h2h --tactics --dump-losses 5 `
  --cache backend/engine/ai/log/bench_v1.sqlite `
  --preset quick --workers 8 `
  --out backend/engine/ai/log/bench_v1_spire_p2

# 3) 使用自定义 JSON 神经锚点池评测
env\python.exe -m backend.ai.benchmark `
  --mode gauntlet `
  --candidates new=checkpoints/spire_v3/model_best.pt `
  --pool-file configs/bench_pool_v2.json `
  --include-pool-matrix --cache backend/engine/ai/log/bench_v2.sqlite `
  --preset quick --workers 8 `
  --out backend/engine/ai/log/bench_v2_run

# 4) 训练中途秒级战术残局体检（不跑完整对局）
env\python.exe -m backend.ai.benchmark `
  --tactics-only `
  --candidates checkpoints/spire_ppo_phase2_6m_strong/model_best.pt rule_v2_plan
```

> 产物 `results.json` / `report.md` / `pool_matrix.json` / `losses.json` / `tactics.json` 及 SQLite 缓存建议放在被 `.gitignore` 忽略的 `backend/engine/ai/log/` 下，不入库。
