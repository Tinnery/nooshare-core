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
