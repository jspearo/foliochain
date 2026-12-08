"""SCRAM-SHA-256 verifiers for the task 2 role passwords."""

import base64
import re

import pytest

from foliochain.task2.scram import alter_role_sql, check_password, scram_verifier

# Computed by Postgres 15 (CREATE ROLE ... PASSWORD 'fictional-vector-password') and read from pg_authid.
POSTGRES_VECTOR = (
    "SCRAM-SHA-256$4096:j3l2uNDD/ogp9zCYJRykPg==$60tvcxv4Mvb0ynA8pB5UXBoB6WD9DAZarj0Yaezyd3M="
    ":7SxxRfkNtyIvOQCRSNLQJWt4o9/kAuGsEc2UuvoSq4s="
)


def test_matches_a_verifier_computed_by_postgres():
    salt = base64.b64decode("j3l2uNDD/ogp9zCYJRykPg==")
    assert scram_verifier("fictional-vector-password", salt) == POSTGRES_VECTOR


def test_fresh_salt_each_time():
    one, two = scram_verifier("fictional-password"), scram_verifier("fictional-password")
    assert one != two
    assert re.fullmatch(r"SCRAM-SHA-256\$4096:[A-Za-z0-9+/=]{24}\$[A-Za-z0-9+/=]{44}:[A-Za-z0-9+/=]{44}", one)


@pytest.mark.parametrize("password", ["", "tab\there", "new\nline", "\u017dilina"])
def test_rejects_passwords_outside_printable_ascii(password):
    with pytest.raises(ValueError):
        check_password(password)


def test_alter_role_sql_holds_only_verifiers():
    sql = alter_role_sql({"foliochain_admin": "fictional-admin-pw", "foliochain_reader": "fictional-reader-pw"})
    assert "fictional-admin-pw" not in sql and "fictional-reader-pw" not in sql
    lines = sql.splitlines()
    assert [line.split()[2] for line in lines] == ["foliochain_admin", "foliochain_reader"]
    assert all(re.fullmatch(r"ALTER ROLE \w+ PASSWORD 'SCRAM-SHA-256\$[^']+';", line) for line in lines)
    with pytest.raises(ValueError):
        alter_role_sql({"x; DROP ROLE y": "fictional-pw"})
