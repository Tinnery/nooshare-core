# nooshare-data

NooShare 数据仓库 — schema、参考数据、隧道管理。

## 职责

- 数据库 schema 与 migrations
- 参考数据（CSV/JSON）
- stunnel 内网穿透管理（连接 Pro 主机的 PG 和 RustFS）
- 统一配置管理

## 快速开始

```bash
# 安装 UV（如未安装）
curl -LsSf https://astral.sh/uv/install.sh | sh

# 安装依赖
uv sync

# 复制环境变量模板
cp .env.example .env
# 编辑 .env 填入实际值

# 运行 CLI
uv run nooshare-data --help
```

## 目录结构

```
nooshare-data/
├── nooshare_data/      # Python 包
│   ├── config.py       # 统一配置
│   ├── tunnel.py       # stunnel 隧道管理
│   └── cli.py          # CLI 入口
├── schema/             # 数据库 schema / migrations
├── reference/          # 参考数据
├── scripts/            # 运维脚本
└── tests/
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
`nooshare_data/executor/pro_pg_request_public.pem`. Never commit the private
key. Read requests are read-only. Write requests roll back by default; a
commit requires both `commit: true` and `commit_confirmation: "COMMIT"`.
