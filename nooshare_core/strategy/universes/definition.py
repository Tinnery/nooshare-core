"""UniverseDefinition — 研究范围的身份，不是某个 Thesis 的参数。

一个 Definition 描述「研究对象是哪一类证券」，本身不带运行日期：同一个 Definition
可以用不同日期范围生成多个 UniverseDataset。

范围条件与**显式排除项**都进入规范化序列化，所以「排除 BSE」与「不排除 BSE」是两个
不同身份（``definition_sha256`` 不同），不会在下游被混为一谈——排除必须写在身份里，
不能只写在文档里。

取值域不由本模块复制：``exchange_code`` / ``asset_class`` 的合法值由
``market.listing`` 的 CHECK 约束拥有（sh/sz/bj；stock/bond/etf/block/index/repo/bstock）。
这里只校验格式，复制一份取值域迟早与上游分叉；取值写错的后果由 Builder 的匹配计数
和「空 Dataset 拒绝发布」暴露出来。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

_DEFINITION_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_TOKEN_RE = re.compile(r"^[a-z0-9_]+$")


def _normalize_tokens(field_name: str, values: object) -> tuple[str, ...]:
    """去重、排序、校验格式；顺序不影响身份，所以规范化后必须稳定。"""
    if isinstance(values, str) or not isinstance(values, (tuple, list)):
        raise TypeError(
            f"{field_name} must be a tuple of strings, got {type(values).__name__}"
        )
    if not values:
        raise ValueError(f"{field_name} must not be empty")
    cleaned: list[str] = []
    for value in values:
        if not isinstance(value, str) or not _TOKEN_RE.fullmatch(value):
            raise ValueError(
                f"{field_name} entries must be lowercase [a-z0-9_] tokens, got {value!r}"
            )
        cleaned.append(value)
    if len(set(cleaned)) != len(cleaned):
        raise ValueError(f"{field_name} must not contain duplicates: {sorted(cleaned)}")
    return tuple(sorted(cleaned))


@dataclass(frozen=True)
class UniverseDefinition:
    """研究范围的不可变声明。

    ``exclusions`` 是被排除范围的**显式声明**（人类可读，进入哈希）：股票池最容易
    出的错是"没说的部分"被读成"包含"，所以排除项必须写在身份里而不是只写在注释里。
    """

    definition_id: str
    version: str
    asset_classes: tuple[str, ...]
    exchanges: tuple[str, ...]
    exclusions: tuple[str, ...] = ()
    description: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.definition_id, str) or not _DEFINITION_ID_RE.fullmatch(
            self.definition_id
        ):
            raise ValueError(
                "definition_id must match ^[a-z0-9][a-z0-9-]*$, "
                f"got {self.definition_id!r}"
            )
        if not isinstance(self.version, str) or not self.version.strip():
            raise ValueError("version must be a non-empty string")
        if isinstance(self.exclusions, str) or not isinstance(
            self.exclusions, (tuple, list)
        ):
            raise TypeError("exclusions must be a tuple of strings")
        object.__setattr__(
            self, "asset_classes", _normalize_tokens("asset_classes", self.asset_classes)
        )
        object.__setattr__(self, "exchanges", _normalize_tokens("exchanges", self.exchanges))
        object.__setattr__(self, "exclusions", tuple(self.exclusions))
        if any(not isinstance(item, str) or not item.strip() for item in self.exclusions):
            raise ValueError("every exclusion must be a non-empty string")

    def matches(self, asset_class: str, exchange: str) -> bool:
        """一个证券事实是否落在本 Definition 声明的范围内。"""
        return asset_class in self.asset_classes and exchange in self.exchanges

    def canonical(self) -> dict[str, object]:
        """确定性序列化（键有序、无多余空白），是哈希的唯一输入。"""
        return {
            "definition_id": self.definition_id,
            "version": self.version,
            "asset_classes": list(self.asset_classes),
            "exchanges": list(self.exchanges),
            "exclusions": list(self.exclusions),
            "description": self.description,
        }

    def definition_sha256(self) -> str:
        canonical = json.dumps(
            self.canonical(), sort_keys=True, ensure_ascii=False, separators=(",", ":")
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


__all__ = ["UniverseDefinition"]
