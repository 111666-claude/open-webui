# Azure Mistral OCR 分页提交与稳定合并 — 验证报告

任务：128 页 PDF 上传到 Azure Mistral OCR 时，Open WebUI 原实现把整份文件作为**一次**
请求提交，服务按 **30 页上限**拒绝。要求在 `mistral_ocr` 引擎的文档提取路径中按页分批提交、
按原页号稳定合并文字与图片引用；任一批失败时不得发布看似完整的半份知识；重试不得重复页；
其他提取引擎行为不变。

## 1. 代码改动

仅修改产品代码一个文件（未改动分发/配置/其他 loader）：

- `backend/open_webui/retrieval/loaders/mistral.py`

新增/调整要点：

1. **分批计划** `iter_pdf_page_ranges(total_pages, 30)`：把原 PDF 切成交集为空、并集覆盖全部页的
   0-based `[start, end)` 区间。默认每批 `MISTRAL_OCR_MAX_PAGES_PER_BATCH = 30`
   （Azure/托管 Mistral OCR 的单请求页数上限），构造参数 `max_pages_per_batch` 可覆盖。
2. **PDF 切分** `_iter_batch_pdf_paths()`：用项目已依赖的 `pypdf`（`PdfReader/PdfWriter`，
   与 `retrieval/loaders/pdf.py` 同一库）把每个页区间写成临时目录中的批次 PDF
   （`marker_31_pages_pages_0001-0030.pdf` 这类带页范围的文件名），临时目录在 `finally` 语义的
   `TemporaryDirectory` 上下文结束后自动删除。
3. **逐批提交**：每批复用原有 `upload → signed URL → /ocr → delete` 流程
   （`_run_ocr_on_pdf`，远端文件在 `finally` 中尽力删除）；`use_base64=True` 时每批走
   data URL（`_run_ocr_batch`），两种传输模式都支持分页。HTTP 层原有的指数退避重试
   （`_retry_request_sync`，仅对 429/5xx/网络错误重试）保持不变。
4. **按原页号映射与稳定合并** `_merge_batch_pages()`：OCR 返回的 `pages[].index` 是**批次内**
   0-based 索引，合并时映射为 `global_index = batch_start + local_index`；越界/缺索引直接抛
   `MistralOCRBatchError`。合并表以全局页号为 key 赋值——同一批响应即使被重试/重复合并，也只会
   覆盖同一页，结构上不可能产生重复页。
5. **完整性校验** `_load_batched()`：所有批次成功后校验收到的页集合恰好等于 `set(range(total_pages))`；
   缺页/多页/某批无 pages/全部为空都抛 `MistralOCRBatchError`，不返回 Document 列表。
   输出 Document 按全局页号排序，`metadata.page` 为原 PDF 0-based 页号、`page_label` 为 1-based
   原页号、`total_pages` 为**原 PDF 总页数**（31/61/128，而非批次页数）。
6. **图片引用稳定化** `qualify_page_image_refs()`：各批次是独立 PDF，OCR 图片 id 每批都从
   `img-0.jpeg` 重新开始，直接合并会撞名。合并时把本页所有相对图片引用（Markdown `![](...)` 与
   HTML `<img src>`）改写为带原页号的全局唯一 id（如 `img-0.jpeg` → `page-0031-img-0.jpeg`），
   外链/data URI/绝对路径不动；`pages[].images[].id` 同步重映射并保留 `original_id`，
   放入 `metadata['ocr_images']`（向量库写入前 `process_metadata` 会把 list/dict 安全字符串化，
   与现有元数据管线兼容）。
7. **失败即回滚（不发布半份知识）**：`MistralLoader.load()` 不再吞异常返回
   `Error during processing` 文档，而是记录后**原样抛出**。调用链 `index_file()`
   （`backend/open_webui/routers/retrieval.py:1673`）的 `try/except` 会把文件置为
   `status='failed'`、清空 hash、发布 `RETRIEVAL_CONTENT_PROCESS_FAILED` 并返回 400；
   而 `Files.update_file_data_by_id({'content': ...})` 与 `save_docs_to_vector_db()`
   都在 `loader.aload()` 成功返回之后才执行——因此任一批失败时不会写入文件文本，也不会写入任何
   向量块，半份结果只存在于被丢弃的内存合并表中。
8. **原行为保持**：≤30 页的 PDF 仍走单次请求（URL 模式走原上传流程并由 `_run_ocr_on_pdf`
   清理；base64 小文件仍发整份 data URL），仍用未改动的 `_process_results()` 旧映射
   （`total_pages=len(pages)`、不重写图片引用、保留其无页时的兜底文档）。`main.py` 的分发与
   其他所有 loader 未改动；`MistralLoader` 新参数有默认值，旧调用方完全兼容。

## 2. 核对素材（31 / 61 页带页号标记 PDF + 录制 OCR 响应）

- 生成器：`verification/scripts/generate_fixtures.py`（PyMuPDF 生成，每页有可被 pypdf 提取的
  `PAGE-NNN` 大标记与图形区）。
- 夹具与录制响应（随测试目录提交）：
  - `backend/tests/fixtures/mistral_ocr/marker_31_pages.pdf`（31 页）
  - `backend/tests/fixtures/mistral_ocr/marker_61_pages.pdf`（61 页）
  - 另含 `marker_10_pages.pdf`（小文件原路径回归）与 `marker_128_pages.pdf`（事故原始页数）
  - `backend/tests/fixtures/mistral_ocr/recorded/ocr_<N>_from_p<首页>.json`：**按批次录制**的
    OCR 响应，页索引与图片 id 均为批次内局部编号（每批 `img-0.jpeg` 重新开始），与真实
    Azure/Mistral 分批响应同构；`manifest.json` 记录期望批次计划。
- 测试/驱动：
  - `backend/tests/mistral_ocr_batching_harness.py`：用真实 `requests.Response` 搭建的录制传输
    （拦截 `/files` 上传并解析实际上传批次 PDF 的页数/页标记、拦截 `/files/{id}/url`、`/ocr`、
    DELETE，按批次首页标记回放对应录制响应；支持 500 一次后成功、400 永久失败等注入）。
    在缺少完整 Open WebUI 依赖树的本机解释器中，harness 以最小 stub 导入**真实的
    `mistral.py` 文件**执行；在项目环境中则直接导入真实包。
  - `backend/tests/test_mistral_ocr_batching.py`：12 个 pytest 用例。
  - `verification/scripts/run_acceptance.py`：运行 10 个场景、116 项断言，输出
    `verification/check-results.json`。
  - `verification/scripts/show_trace.py`：打印 31/61/128 的批次轨迹到
    `verification/trace-31-61.txt`。

复现命令：

```bash
# 生成夹具（已生成并随仓库提供；如需重建）
python3 verification/scripts/generate_fixtures.py \
  --fixture-dir backend/tests/fixtures/mistral_ocr \
  --records-dir backend/tests/fixtures/mistral_ocr/recorded

# pytest（项目环境或本机 requests+pypdf+pytest 均可，harness 自动 hermetic 导入）
python3 -m pytest backend/tests/test_mistral_ocr_batching.py -v

# 独立验收（输出 verification/check-results.json 与日志）
python3 verification/scripts/run_acceptance.py
python3 verification/scripts/show_trace.py
```

静态检查：`ruff check --select=F` 与 `ruff format --check` 对所有改动/新增 Python 文件通过
（与 `.github/workflows/backend.yaml` 的强制检查一致）；`git diff --check` 无空白问题。

## 3. 核对结果

### 3.1 批次数与批次大小（实际上传的批次 PDF 被 pypdf 重新解析核对）

| PDF | 页数 | 期望批次 | 实际上传批次页数 | 各批首页标记（提交顺序） | OCR 请求数 |
|---|---|---|---|---|---|
| marker_10 | 10 | 1（单请求旧路径） | `[10]`，文件名仍为 `marker_10_pages.pdf` | PAGE-001 | 1 |
| marker_31 | 31 | **2** | `[30, 1]` | PAGE-001 → PAGE-031 | 2 |
| marker_61 | 61 | **3** | `[30, 30, 1]` | PAGE-001 → PAGE-031 → PAGE-061 | 3 |
| marker_128（事故场景） | 128 | 5 | `[30, 30, 30, 30, 8]` | PAGE-001/031/061/091/121 | 5 |

31 页的实际上传文件名：`marker_31_pages_pages_0001-0030.pdf`（30 页，标记 1..30）与
`marker_31_pages_pages_0031-0031.pdf`（1 页，标记 31）。61 页同理为
`0001-0030 / 0031-0060 / 0061-0061`。每个批次处理完都有对应 DELETE（31→2、61→3、128→5），
失败场景下已上传批次的远端文件也在 `finally` 中清理。

### 3.2 顺序与合并稳定性

- 31 页：合并出 31 个 Document，`metadata.page == 0..30`、`page_label == 1..31`、
  `total_pages == 31`；每页唯一标记序列严格为 `1..31`，各出现**一次**。
- 61 页：61 个 Document，序列严格 `1..61` 一次；`page=0..60`。
- 图片引用：31 页产出 31 个、61 页产出 61 个全局唯一引用（如末页
  `![figure](page-0031-img-0.jpeg)`、61 页末页 `page-0061-img-0.jpeg`、128 页尾批局部
  `img-7` → `page-0128-img-7.jpeg`）；合并后残留的裸 `img-*.jpeg` 引用为 0；
  `metadata['ocr_images']` 的重映射 id 与正文引用集合完全一致，并保留 `original_id`。
- base64 模式对 31 页同样分 2 批：无 `/files` 上传/删除，2 个 `/ocr` 请求均携带
  `data:application/pdf;base64,` 批次数据，批次页数 `[30,1]`，合并结果与 URL 模式一致。
- 10 页小文件回归：仅 1 次上传（原文件名、10 页）、1 次 OCR，走旧 `_process_results`：
  `page=0..9`、`total_pages=10`、图片引用保持原 `img-0..9` 不重写、无 `ocr_batch_merged` 标记。

### 3.3 失败回滚（不发布半份知识）

- **61 页，在最后一批（原第 61 页，标记 PAGE-061）注入永久 HTTP 400**：此时前两批
  （1..60 页）已在内存合并。结果：`loader.load()` 抛出真实 `requests.HTTPError`
  （response.status_code=400，400 属不可重试错误，该批只尝试 1 次）；模拟路由发布边界的
  `publish_boundary` 拿到 `(docs=None, error)`——即 `index_file` 会进入失败分支，
  文件置 `failed`、不写 content、不写向量。观测到上传序列 `[30,30,1]`、OCR 批次顺序
  `[1,31,61]`（失败后不再有后续批次——此处已是末批）、3 个已上传远端文件均被删除。
- **31 页，在第二批（PAGE-031，尾批 1 页）注入 400**：上传 `[30,1]`、OCR 顺序 `[1,31]`、
  抛错、发布边界无文档、2 个远端文件清理。
- 此外 harness 直接验证：批次响应缺页/索引越界/缺 index 会抛 `MistralOCRBatchError`；
  覆盖校验保证“收到的页集合 == 原页数集合”。

### 3.4 重试不重复页

- **61 页，第二批（PAGE-031）OCR 首次返回 500、重试成功**（退避 sleep 被测试短路）：
  该批 OCR 尝试 2 次，状态序列 `[500, 200]`；上传仍为每批 1 次 `[30,30,1]`（重试发生在
  OCR HTTP 调用内部，不重新上传）；总 OCR HTTP 尝试 4 次（3 批 + 1 次重试）；最终 61 个
  Document，标记序列仍严格 `1..61` 各一次，图片引用 61 个唯一。
- 幂等合并单测：把同一批录制响应连续 `_merge_batch_pages` 两次进同一合并表，键集合不变、
  长度仍为批页数（61 页文档第二批映射到全局 30..59），构建出的 Document 页码无重复；
  31 页尾批（start=30）同理。

### 3.5 执行结果

- `python3 -m pytest backend/tests/test_mistral_ocr_batching.py -v` → **12 passed**
  （日志：`verification/pytest-run.log`）。
- `python3 verification/scripts/run_acceptance.py` → **10/10 场景通过、116 项断言全部 OK**
  （结构化结果：`verification/check-results.json`；运行日志：`verification/acceptance-run.log`）。
- 批次轨迹：`verification/trace-31-61.txt`。

## 4. 其他引擎

改动严格限制在 `backend/open_webui/retrieval/loaders/mistral.py`；
`retrieval/loaders/main.py` 的引擎分发、`retrieval/loaders/` 下其他 loader
（pdf/tika/datalab_marker/docling/document_intelligence/mineru/paddleocr_vl/external 等）、
`routers/retrieval.py` 与配置均未修改。MistralLoader 构造签名仅新增带默认值的关键字参数，
既有调用方式（`main.py:693`）无需改动。
