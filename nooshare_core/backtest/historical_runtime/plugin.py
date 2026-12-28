"""Plugin Contract — owned by Backtest, implemented by Strategy.

This is the ONLY static cross-repo surface between the two repos. The
dependency direction is strictly nooshare-strategy -> nooshare-backtest;
Backtest never imports a concrete Strategy package. Backtest defines this
Protocol, Strategy implements it, and the Plugin Artifact is the unit of
identity both sides refer to.

Who actually calls what (stated from the code, not from intent):

  * generate_signals(context) is called by **Strategy's** GenerateSignalRun
    Task, once per decision day, over contexts obtained from this repo's public
    Historical Runtime API. Backtest does NOT call it: the portfolio path
    consumes the published Signal Dataset through SignalDatasetReader and
    never re-runs signal generation.
  * manage_positions(context, portfolio_snapshot) is defined by the
    **PortfolioAwarePlugin** Protocol (contract v3). Plugins that implement it
    receive the current PortfolioSnapshot and return TradeIntents expressing
    position management intent. The Backtest Host converts these intents into
    executable Orders through the Canonical Execution Kernel, applying T+1
    rules and A-share market semantics. Plugins that do not implement it are
    signal-only plugins and remain valid StrategyPlugins under contract v2 or v3.

Contract invariants enforced by tests/historical_runtime and by Strategy's
own pre-publish validation:
  - The Plugin may read ONLY the decision context handed to it. It must not
    touch a database, load future bars, or mutate Host state.
  - generate_signals is deterministic: same context + same plugin state ->
    same signals, in a stable order.
  - Every returned Signal carries the StrategyRun identity it belongs to and the
    decision date of the context that produced it (no future-dated signals).
  - Plugin NEVER creates Orders directly. It returns TradeIntents (EXIT/HOLD)
    which the Host converts to Orders through the Canonical Kernel.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from nooshare_core.backtest.historical_runtime.context import DecisionContext
from nooshare_core.backtest.historical_runtime.models import (
    PortfolioSnapshot,
    Signal,
    TradeIntent,
)

PLUGIN_CONTRACT_VERSION = "3"
"""Version of the Strategy Plugin Contract owned by this repository.

Strategy records it as contract_version on every StrategyRun, so a consumer
can tell which contract a Plugin Artifact was built against. Bump only on a
contract-breaking change to the Protocol below.

Version history:
  1 - generate_signals(context: AsOfContext): single-listing contexts only.
  2 - generate_signals(context: DecisionContext): the generic read-only
      decision context, satisfied by both AsOfContext (one listing) and
      CrossSectionContext (a Universe on one decision day), so one Plugin
      implementation serves both modes. No member was added or removed.
  3 - Introduced PortfolioAwarePlugin Protocol with
      manage_positions(context, portfolio_snapshot). The base
      StrategyPlugin Protocol is unchanged from v2; signal-only plugins
      remain valid. Portfolio-aware plugins return Sequence[TradeIntent]
      (EXIT/HOLD), NOT Orders. The Host converts intents to Orders.
"""

PORTFOLIO_AWARE_SINCE_CONTRACT_VERSION = "3"
"""The first contract version under which ``manage_positions`` may exist.

An artifact whose StrategyRun records a lower ``contract_version`` was built
before the member existed. It is a valid signal-only plugin and MUST NOT be
probed for ``manage_positions`` (not even with ``getattr``): a v2 artifact
cannot have it, and pretending otherwise would let a Host silently run a
position-management path that the pinned artifact never implemented.
"""

SUPPORTED_CONTRACT_VERSIONS: tuple[str, ...] = ("1", "2", "3")
"""Contract versions this Host can load, oldest first.

The Host accepts artifacts built against any version up to its own. An
artifact declaring a newer version than ``PLUGIN_CONTRACT_VERSION`` was built
against a contract this Host does not know and is rejected at Preflight —
never loaded on the assumption that "newer is compatible".
"""


class ContractVersionError(ValueError):
    """The artifact's contract version is unknown to, or incompatible with, this Host."""


class PluginContractViolation(RuntimeError):
    """The loaded Plugin broke the contract at call time.

    Raised by the Host adapter — never swallowed — when ``manage_positions``
    returns something that is not a ``TradeIntent`` (an ``Order``, a ``Fill``, a
    dict, ``None``...). Signal / Trade Intent / Order are three different
    things; a Plugin that hands back an Order has taken over a Host
    responsibility and the run must stop, not continue on a guessed mapping.
    """

    def __init__(self, plugin_id: str, index: int, value: object) -> None:
        super().__init__(
            f"plugin {plugin_id!r} manage_positions returned "
            f"{type(value).__name__} at position {index}; only TradeIntent "
            "(EXIT / HOLD) is accepted — the Host creates Orders"
        )


def contract_version_is_loadable(artifact_contract_version: str | None) -> bool:
    """True when this Host can load an artifact built against that version.

    ``None`` means the StrategyRun did not record a contract version. That is
    not a v1 artifact; it is an artifact whose contract identity is unknown,
    and an unknown identity is not loadable.
    """
    return artifact_contract_version in SUPPORTED_CONTRACT_VERSIONS


def contract_version_allows_manage_positions(artifact_contract_version: str | None) -> bool:
    """True when the recorded contract version is one that *could* declare
    ``manage_positions``.

    This is a necessary, not sufficient, condition: the version says the
    member may exist, the loaded object says whether it does. Both must agree
    before the Host calls ``manage_positions``.
    """
    return (
        artifact_contract_version is not None
        and artifact_contract_version in SUPPORTED_CONTRACT_VERSIONS
        and int(artifact_contract_version)
        >= int(PORTFOLIO_AWARE_SINCE_CONTRACT_VERSION)
    )


def check_contract_version(
    artifact_contract_version: str | None,
    *,
    require_portfolio_aware: bool,
) -> None:
    """Preflight gate for the contract identity recorded on a StrategyRun.

    Raises ``ContractVersionError`` with an explicit reason when:

    * the version is missing (unknown identity — not treated as v1);
    * the version is newer than this Host knows;
    * a portfolio-aware run is requested but the artifact was built against a
      contract that has no ``manage_positions`` member.

    A signal-only run over a v1 / v2 artifact passes: those plugins remain
    valid and are never asked for the new capability.
    """
    if artifact_contract_version is None:
        raise ContractVersionError(
            "StrategyRun records no plugin contract_version; the artifact's "
            "contract identity is unknown and cannot be loaded"
        )
    if not contract_version_is_loadable(artifact_contract_version):
        raise ContractVersionError(
            f"artifact contract_version {artifact_contract_version!r} is not "
            f"supported by this Host (contract {PLUGIN_CONTRACT_VERSION}; "
            f"supported: {', '.join(SUPPORTED_CONTRACT_VERSIONS)})"
        )
    if require_portfolio_aware and not contract_version_allows_manage_positions(
        artifact_contract_version
    ):
        raise ContractVersionError(
            f"artifact contract_version {artifact_contract_version!r} predates "
            f"manage_positions (introduced in contract "
            f"{PORTFOLIO_AWARE_SINCE_CONTRACT_VERSION}); a signal-only artifact "
            "cannot drive a portfolio-aware run"
        )


@runtime_checkable
class StrategyPlugin(Protocol):
    """A strategy signal generator driven once per decision point.

    The caller is Strategy's GenerateSignalRun Task. It invokes
    generate_signals once per decision day, after that day's bar has closed,
    passing a strictly as-of context. The Plugin returns the batch of research
    Signals it wants to publish for that decision point (may be empty). Signals
    are research observations only — they are NOT orders and carry no quantity,
    price, or account state.
    """

    def plugin_id(self) -> str:
        """Stable plugin identifier (e.g. "sma-cross")."""
        ...

    def plugin_version(self) -> str:
        """Plugin version string (e.g. "0.1.0")."""
        ...

    def generate_signals(self, context: DecisionContext) -> Sequence[Signal]:
        """Produce signals from the as-of decision context.

        Args:
            context: Read-only view for a single decision day. It exposes only
                bars up to and including context.as_of_date for the listings
                in context.listing_ids.

        Returns:
            Signals decided at context.as_of_date (possibly empty). The
            order must be deterministic for a given context and plugin state.
        """
        ...


@runtime_checkable
class PortfolioAwarePlugin(StrategyPlugin, Protocol):
    """A portfolio-aware strategy plugin that can manage positions.

    Introduced in contract v3. Plugins that implement this Protocol receive the
    current PortfolioSnapshot and return TradeIntents expressing position
    management intent (EXIT or HOLD). The Backtest Host converts these intents
    into executable Orders through the Canonical Execution Kernel.

    The base StrategyPlugin Protocol is unchanged; signal-only plugins remain
    valid under v3.

    The caller is the portfolio-aware backtest runtime. It invokes
    manage_positions once per decision day, after generate_signals has
    been called (if the plugin also implements signal generation). The plugin
    may read the portfolio snapshot but must not mutate it.

    CRITICAL: Plugin returns TradeIntent, NOT Order. The semantic separation is:
      - TradeIntent: Strategy-layer expression of intent (EXIT/HOLD + reason)
      - Order: Execution-layer instrument created by Host/Kernel
    """

    def manage_positions(
        self,
        context: DecisionContext,
        portfolio_snapshot: PortfolioSnapshot,
    ) -> Sequence[TradeIntent]:
        """Express position management intent based on current state and context.

        Args:
            context: Read-only view for a single decision day. Same semantics
                as generate_signals.
            portfolio_snapshot: Point-in-time snapshot of cash and positions
                as of context.as_of_date. The snapshot is read-only; the
                Plugin must not mutate it.

        Returns:
            TradeIntents expressing position management intent (possibly empty).
            Each intent is either EXIT (with optional reason) or HOLD.
            The Host converts these intents into executable Orders through
            the Canonical Execution Kernel, applying T+1 rules and A-share
            market semantics.

            The Plugin must NOT create Orders directly.
        """
        ...
