# Lambda Provisioned Concurrency 正常版本切换实验报告

**实验日期：** 2026-03-16
**实验目的：** 观察将 Alias 从一个 PC 健康的版本（Version 2）切换到另一个 init 同样正常的版本（Version 4）时，`RoutingConfig` 和 PC 状态的完整变化过程，与"卡住"场景（Version 3）形成对比。

---

## 实验环境

| 配置项 | 值 |
|--------|-----|
| Region | `ap-northeast-2`（首尔） |
| 函数名 | `pc-test-func` |
| Alias | `live` |
| 切换前版本 | Version 2（HANG_INIT=false，PC READY） |
| 切换目标版本 | Version 4（HANG_INIT=false，init 正常） |
| 轮询间隔 | 约 5 秒 |

---

## 实验步骤

### Step 1：确认切换前基准状态

| 项目 | 值 |
|------|-----|
| Alias FunctionVersion | 2 |
| RoutingConfig | null |
| PC Status | READY |
| PC Allocated | 1 |

---

### Step 2：发布 Version 4

```bash
# 确保 $LATEST 携带 HANG_INIT=false
aws lambda update-function-configuration \
  --function-name pc-test-func \
  --environment "Variables={FAIL_INIT=false,HANG_INIT=false}"

aws lambda publish-version \
  --function-name pc-test-func \
  --description "V4 - normal init (no hang)"
```

**结果：** 成功发布为 **Version 4**。

---

### Step 3：将 Alias 切换到 Version 4

```bash
aws lambda update-alias \
  --function-name pc-test-func \
  --name live \
  --function-version 4
```

**切换时间：** 20:11:01

**命令返回值（瞬间）：**
```json
{ "FunctionVersion": "4", "RoutingConfig": null }
```

> 注意：命令返回的 `RoutingConfig: null` 是瞬态，并非最终状态——第一次 Poll 时已变为有值。

---

### Step 4：切换后综合轮询

**轮询间隔约 5 秒，观察 PC 状态、RoutingConfig、函数调用三项指标。**

| Poll | 距切换 | PC Status | Allocated | RoutingConfig |
|------|--------|-----------|-----------|---------------|
| 1 | ~+5s | IN_PROGRESS | 0 | `{"2": 1.0}` |
| 2 | ~+10s | IN_PROGRESS | 0 | `{"2": 1.0}` |
| 3 | ~+15s | IN_PROGRESS | **1** | `{"2": 0.0}` ← 权重归零 |
| 4 | ~+20s | **READY** | 1 | **null** ← 清空 |
| 5~15 | +25s～ | READY | 1 | null |

**整个过渡过程约 20 秒完成。**

---

## 关键现象详解

### RoutingConfig 的四阶段变化

```
切换命令执行瞬间  →  Poll 1~2       →  Poll 3             →  Poll 4+
null（瞬态）       {"2": 1.0}       {"2": 0.0}            null
                  旧版本承接100%流量  Allocated已达到1     PC READY，路由清空
                  新版本PC初始化中   新版本PC即将就绪
```

**Lambda 在正常切换场景下的 RoutingConfig 状态机：**

1. **`null`（瞬态）**：`update-alias` 命令刚返回时短暂出现，Lambda 内部尚未完成路由设置
2. **`{"旧版本": 1.0}`**：Lambda 自动写入，旧版本承接 100% 流量，新版本 PC 初始化中（IN_PROGRESS）
3. **`{"旧版本": 0.0}`**：新版本 PC 的 Allocated 已达到 Requested 数量，正在从旧版本平滑切流，权重降为 0
4. **`null`**：新版本 PC 完全 READY，旧版本路由清空，切换完成

### PC 状态变化

| 阶段 | PC Status | Allocated | 含义 |
|------|-----------|-----------|------|
| 切换前 | READY | 1 | Version 2 的 PC 正常 |
| Poll 1~2 | IN_PROGRESS | 0 | Version 4 PC 初始化中 |
| Poll 3 | IN_PROGRESS | **1** | 初始化完成，等待状态确认 |
| Poll 4+ | **READY** | 1 | Version 4 PC 就绪 |

---

### 切换完成后的函数调用验证

PC 变为 READY 后连续调用 3 次：

| Invoke | StatusCode | ExecutedVersion | 有无 INIT_REPORT | Duration |
|--------|-----------|-----------------|-----------------|----------|
| 1 | 200 | **4** | 无 | 5.95 ms |
| 2 | 200 | **4** | 无 | 9.71 ms |
| 3 | 200 | **4** | 无 | 1.40 ms |

- `ExecutedVersion: 4`：流量已完全切换到 Version 4
- 无 `INIT_REPORT`：PC 预热容器被直接复用，无冷启动

---

## 与"PC 卡住"场景的对比

| 维度 | 正常切换（V2 → V4） | 卡住场景（V2 → V3/HANG_INIT） |
|------|-------------------|-------------------------------|
| RoutingConfig `{"旧版本": 1.0}` 持续时长 | ~10 秒 | 永久（PC 永不 READY） |
| `{"旧版本": 0.0}` 阶段 | 存在（~5秒过渡） | **不存在**（Allocated 永远为 0） |
| PC 从 IN_PROGRESS 到 READY | ~20 秒 | **永不发生** |
| RoutingConfig 最终归 null | ✅ ~20 秒后自动清空 | ❌ 永久保持 `{"旧": 1.0}` |
| 流量切换到新版本 | ✅ ~20 秒后自动完成 | ❌ 流量始终留在旧版本 |
| 服务连续性 | ✅ 全程无中断 | ✅ 全程无中断（但新版本无法承接） |

---

## 实验结论

1. **正常切换下，RoutingConfig 经历四个阶段**，约 20 秒内自动完成从旧版本到新版本的流量迁移，全程对用户无感知。

2. **`{"旧版本": 0.0}` 是一个关键的过渡信号**：出现此状态意味着新版本 PC 的 Allocated 已达到目标值，Lambda 正在完成最后的流量切换。这个状态在卡住场景中**永远不会出现**（因为 Allocated 始终为 0），可以作为"切换是否正在正常推进"的判断依据。

3. **RoutingConfig 的存在与否可以作为切换健康度的指标**：
   - `null` → 切换已完成（或尚未开始）
   - `{"ver": 1.0}` → 新版本 PC 还在初始化
   - `{"ver": 0.0}` → 新版本 PC 即将就绪，正在切流
   - 长时间停留在 `{"ver": 1.0}` 且 Allocated=0 → 新版本 PC 初始化异常，应考虑回滚
