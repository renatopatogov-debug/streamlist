"""Roda o script de fumaça original (tests/test_smoke.py, ~180 verificações que dependem
de estado compartilhado) num processo à parte e exige zero falhas. Os testes novos vivem
em arquivos pytest próprios; este mantém a rede de segurança antiga sob o mesmo comando."""
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).with_name("test_smoke.py")


def test_legacy_smoke_script():
    r = subprocess.run([sys.executable, "-u", str(SCRIPT)], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=280)
    tail = "\n".join(r.stdout.splitlines()[-8:])
    assert r.returncode == 0, f"falhas no script de fumaça:\n{tail}"
