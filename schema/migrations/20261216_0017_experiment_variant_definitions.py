"""Experiment / Variant definition tables and immutable StrategyRun binding.

Revision ID: 0017_experiment_variant_definitions
Revises: 0016_tong_schema

Only the new *_definition tables are managed here. Legacy
experiment / experiment_variant / experiment_run are deliberately
not inspected, renamed, rewritten or dropped.
"""

from typing import Sequence, Union

from alembic import op
from sqlalchemy import text

revision: str = "0017_exp_variant_defs"
down_revision: Union[str, None] = "0016_tong_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLE_COLUMNS = {
    "experiment_definition": {
        "experiment_id": "text",
        "experiment_key": "text",
        "name": "text",
        "description": "text",
        "research_question": "text",
        "hypothesis": "text",
        "comparison_dimensions": "jsonb",
        "research_scope": "jsonb",
        "definition_version": "text",
        "created_source": "text",
        "created_at": "timestamp with time zone",
    },
    "experiment_variant_definition": {
        "variant_id": "text",
        "experiment_id": "text",
        "variant_key": "text",
        "name": "text",
        "plugin_id": "text",
        "plugin_version": "text",
        "param_schema_version": "text",
        "params": "jsonb",
        "params_sha256": "text",
        "change_description": "text",
        "created_at": "timestamp with time zone",
    },
}

_CONSTRAINTS = {
    "pk_experiment_definition",
    "uq_experiment_definition_experiment_key",
    "ck_experiment_definition_experiment_id_nonblank",
    "ck_experiment_definition_experiment_key_nonblank",
    "ck_experiment_definition_name_nonblank",
    "ck_experiment_definition_research_question_nonblank",
    "ck_experiment_definition_hypothesis_nonblank",
    "ck_experiment_definition_comparison_dimensions_array",
    "ck_experiment_definition_research_scope_object",
    "ck_experiment_definition_definition_version_nonblank",
    "ck_experiment_definition_created_source_nonblank",
    "pk_experiment_variant_definition",
    "fk_exp_variant_experiment",
    "uq_experiment_variant_definition_experiment_variant_key",
    "uq_experiment_variant_definition_experiment_variant_id",
    "ck_experiment_variant_definition_variant_id_nonblank",
    "ck_experiment_variant_definition_experiment_id_nonblank",
    "ck_experiment_variant_definition_variant_key_nonblank",
    "ck_experiment_variant_definition_name_nonblank",
    "ck_experiment_variant_definition_plugin_id_nonblank",
    "ck_experiment_variant_definition_plugin_version_nonblank",
    "ck_experiment_variant_definition_param_schema_version_nonblank",
    "ck_experiment_variant_definition_params_object",
    "ck_experiment_variant_definition_params_sha256_hex64",
    "ck_experiment_variant_definition_change_description_nonblank",
    "ck_strategy_run_experiment_variant_pair",
    "fk_strategy_run_experiment_variant_definition",
}
_INDEXES = {
    "ix_experiment_variant_definition_experiment_id",
    "ix_strategy_run_experiment_started",
    "ix_strategy_run_variant_started",
}
_TRIGGERS = {
    "experiment_definition_immutable",
    "experiment_variant_definition_immutable",
    "strategy_run_variant_binding",
}
_FUNCTIONS = {
    "reject_experiment_definition_mutation",
    "validate_strategy_run_variant_binding",
}


def _installed_objects(conn):
    tables = set(
        conn.execute(
            text(
                "SELECT c.relname FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'strategy_lab' AND c.relkind IN ('r', 'p') "
                "AND c.relname IN ('experiment_definition', 'experiment_variant_definition')"
            )
        ).scalars()
    )
    constraints = set(
        conn.execute(
            text(
                "SELECT con.conname FROM pg_constraint con "
                "JOIN pg_class rel ON rel.oid = con.conrelid "
                "JOIN pg_namespace ns ON ns.oid = rel.relnamespace "
                "WHERE ns.nspname = 'strategy_lab' AND con.conname = ANY(:names)"
            ),
            {"names": sorted(_CONSTRAINTS)},
        ).scalars()
    )
    indexes = set(
        conn.execute(
            text(
                "SELECT indexname FROM pg_indexes WHERE schemaname = 'strategy_lab' "
                "AND indexname = ANY(:names)"
            ),
            {"names": sorted(_INDEXES)},
        ).scalars()
    )
    triggers = set(
        conn.execute(
            text(
                "SELECT tg.tgname FROM pg_trigger tg "
                "JOIN pg_class rel ON rel.oid = tg.tgrelid "
                "JOIN pg_namespace ns ON ns.oid = rel.relnamespace "
                "WHERE ns.nspname = 'strategy_lab' AND NOT tg.tgisinternal "
                "AND tg.tgname = ANY(:names)"
            ),
            {"names": sorted(_TRIGGERS)},
        ).scalars()
    )
    functions = set(
        conn.execute(
            text(
                "SELECT p.proname FROM pg_proc p "
                "JOIN pg_namespace ns ON ns.oid = p.pronamespace "
                "WHERE ns.nspname = 'strategy_lab' AND p.proname = ANY(:names)"
            ),
            {"names": sorted(_FUNCTIONS)},
        ).scalars()
    )
    return tables, constraints, indexes, triggers, functions


def _validate_complete_install(conn):
    tables, constraints, indexes, triggers, functions = _installed_objects(conn)
    expected_tables = set(_TABLE_COLUMNS)
    if tables != expected_tables:
        raise RuntimeError(
            "0017 installed-state table mismatch; "
            f"missing={sorted(expected_tables - tables)}, "
            f"unexpected={sorted(tables - expected_tables)}"
        )

    actual_columns = {}
    rows = conn.execute(
        text(
            "SELECT table_name, column_name, data_type "
            "FROM information_schema.columns "
            "WHERE table_schema = 'strategy_lab' AND table_name = ANY(:tables)"
        ),
        {"tables": sorted(expected_tables)},
    ).all()
    for table_name, column_name, data_type in rows:
        actual_columns.setdefault(table_name, {})[column_name] = data_type
    if actual_columns != _TABLE_COLUMNS:
        raise RuntimeError(
            "0017 installed-state column/type mismatch; "
            f"expected={_TABLE_COLUMNS!r}, actual={actual_columns!r}"
        )

    for label, expected, actual in (
        ("constraints", _CONSTRAINTS, constraints),
        ("indexes", _INDEXES, indexes),
        ("triggers", _TRIGGERS, triggers),
        ("functions", _FUNCTIONS, functions),
    ):
        if expected != actual:
            raise RuntimeError(
                f"0017 installed-state {label} mismatch; "
                f"missing={sorted(expected - actual)}, "
                f"unexpected={sorted(actual - expected)}"
            )

    definitions = {
        row[0]: row[1]
        for row in conn.execute(
            text(
                "SELECT p.proname, pg_get_functiondef(p.oid) "
                "FROM pg_proc p JOIN pg_namespace ns ON ns.oid = p.pronamespace "
                "WHERE ns.nspname = 'strategy_lab' AND p.proname = ANY(:names)"
            ),
            {"names": sorted(_FUNCTIONS)},
        ).all()
    }
    run_guard = definitions["validate_strategy_run_variant_binding"]
    if (
        "IS DISTINCT FROM" not in run_guard
        or "params_sha256" not in run_guard
        or "plugin_version" not in run_guard
        or "param_schema_version" not in run_guard
    ):
        raise RuntimeError("0017 installed StrategyRun binding guard is mismatched")
    if "RAISE EXCEPTION" not in definitions["reject_experiment_definition_mutation"]:
        raise RuntimeError("0017 installed definition immutability guard is mismatched")


def _preflight(conn):
    tables, constraints, indexes, triggers, functions = _installed_objects(conn)
    if not (tables or constraints or indexes or triggers or functions):
        linked = conn.execute(
            text(
                "SELECT EXISTS (SELECT 1 FROM strategy_lab.strategy_run "
                "WHERE experiment_id IS NOT NULL OR variant_id IS NOT NULL)"
            )
        ).scalar_one()
        if linked:
            raise RuntimeError(
                "0017 first-install refused: strategy_run already contains "
                "non-NULL Experiment / Variant identities; audit their mapping "
                "before introducing definition foreign keys"
            )
        return "absent"

    # A complete installation is a validated no-op on replay, even when
    # Variant-bound StrategyRuns now exist. Partial installs fail closed.
    _validate_complete_install(conn)
    return "complete"


def _add_strategy_run_constraint(name: str, ddl: str) -> None:
    op.execute(
        f"""
        DO $do$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = '{name}'
                  AND conrelid = 'strategy_lab.strategy_run'::regclass
            ) THEN
                ALTER TABLE strategy_lab.strategy_run ADD CONSTRAINT {name} {ddl};
            END IF;
        END
        $do$
        """
    )


def upgrade() -> None:
    conn = op.get_bind()
    if _preflight(conn) == "complete":
        return

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS strategy_lab.experiment_definition (
            experiment_id TEXT NOT NULL,
            experiment_key TEXT NOT NULL,
            name TEXT NOT NULL,
            description TEXT,
            research_question TEXT NOT NULL,
            hypothesis TEXT NOT NULL,
            comparison_dimensions JSONB NOT NULL DEFAULT '[]'::jsonb,
            research_scope JSONB NOT NULL DEFAULT '{}'::jsonb,
            definition_version TEXT NOT NULL,
            created_source TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT pk_experiment_definition PRIMARY KEY (experiment_id),
            CONSTRAINT uq_experiment_definition_experiment_key UNIQUE (experiment_key),
            CONSTRAINT ck_experiment_definition_experiment_id_nonblank
                CHECK (btrim(experiment_id) <> ''),
            CONSTRAINT ck_experiment_definition_experiment_key_nonblank
                CHECK (btrim(experiment_key) <> ''),
            CONSTRAINT ck_experiment_definition_name_nonblank CHECK (btrim(name) <> ''),
            CONSTRAINT ck_experiment_definition_research_question_nonblank
                CHECK (btrim(research_question) <> ''),
            CONSTRAINT ck_experiment_definition_hypothesis_nonblank
                CHECK (btrim(hypothesis) <> ''),
            CONSTRAINT ck_experiment_definition_comparison_dimensions_array
                CHECK (jsonb_typeof(comparison_dimensions) = 'array'),
            CONSTRAINT ck_experiment_definition_research_scope_object
                CHECK (jsonb_typeof(research_scope) = 'object'),
            CONSTRAINT ck_experiment_definition_definition_version_nonblank
                CHECK (btrim(definition_version) <> ''),
            CONSTRAINT ck_experiment_definition_created_source_nonblank
                CHECK (btrim(created_source) <> '')
        )
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS strategy_lab.experiment_variant_definition (
            variant_id TEXT NOT NULL,
            experiment_id TEXT NOT NULL,
            variant_key TEXT NOT NULL,
            name TEXT NOT NULL,
            plugin_id TEXT NOT NULL,
            plugin_version TEXT NOT NULL,
            param_schema_version TEXT NOT NULL,
            params JSONB NOT NULL,
            params_sha256 TEXT NOT NULL,
            change_description TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT pk_experiment_variant_definition PRIMARY KEY (variant_id),
            CONSTRAINT fk_exp_variant_experiment
                FOREIGN KEY (experiment_id)
                REFERENCES strategy_lab.experiment_definition (experiment_id)
                ON DELETE RESTRICT,
            CONSTRAINT uq_experiment_variant_definition_experiment_variant_key
                UNIQUE (experiment_id, variant_key),
            CONSTRAINT uq_experiment_variant_definition_experiment_variant_id
                UNIQUE (experiment_id, variant_id),
            CONSTRAINT ck_experiment_variant_definition_variant_id_nonblank
                CHECK (btrim(variant_id) <> ''),
            CONSTRAINT ck_experiment_variant_definition_experiment_id_nonblank
                CHECK (btrim(experiment_id) <> ''),
            CONSTRAINT ck_experiment_variant_definition_variant_key_nonblank
                CHECK (btrim(variant_key) <> ''),
            CONSTRAINT ck_experiment_variant_definition_name_nonblank
                CHECK (btrim(name) <> ''),
            CONSTRAINT ck_experiment_variant_definition_plugin_id_nonblank
                CHECK (btrim(plugin_id) <> ''),
            CONSTRAINT ck_experiment_variant_definition_plugin_version_nonblank
                CHECK (btrim(plugin_version) <> ''),
            CONSTRAINT ck_experiment_variant_definition_param_schema_version_nonblank
                CHECK (btrim(param_schema_version) <> ''),
            CONSTRAINT ck_experiment_variant_definition_params_object
                CHECK (jsonb_typeof(params) = 'object'),
            CONSTRAINT ck_experiment_variant_definition_params_sha256_hex64
                CHECK (params_sha256 ~ '^[0-9a-f]{64}$'),
            CONSTRAINT ck_experiment_variant_definition_change_description_nonblank
                CHECK (btrim(change_description) <> '')
        )
        """
    )
    op.execute(
        "COMMENT ON TABLE strategy_lab.experiment_definition IS "
        "'Immutable Strategy-owned research question and comparison boundary; not a run or execution configuration.'"
    )
    op.execute(
        "COMMENT ON TABLE strategy_lab.experiment_variant_definition IS "
        "'Immutable Strategy-owned Experiment child fixing Plugin identity and canonical parameter snapshot.'"
    )

    _add_strategy_run_constraint(
        "ck_strategy_run_experiment_variant_pair",
        "CHECK ((experiment_id IS NULL AND variant_id IS NULL) "
        "OR (experiment_id IS NOT NULL AND variant_id IS NOT NULL))",
    )
    _add_strategy_run_constraint(
        "fk_strategy_run_experiment_variant_definition",
        "FOREIGN KEY (experiment_id, variant_id) "
        "REFERENCES strategy_lab.experiment_variant_definition (experiment_id, variant_id) "
        "ON DELETE RESTRICT",
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_experiment_variant_definition_experiment_id "
        "ON strategy_lab.experiment_variant_definition (experiment_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_strategy_run_experiment_started "
        "ON strategy_lab.strategy_run (experiment_id, started_at, strategy_run_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_strategy_run_variant_started "
        "ON strategy_lab.strategy_run (variant_id, started_at, strategy_run_id)"
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION strategy_lab.reject_experiment_definition_mutation()
        RETURNS trigger AS $fn$
        BEGIN
            RAISE EXCEPTION USING MESSAGE =
                'strategy_lab.' || TG_TABLE_NAME || ' is immutable once published: '
                || TG_OP || ' is rejected; create a new definition identity';
        END;
        $fn$ LANGUAGE plpgsql
        """
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION strategy_lab.validate_strategy_run_variant_binding()
        RETURNS trigger AS $fn$
        DECLARE
            variant strategy_lab.experiment_variant_definition%ROWTYPE;
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                IF OLD.experiment_id IS DISTINCT FROM NEW.experiment_id
                   OR OLD.variant_id IS DISTINCT FROM NEW.variant_id THEN
                    RAISE EXCEPTION USING MESSAGE =
                        'StrategyRun Experiment / Variant identity cannot be attached, detached or rebound';
                END IF;

                IF OLD.variant_id IS NOT NULL AND (
                    OLD.plugin_id IS DISTINCT FROM NEW.plugin_id
                    OR OLD.plugin_version IS DISTINCT FROM NEW.plugin_version
                    OR OLD.param_schema_version IS DISTINCT FROM NEW.param_schema_version
                    OR OLD.params IS DISTINCT FROM NEW.params
                    OR OLD.result_summary->>'params_sha256'
                       IS DISTINCT FROM NEW.result_summary->>'params_sha256'
                ) THEN
                    RAISE EXCEPTION USING MESSAGE =
                        'Variant-bound StrategyRun Plugin and parameter identity is immutable';
                END IF;
            END IF;

            IF NEW.variant_id IS NOT NULL THEN
                SELECT * INTO variant
                FROM strategy_lab.experiment_variant_definition
                WHERE experiment_id = NEW.experiment_id
                  AND variant_id = NEW.variant_id;
                IF NOT FOUND THEN
                    RAISE EXCEPTION USING MESSAGE =
                        'StrategyRun references a missing or mismatched ExperimentVariant definition';
                END IF;
                IF NEW.plugin_id IS DISTINCT FROM variant.plugin_id
                   OR NEW.plugin_version IS DISTINCT FROM variant.plugin_version
                   OR NEW.param_schema_version IS DISTINCT FROM variant.param_schema_version
                   OR NEW.params IS DISTINCT FROM variant.params
                   OR NEW.result_summary->>'params_sha256'
                      IS DISTINCT FROM variant.params_sha256 THEN
                    RAISE EXCEPTION USING MESSAGE =
                        'StrategyRun Plugin / parameters / params_sha256 do not match its ExperimentVariant';
                END IF;
            END IF;
            RETURN NEW;
        END;
        $fn$ LANGUAGE plpgsql
        """
    )

    op.execute(
        "DROP TRIGGER IF EXISTS experiment_definition_immutable ON strategy_lab.experiment_definition"
    )
    op.execute(
        "CREATE TRIGGER experiment_definition_immutable "
        "BEFORE UPDATE OR DELETE ON strategy_lab.experiment_definition "
        "FOR EACH ROW EXECUTE FUNCTION strategy_lab.reject_experiment_definition_mutation()"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS experiment_variant_definition_immutable "
        "ON strategy_lab.experiment_variant_definition"
    )
    op.execute(
        "CREATE TRIGGER experiment_variant_definition_immutable "
        "BEFORE UPDATE OR DELETE ON strategy_lab.experiment_variant_definition "
        "FOR EACH ROW EXECUTE FUNCTION strategy_lab.reject_experiment_definition_mutation()"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS strategy_run_variant_binding ON strategy_lab.strategy_run"
    )
    op.execute(
        "CREATE TRIGGER strategy_run_variant_binding "
        "BEFORE INSERT OR UPDATE ON strategy_lab.strategy_run "
        "FOR EACH ROW EXECUTE FUNCTION strategy_lab.validate_strategy_run_variant_binding()"
    )
    _validate_complete_install(conn)


def downgrade() -> None:
    # Remove only 0017-owned objects; preserve revision 0013's Universe function.
    op.execute(
        "DROP TRIGGER IF EXISTS strategy_run_variant_binding ON strategy_lab.strategy_run"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS experiment_variant_definition_immutable "
        "ON strategy_lab.experiment_variant_definition"
    )
    op.execute(
        "DROP TRIGGER IF EXISTS experiment_definition_immutable "
        "ON strategy_lab.experiment_definition"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS strategy_lab.validate_strategy_run_variant_binding()"
    )
    op.execute(
        "DROP FUNCTION IF EXISTS strategy_lab.reject_experiment_definition_mutation()"
    )
    op.execute(
        "ALTER TABLE strategy_lab.strategy_run "
        "DROP CONSTRAINT IF EXISTS fk_strategy_run_experiment_variant_definition"
    )
    op.execute(
        "ALTER TABLE strategy_lab.strategy_run "
        "DROP CONSTRAINT IF EXISTS ck_strategy_run_experiment_variant_pair"
    )
    for index in ("ix_strategy_run_variant_started", "ix_strategy_run_experiment_started"):
        op.execute(f"DROP INDEX IF EXISTS strategy_lab.{index}")
    op.execute("DROP TABLE IF EXISTS strategy_lab.experiment_variant_definition")
    op.execute("DROP TABLE IF EXISTS strategy_lab.experiment_definition")
