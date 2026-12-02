from __future__ import annotations

import json
import re
from datetime import datetime

import pytest

from helpers import crea_articolo, crea_cluster
from notiziario import traduzione as modulo_traduzione
from notiziario.config import carica_impostazioni
from notiziario.copione import _contiene_stopword_inglese, genera_copione, prepara_materiale
from notiziario.selezione import NotiziaSelezionata
from notiziario.tempo import ROMA
from notiziario.traduzione import TraduzioneError, prepara_selezioni_italiane


def selezione(ordine, titolo, sommario, categoria="mondo"):
    cluster = crea_cluster([crea_articolo(titolo, sommario=sommario, categoria=categoria)])
    return NotiziaSelezionata(
        cluster=cluster,
        copertina=ordine <= 2,
        ordine=ordine,
        parole_target=100,
        blocco="copertina" if ordine <= 2 else "secondaria",
    )


def inglesi():
    return [
        selezione(1, "Australian politics live", "The government said the election was close."),
        selezione(2, "Fire breaks out at popular tourist site", "Police and fire crews were at the scene."),
        selezione(3, "Jensen Huang's reported affair", "The company has not commented on the report."),
    ]


def italiane():
    return [
        selezione(4, "Nave russa colpita a Bengasi", "La nave è stata colpita nel porto."),
        selezione(5, "Grillo se il giudice dice", "Il tribunale ha ascoltato le parti."),
        selezione(6, "La manovra arriva in Parlamento", "Il governo ha presentato il testo."),
    ]


def test_traduzione_disponibile_rende_italiane_le_notizie(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "chiave-di-prova")
    risposta = {
        "traduzioni": [
            {"id": 1, "titolo_it": "Politica australiana", "testo_it": "Il governo ha parlato delle elezioni."},
            {"id": 2, "titolo_it": "Incendio nel sito turistico", "testo_it": "I soccorritori sono arrivati sul posto."},
            {"id": 3, "titolo_it": "Presunto caso Huang", "testo_it": "L'azienda non ha commentato la notizia."},
        ]
    }
    chiamate = {"n": 0}
    monkeypatch.setattr(
        modulo_traduzione,
        "_chiama_gemini",
        lambda *a, **k: chiamate.__setitem__("n", chiamate["n"] + 1) or json.dumps(risposta),
    )
    selezioni = prepara_selezioni_italiane(inglesi(), carica_impostazioni())[0]
    assert len(selezioni) == 3
    assert chiamate["n"] == 1
    assert all(s.titolo_tradotto and s.testo_tradotto for s in selezioni)
    assert not any(_contiene_stopword_inglese(s.titolo + " " + s.testo_tradotto) for s in selezioni)
    materiale = prepara_materiale(selezioni)
    assert materiale[0]["articoli"][0]["testo"] == "Il governo ha parlato delle elezioni."


def test_traduzione_usa_flash_lite_con_fallback_alla_riserva(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "chiave-di-prova")
    risposta = {
        "traduzioni": [
            {"id": 1, "titolo_it": "Politica australiana", "testo_it": "Il governo ha parlato delle elezioni."},
            {"id": 2, "titolo_it": "Incendio nel sito turistico", "testo_it": "I soccorritori sono arrivati sul posto."},
            {"id": 3, "titolo_it": "Presunto caso Huang", "testo_it": "L'azienda non ha commentato la notizia."},
        ]
    }
    modelli: list[str | None] = []

    def finta(prompt, sistema, impostazioni, chiave, logger, modello=None):
        modelli.append(modello)
        if len(modelli) == 1:
            raise RuntimeError("quota flash lite")
        return json.dumps(risposta)

    monkeypatch.setattr(modulo_traduzione, "_chiama_gemini", finta)
    impostazioni = carica_impostazioni()
    selezioni, disponibile, _ = modulo_traduzione.traduci_selezioni(
        inglesi(), impostazioni
    )
    assert disponibile is True
    assert modelli == ["gemini-3.1-flash-lite", "gemini-3.8-flash"]
    assert all(s.titolo_tradotto and s.testo_tradotto for s in selezioni)


def test_traduzione_percorre_tutta_la_catena_senza_duplicati(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "chiave-di-prova")
    risposta = {
        "traduzioni": [
            {"id": 1, "titolo_it": "Politica australiana", "testo_it": "Il governo ha parlato delle elezioni."},
            {"id": 2, "titolo_it": "Incendio nel sito turistico", "testo_it": "I soccorritori sono arrivati sul posto."},
            {"id": 3, "titolo_it": "Presunto caso Huang", "testo_it": "L'azienda non ha commentato la notizia."},
        ]
    }
    modelli: list[str | None] = []
    falliti = {
        "gemini-3.1-flash-lite",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3-flash",
    }

    def finta(prompt, sistema, impostazioni, chiave, logger, modello=None):
        modelli.append(modello)
        if modello in falliti:
            raise RuntimeError("quota")
        return json.dumps(risposta)

    monkeypatch.setattr(modulo_traduzione, "_chiama_gemini", finta)
    selezioni, disponibile, _ = modulo_traduzione.traduci_selezioni(
        inglesi(), carica_impostazioni()
    )
    assert disponibile is True
    assert modelli == [
        "gemini-3.1-flash-lite",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3-flash",
        "gemini-2.5-flash",
    ]
    assert len(modelli) == len(set(modelli))
    assert all(s.titolo_tradotto and s.testo_tradotto for s in selezioni)


def test_senza_chiave_filtra_e_tiene_solo_italiane(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    tutte = inglesi() + italiane()
    risultato, avvisi = prepara_selezioni_italiane(tutte, carica_impostazioni())
    assert len(risultato) == 3
    assert all(not _contiene_stopword_inglese(s.titolo) for s in risultato)
    assert any("GEMINI_API_KEY" in a for a in avvisi)


def test_meno_di_tre_italiane_senza_traduzione_e_errore(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(TraduzioneError):
        prepara_selezioni_italiane(inglesi()[:2] + italiane()[:1], carica_impostazioni())


def test_traduzione_fallita_non_publica_inglese(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "chiave-di-prova")

    def errore(*args, **kwargs):
        raise RuntimeError("quota")

    monkeypatch.setattr(modulo_traduzione, "_chiama_gemini", errore)
    with pytest.raises(TraduzioneError):
        prepara_selezioni_italiane(inglesi(), carica_impostazioni())


def test_fallback_usa_testi_tradotti_e_resta_italiano(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "chiave-di-prova")
    risposta = {
        "traduzioni": [
            {"id": 1, "titolo_it": "Politica australiana", "testo_it": "Il governo australiano ha parlato delle elezioni."},
            {"id": 2, "titolo_it": "Incendio nel sito turistico", "testo_it": "I soccorritori sono arrivati sul posto."},
            {"id": 3, "titolo_it": "Presunto caso Huang", "testo_it": "L'azienda non ha commentato la notizia."},
        ]
    }
    monkeypatch.setattr(modulo_traduzione, "_chiama_gemini", lambda *a, **k: json.dumps(risposta))
    selezioni = prepara_selezioni_italiane(inglesi(), carica_impostazioni())[0]
    copione = genera_copione(
        selezioni,
        carica_impostazioni(),
        datetime(2026, 11, 22, 7, 0, tzinfo=ROMA),
        usa_llm=False,
    )
    assert copione["modalita"] == "fallback"
    assert not _contiene_stopword_inglese(copione["testo"])
    assert not _contiene_stopword_inglese(copione["descrizione_breve"])


def inglesi_lunghe(quante=15):
    riempimento = " ".join(f"parola{indice}" for indice in range(400))
    return [
        selezione(
            indice,
            f"Australian politics live number {indice}",
            f"The government said the election was close. {riempimento}.",
        )
        for indice in range(1, quante + 1)
    ]


def _finta_traduzione(prompt, *args, **kwargs):
    ids = [int(valore) for valore in re.findall(r'"id": (\d+)', prompt)]
    return json.dumps(
        {
            "traduzioni": [
                {
                    "id": identificativo,
                    "titolo_it": f"Titolo {identificativo}",
                    "testo_it": "Il governo ha parlato delle elezioni.",
                }
                for identificativo in ids
            ]
        }
    )


def test_payload_traduzione_crea_batch_senza_perdere_notizie():
    lotti = modulo_traduzione._payload_traduzione(inglesi_lunghe(15))
    assert len(lotti) > 1
    assert [e["id"] for lotto in lotti for e in lotto] == list(range(1, 16))
    for lotto in lotti:
        totale = sum(len(json.dumps(e, ensure_ascii=False)) for e in lotto)
        assert totale <= modulo_traduzione.LIMITE_BATCH


def test_traduzione_unisce_i_batch_per_id(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "chiave-di-prova")
    selezioni = inglesi_lunghe(15)
    lotti = modulo_traduzione._payload_traduzione(selezioni)
    chiamate = []

    def finta(prompt, *args, **kwargs):
        chiamate.append(prompt)
        return _finta_traduzione(prompt)

    monkeypatch.setattr(modulo_traduzione, "_chiama_gemini", finta)
    tradotte, disponibile, avvisi = modulo_traduzione.traduci_selezioni(
        selezioni, carica_impostazioni()
    )
    assert disponibile is True
    assert avvisi == []
    assert len(chiamate) == len(lotti)
    assert all(s.titolo_tradotto and s.testo_tradotto for s in tradotte)


def test_un_batch_fallito_non_blocca_gli_altri(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "chiave-di-prova")
    impostazioni = carica_impostazioni()
    selezioni = inglesi_lunghe(15)
    lotti = modulo_traduzione._payload_traduzione(selezioni)
    assert len(lotti) > 1
    ids_falliti = {e["id"] for e in lotti[0]}
    modello_traduzione = (
        str(impostazioni.get("llm_modello_traduzione", "")).strip()
        or "gemini-3.1-flash-lite"
    )
    modelli = list(
        dict.fromkeys(
            [modello_traduzione, *modulo_traduzione.modelli_llm(impostazioni)]
        )
    )
    chiamate = []

    def finta(prompt, *args, **kwargs):
        chiamate.append(prompt)
        ids = [int(valore) for valore in re.findall(r'"id": (\d+)', prompt)]
        if ids and ids[0] in ids_falliti:
            raise RuntimeError("quota")
        return _finta_traduzione(prompt)

    monkeypatch.setattr(modulo_traduzione, "_chiama_gemini", finta)
    tradotte, disponibile, avvisi = modulo_traduzione.traduci_selezioni(
        selezioni, impostazioni
    )
    assert disponibile is True
    assert any("parziale" in avviso for avviso in avvisi)
    assert len(chiamate) == len(modelli) + len(lotti) - 1
    per_id = {selezione.ordine: selezione for selezione in tradotte}
    for lotto in lotti[1:]:
        assert all(per_id[e["id"]].titolo_tradotto for e in lotto)
    assert all(not per_id[identificativo].titolo_tradotto for identificativo in ids_falliti)


def test_minimo_tre_italiane_dopo_tutti_i_batch(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "chiave-di-prova")
    italiane_extra = [
        selezione(100, "Nave russa colpita a Bengasi", "La nave è stata colpita nel porto."),
        selezione(101, "Grillo se il giudice dice", "Il tribunale ha ascoltato le parti."),
    ]
    selezioni = inglesi_lunghe(15) + italiane_extra
    lotti = modulo_traduzione._payload_traduzione(selezioni)
    ids_falliti = {e["id"] for e in lotti[0]}

    def finta(prompt, *args, **kwargs):
        ids = [int(valore) for valore in re.findall(r'"id": (\d+)', prompt)]
        if ids and ids[0] in ids_falliti:
            raise RuntimeError("quota")
        return _finta_traduzione(prompt)

    monkeypatch.setattr(modulo_traduzione, "_chiama_gemini", finta)
    risultato, avvisi = prepara_selezioni_italiane(selezioni, carica_impostazioni())
    attese = len(italiane_extra) + sum(len(lotto) for lotto in lotti[1:])
    assert len(risultato) == attese
    assert any("parziale" in avviso for avviso in avvisi)