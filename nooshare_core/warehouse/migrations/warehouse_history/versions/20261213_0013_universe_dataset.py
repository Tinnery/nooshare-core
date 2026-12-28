r"""UniverseDataset: immutable historical universe header + membership intervals.

Revision ID: 0013_universe_dataset
Revises: 0012_evaluation_content_hash
Create Date: 2026-12-13

Strategy's research sample needs an identity of its own. Until now a run carried a
static ``universe`` JSON — "these listings, for the whole run" — which cannot
answer "was this listing in scope on the signal date?". These two tables store the
answer as an immutable, hash-identified artifact produced once and reused by any
number of theses:

  strategy_lab.universe_dataset     definition identity, inclusive date range,
                                    membership content hash, source fingerprints,
                                    builder semantics, exclusion audit trail
  strategy_lab.universe_membership  one half-open [valid_from, valid_to_exclusive)
                                    interval per (dataset, listing)

Semantics fixed here on purpose, because they are the part a consumer cannot
re-derive:

  * ``temporal_semantics`` is CHECKed to 'valid_time'. ``market.listing`` has no
    known_at / revision columns, so claiming bitemporal PIT would be a capability
    the data cannot support.
  * an empty dataset is refused (``member_interval_count >= 1``): "no listing
    matched" is a build failure to report, not a row to store.
  * identity digests must look like digests (hex64) and the commit like a commit,
    mirroring the ``verified_identity_is_real`` rule on strategy_run — a
    placeholder must not be storable as provenance.
  * intervals are half-open and non-empty; the delist day itself is a member day
    (user ruling 2026-12-13, evidence recorded in the Strategy task book).
  * published rows are immutable: a BEFORE UPDATE trigger rejects mutation, the
    same pattern revision 0008 established for backtest.*. Corrections publish a
    new dataset_id.

Overlap between two intervals of the same listing is NOT DB-enforced: this
PostgreSQL install ships no extensions (btree_gist unavailable — the same
limitation documented on market.listing_name_history), so no EXCLUDE constraint
is possible. The producer rejects overlap twice instead (Strategy writer and
UniverseDataset validator), and both paths are tested.

Additive and idempotent; safe to apply out-of-band on nooshare_dev.

Note on the trigger body: it uses ``RAISE EXCEPTION USING MESSAGE = ... || ...``
rather than ``RAISE EXCEPTION '... % ...', arg``. Alembic's offline ``--sql``
renderer escapes ``%`` to ``%%``, and PL/pgSQL then reads ``%%`` as a literal
percent, so a parameterised RAISE compiles but fails at fire time with "too many
parameters specified for RAISE" — exactly on the offline path nooshare_dev
requires (it carries no ledger table). Revision 0008 uses the same form.

Authorized-by: user (DEV DDL for strategy_lab.*; 2026-12-13, option (a))
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0013_universe_dataset"
down_revision: Union[str, None] = "0012_evaluation_content_hash"
branch_labels: Union[str, None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLES = ("universe_dataset", "universe_membership")

_CREATE = (
    """
    CREATE TABLE IF NOT EXISTS strategy_lab.universe_dataset (
        universe_dataset_id        UUID PRIMARY KEY,
        definition_id              TEXT NOT NULL,
        definition_version         TEXT NOT NULL,
        definition_sha256          TEXT NOT NULL,
        start_date                 DATE NOT NULL,
        end_date                   DATE NOT NULL,
        temporal_semantics         TEXT NOT NULL DEFAULT 'valid_time',
        membership_content_hash    TEXT NOT NULL,
        member_interval_count      BIGINT NOT NULL,
        distinct_listing_count     BIGINT NOT NULL,
        builder_semantics_version  TEXT NOT NULL,
        exclusion_summary          JSONB NOT NULL DEFAULT '{}'::jsonb,
        source_fingerprints        JSONB NOT NULL DEFAULT '[]'::jsonb,
        strategy_repo_commit_hash  TEXT NOT NULL,
        created_at                 TIMESTAMPTZ NOT NULL DEFAULT now(),
        CONSTRAINT universe_dataset_range_sane CHECK (end_date >= start_date),
        CONSTRAINT universe_dataset_definition_sha256_is_hex64
            CHECK (definition_sha256 ~ '^[0-9a-f]{64}$'),
        CONSTRAINT universe_dataset_content_hash_is_hex64
            CHECK (membership_content_hash ~ '^[0-9a-f]{64}$'),
        CONSTRAINT universe_dataset_commit_is_real
            CHECK (strategy_repo_commit_hash ~ '^[0-9a-f]{7,40}$'),
        CONSTRAINT universe_dataset_not_empty CHECK (member_interval_count >= 1),
        CONSTRAINT universe_dataset_has_listings CHECK (distinct_listing_count >= 1),
        CONSTRAINT universe_dataset_temporal_semantics_domain
            CHECK (temporal_semantics = 'valid_time')
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS strategy_lab.universe_membership (
        universe_dataset_id UUID NOT NULL
            REFERENCES strategy_lab.universe_dataset(universe_dataset_id),
        listing_id          UUID NOT NULL,
        valid_from          DATE NOT NULL,
        valid_to_exclusive  DATE,
        PRIMARY KEY (universe_dataset_id, listing_id, valid_from),
        CONSTRAINT universe_membership_interval_nonempty
            CHECK (valid_to_exclusive IS NULL OR valid_from < valid_to_exclusive)
    )
    """,
    """
    CREATE OR REPLACE FUNCTION strategy_lab.reject_universe_mutation()
    RETURNS trigger AS $fn$
    BEGIN
        RAISE EXCEPTION USING MESSAGE =
            'strategy_lab.' || TG_TABLE_NAME || ' is immutable once published: ' || TG_OP ||
            ' is rejected; publish a new universe_dataset_id instead of changing a published universe';
    END;
    $fn$ LANGUAGE plpgsql
    """,
    "COMMENT ON TABLE strategy_lab.universe_dataset IS "
    "'Immutable UniverseDataset header: definition identity, inclusive date range, "
    "membership content hash, source fingerprints and the exclusion audit trail. "
    "Valid-time only (no known-time column exists upstream). Published rows are "
    "never updated; a trigger rejects UPDATE. Corrections publish a new "
    "dataset_id.'",
    "COMMENT ON TABLE strategy_lab.universe_membership IS "
    "'Membership intervals of one UniverseDataset, half-open "
    "[valid_from, valid_to_exclusive). PK (dataset, listing, valid_from) also "
    "serves the only production read pattern — load every interval of a dataset "
    "once and cache it — so no extra date index is created. Immutable with the "
    "header; a trigger rejects UPDATE.'",
)


def upgrade() -> None:
    for statement in _CREATE:
        op.execute(statement)
    for table in TABLES:
        op.execute(
            f"DROP TRIGGER IF EXISTS no_silent_overwrite ON strategy_lab.{table}"
        )
        op.execute(
            f"CREATE TRIGGER no_silent_overwrite BEFORE UPDATE ON strategy_lab.{table} "
            "FOR EACH ROW EXECUTE FUNCTION strategy_lab.reject_universe_mutation()"
        )


def downgrade() -> None:
    for table in TABLES:
        op.execute(
            f"DROP TRIGGER IF EXISTS no_silent_overwrite ON strategy_lab.{table}"
        )
    # membership first: it holds the FK to the header
    for table in reversed(TABLES):
        op.execute(f"DROP TABLE IF EXISTS strategy_lab.{table} CASCADE")
    op.execute("DROP FUNCTION IF EXISTS strategy_lab.reject_universe_mutation()")
