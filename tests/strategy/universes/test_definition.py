"""UniverseDefinition 与 Definition Catalog：身份、规范化、显式排除项。

重点是「排除项进入身份」：一个把 BSE 排除在外的定义与不排除的定义必须是不同的
`definition_sha256`，否则下游无法从哈希分辨研究样本范围。
"""

from __future__ import annotations

import pytest

from nooshare_core.strategy.universes import catalog
from nooshare_core.strategy.universes.catalog import A_SHARE_COMMON_STOCKS
from nooshare_core.strategy.universes.definition import UniverseDefinition


def _definition(**overrides) -> UniverseDefinition:
    kwargs: dict = {
        "definition_id": "test-universe",
        "version": "1",
        "asset_classes": ("stock",),
        "exchanges": ("sh", "sz"),
    }
    kwargs.update(overrides)
    return UniverseDefinition(**kwargs)


# --- normalization and identity -------------------------------------------


def test_tokens_are_normalized_so_input_order_does_not_change_identity():
    first = _definition(asset_classes=("stock",), exchanges=("sz", "sh"))
    second = _definition(asset_classes=("stock",), exchanges=("sh", "sz"))
    assert first.exchanges == ("sh", "sz")
    assert first.canonical() == second.canonical()
    assert first.definition_sha256() == second.definition_sha256()


def test_duplicate_tokens_are_refused_not_silently_deduped():
    with pytest.raises(ValueError, match="must not contain duplicates"):
        _definition(exchanges=("sh", "sh"))


@pytest.mark.parametrize(
    "kwargs, match",
    [
        ({"definition_id": ""}, "definition_id"),
        ({"definition_id": "Has_Underscore"}, "definition_id"),
        ({"definition_id": "-leading-dash"}, "definition_id"),
        ({"version": ""}, "version"),
        ({"version": "   "}, "version"),
        ({"asset_classes": ()}, "must not be empty"),
        ({"exchanges": ()}, "must not be empty"),
        ({"exchanges": ("SH",)}, "lowercase"),
        ({"exchanges": ("sh-sz",)}, "lowercase"),
        ({"exclusions": ("",)}, "non-empty string"),
    ],
)
def test_invalid_declarations_are_refused(kwargs, match):
    with pytest.raises(ValueError, match=match):
        _definition(**kwargs)


@pytest.mark.parametrize(
    "kwargs, error",
    [
        ({"asset_classes": "stock"}, TypeError),
        ({"exchanges": None}, TypeError),
        ({"exclusions": "no-bse"}, TypeError),
    ],
)
def test_wrong_container_types_are_refused(kwargs, error):
    with pytest.raises(error):
        _definition(**kwargs)


def test_hash_is_sensitive_to_every_declared_field():
    base = _definition(exclusions=("排除 BSE",), description="d")
    base_hash = base.definition_sha256()
    assert len(base_hash) == 64

    variants = [
        _definition(definition_id="other", exclusions=("排除 BSE",), description="d"),
        _definition(version="2", exclusions=("排除 BSE",), description="d"),
        _definition(asset_classes=("etf",), exchanges=("sh", "sz"), exclusions=("排除 BSE",), description="d"),
        _definition(exchanges=("sh",), exclusions=("排除 BSE",), description="d"),
        _definition(exclusions=(), description="d"),
        _definition(exclusions=("包含 BSE",), description="d"),
        _definition(exclusions=("排除 BSE",), description="other"),
    ]
    assert len({variant.definition_sha256() for variant in variants} | {base_hash}) == len(variants) + 1


def test_matches_only_accepts_declared_scope():
    definition = _definition()
    assert definition.matches("stock", "sh")
    assert definition.matches("stock", "sz")
    assert not definition.matches("stock", "bj")
    assert not definition.matches("etf", "sh")


# --- the built-in catalog --------------------------------------------------


def test_catalog_lists_the_builtin_definition():
    assert catalog.definition_ids() == ("a-share-common-stocks",)
    assert catalog.resolve("a-share-common-stocks") is A_SHARE_COMMON_STOCKS


def test_unknown_definition_lists_the_valid_ids():
    with pytest.raises(ValueError, match="unknown universe definition") as excinfo:
        catalog.resolve("a-share-everything")
    assert "a-share-common-stocks" in str(excinfo.value)


def test_duplicate_definition_id_is_refused_at_import_time():
    with pytest.raises(RuntimeError, match="duplicate definition_id"):
        catalog._build_catalog((A_SHARE_COMMON_STOCKS, A_SHARE_COMMON_STOCKS))


def test_bse_is_explicitly_excluded_from_the_builtin_definition():
    """用户裁决 2026-12-13：第一版排除 BSE，且必须写明原因。"""
    assert A_SHARE_COMMON_STOCKS.exchanges == ("sh", "sz")
    assert "bj" not in A_SHARE_COMMON_STOCKS.exchanges
    assert A_SHARE_COMMON_STOCKS.asset_classes == ("stock",)
    bse = [item for item in A_SHARE_COMMON_STOCKS.exclusions if "BSE" in item]
    assert len(bse) == 1
    # 排除理由必须是可核查的事实，不能只写"暂不支持"
    assert "listing_price_limit" in bse[0]
    assert "list_date" in bse[0]


def test_describe_is_serialisable_and_carries_the_hash():
    import json

    described = catalog.describe()
    text = json.dumps(described, ensure_ascii=False)  # must not raise
    assert len(described) == 1
    item = json.loads(text)[0]
    assert item["definition_id"] == "a-share-common-stocks"
    assert item["exchanges"] == ["sh", "sz"]
    assert item["definition_sha256"] == A_SHARE_COMMON_STOCKS.definition_sha256()
    assert len(item["exclusions"]) == 4
