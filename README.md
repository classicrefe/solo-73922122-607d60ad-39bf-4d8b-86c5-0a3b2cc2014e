# 水运馆双闸蓄水池取水放行 API（含溢水补记与累计溢水盘点）

两座模型船闸共用一个蓄水池。本服务用 FastAPI 提供补记/溢水补记/取水/核账/
更正 API，SQLite 持久化池容量、初始水量与每一笔流水；仓库自带的旧 SQLite
库 `data/demo.db` 直接沿用，启动时自动迁移到新表结构。

## 1. 业务规则与实现映射

| 需求 | 实现 |
| --- | --- |
| 补记取/回水用整数升**闭区间**，可附操作后实测池量 | `POST /entries/backfill`，`amount_lo/amount_hi`（整数，`amount_hi` 缺省等于 `amount_lo`），`measured_after` 可选 |
| **溢水补记**：填写倒入池口的总量（整数升精确值）；量过桶可附**本笔溢水量闭区间**（整数升） | `POST /entries/overflow`（别名 `/entries/overflow-backfill`、`POST /overflow/backfill`、`POST /overflow`）；body `poured_total` + 可选 `overflow_lo/overflow_hi`（缺省退化为单点），另可附 `measured_after` |
| 池满后余水全进桶 | 溢水笔按饱和关系建模：实际池前水位 `x`、倒入 `P` 时 `o=max(0,x+P-C)`、`y=min(C,x+P)`；桶测区间约束 `o`。见 `app/reconciliation.py::_overflow_transfer` |
| 溢水流水入账后锁定，和普通流水一起核账，当前可行池量用于两闸放行 | 溢水笔是 `ledger.kind='overflow'` 的正式行，无直接改/删接口；`reconcile()` 统一逐笔核账，`GET /pool` 的 `current_lo`（含溢水耦合后的精确区间）供 `POST /locks/intake` 最低池量判定 |
| 查询本轮累计溢水最小/最大升数，**两端各须由一条符合全账的变化过程达到** | `GET /overflow`（别名 `/overflow/summary`、`GET /entries/overflow`）返回 `cumulative_overflow_lo/hi` 与 `min_witness/max_witness` 两条完整水位/溢水过程。`app/overflow.py` 在整数水位 `0..C` 上做精确 DP（普通区间笔用单调队列窗口极值 O(C)，溢水笔确定性映射 O(C)，实测钉态），300 组随机小账与暴力枚举逐例一致（测试 12） |
| 后续的池量实测也约束早先的溢水 | DP 在整条账的状态链上求解，后续 `measured_after` 钉态会反向收窄早先溢水。例：`in[0,400]` + 溢水 `P=300` 得累计 `[0,300]`，再补零变化实测 `950` 后收敛为 `[0,0]`（测试 4，见第 5 节实测） |
| 补记或更正使全账无解时，指出**最早冲突**，保留原账 | 所有写入先试算后落库；冲突带 `entry_id/reason/message` 与区间快照。溢水桶测不相容为 `reason='overflow_bucket'`（附物理区间与桶测区间）。补记失败 422 不写行；更正走两阶段，apply 失败 422 且原行不动（测试 3/6/7） |
| 溢水补记用于容量不超过 2000 升的模型池 | `add_overflow` 校验 `capacity <= 2000`，否则 `422 overflow_capacity_unsupported`（带 `capacity/max_capacity`）；普通补记/重置不受此限（测试 10） |
| 沿用旧 SQLite 库 | `Database` 启动检测旧 `ledger/corrections` 结构并在线重建迁移（保留全部历史行/更正单，迁移幂等）；Docker Compose 以 `./data:/data` 挂载并 `DB_PATH=/data/demo.db`。迁移在旧库副本上实测通过（测试 14） |
| 两闸报整数升数，只有**当前可能的最低池量**够用才放行，并同步把确定取水量入账 | `POST /locks/intake`；判定用核账结果 `current_lo`，不够返回 409 且不写库；够则写入 `kind=intake`、区间退化为单点的取水 |
| 可更正前几轮演示的补记（含溢水补记） | 更正两阶段 `POST /corrections?entry_id=N`（pending 预检）→ `POST /corrections/{id}/apply`（按最新账重算，有解才覆盖）。普通补记传 `direction/amount_lo/...`；溢水笔传 `poured_total/overflow_lo/overflow_hi/...`。船闸确定取水不可更正（422 `correction_target_invalid`） |
| 复核期间两闸仍可申请取水 | 取水/补记/更正共用同一把 `threading.RLock`，“读账→核账→写账”原子完成，并发取水不会超卖（测试 10 原有用例） |
| 查范围只用**已生效的账** | `GET /pool`、`GET /ledger`、`GET /reconcile`、`GET /overflow` 只读 `ledger` 表；pending 更正只在 `corrections` 表 |

### 核账算法（为什么区间传播 + 全局 DP 就够）

对普通流水，池量变化量 `delta` 是闭区间：回水 `in [a,b]` → `[a,b]`；
取水 `out [a,b]` → `[-b,-a]`。从 `[lo,hi]` 转移到 `[lo+dlo, hi+dhi]`，
普通笔要求整段落在 `[0,capacity]`，实测值须落在区间内并把区间收敛为单点。
闭区间加法/求交对整数闭区间精确，首次失败点即最早冲突。

溢水笔不能用“加一个溢水区间”独立传播：`o` 与池后水位 `y` 由同一个饱和
关系耦合（不溢支 `o=0,y=x+P`；溢出支 `y=C,o=x+P-C`），桶测还会在两支上
同时筛选。`_overflow_transfer` 解析合并两支，仍得到精确的池后闭区间用于
核账与放行。但累计溢水极值涉及跨笔相关性与**后续实测的反向约束**，所以
`GET /overflow` 另用整数状态 DP 在整条账上求 min/max 并回溯见证链；
容量 ≤ 2000 时每笔 O(C)，无需回溯搜索或外部求解器。

## 2. 目录结构

```
app/
  reconciliation.py   # 纯逻辑核账：普通区间传播 + 溢水饱和转移 + 最早冲突
  overflow.py         # 本轮累计溢水全局 min/max 的整数 DP 与端点见证
  db.py               # SQLite 连接、新旧 schema、旧库自动迁移、CRUD（RLock）
  schemas.py          # Pydantic 请求模型（含溢水字段与多命名别名）
  service.py          # 业务规则：试算、溢水盘点、放行、更正两阶段
  main.py             # FastAPI 路由与统一错误格式
tests/
  test_api.py         # 原有 11 个端到端测试
  test_overflow.py    # 新增 14 个测试（含 DP↔暴力枚举、旧库迁移、更正退回）
scripts/
  demo_overflow.sh    # 可重复的 /docs 演示脚本（实测缩窄 + 更正退回）
Dockerfile
docker-compose.yml    # 挂载 ./data 旧库，DB_PATH=/data/demo.db
requirements.txt / requirements-dev.txt
```

## 3. 启动方式

### Docker Compose（交付方式）

```bash
docker compose up --build
# 打开 http://localhost:8000/docs 即可交互试调
```

Compose 把宿主 `./data` 挂载到容器 `/data`，使用其中的旧库
`data/demo.db`（上一轮演示状态：容量 1000、初始 600、补记 #1 回水 [300,400]、
1 闸取水 #2 200，另有两条历史更正单）。首次启动自动把旧表迁移到含
`poured_total/overflow_lo/overflow_hi` 的新 schema，历史行不丢；之后新增的
溢水流水直接写回宿主 `./data/demo.db`。

环境变量（仅在库中尚无 meta 时写入；旧库已有 meta，以库内为准）：

| 变量 | 默认（镜像） | Compose 覆盖 | 说明 |
| --- | --- | --- | --- |
| `DB_PATH` | /data/waterhall.db | /data/demo.db | SQLite 文件路径 |
| `POOL_CAPACITY` | 1000 | 1000 | 池容量（整数升） |
| `INITIAL_LEVEL` | 600 | 600 | 初始水量（整数升） |

### 本地直接运行（无 Docker 时，本次实测采用）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
DB_PATH=./data/demo.db uvicorn app.main:app --host 127.0.0.1 --port 8000
```

> 本地直接指向 `./data/demo.db` 也会触发自动迁移；测试一律使用临时库，
> 迁移测试只在旧库副本上进行，不污染交付库。

演示重置（清空流水与更正单、重设容量/初始水量，仍是同一个 SQLite 文件）：

```bash
curl -X POST localhost:8000/admin/reset -H 'Content-Type: application/json' \
  -d '{"capacity":1000,"initial_level":600}'
```

## 4. API 一览

| 方法 路径 | 说明 |
| --- | --- |
| `GET /`、`GET /config` | 服务信息与当前池量区间 |
| `GET /pool` | 当前池量可行区间 `current_lo/current_hi`（只用生效账） |
| `GET /ledger` | 生效流水及每笔之后的可行池量区间（溢水笔含 `poured_total/overflow_*`） |
| `GET /reconcile` | 完整核账报告：逐笔传播步骤与（若有）最早冲突 |
| **`GET /overflow`** | **本轮累计溢水 `cumulative_overflow_lo/hi` + 两端见证链**（别名 `/overflow/summary`、`GET /entries/overflow`） |
| `POST /entries/backfill` | 普通补记取/回水（闭区间 + 可选实测） |
| **`POST /entries/overflow`** | **溢水补记**：`poured_total`（必填整数升）+ `overflow_lo/overflow_hi`（可选闭区间）+ 可选 `measured_after`；别名 `/entries/overflow-backfill`、`POST /overflow/backfill`、`POST /overflow`；字段别名兼容 `total_poured/poured/inlet_total`、`overflow_amount_lo/hi`、`spill_lo/hi` |
| `POST /locks/intake` | 船闸取水（body：`lock_id` 1或2，`amount` 正整数） |
| `POST /corrections?entry_id=N` | 提交更正（pending，返回预检结果）；普通笔传 `direction/amount_lo/amount_hi/measured_after`，溢水笔传 `poured_total/overflow_lo/overflow_hi/measured_after` |
| `POST /corrections/{id}/apply` | 更正生效（按最新账重算，无解 422 原账照用） |
| `POST /corrections/{id}/cancel` | 撤销 pending 更正 |
| `GET /corrections?status=pending` | 更正单列表（含 `target_kind` 与溢水字段） |
| `POST /admin/reset` | 演示重置 |
| `/docs` | Swagger UI（中文接口说明、字段示例，可直接发请求） |

错误统一为 `{"error": {"code", "message", ...}}`：
`422 ledger_infeasible`（含 `conflict` 最早冲突笔；溢水桶测为
`reason=overflow_bucket` 并带 `overflow_lo/hi` 物理区间与 `bucket_lo/hi`）、
`422 overflow_capacity_unsupported`（`capacity>2000`）、
`422 correction_payload_invalid`（更正载荷与目标类型不匹配）、
`422 measurement_out_of_range`、`409 insufficient_water`（含 `shortfall`）、
`422 correction_target_invalid`、`404 *_not_found`、`409 correction_not_pending`。

## 5. /docs 手工演示：实测缩窄累计溢水范围

一键脚本（等价于在 `/docs` 逐一点击）：

```bash
docker compose up --build            # 或本地 uvicorn
bash scripts/demo_overflow.sh http://localhost:8000
```

下面是本次在本机用**旧库副本 + 真实 uvicorn + curl** 跑通的脚本与实测数值
（完整输出见会话中的演示记录；关键响应如下）。

### 场景 A：桶测区间把 [150,250] 缩到 [180,220]，坏更正退回

1. `POST /admin/reset` → `{"capacity":1000,"initial_level":600}`
2. `POST /entries/backfill` `{"direction":"in","amount_lo":100,"amount_hi":200}`
   → #1 后池量 `[700,800]`
3. `POST /entries/overflow` `{"poured_total":450}` → HTTP 201：
   `current=[1000,1000]`，**`cumulative_overflow=[150,250]`**
   （`o=x+450-1000=x-550`，x∈[700,800]；见证：最小 x=700→150，最大 x=800→250）
4. `GET /overflow` → `[150,250]`，`min_witness`/`max_witness` 各为一条衔接
   完整的水位过程
5. `POST /corrections?entry_id=2`
   `{"poured_total":450,"overflow_lo":180,"overflow_hi":220}`
   → 201 `precheck_ok=true`，更正单 #1 pending；此时 `GET /overflow` 仍 `[150,250]`
6. `POST /corrections/1/apply` → 200；`GET /overflow` → **`[180,220]`**
   （见证改为 x=730→180、x=770→220）
7. 再提交更正 `{"poured_total":450,"overflow_lo":300,"overflow_hi":400}`
   → 预检 `precheck_ok=false`、`reason=overflow_bucket`；
   `POST /corrections/2/apply` → **HTTP 422**，冲突 `entry_id=2`、
   物理区间 `[150,250]` 对桶测 `[300,400]`；随后 `GET /overflow` 仍是
   **`[180,220]`**，`GET /ledger` 中 #2 仍是 `[180,220]` —— 更正退回、原账保留

### 场景 B：后续池量实测把 [0,300] 缩到 [0,0]

8. 重置后 `POST /entries/backfill` `{"direction":"in","amount_lo":0,"amount_hi":400}`
   → 池前 x∈[600,1000]
9. `POST /entries/overflow` `{"poured_total":300}` →
   `current=[900,1000]`，**累计 `[0,300]`**（`o=max(0,x-700)`）
10. `POST /entries/backfill` `{"direction":"in","amount_lo":0,"amount_hi":0,
    "measured_after":950}` → 201，池量钉到 950
11. `GET /overflow` → **`cumulative_overflow=[0,0]`**：实测 950 排除了溢出支
    （唯一过程 x=650，倒 300 后 950，本笔溢水 0）；两条见证收敛为同一条链
12. `POST /locks/intake` 1 闸 950 → 200 放行至 0；2 闸 1 → **409**
    `insufficient_water`（`shortfall=1`）
13. `POST /admin/reset` `{"capacity":2001,"initial_level":1000}` 后
    `POST /entries/overflow` `{"poured_total":100}` → **422
    `overflow_capacity_unsupported`**（`max_capacity=2000`）

对**未重置的旧库副本**先做过启动验证：`GET /ledger` 能看到迁移后的历史
#1 `in[300,400]`→`[900,1000]`、#2 intake 200→`[700,800]`，
`GET /corrections?status=pending` 仍有旧的 401 坏更正单（对它 apply 同样 422
退回，测试 14 覆盖）。

## 6. 自测

```bash
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest tests/ -q
# 25 passed（原有 11 + 新增 14）
```

新增 `tests/test_overflow.py` 覆盖：

- 确定溢水耦合（600+500−1000=100）与行结构/字段别名；
- 先前不确定区间 → 累计 `[150,250]` 且 min/max 见证链衔接、端点数值正确；
- 桶测闭区间缩窄 `[180,220]`（见证 x=730/770）；不相容桶测
  `overflow_bucket` 最早冲突定位与原账保留；倒挂 422；
- **后续实测反向缩窄早先溢水 `[0,300]→[0,0]`**；不相容实测的最早冲突；
- **溢水更正两阶段缩窄生效 + 坏更正 apply 422 退回**（含冲突区间快照与
  列表状态）；混合账中更正早先普通笔的最早冲突；取水笔不可更正；
- 溢水账上两闸最低池量放行/409/恰好放行、未满不溢的累计叠加；
- 容量 2000 边界（2000 可用、2001 拒绝、1999 可用）与请求/路由别名；
- DP 与小规模暴力枚举在 300 组随机账（含多溢水笔、桶区间、实测、越界区间）
  上 min/max 完全一致，并逐条校验见证链物理合法性；
- **仓库旧库 `data/demo.db` 副本迁移**：meta/2 笔流水/2 张更正单保留、
  新列就位、旧坏更正 apply 仍 422 且原账不变、迁移幂等、迁移后可新增溢水账。

## 7. 已实现功能、实测结果与余项

**已实现**

- 溢水补记 API（总量精确整数升 + 可选本笔溢水闭区间 + 可选池量实测，
  多组字段/路径别名），入账前全账试算，无解给最早冲突并保留原账；
- 溢水饱和物理模型进入统一核账（精确前向区间 + `overflow_bucket` 冲突），
  溢水笔与普通流水/取水/实测同账核账，`current_lo` 驱动两闸放行；
- `GET /overflow` 全局精确累计溢水 min/max，两端各带一条全账见证过程，
  后续池量实测与桶测共同约束早先溢水（整数 DP，O(nC)，C≤2000）；
- 溢水笔纳入既有两阶段更正（pending 预检 → apply 整账重算 → 失败退回），
  入账行本身无直接改写接口（“锁定”=只增账 + 审计式更正）；
- 容量 ≤2000 闸门；旧 SQLite 库自动迁移与 Compose 挂载沿用；
- `/docs` 中文接口说明与 `scripts/demo_overflow.sh` 演示脚本；
- 测试 25 个全部通过（含 DP↔暴力对拍与旧库迁移）。

**本次实测结果（沙箱内）**

- 依赖按 `requirements.txt`/`requirements-dev.txt` 安装到独立 target，
  `python -m pytest tests/ -q` → **25 passed**；`compileall` 通过；
- 用系统 Python 3.11.2 + 锁定版 FastAPI/Pydantic/uvicorn 实际启动服务
  （127.0.0.1:8011，DB 为 `data/demo.db` 的副本），启动迁移成功，
  旧账/旧更正单经 HTTP 原样可读；
- 运行 `scripts/demo_overflow.sh` 全流程退出码 0，关键数值与预期逐一相符
  （`[150,250]→桶更正[180,220]`、坏更正 422 后保持 `[180,220]`、
  后续实测后 `[0,300]→[0,0]`、取水 950 放行/1 升 409、2001 容量 422）；
- `/docs` 返回 200 Swagger UI，`/openapi.json` 含全部新路径；
  `docker-compose.yml` 通过 PyYAML 解析校验。

**余项 / 已知限制**

- 本沙箱**未安装 Docker 且无 docker socket**（`which docker` 为空、
  `/var/run/docker.sock` 不存在），因此 `docker compose up --build`
  未能在本机实机执行；已做的等价验证是同一套代码 + 同一 SQLite 库迁移 +
  真实 uvicorn/HTTP 全流程，Compose/Dockerfile 仅通过 YAML/静态核对。
  在有 Docker 的环境执行 `docker compose up --build` 后运行
  `bash scripts/demo_overflow.sh` 即可复现全部数值。
- 验证用的本地 uvicorn 后台进程（127.0.0.1:8011，使用 /tmp 副本库）
  受沙箱 seccomp 限制同 uid `kill` 返回 EPERM，未能回收；仅监听回环、
  不触碰交付库，会随沙箱会话结束被清理。
- 单进程 + 内存 RLock 模型；多进程/多机部署应改用 SQLite 事务或外部锁。
- 没有鉴权层，`/admin/reset` 等接口假定运行在可信内网；Compose 目前
  直接把 8000 端口发布到宿主所有接口，生产部署请前置网关/鉴权。
- 累计溢水 DP 的状态上界是池容量（溢水功能闸门 2000 升）；若未来放开
  更大容量或超大区间，建议把 DP 改为区间/约束求解或分页状态。
