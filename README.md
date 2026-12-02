# 单进程缓冲池 API（FastAPI）

一个单进程、多线程的固定大小页缓冲池服务。写入先留在内存，显式刷盘才落盘；
读页同时返回**当前修订号**与**已落盘修订号**；缓存满时按 LRU 换页，换页所需
刷盘失败会保留原页修改并返回换页失败；重启后从磁盘读回各页最后一次落盘的版本。

## 目录结构

```
app/
  config.py     环境变量配置（页大小、缓存页数、数据目录、初始故障参数）
  faults.py     磁盘写故障注入（可运行时调慢/调失败）
  storage.py    本地磁盘页存储（每页一个文件，临时文件 + fsync + 原子 rename）
  pool.py       缓冲池核心：逐页锁、刷盘锁、LRU 淘汰与失败保留（含换页/PUT 竞态围栏）
  schemas.py    请求/响应模型
  main.py       FastAPI 应用（create_app 工厂 + uvicorn 入口 app）
  tests/        pytest：语义、并发、故障、重启恢复、随机压力、换页/PUT 竞态回归
Dockerfile      python:3.11-slim，单进程 uvicorn
docker-compose.yml
demo.sh         curl+jq 端到端演示（含慢盘、失败盘、换页失败）
demo_race.sh    curl+jq 竞态专项演示：换页与同页 PUT 交错、失败交错、重启核对
demo_advanced.py  带真实后台线程的演示（可直接看到同页再写不被阻塞）
demo_race.py    带真实后台线程的 HTTP 竞态验证器（多轮交错 + 不变量断言）
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 服务监听 http://localhost:8000，交互式文档在 /docs
```

停止并保留数据卷：`docker compose down`；连数据一起清掉：`docker compose down -v`。

### 可配置环境变量（docker-compose.yml）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `BP_PAGE_SIZE` | 4096 | 固定页大小（字节），短写零填充，超长写入被拒绝 |
| `BP_MAX_CACHED_PAGES` | 3 | 内存中最多缓存多少个**不同的页** |
| `BP_DATA_DIR` | /data | 页文件目录（compose 中为命名卷） |
| `BP_WRITE_DELAY_SECONDS` | 0 | 每次磁盘写注入的延迟（秒），模拟慢盘 |
| `BP_WRITE_FAIL` | false | 为 true 时每次磁盘写直接失败，模拟坏盘 |

故障参数也可以在**运行时**通过管理接口修改，无需重启：

```bash
# 让磁盘写入变慢（每次写 2 秒）
curl -s -X POST localhost:8000/admin/faults \
  -H 'Content-Type: application/json' -d '{"delay_seconds": 2}'
# 让磁盘写入失败
curl -s -X POST localhost:8000/admin/faults \
  -H 'Content-Type: application/json' -d '{"fail": true}'
# 恢复
curl -s -X POST localhost:8000/admin/faults \
  -H 'Content-Type: application/json' -d '{"delay_seconds": 0, "fail": false}'
```

## HTTP 接口

| 方法/路径 | 说明 |
| --- | --- |
| `GET /health` | 健康检查 |
| `GET /pages/{page_id}` | 读页：返回 `revision`（当前修订）、`flushed_revision`（已落盘修订）、`dirty`、数据 |
| `PUT /pages/{page_id}` | 写页（内存），body 为 `{"text": "..."}` 或 `{"data_b64": "..."}`，修订号 +1 |
| `POST /pages/{page_id}/flush` | 刷盘；只确认本次实际写入的修订（`newly_flushed_revision`，无新修订时为 null） |
| `GET /stats` | 缓存页数、脏页数、缓存页 id 列表、故障状态 |
| `GET/POST /admin/faults` | 查看/修改磁盘故障注入 |

页 id 限制为安全的文件名（不含路径分隔符、不以 `.` 开头、长度 ≤128）。

### 演示请求

```bash
# 1) 写 -> 读（revision=1, flushed_revision=0, dirty=true）
curl -s -X PUT localhost:8000/pages/p1 -H 'Content-Type: application/json' -d '{"text":"hello"}'
curl -s localhost:8000/pages/p1

# 2) 刷盘：newly_flushed_revision=1；再刷一次为 null（没有实际写入）
curl -s -X POST localhost:8000/pages/p1/flush
curl -s -X POST localhost:8000/pages/p1/flush

# 3) 第二次写后：revision=2, flushed_revision=1
curl -s -X PUT localhost:8000/pages/p1 -H 'Content-Type: application/json' -d '{"text":"world"}'

# 4) 慢盘下后台刷盘，同时同页再写（立即返回，不被磁盘 I/O 阻塞）
curl -s -X POST localhost:8000/admin/faults -H 'Content-Type: application/json' -d '{"delay_seconds": 3}'
curl -s -X POST localhost:8000/pages/p1/flush &      # 约 3 秒
sleep 1
curl -s -X PUT localhost:8000/pages/p1 -H 'Content-Type: application/json' -d '{"text":"v3"}'
wait

# 5) 坏盘：刷盘返回 507；缓存满后换页所需刷盘失败返回 503，原页修改保留
curl -s -X POST localhost:8000/admin/faults -H 'Content-Type: application/json' -d '{"fail": true}'
curl -s -X POST localhost:8000/pages/p1/flush        # 507
curl -s -X PUT localhost:8000/pages/pX -H 'Content-Type: application/json' -d '{"text":"x"}'  # 503（缓存满时）

# 6) 重启恢复：只有最后落盘的修订能被读回
docker compose restart bufferpool
curl -s localhost:8000/pages/p1
```

完整脚本演示：

```bash
bash demo.sh                         # 需要本机 curl、jq
python demo_advanced.py              # 需要 httpx（requirements 已含）
```

### 换页与同页 PUT 交错的竞态演示（本次修复）

复现的缺陷：缓存满后新页触发 LRU 换出，与此同时另一笔 `PUT` 恰好写
**待换出的同一个页**。旧实现里，写线程可能已经拿到受害者条目并通过
`evicting` 等待检查，却在换页快照之后才提交新修订；换页流程用快照的旧
修订刷盘、随后把携带新修订的条目直接移出字典丢弃。于是 `PUT` 已返回新
修订号，换出后的读页（以及用同一数据卷重启后的读回）却是旧内容。

修复后用下面任一脚本对运行中的 Compose 服务做实测（脚本会注入短暂磁盘
延迟拉开窗口，跑多轮真实并发，并断言“PUT 返回什么，随后 GET 就读到什么”）：

```bash
docker compose up --build            # 另一个终端
bash demo_race.sh                    # curl+jq，含失败交错与重启核对提示
python demo_race.py --rounds 12      # 线程化 HTTP 验证器（需 httpx）
```

手工 curl 复现/核对的最小序列（`BP_MAX_CACHED_PAGES=3`）：

```bash
B=http://localhost:8000
R=race-manual-$(date +%s)

# 受害者：rev1 落盘，再写一个 dirty rev2（换页时必须刷的就是它）
curl -s -X PUT $B/pages/$R -H 'Content-Type: application/json' -d '{"text":"v1"}' >/dev/null
curl -s -X POST $B/pages/$R/flush >/dev/null
curl -s -X PUT $B/pages/$R -H 'Content-Type: application/json' -d '{"text":"PUT-WIN-REV2"}' >/dev/null

# 用两个守卫页填满另外两个槽位，使 R 成为 LRU 受害者
curl -s -X PUT $B/pages/g1-$R -H 'Content-Type: application/json' -d '{"text":"g1"}' >/dev/null
curl -s -X PUT $B/pages/g2-$R -H 'Content-Type: application/json' -d '{"text":"g2"}' >/dev/null

# 新页 PUT 触发换页；同时（可在另一终端）对 R 再发一笔 PUT 制造交错。
# 磁盘正常时两笔都应 200；换页只会在 R 的当前修订落盘后才移除它。
curl -s -X PUT $B/pages/overflow -H 'Content-Type: application/json' -d '{"text":"new"}'

# 换出后再读 R：必须得到换页所提交的修订与内容
curl -s $B/pages/$R | jq '{revision, flushed_revision, text_utf8}'

# 用原数据卷重启后仍读回这一版
docker compose restart bufferpool
curl -s $B/pages/$R | jq '{revision, flushed_revision, text_utf8}'
```

刷盘失败的交错：把故障开关置为 `fail=true` 后制造缓存满的新页写入，
触发换页刷盘的请求收到 `503 replacement failed ... modifications were
preserved`；受害者（含并发 PUT 已成功的更新）仍在缓存中，`GET` 可见；
恢复 `fail=false` 后重试即成功（`demo_race.sh` 会自动完成这一整段）。

## 关键语义与实现说明

- **修订号**：每次 `PUT` 让该页 `revision += 1`，仅修改内存；`flushed_revision`
  只在刷盘成功后推进。读接口同时返回两者与 `dirty`。
- **刷盘只确认实际写入的修订**：响应里的 `newly_flushed_revision` 是本次真正写盘
  的修订；没有脏修订时不产生磁盘写，返回 null。磁盘写为“同目录临时文件 →
  flush/fsync → `os.replace` 原子替换 → 目录 fsync”，崩溃不会留下半页。
- **刷盘期间不阻塞其他页，也不阻塞同页再写**：
  - 注册表锁只保护页字典；每个页有独立 `RLock`，磁盘 I/O 不持页锁进行；
  - 每页另有一把 `flush_lock` 串行化该页的刷盘，保证修订按序落盘，慢刷盘不会
    被更快的新刷盘反超；
  - 慢刷盘进行中，同页新写入只走内存，立即返回（实测 1~3ms，刷盘本身约 3s）。
- **换页（淘汰）规则与竞态围栏**：只有当前修订已经落盘的页才能离开缓存。缓存满时选 LRU
  受害者；若它是脏页，先在淘汰流程里刷盘，刷成功才移出缓存。刷盘失败时：
  受害者的数据、修订号、已落盘修订号全部不变，继续留在缓存，接口返回
  `503 replacement failed ... modifications were preserved`。
  - **换页/PUT 竞态修复**：选受害者时在持有注册表锁的情况下获取该页锁并置
    `evicting=True`，这是一道写围栏。`write_page` 在**同一个页锁临界区**内
    先复查 `evicting/evicted` 再做 `revision += 1` 与数据提交；若条目已被
    换页认领，本次提交作废并重新走 `_obtain_entry`（等换页结束后从磁盘载入
    已持久化的修订或新建条目）。因此两种线性化都正确：PUT 先于认领提交 →
    换页快照必然看到并刷掉该新修订；PUT 晚于认领 → 它在换页完成后于新条目
    上重试，返回的修订由随后的读页命中。成功换出的旧条目另置永久
    `evicted=True`，任何仍持有旧引用的迟到写线程都会重试而不是写进已丢弃
    对象。换页刷盘采用“快照→写盘→发布→复查修订稳定”的循环，锁顺序仍为
    `注册表锁 → 页锁`、`flush_lock → 页锁`，不存在反向嵌套。
- **锁顺序**：全局统一为 `注册表锁 → 页锁`、`flush_lock → 页锁`、
  `flush_lock → 注册表锁`，不存在反向嵌套（压力测试曾暴露一处反向嵌套，已修复）。
- **重启恢复**：进程不持久化内存状态；重启后首次读页从对应 `.page` 文件载入，
  天然只有最后一次成功落盘的修订，未刷盘的修改不会出现。
- **单进程**：Dockerfile/Compose 只起一个 uvicorn 进程；阻塞型端点在线程池中
  并发执行，逐页锁模型即建立在这一前提下。不要用 `--workers >1` 水平扩容。

## 本地运行（无 Docker 时）

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
BP_DATA_DIR=./data BP_PAGE_SIZE=4096 BP_MAX_CACHED_PAGES=3 \
  uvicorn app.main:app --port 8000
```

`demo_advanced.py` 与测试需要额外的开发依赖：`pip install -r requirements-dev.txt`。

## 测试

```bash
pip install -r requirements.txt pytest httpx
python -m pytest app/tests -q
```

覆盖：读写与修订号语义、刷盘确认范围、超长页拒绝、LRU 淘汰、脏页先刷后淘汰、
换页失败保留修改、刷盘失败保持脏页、重启恢复、非法页 id、慢盘下同页再写与
他页并发、刷盘修订有序、并发写修订连续、以及 6 线程混合读写刷盘/故障的随机
压力测试（检测死锁与状态一致性）。`test_eviction_race.py` 额外包含：用脚本化
锁强制构造“写线程已过 `evicting` 检查、却在换页快照后才提交”的确定性交错
回归（该用例在旧代码上稳定复现 `PUT 返回 rev=3、读回 rev=2` 的丢失）、
“认领前提交的 PUT 修订由换页直接刷盘并可重启读回”、换页刷盘失败与并发
受害者 PUT 交错时的保留/503 语义，以及 25 轮屏障启动的换页/PUT 交错锤子。

## 已知限制 / 未完成事项

- 仅单进程；多进程/多机部署需要外部锁或重做存储层，当前不支持。
- 页 id 为受限字符串文件名，没有命名空间或目录分桶；超大页数量下目录与线性
  LRU 扫描会成为瓶颈。
- 故障注入是进程级开关（所有页统一延迟/失败），不能按页或按概率注入。
- 没有后台异步刷盘线程：落盘只由显式 `flush` 或换页触发；进程被 SIGKILL 时
  未落盘修订按预期丢失。
- 未做鉴权，管理接口可直接改变磁盘故障行为，只适合本地/受信网络演示。
- 本交付环境没有 Docker 守护进程与 `docker` CLI，因此未实际 `docker compose
  build/up`；已用官方 Compose v2 CLI 对 `docker-compose.yml` 做 `config` 校验
  （构建上下文、环境变量、健康检查、命名卷均正确），并在本机 Python 虚拟环境中
  以与 Compose 完全一致的环境变量（`BP_PAGE_SIZE=4096 BP_MAX_CACHED_PAGES=3
  BP_DATA_DIR=<卷目录>`）运行同一条 `uvicorn app.main:app` 命令完成全部端到端
  实测：`pytest app/tests` 全绿、`demo_race.py` 12 轮交错与失败阶段全部通过、
  `demo_race.sh` 24 项检查全部通过、原 `demo.sh` 退出码 0，并两次重启进程、
  复用同一数据目录核对了换页提交版本的读回。在具备 Docker 的环境中直接
  `docker compose up --build` 即可复现上述演示。
