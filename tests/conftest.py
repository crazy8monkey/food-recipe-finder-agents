"""Shared test setup. Tests never read the real .env, never reach AWS (moto fakes DynamoDB),
and never touch data/: every script path is pointed at a temporary folder."""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import mapper  # noqa: E402

REGION = "us-east-1"


@pytest.fixture(autouse=True)
def no_real_env(monkeypatch):
    """Fake AWS credentials and no .env loading, for every test."""
    import envfile
    monkeypatch.setattr(envfile, "load_dotenv", lambda *a, **k: False)   # every script's .env loading
    monkeypatch.setattr(mapper, "load_env", lambda explicit=None: [])
    for k in ("AWS_PROFILE", "AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN", "RECIPE_TABLE", "BRAND_TABLE",
              "INGREDIENT_TABLE", "DB_REGION_NAME"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.setenv("AWS_CONFIG_FILE", "/nonexistent")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/nonexistent")


@pytest.fixture
def aws():
    from moto import mock_aws
    with mock_aws():
        import boto3
        yield boto3.resource("dynamodb", region_name=REGION)


def make_table(db, name, key="brand_id"):
    return db.create_table(TableName=name, KeySchema=[{"AttributeName": key, "KeyType": "HASH"}],
                           AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"}],
                           BillingMode="PAY_PER_REQUEST")
