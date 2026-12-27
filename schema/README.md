# Schema Migrations

从 monorepo `modules/nooshare_db/migrations/versions/` 同步的 Alembic migration 文件。

## 来源

- 上游: `nooshare/modules/nooshare_db/migrations/versions/`
- 同步方式: 手动复制（后续考虑自动化）
- 最后同步: 2026-12-28

## Migration 链

| Revision | 描述 |
|----------|------|
| 0001 | market schema 初始（12 表 + 触发器） |
| 0002 | daily_bar HFQ 复权因子 |
| 0005 | P0 strategy/backtest 基础 |
| 0006-0015 | backtest universe, run identity, signal evaluation |
| 0016 | tong schema（股本变动） |
| 0017-0018 | experiment variant, signal evaluation window |
| 0019 | ju schema（聚宽数据） |
| 0020-0023 | research sources, finance ORM parity, gbbq PK, finance nullable pub_date |

## 用途

这些 migration 用于：
1. **CI 验证**: 在 disposable PostgreSQL 上重放 migration 链，验证 schema 完整性
2. **内网穿透测试**: 通过 stunnel 连接 Pro PG，验证实际数据库状态
3. **Schema 文档**: 作为 NooShare 数据仓库的权威 schema 定义

## 验证

```bash
# 本地 disposable PG 验证
docker run --rm -e POSTGRES_PASSWORD=test postgres:16
alembic upgrade head

# 通过 stunnel 连接 Pro PG
psql -h 127.0.0.1 -p 15432 -U nooshare -d nooshare
\dt market.*
```
