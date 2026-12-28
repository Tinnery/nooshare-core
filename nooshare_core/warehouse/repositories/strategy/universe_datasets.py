"""Low-level PostgreSQL persistence for immutable UniverseDatasets."""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any

import psycopg
from psycopg.types.json import Jsonb


class UniverseDatasetConflictError(RuntimeError):
    """An existing universe_dataset_id was re-published."""


def read_header_row(db_url: str, dataset_id: uuid.UUID) -> tuple | None:
    with psycopg.connect(db_url) as conn:
        conn.read_only = True
        return conn.execute(
            """
            SELECT universe_dataset_id, definition_id, definition_version,
                   definition_sha256, start_date, end_date, temporal_semantics,
                   membership_content_hash, member_interval_count, distinct_listing_count,
                   builder_semantics_version, exclusion_summary, source_fingerprints,
                   strategy_repo_commit_hash, created_at
            FROM strategy_lab.universe_dataset
            WHERE universe_dataset_id = %s
            """,
            (dataset_id,),
        ).fetchone()


def read_membership_rows(db_url: str, dataset_id: uuid.UUID) -> list[tuple]:
    with psycopg.connect(db_url) as conn:
        conn.read_only = True
        return conn.execute(
            """
            SELECT listing_id, valid_from, valid_to_exclusive
            FROM strategy_lab.universe_membership
            WHERE universe_dataset_id = %s
            ORDER BY listing_id, valid_from
            """,
            (dataset_id,),
        ).fetchall()


def insert_universe_dataset(
    db_url: str,
    *,
    header: dict[str, Any],
    memberships: list[tuple[uuid.UUID, uuid.UUID, date, date | None]],
) -> None:
    dataset_id = uuid.UUID(str(header["universe_dataset_id"]))
    try:
        with psycopg.connect(db_url) as conn:
            existing = conn.execute(
                "SELECT 1 FROM strategy_lab.universe_dataset WHERE universe_dataset_id = %s",
                (dataset_id,),
            ).fetchone()
            if existing is not None:
                raise UniverseDatasetConflictError(
                    f"universe_dataset_id {str(dataset_id)!r} already exists; "
                    "published UniverseDatasets are immutable — publish the same "
                    "membership under a new dataset id"
                )
            conn.execute(
                """
                INSERT INTO strategy_lab.universe_dataset (
                    universe_dataset_id, definition_id, definition_version,
                    definition_sha256, start_date, end_date, temporal_semantics,
                    membership_content_hash, member_interval_count,
                    distinct_listing_count, builder_semantics_version,
                    exclusion_summary, source_fingerprints,
                    strategy_repo_commit_hash
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                )
                """,
                (
                    dataset_id,
                    header["definition_id"],
                    header["definition_version"],
                    header["definition_sha256"],
                    header["start_date"],
                    header["end_date"],
                    header["temporal_semantics"],
                    header["membership_content_hash"],
                    header["member_interval_count"],
                    header["distinct_listing_count"],
                    header["builder_semantics_version"],
                    Jsonb(header["exclusion_summary"]),
                    Jsonb(list(header["source_fingerprints"])),
                    header["strategy_repo_commit_hash"],
                ),
            )
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO strategy_lab.universe_membership (
                        universe_dataset_id, listing_id, valid_from, valid_to_exclusive
                    ) VALUES (%s, %s, %s, %s)
                    """,
                    memberships,
                )
            written = conn.execute(
                "SELECT count(*) FROM strategy_lab.universe_membership "
                "WHERE universe_dataset_id = %s",
                (dataset_id,),
            ).fetchone()[0]
            expected = int(header["member_interval_count"])
            if written != expected:
                raise RuntimeError(
                    f"database holds {written} membership rows for {dataset_id}, expected {expected}"
                )
            conn.commit()
    except psycopg.errors.UniqueViolation as exc:
        raise UniverseDatasetConflictError(
            f"universe_dataset_id {str(dataset_id)!r} already exists; "
            "published UniverseDatasets are immutable"
        ) from exc


__all__ = [
    "UniverseDatasetConflictError",
    "insert_universe_dataset",
    "read_header_row",
    "read_membership_rows",
]
