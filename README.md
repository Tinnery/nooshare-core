# nooshare-core

NooShare 核心基础设施包：统一配置、通用 PostgreSQL 访问层、Alembic
migrations、参考数据管理与完整性校验、CLI、stunnel 隧道管理以及 RustFS
对象存储访问。同时保留仓库已有的 Pro PostgreSQL 加密执行器。

## 职责与已实现能力

- **统一配置**：`nooshare_core/config.py` 从环境变量 / `.env` 读取
  PostgreSQL、stunnel 和 RustFS 配置，凭据字段不会出现在 `repr` 或 CLI 输出中。
- **数据库访问 API**：`nooshare_core.database` 提供 Engine 生命周期、连接 /
  Session / 事务上下文、参数化只读查询与写操作、结果封装、健康检查、元数据
  检查以及统一异常类型。
- **Alembic migrations**：`alembic.ini` 与
  `nooshare_core/migrations/` 组成可运行的迁移链。本仓迁移 ledger 只管理
  **`finance` schema**（`balance_sheet`、`income_statement`、`cash_flow`、
  `quarterly_report`），其余 ORM 模型（market / ju / tong / backtest /
  strategy_lab）是 nooshare-warehouse DDL 权威的只读契约镜像，不在此重复建表。
- **参考数据**：`nooshare_core/reference/` 提供 manifest 登记、来源 / 版本 /
  发布日期 / 许可校验、SHA-256 与字节数完整性校验、raw / normalized / generated
  类型区分、加载 API 和校验 API。已落地真实资产（World Bank Country API
  快照，CC BY 4.0，详见下文）。
- **CLI**：安装后可运行 `nooshare`，覆盖配置检查、数据库检查 / 巡检、参考数据
  列表 / 校验、隧道启动 / 停止 / 状态、RustFS 检查 / bucket 列表、Alembic
  migration 命令。
- **隧道管理**：`nooshare_core.tunnel` 抽象了 stunnel 进程配置生成、启动、
  重复启动保护、端口就绪检查、异常退出检测、停止清理和状态查询；CI workflow
  通过 `scripts/ci/pro_tunnel.py` 复用该模块。
- **RustFS 集成**：`nooshare_core.storage.RustFSClient` 使用兼容 S3 的 boto3
  客户端，支持 Client 注入和生命周期管理、bucket 健康检查 / 列表、对象上传 /
  下载（字节和文件）、元数据查询、存在性检查、对象列表以及 SHA-256 完整性校验。
- **Pro PostgreSQL 执行器**：保留原有 owner 触发的加密请求执行能力（见文末）。

## 项目结构

```text
nooshare-core/
├── alembic.ini                    # Alembic 根配置（不存放数据库 URL/密码）
├── pyproject.toml                 # 依赖、console script: nooshare、测试 markers
├── nooshare_core/
│   ├── config.py                  # 统一配置
│   ├── cli.py                     # CLI 命令入口
│   ├── migration.py               # Alembic 编程接口与 MigrationManager
│   ├── database/                  # 通用 PostgreSQL 访问层
│   ├── migrations/
│   │   ├── env.py
│   │   ├── script.py.mako
│   │   └── versions/20261228_0001_finance_schema.py
│   ├── reference/
│   │   ├── manifest.json
│   │   ├── datasets/raw/worldbank_countries_2026-12-28.json
│   │   ├── datasets/normalized/worldbank_countries_2026-12-28.csv
│   │   ├── schemas/manifest.schema.json
│   │   └── models.py / registry.py / exceptions.py
│   ├── tunnel/                    # stunnel 配置、进程与生命周期管理
│   ├── storage/                   # RustFS / S3 客户端
│   ├── executor/                  # Pro PostgreSQL 加密执行器（原有能力）
│   └── schema/                    # SQLAlchemy ORM 模型（本仓迁移仅含 finance）
├── scripts/ci/
│   ├── build_stunnel.sh
│   └── pro_tunnel.py              # CI 适配器，复用 nooshare_core.tunnel
└── tests/                         # unit / mock integration / local integration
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

开发依赖额外包含 `pytest`、`ruff` 和 `moto[s3]`（用于隔离的 S3 mock 测试）。

## 配置

复制模板并填写实际环境值：

```bash
cp .env.example .env
# 编辑 .env 或通过环境变量注入，不要把 .env 提交到 Git
```

主要环境变量：

- PostgreSQL 目标只由 `NOOSHARE_ENV` 选择：`dev` → `nooshare_dev`，`primary` → `nooshare`。不设置时启动失败；`PGDATABASE` 不参与目标选择。连接参数仍使用 `PGHOST`、`PGPORT`、`PGUSER`、`PGPASSWORD`、`PGCONNECT_TIMEOUT`。
- 临时测试库使用 `NOOSHARE_ENV=test` 与显式 `NOOSHARE_TEST_DATABASE=nooshare_test_<unique>`，只允许短期 disposable 数据库。
- stunnel：`STUNNEL_HOST`、`STUNNEL_PORT`、`STUNNEL_PSK_IDENTITY`、
  `STUNNEL_PSK_KEY`、`STUNNEL_PG_SNI`、`STUNNEL_LOCAL_PG_PORT`、
  `STUNNEL_BINARY`、`STUNNEL_RUNTIME_DIR`、`STUNNEL_STARTUP_TIMEOUT`、
  `STUNNEL_STOP_TIMEOUT`。
- RustFS：`RUSTFS_ENDPOINT`、`RUSTFS_ACCESS_KEY`、`RUSTFS_SECRET_KEY`、
  `RUSTFS_BUCKET`、`RUSTFS_REGION`、`RUSTFS_VERIFY_SSL`、
  `RUSTFS_CONNECT_TIMEOUT`、`RUSTFS_READ_TIMEOUT`。

检查配置（不输出密码、密钥、主机、端口、SNI、endpoint 等敏感值）：

```bash
nooshare config check
nooshare config check --json
```

## 数据库 API 使用示例

运行时先显式选择 `NOOSHARE_ENV=dev` 或 `NOOSHARE_ENV=primary`。主库默认拒绝 DML / DDL；只有在 Workenv 独立授权后，才同时设置 `NOOSHARE_PRIMARY_WRITE_AUTHORIZED=1` 与 `NOOSHARE_CONFIRM_PRIMARY_WRITE=nooshare`。开发库的持久化 DDL / Migration 同样需要 `NOOSHARE_DEV_DDL_AUTHORIZED=1` 与 `NOOSHARE_CONFIRM_DEV_DDL=nooshare_dev`；临时表除外。这些值只表达操作授权信号与目标确认，不替代真实授权流程。CI 与 Migration 生命周期测试只能使用 disposable 数据库，不能访问主库。


`nooshare_core.database` 是统一入口；Engine 由 `Database` 创建并持有，业务模块
不需要各自重复创建 Engine 或 Session。

```python
from sqlalchemy import text

from nooshare_core.config import load_settings
from nooshare_core.database import Database, execute_read, execute_write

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

- `nooshare_core/migrations/env.py` 只允许 `finance` schema 反射 / autogenerate，
  版本表为独立的 `public.nooshare_core_alembic_version`，不与
  `public.alembic_version` 或 warehouse ledger 冲突。
- 初始 revision `0001_finance_schema` 创建或幂等 adopt 现有 `finance` 四张表：
  `balance_sheet`、`income_statement`、`cash_flow`、`quarterly_report`，
  包含主键、列默认值（`now()`）和表 / 列注释；downgrade 只删除这四张表，
  不会删除 schema 或其他业务对象。
- 不要在共享 `nooshare_dev` 或主库 `nooshare` 上测试性执行 migration。先在可销毁的
  `nooshare_test_*` 数据库验证。开发库 Migration 需要独立 DDL 授权与目标确认；主库 Migration 需要独立主库写授权与目标确认。

```bash
# 显式选择目标环境后，通过 Alembic CLI 操作；生产级 DDL 仍需独立授权
alembic -c alembic.ini current
alembic -c alembic.ini heads
alembic -c alembic.ini history
alembic -c alembic.ini upgrade head
alembic -c alembic.ini downgrade base

# 或通过 CLI（内部调用真实 Alembic 实现）
nooshare migration current --json
nooshare migration history --json
nooshare migration upgrade
nooshare migration downgrade base
```

修改 `nooshare_core/schema/finance` 的 ORM 后生成新迁移：

```bash
alembic -c alembic.ini revision --autogenerate -m "describe finance change"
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

nooshare tunnel start [--json]
nooshare tunnel stop [--json]
nooshare tunnel status [--json]

nooshare rustfs check [--json]
nooshare rustfs buckets [--json]

nooshare migration current [--json]
nooshare migration history [--json]
nooshare migration upgrade [REVISION] [--json]
nooshare migration downgrade [REVISION] [--json]
```

退出码：成功为 `0`；运行失败、校验失败、`tunnel status` 未运行/未就绪为 `1`；
命令行用法或配置校验错误为 `2`。`--json` 输出结构化 JSON。CLI 不输出密码、
PSK、Access Key、Secret Key 或远程连接地址 / 端口 / endpoint / SNI。
`--json` 可以放在子命令前或叶子命令后，例如 `nooshare --json db check` 或
`nooshare db check --json`。

## Tunnel 使用示例

```python
from nooshare_core.config import load_settings
from nooshare_core.tunnel import TunnelConfig, TunnelManager

config = TunnelConfig.from_settings(load_settings().stunnel)
manager = TunnelManager(config)

status = manager.start()          # 启动并等待本地端口就绪
assert status.running and status.ready
assert manager.check_readiness()

current = manager.status()        # 包含 running / ready / state / pid
manager.stop()                    # 终止进程并清理 PSK / 配置文件
```

行为说明：

- 生成的 stunnel 配置只引用 PSK 文件，不包含 PSK secret；PSK 与配置文件权限为
  `0600`，运行目录为 `0700`。
- 同一 `runtime_dir` 重复启动会抛出 `TunnelAlreadyRunningError`（CLI 退出码 `1`），
  不会覆盖正在运行进程的凭据。
- 启动期间进程异常退出会抛出 `TunnelProcessExitedError`（带 returncode 和脱敏
  日志尾部）；端口未就绪超时抛出 `TunnelReadinessError`。
- 停止/启动失败会清理进程与 PSK/配置文件；日志不会输出 PSK 内容。
- CI 中的 `scripts/ci/pro_tunnel.py start|stop` 直接复用该模块，不依赖 GitHub
  Actions 专有 Python 包或环境。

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
- `integration_mock`：使用 moto 隔离 S3 / 本地 fake stunnel 进程的集成测试。
- `integration_local`：需要隔离、可销毁 PostgreSQL 数据库或本机可用 stunnel
  二进制的本地集成测试。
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
`nooshare_core/executor/pro_pg_request_public.pem`. Never commit the private
key. Read requests are read-only. Write requests roll back by default; a
commit requires both `commit: true` and `commit_confirmation: "COMMIT"`.
