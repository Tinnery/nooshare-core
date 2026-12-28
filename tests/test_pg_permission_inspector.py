from nooshare_core.config import EXPECTED_DATABASE
from nooshare_core.warehouse.executor.inspect_pg_permissions import validate_identity


def test_validate_identity_accepts_expected_database_and_login():
    validate_identity(
        {
            "database": EXPECTED_DATABASE,
            "current_user": "nooshare",
            "session_user": "nooshare",
            "transaction_read_only": "on",
        }
    )


def test_validate_identity_rejects_wrong_database():
    try:
        validate_identity(
            {
                "database": "postgres",
                "current_user": "nooshare",
                "session_user": "nooshare",
                "transaction_read_only": "on",
            }
        )
    except ValueError as error:
        assert str(error) == "UNEXPECTED_DATABASE"
    else:
        raise AssertionError("Expected identity validation to reject a different database")


def test_validate_identity_rejects_wrong_login_role():
    try:
        validate_identity(
            {
                "database": EXPECTED_DATABASE,
                "current_user": "ci",
                "session_user": "ci",
                "transaction_read_only": "on",
            }
        )
    except ValueError as error:
        assert str(error) == "UNEXPECTED_CURRENT_USER"
    else:
        raise AssertionError("Expected identity validation to reject a different login role")


def test_validate_identity_requires_read_only_transaction():
    try:
        validate_identity(
            {
                "database": EXPECTED_DATABASE,
                "current_user": "nooshare",
                "session_user": "nooshare",
                "transaction_read_only": "off",
            }
        )
    except ValueError as error:
        assert str(error) == "INSPECTION_TRANSACTION_NOT_READ_ONLY"
    else:
        raise AssertionError("Expected identity validation to require read-only mode")
