# 固定规则对手训练试验 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox syntax for tracking.

**Goal:** 实际运行一个有界实验，判断现有网络能否通过对固定 RuleAgentV2 的策略梯度训练提高对打得分。

**Architecture:** 新增独立训练入口，复用当前 22 动作编码器、网络和真实对局引擎。学习方直接按合法策略采样，对手使用默认 V2（plan_depth=1）；使用终局蒙特卡洛回报的 PPO 更新，不改现有自博弈/服务入口。每局新建规则实例，不把有内部状态的规则代理传入 MCTS。

**Tech Stack:** Python 3.12、PyTorch、NumPy、Windows spawn 进程池；本机 RTX 5060 Ti。

**Spec:** 本会话已授权的“现有模型起步 → 冻结当前规则对手 → 独立配对评估”；机制/配装遵守 `docs/README.md` 指向的现有契约。

## Global Constraints

- 生产代码仅在 backend；不修改引擎机制、默认服务模型、旧实验产物。
- 现有未跟踪 logs/、offline_epoch_compare/、offline_epoch_preflight.json 保留。
- 所有终端显式使用 pwsh，文件 UTF-8 No BOM；不自动提交或推送。
- 初始权重使用能严格加载的 checkpoints/rl_v5_w0/model_rl.pt；delivered/model_v1.pt 与当前 22 动作结构不兼容，不能静默补随机权重。
- 单局最多 150 回合；真实决胜奖励 ±1，未决/打满回合为 0；不使用 HP 代理胜负。超时使实验失败，不包装成输赢。
- 配对保留双方阵容，模型分别执 A/B；训练、开发集、最终测试的阵容种子和战斗种子分离。
- 先运行少量预实验测成本；计划最多 8 次更新、每次 64 局。开发集仅用于选权重，独立测试仅比较预选权重与起点。
- 预定“明显超过规则”标准：测试得分 ≥0.60 且按配对单元 bootstrap 的 95% 区间下界 >0.50；同时检查相对起点的配对提升。小样本结果只作 pilot，不外推其他阵容/规则。

## Review Focus

- A/B 视角、换宠/道具的合法动作、规则私有状态隔离。
- PPO 的旧策略概率、非法动作零概率、负 advantage 裁剪与有限梯度。
- 上限/超时不使用手写局面分冒充真实胜负。
- train/dev/test 不交叉，统计单元是两局配对，基线与候选对齐。
- 模型历史输入/结构严格兼容，失败保留可追溯产物，不晋升默认模型。

## Tasks

### 1. 实验入口与契约验证

Files: 新增 `backend/engine/ai/train_fixed_rule.py`、`backend/engine/ai/tests/test_fixed_rule.py`。

- [x] 写并运行失败测试：真实终局/截断、PPO 正负优势与 mask、A/B 编码、配对区间与差值、训练/测试划分。
- [x] 实现策略采样、默认 V2 对手、CPU 并行采样/GPU 更新、配置/逐局结果/独立 checkpoint 落盘。
- [x] 运行针对性测试与少量真实对局预实验；校正成本后冻结实际运行参数。

### 2. 执行与交付

- [x] 对起点做开发集评估，运行有界训练；按开发集选候选。
- [x] 用封存测试集比较起点和候选，保留逐局原始结果、配对统计、权重和配置。
- [x] 运行未绑定名检查、pytest -x --tb=short / pytest -q，独立审查新增训练代码（全套被既有 Rust 对拍失败阻断，非全绿）。
- [x] 将真实结果和限制记入 docs/训练实验-固定规则对手.md 并登记 docs/README.md；向用户报告结果及提交建议。

## Execution Ledger

- 2026-10-26：用户“你试试”授权执行；采用主代理实现、子代理只读探索/验证/审查。
- 起点兼容性：delivered/model_v1.pt 严格加载失败（缺首领形态编码、策略头/融合层形状不匹配）；rl_v5_w0/model_rl.pt 成功加载，1,702,327 参数、history=0。
- 实施前未绑定名扫描 0 项；全量 pytest 已启动，结果待回收。
- 审查修复：规则规划遗留 FixedAgent 引用，新增局部 FrozenRuleAgent 包装以在真实换宠前恢复代理；真实规划回归测试 RED→GREEN。早期 smoke 不作有效实验。
- 审查修复：少于 128 测试配对只能标记 diagnostic_small_sample，不能通过强度门禁；采样使用带父进程 deadline 的 Pool，异常时终止任务。
- 全量基线：pytest -q 遇 GBK 捕获解码错误；禁捕获重跑 286 passed 后遇既有 Rust weight_diff 条件对拍失败。本实验实际使用 Python VM 条件执行，未修改 Rust。
- 修复后预实验成功：4 局训练、152 决策、3 次优化更新；开发集持平，4 局测试仅诊断。全流程 250.8 秒。CPU 单次推理约 56.9 ms，GPU 约 8.5 ms；规则内部规划也占显著成本。
- Ruling：基于预实验成本，将主 pilot 固定为最多 4×24 局训练、8 开发配对、32 最终测试配对、1 epoch、8 CPU workers、900 秒训练软预算（不含最终测试）；这是探索性试验，不宣称已达到正式强度标准。保持 6v6、150 回合与默认规则规划。
- 已完成 4 轮、96 局、3252 个决策；开发集各轮均 5 胜 1 平 10 负，与起点相同。按预设选择保留 baseline。
- Ruling：在打开测试得分前固定最后一轮为额外诊断对照，保留原 baseline 选模决定，不以测试结果选择轮次。
- 评估中止定位到眩晕 state_skip / 全零 mask：仅在该状态消耗引擎回合并跳过策略样本，A/B 测试 RED→GREEN。新增恢复脚本重新评估冻结权重，原训练记录不重写。
- Ruling：恢复评估又遇墙钟 180 秒超时，放宽到 600 秒，不改变 150 回合上限、种子、阵容或权重。所有封存对局完整重跑，不删异常/慢局。
- 终评完成，恢复命令退出码 0：baseline 18胜3平43负（30.46875%），最后一轮18胜4平42负（31.25%）；配对差 +0.78125pt，95% CI [-7.03125,+8.59375]pt。没有确认收益，不晋升模型。
- 针对性测试 25 项通过（14项新增入口+11项现有合法性），未绑定名0项；Rust原生条件对拍失败已独立复现。最终训练/评估结果与源码均待用户决定是否提交，不自动提交。
