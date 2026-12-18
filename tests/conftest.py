"""Fixtures do pytest. O app é importado UMA vez por sessão, com DATA_DIR temporário
(nada toca o banco/configurações reais) e sem sondagem de rede no arranque."""
import os
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_TMP = tempfile.TemporaryDirectory(prefix="stremmusic_pytest_", ignore_cleanup_errors=True)
os.environ["DATA_DIR"] = _TMP.name
os.environ.setdefault("YT_CLIENTS", "")
os.environ.setdefault("PROBE_ON_BOOT", "0")


@pytest.fixture(scope="session")
def A():
    import app
    return app


@pytest.fixture()
def client(A):
    from fastapi.testclient import TestClient
    return TestClient(A.app, client=("127.0.0.1", 50123))
