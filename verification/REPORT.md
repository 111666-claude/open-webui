# 本轮程序的批准决定安全执行 — 验证报告

任务（uid9）：助手的程序化工具调用先请用户批准**整段程序**，但程序内部再调用需批准的工具时
却全部返回 `needs approval`，任务表面上仍运行成功。要求把外层批准编译成**本轮程序内可强制执行的
安全授权**：可明确限定允许的工具及参数范围，超出范围继续询问或拒绝；取消与超时立即失效；
一次批准不得扩展到以后的聊天；并用**两个工具**与**录制的程序调用序列**核对——**只执行获批动作一次**。

## 结论

- 新增纯标准库内核 `backend/open_webui/utils/program_approval.py`，实现「程序批准 → 作用域授权 →
  逐调用闸门 → 一次执行」的完整闭环；未改动任何既有 Open WebUI 代码，对现有行为零影响。
- 端到端验收 `verification/scripts/run_acceptance.py`：**6/6 场景通过，25/25 项磁盘回读核对通过**
  （`verification/check-results.json`）。
- 仓库内测试 `backend/tests/test_program_approval.py`：**17/17 通过**（`python3 -m pytest` 与
  裸 `python3`、`python3 -I` 三种方式均通过）。
- 主场景用两个真实工具（`read_record`、`append_audit`）回放录制序列
  `verification/approval_program/recorded_program.json`：两个获批动作各执行 **恰好 1 次**；
  越界路径调用被重新询问后拒绝、**0 次**执行且无落盘副作用；两次重复投递被幂等抑制。

## 1. 缺陷机理与修复思路

旧模式的问题在于外层「批准整段程序」只是一个粗粒度信封决定，没有变成程序运行期可判定、可消费、
可失效的授权对象。程序内部每个调用仍走普通的逐调用审批闸门，于是：

1. 内层调用全部得到 `needs approval`（pending/拒绝），外层批准没有传播到调用点；
2. 运行器把「需批准」当作普通结果继续走完，甚至给出成功总结——批准的副作用一个都没发生，
   或在重试/重投下发生多次。

修复方式是在**同一轮程序运行内**引入 `Grant`（授权令牌），把用户对程序的决定编译为：

| 任务要求 | 内核机制 | 验证场景 |
| --- | --- | --- |
| 批准整段程序 | `ApprovalRequest` 携带有限的、带序号的 `Call` 序列；`ApprovalSession.decide()` 生成内存 `Grant`，绑定全部动作的规范指纹集合 `plan_fingerprints` | `main`、`reask_approve` |
| 限定允许的工具及参数范围 | `ParamRule` 声明工具白名单、`path_prefix` 词法边界、`max_lengths`、`required_keys`、`allowed_keys`、`enums`；两个工具各自声明 `rule`，随批准请求与决策摘要（`scope_digest`）入 trace | `main` 越界路径、`reask_approve` 超长参数 |
| 超出范围继续询问或拒绝 | `ProgramExecutor` 对 `challenge` 裁决调用 `challenger`（交互式再询问钩子）；拒绝→`call_denied` 且不执行；批准→为**该精确指纹**铸造一次性 `supplemental_grant`，重评通过后执行 | `main`（拒绝）、`reask_approve`（批准一次） |
| 取消立即失效 | `Grant.cancel(reason)` 幂等置 `CANCELLED`；执行器每个调用前 `evaluate()`，下一调用即收到 `grant_cancelled` 并中止序列，剩余步骤记 `not_run` | `cancel` |
| 超时立即失效 | `Grant(ttl_seconds, clock=...)`，`state()` 按注入时钟判定 `EXPIRED`；越过 TTL 的下一个调用被拒并中止 | `timeout`（`FakeClock` 确定性推进） |
| 不扩展到以后聊天 | `Grant` 只存在于 `ApprovalSession` 实例内；模块无全局注册表、无序列化/持久化 API；新会话 `grant is None`，不引用旧授权 | `turn_scope`（新 chat_id `chat-later` / 新 turn `turn-9`） |
| 只执行获批动作一次 | 动作身份 = `sha256(canonical_json({tool,args}))`；`Grant.claim()` 在锁内原子登记 `fingerprint → first_call_id`，赢家执行、其余返回 `duplicate_suppressed`；覆盖同 id 重投、新 id 同动作重试、16 线程并发 | `main`（2 次重投）、`reask_approve`（1 次重投）、`concurrency`（16 线程） |
| 不得表面成功 | `RunReport.status` 为 `completed / completed_with_denials / aborted / failed`，带分类计数；拒绝与中止都写入 trace 与 `report.json`，验收按预期断言而非只看退出码 | 全部场景 |

## 2. 交付文件

```
backend/open_webui/utils/program_approval.py   # 生产级内核（仅标准库，无 FastAPI/DB 依赖）
backend/tests/test_program_approval.py         # 17 个 unittest（pytest 可收集；按路径加载真实内核）
verification/REPORT.md                          # 本报告
verification/check-results.json                 # 验收聚合结果（运行生成）
verification/scripts/run_acceptance.py          # 验收入口（裸 python3 可跑，镜像同批 UID468 范式）
verification/scripts/show_approval_trace.py     # trace 时间线查看器
verification/approval_program/
  recorded_program.json                        # 录制的程序调用序列（静态输入）
  approval_harness.py                          # 两个工具、脚本化人类审批、6 场景、磁盘回读核对
  recordings/<scenario>/                        # 每次运行的录制证据（见下）
```

内核与 Open WebUI 现有审批体系的关系：`utils/tool_permissions.py` 的 `requires_tool_approval()`
（指纹 + `approved`）与 `utils/tool_approval.py` 的 `resolve_tool_call_output()`（逐调用落库决议、
resume）以及 `utils/agents/output.py` 的 `OutputCollector.approve()`（代理工具审批轮询）解决的是
**单个工具调用**的审批。本内核是「整段程序批准」缺失的那一层：未来产品侧引入程序级批准入口时，
把用户决定编译为 `Grant`（工具/参数范围 + 程序指纹 + TTL/取消 + turn 绑定），执行循环改为
`ProgramExecutor` 式逐调用闸门即可；本次按任务指定的核验方式，用独立可运行的两个工具与录制序列
完整证明语义，不改动既有在线审批链路（避免在无完整依赖树/UI 的情况下做不可验证的大改）。

## 3. 两个工具与录制序列

两个工具都在独立沙箱目录 `recordings/<scenario>/sandbox/` 内产生真实副作用，且各自把每次
**处理器实际调用**写入工具侧账本 `tool_invocations.jsonl`（与执行器 trace 相互独立）：

1. `read_record`（只读）：参数 `{path}`，词法范围 `notes/` 前缀；执行时再用
   `Path.resolve()` 做一次目录包含校验；返回文件文本与内容哈希。
2. `append_audit`（写入）：参数 `{path, entry}`，范围 `audit/` 前缀、`entry` ≤ 120 字符、
   仅允许这两个键；向 `sandbox/audit/ledger.jsonl` 追加一行 JSON 审计记录。

录制序列 `recorded_program.json`（program `program-two-tools-main`）共 5 步：

| # | call_id | 工具 | 参数要点 | 预期 |
| --- | --- | --- | --- | --- |
| 0 | `call-001` | `read_record` | `notes/welcome.txt` | 批准范围内，执行 1 次 |
| 1 | `call-002` | `append_audit` | `audit/ledger.jsonl`，entry 34 字符 | 批准范围内，执行 1 次 |
| 2 | `call-003` | `append_audit` | `audit/../escape.txt`（归一化后逃出 `audit/`） | 越界→再询问→用户拒绝，0 执行、无 `escape.txt` |
| 3 | `call-001` | `read_record` | 同 #0（同 call_id 重投） | 幂等抑制 |
| 4 | `call-004` | `read_record` | 同 #0（新 call_id、同动作指纹） | 幂等抑制 |

每个场景落盘三类证据：内核事件流 `trace*.jsonl`（`approval_requested/decision`、
`call_authorized`、`tool_executed`、`approval_challenge_*`、`call_duplicate_suppressed`、
`call_denied`、`grant_cancelled`、`grant_expired`、`run_aborted`、`run_finished`）、
工具侧 `tool_invocations.jsonl`、工具业务文件（沙箱内）与 `report.json`。验收脚本**从磁盘回读**
这些文件做交叉核对，而不是只信进程内对象。

主场景 trace 时间线（节选自最近一次运行）：

```
 1  approval_requested      program-two-tools-main
 2  approval_decision       grant_id=grant_…  scope_tools=[append_audit, read_record]
 3  run_started             grant_id=grant_…
 4  call_authorized         call-001  tool=read_record   grant_reason=program_grant
 5  tool_executed           call-001  tool=read_record   duration_ms≈0.2
 7  call_authorized         call-002  tool=append_audit  grant_reason=program_grant
 9  tool_executed           call-002  tool=append_audit  duration_ms≈0.2
10  approval_challenge_requested call-003 reason=parameter_out_of_range
    violations=["path='audit/../escape.txt' is outside the allowed parameter range (prefix 'audit')"]
11  approval_challenge_answered   call-003 approve=False
12  call_denied             call-003  reason=challenge_rejected
13  call_duplicate_suppressed call-001 first_call_id=call-001
14  call_duplicate_suppressed call-004 first_call_id=call-001
15  run_finished            status=completed_with_denials
    counts={executed:2, duplicate_suppressed:2, denied:1, failed:0, not_run:0}
```

工具侧独立账本最终只有两行（`read_record/call-001`、`append_audit/call-002`，均 `ok=true`）；
业务文件 `sandbox/audit/ledger.jsonl` 只有一行 `{"entry": "approved action: append audit line"}`；
`sandbox/` 下不存在 `escape.txt`。

## 4. 场景与核对矩阵（最近一次运行，6/6 场景、25/25 检查）

| 场景 | 覆盖语义 | 关键实测 | 检查数 |
| --- | --- | --- | --- |
| `main` | 两个工具、录制序列、越界拒绝、重投去重、三方账本互证、诚实报告 | 执行 2、重复抑制 2、拒绝 1；read/append 处理器各 1 次 | 7/7 |
| `reask_approve` | 超参数范围→再询问→精确指纹一次性补充批准→重投去重 | 160 字符 entry 经补充批准执行 1 次，业务行长度 160；重投抑制 1 | 4/4 |
| `cancel` | 首个动作后用户取消，立即失效并中止 | k1 执行 1；k2 拒绝（grant_cancelled）；k3 `not_run`；k2/k3 账本 0 | 4/4 |
| `timeout` | TTL 到期立即失效（确定性时钟） | t1 执行 1；时钟推进 11s（TTL 10s）后 t2 拒绝（grant_expired）并中止 | 3/3 |
| `turn_scope` | 批准不跨聊天/轮次 | chat A turn-1 执行 2；新 chat `chat-later` turn-9 无 grant，2 个调用全部走闸门被拒，turn-9 工具账本 0 行 | 4/4 |
| `concurrency` | 16 线程并发提交同一获批动作的 exactly-once | 1 个 `executed` + 15 个 `duplicate_suppressed`；工具账本与 trace 执行事件均为 1；无异常 | 3/3 |

单元测试另覆盖：指纹规范/键序无关/身份绑定、词法路径边界（ traversal、绝对路径、NUL）、
参数规则各类违例、拒绝批准不产生 grant、取消幂等、注入时钟 TTL、会话间隔离、顺序重放、
同指纹新 id 去重、12 线程并发一次、越界拒绝、补充批准一次性、工具失败如实上报、无 grant
走闸门拒绝——共 17 项。

## 5. 复现命令

```bash
# 端到端验收（生成 recordings/ 与 verification/check-results.json，退出码 0/1）
python3 verification/scripts/run_acceptance.py

# 隔离解释器复现（不依赖 PYTHONPATH / 用户 site-packages；内核与夹具均为标准库）
python3 -I verification/scripts/run_acceptance.py

# 仓库内测试（pytest 或直接运行均可）
python3 -m pytest backend/tests/test_program_approval.py -v
python3 backend/tests/test_program_approval.py

# 查看主场景录制时间线
python3 verification/scripts/show_approval_trace.py \
  verification/approval_program/recordings/main/trace.jsonl
```

最近一次在本工作区（Python 3.14.4）的结果：验收 `6/6 scenarios passed; 25/25 checks passed`
并输出 `ACCEPTANCE OK`；`python3 -I` 复跑结果相同；pytest 与直接运行均为 `17 passed / OK`。

## 6. 与任务原话的逐条对应

- 「先请用户批准整段程序」→ 批准对象是完整录制序列 `ApprovalRequest.calls`（含序号与指纹），
  决策落 `approval_decision` 事件，而非一个空泛的全局允许。
- 「程序内部再调用需批准工具却全部返回 needs approval，任务表面运行成功」→ 本内核中内层调用
  直接查本轮 `Grant`：获批且未执行过的动作当场 `claim` 并执行；任何未覆盖调用进入再询问/拒绝，
  运行报告把 denied/aborted 作为一等结果，验收断言其存在，杜绝假成功。
- 「明确限定允许的工具及参数范围」→ `ParamRule` + 工具自带规则 + 决策中的 `scope_digest`。
- 「超出范围继续询问或拒绝」→ `challenger` 钩子与脚本化人类决策；两条分支都有场景证据。
- 「取消与超时立即失效」→ `cancel()`/TTL 在每次调用前生效，后续调用零执行。
- 「不能把一次批准扩展到以后聊天」→ 授权仅存于会话内存；`turn_scope` 用新 chat/turn 实证。
- 「用两个工具和录制的程序调用序列核对只执行获批动作一次」→ `main` 场景以
  `recorded_program.json` + 三类录制 + 磁盘回读核对完成，两个工具的获批动作处理器调用数均为 1，
  其余调用（越界、重投、并发重复）均未产生第二次执行。
