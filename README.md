# 门店日结取数与回单核销 API（旧仓 → 湖仓迁仓）

按流水号升序分页读取**已关账**门店日结；迁仓途中游标续读不重不漏、金额不变。
另提供银行回单核销：一笔银行打款（整批回单，按银行批号 + 修订号报送）可结清
多家门店多日的营业款，全部条件满足才整批生效，银行更正用更高修订号整批换报。
FastAPI + SQLite，`docker compose up` 启动。

## 快速启动

```bash
docker compose up --build
# 服务: http://127.0.0.1:8000  (OpenAPI: /docs)
```

容器启动时用 `data/old_warehouse.csv` 灌入旧仓样例（幂等，已有数据则跳过）。
数据卷 `settlement-data` 持久化 `/data/settlement.db`。

本地无 Docker 时：

```bash
pip install -r requirements-dev.txt
SETTLEMENT_DB=/tmp/settlement.db python -m app.seed data/old_warehouse.csv
SETTLEMENT_DB=/tmp/settlement.db uvicorn app.main:app --port 8000
```

## 数据与口径

- 金额一律 **整数分**（`amount_cents`），全链路不经过浮点。
- 唯一键：`(biz_date, store_code, seq_no)`。
- 只有 `store_days.status = 'closed'` 的门店日可读、可迁；未关账日不出数。
- 分页顺序 `(seq_no, store_code)`：流水号升序，门店代码仅作确定性并列次序。
- 游标是 keyset 游标（不透明 base64），**不是 offset**；不含任何偏移量，因此迁仓、
  清理不会让后续页漂移。
- 样例：`2026-11-30` 的 S001/S002/S003（已关账）与 S004（未关账），
  `2026-12-01` 的 S001/S002。S001 在 11-30 故意缺流水 7、8、23，用于验证稀疏流水。
- 回单核销另用四张表：`receipt_batches`（批号/修订号/状态）、`receipts`、
  `receipt_settlements`（含退回与被换报的全量报送历史）、`receipt_active_links`
  （当前生效归属，主键即门店营业日，保证一份日结至多被一张生效回单核销）。

## API

### 1. 分页取数

```
GET /api/v1/settlements?biz_date=2026-11-30&store_code=S001&page_size=6
GET /api/v1/settlements?biz_date=2026-11-30&store_code=S001&page_size=6&cursor=<next_cursor>
```

```json
{
  "items": [
    {"biz_date": "2026-11-30", "store_code": "S001", "seq_no": 1,
     "amount_cents": 1405872, "source": "old", "batch_id": null}
  ],
  "page": {"count": 6, "has_more": true,
           "next_cursor": "eyJ2IjoxLCJkIjoi...", "sources": ["old"]}
}
```

`source` 为 `old`（旧仓）或 `lake`（湖仓），一页可以同时包含两者。
`page_size` 1..200，默认 20。

### 2. 湖仓交付一个流水号闭区间并逐笔核对

```
POST /api/v1/migration/batches
{"biz_date":"2026-11-30","store_code":"S001","seq_start":21,"seq_end":40,
 "rows":[{"seq_no":21,"amount_cents":4584637}, ...]}
```

返回 `state`: `verified`（可切换）或 `mismatch`（继续读旧仓），并给出
`old_rows/old_sum_cents`、`lake_rows/lake_sum_cents` 与 `first_mismatch`。
`rows` 省略时用当前旧仓快照作为交付副本（便于本地演示），核对逻辑不变。

### 3. 切换供数

```
POST /api/v1/migration/batches/1/publish        # 单区间
POST /api/v1/migration/publish                  # 批量，逐区间独立事务
{"biz_date":"2026-11-30",
 "batches":[{"store_code":"S001","start_seq":1,"end_seq":10},
            {"store_code":"S001","start_seq":11,"end_seq":20}]}
```

发布前会**再核对一次**；旧仓在此期间发生变化则状态转 `mismatch`、返回 409，
该区间继续读旧仓。只有 `verified` 可以发布。

### 4. 清理旧仓副本（无需等游标读完）

```
POST /api/v1/migration/cleanup
{"biz_date":"2026-11-30"}          # 或 {"biz_date":"...","batch_id":1}
```

只删除已发布区间在旧仓的行；湖仓副本继续供数。重复调用幂等。
未发布/未核对的批次不会被清理（409）。

### 5. 批次状态

```
GET /api/v1/migration/batches?biz_date=2026-11-30[&store_code=S001]
```

### 6. 重新核对

```
POST /api/v1/migration/batches/1/verify
```

## 回单核销 API

一笔银行打款可能结清多家门店好几天的营业款。银行按**银行批号 + 修订号**整批报送
回单；每张回单列回单号、到账金额（整数分）和所结清的各份日结（门店 + 营业日）。

### 核销规则（全部满足才整批生效，任一不符整批退回）

1. 每份被引用的日结必须存在且已**关账**；
2. 日结净额由**当前供数明细**计算：未被湖仓激活批次遮蔽的旧仓行 + 激活
   （`published`/`cleaned`）湖仓批次行，口径与分页 API 完全一致——迁仓发布、
   清理只改变行存放位置，不改变净额；
3. 每张回单所列日结的净额之和必须**等于**该回单到账金额（整数分）；
4. 每份日结在所有生效回单中**只能出现一次**（`receipt_active_links` 主键在
   存储层兜底，服务层先给出可读报错）；同一批内重复列同一日结也退回；
5. 校验在单个 `BEGIN IMMEDIATE` 写事务内完成，整批原子生效或整批不生效。
   退回的批次也会落库为 `rejected` 并附全部不符原因，**原核销结果照查不变**；
6. 银行更正用**严格更高修订号**整批换报：旧修订原子地转为 `superseded`（记录
   保留可查），本批原有的日结归属可被改派或解除；被解除的日结恢复为未核销，
   可由其他银行批号的批次认领。同修订号重复报送已生效批次返回 409；被退回的
   修订号允许按同号重新报送。
7. 核销与迁仓只在各自短写事务上串行；分页读不加写锁，WAL 快照下不受阻塞。
   其他银行批次、迁仓发布/清理在一个批次核算期间仍可生效。

### 7. 报送整批回单（核销 / 换报）

```
POST /api/v1/reconciliation/receipt-batches
{
  "bank_batch_no": "BNK-20261130",
  "revision": 1,
  "receipts": [
    {"receipt_no": "RCV-1001", "amount_cents": 159924252,
     "settlements": [
       {"biz_date": "2026-11-30", "store_code": "S001"},
       {"biz_date": "2026-11-30", "store_code": "S002"}]},
    {"receipt_no": "RCV-1002", "amount_cents": 24395229,
     "settlements": [
       {"biz_date": "2026-11-30", "store_code": "S003"}]}
  ]
}
```

成功返回 201 与 `status: effective`（含每张回单的 `net_sum_cents` 和每份日结当时
采用的 `net_cents`）。不符时返回 422 `reconciliation_rejected`，
`detail.errors` 逐条列出原因（`store_day_open` / `store_day_not_found` /
`amount_mismatch` / `settlement_already_written_off` /
`duplicate_settlement_in_batch` / `empty_settlement` 等）；修订号冲突返回 409
（`stale_revision` / `revision_exists`）。

### 8. 查日结应收净额与当前核销回单

```
GET /api/v1/reconciliation/store-days/2026-11-30/S001
```

```json
{"biz_date": "2026-11-30", "store_code": "S001", "store_day_status": "closed",
 "net_cents": 96326982, "written_off": true,
 "bank_batch_no": "BNK-20261130", "revision": 2, "receipt_no": "RCV-1001",
 "receipt_amount_cents": 96326982, "linked_at": "2026-12-02T17:33:47Z"}
```

未核销时 `written_off=false`、回单字段为 `null`；未关账日净额按 0 返回；
不存在的门店日返回 404。

### 9. 查回单批次（含退回与历史修订）

```
GET /api/v1/reconciliation/receipt-batches                       # 各银行批号最新修订
GET /api/v1/reconciliation/receipt-batches/BNK-20261130          # 最新修订
GET /api/v1/reconciliation/receipt-batches/BNK-20261130?revision=1
```

`effective` / `superseded` / `rejected` 三种状态的报送记录都保留；退回记录带
`reject_reason`，且回单与所列日结（含当时净额快照）原样可查。

## 切换与续读为什么安全

1. 湖仓副本按 `(biz_date, store_code, seq_no)` 与旧仓逐笔比对，流水号或金额分
   任一不同即 `mismatch`，不切换。
2. 分页在**一个读事务快照**里同时读两仓；未激活区间的旧仓行向内连接
   `batches.state IN ('published','cleaned')`，由 `NOT EXISTS` 排除；湖仓行只取
   激活批次。两条 SQL 在同一个 `BEGIN ... COMMIT` 中执行，发布/清理的提交不会
   被一页看到一半。
3. 切换前后同一 key 的金额相同（核对保证），所以游标续读既不会重复也不会漏行；
   两仓结果做归并后仍严格按 `(seq_no, store_code)` 有序，`next_cursor` 只记录最后
   一行的 key。
4. 清理只删被激活批次遮蔽的旧仓行，对“哪些行可见”没有影响，因此随时可做。

## 测试与演练

```bash
python -m pytest -q                 # 39 个用例：分页/迁仓/跨仓续读/清理/并发/回单核销
python tools/demo_flow.py http://127.0.0.1:8000
python tools/demo_recon.py http://127.0.0.1:8000   # 核销 + 整批退回 + 换报全流程
bash examples/api_requests.sh http://127.0.0.1:8000            # curl 版迁仓请求样例
bash examples/reconciliation_requests.sh http://127.0.0.1:8000 # curl 版核销/换报样例
```

`tools/demo_flow.py` 复刻题目场景：取首页 → 交付并发布 21..40 → 清理旧副本 →
用**原游标**续读，逐笔与旧仓 CSV 参考比对（无重、无漏、金额一致）。

`tools/demo_recon.py` 复刻核销场景：查各日结应收 → 整批核销三店日结 → 错账批次
整批退回且原结果不变 → 更高修订号换报（解除 S002、改派 S003）→ 释放的日结被
另一银行批次认领 → 迁仓发布/清理后净额不变。

## 未完成项 / 边界

- **本环境没有 Docker**，`Dockerfile` / `docker-compose.yml` 已提供但未实际构建过；
  服务是用 `uvicorn` 本地起进程 + `tools/demo_flow.py` / `tools/demo_recon.py`
  实跑验证的。Compose 配置只做了 YAML 结构校验。
- 湖仓在本项目里以同一 SQLite 的 `ledger_lake` 表模拟，没有接真实对象存储。
- 服务为单进程 SQLite（WAL）；高并发或跨机部署需换 PostgreSQL/服务化存储。
- 游标无签名，只做业务参数绑定校验（改游标内容不会被识别为篡改），
  生产建议加 HMAC。
- 没有鉴权、限流、审计日志；没有迁仓进度的大盘/告警。
- `store_days` 状态变更（关账/取消关账）目前由种子数据决定，未做管理接口。
- 若某区间发布后旧仓又发生金额/行变更，服务不会自动回滚到旧仓（旧仓副本可能已被
  清理）；这依赖“已关账日不再变更”的业务前提，需要变更时走重新开账流程。
- 回单核销同样依赖“已关账日明细不再变更”：换报时按当时供数明细重算净额，
  历史报送里保存的是报送当时的净额快照，不做追溯重估。
- 银行批号/回单号按去除首尾空白后的字符串精确匹配，没有做别名或格式归一。
