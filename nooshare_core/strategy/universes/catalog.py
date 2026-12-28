"""内置 Universe Definition 的静态索引。

与 Thesis Catalog 同一套纪律：字面量、确定性顺序、无数据库注册表、无自动发现、
无生命周期框架。Definition 的版本由 Git Commit 追踪——改范围就升 ``version``，
不就地修改一个已经被 Dataset 引用过的定义。

排除项写在 Definition 身份里（进入 ``definition_sha256``），不写在注释里：
"没说的部分"最容易被下游读成"包含"。
"""

from __future__ import annotations

from nooshare_core.strategy.universes.definition import UniverseDefinition

A_SHARE_COMMON_STOCKS = UniverseDefinition(
    definition_id="a-share-common-stocks",
    version="1",
    asset_classes=("stock",),
    exchanges=("sh", "sz"),
    description=(
        "A 股普通股票历史研究范围（上交所 / 深交所），按上市与退市生命周期"
        "计算逐日成员区间；退市日含当日（valid_to_exclusive = delist_date + 1）。"
    ),
    exclusions=(
        (
            "BSE 明确排除（exchange_code='bj'，用户裁决 2026-12-13）：602 只 bj stock "
            "在 market.listing_price_limit 中零覆盖，strict 策略下每个 security-day 都是 "
            "UNKNOWN 会全部拒单；且 602 只全部缺 list_date（其中 357 只有日线），无法计算 "
            "成员起始日。补齐这两项后另立 Definition 版本纳入。"
        ),
        (
            "非 stock 资产类（bond / etf / block / index / repo / bstock）：market.listing "
            "中这些类别的 list_date / delist_date 全为 NULL，没有生命周期事实可用。"
        ),
        (
            "缺 list_date 的 sh/sz stock（实测 25 只，均无日线）：按 missing_list_date "
            "排除并计数，不用首根日线伪造上市日。"
        ),
        (
            "ST / 风险警示状态、上市交易日门槛、成交额、市值、指数成分、行业成分、"
            "动态策略筛选：第一版不支持。"
        ),
    ),
)

_DEFINITIONS: tuple[UniverseDefinition, ...] = (A_SHARE_COMMON_STOCKS,)


def _build_catalog(
    definitions: tuple[UniverseDefinition, ...],
) -> dict[str, UniverseDefinition]:
    catalog: dict[str, UniverseDefinition] = {}
    for definition in definitions:
        if definition.definition_id in catalog:
            raise RuntimeError(
                f"duplicate definition_id in the universe catalog: "
                f"{definition.definition_id!r}"
            )
        catalog[definition.definition_id] = definition
    return catalog


CATALOG: dict[str, UniverseDefinition] = _build_catalog(_DEFINITIONS)


def definition_ids() -> tuple[str, ...]:
    """Catalog 键，按声明顺序（确定性，非排序）。"""
    return tuple(definition.definition_id for definition in _DEFINITIONS)


def resolve(definition_id: str) -> UniverseDefinition:
    """按 ID 取 Definition，取不到就报错并列出可用值。"""
    try:
        return CATALOG[definition_id]
    except KeyError:
        raise ValueError(
            f"unknown universe definition {definition_id!r}; "
            f"available: {', '.join(definition_ids())}"
        ) from None


def describe() -> tuple[dict[str, object], ...]:
    """每个 Definition 的可序列化描述（供 CLI 列出与 Dataset 元数据引用）。"""
    return tuple(
        {
            "definition_id": definition.definition_id,
            "version": definition.version,
            "asset_classes": list(definition.asset_classes),
            "exchanges": list(definition.exchanges),
            "exclusions": list(definition.exclusions),
            "description": definition.description,
            "definition_sha256": definition.definition_sha256(),
        }
        for definition in _DEFINITIONS
    )


__all__ = [
    "A_SHARE_COMMON_STOCKS",
    "CATALOG",
    "definition_ids",
    "describe",
    "resolve",
]
