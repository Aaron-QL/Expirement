# Lambda Provisioned Concurrency 回滚验证实验报告

**实验日期：** 2026-03-16
**实验目的：** 验证当 Alias 绑定 PC 时，将 Alias 从"初始化卡住"的 V2 回滚到 V1 后，PC 能否迅速恢复 READY 状态，从而恢复正常流量。

---

## 实验场景

V1 正常运行且 PC 健康 → 将 Alias 切换到 V2（V2 的 PC init 阶段执行 `time.sleep(900)`，永远不会变 READY）→ 验证可以快速回滚 Alias 到 V1 使流量恢复正常。

---

## AWS 环境配置

| 配置项 | 值 |
|--------|-----|
| Region | `ap-northeast-2`（首尔） |
| 函数名 | `pc-test-func` |
| Runtime | Python 3.12 |
| Timeout | 900 秒 |
| Alias | `live` |
| IAM Role | `arn:aws:iam::260461238834:role/lambda-pc-test-role` |
| V1 版本号 | Version 2（HANG_INIT=false，init 正常） |
| V2 版本号 | Version 3（HANG_INIT=true，init 阻塞 900 秒） |

---

## 实验步骤与执行效果

### Step 1：修改 lambda_function.py，新增 HANG_INIT 支持

在原有 `FAIL_INIT` 逻辑基础上，新增 `HANG_INIT` 环境变量支持：

```python
import os
import time

if os.environ.get('FAIL_INIT', 'false').lower() == 'true':
    raise Exception("Intentional init failure for PC testing")

if os.environ.get('HANG_INIT', 'false').lower() == 'true':
    time.sleep(900)  # 阻塞 init 阶段 15 分钟

def handler(event, context):
    return {"statusCode": 200, "body": "OK"}
```

**两种模式区别：**
- `FAIL_INIT=true`：init 阶段立即抛异常，PC 迅速变 `FAILED`
- `HANG_INIT=true`：init 阶段阻塞 900 秒，PC 持续处于 `IN_PROGRESS`（"卡住"效果）

**执行效果：** 文件修改成功，重新打包为 `function.zip`（454 字节）。

---

### Step 2：更新函数代码与配置

```bash
aws lambda update-function-code --function-name pc-test-func --zip-file fileb://function.zip
aws lambda update-function-configuration --function-name pc-test-func --timeout 900 \
  --environment "Variables={FAIL_INIT=false,HANG_INIT=false}"
```

**执行效果：**
- 函数代码更新成功
- Timeout 从默认 3 秒更新为 900 秒（必须 ≥ 900 秒，否则 Lambda 会在 init 卡住前提前 kill 掉执行，导致 PC 变 FAILED 而非 IN_PROGRESS）
- 环境变量设置为正常模式（两者均为 false）

---

### Step 3：发布 V1

```bash
aws lambda publish-version --function-name pc-test-func --description "V1 - normal init"
```

**执行效果：** 成功发布为 **Version 2**（后文统称 V1）。

---

### Step 4：创建 Alias 并配置 PC

```bash
aws lambda create-alias --function-name pc-test-func --name live --function-version 2

aws lambda put-provisioned-concurrency-config \
  --function-name pc-test-func --qualifier live --provisioned-concurrent-executions 1
```

**执行效果：**
- Alias `live` 创建成功，指向 Version 2
- PC 开始初始化，约 60 秒后变为 READY：

```json
{ "Status": "READY", "Allocated": 1 }
```

**✅ 验证点 1 通过：V1 PC 状态为 READY**

---

### Step 5：更新环境变量为 HANG_INIT=true，发布 V2

```bash
aws lambda update-function-configuration \
  --function-name pc-test-func \
  --environment "Variables={FAIL_INIT=false,HANG_INIT=true}"

aws lambda publish-version --function-name pc-test-func --description "V2 - hanging init"
```

**执行效果：** 成功发布为 **Version 3**（后文统称 V2），`HANG_INIT=true` 被快照进版本，永久携带。

---

### Step 6：将 Alias 切换到 V2，触发 PC 卡住

```bash
aws lambda update-alias --function-name pc-test-func --name live --function-version 3
```

**切换时间：** 19:50:54

#### PC 状态轮询（切换后，间隔约 20 秒，共观察 ~141 秒）

| Poll | 距切换时间 | PC Status | Allocated | Requested |
|------|-----------|-----------|-----------|-----------|
| 1 | +0s | IN_PROGRESS | 0 | 1 |
| 2 | +20s | IN_PROGRESS | 0 | 1 |
| 3 | +40s | IN_PROGRESS | 0 | 1 |
| 4 | +60s | IN_PROGRESS | 0 | 1 |
| 5 | +80s | IN_PROGRESS | 0 | 1 |
| 6 | +100s | IN_PROGRESS | 0 | 1 |
| 7 | +121s | IN_PROGRESS | 0 | 1 |
| 8 | +141s | IN_PROGRESS | 0 | 1 |

#### Alias RoutingConfig（8 次轮询结果完全一致）

```json
{
  "FunctionVersion": "3",
  "RoutingConfig": {
    "AdditionalVersionWeights": {
      "2": 1.0
    }
  }
}
```

**关键发现：** Lambda 在将 Alias 主版本切换到 V2（Version 3）的同时，**自动**将旧版本 V1（Version 2）以权重 `1.0` 写入 `AdditionalVersionWeights`。这意味着在 V2 的 PC 完成初始化之前，**100% 的流量仍被路由到 V1**。这是 Lambda 的平台保护机制，用于保障发布期间的服务连续性。

#### 函数调用结果（8 次调用全部成功）

| Poll | StatusCode | ExecutedVersion | 有无 INIT_REPORT |
|------|-----------|-----------------|-----------------|
| 1~8 | 200 | 2（V1） | 无（PC 容器复用） |

**日志示例（Poll 1）：**
```
START RequestId: fe2aed08... Version: 2
END RequestId: fe2aed08...
REPORT ... Duration: 15.31 ms  Billed Duration: 16 ms  Memory Size: 128 MB
```

- 无 `INIT_REPORT`：每次调用都命中 V1 的 PC 预热容器，无冷启动
- `ExecutedVersion` 始终为 `2`（V1）：证实 RoutingConfig 中的权重配置真实生效，流量未落到 V2

**✅ 验证点 2 通过：V2 PC 持续 IN_PROGRESS 且不影响服务，流量全部由 V1 承接**

---

### Step 7：回滚 Alias 到 V1

**注意事项：** 直接执行 `update-alias --function-version 2` 会报错：

```
InvalidParameterValueException: Function version 2 is already included in routing configuration.
```

原因：V1（Version 2）已存在于 `AdditionalVersionWeights` 中，不能同时作为主版本。必须在回滚时显式清除 RoutingConfig：

```bash
aws lambda update-alias \
  --function-name pc-test-func \
  --name live \
  --function-version 2 \
  --routing-config "AdditionalVersionWeights={}"
```

**回滚时间：** 19:55:07

#### 回滚后第 1 次 Poll（命令执行完毕后立即检查）

**PC 状态：**
```json
{ "Status": "READY", "Allocated": 1, "Requested": 1 }
```

**Alias RoutingConfig：**
```json
{ "FunctionVersion": "2", "RoutingConfig": null }
```

**函数调用结果：**
```
START RequestId: 0936e038... Version: 2
END RequestId: 0936e038...
REPORT ... Duration: 1.70 ms  Billed Duration: 2 ms  Memory Size: 128 MB
```

| 项目 | 回滚前（指向V2） | 回滚后（第1次Poll） |
|------|----------------|-------------------|
| Alias FunctionVersion | 3（V2） | 2（V1） |
| RoutingConfig | `{"2": 1.0}` | null（清空） |
| PC Status | IN_PROGRESS | **READY** |
| PC Allocated | 0 | **1** |
| 函数调用 ExecutedVersion | 2（经RoutingConfig路由） | 2（直接由PC承接） |
| Duration | ~15ms | **1.70ms**（PC容器复用，极低延迟） |

**✅ 验证点 3 通过：回滚命令执行后第一次 Poll 即为 READY，恢复时间 < 几秒**

---

## 实验结论

| 验证点 | 预期结果 | 实际结果 | 状态 |
|--------|----------|----------|------|
| V1 配置 PC 后 | `READY` | `READY`（约 60 秒） | ✅ |
| 切换到 V2 后 PC 状态 | `IN_PROGRESS`（持续卡住） | `IN_PROGRESS`（持续 141 秒，未变化） | ✅ |
| 切换到 V2 后 RoutingConfig | — | `{"2": 1.0}`（Lambda 自动写入） | 🔍 新发现 |
| 切换到 V2 期间函数是否可服务 | 预期可 | **全程可用**，8 次调用 100% 成功，ExecutedVersion=2 | ✅ |
| 回滚到 V1 后 PC 状态 | `READY`（迅速） | `READY`（第 1 次 Poll 即恢复，< 几秒） | ✅ |
| 回滚后 RoutingConfig | — | `null`（清空） | ✅ |
| 回滚后函数是否可服务 | 预期可 | **立即可用**，Duration 1.70ms，PC 容器复用 | ✅ |

---

## 核心机制揭示

### Lambda 的自动流量保护机制

当 Alias 的主版本从 V1 切换到 V2 时，**Lambda 自动执行以下操作**：

1. 将新版本（V2）设为 Alias 的 `FunctionVersion`（名义主版本）
2. 将旧版本（V1）以权重 `1.0` 写入 `RoutingConfig.AdditionalVersionWeights`
3. 在 V2 的 PC 初始化完成（READY）之前，**100% 流量仍路由到 V1**
4. V2 PC READY 后，Lambda 才会将流量切到 V2，并清除 RoutingConfig

这意味着：**在 PC 初始化阶段（无论正常还是卡住），现有服务完全不受影响。**

### 回滚本质

回滚操作（`update-alias --function-version 2 --routing-config "AdditionalVersionWeights={}"`)做了两件事：

1. 将主版本改回 V1，并显式清除 RoutingConfig（否则报冲突错误）
2. Lambda 检测到 V1 的 PC 容器仍然存在且健康，**直接复用，无需重新初始化**

这就是为什么 PC 状态在回滚后**立即**变为 READY，而非重新经历初始化过程。

---

## 关键经验

1. **Lambda 切换 Alias 时自动保护流量**：旧版本会被写入 `AdditionalVersionWeights: 1.0`，在新版 PC 就绪前承接 100% 请求，业务零中断。

2. **回滚时必须清除 RoutingConfig**：旧版本已在 `AdditionalVersionWeights` 中，再将其设为主版本会冲突报错。必须加 `--routing-config "AdditionalVersionWeights={}"` 同时清除。

3. **回滚后 PC 立即 READY，因为容器未被销毁**：回滚到 V1 时 Lambda 直接复用已有的 V1 PC 容器，无需重走初始化流程，恢复速度极快（< 几秒）。

4. **`RoutingConfig` 与 PC 状态是两个独立维度**：`RoutingConfig` 控制流量路由，`get-provisioned-concurrency-config` 反映 PC 初始化状态，两者分开查询，含义不同。

5. **函数 Timeout 必须 ≥ HANG_INIT 时长**：若 Timeout 不足，Lambda 会在 init 超时时将 PC 变为 FAILED 而非 IN_PROGRESS，无法模拟"卡住"场景。
