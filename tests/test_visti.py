from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor

from notiziario.visti import Visti


def test_letture_e_scritture_concorrenti_su_8_worker(tmp_path):
    visti = Visti(tmp_path / "visti.json")
    for indice in range(200):
        visti.registra(f"guid:base:{indice}", "fonte", "titolo")
    barriera = threading.Barrier(8)

    def leggi():
        barriera.wait()
        for _ in range(300):
            assert isinstance(visti.ha_visti_feed("fonte"), bool)
            visti.ultimo_first_seen_feed("fonte")

    def scrivi(indice: int):
        barriera.wait()
        for numero in range(300):
            visti.registra(f"guid:{indice}:{numero}", "fonte", "titolo")

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(leggi) for _ in range(4)]
        futures += [pool.submit(scrivi, indice) for indice in range(4)]
        for future in futures:
            future.result()

    assert len(visti.visti) == 200 + 4 * 300
    visti.salva()
    dati = json.loads((tmp_path / "visti.json").read_text(encoding="utf-8"))
    assert len(dati["visti"]) == len(visti.visti)
