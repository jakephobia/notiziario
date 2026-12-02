"""Scritture JSON atomiche: file temporaneo nella stessa directory e os.replace."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any


def scrivi_json_atomico(percorso: str | Path, dati: Any) -> None:
    """Scrive ``dati`` come JSON senza lasciare il file di destinazione a metà."""
    path = Path(percorso)
    path.parent.mkdir(parents=True, exist_ok=True)
    testo = json.dumps(dati, ensure_ascii=False, indent=2) + "\n"
    fd, temporaneo = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    tmp_path = Path(temporaneo)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(testo)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
