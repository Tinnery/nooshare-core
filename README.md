# nooshare-core

NooShare 核心平台 Python 包：统一配置、Warehouse 数据库访问与 Alembic
migrations、Strategy Provider、Backtest Host、参考数据管理与完整性校验、
CLI、参考数据、RustFS 对象存储访问以及 Pro PostgreSQL 执行器。CI 专用的
stunnel 逻辑自包含在 `scripts/ci/pro_tunnel.py`，不进入公开 Python API。

模块依赖方向：`strategy -> backtest -> warehouse`（Strategy 可调用 Backtest
公开 Runtime/Plugin Contract，也可经 Warehouse repository 持久化）；Backtest
不反向依赖 Strategy。Strategy 与 Backtest 内不包含 PostgreSQL 连接、SQL 或
ORM 定义。

## 职责与已实现能力

- **统一配置**：`nooshare_core/config.py` 从环境变量 / `.env` 读取
  PostgreSQL 和 RustFS 配置，凭据字段不会出现在 `repr` 或 CLI 输出中。
- **数据库访问 API**：`nooshare_core.warehouse.database` 提供 Engine 生命周期、连接 /
  Session / 事务上下文、参数化只读查询与写操作、结果封装、健康检查、元数据
  检查以及统一异常类型。
- **Alembic migrations**：保留两条独立历史与 ledger：
  `alembic.ini` -> `warehouse_history/`（`public.warehouse_alembic_version`，管理
  market / tong / ju / strategy_lab / backtest），以及
  `alembic-finance.ini` -> `finance_history/`
  （`public.nooshare_core_alembic_version`，只管理 finance）。ORM 模型统一位于
  `nooshare_core/warehouse/schema/`；`UnifiedMigrationManager` 统一驱动两条历史。
- **参考数据**：`nooshare_core/reference/` 提供 manifest 登记、来源 / 版本 /
  发布日期 / 许可校验、SHA-256 与字节数完整性校验、raw / normalized / generated
  类型区分、加载 API 和校验 API。已落地真实资产（World Bank Country API
  快照，CC BY 4.0，详见下文）。
- **CLI**：安装后可运行 `nooshare`、`nooshare-warehouse`、`strategy` 与
  `backtest`。`nooshare` 覆盖配置检查、数据库检查 / 巡检、参考数据列表 /
  校验、RustFS 检查 / bucket 列表、Alembic migration 命令（支持
  `--history warehouse|finance|all`）；其余入口分别提供 Warehouse、Strategy 与
  Backtest 操作。
- **CI 专用隧道脚本**：`scripts/ci/pro_tunnel.py` 自包含（仅标准库）实现
  stunnel 配置生成、启动、重复启动保护、端口就绪检查、异常退出检测、停止清理
  和状态查询；公开包中不再提供 `nooshare_core.tunnel` 模块、CLI 或 API。
- **RustFS 集成**：`nooshare_core.storage.RustFSClient` 使用兼容 S3 的 boto3
  客户端，支持 Client 注入和生命周期管理、bucket 健康检查 / 列表、对象上传 /
  下载（字节和文件）、元数据查询、存在性检查、对象列表以及 SHA-256 完整性校验。
- **Pro PostgreSQL 执行器**：保留原有 owner 触发的加密请求执行能力（见文末）。
- **Warehouse**：`nooshare_core.warehouse` 拥有全部数据库连接管理、ORM schema、
  Alembic 迁移链、只读 HTTP API、repository（strategy/backtest/market/indicators）
  与数据库执行器；所有 SQL 写入/读取集中在该模块。
- **Strategy（Provider）**：`nooshare_core.strategy` 保留 Thesis、GenerateSignalRun、
  Universe Dataset、Experiment/Variant、ResearchPlan、信号验证与发布契约；
  对外提供 `strategy.generate_signals(...)` 与 `strategy` CLI。
- **Backtest（Host）**：`nooshare_core.backtest` 保留 Plugin Contract
  （`contracts/`）、Historical Runtime、Signal Evaluation、Canonical Execution
  Kernel、会计账本与结果校验；对外提供 `backtest.evaluate_signals(...)`、
  `backtest.run_portfolio(...)` 与 `backtest` CLI。
- **核心基础设施**：`nooshare_core.reference`、`storage`、`config`、`cli`
  提供参考数据、RustFS 与基础配置能力。

## 项目结构

```text
nooshare-core/
├── alembic.ini                    # warehouse 历史 Alembic 配置
├── alembic-finance.ini            # finance 历史 Alembic 配置
├── pyproject.toml                 # 依赖、console scripts、测试 markers
├── nooshare_core/
│   ├── config.py                  # 平台统一配置
│   ├── cli.py                     # nooshare CLI 入口
│   ├── reference/                 # 静态参考数据资产与完整性校验
│   ├── storage/                   # RustFS / S3 客户端
│   ├── warehouse/
│   │   ├── config.py / cli.py     # Warehouse 配置与 CLI
│   │   ├── api/                   # 只读 FastAPI API
│   │   ├── database/              # Engine / Session / Transaction / legacy adapter
│   │   ├── schema/                # 唯一全域名 SQLAlchemy ORM（统一 Base）
│   │   ├── migrations/            # warehouse_history + finance_history + 统一 manager
│   │   ├── executor/              # Pro PostgreSQL 执行器与权限检查
│   │   ├── migration.py           # MigrationManager / UnifiedMigrationManager facade
│   │   └── repositories/
│   │       ├── market/            # market.* 只读事实与数据访问
│   │       ├── indicators/        # indicators.* Feature Reader
│   │       ├── strategy/          # strategy_lab.* 持久化、Universe/Experiment/Signal 查询
│   │       └── backtest/          # backtest.* 持久化、读取与事实摘要
│   ├── backtest/
│   │   ├── contracts/             # Plugin Contract、Signal Dataset、领域 DTO/Protocol
│   │   ├── historical_runtime/    # 时钟、As-of Context、Runtime API、证据与执行适配
│   │   ├── domain/ accounting/ execution/
│   │   ├── tasks/                 # evaluate / portfolio backtest / replay / verify
│   │   ├── api/                   # 结果 API 与统一业务入口
│   │   └── cli.py
│   └── strategy/
│       ├── theses/                # Thesis 实现与参数
│       ├── signals/               # validation / publication / generator 对外入口
│       ├── universes/             # Definition / Membership / Dataset
│       ├── experiments/           # Experiment/Variant 定义与研究契约
│       ├── artifacts/             # 独立 Plugin Artifact wheel 构建
│       ├── tasks/                 # generate_signal_run / generate_universe_dataset / event_study
│       ├── contract/              # Provider API、DTO 与只读 catalog facade
│       ├── signal_filtering/
│       ├── performance_analysis/
│       ├── anomaly_discovery/
│       ├── g2_minute/
│       └── cli.py
├── scripts/ci/                    # CI 适配器与辅助脚本
└── tests/                         # core + warehouse / strategy / backtest 测试
```

## 安装

需要 Python >= 3.12，推荐使用 UV：

```bash
uv sync --extra dev
uv run nooshare --help
```

也可以构建并安装 wheel：

```bash
uv build
pip install dist/nooshare_core-0.1.0-py3-none-any.whl
nooshare --help
```

开发依赖额外包含 `pytest`、`ruff`、`import-linter` 和 `moto[s3]`
（用于隔离的 S3 mock 测试）。

## 配置

复制模板并填写实际环境值：

```bash
cp .env.example .env
# 编辑 .env 或通过环境变量注入，不要把 .env 提交到 Git
```

主要环境变量：

- PostgreSQL 目标只由 `NOOSHARE_ENV` 选择：`dev` → `nooshare_dev`，`primary` → `nooshare`。不设置时启动失败；`PGDATABASE` 不参与目标选择。连接参数仍使用 `PGHOST`、`PGPORT`、`PGUSER`、`PGPASSWORD`、`PGCONNECT_TIMEOUT`。
- 临时测试库使用 `NOOSHARE_ENV=test` 与显式 `NOOSHARE_TEST_DATABASE=nooshare_test_<unique>`，只允许短期 disposable 数据库。
- RustFS：`RUSTFS_ENDPOINT`、`RUSTFS_ACCESS_KEY`、`RUSTFS_SECRET_KEY`、
  `RUSTFS_BUCKET`、`RUSTFS_REGION`、`RUSTFS_VERIFY_SSL`、
  `RUSTFS_CONNECT_TIMEOUT`、`RUSTFS_READ_TIMEOUT`。

检查配置（不输出密码、密钥、主机、端口、SNI、endpoint 等敏感值）：

```bash
nooshare config check
nooshare config check --json
```

## 统一 Python API

```python
from nooshare_core import warehouse, strategy, backtest

run = strategy.generate_signals(
    thesis="zscore-topn",
    universe_dataset_id="<universe-dataset-uuid>",
    start_date="2024-01-02",
    end_date="2024-06-28",
    params={},
    exit_policy="signal-exits",
)

evaluation = backtest.evaluate_signals(
    strategy_run_id=run.strategy_run_id,
    horizons=(5, 10, 20, 40, 60),
)

simulation = backtest.run_portfolio(
    strategy_run_id=run.strategy_run_id,
    initial_cash=100000,
    allocation_policy="fixed-fraction:0.05",
)
```

- `strategy.generate_signals()` 只负责信号生产与不可变 Signal Dataset 发布，不包含模拟交易。
- `backtest.evaluate_signals()` 只计算前向收益，不创建账户、订单或持仓。
- `backtest.run_portfolio()` 才走唯一执行内核、账本与 `backtest.*` 事实持久化。

## 数据库 API 使用示例

运行时先显式选择 `NOOSHARE_ENV=dev` 或 `NOOSHARE_ENV=primary`。主库默认拒绝 DML / DDL；只有在 Workenv 独立授权后，才同时设置 `NOOSHARE_PRIMARY_WRITE_AUTHORIZED=1` 与 `NOOSHARE_CONFIRM_PRIMARY_WRITE=nooshare`。开发库的持久化 DDL / Migration 同样需要 `NOOSHARE_DEV_DDL_AUTHORIZED=1` 与 `NOOSHARE_CONFIRM_DEV_DDL=nooshare_dev`；临时表除外。这些值只表达操作授权信号与目标确认，不替代真实授权流程。CI 与 Migration 生命周期测试只能使用 disposable 数据库，不能访问主库。

`nooshare_core.warehouse.database` 是统一入口；Engine 由 `Database` 创建并持有，业务模块
不需要各自重复创建 Engine 或 Session。

```python
from sqlalchemy import text

from nooshare_core.config import load_settings
from nooshare_core.warehouse.database import Database, execute_read, execute_write

with Database(load_settings().postgres) as db:
    # 只读查询：在 PostgreSQL READ ONLY 事务中执行，SQL 必须是单条 SELECT，
    # 参数必须使用绑定参数。
    rows = db.query(
        "SELECT id, value FROM example_table WHERE id = :id",
        {"id": 42},
    ).to_dicts()

    # 单条写操作：使用独立事务，成功提交、异常回滚。
    db.execute(
        "INSERT INTO example_table (id, value) VALUES (:id, :value)",
        {"id": 43, "value": "saved"},
    )

    # 多语句显式事务边界：成功提交，抛出异常则整体回滚。
    with db.transaction() as connection:
        execute_write(
            connection,
            "UPDATE example_table SET value = :value WHERE id = :id",
            {"id": 43, "value": "updated"},
        )

    # ORM Session 作用域：自动 commit / rollback 并关闭 Session。
    with db.session() as session:
        session.execute(
            text("UPDATE example_table SET value = :value WHERE id = :id"),
            {"id": 43, "value": "session-updated"},
        )

    # 只读统计查询也可以直接使用 execute_read(connection, sql, params)。
    with db.connection() as connection:
        count = execute_read(
            connection, "SELECT count(*) AS n FROM example_table"
        ).scalar()

    assert db.health_check() is True
    info = db.inspect()  # 数据库身份 + schema/table 元数据
```

公共导出：`Database`、`create_db_engine`、`create_session_factory`、
`connection_scope`、`session_scope`、`transaction_scope`、
`readonly_transaction`、`execute_read`、`execute_write`、`QueryResult`、
`validate_read_sql` 以及 `DatabaseError` 异常层级（`DatabaseConnectionError`、
`DatabaseQueryError`、`DatabaseIntegrityError`、`ReadOnlyQueryError` 等）。

可运行示例见 `examples/database_usage.py`（使用临时表并自动清理，不修改业务表）：

```bash
python examples/database_usage.py
```

## Migration 使用示例

Migration 范围与权威说明：

- 两个独立 Alembic 配置与 ledger：
  `alembic.ini` -> `warehouse_history/`（`public.warehouse_alembic_version`，
  管理 `market`、`strategy_lab`、`backtest`、`tong`、`ju`）；
  `alembic-finance.ini` -> `finance_history/`
  （`public.nooshare_core_alembic_version`，只管理 `finance`）。
- warehouse 历史当前 head 为 `0021_core_shape_parity`（在其前 `0020_cpo_event_evaluation`
  增加 CPO event evaluation 列）；`iwen` / `capital` / `cninfo` 仅保留 ORM 契约
  映射，不在 DDL authority 中。
- finance 历史 `0001_finance_schema` 会先校验已有表结构，不兼容时确定性失败且
  不做任何 DDL；兼容表通过 ownership ledger 记录为 adopt，downgrade 只删除由
  migration 创建的表并保留已 adopt 的表。
- 不要在共享 `nooshare_dev` 或主库 `nooshare` 上测试性执行 migration。先在可销毁的
  `nooshare_test_*` 数据库验证。开发库 Migration 需要独立 DDL 授权与目标确认；
  主库 Migration 需要独立主库写授权与目标确认。

```bash
# 显式选择目标环境后，通过 Alembic CLI 操作；生产级 DDL 仍需独立授权
alembic -c alembic.ini current
alembic -c alembic.ini heads
alembic -c alembic.ini history
alembic -c alembic.ini upgrade head
alembic -c alembic.ini downgrade base

# finance 历史
alembic -c alembic-finance.ini current
alembic -c alembic-finance.ini upgrade head
alembic -c alembic-finance.ini downgrade base

# 或通过 CLI（默认 all，或 --history warehouse|finance）
nooshare migration current --json
nooshare migration history --history finance --json
nooshare migration upgrade
nooshare migration downgrade base --history warehouse
```

修改 `nooshare_core/warehouse/schema/finance` 的 ORM 后生成新迁移：

```bash
alembic -c alembic-finance.ini revision --autogenerate -m "describe finance change"
```

测试中覆盖了独立临时数据库上的 `upgrade -> downgrade -> upgrade`、
metadata 与 migration 一致性检查（`command.check`）、幂等 adopt 以及
autogenerate 在临时脚本目录中的真实 drift 检测。

## 参考数据使用示例

当前已登记并提交的真实参考数据资产：

| 数据集 ID | 类型 | 文件 | 来源 | 版本 / 发布日期 | 许可 |
|---|---|---|---|---|---|
| `worldbank_countries_raw` | raw | `datasets/raw/worldbank_countries_2026-12-28.json` | World Bank Country API | `2026-12-28` / `2026-12-27` | CC BY 4.0 |
| `worldbank_countries_normalized` | normalized | `datasets/normalized/worldbank_countries_2026-12-28.csv` | 由 raw 确定性派生 | `2026-12-28` / `2026-12-27` | CC BY 4.0 |

来源 URL：`https://api.worldbank.org/v2/country?format=json&per_page=500`；
许可：`https://creativecommons.org/licenses/by/4.0/`；署名：World Bank。
manifest 还记录了检索时间、字节数和 SHA-256。动态业务数据不会作为静态参考
数据提交到 Git。

```python
from nooshare_core.reference import ReferenceRegistry

registry = ReferenceRegistry()
for entry in registry.list_datasets():
    print(entry.id, entry.kind, entry.version, entry.sha256)

results = registry.verify_all()          # 校验存在性、字节数、SHA-256
assert all(result.ok for result in results)

countries = registry.load_dataset("worldbank_countries_normalized")  # CSV -> list[dict]
raw = registry.load_dataset("worldbank_countries_raw")                # JSON -> parsed
```

登记新数据集可使用 `registry.register_dataset(entry, replace=False)`；
`normalized` / `generated` 类型必须提供 `generated_from`，路径必须位于
`datasets/` 下且不得逃逸 reference 根目录。manifest 的 JSON Schema 位于
`nooshare_core/reference/schemas/manifest.schema.json`。

## CLI 使用示例

```bash
nooshare --help
nooshare --version

nooshare config check [--json]
nooshare db check [--json]
nooshare db inspect [--json]

nooshare reference list [--json] [--kind raw|normalized|generated]
nooshare reference verify [DATASET_ID] [--json]

nooshare rustfs check [--json]
nooshare rustfs buckets [--json]

nooshare migration current [--json]
nooshare migration history [--json]
nooshare migration upgrade [REVISION] [--json]
nooshare migration downgrade [REVISION] [--json]
```

退出码：成功为 `0`；运行失败、校验失败为 `1`；
命令行用法或配置校验错误为 `2`。`--json` 输出结构化 JSON。CLI 不输出密码、
PSK、Access Key、Secret Key 或远程连接地址 / 端口 / endpoint / SNI。
`--json` 可以放在子命令前或叶子命令后，例如 `nooshare --json db check` 或
`nooshare db check --json`。

## CI 隧道脚本

公开包不再导出 tunnel 模块或 CLI 命令。Pro PostgreSQL 隧道仅由 CI 使用
`scripts/ci/pro_tunnel.py start|stop|status`，脚本只依赖 Python 标准库，从
`STUNNEL_HOST`、`STUNNEL_PSK` 等环境变量读取配置；PSK/配置文件权限为 `0600`，
downgrade/停止时清理本地密钥文件。

## RustFS 使用示例

```python
from nooshare_core.config import load_settings
from nooshare_core.storage import RustFSClient

with RustFSClient(load_settings().rustfs) as client:
    health = client.check_bucket_health()
    buckets = client.list_buckets()

    uploaded = client.upload_bytes(
        b"hello",
        "reference/hello.txt",
        content_type="text/plain",
        metadata={"source": "example"},
    )
    assert client.object_exists("reference/hello.txt")

    metadata = client.get_object_metadata("reference/hello.txt")
    downloaded = client.download_bytes(
        "reference/hello.txt", expected_sha256=uploaded.sha256
    )
    assert downloaded.data == b"hello"

    client.upload_file("local.csv", "reference/local.csv")
    result = client.download_file("reference/local.csv", "download.csv")
    assert result.sha256 == client.verify_object("reference/local.csv")

    objects = client.list_objects(prefix="reference/")
```

- Endpoint、Bucket、Access Key、Secret Key 均从 `RustFSConfig` /
  `Settings.rustfs` 获取；也可以通过 `RustFSClient(config, client=...)` 注入
  boto3 兼容客户端用于测试。
- 上传时计算并向对象元数据写入 `sha256`；下载 / 校验时对比 expected 或对象
  元数据中的 SHA-256，不一致抛出 `StorageIntegrityError`。
- Client 支持上下文管理器和幂等 `close()`；日志与异常不会打印 Access Key 或
  Secret Key。

## 测试

测试分层与标记：

- `unit`：纯单元测试（配置、参考数据 manifest / 校验、模型校验等）。
- `integration_mock`：使用 moto 隔离 S3 / 本地 fake 进程的集成测试。
- `integration_local`：需要隔离、可销毁 PostgreSQL 数据库的本地集成测试。
- `external`：保留用于需要外部基础设施的测试；默认不纳入本地回归。

运行单元与 mock 测试（不需要数据库）：

```bash
.venv/bin/pytest -q
```

运行完整回归（包含数据库 API、migration 生命周期、CLI 数据库 / migration
命令）：

```bash
# 指向明确隔离、可销毁的 PostgreSQL 测试实例；不要指向共享开发库或生产库
export NOOSHARE_RUN_LOCAL_DB_TESTS=1
export PGHOST=127.0.0.1
export PGPORT=<test-port>
export PGUSER=<test-role-with-CREATEDB>
export PGPASSWORD=<test-password>
export NOOSHARE_ENV=test
export NOOSHARE_TEST_DATABASE=nooshare_test_example
.venv/bin/pytest -q
```

数据库测试会：在运行任何 DDL 前验证测试目标身份；为每个测试创建以
`nooshare_test_` 开头的独立数据库；migration 生命周期测试在该临时库执行
`upgrade -> downgrade -> upgrade`；结束后清理临时库。未设置
`NOOSHARE_RUN_LOCAL_DB_TESTS=1` 时，需要数据库的集成测试会跳过，而不是触碰
现有数据库。

静态检查与构建：

```bash
.venv/bin/ruff check .
uv build
```

## Pro PostgreSQL execution

The Pro executor is owner-triggered only. Requests are submitted as encrypted
JSON in a new Issue titled `[pro-pg-execute] ...`; do not put SQL or business
data in plaintext Issue content. The workflow connects only to database
`nooshare` as role `nooshare`, uses AST-checked single-statement SELECT or
INSERT/UPDATE/DELETE, and encrypts result data for the one-time public key
included in the request. Encrypted result Artifacts are retained for one day.

The repository Actions secret `PRO_PG_REQUEST_PRIVATE_KEY` must contain the
PEM private key corresponding to
`nooshare_core/warehouse/executor/pro_pg_request_public.pem`. Never commit the private
key. Read requests are read-only. Write requests roll back by default; a
commit requires both `commit: true` and `commit_confirmation: "COMMIT"`.

## Owner-triggered Pro PostgreSQL backtest

Create an Issue with the exact title `[pro-pg-backtest]` from the repository owner
account to run the fixed ZScore Top-N historical simulation through the existing
CI stunnel. The workflow ignores the Issue body; it accepts no SQL, parameters,
commands or credentials from the Issue.

The runner requires the CI tunnel endpoint, verifies that the effective database
is `nooshare_dev` and the session role is the non-superuser `nooshare`, inventories
the required historical products, then publishes an immutable Universe Dataset,
StrategyRun, Signal Evaluation and Portfolio Backtest using Core's public Tasks.
It writes only the existing `strategy_lab.*` and `backtest.*` DML products in
`nooshare_dev`; it performs no DDL, no writes to `nooshare`, and no broker/live-order
actions. A sanitized execution summary is uploaded as a GitHub Actions artifact
and the result is read back from PostgreSQL before the job can pass.

The fixed study window is 2023-01-03 through 2025-12-31, with a 250-session
warm-up from a 2021-01-04 Universe coverage start. Results are exploratory
research/backtest evidence, not independent OOT validation or a live-trading
recommendation.
