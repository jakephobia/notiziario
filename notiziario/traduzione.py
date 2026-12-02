"""Pre-traduzione delle notizie selezionate verso l'italiano."""

from __future__ import annotations

import json
import logging
import os
from dataclasses import replace
from typing import Any

from .copione import (
    _chiama_gemini,
    _contiene_stopword_inglese,
    _estrai_json,
    modelli_llm,
)
from .selezione import NotiziaSelezionata
from .testi import deduplica_paragrafi


LIMITE_BATCH = 18_000
LIMITE_TESTO_NOTIZIA = 2_500


class TraduzioneError(Exception):
    """La pre-traduzione non è disponibile e restano troppe poche notizie italiane."""


def _testo_notizia(selezione: NotiziaSelezionata) -> str:
    pezzi = [selezione.cluster.titolo]
    for articolo in selezione.cluster.ordina_articoli()[:3]:
        testo = articolo.contenuto or articolo.sommario or ""
        if testo:
            pezzi.append(testo)
    return deduplica_paragrafi("\n\n".join(pezzi))[:LIMITE_TESTO_NOTIZIA]


def _non_italiana(selezione: NotiziaSelezionata) -> bool:
    testo = selezione.titolo + "\n" + (
        selezione.testo_tradotto or _testo_notizia(selezione)
    )
    return _contiene_stopword_inglese(testo)


def _payload_traduzione(
    selezioni: list[NotiziaSelezionata],
) -> list[list[dict[str, Any]]]:
    """Raggruppa le notizie non italiane in batch entro LIMITE_BATCH."""
    lotti: list[list[dict[str, Any]]] = []
    corrente: list[dict[str, Any]] = []
    totale = 0
    for selezione in selezioni:
        if not _non_italiana(selezione):
            continue
        elemento = {
            "id": selezione.ordine,
            "titolo": selezione.cluster.titolo,
            "testo": _testo_notizia(selezione),
        }
        lunghezza = len(json.dumps(elemento, ensure_ascii=False))
        if corrente and totale + lunghezza > LIMITE_BATCH:
            lotti.append(corrente)
            corrente = []
            totale = 0
        corrente.append(elemento)
        totale += lunghezza
    if corrente:
        lotti.append(corrente)
    return lotti


def _traduzioni_da_risposta(risposta: str) -> dict[int, tuple[str, str]]:
    pulita = (risposta or "").strip().removeprefix("```json").removeprefix("```")
    pulita = pulita.removesuffix("```").strip()
    if pulita.startswith("["):
        dati = json.loads(pulita)
    else:
        dati = _estrai_json(risposta)
    if isinstance(dati, dict):
        dati = dati.get("traduzioni") or dati.get("notizie") or []
    if not isinstance(dati, list):
        return {}
    risultato: dict[int, tuple[str, str]] = {}
    for voce in dati:
        if not isinstance(voce, dict):
            continue
        try:
            identificativo = int(voce.get("id"))
        except (TypeError, ValueError):
            continue
        titolo = str(voce.get("titolo_it") or voce.get("titolo") or "").strip()
        testo = str(voce.get("testo_it") or voce.get("testo") or "").strip()
        testo = deduplica_paragrafi(testo)
        if not titolo or not testo:
            continue
        if _contiene_stopword_inglese(titolo + " " + testo):
            continue
        risultato[identificativo] = (titolo, testo)
    return risultato


def traduci_selezioni(
    selezioni: list[NotiziaSelezionata],
    impostazioni: dict[str, Any],
    logger: logging.Logger | None = None,
) -> tuple[list[NotiziaSelezionata], bool, list[str]]:
    """Traduce a batch le notizie non italiane; non solleva se Gemini fallisce."""
    logger = logger or logging.getLogger("notiziario")
    avvisi: list[str] = []
    lotti = _payload_traduzione(selezioni)
    if not lotti:
        return selezioni, True, avvisi
    chiave = os.environ.get("GEMINI_API_KEY", "").strip()
    if not chiave:
        return selezioni, False, ["GEMINI_API_KEY assente: filtro le notizie non italiane."]

    sistema = (
        "Sei un traduttore editoriale italiano. Rispondi solo con JSON valido, "
        "senza markdown e senza testo fuori dal JSON."
    )
    modello_traduzione = (
        str(impostazioni.get("llm_modello_traduzione", "")).strip()
        or "gemini-3.1-flash-lite"
    )
    modelli: list[str] = []
    for nome in [modello_traduzione, *modelli_llm(impostazioni)]:
        nome = str(nome or "").strip()
        if nome and nome not in modelli:
            modelli.append(nome)

    mappa: dict[int, tuple[str, str]] = {}
    lotti_falliti = 0
    for numero, elementi in enumerate(lotti, start=1):
        prompt = (
            "Traduci in italiano titolo e testo delle notizie seguenti. "
            "Rispondi SOLO con un oggetto JSON con la chiave 'traduzioni', "
            "una lista di oggetti {id, titolo_it, testo_it}. "
            "Mantieni lo stesso id, non inventare fatti, non copiare testo inglese. "
            "Titoli e testi devono essere interamente in italiano.\n"
            + json.dumps(elementi, ensure_ascii=False, indent=2)
        )
        tradotto = False
        for indice, modello in enumerate(modelli, start=1):
            try:
                risposta = _chiama_gemini(
                    prompt,
                    sistema,
                    impostazioni,
                    chiave,
                    logger,
                    modello=modello,
                )
                parziale = _traduzioni_da_risposta(risposta)
                if parziale:
                    mappa.update(parziale)
                    logger.info(
                        "Pre-traduzione batch %d/%d completata con %s.",
                        numero,
                        len(lotti),
                        modello,
                    )
                    tradotto = True
                    break
            except Exception as exc:
                logger.warning(
                    "Pre-traduzione batch %d/%d con %s non riuscita (%s).",
                    numero,
                    len(lotti),
                    modello,
                    type(exc).__name__,
                )
                if indice < len(modelli):
                    logger.info(
                        "Provo la pre-traduzione del batch %d/%d con il modello "
                        "successivo %s.",
                        numero,
                        len(lotti),
                        modelli[indice],
                    )
        if not tradotto:
            lotti_falliti += 1
            logger.warning(
                "Pre-traduzione batch %d/%d non disponibile: proseguo con gli altri.",
                numero,
                len(lotti),
            )
    if not mappa:
        avvisi.append("Pre-traduzione non disponibile: filtro le notizie non italiane.")
        return selezioni, False, avvisi
    if lotti_falliti:
        avvisi.append(
            f"Pre-traduzione parziale: {lotti_falliti} batch su {len(lotti)} "
            "non disponibili; filtro le notizie non tradotte."
        )

    tradotte: list[NotiziaSelezionata] = []
    for selezione in selezioni:
        if selezione.ordine in mappa:
            titolo, testo = mappa[selezione.ordine]
            tradotte.append(
                replace(
                    selezione,
                    titolo_tradotto=titolo,
                    testo_tradotto=testo,
                )
            )
        else:
            tradotte.append(selezione)
    return tradotte, True, avvisi


def prepara_selezioni_italiane(
    selezioni: list[NotiziaSelezionata],
    impostazioni: dict[str, Any],
    logger: logging.Logger | None = None,
) -> tuple[list[NotiziaSelezionata], list[str]]:
    """Traduce se possibile, poi tiene solo notizie italiane; minimo 3."""
    logger = logger or logging.getLogger("notiziario")
    tradotte, disponibile, avvisi = traduci_selezioni(selezioni, impostazioni, logger)
    italiane: list[NotiziaSelezionata] = []
    for selezione in tradotte:
        if selezione.titolo_tradotto and selezione.testo_tradotto:
            italiane.append(selezione)
        elif not _non_italiana(selezione):
            italiane.append(selezione)
    if len(italiane) < 3:
        raise TraduzioneError(
            "Non riesco a produrre un copione italiano: "
            f"restano {len(italiane)} notizie italiane su {len(selezioni)}. "
            "Serve la chiave Gemini/quota per tradurre le altre."
        )
    risultato: list[NotiziaSelezionata] = []
    for indice, selezione in enumerate(italiane, start=1):
        risultato.append(
            selezione if selezione.ordine == indice else replace(selezione, ordine=indice)
        )
    logger.info(
        "Notizie per il copione: %d italiane su %d selezionate "
        "(pre-traduzione %s).",
        len(risultato),
        len(selezioni),
        "disponibile" if disponibile else "non disponibile",
    )
    return risultato, avvisi
