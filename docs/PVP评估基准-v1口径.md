# PVP Benchmark V1 口径（异构对手池 + 分层套件 + 纳什评分）

> 实现位置：`backend/ai/benchmark/`（CLI 入口 `python -m backend.ai.benchmark`），单测 `backend/ai/tests/test_benchmark_v1.py`。
> 起因：单纯自博弈容易陷入“换血赛”退化均衡、掩盖非传递博弈（应对三角 / 换人先读）短板，而离线 `top-1` / loss 又与真实棋力脱节。

---

## 0. 核心铁律：胜负唯一标准（Outcome-Only Scoring）

1. **只看输赢，不给风格打分**：所有主分（`pool_nash_score` / `nash_score` / `mean_score` / `worst_case_score` / `elo`）**100% 由真实对局胜负决定**（真实胜负 1.0 / 0.0，平局与回合上限默认计 0.5；超时局单列记账，所属半对从主配对分中剔除）。
2. **“只按最高伤害键”是一等公民基线**：内置 `max_damage` 放进默认对手池。如果纯猛攻在面对防御反制、轮转、专精体系和在线读牌反制时依然能赢，Benchmark 会如实给它高分与高 Nash 权重，绝不因“攻防比例不像人类”人为扣分。
3. **行为画像严格零权重（`scoring_weight = 0.0`）**：报告第 6 节的动作分布（`Atk% / Def% / Sta% / Sw% / Gath% / CounterSkill% / NoopGath%`）只作只读诊断，用于解释“靠什么赢、输在哪里”。

---

## 1. 异构对手池（V1 Frozen Pools）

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

内置池预设：
- `v1_fast`（4 个全 0-sim 对手）：`max_damage`, `rule_v2_greedy`, `style_ev_switch`, `style_adaptive_counter`
- `v1_default`（7 个主力异构对手）：`max_damage`, `rule_v2_greedy`, `rule_v2_plan`, `rule_v3_tactic`, `style_turtle_counter`, `style_adaptive_counter`, `team_expert`
- `v1_full`（8 个全部内置对手）

候选与额外对手均支持**自动识别检查点类型**：
- `checkpoints/.../model_best.pt`（自动识别 `SpireBattleNet` 或 `ModularBattleNet`）
- 别名与参数覆盖：`alias=spire:path.pt;stochastic=false`、`alias=az:path.pt`、`alias=az_mcts:path.pt;sims=64;leaf_value_weight=0.0`

---

## 2. 分层确定性套件（Suites）

每个配对均执行 **A/B 互换两局**（复用同一阵容、道具与逐局种子，道具每局 `deepcopy`），以**整对均值**作为最小独立统计单元（4096 次 Pair Bootstrap 95% CI + 保守 Hoeffding 95% CI）：

| 套件 | 口径 | 测什么 |
|---|---|---|
| `meta_asymmetric` | 非留出 Meta 队跨体系非对称对位 | 主流体系实战与专精专家对位 |
| `meta_holdout` | 固定留出最后 8 支 Meta 队（默认索引 33–40）跨队对位 | 跨体系泛化（防训练集过拟合） |
| `meta_mirror` | 镜像 Meta 队对位 | 剥离阵容克制方差，测纯决策与资源操作 |
| `ood_random` | 纯随机池 + 非最优抽样配装（`meta_frac=0, optimal_frac=0`） | OOD 鲁棒性（防背板） |

规模预设（`--preset`）：`smoke`（2 对/套 = 16 局/对决）、`quick`（8 对/套 = 64 局/对决）、`standard`（16 对/套 = 128 局/对决）、`full`（32 对/套 = 256 局/对决）。

---

## 3. 评分指标与非传递博弈聚合

- **Mean WR**：对池内各对手配对胜率的等权均值。
- **Worst-Case (Nemesis)**：池内最低胜率及对应克星对手（一眼暴露短板）。
- **Pool Nash WR（Gauntlet 模式，需 `--include-pool-matrix` 或 `--pool-matrix`）**：先对冻结对手池求对称零和纳什均衡权重 $p^*_{\text{pool}}$，再算候选对 $p^*_{\text{pool}}$ 的期望胜率。**优势**：① 跨运行严格可比，不受同批评估哪些其他候选影响；② 池内堆砌重复弱对手不会被权重放大（弱克隆权重自动趋近 0）。
- **Nash WR / Nash Wt / Max Exploitability / Elo**：在完整交叉矩阵上通过 Optimistic MWU 求解近似对称纳什均衡与正则化 Bradley-Terry Elo。
- **Δ vs Base（`--baseline`）**：逐对核对 `(suite, pair_id, side, lineup_hash, battle_seed)` 严格对齐后，输出同阵容配对差值与 95% Bootstrap CI。

---

## 4. 常用命令（PowerShell 7 / 项目解释器）

```powershell
# 查看内置对手与池
env\python.exe -m backend.ai.benchmark --list-opponents

# 1) 首次为标准对手池生成并缓存交叉矩阵（后续每次评测直接复用，免重算池内对局）
env\python.exe -m backend.ai.benchmark `
  --mode round_robin --pool v1_default --preset quick --workers 8 `
  --out backend/engine/ai/log/bench_v1_pool_quick

# 2) 用缓存好的池矩阵评估 Spire/AZ 检查点（自动得 Pool Nash WR + Worst-Case + Δ vs Base）
env\python.exe -m backend.ai.benchmark `
  --mode gauntlet `
  --candidates base=checkpoints/spire_ppo_phase2_6m_strong/baseline.pt `
               best=checkpoints/spire_ppo_phase2_6m_strong/model_best.pt `
  --baseline base `
  --pool v1_default `
  --pool-matrix backend/engine/ai/log/bench_v1_pool_quick/pool_matrix.json `
  --preset quick --workers 8 `
  --out backend/engine/ai/log/bench_v1_spire_p2

# 3) 多版本 + 规则池全循环锦标赛
env\python.exe -m backend.ai.benchmark `
  --mode round_robin `
  --candidates p1=checkpoints/spire_ppo_phase1_mixed_tiered/model_best.pt `
               p2=checkpoints/spire_ppo_phase2_6m_strong/model_best.pt `
  --pool v1_fast --preset quick --workers 8 `
  --out backend/engine/ai/log/bench_v1_rr
```

> 产物 `results.json` / `report.md` / `pool_matrix.json` 放在被 `.gitignore` 忽略的 `backend/engine/ai/log/` 下，不入库。
