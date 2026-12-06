# Responses API 加密推理 item 跨工具续请求/下一轮回送 — 验证报告

任务：Responses API 推理模型先返回带 `id` 与 `encrypted_content` 状态的 reasoning item，再发起工具调用。
Open WebUI 已把这些 item 持久化到助手消息的 `output` 中，但回送链路必须**只对 Responses API 类型**、
按协议把**仍属于当前用户与当前对话**的推理 item 原样带回，保持原有顺序与工具关联；切换模型、删除消息
（或分支）、无效/残缺 item、重复 id 都不得串入发往 provider 的 `input`。

本报告对应基线提交 `2801ee9ea49855d08fe81a261435f5194bc23f88`（上游 v0.13.5 附近）。

## 1. 结论

- 固定 provider 录制**两轮工具调用**（共 3 个 Responses SSE 响应：第 1 轮 reasoning+`get_weather(Paris)`、
  第 2 轮 reasoning+`get_weather(Lyon)`、第 3 轮 reasoning+最终文本），驱动**真实的中间件工具循环 +
  真实 OpenAI 路由 + 本地 aiohttp provider**，逐请求核对实际发出的 `input`，并回读 SQLite 中持久化的
  聊天消息。
- 9 个验收用例全部通过（`verification/check-results.json`：`all_passed=true, 9/9`）。
- 两轮续请求与下一轮重建请求中，推理 item 的 `id`/`encrypted_content`、顺序、与 `function_call` /
  `function_call_output` 的 `call_id` 关联均符合协议；无效 item、模型切换、孤儿工具分支、Chat Completions
  连接均不会把推理 item 带上线路。

## 2. 现状分析与改动点

基线已经具备 #33956 的主体管线：流式 `response.output_item.done` / `response.completed` 把完整 reasoning
item（含 `id`、`summary`、`encrypted_content`）累积进 `output` 并随助手消息持久化；工具循环在续请求时用
`convert_output_to_messages(..., raw=True)` 把加密 reasoning 收进助手消息的 `reasoning_items`；
下一轮由 `process_chat_payload → process_messages_with_output` 从 DB 的 `output` 重建；
`convert_to_responses_payload` 再把 `reasoning_items` / 存储的 `output` 转成 Responses `input`。

实测（修改前的基线 + 同一录制）表明：**结构完整的** reasoning item 在两轮工具续请求与下一轮重建中
确实被带回。但协议边界 `convert_to_responses_payload` 对 reasoning item 只做字段白名单投影，**不校验
可回放性**，以下情况会把非法/越界 item 直接发给 provider（实测复现）：

- 有 `encrypted_content` 但缺 `id` 的 reasoning（Responses 加密推理回放要求 id 与加密态同时存在，
  否则 provider 400）；
- 有 `id` 但无/空 `encrypted_content`、空字符串、纯 `{'type':'reasoning'}` 等残缺 item；
- 同一 reasoning id 经存储 `output` 与重建 `reasoning_items` 两条路径重复进入同一请求
  （provider 报 `Duplicate item found`）；
- item 上的 `status` 等 UI/输出元数据虽被白名单剔除，但缺少统一的“仅协议字段”投影与去重闸门。

此外，“属于当前用户/对话/模型”的隔离由既有上层保证，本改动在协议边界把这些保证与数据形状对齐并加上
回归测试锁定：

- **对话/用户隔离**：保存的聊天只经 `load_messages_from_db(chat_id, user_message_id)` 沿父链加载当前
  `chat_id` 的消息，端点先做 `get_accessible_chat_by_id(..., permission='write')` 与属主校验；
  删除消息/分支后父链中不存在该消息，`sanitize_tool_pairs` 还会把无配对工具结果的助手组连同其
  `reasoning_items` 一并移除（测试 `test_deleted_or_orphan_tool_branch_drops_its_reasoning` 锁定）。
- **模型切换隔离**：`process_chat_payload` 对 `message.model != model['id']` 的历史输出调用
  `strip_reasoning_details`，移除 `encrypted_content`/`reasoning_details`；
  测试 `test_model_switch_strips_previous_model_encrypted_reasoning` 锁定旧模型加密推理不外发。
- **API 类型隔离**：只有 `api_config.api_type == 'responses'` 才调用 `convert_to_responses_payload`；
  Chat Completions 分支在发送前 `message.pop('reasoning_items', None)`。
  路由级测试 `test_only_responses_api_sends_reasoning_items` 用假传输分别验证两种 `api_type`。

### 产品代码改动（仅 1 个文件）

`backend/open_webui/routers/openai.py`

1. 新增 `_normalize_reasoning_input_item(item)`：仅接受 `type=='reasoning'` 且 `id`、
   `encrypted_content` 均为非空字符串的 dict；投影到 `RESPONSES_ALLOWED_FIELDS['reasoning']`
   （`type/id/summary/encrypted_content/content`），丢弃 `status` 与任何 UI/归属簿记字段
   （Azure 会拒绝 input reasoning 上的 `status`）。
2. 新增 `_append_replayable_reasoning(input_items, items, seen_items)`：**按原顺序**逐个追加，
   并在单次请求内按 `(id, encrypted_content)` 身份抑制**完全相同的 item 重复进入**（同一 item
   经多条组装路径被放入两次时只保留最早出现的位置，不破坏与后续工具调用的关联）。身份包含加密态，
   因此某些本地服务跨轮复用同一 provider item id、但加密状态不同的两个 reasoning 不会被误删
   （测试 `test_selector_accepts_only_wellformed_encrypted_reasoning` 覆盖该边界）。
3. `convert_to_responses_payload` 的两个 reasoning 入口都改走该闸门：
   - 消息带存储 `output` 的分支：其中 `reasoning` item 走严格选择器，其余 item 仍走
     `_normalize_stored_item` / `merge_tool_call_batches`（工具批合并语义不变）；
   - 助手消息的 `reasoning_items` 分支：统一走严格选择器。
   每个出站请求新建 `seen_reasoning_ids`，去重范围仅限当前请求。

改动对结构完整的录制产生的线上 `input` 与基线**逐字段一致**（白名单投影原本就只保留这些键），
不影响 Chat Completions / Ollama / stateful（`previous_response_id`）等其它路径。

### 测试与工程文件

- `backend/open_webui/tests/responses_reasoning_replay/test_reasoning_replay.py`（新增，9 用例）：
  固定 provider 录制、真实工具循环、真实路由、临时 SQLite；含选择器单测、顺序/关联单测、
  存储分支过滤、API 类型闸门（假传输路由级）、两轮端到端 + 持久化回读 + 下一轮重建、
  模型切换、孤儿/删除分支、污染历史过滤。
- `backend/pytest.ini`（新增）：`asyncio_mode = auto`，与本仓库 pytest-asyncio 用法一致。
- `verification/scripts/run_acceptance.py`（新增）：运行该测试目录并生成
  `verification/check-results.json`。
- `verification/check-results.json`、本报告。

## 3. 固定录制与实际核对的 input

录制脚本与断言都在测试文件中（`ROUND_RECORDINGS`）。provider 是本地 `aiohttp` 服务，
`POST /responses` 按请求序号回放固定 SSE；服务端同时记录每个请求的 JSON body。

### 请求 #1（首轮，用户提问）

```text
input:
  0 message(role=user)  "What is the weather in Paris and Lyon? ..."
```

provider 回放：`reasoning rs-paris-1`（`encrypted_content=ENC_REASONING_PARIS_1`）
→ `function_call call-paris-1 get_weather {"city":"Paris"}`。
Open WebUI 执行（测试中以确定性 fake 工具返回 `Paris: sunny, 22C ...`），追加
`function_call_output call-paris-1`。

### 请求 #2（第 1 次工具续请求，真实发出的 input）

```text
  0 message                 role=user
  1 reasoning  id=rs-paris-1  encrypted_content=ENC_REASONING_PARIS_1
                 keys=[type, id, summary, encrypted_content]   # 无 status/UI 字段
  2 function_call         call_id=call-paris-1 name=get_weather arguments={"city": "Paris"}
  3 function_call_output  call_id=call-paris-1 output="Paris: sunny, 22C, light wind."
```

顺序正是协议要求的“推理 → 它引出的函数调用 → 该调用的结果”。

provider 第 2 段回放：`reasoning rs-lyon-2`（`ENC_REASONING_LYON_2`）
→ `function_call call-lyon-2 get_weather {"city":"Lyon"}`；工具返回
`Lyon: rainy, 14C, breeze.`。

### 请求 #3（第 2 次工具续请求，真实发出的 input）

```text
  0 message                 role=user
  1 reasoning  id=rs-paris-1  enc=ENC_REASONING_PARIS_1
  2 function_call         call_id=call-paris-1
  3 function_call_output  call_id=call-paris-1
  4 reasoning  id=rs-lyon-2  enc=ENC_REASONING_LYON_2
  5 function_call         call_id=call-lyon-2
  6 function_call_output  call_id=call-lyon-2
```

每个 reasoning 与其后紧跟的 `function_call` / `function_call_output` 的 `call_id` 一一对应
（测试中用索引与 id 双重断言）。第 3 个 provider 响应返回 `rs-final-3` 与最终消息
`Paris is sunny at 22C; Lyon is rainy at 14C.`，工具循环结束。

### 历史持久化（回读 `Chats.get_message_by_id_and_message_id`）

助手消息 `output` 按时间顺序保存 8 个 item，与断言完全一致：

```text
0 reasoning            rs-paris-1   enc=ENC_REASONING_PARIS_1
1 function_call        call-paris-1 status=completed
2 function_call_output call-paris-1 status=completed
3 reasoning            rs-lyon-2    enc=ENC_REASONING_LYON_2
4 function_call        call-lyon-2  status=completed
5 function_call_output call-lyon-2  status=completed
6 reasoning            rs-final-3   enc=ENC_REASONING_FINAL_3
7 message              msg-final-3  text="Paris is sunny at 22C; Lyon is rainy at 14C."
```

### 下一轮对话（从持久化链重建后的请求 input）

在同一测试中把回读到的助手消息与新用户消息
`Thanks! What about Marseille?` 交给真实的
`process_messages_with_output → sanitize_tool_pairs → normalize_messages_for_model →
convert_to_responses_payload`，得到：

```text
reasoning ids in order: [rs-paris-1, rs-lyon-2, rs-final-3]（均带 encrypted_content）
... R1/FC1/FCO1, R2/FC2/FCO2, R3/assistant-message(最终答复) ...
末位 item: message(role=user) 含 "Marseille"
```

即下一轮不再依赖 provider 侧状态，Open WebUI 把当前对话的全部加密推理与工具关联按原顺序带回。

## 4. 安全边界用例

| 场景 | 构造 | 结果 |
| --- | --- | --- |
| 残缺 reasoning | 缺 id / 缺 encrypted / 空串 / 空白 id / `{type:'reasoning'}` / 非 dict / None | 全部丢弃，仅完整 item 上线 |
| 重复 item | 同一 `(id, encrypted_content)` 的 valid reasoning 在列表中出现两次 | 只保留最早一次 |
| 同 id 不同加密态 | 两个不同轮次的 reasoning 复用同一 id、加密态不同（id 复用型 provider） | 两条都保留、顺序不变 |
| 字段投影 | item 带 `status`、`_chat_id`、`_user_id` 等 | 出站仅 `type/id/summary/encrypted_content/content` |
| 存储 `output` 分支污染 | output 中混入无 id/无 enc 的 reasoning | 只发送完整的 `rs-paris-1`，FC/FCO 不受影响 |
| API 类型切换 | 同一历史分别走 `api_type=chat` 与 `responses` 的路由 | chat 请求体 `messages[*]` 无 `reasoning_items` 且 URL 为 `/chat/completions`；responses 请求体为 `input` 且含 reasoning |
| 模型切换 | 历史助手消息 `model='gpt-4o-chat-completions'`，当前模型 `gpt-5-replay-test` | `strip_reasoning_details` 移除加密态，Responses input 无旧 reasoning，工具对保留 |
| 删除/孤儿分支 | 助手带 reasoning+tool_calls 但无配对 tool 结果 | `sanitize_tool_pairs` 移除整组（含 reasoning_items），input 无孤儿 reasoning/FC |
| 污染持久化链 | 同一 `output` 混入多种无效 reasoning | 下一轮重建后仅剩 `rs-paris-1` |

## 5. 复现方式

项目要求 Python `>=3.11,<3.13`（官方镜像 `python:3.12-slim`），依赖按 `backend/requirements*.txt`
或仓库 `uv.lock` 安装。在 `backend/` 下：

```bash
# 仅验收测试（pytest-asyncio 已在 dev 依赖；backend/pytest.ini 设置 asyncio_mode=auto）
python -m pytest open_webui/tests/responses_reasoning_replay -v

# 或从仓库根目录运行带结果落盘的验收脚本
python verification/scripts/run_acceptance.py
# 产出 verification/check-results.json
```

本次验证在本机系统 Python 3.14 上执行（项目目标为 3.12）；3.14 移除了 stdlib `audioop`，
pydub 0.25.1 的回退 `import pyaudioop` 在该解释器无对应包，验证时通过一个**仅存在于临时目录、
不进入仓库**的空 `pyaudioop` shim 让 `open_webui.utils.middleware` 完成导入（测试不触碰音频功能）；
在项目支持的 3.11/3.12 环境无需该 shim。最终结果：`9 passed`，`check-results.json` 中
`all_passed=true`。

代码风格：改动文件通过 `ruff check` 与 `ruff format --check`（仓库 ruff 配置，line-length=120，
single quotes）；`python -m py_compile` 通过。`routers/openai.py` 上既有的 I001/F401/C901 提示
均为基线已有、与本次改动无关，未顺带改动以免扩大差异。

## 6. 变更文件清单

```text
M  backend/open_webui/routers/openai.py
A  backend/pytest.ini
A  backend/open_webui/tests/responses_reasoning_replay/test_reasoning_replay.py
A  verification/scripts/run_acceptance.py
A  verification/check-results.json
A  verification/REPORT.md
```
