"""Create/adopt the finance schema tables owned by nooshare-core.

Revision ID: 0001_finance_schema
Revises:
Create Date: 2026-12-28

Safety semantics for adopted tables:
- existing tables are structurally validated before any DDL;
- ownership is recorded in public.nooshare_core_finance_table_ownership;
- downgrade drops only tables proven to have been created by this revision;
- adopted or unknown-previously-existing tables are preserved;
- incompatible existing tables fail closed with no changes.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0001_finance_schema"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCHEMA = "finance"
OWNERSHIP_TABLE = "nooshare_core_finance_table_ownership"
TABLES = (
    "balance_sheet",
    "income_statement",
    "cash_flow",
    "quarterly_report",
)


def _table_exists(table_name: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(table_name, schema=SCHEMA)


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(), nullable=True, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(), nullable=True, server_default=sa.text("now()")),
    ]


def _table_columns(table_name: str) -> list[sa.Column]:
    if table_name == "balance_sheet":
        return [
            sa.Column("code", sa.String(length=12), nullable=False, comment="证券代码"),
            sa.Column("report_date", sa.Date(), nullable=False, comment="报告期"),
            sa.Column("pub_date", sa.Date(), nullable=True, comment="披露日"),
            sa.Column("total_assets", sa.Numeric(), nullable=True, comment="总资产"),
            sa.Column("current_assets", sa.Numeric(), nullable=True, comment="流动资产"),
            sa.Column("fixed_assets", sa.Numeric(), nullable=True, comment="固定资产"),
            sa.Column("cash_and_equivalents", sa.Numeric(), nullable=True, comment="货币资金"),
            sa.Column("total_liabilities", sa.Numeric(), nullable=True, comment="总负债"),
            sa.Column("current_liabilities", sa.Numeric(), nullable=True, comment="流动负债"),
            sa.Column("long_term_liabilities", sa.Numeric(), nullable=True, comment="长期负债"),
            sa.Column("shareholders_equity", sa.Numeric(), nullable=True, comment="股东权益"),
            sa.Column("minority_interest", sa.Numeric(), nullable=True, comment="少数股东权益"),
            *_timestamps(),
        ]
    if table_name == "income_statement":
        return [
            sa.Column("code", sa.String(length=12), nullable=False, comment="证券代码"),
            sa.Column("report_date", sa.Date(), nullable=False, comment="报告期"),
            sa.Column("pub_date", sa.Date(), nullable=True, comment="披露日"),
            sa.Column("revenue", sa.Numeric(), nullable=True, comment="营业总收入"),
            sa.Column("operating_revenue", sa.Numeric(), nullable=True, comment="营业收入"),
            sa.Column("interest_income", sa.Numeric(), nullable=True, comment="利息收入"),
            sa.Column("fee_income", sa.Numeric(), nullable=True, comment="手续费收入"),
            sa.Column("operating_cost", sa.Numeric(), nullable=True, comment="营业成本"),
            sa.Column("operating_expense", sa.Numeric(), nullable=True, comment="营业费用"),
            sa.Column("interest_expense", sa.Numeric(), nullable=True, comment="利息支出"),
            sa.Column("gross_profit", sa.Numeric(), nullable=True, comment="毛利润"),
            sa.Column("operating_profit", sa.Numeric(), nullable=True, comment="营业利润"),
            sa.Column("net_profit", sa.Numeric(), nullable=True, comment="净利润"),
            sa.Column("net_profit_parent", sa.Numeric(), nullable=True, comment="归母净利润"),
            sa.Column("eps", sa.Numeric(precision=10, scale=4), nullable=True, comment="每股收益"),
            *_timestamps(),
        ]
    if table_name == "cash_flow":
        return [
            sa.Column("code", sa.String(length=12), nullable=False, comment="证券代码"),
            sa.Column("report_date", sa.Date(), nullable=False, comment="报告期"),
            sa.Column("pub_date", sa.Date(), nullable=True, comment="披露日"),
            sa.Column("operating_cash_flow", sa.Numeric(), nullable=True, comment="经营活动现金流"),
            sa.Column("investing_cash_flow", sa.Numeric(), nullable=True, comment="投资活动现金流"),
            sa.Column("financing_cash_flow", sa.Numeric(), nullable=True, comment="筹资活动现金流"),
            sa.Column("net_cash_flow", sa.Numeric(), nullable=True, comment="现金净增加额"),
            sa.Column("cash_equivalents_end", sa.Numeric(), nullable=True, comment="期末现金等价物"),
            *_timestamps(),
        ]
    if table_name == "quarterly_report":
        return [
            sa.Column("code", sa.String(length=12), nullable=False, comment="证券代码"),
            sa.Column("report_date", sa.Date(), nullable=False, comment="报告期"),
            sa.Column("eps", sa.Numeric(precision=20, scale=4), nullable=True, comment="每股收益"),
            sa.Column(
                "roe", sa.Numeric(precision=20, scale=4), nullable=True, comment="净资产收益率(%)"
            ),
            sa.Column("revenue", sa.Numeric(), nullable=True, comment="营业收入(年初至今累计)"),
            sa.Column(
                "revenue_yoy",
                sa.Numeric(precision=20, scale=4),
                nullable=True,
                comment="营收同比(%)",
            ),
            sa.Column("net_profit", sa.Numeric(), nullable=True, comment="净利润(年初至今累计)"),
            sa.Column(
                "net_profit_yoy",
                sa.Numeric(precision=20, scale=4),
                nullable=True,
                comment="净利同比(%)",
            ),
            *_timestamps(),
        ]
    raise KeyError(table_name)


COMMENTS = {
    "balance_sheet": "资产负债表快照；PK (code, report_date)，ingestion snapshot_replace 写入。",
    "income_statement": "利润表快照；PK (code, report_date)，ingestion snapshot_replace 写入。",
    "cash_flow": "现金流量表快照；PK (code, report_date)，ingestion snapshot_replace 写入。",
    "quarterly_report": "季度业绩快报；PK (code, report_date)，ingestion upsert_rows 只增不删。",
}


def _type_signature(type_: sa.types.TypeEngine) -> tuple:
    if isinstance(type_, sa.String):
        return ("string", getattr(type_, "length", None))
    if isinstance(type_, sa.Numeric):
        return ("numeric", getattr(type_, "precision", None), getattr(type_, "scale", None))
    if isinstance(type_, sa.DateTime):
        return ("datetime", bool(getattr(type_, "timezone", False)))
    if isinstance(type_, sa.Date):
        return ("date",)
    if isinstance(type_, sa.Integer):
        return ("integer",)
    if isinstance(type_, sa.Boolean):
        return ("boolean",)
    return (type(type_).__name__,)


def _validate_existing_table(table_name: str) -> None:
    inspector = sa.inspect(op.get_bind())
    actual_cols = {c["name"]: c for c in inspector.get_columns(table_name, schema=SCHEMA)}
    expected_cols = _table_columns(table_name)
    expected_names = {c.name for c in expected_cols}
    if set(actual_cols) != expected_names:
        raise RuntimeError(
            f"finance.{table_name} has incompatible columns: "
            f"missing={sorted(expected_names - set(actual_cols))}, "
            f"unexpected={sorted(set(actual_cols) - expected_names)}"
        )
    actual_pk = set(inspector.get_pk_constraint(table_name, schema=SCHEMA).get("constrained_columns") or ())
    expected_pk = {"code", "report_date"}
    if actual_pk != expected_pk:
        raise RuntimeError(
            f"finance.{table_name} primary key mismatch: "
            f"expected={sorted(expected_pk)}, actual={sorted(actual_pk)}"
        )
    for col in expected_cols:
        actual = actual_cols[col.name]
        if bool(actual["nullable"]) != bool(col.nullable):
            raise RuntimeError(
                f"finance.{table_name}.{col.name} nullability mismatch: "
                f"expected={col.nullable}, actual={actual['nullable']}"
            )
        if _type_signature(actual["type"]) != _type_signature(col.type):
            raise RuntimeError(
                f"finance.{table_name}.{col.name} type mismatch: "
                f"expected={_type_signature(col.type)}, actual={_type_signature(actual['type'])}"
            )


def _ensure_ownership_table() -> None:
    op.execute(
        f"""
        CREATE TABLE IF NOT EXISTS public.{OWNERSHIP_TABLE} (
            table_name TEXT PRIMARY KEY,
            created_by_migration BOOLEAN NOT NULL,
            recorded_at TIMESTAMPTZ NOT NULL DEFAULT now()
        )
        """
    )


def _record_ownership(table_name: str, created: bool, *, overwrite: bool = False) -> None:
    conn = op.get_bind()
    if overwrite:
        conn.execute(
            sa.text(
                f"INSERT INTO public.{OWNERSHIP_TABLE} "
                "(table_name, created_by_migration) VALUES (:name, :created) "
                "ON CONFLICT (table_name) DO UPDATE "
                "SET created_by_migration = EXCLUDED.created_by_migration"
            ),
            {"name": table_name, "created": created},
        )
    else:
        conn.execute(
            sa.text(
                f"INSERT INTO public.{OWNERSHIP_TABLE} "
                "(table_name, created_by_migration) VALUES (:name, :created) "
                "ON CONFLICT (table_name) DO NOTHING"
            ),
            {"name": table_name, "created": created},
        )


def upgrade() -> None:
    # Validate all pre-existing finance tables before doing any DDL.
    existing = {name for name in TABLES if _table_exists(name)}
    for name in sorted(existing):
        _validate_existing_table(name)

    op.execute("CREATE SCHEMA IF NOT EXISTS finance")
    _ensure_ownership_table()

    for table_name in TABLES:
        if table_name in existing:
            _record_ownership(table_name, False)
            continue
        op.create_table(
            table_name,
            *_table_columns(table_name),
            sa.PrimaryKeyConstraint("code", "report_date", name=f"pk_{table_name}"),
            schema=SCHEMA,
            comment=COMMENTS[table_name],
        )
        _record_ownership(table_name, True, overwrite=True)


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    ownership_exists = inspector.has_table(OWNERSHIP_TABLE, schema="public")
    ownership: dict[str, bool] = {}
    if ownership_exists:
        rows = op.get_bind().execute(
            sa.text(
                f"SELECT table_name, created_by_migration FROM public.{OWNERSHIP_TABLE}"
            )
        ).fetchall()
        ownership = {row[0]: bool(row[1]) for row in rows}

    # Drop only tables proven to be created by this revision. Adopted or
    # unknown-previously-existing tables are preserved.
    for table_name in reversed(TABLES):
        if not _table_exists(table_name):
            continue
        if ownership.get(table_name) is True:
            op.drop_table(table_name, schema=SCHEMA)

    if ownership_exists:
        op.execute(f"DROP TABLE IF EXISTS public.{OWNERSHIP_TABLE}")
