"""Sealed provenance for historical market clocks (B1 stage 0, hardened).

Threat model (aligned with the accepted boundary): this design stops callers
that only pass data and cannot execute arbitrary in-process Python, import
private symbols, or fabricate a call stack, from forging source evidence. It
binds a clock to its source product / calendar source with a process-private
issuer secret (HMAC), a content digest, and a caller-module real-file check.

It does NOT defend against a caller that can execute arbitrary Python inside
the same process (monkey-patching, reading a closure, importing private names,
crafting sys.modules entries, or faking frames). No Python-level gate can do
that; such isolation requires a separate process and an external signature,
which is outside this design's scope.

The token and HMAC secret live only in a closure, are never module symbols and
never cross a process boundary. Seals are therefore valid only within the
process that issued them.
"""
from __future__ import annotations

import hashlib
import hmac
import importlib
import inspect
import json
import re
import secrets
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

TrustDomain = Literal["loader", "test_fixture"]

_LOADER_MODULE_NAME = "nooshare_core.backtest.historical_runtime.market_loader"
_TEST_FIXTURE_MODULE_NAMES = frozenset(
    {
        "tests.backtest.builders.trusted_clock_factory",
        "tests.backtest.builders.b0_market_inputs",
    }
)
_HEX64 = re.compile(r"^[0-9a-f]{64}$")

_TRUSTED_FILES_CACHE: tuple[frozenset[str], frozenset[str]] | None = None


def __getattr__(name: str) -> Any:
    """Fail closed on any attempt to reach private sealing material by name."""
    raise AttributeError(
        f"module has no attribute {name!r}; sealing material is process-private"
    )


def _caller_identity() -> tuple[str, str]:
    """Return (module name, real absolute file path) of issue_clock_seal's caller.

    The module name is recovered by reverse identity lookup in ``sys.modules``
    against the caller frame's own globals dict, not by reading the writable
    ``__name__`` string. A caller that merely rewrites ``__name__`` cannot pass.
    The real file path comes from the registered module object's ``__file__``;
    if either lookup fails, the identity is empty and issuance fails closed.
    """
    frame = inspect.currentframe()
    try:
        # 0 = helper, 1 = issue_clock_seal, 2 = the real caller.
        caller = frame.f_back.f_back if frame is not None and frame.f_back is not None else None
        if caller is None:
            return "", ""
        globals_dict = caller.f_globals
        module_name = ""
        for registered_name, module in tuple(sys.modules.items()):
            if module is None:
                continue
            if getattr(module, "__dict__", None) is globals_dict:
                module_name = registered_name
                break
        if not module_name:
            return "", ""
        module_file = globals_dict.get("__file__")
        if not isinstance(module_file, str):
            return module_name, ""
        try:
            return module_name, str(Path(module_file).resolve(strict=True))
        except (OSError, TypeError, ValueError):
            return module_name, ""
    finally:
        del frame


def _trusted_files() -> tuple[frozenset[str], frozenset[str]]:
    """Resolve trusted issuers' real file paths once, lazily (avoids import cycles)."""
    global _TRUSTED_FILES_CACHE
    if _TRUSTED_FILES_CACHE is None:
        loader_paths: set[str] = set()
        try:
            loader = importlib.import_module(_LOADER_MODULE_NAME)
            if loader.__file__ is not None:
                loader_paths.add(str(Path(loader.__file__).resolve(strict=True)))
        except (ImportError, OSError, TypeError, ValueError):
            pass
        fixture_paths: set[str] = set()
        for name in _TEST_FIXTURE_MODULE_NAMES:
            try:
                module = importlib.import_module(name)
                if module.__file__ is not None:
                    fixture_paths.add(str(Path(module.__file__).resolve(strict=True)))
            except (ImportError, OSError, TypeError, ValueError):
                continue
        _TRUSTED_FILES_CACHE = (
            frozenset(loader_paths),
            frozenset(fixture_paths),
        )
    return _TRUSTED_FILES_CACHE


def _canonical_clock_content(
    *,
    source_product: str,
    calendar_source: str,
    bar_store: Any,
    calendar: Any,
) -> str:
    """Deterministic serialization of everything a seal binds to."""
    rows = [
        {
            "listing_id": bar.listing_id,
            "trade_date": bar.trade_date.isoformat(),
            "open": str(bar.open),
            "high": str(bar.high),
            "low": str(bar.low),
            "close": str(bar.close),
            "volume": int(bar.volume),
        }
        for bar in bar_store.all_bars()
    ]
    content = {
        "bars": rows,
        "trading_days": [day.isoformat() for day in calendar.trading_days],
        "source_product": source_product,
        "calendar_source": calendar_source,
    }
    return json.dumps(content, sort_keys=True, default=str, separators=(",", ":"))


@dataclass(frozen=True, slots=True)
class ProvenanceSeal:
    """Sealed evidence of a clock's source product and calendar source.

    Field values alone are not sufficient to pass :func:`verify`: the private
    token and HMAC signature are checked against process-local secrets.
    """

    source_product: str
    calendar_source: str
    content_digest: str
    trust_domain: TrustDomain
    _token: object
    issuer_signature: str

    def __post_init__(self) -> None:
        if self.trust_domain not in ("loader", "test_fixture"):
            raise ValueError(f"unsupported trust_domain {self.trust_domain!r}")
        if not isinstance(self.content_digest, str) or not _HEX64.fullmatch(
            self.content_digest
        ):
            raise ValueError("content_digest must be a sha256 hex digest")
        if not isinstance(self.issuer_signature, str) or not _HEX64.fullmatch(
            self.issuer_signature
        ):
            raise ValueError("issuer_signature must be a sha256 hex digest")


def _build_provenance_api():
    """Create the only holders of the seal token and the HMAC secret."""
    token = object()
    issuer_secret = secrets.token_bytes(32)

    def issue_clock_seal(
        *,
        source_product: str,
        calendar_source: str,
        bar_store: Any,
        calendar: Any,
        trust_domain: TrustDomain,
    ) -> ProvenanceSeal:
        """Mint a seal; callable only from a whitelisted real module file."""
        caller_name, caller_file = _caller_identity()
        loader_files, fixture_files = _trusted_files()
        if trust_domain == "loader":
            if caller_name != _LOADER_MODULE_NAME or caller_file not in loader_files:
                raise ValueError(
                    "loader seals may only be issued by the market loader module"
                )
        elif trust_domain == "test_fixture":
            if (
                caller_name not in _TEST_FIXTURE_MODULE_NAMES
                or caller_file not in fixture_files
            ):
                raise ValueError(
                    "test_fixture seals may only be issued by trusted test builders"
                )
        else:
            raise ValueError(f"unsupported trust_domain {trust_domain!r}")

        canonical = _canonical_clock_content(
            source_product=source_product,
            calendar_source=calendar_source,
            bar_store=bar_store,
            calendar=calendar,
        )
        encoded = canonical.encode("utf-8")
        digest = hashlib.sha256(encoded).hexdigest()
        signature = hmac.new(
            issuer_secret,
            encoded + b"|" + trust_domain.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return ProvenanceSeal(
            source_product=source_product,
            calendar_source=calendar_source,
            content_digest=digest,
            trust_domain=trust_domain,
            _token=token,
            issuer_signature=signature,
        )

    def verify(clock: Any) -> bool:
        """True only if the clock still carries a validly issued matching seal."""
        seal = getattr(clock, "seal", None)
        if not isinstance(seal, ProvenanceSeal) or seal._token is not token:
            return False
        canonical = _canonical_clock_content(
            source_product=clock.source_product,
            calendar_source=clock.calendar_source,
            bar_store=clock.bar_store,
            calendar=clock.calendar,
        )
        encoded = canonical.encode("utf-8")
        if hashlib.sha256(encoded).hexdigest() != seal.content_digest:
            return False
        expected_signature = hmac.new(
            issuer_secret,
            encoded + b"|" + seal.trust_domain.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(expected_signature, seal.issuer_signature):
            return False
        if (
            seal.source_product != clock.source_product
            or seal.calendar_source != clock.calendar_source
        ):
            return False
        return True

    def verify_test_clock(clock: Any) -> bool:
        """Verification entry for differential tests using test_fixture seals.

        This is never called by the production execution gate.
        """
        seal = getattr(clock, "seal", None)
        if not isinstance(seal, ProvenanceSeal) or seal.trust_domain != "test_fixture":
            return False
        return verify(clock)

    return issue_clock_seal, verify, verify_test_clock


issue_clock_seal, verify, verify_test_clock = _build_provenance_api()

__all__ = [
    "ProvenanceSeal",
    "TrustDomain",
    "issue_clock_seal",
    "verify",
    "verify_test_clock",
]
