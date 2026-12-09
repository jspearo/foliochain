"""Repo checks for task 2: no API key and no literal password in task2/ or .env.example; compose hardening."""

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
TASK2 = ROOT / "task2"
API_KEY = "sk-" + "ant-"  # split so that this file does not match a repo-wide search itself
SECRET_NAME = r"[\w.-]*(?:password|passwd|pwd|secret|token)"
# NAME = 'literal' / NAME: "literal" anywhere, and an unquoted NAME=value / NAME: value at the start of a line
# (.env, YAML, shell). A variable, a call or an empty value is not a literal.
LITERAL_ASSIGNMENTS = (
    re.compile(rf"(?i)\b{SECRET_NAME}\s*[:=]\s*(['\"])(?!\1)[^'\"\n$]+\1"),
    re.compile(rf"(?im)^[ \t]*(?:-[ \t]*)?(?:export[ \t]+)?{SECRET_NAME}[ \t]*[:=][ \t]*[^\s'\"$#{{(\[][^\s]*"),
)


def checked_files() -> list[Path]:
    files = (p for p in TASK2.rglob("*") if p.is_file() and "__pycache__" not in p.parts)
    return sorted(files) + [ROOT / ".env.example"]


def problems(text: str) -> list[str]:
    found = ["Claude API key prefix"] if API_KEY in text else []
    for pattern in LITERAL_ASSIGNMENTS:
        found += [f"literal password assignment {m.group(0).split()[0]!r}..." for m in pattern.finditer(text)]
    return found


@pytest.mark.parametrize(
    "text",
    [
        f"key = '{API_KEY}fictional'",
        "POSTGRES_PASSWORD=fictional",
        "  POSTGRES_PASSWORD: fictional",
        "      - POSTGRES_PASSWORD=fictional",
        "$password = 'fictional'",
        'db_password: "fictional"',
        "export PGPASSWORD=fictional",
        "ALTER ROLE x PASSWORD 'fictional';".replace("PASSWORD ", "PASSWORD = "),
    ],
)
def test_the_check_finds_literals(text):
    assert problems(text)


@pytest.mark.parametrize(
    "text",
    [
        "$password = New-StackPassword",
        "POSTGRES_PASSWORD_FILE: /proc/sys/kernel/random/uuid",
        "FOLIOCHAIN_POSTGRES_PORT=",
        "IFS= read -r PGPASSWORD && export PGPASSWORD && exec psql",
        "$passwords[$role] = $password",
        "password: $null",
    ],
)
def test_the_check_ignores_non_literals(text):
    assert not problems(text)


def test_no_api_key_or_literal_password_in_task2_or_env_example():
    files = checked_files()
    assert TASK2 / "docker-compose.yml" in files and TASK2 / "db" / "seed.sql" in files
    found = {str(p.relative_to(ROOT)): problems(p.read_text(encoding="utf-8")) for p in files}
    assert {path: lines for path, lines in found.items() if lines} == {}


def test_compose_pins_images_binds_localhost_and_passes_no_secret():
    compose = yaml.safe_load((TASK2 / "docker-compose.yml").read_text(encoding="utf-8"))
    assert compose["name"] == "foliochain"
    assert set(compose["services"]) == {"postgres", "langflow"}
    assert set(compose["volumes"]) == {"postgres-data", "langflow-data"}
    defaults = {"postgres": "5432", "langflow": "7860"}
    for name, service in compose["services"].items():
        image, _, tag = service["image"].partition(":")
        assert re.fullmatch(r"\d+\.\d+(\.\d+)?", tag), f"{name}: image tag {tag!r} is not an exact version"
        for port in service.get("ports", []):
            assert port.startswith("127.0.0.1:"), f"{name}: port {port} is not bound to 127.0.0.1"
            variable = f"FOLIOCHAIN_{name.upper()}_PORT"
            assert port == f"127.0.0.1:${{{variable}:-{defaults[name]}}}:{defaults[name]}"
            assert f"{variable}=" in (ROOT / ".env.example").read_text(encoding="utf-8")
        assert "env_file" not in service and "build" not in service
        for key in service.get("environment", {}):
            assert not re.search(r"(?i)password$|secret|token|key$|database_url", key), f"{name}: {key}"
        volumes = [v.split(":")[0] for v in service["volumes"]]
        assert f"{name}-data" in volumes
    assert compose["services"]["postgres"]["environment"]["POSTGRES_PASSWORD_FILE"] == "/proc/sys/kernel/random/uuid"
    # The owner/admin credentials stay with Postgres (tests/test_task2_langflow.py checks this in detail).
    assert "foliochain_admin" not in str(compose["services"]["langflow"].get("environment", {})).lower()


def test_pg_hba_requires_scram_for_every_tcp_login():
    rules = [
        line.split()
        for line in (TASK2 / "db" / "pg_hba.conf").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert rules == [["local", "all", "all", "trust"], ["host", "all", "all", "all", "scram-sha-256"]]
