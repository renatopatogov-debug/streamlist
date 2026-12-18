"""Roda o script de fumaça original (tests/test_smoke.py, ~180 verificações que dependem
de estado compartilhado) num processo à parte e exige zero falhas. Os testes novos vivem
em arquivos pytest próprios; este mantém a rede de segurança antiga sob o mesmo comando."""
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).with_name("test_smoke.py")


def test_legacy_smoke_script(tmp_path):
    # Saída em ARQUIVO, não em pipe: um processo neto que sobreviva (ex.: servidor de PO Token)
    # herda o pipe e deixaria o subprocess.run esperando para sempre.
    log = tmp_path / "smoke.log"
    with open(log, "wb") as out:
        r = subprocess.run([sys.executable, "-u", str(SCRIPT)], stdout=out, stderr=subprocess.STDOUT,
                           timeout=200)
    tail = "\n".join(log.read_text(encoding="utf-8", errors="replace").splitlines()[-12:])
    assert r.returncode == 0, f"falhas no script de fumaça:\n{tail}"
