# 规格与数学契约 · `pet_rx_recall`

本文档定义 `pet_rx_recall` 七个独立领域子系统的数据契约、数学公式、数值容限、时间区间约定、状态传播链路与退化原因码表。

## 1. 模块依赖 DAG 与跨模块状态传播

模块依赖关系构成严格有向无环图（DAG），所有跨模块调用仅通过 `contracts.py` 或 `service.py` 公开门面衔接：

- `M2 diet_score_calibrator` → `M1 symptom_channel_recall.contracts`
- `M5 warehouse_lot_guard` → `M4 quarantine_region_gate.{contracts,service}`
- `M6 pet_offer_assembler` → `M1..M5.{contracts,service}`
- `M7 vet_recall_audit` → `M6 pet_offer_assembler.contracts`

跨模块持久化状态传播路径（SQLite WAL）：

1. `M3 vet_permit_checker` 将兽药批文与活跃版本指纹（`vet_permit_epochs.content_hash`）写入 SQLite WAL。
2. `M4 quarantine_region_gate` 校验区域层级无环后，将疫区限运清单与版本指纹（`quarantine_epochs.content_hash`）写入 SQLite WAL。
3. `M5 warehouse_lot_guard` 在校验仓批效期后，实时读取 M4 活跃疫区版本拦截疫区调出仓，并将配额计划写入 `warehouse_lot_allocations`。
4. `M6 pet_offer_assembler` 按以下复合键检索 `recall_offer_cache`：
   `K = SHA256(code_version, policy_hash, permit_epoch_hash, quarantine_epoch_hash, calibration_version_hash, query_signature)`
   当任一上游版本变更（含校准参数版本切换）导致 `K` 变化时，旧缓存自动失效（`INVALIDATED_RECOMPUTED`）并全链路重算。
5. `M8 calibration_version_gate` 管理校准参数版本的评审授权与活跃绑定，并按配货清单状态裁定切换波及范围；切换在单个 SQLite 事务内完成，中断即整体回滚（见第 6 节）。
6. `M7 vet_recall_audit` 校验候选守恒与配额一致，写入 `vet_audit_ledger` 并通过临时文件 + `fsync` + `os.replace` 执行原子 JSON 导出；同一处方重试评复按幂等键复用既有台账行。

## 2. 核心数学公式与数值容限

### 2.1 三路召回（M1）

- **病症 BM25 通道**：
  $$\text{BM25}(q, d) = \sum_{t \in q \cap d} \ln\left(1 + \frac{N - \text{df}(t) + 0.5}{\text{df}(t) + 0.5}\right) \cdot \frac{\text{tf}(t, d)(k_1 + 1)}{\text{tf}(t, d) + k_1 (1 - b + b \cdot |d|/\bar{L})}$$
  命中体重分档时乘以 `(1 + weight_tier_bonus)`。
- **营养配方语义通道**：目标营养素向量与处方粮营养向量的余弦相似度 `cos(u, v) ∈ [0, 1]`。
- **诊疗复购协同通道**：`log(1 + clinic_repurchase_count) * (1 + 0.35 * matched_symptoms)`。

### 2.2 分位数/RRF 融合与 IPS 纠偏（M2，）

- 通道内经验分位数映射 `q_c(i) = rank_asc(i) / n_c ∈ (0, 1]`，对任意正尺度变换 `s -> α·s (α > 0)` 严格不变。
- RRF 秩融合：`RRF(i) = (k + 1) * Σ_c w_c / (k + rank_c(i))`。
- 融合分与逆倾向纠偏：`fused(i) = ((1 - α) * RRF(i) + α * Q(i)) * IPS(pos_i)`，其中 `propensity(p) = max(p_min, p^(-γ))`，`IPS(p) = 1 + 0.18 * ln(1 + 1/propensity(p) - 1)`。

### 2.3 稳定 LogSumExp、温度缩放与能量 OOD 拒识（M2， / ）

- **移位 LogSumExp**：`LSE(z) = m + ln(Σ exp(z_i - m))`，`m = max(z)`；相对 80 位精度 `Decimal` 参考误差严格 `< 1e-6`，支持 `±500` 极端 Logits 无上溢/下溢。
- **温度缩放**：最小化验证集交叉熵 NLL 拟合标量 `T > 0`，输出校准概率 `softmax(z / T)`，使校准后 ECE 严格低于未校准基线。
- **能量 OOD 门限**：`E(z) = -T · LSE(z / T)`。若物种不在目录支持集、或病症词表覆盖率 `< ood_min_coverage`、或能量 `E(z) > ood_energy_threshold`，返回 `OOD_REJECTED` 并清空放行列表。

### 2.4 批文优先级与半开区间约定（M3， / ）

- 所有时间窗采用 UTC ISO-8601 半开区间 `[valid_from, valid_until)`，仅当 `valid_from <= eval_ts < valid_until` 视为有效。
- 同 SKU 两条批文区间重叠判据：`max(start_a, start_b) < min(end_a, end_b)`；相邻区间 `[t0, t1)` 与 `[t1, t2)` 不冲突。
- 显式规则优先级格表：`NATIONAL_REVOCATION(100) > EPIDEMIC_EMERGENCY_BAN(90) > PERMIT_EXPIRED(80) > WINDOW_OVERLAP_CONFLICT(75) > SPECIES_CONTRAINDICATION(70) > CONDITIONAL_VET_RX(40) > APPROVED_ACTIVE(10)`，同级按 `permit_id` 字典序决胜，结果与输入顺序无关。

### 2.5 最大余额法跨仓配额分配（M5，）

- 目标可分配量 `target = min(requested_units, Σ eligible_available)`。
- 先执行容量封顶注水（若某仓按权重份额超过自身可用库存，则先满额锁仓并重新分摊剩余量），再对未满仓执行最大余额法（按 `floor(share)` 分配基数，余量 `target - Σ floor` 按小数余额降序、同余数按 `depot_id` 升序逐一补 1），断言 `Σ allocated_units == target`。

## 3. 退化与拦截原因码表

| 阶段 | 状态/原因码 | 语义 |
|---|---|---|
| M1 召回评测 | `EMPTY_GROUND_TRUTH_AND_ZERO_HITS` | 无正例标注且召回为空，跳过除零计算 |
| M1 召回评测 | `ALL_NEGATIVE_BUCKET` | 全负样本桶，拒绝输出虚假 1.0 准确率 |
| M1 召回评测 | `ZERO_HITS` | 存在正例但无候选命中，指标归 0 并计空命中 |
| M2 校准门控 | `OOD_REJECTED` | 异宠/低覆盖率/高能量分布外查询拒识 |
| M3 批文核验 | `NATIONAL_REVOCATION` | 全国撤销批文强制停售 |
| M3 批文核验 | `WINDOW_OVERLAP_CONFLICT` | 同 SKU 批文生效窗交叉重叠拦截 |
| M3 批文核验 | `SPECIES_CONTRAINDICATION` | 批文适用物种与宠主查询物种冲突 |
| M3 批文核验 | `PERMIT_EXPIRED` / `NO_PERMIT_REGISTERED` | 批文过期或缺失无批文停售 |
| M5 仓批核验 | `NEAR_EXPIRY_BLOCKED` | 剩余效期低于安全阈值（默认 45 天） |
| M5 仓批核验 | `QUARANTINE_REGION_BLOCKED` | 发货仓或目的区命中活跃疫区检疫限运公告 |
| M6 缓存状态 | `CACHE_HIT` / `CACHE_MISS_COMPUTED` / `INVALIDATED_RECOMPUTED` | 版本键命中 / 首次计算 / 上游变更触发失效重算 |
| M6 配货清单 | `FROZEN_REPLAY` | 清单仓批已锁定/切换冻结，重试复评直接复用原版本判定，不重评分、不重占仓批 |
| M8 版本准入 | `UNAUTHORIZED_CALIBRATION_VERSION` / `PENDING_REVIEW` / `REVIEW_REJECTED` | 未经评审授权或已驳回的版本禁止参与线上评分与切换 |
| M8 切换处置 | `SUSPENDED_MANUAL_REVIEW` / `CANCELLED_CLAIMS_RELEASED` / `UNTOUCHED_DISPATCHED` / `UNTOUCHED_CURRENT` | 已锁仓未出库冻结待复核 / 仅预留未锁仓作废释放 / 已出库不回收 / 已绑定目标版本 |
| M8 切换状态 | `COMPLETED` / `SUSPENDED_PARTIAL` / `BASELINE_ACTIVATED` | 全部清单已裁定 / 存在冻结待复核清单 / 首次授权基线激活 |

## 6. 校准参数版本切换契约（M8）

- **准入**：版本注册即 `PENDING_REVIEW`；仅 `REVIEWED_AUTHORIZED` 版本可被 `scoring_version` 解析用于线上评分，`switch_version` 显式拒绝未授权版本（`UnauthorizedCalibrationVersionError`）。
- **切换波及范围**（按配货清单状态，同一处方不重复抢货）：
  - `LOT_LOCKED`（仓批已锁定未出库）→ `SUSPENDED`：保留原版本判定与仓批占用，转人工复核；既不整批作废重抢，也不让新版本判定覆盖旧单。
  - `RESERVED`（仅预留未锁仓）→ `CANCELLED`：释放 `warehouse_lot_claims`，由新版本仅对后续新单重算。
  - `DISPATCHED`（已出库）→ 原样保留：旧版放行的清单继续按原判定出库，新版本不影响已出库单据。
  - 已绑定目标版本的 `RESERVED` 清单 → 原样保留（`UNTOUCHED_CURRENT`）。
- **原子性**：整次切换（版本活跃位 + 全部清单处置 + 配额释放 + 切换事件）在单个 SQLite 事务内提交；任一步中断即回滚，保持原活跃版本与原清单状态，不出现半新半旧清单。
- **恢复**：`rollback_switch` 恢复前序活跃版本；冻结清单可通过 `resolve_suspended_list` 以 `RESTORE`（恢复原状态与原版本判定）或 `RELEASE`（作废并释放仓批）结案。
- **幂等**：同一 `query_signature + calibration_version_id` 复算复用同一 `offer_dispatch_list`，仓批占用不重复；M7 对账以 `(query_id, composite_version_hash, 版本哈希, 放行/拦截 SKU, 配额总量)` 为幂等键，重试不新增台账行。
