"""Generazione del copione italiano: Gemini con fallback deterministico."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from collections.abc import Iterator
from datetime import datetime
from typing import Any

import requests

from .categorie import CATEGORIE_IDS, label_categoria
from .qualita import (
    EsitoCompletezza,
    frase_per_esigenza,
    istruzioni_retry,
    verifica_completezza,
)
from .revisione import rifinisci_copione
from .selezione import NotiziaSelezionata
from .stile import semplifica_slop
from .testi import (
    conta_parole,
    data_in_italiano,
    deduplica_frasi,
    deduplica_paragrafi,
    deduplica_testo_finale,
    normalizza_dedup,
    similarita_testi,
    elenco_naturale,
    estrai_frasi,
    normalizza_per_tts,
    pulisci_html,
    pulisci_testo,
    rimuovi_pubblicita,
    normalizza_mesi,
    normalizza_titolo,
    pulisci_titolo,
    similarita_titoli,
    estrai_nomi_propri,
    spezza_frasi_lunghe,
    tronca_a_frase,
)


class LlmError(Exception):
    """Errore della chiamata al modello: si passa al fallback."""


class _CopioneInInglese(LlmError):
    """Il modello ha risposto con frasi inglesi: si prova il successivo."""


class _CopioneCorto(LlmError):
    """Il copione è valido ma corto: va conservato come candidato migliore."""

    def __init__(self, messaggio: str, copione: dict[str, Any]):
        super().__init__(messaggio)
        self.copione = copione


def modelli_llm(impostazioni: dict[str, Any]) -> list[str]:
    """Catena testo: primario, riserve configurate e riserva legacy.

    I nomi sono deduplicati e le voci vuote vengono ignorate. Il primo nome è
    il modello primario; i successivi sono le riserve nell'ordine di preferenza.
    """
    primario = str(
        (impostazioni.get("llm") or {}).get("modello", "")
    ).strip()
    riserve = impostazioni.get("llm_modelli_riserva")
    if not isinstance(riserve, list):
        riserve = []
    legacy = str(impostazioni.get("llm_modello_riserva", "") or "").strip()
    catena: list[str] = []
    for voce in [primario, *riserve, legacy]:
        nome = str(voce or "").strip()
        if nome and nome not in catena:
            catena.append(nome)
    return catena


def _redigi(messaggio: Any) -> str:
    testo = str(messaggio or "")
    testo = re.sub(r"(key=)[^&\s]+", r"\1***", testo, flags=re.IGNORECASE)
    testo = re.sub(r"AIza[0-9A-Za-z_\-]{10,}", "***", testo)
    return testo[:300]


def prepara_materiale(selezioni: list[NotiziaSelezionata]) -> list[dict[str, Any]]:
    materiale = []
    for selezione in selezioni:
        articoli = []
        if selezione.testo_tradotto:
            originale = selezione.cluster.ordina_articoli()
            primo = originale[0] if originale else None
            testo_tradotto = rimuovi_pubblicita(selezione.testo_tradotto)
            articoli.append(
                {
                    "fonte": selezione.fonti[0] if selezione.fonti else "",
                    "titolo": selezione.titolo,
                    "sommario": deduplica_frasi(testo_tradotto)[:300],
                    "testo": deduplica_paragrafi(testo_tradotto),
                    "arricchito": True,
                    "contenuto_parziale": False,
                    "pubblicato": primo.pubblicato.isoformat() if primo else "",
                    "link": primo.link if primo else "",
                }
            )
        else:
            frasi_viste: list[str] = []
            for articolo in selezione.cluster.ordina_articoli():
                testo_articolo = (
                    articolo.sommario
                    if articolo.paywall
                    else (articolo.contenuto or articolo.sommario)
                )
                testo = deduplica_paragrafi(
                    rimuovi_pubblicita(testo_articolo)
                )
                frasi = []
                for frase in estrai_frasi(testo):
                    if any(
                        similarita_testi(frase, vista) >= 0.85
                        for vista in frasi_viste
                    ):
                        continue
                    frasi_viste.append(frase)
                    frasi.append(frase)
                testo = " ".join(frasi).strip()
                if not testo:
                    continue
                articoli.append(
                    {
                        "fonte": articolo.fonte,
                        "titolo": articolo.titolo,
                        "sommario": deduplica_frasi(
                            rimuovi_pubblicita(articolo.sommario)
                        ),
                        "testo": testo,
                        "arricchito": bool(articolo.contenuto),
                        "contenuto_parziale": articolo.contenuto_parziale,
                        "pubblicato": articolo.pubblicato.isoformat(),
                        "link": articolo.link,
                    }
                )
        materiale.append(
            {
                "posizione": selezione.ordine,
                "copertina": selezione.copertina,
                "blocco": selezione.blocco,
                "categoria": label_categoria(selezione.categoria),
                "fonti": selezione.fonti,
                "parole_target": selezione.parole_target,
                "articoli": articoli,
            }
        )
    return materiale


def _system_prompt() -> str:
    return (
        "Sei un autore di notiziari radiofonici italiani. Scrivi testi da leggere "
        "ad alta voce, chiari e naturali. Il testo inizia direttamente con la "
        "prima notizia: non scrivere saluti, incipit, 'Buongiorno', 'Ecco le "
        "notizie' o 'Apriamo con'. Il saluto verrà aggiunto dal programma. "
        "Usa soltanto i fatti presenti nel materiale fornito: non inventare "
        "nomi, numeri, cause, conseguenze o citazioni e non aggiungere opinioni. "
        "Se il materiale non basta, scrivi meno parole invece di riempire. "
        "Per ogni notizia rispondi, quando il materiale lo consente, a cosa è "
        "successo, chi o cosa è coinvolto, quando e dove, perché e quali sono "
        "le conseguenze. Non omettere notizie: una voce per ogni posizione del "
        "materiale. "
        "Scrivi in stile notizia, non in stile racconto: la prima frase di ogni "
        "voce deve contenere il fatto principale (chi o cosa, dove, quando). "
        "Non aprire con scene, descrizioni di persone, 'Con il viso...', "
        "dialoghi, atmosfere o prefissi di agenzia come 'AGI -' o 'ANSA -'. "
        "Ignora pubblicità, contenuti sponsorizzati, promozioni e inviti "
        "all'acquisto: non citarli nel copione. Per "
        "le notizie di copertina cita le testate indicate. Le notizie del blocco "
        "'Buone notizie' vanno alla fine, dopo tutte le altre e prima "
        "dell'ultima frase. Non usare markdown, elenchi, parentesi, link, emoji "
        "o simboli grafici. Varia le transizioni, evita frasi fatte e scrivi "
        "frasi di lunghezza variabile, massimo 35 parole. Rispondi soltanto con "
        "JSON valido."
    )


def _prompt_utente(
    materiale: list[dict[str, Any]],
    data_riferimento: datetime,
    impostazioni: dict[str, Any],
) -> tuple[str, int]:
    budget = sum(int(m["parole_target"]) for m in materiale) + 60
    data = data_in_italiano(data_riferimento)
    schema = {
        "titolo_episodio": "string",
        "descrizione_breve": "string",
        "descrizione": "string",
        "testo": "string",
        "notizie": [
            {
                "posizione": 1,
                "titolo": "string",
                "categoria": "string",
                "fonti": ["string"],
                "testo": "string",
                "paragrafi": ["string"],
            }
        ],
    }
    istruzioni = f"""
Data dell'episodio: {data}.
Budget totale: circa {budget} parole. È un obiettivo massimo: se il materiale
non basta, scrivi meno parole e non inventare nulla. Il programma misurerà il
divario dal budget.
{costruisci_budget(materiale)}.

Struttura richiesta:
- Il testo inizia direttamente con la prima notizia di copertina, senza saluto,
  senza incipit e senza frase di apertura.
- Poi le notizie secondarie, raggruppate per categoria.
- Il blocco "Buone notizie" va in chiusura, dopo tutte le altre categorie e
  prima dell'ultima frase. Se non ci sono voci positive, non inventarle.
- Chiusura breve.
- Il campo "testo" contiene il copione senza saluto, con i paragrafi separati
  da una riga vuota. Il saluto/incipit viene aggiunto dal programma.
- Il campo "notizie" contiene una voce per ogni notizia, nello stesso ordine
  del copione. Non omettere notizie: una voce per ogni posizione del materiale.
- Ogni voce di "notizie" ha "posizione": lo stesso numero 1-based della voce
  del materiale.
- Ogni voce di "notizie" ha titolo, categoria, fonti e un testo breve (1-2 frasi)
  della sola notizia, non l'intero paragrafo già presente in "testo".
- Ogni voce di "notizie" ha anche "paragrafi": l'elenco dei paragrafi completi
  della notizia, nello stesso ordine in cui compaiono in "testo". I paragrafi
  interni sono separati da una riga vuota; non aggiungere titoli o marcatori.
  Il campo "testo" della notizia resta un riassunto breve: l'audio usa
  "paragrafi".

Regole di scrittura:
- Scrivi tutto in italiano: titoli, descrizione breve e testo. Traduci i
  titoli stranieri, non copiarli in inglese.
- Usa solo i fatti del materiale. Se un dettaglio non c'è, non aggiungerlo.
- Per ogni notizia rispondi, quando il materiale lo consente, a:
  cosa è successo, chi o cosa è coinvolto, quando e dove, perché, conseguenze
  o effetti. Non inventare gli elementi che il materiale non contiene.
- Non esprimere opinioni, previsioni o giudizi.
- Stile notizia, non racconto: apri con il fatto, non con una scena o una
  persona che aspetta. Niente "Con il viso...", dialoghi o prefissi "AGI -".
- Per le copertine scrivi "Secondo ANSA e Repubblica..." citando le testate.
- Varia le transizioni: non ripetere "Parliamo di", "Passiamo a", "Apriamo con",
  "riguarda un altro fatto" o formule equivalenti.
- Frasi di lunghezza variabile, ritmo naturale, massimo 35 parole.
- Niente parentesi, elenchi, markdown, link, emoji.
- Numeri e date in forma leggibile ad alta voce, per esempio "il 22 novembre",
  "il 3 per cento", "1400 euro".
- Non usare: in un mondo in cui, non solo, ma anche, è importante sottolineare,
  in conclusione, ecco cosa, nel panorama, un mix di, questo evidenzia,
  in questo contesto, al giorno d'oggi, senza dubbio, in sostanza.
- Il campo "descrizione_breve" deve essere interamente in italiano e iniziare
  ESATTAMENTE con "{data} - " e poi contenere 3-5 micro-riassunti di 2-5 parole,
  separati da virgola, massimo 200 caratteri, senza HTML. Traduci i titoli
  stranieri in italiano. Esempio: "{data} - Manovra approvata, Schettino libero,
  Cop31 fallita". Non ripetere la data dopo il trattino. Non usare "le
  principali notizie", "e molto altro", "e altro ancora", "ecc.", frasi lunghe
  o parole inglesi.

Rispondi SOLO con un oggetto JSON conforme a questo schema:
{json.dumps(schema, ensure_ascii=False)}

Materiale:
{json.dumps(materiale, ensure_ascii=False, indent=2)}
""".strip()
    return istruzioni, budget


def costruisci_budget(materiale: list[dict[str, Any]]) -> str:
    righe = []
    for voce in materiale:
        blocco = voce.get("blocco", "")
        if blocco == "copertina" or voce.get("copertina"):
            tipo = "copertina"
        elif blocco == "buone-notizie":
            tipo = "buone notizie, in chiusura"
        else:
            tipo = "secondaria"
        righe.append(
            f"- posizione {voce.get('posizione')}: {tipo}, "
            f"circa {voce.get('parole_target')} parole, "
            f"categoria {voce.get('categoria')}"
        )
    return "\n".join(righe)


def _ripara_json(testo: str) -> str:
    """Ripara newline non escapate e virgole finali nei JSON del modello."""
    risultato: list[str] = []
    in_stringa = False
    escape = False
    for carattere in testo:
        if in_stringa:
            if escape:
                risultato.append(carattere)
                escape = False
            elif carattere == "\\":
                risultato.append(carattere)
                escape = True
            elif carattere == '"':
                risultato.append(carattere)
                in_stringa = False
            elif carattere == "\n":
                risultato.append("\\n")
            elif carattere == "\r":
                risultato.append("\\r")
            elif carattere == "\t":
                risultato.append("\\t")
            else:
                risultato.append(carattere)
        else:
            if carattere == '"':
                in_stringa = True
            risultato.append(carattere)
    riparato = "".join(risultato)
    riparato = re.sub(r",(\s*[}\]])", r"\1", riparato)
    return riparato


def _estrai_json(testo: str) -> dict[str, Any]:
    pulito = (testo or "").strip()
    pulito = re.sub(r"^```(?:json)?\s*", "", pulito, flags=re.IGNORECASE)
    pulito = re.sub(r"\s*```$", "", pulito)
    inizio = pulito.find("{")
    fine = pulito.rfind("}")
    if inizio < 0 or fine <= inizio:
        raise LlmError("la risposta non contiene un oggetto JSON")
    frammento = pulito[inizio : fine + 1]
    try:
        dati = json.loads(frammento)
    except json.JSONDecodeError as exc:
        try:
            dati = json.loads(_ripara_json(frammento))
        except json.JSONDecodeError as exc2:
            raise LlmError(f"JSON non valido: {exc2.msg}") from exc2
    if not isinstance(dati, dict):
        raise LlmError("la risposta JSON non è un oggetto")
    return dati


def _chiama_gemini(
    prompt: str,
    system: str,
    impostazioni: dict[str, Any],
    api_key: str,
    logger: logging.Logger,
    modello: str | None = None,
    temperatura: float | None = None,
    max_output_tokens: int | None = None,
    thinking_budget: int | None = None,
) -> str:
    configurazione = impostazioni["llm"]
    modello = modello or configurazione["modello"]
    endpoint = configurazione["endpoint"].format(modello=modello)
    valore_temperatura = float(
        configurazione.get("temperatura", 0.6)
        if temperatura is None
        else temperatura
    )
    valore_token = int(
        configurazione.get("max_output_tokens", 8192)
        if max_output_tokens is None
        else max_output_tokens
    )
    payload = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": valore_temperatura,
            "responseMimeType": "application/json",
            "maxOutputTokens": valore_token,
        },
    }
    if thinking_budget is not None:
        payload["generationConfig"]["thinkingConfig"] = {
            "thinkingBudget": int(thinking_budget)
        }
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
        "User-Agent": "Notiziario/0.3",
    }
    timeout = int(configurazione.get("timeout", 60))

    def messaggio_http(risposta: Any) -> str:
        dettaglio = ""
        try:
            corpo = risposta.json()
            dettaglio = str(corpo.get("error", {}).get("message", ""))
        except ValueError:
            pass
        messaggio = f"HTTP {risposta.status_code}"
        if dettaglio:
            messaggio += f": {_redigi(dettaglio)}"
        return messaggio

    tentativo_rete = 0
    errore_thinking = ""
    while True:
        try:
            risposta = requests.post(
                endpoint,
                json=payload,
                headers=headers,
                timeout=timeout,
            )
        except requests.RequestException as exc:
            if tentativo_rete == 0:
                logger.warning("Gemini: errore di rete, riprovo una volta.")
                tentativo_rete = 1
                time.sleep(2)
                continue
            messaggio_rete = f"errore di rete ({type(exc).__name__})"
            if errore_thinking:
                messaggio_rete += (
                    f" (prima con thinkingConfig: {errore_thinking})"
                )
            raise LlmError(messaggio_rete) from exc

        if risposta.status_code in (429, 500, 502, 503, 504) and tentativo_rete == 0:
            logger.warning(
                "Gemini: HTTP %s, riprovo tra due secondi.", risposta.status_code
            )
            tentativo_rete = 1
            time.sleep(2)
            continue
        if risposta.status_code >= 400:
            messaggio = messaggio_http(risposta)
            if (
                risposta.status_code == 400
                and "thinkingConfig" in payload["generationConfig"]
            ):
                # Alcuni modelli non supportano thinkingConfig: lo rimuoviamo e
                # riproviamo una sola volta, conservando l'errore originale.
                errore_thinking = messaggio
                del payload["generationConfig"]["thinkingConfig"]
                logger.warning(
                    "Gemini: HTTP 400 con thinkingConfig, riprovo senza."
                )
                continue
            if errore_thinking:
                messaggio += f" (prima con thinkingConfig: {errore_thinking})"
            raise LlmError(messaggio)

        try:
            dati = risposta.json()
        except ValueError as exc:
            raise LlmError("risposta Gemini non JSON") from exc
        candidate = (dati.get("candidates") or [None])[0]
        if not candidate:
            blocco = dati.get("promptFeedback", {}).get("blockReason")
            raise LlmError(f"nessun candidato nella risposta (blockReason={blocco})")
        parti = candidate.get("content", {}).get("parts", [])
        testo = "".join(
            str(parte.get("text", ""))
            for parte in parti
            if isinstance(parte, dict) and not parte.get("thought")
        ).strip()
        if not testo:
            motivo = candidate.get("finishReason", "sconosciuto")
            raise LlmError(f"risposta Gemini vuota (finishReason={motivo})")
        return testo
    raise LlmError("chiamata Gemini non riuscita")


def _valida_risposta_llm(dati: dict[str, Any], budget: int) -> None:
    for chiave in ("titolo_episodio", "descrizione", "testo", "notizie"):
        if chiave not in dati:
            raise LlmError(f"campo mancante nella risposta: {chiave}")
    if not str(dati["titolo_episodio"]).strip():
        raise LlmError("titolo_episodio vuoto")
    if not str(dati["descrizione"]).strip():
        raise LlmError("descrizione vuota")
    testo = str(dati["testo"]).strip()
    parole = conta_parole(testo)
    # Il budget è un massimo editoriale, non una soglia da riempire con fatti
    # inventati. Rifiutiamo solo un testo vuoto o palesemente abnorme.
    minimo = 60
    massimo = max(1200, int(budget * 2.5))
    if parole < minimo:
        raise LlmError(f"copione troppo corto ({parole} parole, minimo {minimo})")
    if parole > massimo:
        raise LlmError(f"copione troppo lungo ({parole} parole, massimo {massimo})")
    notizie = dati["notizie"]
    if not isinstance(notizie, list) or not notizie:
        raise LlmError("notizie mancanti o vuote")
    for indice, voce in enumerate(notizie, start=1):
        if not isinstance(voce, dict):
            raise LlmError(f"notizia {indice} non è un oggetto")
        for chiave in ("titolo", "categoria", "fonti", "testo"):
            if chiave not in voce:
                raise LlmError(f"notizia {indice}: campo mancante {chiave}")
        if not isinstance(voce["fonti"], list):
            raise LlmError(f"notizia {indice}: fonti deve essere una lista")
        if not str(voce["testo"]).strip():
            raise LlmError(f"notizia {indice}: testo vuoto")


def _normalizza_blocco(testo: str) -> str:
    """Pulisce un paragrafo e lo rende leggibile dal TTS."""
    testo = pulisci_html(testo)
    testo = re.sub(r"[*_#`~]+", " ", testo)
    testo = re.sub(r"^\s*[-–—•]\s+", "", testo, flags=re.MULTILINE)
    testo = re.sub(r"\s+", " ", testo).strip()
    if not testo:
        return ""
    testo = normalizza_per_tts(testo)
    testo = spezza_frasi_lunghe(testo, 35)
    return testo.strip()


def _pulisci_paragrafi(testo: str) -> str:
    paragrafi = [
        _normalizza_blocco(paragrafo)
        for paragrafo in re.split(r"\n\s*\n", testo or "")
        if paragrafo.strip()
    ]
    return "\n\n".join(p for p in paragrafi if p)


_APERTURA_LLM = re.compile(
    r"^(?:buongiorno|buonasera|ciao|ecco|benvenuti|benvenute|"
    r"oggi parliamo|iniziamo|apriamo)[^.!?]*[.!?]\s*",
    re.IGNORECASE,
)


def _rimuovi_apertura(testo: str) -> str:
    """Toglie un eventuale saluto che il modello aggiunge nonostante il prompt."""
    testo = (testo or "").strip()
    paragrafi = [
        p.strip() for p in re.split(r"\n\s*\n", testo) if p.strip()
    ]
    if len(paragrafi) >= 2 and conta_parole(paragrafi[0]) <= 45:
        if _APERTURA_LLM.match(paragrafi[0]) or re.match(
            r"^(?:buongiorno|buonasera|ciao)\b", paragrafi[0], re.IGNORECASE
        ):
            paragrafi = paragrafi[1:]
            return "\n\n".join(paragrafi)
    ripulito = _APERTURA_LLM.sub("", testo, count=1)
    if conta_parole(ripulito) >= 40:
        return ripulito.strip()
    return testo


def _materiale_caratteri(selezioni: list[NotiziaSelezionata]) -> int:
    totale = 0
    for selezione in selezioni:
        for articolo in selezione.cluster.ordina_articoli()[:3]:
            totale += len(articolo.contenuto or articolo.sommario or "")
    return totale


def _lunghezza_ai_adeguata(
    copione: dict[str, Any],
    selezioni: list[NotiziaSelezionata],
    target: int,
) -> bool:
    """Vero se il copione AI è abbastanza lungo per il materiale disponibile."""
    materiale = _materiale_caratteri(selezioni)
    if materiale < 800:
        return True
    minimo = max(150, int(target * 0.7))
    return conta_parole(copione["testo"]) >= minimo


_CHIUSURA_RE = re.compile(
    r"^(queste|per oggi|per il momento|è tutto|e tutto|grazie|a domani|"
    r"buona giornata|il prossimo appuntamento|questa è la fine|"
    r"fine del notiziario|il notiziario termina|arrivederci|alla prossima|"
    r"con questo è tutto)",
    re.IGNORECASE,
)
_CHIUSURA_DEFAULT = "Per oggi è tutto. A domani."


def _separa_chiusura(paragrafi: list[str]) -> tuple[list[str], str]:
    """Estrae l'ultimo paragrafo di chiusura, anche se non è in fondo."""
    for indice in range(len(paragrafi) - 1, -1, -1):
        paragrafo = paragrafi[indice]
        if len(paragrafo.split()) <= 45 and _CHIUSURA_RE.match(paragrafo):
            return paragrafi[:indice] + paragrafi[indice + 1 :], paragrafo
    return paragrafi, ""


def _garantisci_chiusura_finale(testo: str) -> str:
    paragrafi = [p.strip() for p in re.split(r"\n\s*\n", testo) if p.strip()]
    paragrafi, chiusura = _separa_chiusura(paragrafi)
    if not chiusura:
        chiusura = _CHIUSURA_DEFAULT
    return "\n\n".join(paragrafi + [chiusura])


def _riordina_buone_notizie(
    testo: str, selezioni: list[NotiziaSelezionata]
) -> tuple[str, bool]:
    """Sposta le Buone notizie prima dell'outro e l'outro in fondo."""
    titoli = [s.titolo for s in selezioni if s.blocco == "buone-notizie"]
    paragrafi = [p.strip() for p in re.split(r"\n\s*\n", testo) if p.strip()]
    if len(paragrafi) < 2:
        return testo, False
    paragrafi, chiusura = _separa_chiusura(paragrafi)
    if not titoli:
        return "\n\n".join(paragrafi + ([chiusura] if chiusura else [])), False

    def pertinente(paragrafo: str) -> bool:
        token_paragrafo = set(normalizza_titolo(paragrafo).split())
        for titolo in titoli:
            token_titolo = {
                t for t in normalizza_titolo(titolo).split() if len(t) >= 4
            }
            if len(token_titolo) >= 2 and len(token_titolo & token_paragrafo) >= 2:
                return True
        return False

    positive = [p for p in paragrafi if pertinente(p)]
    altre = [p for p in paragrafi if p not in positive]
    risultato = altre + positive + ([chiusura] if chiusura else [])
    return "\n\n".join(risultato), bool(positive)


_FINALI_STOPWORD = {
    "di", "a", "da", "in", "con", "su", "per", "tra", "fra",
    "il", "lo", "la", "i", "gli", "le",
    "un", "uno", "una",
    "del", "dello", "della", "dei", "degli", "delle",
    "al", "allo", "alla", "ai", "agli", "alle",
    "dal", "dallo", "dalla", "dai", "dagli", "dalle",
    "nel", "nello", "nella", "nei", "negli", "nelle",
    "sul", "sullo", "sulla", "sui", "sugli", "sulle",
    "e", "ed", "o", "od", "ma", "che", "come", "anche", "più", "meno", "non",
}

_FINALI_SOSPESI = {
    "legato", "previsto", "atteso", "annunciato", "confermato",
}
_FINALI_DEBOLI = {"accordo"}


def _accorcia_titolo_breve(titolo: str, massimo: int = 6) -> str:
    """Prima clausola utile del titolo, max 6 parole, senza code sospese."""
    testo = (titolo or "").replace("’", "'").strip()
    testo = re.split(r"[.!?;:—–]", testo, maxsplit=1)[0]
    if "," in testo:
        prefisso = testo.split(",", 1)[0].strip()
        if len(re.findall(r"[\wÀ-ÖØ-öø-ÿ']+", prefisso)) >= 2:
            testo = prefisso
    parole = re.findall(r"[\wÀ-ÖØ-öø-ÿ']+", testo)[:massimo]
    finali = _FINALI_STOPWORD | _FINALI_SOSPESI | _FINALI_DEBOLI
    while parole and parole[-1].casefold() in finali:
        parole.pop()
    return " ".join(parole).strip(" ,.;:—–-")


_STOPWORD_INGLESI = {
    "the", "and", "of", "to", "was", "were", "is", "are", "with", "at", "by",
    "from", "for", "on", "after", "before", "over", "under", "this", "that",
    "these", "those", "his", "her", "its", "our", "your", "their", "into",
    "about", "against", "between", "during", "without", "could", "would",
    "should", "may", "might", "must", "has", "have", "had", "will", "can",
    "not", "but", "or", "if", "as", "than", "then", "there", "here", "also",
    "just", "only", "very", "more", "most", "less", "first", "last", "new",
    "news", "update", "latest", "breaking", "says", "said", "reported",
    "affair", "politics", "political", "live", "fire", "breaks", "out",
    "popular", "tourist", "election", "wins", "won", "government", "police",
    "killed", "dead", "video", "photo", "watch", "read", "top", "why", "how",
    "what", "who", "when", "where", "world", "national", "international",
}


def _contiene_stopword_inglese(testo: str) -> bool:
    parole = re.findall(r"[a-z]+(?:'[a-z]+)?", (testo or "").casefold())
    return any(parola in _STOPWORD_INGLESI for parola in parole)


def _micro_italiano(testo: str) -> bool:
    """Un micro-riassunto è accettabile solo se non contiene marcatori inglesi."""
    pulito = (testo or "").strip()
    return bool(pulito) and not _contiene_stopword_inglese(pulito)


def _frasi_con_inglese(testo: str) -> list[str]:
    """Frasi con almeno due marcatori inglesi: segnale sufficiente per il copione."""
    trovate: list[str] = []
    for frase in estrai_frasi(testo or ""):
        parole = re.findall(r"[a-z]+(?:'[a-z]+)?", frase.casefold())
        if len(parole) < 2:
            continue
        marcatori = sum(1 for parola in parole if parola in _STOPWORD_INGLESI)
        if marcatori >= 2:
            trovate.append(frase.strip())
    return trovate


def _copione_ha_inglese(testo: str) -> bool:
    return bool(_frasi_con_inglese(testo))


def _traduci_titoli_breve(
    titoli: list[str],
    impostazioni: dict[str, Any] | None,
    logger: logging.Logger | None,
) -> list[str]:
    """Traduzione dedicata e opzionale dei titoli esteri; nessun titolo inglese in uscita."""
    chiave = os.environ.get("GEMINI_API_KEY", "").strip()
    if not chiave or not impostazioni:
        return []
    logger = logger or logging.getLogger("notiziario")
    elenco = [str(t).strip() for t in titoli if str(t).strip()]
    if not elenco:
        return []
    prompt = (
        'Traduci in italiano questi titoli giornalistici. Rispondi SOLO con '
        'un oggetto JSON {"titoli": ["...", "..."]}, senza testo fuori dal '
        "JSON. Ogni voce deve essere un micro-riassunto italiano di 2-5 parole, "
        "senza nomi di testate, senza virgolette, senza 'e molto altro'. "
        "Titoli:\n"
        + json.dumps(elenco, ensure_ascii=False)
    )
    try:
        risposta = _chiama_gemini(
            prompt,
            "Sei un traduttore editoriale italiano. Rispondi solo con JSON valido.",
            impostazioni,
            chiave,
            logger,
        )
        pulita = risposta.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        if pulita.startswith("["):
            dati = json.loads(pulita)
        else:
            dati = _estrai_json(risposta)
        if isinstance(dati, dict):
            dati = dati.get("titoli") or dati.get("traduzioni") or []
        if not isinstance(dati, list):
            return []
        tradotti: list[str] = []
        for voce in dati:
            breve = _accorcia_titolo_breve(str(voce))
            if len(breve.split()) < 2 or not _micro_italiano(breve):
                continue
            if breve.casefold() not in {t.casefold() for t in tradotti}:
                tradotti.append(breve)
            if len(tradotti) >= 5:
                break
        return tradotti
    except Exception as exc:
        logger.warning("Traduzione titoli non disponibile: %s.", type(exc).__name__)
        return []


def _descrizione_breve(
    titoli: list[str],
    data_riferimento: datetime,
    impostazioni: dict[str, Any] | None = None,
    logger: logging.Logger | None = None,
) -> str:
    """Fallback deterministico: data + fino a 5 titoli italiani, max 200 caratteri.

    I titoli esteri vengono esclusi. Se restano meno di due micro-riassunti,
    si tenta una traduzione LLM dedicata, solo con chiave disponibile; in
    mancanza si usa una descrizione generica italiana senza inventare fatti.
    """
    data = data_in_italiano(data_riferimento, con_giorno=False)
    parti: list[str] = []
    for titolo in titoli:
        if not _micro_italiano(titolo):
            continue
        breve = _accorcia_titolo_breve(titolo)
        if len(breve.split()) < 2 or not _micro_italiano(breve):
            continue
        if breve.casefold() in {p.casefold() for p in parti}:
            continue
        candidate = f"{data} - " + ", ".join(parti + [breve]) + "."
        if len(candidate) > 200:
            break
        parti.append(breve)
        if len(parti) >= 5:
            break
    stranieri = [
        titolo
        for titolo in titoli
        if not _micro_italiano(titolo)
    ]
    if len(parti) < 2 and stranieri:
        tradotti = _traduci_titoli_breve(stranieri, impostazioni, logger)
        for breve in tradotti:
            if breve.casefold() in {p.casefold() for p in parti}:
                continue
            candidate = f"{data} - " + ", ".join(parti + [breve]) + "."
            if len(candidate) > 200:
                break
            parti.append(breve)
            if len(parti) >= 5:
                break
    if not parti:
        return f"{data} - Notizie del giorno, aggiornamenti e approfondimenti."
    if len(parti) == 1:
        candidate = f"{data} - Notizie del giorno, {parti[0]}."
        if len(candidate) <= 200:
            return candidate
    return f"{data} - " + ", ".join(parti) + "."


def _pulisci_descrizione_breve(valore: str, data_riferimento: datetime) -> str:
    data = data_in_italiano(data_riferimento, con_giorno=False)
    testo = pulisci_testo(valore)
    testo = re.sub(r"\s+", " ", testo).strip()
    prefisso = f"{data} - "
    if not testo.startswith(prefisso):
        return ""
    resto = testo[len(prefisso) :].strip()
    if not resto or len(testo) > 200:
        return ""
    if data.casefold() in resto.casefold():
        return ""
    vietati = (
        "le principali notizie",
        "e molto altro",
        "e altro ancora",
        "ecc.",
        "eccetera",
        "e altro",
    )
    if any(vietato in resto.casefold() for vietato in vietati):
        return ""
    micro = [parte.strip() for parte in resto.split(",") if parte.strip()]
    if not 2 <= len(micro) <= 5:
        return ""
    if any(len(parte.split()) < 2 for parte in micro):
        return ""
    if any(not _micro_italiano(parte) for parte in micro):
        return ""
    return testo


def _posizione_notizia(
    voce: dict[str, Any],
    indice: int,
    selezioni: list[NotiziaSelezionata],
) -> int:
    """Posizione 1-based della notizia: campo del modello, titolo o ordine."""
    grezza = voce.get("posizione")
    try:
        posizione = int(grezza)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        posizione = 0
    if selezioni:
        massimo = max(selezione.ordine for selezione in selezioni)
        if 1 <= posizione <= massimo:
            return posizione
        titolo = pulisci_titolo(str(voce.get("titolo", "")))
        migliore = max(
            selezioni, key=lambda s: similarita_titoli(titolo, s.titolo)
        )
        punteggio = similarita_titoli(titolo, migliore.titolo)
        if punteggio >= 0.35:
            return migliore.ordine
        if 1 <= indice <= len(selezioni):
            return selezioni[indice - 1].ordine
        return migliore.ordine
    return posizione if posizione >= 1 else indice


def _finalizza_llm(
    dati: dict[str, Any],
    selezioni: list[NotiziaSelezionata],
    data_riferimento: datetime,
    target_parole: int = 0,
    modello_usato: str | None = None,
    motivo_modello: str | None = None,
    impostazioni: dict[str, Any] | None = None,
) -> dict[str, Any]:
    titolo = normalizza_mesi(pulisci_titolo(str(dati["titolo_episodio"])))
    if not titolo:
        titolo = f"Notiziario di {data_in_italiano(data_riferimento)}"
    descrizione = pulisci_testo(str(dati["descrizione"]))
    descrizione = tronca_a_frase(descrizione, 300)
    testo = _pulisci_paragrafi(_rimuovi_apertura(str(dati["testo"])))
    testo = semplifica_slop(testo)
    testo = _pulisci_paragrafi(testo)
    if not testo:
        raise LlmError("copione vuoto dopo la pulizia")

    notizie = []
    paragrafi_espliciti = any(
        isinstance(voce.get("paragrafi"), list) and voce["paragrafi"]
        for voce in dati["notizie"]
        if isinstance(voce, dict)
    )
    for indice, voce in enumerate(dati["notizie"], start=1):
        breve_voce = semplifica_slop(_normalizza_blocco(str(voce["testo"])))
        paragrafi_voce: list[str] = []
        if isinstance(voce.get("paragrafi"), list):
            for paragrafo in voce["paragrafi"]:
                normale = semplifica_slop(_normalizza_blocco(str(paragrafo)))
                if normale:
                    paragrafi_voce.append(normale)
        if not paragrafi_voce and breve_voce:
            paragrafi_voce = [breve_voce]
        paragrafi_voce = [
            p
            for p in deduplica_paragrafi("\n\n".join(paragrafi_voce)).split("\n\n")
            if p.strip()
        ]
        notizie.append(
            {
                "posizione": _posizione_notizia(voce, indice, selezioni),
                "titolo": pulisci_titolo(str(voce["titolo"])),
                "categoria": str(voce["categoria"]).strip()
                or label_categoria(selezioni[0].categoria),
                "fonti": [str(f).strip() for f in voce["fonti"] if str(f).strip()],
                "testo": breve_voce,
                "paragrafi": paragrafi_voce,
            }
        )
    for voce in notizie:
        uniti = "\n\n".join(voce["paragrafi"])
        pulito = deduplica_testo_finale(uniti, [voce["titolo"]])
        voce["paragrafi"] = [
            p.strip() for p in re.split(r"\n\s*\n", pulito) if p.strip()
        ]
    if paragrafi_espliciti:
        paragrafi_completi = [p for voce in notizie for p in voce["paragrafi"]]
        paragrafi_testo = [
            p.strip() for p in re.split(r"\n\s*\n", testo) if p.strip()
        ]
        _, chiusura = _separa_chiusura(paragrafi_testo)
        if not chiusura:
            chiusura = _CHIUSURA_DEFAULT
        testo = "\n\n".join(paragrafi_completi + [chiusura])
        testo = semplifica_slop(_pulisci_paragrafi(testo))
    if paragrafi_espliciti:
        # Il corpo è ricostruito dai paragrafi delle notizie: non riordinarlo
        # separatamente, altrimenti i blocchi TTS non corrisponderebbero più.
        trovate = True
    else:
        testo, trovate = _riordina_buone_notizie(testo, selezioni)
    if not trovate:
        positive_texts = [
            v["testo"]
            for v in notizie
            if "buone" in str(v.get("categoria", "")).casefold()
            and v.get("testo")
            and str(v["testo"]).casefold() not in testo.casefold()
        ]
        if positive_texts:
            paragrafi = [p for p in re.split(r"\n\s*\n", testo) if p.strip()]
            if paragrafi and re.match(
                r"^(queste|per oggi|è tutto|e tutto|grazie|a domani|buona)",
                paragrafi[-1].casefold(),
            ):
                chiusura = paragrafi.pop()
                testo = "\n\n".join(paragrafi + positive_texts + [chiusura])
            else:
                testo = "\n\n".join(paragrafi + positive_texts)
    testo = _garantisci_chiusura_finale(testo)
    testo = deduplica_testo_finale(testo, [n["titolo"] for n in notizie])
    if not descrizione:
        descrizione = "Le notizie del giorno lette in italiano."
    breve = _pulisci_descrizione_breve(
        str(dati.get("descrizione_breve", "")), data_riferimento
    )
    if not breve:
        titoli_fallback = [
            s.titolo
            for s in sorted(
                selezioni, key=lambda s: (not s.copertina, s.ordine)
            )
        ]
        if not titoli_fallback:
            titoli_fallback = [v["titolo"] for v in notizie]
        breve = _descrizione_breve(
            titoli_fallback, data_riferimento, impostazioni=impostazioni
        )
    parole = conta_parole(testo)
    return {
        "titolo_episodio": titolo,
        "descrizione": descrizione,
        "descrizione_breve": breve,
        "testo": testo,
        "notizie": notizie,
        "modalita": "llm",
        "motivo_fallback": None,
        "target_parole": target_parole,
        "divario_parole": max(0, target_parole - parole),
        "modello_usato": modello_usato,
        "motivo_modello": motivo_modello,
    }


def _verifica_copione_completezza(
    copione: dict[str, Any],
    selezioni: list[NotiziaSelezionata],
    materiale: list[dict[str, Any]],
) -> tuple[list[int], list[EsitoCompletezza]]:
    """Voci mancanti e domande scoperte rispetto alle selezioni."""
    ordini = {selezione.ordine for selezione in selezioni}
    notizie = copione.get("notizie")
    if not isinstance(notizie, list):
        return sorted(ordini), []

    presenti: set[int] = set()
    for voce in notizie:
        if not isinstance(voce, dict):
            continue
        try:
            posizione = int(voce.get("posizione"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if posizione in ordini:
            presenti.add(posizione)
    voci_mancanti = sorted(ordini - presenti)
    if not materiale:
        return voci_mancanti, []

    esiti: list[EsitoCompletezza] = []
    for indice, voce in enumerate(notizie, start=1):
        if not isinstance(voce, dict):
            continue
        try:
            posizione = int(voce.get("posizione"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if posizione not in ordini:
            continue
        indice_materiale, voce_materiale = _indice_materiale(
            voce, indice, materiale, selezioni
        )
        testo_materiale = _testo_materiale(voce_materiale)
        if not testo_materiale:
            continue
        titolo = str(voce.get("titolo", "") or "").strip()
        if not titolo:
            titolo = _titolo_materiale(
                voce_materiale, indice_materiale, selezioni
            )
        testo_notizia = "\n\n".join(_paragrafi_della_notizia(voce))
        esito = verifica_completezza(
            testo_notizia,
            testo_materiale,
            titolo,
            posizione=posizione,
        )
        if esito.mancanti:
            esiti.append(esito)
    return voci_mancanti, esiti


def _istruzioni_completezza_copione(
    voci_mancanti: list[int],
    esiti: list[EsitoCompletezza],
    selezioni: list[NotiziaSelezionata],
) -> str:
    """Istruzioni mirate per il retry: posizioni omesse e domande scoperte."""
    parti: list[str] = []
    if voci_mancanti:
        titoli = {selezione.ordine: selezione.titolo for selezione in selezioni}
        righe: list[str] = []
        for posizione in voci_mancanti:
            titolo = titoli.get(posizione, "")
            dettaglio = f"- posizione {posizione}"
            if titolo:
                dettaglio += f' "{titolo}"'
            dettaglio += (
                ": la voce manca in 'notizie'; aggiungila con paragrafi "
                "completi e inserisci il testo anche nel copione."
            )
            righe.append(dettaglio)
        parti.append(
            "VOCI MANCANTI: serve una voce per ogni posizione del "
            "materiale.\n" + "\n".join(righe)
        )
    messaggio = istruzioni_retry(esiti)
    if messaggio:
        parti.append(messaggio)
    if not parti:
        return ""
    return (
        "\n\n".join(parti)
        + "\nRestituisci l'intero JSON aggiornato, mantenendo tutte le voci "
        "già presenti e senza testo fuori dal JSON."
    )


def _punteggio_completezza(
    voci_mancanti: list[int],
    esiti: list[EsitoCompletezza],
) -> tuple[int, int]:
    """Priorità alle voci omesse, poi alle domande scoperte."""
    return len(voci_mancanti), sum(
        len(esito.mancanti) for esito in esiti
    )


def _come_frase(testo: str) -> str:
    testo = (testo or "").strip()
    if testo and testo[-1] in ",;:":
        return testo
    if testo and testo[-1] not in ".!?":
        testo += "."
    return testo


_PAROLE_MINUSCOLE_DOPO_VERBO = {
    "a",
    "ad",
    "adesso",
    "agli",
    "ai",
    "al",
    "alla",
    "alle",
    "allo",
    "anche",
    "ancora",
    "annuncia",
    "annunciano",
    "arriva",
    "arrivano",
    "all",
    "circa",
    "con",
    "cosa",
    "cresce",
    "crescono",
    "cronaca",
    "c",
    "d",
    "da",
    "dai",
    "dal",
    "dall",
    "dalla",
    "dalle",
    "dallo",
    "dei",
    "del",
    "dell",
    "della",
    "delle",
    "dello",
    "di",
    "dopo",
    "dove",
    "durante",
    "e",
    "è",
    "fra",
    "già",
    "gli",
    "ha",
    "hanno",
    "i",
    "ieri",
    "il",
    "in",
    "inoltre",
    "intanto",
    "l",
    "la",
    "le",
    "lo",
    "ma",
    "mentre",
    "nasce",
    "nascono",
    "negli",
    "nei",
    "nel",
    "nell",
    "nell",
    "nella",
    "nelle",
    "nello",
    "non",
    "oggi",
    "oltre",
    "ora",
    "parte",
    "partono",
    "per",
    "perché",
    "perde",
    "perdono",
    "poi",
    "prima",
    "prosegue",
    "proseguono",
    "quando",
    "quasi",
    "quest",
    "questa",
    "queste",
    "questi",
    "questo",
    "resta",
    "restano",
    "ricorda",
    "ricordano",
    "sale",
    "salgono",
    "scende",
    "scendono",
    "soccorso",
    "solo",
    "sono",
    "sostiene",
    "sostengono",
    "spiega",
    "spiegano",
    "su",
    "sua",
    "sue",
    "sugli",
    "sui",
    "sul",
    "sull",
    "sull",
    "sulla",
    "sulle",
    "sullo",
    "suo",
    "suoi",
    "torna",
    "tornano",
    "tra",
    "tuttavia",
    "un",
    "una",
    "uno",
    "vince",
    "vincono",
}


def _minuscola_dopo_secondo(testo: str) -> str:
    """Dopo "Secondo X," l'italiano vuole di norma l'iniziale minuscola.

    La applico solo a parole funzionali comuni, per non rovinare nomi propri
    o sigle (Meloni, ANSA, Ue, GTA restano invariati).
    """
    if not testo or not testo[0].isupper():
        return testo
    prima = re.match(r"[A-Za-zÀ-ÖØ-öø-ÿ']+", testo)
    if not prima:
        return testo
    parola = prima.group(0)
    base = parola.split("'", 1)[0].casefold()
    if base in _PAROLE_MINUSCOLE_DOPO_VERBO:
        return testo[0].lower() + testo[1:]
    return testo


def _entita_frase(frase: str) -> set[str]:
    entita = {
        " ".join(nome).casefold()
        for nome in estrai_nomi_propri(frase)
    }
    entita.update(re.findall(r"\b\d+(?:[.,]\d+)?\b", frase))
    return entita


def _simile_alla_testa(frase: str, testa: str, entita_testa: set[str]) -> bool:
    similarita = similarita_testi(frase, testa)
    if similarita >= 0.55:
        return True
    condivise = entita_testa & _entita_frase(frase)
    return len(condivise) >= 2 and similarita >= 0.3


def _frasi_cluster(
    cluster,
    visti: set[str] | None = None,
    testo_tradotto: str = "",
    fonte_tradotta: str = "",
):
    """Frasi dei summary del cluster, con la fonte di provenienza."""
    visti = visti if visti is not None else set()
    titolo_norm = normalizza_titolo(cluster.titolo)
    risultati: list[tuple[str, str]] = []
    sorgenti = (
        [(testo_tradotto, fonte_tradotta)]
        if testo_tradotto
        else [
            (articolo.contenuto or articolo.sommario, articolo.fonte)
            for articolo in cluster.ordina_articoli()
        ]
    )
    testa = ""
    entita_testa: set[str] = set()
    for indice_fonte, (testo_fonte, fonte_fonte) in enumerate(sorgenti):
        frasi_fonte = estrai_frasi(testo_fonte)
        if indice_fonte > 0:
            # Le fonti aggiuntive spesso ripartono con un lead equivalente:
            # salta le prime due frasi e usa solo i dettagli successivi.
            frasi_fonte = frasi_fonte[2:]
        for frase in frasi_fonte:
            frase = re.sub(r"\s+", " ", frase).strip().strip('"“”')
            if len(frase.split()) < 5:
                continue
            ultima_parola = re.sub(r"[^\wÀ-ÖØ-öø-ÿ']", "", frase.split()[-1]).casefold()
            if ultima_parola in {
                "degli",
                "delle",
                "dei",
                "del",
                "della",
                "per",
                "con",
                "nel",
                "nella",
                "a",
                "da",
                "e",
                "o",
                "ma",
            }:
                continue
            if normalizza_titolo(frase) == titolo_norm:
                continue
            chiave = normalizza_dedup(frase)
            if not chiave or any(
                similarita_testi(frase, vista) >= 0.85 for vista in visti
            ):
                continue
            if testa and _simile_alla_testa(frase, testa, entita_testa):
                continue
            if not testa:
                testa = frase
                entita_testa = _entita_frase(frase)
            visti.add(chiave)
            if frase[0].islower():
                frase = frase[0].upper() + frase[1:]
            risultati.append((_come_frase(frase), fonte_fonte))
    return risultati


def _aggiungi_frasi(
    parti: list[str],
    frasi: list[tuple[str, str]],
    target: int,
) -> None:
    """Aggiunge frasi fino al budget, citando le fonti aggiuntive."""
    usate = sum(conta_parole(p) for p in parti)
    for frase, fonte in frasi:
        if usate >= target:
            break
        parole = conta_parole(frase)
        if usate + parole > target + 30 and usate > target * 0.75:
            break
        # La fonte è già citata nell'attacco ("Secondo ANSA e Repubblica");
        # qui aggiungo solo il fatto, senza frasi di raccordo ripetute.
        parti.append(frase)
        usate += parole


_TRANSIZIONI_CATEGORIA: dict[str, tuple[str, ...]] = {
    "italia": ("In Italia,", "Sul fronte italiano,", "Dal Paese,", "Intanto, in Italia,"),
    "mondo": ("Dall'estero,", "Nel mondo,", "Sul fronte internazionale,", "Oltre confine,"),
    "economia": ("Sull'economia,", "Sul fronte economico,", "Intanto, sui conti pubblici,"),
    "tecnologia": ("Nel campo della tecnologia,", "Sul fronte digitale,", "Dalla tecnologia,"),
    "scienza-salute": ("Sul fronte della salute,", "Dalla ricerca,", "In ambito scientifico,"),
    "cultura": ("Nel mondo della cultura,", "Sul fronte culturale,", "Dalla cultura,"),
    "sport": ("Nello sport,", "Sul fronte sportivo,", "Dagli stadi,"),
    "ambiente": ("Sull'ambiente,", "Sul fronte ambientale,", "Dal clima,"),
}

_TEMA_COPERTINA = {
    "italia": "italiano",
    "mondo": "internazionale",
    "economia": "economico",
    "tecnologia": "tecnologico",
    "scienza-salute": "scientifico",
    "cultura": "culturale",
    "sport": "sportivo",
    "ambiente": "ambientale",
}

_TRANSIZIONI_BUONE = (
    "Chiudiamo con una buona notizia.",
    "Un'altra notizia positiva.",
    "Infine, una buona notizia.",
)


def _transizione_copertina(selezione: NotiziaSelezionata, indice: int) -> str:
    if indice == 0:
        return ""
    tema = _TEMA_COPERTINA.get(selezione.categoria, "delle notizie")
    pool = ("Intanto,", "Nel frattempo,", f"Sul fronte {tema},")
    return pool[(indice - 1) % len(pool)]


def _transizione_secondaria(selezione: NotiziaSelezionata, indice_categoria: int) -> str:
    pool = _TRANSIZIONI_CATEGORIA.get(
        selezione.categoria, ("Intanto,", "Nel frattempo,", "Da segnalare,")
    )
    return pool[indice_categoria % len(pool)]


def _attribuzione(fonti: list[str], indice: int) -> str:
    elenco = elenco_naturale(fonti)
    plurale = len(fonti) > 1
    pool = (
        f"Secondo {elenco},",
        f"Come {'riportano' if plurale else 'riporta'} {elenco},",
        f"Dalla ricostruzione di {elenco},",
        f"Lo {'riportano' if plurale else 'riporta'} {elenco},",
        f"Ne {'parlano' if plurale else 'parla'} {elenco},",
    )
    return pool[indice % len(pool)]


def _ripete_titolo(frase: str, titolo: str) -> bool:
    """Vero se la frase di apertura è solo il titolo raccontato di nuovo."""
    if similarita_titoli(frase, titolo) >= 0.5:
        return True
    parole_titolo = set(normalizza_titolo(titolo).split())
    if len(parole_titolo) >= 3:
        parole_frase = set(normalizza_titolo(frase).split())
        coperte = len(parole_titolo & parole_frase) / len(parole_titolo)
        if coperte >= 0.6:
            return True
    entita_titolo = _entita_frase(titolo)
    condivise = entita_titolo & _entita_frase(frase)
    return len(condivise) >= 2 and similarita_titoli(frase, titolo) >= 0.15


def _deduplica_testa(testo: str) -> str:
    """Toglie le riformulazioni della stessa apertura dentro la notizia."""
    frasi = estrai_frasi(testo)
    if len(frasi) < 3:
        return testo
    testa = " ".join(frasi[:2])
    entita_testa = _entita_frase(testa)
    tenute = list(frasi[:2])
    for frase in frasi[2:]:
        if _simile_alla_testa(frase, testa, entita_testa):
            continue
        tenute.append(frase)
    return " ".join(tenute)


def _paragrafo_notizia(
    selezione: NotiziaSelezionata,
    transizione: str,
) -> str:
    fonti = elenco_naturale(selezione.fonti)
    parti = []
    if transizione:
        parti.append(_come_frase(transizione))
    titolo = _come_frase(selezione.titolo)
    if transizione:
        titolo = _minuscola_dopo_secondo(titolo)
    parti.append(titolo)
    frasi = _frasi_cluster(
        selezione.cluster,
        testo_tradotto=selezione.testo_tradotto,
        fonte_tradotta=selezione.fonti[0] if selezione.fonti else "",
    )
    while frasi and _ripete_titolo(frasi[0][0], titolo):
        frasi.pop(0)
    if frasi:
        prima = _minuscola_dopo_secondo(frasi[0][0])
        parti.append(f"{_attribuzione(selezione.fonti, selezione.ordine)} {prima}")
        _aggiungi_frasi(parti, frasi[1:], selezione.parole_target)
    else:
        parti.append(f"La notizia è riportata da {fonti}.")
    return _deduplica_testa(" ".join(p for p in parti if p).strip())


def _paragrafo_copertina(selezione: NotiziaSelezionata, indice: int) -> str:
    return _paragrafo_notizia(selezione, _transizione_copertina(selezione, indice))


def _paragrafo_secondaria(
    selezione: NotiziaSelezionata, indice_categoria: int
) -> str:
    return _paragrafo_notizia(
        selezione, _transizione_secondaria(selezione, indice_categoria)
    )


def _paragrafo_buona(selezione: NotiziaSelezionata, indice: int) -> str:
    transizione = _TRANSIZIONI_BUONE[indice % len(_TRANSIZIONI_BUONE)]
    return _paragrafo_notizia(selezione, transizione)


def _raggruppa_secondarie(
    selezioni: list[NotiziaSelezionata],
) -> list[NotiziaSelezionata]:
    return [
        s
        for s in selezioni
        if not s.copertina and s.blocco != "buone-notizie"
    ]


def _testo_materiale(voce: dict[str, Any]) -> str:
    """Testo utile di una voce di materiale, senza date di pubblicazione."""
    parti: list[str] = []

    def aggiungi(valore: Any) -> None:
        testo = str(valore or "").strip()
        if testo:
            # Titoli e sommari sono parti distinte: senza punteggiatura finale
            # l'estrazione delle frasi li incollerebbe alla frase successiva.
            if testo[-1] not in ".!?":
                testo += "."
            parti.append(testo)

    for chiave in ("titolo", "sommario", "testo"):
        aggiungi(voce.get(chiave))
    articoli = voce.get("articoli")
    if isinstance(articoli, list):
        for articolo in articoli:
            if not isinstance(articolo, dict):
                continue
            for chiave in ("titolo", "sommario", "testo"):
                aggiungi(articolo.get(chiave))
    return "\n".join(parti)


def _titolo_materiale(
    voce: dict[str, Any],
    indice: int,
    selezioni: list[NotiziaSelezionata],
) -> str:
    titolo = str(voce.get("titolo") or "").strip()
    if titolo:
        return titolo
    # La selezione può avere un titolo tradotto: è quello che il modello vede.
    if 0 <= indice < len(selezioni):
        return selezioni[indice].titolo
    articoli = voce.get("articoli")
    if isinstance(articoli, list):
        for articolo in articoli:
            if isinstance(articolo, dict) and articolo.get("titolo"):
                return str(articolo["titolo"]).strip()
    return ""


def _indice_materiale(
    voce_notizia: dict[str, Any],
    indice: int,
    materiale: list[dict[str, Any]],
    selezioni: list[NotiziaSelezionata],
) -> tuple[int, dict[str, Any]]:
    """Trova il materiale della notizia: posizione, poi similarità del titolo."""
    if not materiale:
        return -1, {}
    try:
        posizione = int(voce_notizia.get("posizione"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        posizione = 0
    if posizione >= 1:
        for indice_materiale, voce in enumerate(materiale):
            try:
                if int(voce.get("posizione")) == posizione:
                    return indice_materiale, voce
            except (TypeError, ValueError):
                continue
        if posizione <= len(materiale):
            return posizione - 1, materiale[posizione - 1]

    titolo = str(voce_notizia.get("titolo", "") or "")
    migliore = -1
    punteggio_migliore = -1.0
    for indice_materiale, voce in enumerate(materiale):
        punteggio = similarita_titoli(
            titolo, _titolo_materiale(voce, indice_materiale, selezioni)
        )
        if punteggio > punteggio_migliore:
            migliore = indice_materiale
            punteggio_migliore = punteggio
    if migliore >= 0 and punteggio_migliore >= 0.3:
        return migliore, materiale[migliore]

    indice_sicuro = min(max(indice - 1, 0), len(materiale) - 1)
    return indice_sicuro, materiale[indice_sicuro]


def _ultimo_paragrafo_notizia(
    paragrafi_corpo: list[str],
    paragrafi_notizia: list[str],
    titolo: str,
) -> int | None:
    """Ultimo paragrafo del corpo che appartiene alla notizia indicata."""
    candidati: list[int] = []
    for indice, paragrafo in enumerate(paragrafi_corpo):
        if any(
            normalizza_dedup(paragrafo) == normalizza_dedup(originale)
            or similarita_testi(paragrafo, originale) >= 0.75
            for originale in paragrafi_notizia
            if originale.strip()
        ):
            candidati.append(indice)
    if candidati:
        return candidati[-1]

    token_titolo = {
        token
        for token in normalizza_titolo(titolo).split()
        if len(token) >= 4
    }
    if len(token_titolo) >= 2:
        for indice, paragrafo in enumerate(paragrafi_corpo):
            token_paragrafo = set(normalizza_titolo(paragrafo).split())
            if len(token_titolo & token_paragrafo) >= 2:
                candidati.append(indice)
        if candidati:
            return candidati[-1]
    return None


def migliora_completezza(
    copione: dict[str, Any],
    selezioni: list[NotiziaSelezionata],
    materiale: list[dict[str, Any]],
    logger: logging.Logger | None = None,
) -> dict[str, Any]:
    """Aggiunge al copione frasi del materiale per coprire le domande scoperte.

    Non inventa nulla: usa solo frasi già presenti nel materiale della notizia.
    Le mancanze che restano vengono registrate in ``copione["qualita"]`` e
    loggate, senza far fallire la generazione.
    """
    logger = logger or logging.getLogger("notiziario")
    if not materiale:
        copione["qualita"] = {
            "mancanti_iniziali": [],
            "aggiunte": 0,
            "mancanti_finali": [],
        }
        return copione

    notizie = copione.get("notizie")
    if not isinstance(notizie, list) or not notizie:
        copione["qualita"] = {
            "mancanti_iniziali": [],
            "aggiunte": 0,
            "mancanti_finali": [],
        }
        return copione

    mancanti_iniziali: list[dict[str, Any]] = []
    mancanti_finali: list[dict[str, Any]] = []
    aggiunte_per_notizia: dict[int, tuple[list[str], list[str], str]] = {}
    totale_aggiunte = 0
    frasi_esistenti: list[str] = []
    for voce_esistente in notizie:
        if not isinstance(voce_esistente, dict):
            continue
        for paragrafo in _paragrafi_della_notizia(voce_esistente):
            frasi_esistenti.extend(estrai_frasi(paragrafo))

    for indice, voce in enumerate(notizie, start=1):
        if not isinstance(voce, dict):
            continue
        indice_materiale, voce_materiale = _indice_materiale(
            voce, indice, materiale, selezioni
        )
        testo_materiale = _testo_materiale(voce_materiale)
        if not testo_materiale:
            continue
        titolo = str(voce.get("titolo", "") or "").strip()
        if not titolo:
            titolo = _titolo_materiale(voce_materiale, indice_materiale, selezioni)
        posizione = 0
        try:
            posizione = int(voce.get("posizione"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            posizione = 0
        if posizione < 1:
            try:
                posizione = int(voce_materiale.get("posizione"))
            except (TypeError, ValueError):
                posizione = indice_materiale + 1 if indice_materiale >= 0 else indice

        paragrafi = _paragrafi_della_notizia(voce)
        paragrafi_originali = list(paragrafi)
        testo_notizia = "\n\n".join(paragrafi)
        testo_verifica = " ".join(
            parte for parte in (titolo, testo_notizia) if parte
        )
        esito = verifica_completezza(
            testo_notizia, testo_materiale, titolo, posizione=posizione
        )
        if esito.mancanti:
            mancanti_iniziali.append(
                {
                    "posizione": posizione,
                    "titolo": titolo,
                    "mancanti": list(esito.mancanti),
                }
            )

        frasi_aggiunte: list[str] = []
        for esigenza in esito.mancanti:
            if len(frasi_aggiunte) >= 2:
                break
            stato_attuale = verifica_completezza(
                testo_notizia, testo_materiale, titolo, posizione=posizione
            )
            if esigenza not in stato_attuale.mancanti:
                continue
            frase = frase_per_esigenza(
                testo_materiale, esigenza, testo_verifica
            )
            if not frase or _copione_ha_inglese(frase):
                continue
            if any(
                similarita_testi(frase, esistente) >= 0.85
                for esistente in frasi_esistenti
            ):
                continue
            paragrafi.append(frase)
            frasi_aggiunte.append(frase)
            frasi_esistenti.append(frase)
            testo_notizia = "\n\n".join(paragrafi)
            testo_verifica = " ".join(
                parte for parte in (titolo, testo_notizia) if parte
            )

        if frasi_aggiunte:
            voce["paragrafi"] = paragrafi
            aggiunte_per_notizia[indice] = (
                frasi_aggiunte,
                paragrafi_originali,
                titolo,
            )
            totale_aggiunte += len(frasi_aggiunte)
            logger.info(
                "Copione: posizione %d (%s), aggiunte %d frasi di completezza.",
                posizione,
                titolo or "senza titolo",
                len(frasi_aggiunte),
            )

        finale = verifica_completezza(
            testo_notizia, testo_materiale, titolo, posizione=posizione
        )
        if finale.mancanti:
            mancanti_finali.append(
                {
                    "posizione": posizione,
                    "titolo": titolo,
                    "mancanti": list(finale.mancanti),
                }
            )
            logger.warning(
                "Copione: posizione %d (%s), mancano ancora: %s.",
                posizione,
                titolo or "senza titolo",
                ", ".join(finale.mancanti),
            )

    if totale_aggiunte:
        testo_originale = str(copione.get("testo") or "").strip()
        paragrafi_corpo = [
            p.strip()
            for p in re.split(r"\n\s*\n", testo_originale)
            if p.strip()
        ]
        paragrafi_corpo, chiusura = _separa_chiusura(paragrafi_corpo)
        if not chiusura:
            chiusura = _CHIUSURA_DEFAULT
        if not paragrafi_corpo:
            paragrafi_corpo = [
                paragrafo
                for voce in notizie
                if isinstance(voce, dict)
                for paragrafo in _paragrafi_della_notizia(voce)
            ]
        for indice in sorted(aggiunte_per_notizia):
            frasi, paragrafi_originali, titolo = aggiunte_per_notizia[indice]
            posizione_corpo = _ultimo_paragrafo_notizia(
                paragrafi_corpo, paragrafi_originali, titolo
            )
            if posizione_corpo is None:
                paragrafi_corpo.extend(frasi)
            else:
                paragrafi_corpo[
                    posizione_corpo + 1 : posizione_corpo + 1
                ] = frasi
        nuovo_testo = "\n\n".join(paragrafi_corpo + [chiusura])
        nuovo_testo = semplifica_slop(_pulisci_paragrafi(nuovo_testo))
        nuovo_testo = deduplica_testo_finale(
            nuovo_testo,
            [
                str(voce.get("titolo", ""))
                for voce in notizie
                if isinstance(voce, dict)
            ],
        )
        nuovo_testo = _garantisci_chiusura_finale(nuovo_testo)
        copione["testo"] = nuovo_testo
        try:
            target = int(copione.get("target_parole") or 0)
        except (TypeError, ValueError):
            target = 0
        if target:
            copione["divario_parole"] = max(
                0, target - conta_parole(nuovo_testo)
            )

    copione["qualita"] = {
        "mancanti_iniziali": mancanti_iniziali,
        "aggiunte": totale_aggiunte,
        "mancanti_finali": mancanti_finali,
    }
    if mancanti_finali:
        logger.warning(
            "Copione: completezza conclusa con %d notizie ancora scoperte.",
            len(mancanti_finali),
        )
    elif totale_aggiunte:
        logger.info(
            "Copione: completezza conclusa, %d frasi aggiunte dal materiale.",
            totale_aggiunte,
        )
    return copione


_ESPANSIONE_ESCLUSE_RE = re.compile(
    r"\b(?:leggi\s+anche|articolo\s+correlato|riproduzione\s+riservata|"
    r"tutti\s+i\s+diritti\s+riservati|fonte\s*:|sponsorizzato|"
    r"pubblicità|iscriviti|newsletter|abbonati|abbonamento|"
    r"clicca\s+qui|scopri\s+di\s+più)\b",
    re.IGNORECASE,
)


def _frasi_da_espandere(
    testo_materiale: str,
    entita_esistenti: set[str],
    frasi_esistenti: list[str],
) -> Iterator[tuple[str, set[str]]]:
    """Genera (frase, entità) con almeno un nome, numero o entità nuova.

    Non aggiorna gli insiemi: lo fa il chiamante solo quando accetta la frase,
    così i candidati scartati per budget non bloccano le notizie successive.
    """
    for grezza in estrai_frasi(testo_materiale):
        frase = re.sub(r"\s+", " ", grezza).strip().strip('"“”')
        if conta_parole(frase) < 5:
            continue
        if _copione_ha_inglese(frase):
            continue
        if _ESPANSIONE_ESCLUSE_RE.search(frase):
            continue
        entita = _entita_frase(frase)
        if not (entita - entita_esistenti):
            continue
        frase = _normalizza_blocco(_come_frase(frase))
        if not frase:
            continue
        if any(
            similarita_testi(frase, esistente) >= 0.85
            for esistente in frasi_esistenti
        ):
            continue
        yield frase, entita


def espandi_copione(
    copione: dict[str, Any],
    selezioni: list[NotiziaSelezionata],
    logger: logging.Logger | None = None,
) -> dict[str, Any]:
    """Espande ogni notizia sotto target con altre frasi del suo materiale.

    Usa solo frasi già presenti nei contenuti o nei sommari delle fonti e le
    aggiunge solo se portano almeno un nome, un numero o un'entità nuova.
    Va chiamata dopo la revisione, così le frasi aggiunte non vengono tagliate.
    """
    logger = logger or logging.getLogger("notiziario")
    notizie = copione.get("notizie")
    if not isinstance(notizie, list) or not notizie:
        return copione

    materiale = prepara_materiale(selezioni)
    targets = {s.ordine: int(s.parole_target) for s in selezioni}
    copertine = {s.ordine for s in selezioni if s.copertina}

    # Frasi ed entità già presenti in tutto il copione: niente ripetizioni.
    frasi_esistenti: list[str] = []
    entita_esistenti: set[str] = set()
    for voce in notizie:
        if not isinstance(voce, dict):
            continue
        titolo = str(voce.get("titolo") or "").strip()
        if titolo:
            frasi_esistenti.append(titolo)
            entita_esistenti.update(_entita_frase(titolo))
        for paragrafo in _paragrafi_della_notizia(voce):
            frasi_esistenti.extend(estrai_frasi(paragrafo))
            entita_esistenti.update(_entita_frase(paragrafo))

    aggiunte: list[tuple[dict[str, Any], list[str], list[str], str]] = []
    totale_aggiunte = 0
    for indice, voce in enumerate(notizie, start=1):
        if not isinstance(voce, dict):
            continue
        indice_materiale, voce_materiale = _indice_materiale(
            voce, indice, materiale, selezioni
        )
        try:
            posizione = int(voce.get("posizione"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            posizione = 0
        if posizione < 1:
            try:
                posizione = int(voce_materiale.get("posizione"))
            except (TypeError, ValueError):
                posizione = indice_materiale + 1 if indice_materiale >= 0 else indice
        target = targets.get(posizione)
        if target is None:
            try:
                target = int(voce_materiale.get("parole_target") or 0)
            except (TypeError, ValueError):
                target = 0
        if target <= 0:
            continue

        paragrafi = _paragrafi_della_notizia(voce)
        parole_prima = conta_parole(" ".join(paragrafi))
        if parole_prima >= target:
            continue
        titolo = str(voce.get("titolo") or "").strip()
        testo_materiale = _testo_materiale(voce_materiale)
        if not testo_materiale:
            logger.info(
                "Espansione: materiale esaurito per la posizione %d (%s): "
                "%d/%d parole.",
                posizione,
                titolo or "senza titolo",
                parole_prima,
                target,
            )
            if posizione in copertine and parole_prima * 10 < int(target) * 9:
                logger.warning(
                    "Espansione: copertina %d (%s) resta sotto il 90%% del "
                    "target (%d/%d parole).",
                    posizione,
                    titolo or "senza titolo",
                    parole_prima,
                    target,
                )
            continue

        nuove: list[str] = []
        parole_notizia = parole_prima
        for frase, entita in _frasi_da_espandere(
            testo_materiale,
            entita_esistenti,
            frasi_esistenti,
        ):
            parole_frase = conta_parole(frase)
            # L'ultima frase può superare il target solo se serve a non
            # lasciare la notizia sotto il 90%.
            if (
                parole_notizia + parole_frase > target + 30
                and parole_notizia >= target * 0.9
            ):
                break
            nuove.append(frase)
            frasi_esistenti.append(frase)
            entita_esistenti.update(entita)
            parole_notizia += parole_frase
            if parole_notizia >= target:
                break
        if not nuove:
            logger.info(
                "Espansione: nessuna frase nuova per la posizione %d (%s): "
                "%d/%d parole.",
                posizione,
                titolo or "senza titolo",
                parole_prima,
                target,
            )
            if posizione in copertine and parole_prima * 10 < int(target) * 9:
                logger.warning(
                    "Espansione: copertina %d (%s) resta sotto il 90%% del "
                    "target (%d/%d parole).",
                    posizione,
                    titolo or "senza titolo",
                    parole_prima,
                    target,
                )
            continue

        voce["paragrafi"] = paragrafi + nuove
        aggiunte.append((voce, nuove, paragrafi, titolo))
        totale_aggiunte += len(nuove)
        logger.info(
            "Espansione: posizione %d (%s), %d -> %d parole (target %d), "
            "%d frasi dal materiale.",
            posizione,
            titolo or "senza titolo",
            parole_prima,
            parole_notizia,
            target,
            len(nuove),
        )
        if posizione in copertine and parole_notizia * 10 < int(target) * 9:
            logger.warning(
                "Espansione: copertina %d (%s) resta sotto il 90%% del target "
                "(%d/%d parole).",
                posizione,
                titolo or "senza titolo",
                parole_notizia,
                target,
            )

    if aggiunte:
        testo_originale = str(copione.get("testo") or "").strip()
        paragrafi_corpo = [
            p.strip() for p in re.split(r"\n\s*\n", testo_originale) if p.strip()
        ]
        paragrafi_corpo, chiusura = _separa_chiusura(paragrafi_corpo)
        if not chiusura:
            chiusura = _CHIUSURA_DEFAULT
        for _, nuove, paragrafi_originali, titolo in aggiunte:
            posizione_corpo = _ultimo_paragrafo_notizia(
                paragrafi_corpo, paragrafi_originali, titolo
            )
            if posizione_corpo is None:
                paragrafi_corpo.extend(nuove)
            else:
                paragrafi_corpo[
                    posizione_corpo + 1 : posizione_corpo + 1
                ] = nuove
        nuovo_testo = _pulisci_paragrafi(
            "\n\n".join(paragrafi_corpo + [chiusura])
        )
        copione["testo"] = nuovo_testo
        copione["espansione"] = {"aggiunte": totale_aggiunte}
        if "parole" in copione:
            copione["parole"] = conta_parole(nuovo_testo)
    else:
        copione["espansione"] = {"aggiunte": 0}

    try:
        target_totale = int(copione.get("target_parole") or 0)
    except (TypeError, ValueError):
        target_totale = 0
    parole_totali = conta_parole(str(copione.get("testo") or ""))
    if target_totale:
        copione["divario_parole"] = max(0, target_totale - parole_totali)
        if parole_totali * 100 < target_totale * 85:
            logger.warning(
                "Copione: totale %d parole, sotto l'85%% del target %d "
                "(divario %d). Materiale esaurito o notizie troppo corte.",
                parole_totali,
                target_totale,
                max(0, target_totale - parole_totali),
            )
    return copione


def riduci_copione(
    copione: dict[str, Any],
    selezioni: list[NotiziaSelezionata],
    target: int,
    logger: logging.Logger,
) -> dict[str, Any]:
    """Riduce un copione troppo lungo, proteggendo almeno una parte delle copertine."""
    notizie = copione.get("notizie") or []
    if not notizie or target <= 0:
        return copione
    per_posizione = {selezione.ordine: selezione for selezione in selezioni}
    limiti: dict[int, int] = {}
    for indice, voce in enumerate(notizie):
        posizione = voce.get("posizione")
        if not isinstance(posizione, int):
            posizione = indice + 1
        selezione = per_posizione.get(posizione)
        parole_target = int(getattr(selezione, "parole_target", 0) or 0)
        copertina = bool(getattr(selezione, "copertina", False))
        limiti[indice] = max(40, int(parole_target * 0.4)) if copertina else 20

    def totale() -> int:
        return sum(
            conta_parole(paragrafo)
            for voce in notizie
            for paragrafo in voce.get("paragrafi", [])
        )

    modificato = False
    while totale() > target * 1.05:
        migliore = None
        for indice, voce in enumerate(notizie):
            paragrafi = voce.get("paragrafi") or []
            if not paragrafi:
                continue
            for posizione, paragrafo in enumerate(paragrafi):
                if len(paragrafi) == 1 and len(estrai_frasi(paragrafo)) <= 1:
                    continue
                parole = conta_parole(paragrafo)
                if parole <= limiti[indice]:
                    continue
                if migliore is None or parole > migliore[0]:
                    migliore = (parole, indice, posizione)
        if migliore is None:
            break
        _, indice, posizione = migliore
        paragrafi = notizie[indice]["paragrafi"]
        frasi = estrai_frasi(paragrafi[posizione])
        if len(frasi) > 1:
            paragrafi[posizione] = " ".join(frasi[:-1])
        else:
            paragrafi.pop(posizione)
        modificato = True

    if not modificato:
        return copione

    vecchi = [
        p.strip()
        for p in re.split(r"\n\s*\n", str(copione.get("testo") or ""))
        if p.strip()
    ]
    _, chiusura = _separa_chiusura(vecchi)
    chiusura = chiusura or _CHIUSURA_DEFAULT
    corpo = [
        paragrafo
        for voce in notizie
        for paragrafo in voce.get("paragrafi", [])
        if paragrafo.strip()
    ]
    copione["testo"] = "\n\n".join(corpo + ([chiusura] if chiusura else []))
    copione["divario_parole"] = max(
        0, target - conta_parole(copione["testo"])
    )
    logger.info(
        "Riduzione copione: %d parole (target %d).",
        conta_parole(copione["testo"]),
        target,
    )
    return copione


_PREFISSO_AGENZIA_RE = re.compile(
    r"^(?:AGI|ANSA|ADNKRONOS|ANSA\.IT|AGI\.IT)\s*[-–—:]+\s*",
    re.IGNORECASE,
)
_APERTURA_NARRATIVA_RE = re.compile(
    r"^(?:con (?:il|la|i|gli|le)\s+(?:viso|occhi|mani|voce|sorriso|lacrime|sguardo)|"
    r"nel (?:silenzio|freddo|buio|caos)|davanti|mentre|tra\b|sotto\b|sopra\b|"
    r"accanto|intorno|alla\b|al\b|dalla\b|dallo\b|nella\b|nello\b)",
    re.IGNORECASE,
)


def sistema_aperture(
    copione: dict[str, Any],
    selezioni: list[NotiziaSelezionata],
    logger: logging.Logger,
) -> dict[str, Any]:
    """Trasforma aperture romanzo in aperture da notizia; toglie i prefissi agenzia."""
    notizie = copione.get("notizie") or []
    if not notizie:
        return copione
    per_posizione = {selezione.ordine: selezione for selezione in selezioni}
    modificato = False
    for indice, voce in enumerate(notizie):
        paragrafi = voce.get("paragrafi") or []
        if not paragrafi:
            continue
        posizione = voce.get("posizione")
        if not isinstance(posizione, int):
            posizione = indice + 1
        selezione = per_posizione.get(posizione)
        titolo = str(
            voce.get("titolo")
            or (getattr(selezione, "titolo", "") if selezione else "")
        ).strip()
        primo = str(paragrafi[0]).strip()
        pulito = _PREFISSO_AGENZIA_RE.sub("", primo).strip()
        frasi = estrai_frasi(pulito)
        if not frasi:
            continue
        prima = frasi[0].strip()
        narrativa = bool(_APERTURA_NARRATIVA_RE.search(prima))
        if not narrativa and pulito == primo:
            continue
        if narrativa and titolo:
            titolo_frase = titolo.rstrip(".!?") + ". "
            if titolo.casefold() in pulito.casefold():
                titolo_frase = ""
            resto = list(frasi[1:])
            indice_fatto = next(
                (
                    i
                    for i, frase in enumerate(resto)
                    if not _APERTURA_NARRATIVA_RE.search(frase)
                ),
                None,
            )
            if indice_fatto not in (None, 0):
                resto = (
                    [resto[indice_fatto]]
                    + resto[:indice_fatto]
                    + resto[indice_fatto + 1 :]
                )
            paragrafi[0] = (titolo_frase + " ".join(resto)).strip()
        else:
            paragrafi[0] = pulito
        modificato = True
    if not modificato:
        return copione
    vecchi = [
        p.strip()
        for p in re.split(r"\n\s*\n", str(copione.get("testo") or ""))
        if p.strip()
    ]
    _, chiusura = _separa_chiusura(vecchi)
    chiusura = chiusura or _CHIUSURA_DEFAULT
    corpo = [
        paragrafo
        for voce in notizie
        for paragrafo in voce.get("paragrafi", [])
        if paragrafo.strip()
    ]
    copione["testo"] = "\n\n".join(corpo + ([chiusura] if chiusura else []))
    copione["divario_parole"] = max(
        0, int(copione.get("target_parole") or 0) - conta_parole(copione["testo"])
    )
    logger.info("Aperture: applicato formato notizia alle copertine/aperture narrative.")
    return copione


def _espandi_e_logga(
    copione: dict[str, Any],
    selezioni: list[NotiziaSelezionata],
    logger: logging.Logger,
) -> dict[str, Any]:
    """Sistema le aperture, riduce l'eccesso o espande, poi registra il totale."""
    copione = sistema_aperture(copione, selezioni, logger)
    copione = riduci_copione(
        copione,
        selezioni,
        int(copione.get("target_parole") or 0),
        logger,
    )
    try:
        copione = espandi_copione(copione, selezioni, logger)
    except Exception as exc:  # pragma: no cover - difesa finale
        logger.warning(
            "Espansione del copione non applicata (%s).",
            type(exc).__name__,
        )
    copione = riduci_copione(
        copione,
        selezioni,
        int(copione.get("target_parole") or 0),
        logger,
    )
    logger.info(
        "Copione finale: %d parole (target %d, divario %d).",
        conta_parole(copione.get("testo") or ""),
        copione.get("target_parole"),
        copione.get("divario_parole"),
    )
    return copione


def _rifinisci_e_espandi(
    copione: dict[str, Any],
    selezioni: list[NotiziaSelezionata],
    impostazioni: dict[str, Any],
    logger: logging.Logger,
    usa_llm: bool,
) -> dict[str, Any]:
    """Revisione e poi espansione: le frasi aggiunte non vengono tagliate."""
    copione = _rifinisci_senza_fallire(
        copione, impostazioni, logger, usa_llm=usa_llm
    )
    return _espandi_e_logga(copione, selezioni, logger)


def _arricchisci_senza_fallire(
    copione: dict[str, Any],
    selezioni: list[NotiziaSelezionata],
    materiale: list[dict[str, Any]],
    logger: logging.Logger,
) -> dict[str, Any]:
    try:
        return migliora_completezza(
            copione, selezioni, materiale, logger=logger
        )
    except Exception as exc:  # pragma: no cover - difesa finale
        logger.warning(
            "Completezza del copione non applicata (%s).",
            type(exc).__name__,
        )
        return copione


def _rifinisci_senza_fallire(
    copione: dict[str, Any],
    impostazioni: dict[str, Any],
    logger: logging.Logger,
    usa_llm: bool = True,
) -> dict[str, Any]:
    """Revisione finale del copione, senza mai bloccare la generazione."""
    try:
        return rifinisci_copione(
            copione, impostazioni, logger, usa_llm=usa_llm
        )
    except Exception as exc:  # pragma: no cover - difesa finale
        logger.warning(
            "Revisione del copione non applicata (%s).", type(exc).__name__
        )
        return copione


def _genera_fallback(
    selezioni: list[NotiziaSelezionata],
    data_riferimento: datetime,
    motivo: str,
    impostazioni: dict[str, Any] | None = None,
    logger: logging.Logger | None = None,
) -> dict[str, Any]:
    copertine = [s for s in selezioni if s.copertina]
    secondarie = _raggruppa_secondarie(selezioni)
    positive = [s for s in selezioni if s.blocco == "buone-notizie"]

    chiusura = "Per oggi è tutto. A domani."
    blocchi: list[str] = []
    voci: list[dict[str, Any]] = []
    for indice, selezione in enumerate(copertine):
        testo = _paragrafo_copertina(selezione, indice)
        blocchi.append(testo)
        voci.append(
            {
                "posizione": selezione.ordine,
                "titolo": selezione.titolo,
                "categoria": label_categoria(selezione.categoria),
                "fonti": selezione.fonti,
                "testo": testo,
            }
        )

    contatori: dict[str, int] = {}
    for selezione in secondarie:
        indice_categoria = contatori.get(selezione.categoria, 0)
        contatori[selezione.categoria] = indice_categoria + 1
        testo = _paragrafo_secondaria(selezione, indice_categoria)
        blocchi.append(testo)
        voci.append(
            {
                "posizione": selezione.ordine,
                "titolo": selezione.titolo,
                "categoria": label_categoria(selezione.categoria),
                "fonti": selezione.fonti,
                "testo": testo,
            }
        )

    for indice, selezione in enumerate(positive):
        testo = _paragrafo_buona(selezione, indice)
        blocchi.append(testo)
        voci.append(
            {
                "posizione": selezione.ordine,
                "titolo": selezione.titolo,
                "categoria": label_categoria("buone-notizie"),
                "fonti": selezione.fonti,
                "testo": testo,
            }
        )

    chiusura_norm = _normalizza_blocco(chiusura)
    coppie = [
        (voce, semplifica_slop(_normalizza_blocco(blocco)))
        for voce, blocco in zip(voci, blocchi)
    ]
    coppie_pulite: list[tuple[dict[str, Any], str]] = []
    for voce, normale in coppie:
        if not normale or _copione_ha_inglese(normale):
            continue
        normale = deduplica_testo_finale(normale, [voce.get("titolo", "")])
        if not normale:
            continue
        if any(similarita_testi(normale, altra) >= 0.85 for _, altra in coppie_pulite):
            continue
        coppie_pulite.append((voce, normale))
    coppie = coppie_pulite
    voci = [voce for voce, _ in coppie]
    blocchi_norm = [normale for _, normale in coppie]
    for voce, normale in coppie:
        voce["testo"] = normale
        voce["paragrafi"] = [normale]
    corpo = "\n\n".join(blocchi_norm + [chiusura_norm])
    corpo = semplifica_slop(corpo)
    corpo = deduplica_testo_finale(corpo, [v["titolo"] for v in voci])

    target = sum(s.parole_target for s in selezioni) + 15
    titoli = [v["titolo"] for v in voci[:3]]
    descrizione = (
        f"Le notizie del {data_in_italiano(data_riferimento, con_giorno=False)}: "
        + "; ".join(titoli)
        + "."
    )
    descrizione = pulisci_testo(descrizione)
    if len(descrizione) > 300:
        descrizione = descrizione[:297].rsplit(" ", 1)[0].rstrip(" ,;:") + "..."
    copione = {
        "titolo_episodio": normalizza_mesi(
            f"Notiziario di {data_in_italiano(data_riferimento)}"
        ),
        "descrizione": descrizione,
        "descrizione_breve": _descrizione_breve(
            [v["titolo"] for v in voci],
            data_riferimento,
            impostazioni=impostazioni,
        ),
        "testo": corpo,
        "notizie": voci,
        "modalita": "fallback",
        "motivo_fallback": motivo,
        "target_parole": target,
        "divario_parole": max(0, target - conta_parole(corpo)),
        "modello_usato": None,
        "motivo_modello": motivo,
    }
    logger = logger or logging.getLogger("notiziario")
    return _arricchisci_senza_fallire(
        copione,
        selezioni,
        prepara_materiale(selezioni),
        logger,
    )


def _genera_con_modello(
    modello: str,
    prompt: str,
    selezioni: list[NotiziaSelezionata],
    impostazioni: dict[str, Any],
    data_riferimento: datetime,
    budget: int,
    target: int,
    materiale: list[dict[str, Any]],
    chiave: str,
    logger: logging.Logger,
    usa_llm: bool,
    motivo_modello: str,
) -> dict[str, Any]:
    """Un tentativo completo con un modello: chiamata, validazione, revisione."""
    risposta = _chiama_gemini(
        prompt,
        _system_prompt(),
        impostazioni,
        chiave,
        logger,
        modello=modello,
    )
    dati = _estrai_json(risposta)
    _valida_risposta_llm(dati, budget)
    copione = _finalizza_llm(
        dati,
        selezioni,
        data_riferimento,
        target_parole=target,
        modello_usato=modello,
        motivo_modello=motivo_modello,
        impostazioni=impostazioni,
    )
    voci_mancanti, esiti = _verifica_copione_completezza(
        copione, selezioni, materiale
    )
    if voci_mancanti or esiti:
        istruzioni = _istruzioni_completezza_copione(
            voci_mancanti, esiti, selezioni
        )
        logger.warning(
            "Copione: completezza da correggere (%d voci mancanti, "
            "%d notizie con domande scoperte); retry mirato.",
            len(voci_mancanti),
            len(esiti),
        )
        try:
            risposta_completezza = _chiama_gemini(
                prompt + "\n\n" + istruzioni,
                _system_prompt(),
                impostazioni,
                chiave,
                logger,
                modello=modello,
            )
            dati_completezza = _estrai_json(risposta_completezza)
            _valida_risposta_llm(dati_completezza, budget)
            copione_completezza = _finalizza_llm(
                dati_completezza,
                selezioni,
                data_riferimento,
                target_parole=target,
                modello_usato=modello,
                motivo_modello=motivo_modello,
                impostazioni=impostazioni,
            )
            voci_retry, esiti_retry = _verifica_copione_completezza(
                copione_completezza, selezioni, materiale
            )
            punteggio_retry = _punteggio_completezza(voci_retry, esiti_retry)
            if (
                not _frasi_con_inglese(copione_completezza["testo"])
                and punteggio_retry
                <= _punteggio_completezza(voci_mancanti, esiti)
            ):
                copione = copione_completezza
                voci_mancanti, esiti = voci_retry, esiti_retry
                logger.info(
                    "Copione: retry completezza applicato (%d voci mancanti, "
                    "%d notizie con domande scoperte).",
                    len(voci_mancanti),
                    len(esiti),
                )
            else:
                logger.warning(
                    "Copione: retry completezza scartato perché non migliora "
                    "il risultato."
                )
        except Exception as exc:  # pragma: no cover - difesa finale
            logger.warning(
                "Copione: retry completezza non riuscito (%s); mantengo il "
                "primo copione.",
                type(exc).__name__,
            )
        if voci_mancanti or esiti:
            logger.warning(
                "Copione: restano %d voci mancanti e %d notizie con domande "
                "scoperte dopo il retry.",
                len(voci_mancanti),
                len(esiti),
            )
    copione = _arricchisci_senza_fallire(
        copione, selezioni, materiale, logger
    )
    if _frasi_con_inglese(copione["testo"]):
        raise _CopioneInInglese("copione con frasi inglesi evidenti")
    if not _lunghezza_ai_adeguata(copione, selezioni, target):
        raise _CopioneCorto(
            "copione AI troppo corto rispetto al materiale arricchito",
            copione,
        )
    return _rifinisci_senza_fallire(
        copione, impostazioni, logger, usa_llm=usa_llm
    )


def genera_copione(
    selezioni: list[NotiziaSelezionata],
    impostazioni: dict[str, Any],
    data_riferimento: datetime,
    logger: logging.Logger | None = None,
    usa_llm: bool = True,
    target_obiettivo: int = 0,
) -> dict[str, Any]:
    """Prova la catena Gemini e usa il fallback solo senza JSON validi.

    Un copione AI valido ma più corto del minimo viene conservato come
    candidato migliore, revisionato ed espanso con il materiale delle fonti.
    """
    logger = logger or logging.getLogger("notiziario")
    if not selezioni:
        raise ValueError("Nessuna notizia selezionata per il copione.")

    chiave = os.environ.get("GEMINI_API_KEY", "").strip()
    motivo = ""
    if not usa_llm:
        motivo = "LLM disattivato"
    elif not chiave:
        motivo = "GEMINI_API_KEY non impostata"
    else:
        materiale = prepara_materiale(selezioni)
        prompt, budget = _prompt_utente(materiale, data_riferimento, impostazioni)
        target = sum(s.parole_target for s in selezioni) + 15
        if target_obiettivo > 0:
            target = max(target, int(target_obiettivo) + 15)
        modelli = modelli_llm(impostazioni)
        if not modelli:
            motivo = "nessun modello LLM configurato"
            logger.warning("Copione: %s.", motivo)
        else:
            modello_primario = modelli[0]
            riserve = modelli[1:]
            motivi: list[str] = []
            copioni_corti: list[dict[str, Any]] = []
            for tentativo in (1, 2):
                try:
                    logger.info(
                        "Copione: chiamo Gemini (%s), tentativo %d.",
                        modello_primario,
                        tentativo,
                    )
                    copione = _genera_con_modello(
                        modello_primario,
                        prompt,
                        selezioni,
                        impostazioni,
                        data_riferimento,
                        budget,
                        target,
                        materiale,
                        chiave,
                        logger,
                        usa_llm,
                        "primario",
                    )
                    logger.info(
                        "Copione generato con Gemini (%s): %d parole "
                        "(target %d, divario %d).",
                        modello_primario,
                        conta_parole(copione["testo"]),
                        copione["target_parole"],
                        copione["divario_parole"],
                    )
                    return _espandi_e_logga(copione, selezioni, logger)
                except _CopioneInInglese as exc:
                    motivo_primario = f"{modello_primario}: {_redigi(exc)}"
                    motivi.append(motivo_primario)
                    logger.warning(
                        "Copione: %s tentativo %d non riuscito: %s",
                        modello_primario,
                        tentativo,
                        motivo_primario,
                    )
                    if tentativo == 1:
                        prompt = (
                            prompt
                            + "\n\nRISCRIVI TUTTO IN ITALIANO. La risposta precedente "
                            "contiene frasi inglesi: traduci titoli e citazioni e non "
                            "lasciare parole inglesi nel copione."
                        )
                except _CopioneCorto as exc:
                    copioni_corti.append(exc.copione)
                    motivo_primario = f"{modello_primario}: {_redigi(exc)}"
                    motivi.append(motivo_primario)
                    logger.warning(
                        "Copione: %s tentativo %d troppo corto (%d parole); "
                        "lo conservo come candidato.",
                        modello_primario,
                        tentativo,
                        conta_parole(exc.copione.get("testo") or ""),
                    )
                    if tentativo == 1:
                        prompt = (
                            prompt
                            + "\n\nATTENZIONE: il copione era troppo corto rispetto "
                            "al materiale. Scrivi tutte le notizie presenti nel "
                            "materiale e usa i dettagli disponibili senza inventare."
                        )
                except LlmError as exc:
                    motivo_primario = f"{modello_primario}: {_redigi(exc)}"
                    motivi.append(motivo_primario)
                    logger.warning(
                        "Copione: %s tentativo %d non riuscito: %s",
                        modello_primario,
                        tentativo,
                        motivo_primario,
                    )
                    if tentativo == 1:
                        prompt = (
                            prompt
                            + "\n\nATTENZIONE: la risposta precedente non era un JSON "
                            "valido o non rispettava lo schema. Rispondi solo con JSON "
                            "valido e completo, senza testo fuori dal JSON."
                        )
                except Exception as exc:  # pragma: no cover - difesa finale
                    motivo_primario = (
                        f"{modello_primario}: errore imprevisto "
                        f"({type(exc).__name__})"
                    )
                    motivi.append(motivo_primario)
                    logger.warning(
                        "Copione: %s tentativo %d non riuscito: %s",
                        modello_primario,
                        tentativo,
                        motivo_primario,
                    )
            logger.warning(
                "Copione: primario %s non disponibile (%s); provo %d modelli "
                "di riserva.",
                modello_primario,
                motivi[-1] if motivi else "errore sconosciuto",
                len(riserve),
            )
            for indice, modello in enumerate(riserve, start=1):
                logger.warning(
                    "Copione: provo la riserva %s (%d/%d) dopo %s.",
                    modello,
                    indice,
                    len(riserve),
                    motivi[-1] if motivi else "errore primario",
                )
                try:
                    copione = _genera_con_modello(
                        modello,
                        prompt,
                        selezioni,
                        impostazioni,
                        data_riferimento,
                        budget,
                        target,
                        materiale,
                        chiave,
                        logger,
                        usa_llm,
                        "riserva dopo errore primario",
                    )
                    logger.info(
                        "Copione generato con modello di riserva %s: %d parole.",
                        modello,
                        conta_parole(copione["testo"]),
                    )
                    return _espandi_e_logga(copione, selezioni, logger)
                except _CopioneInInglese as exc:
                    motivo_riserva = f"{modello}: {_redigi(exc)}"
                    motivi.append(motivo_riserva)
                    logger.warning(
                        "Copione: riserva %s non riuscita: %s; passo al "
                        "modello successivo.",
                        modello,
                        motivo_riserva,
                    )
                except _CopioneCorto as exc:
                    copioni_corti.append(exc.copione)
                    motivo_riserva = f"{modello}: {_redigi(exc)}"
                    motivi.append(motivo_riserva)
                    logger.warning(
                        "Copione: riserva %s troppo corta (%d parole); "
                        "la conservo come candidata.",
                        modello,
                        conta_parole(exc.copione.get("testo") or ""),
                    )
                except LlmError as exc:
                    motivo_riserva = f"{modello}: {_redigi(exc)}"
                    motivi.append(motivo_riserva)
                    logger.warning(
                        "Copione: riserva %s non riuscita: %s; passo al "
                        "modello successivo.",
                        modello,
                        motivo_riserva,
                    )
                except Exception as exc:  # pragma: no cover - difesa finale
                    motivo_riserva = (
                        f"{modello}: errore imprevisto ({type(exc).__name__})"
                    )
                    motivi.append(motivo_riserva)
                    logger.warning(
                        "Copione: riserva %s non riuscita: %s; passo al "
                        "modello successivo.",
                        modello,
                        motivo_riserva,
                    )
            if copioni_corti:
                migliore = max(
                    copioni_corti,
                    key=lambda c: conta_parole(c.get("testo") or ""),
                )
                logger.warning(
                    "Copione: nessun modello ha raggiunto la lunghezza minima; "
                    "uso il migliore copione AI valido (%d parole) invece del "
                    "fallback e lo espando dal materiale.",
                    conta_parole(migliore.get("testo") or ""),
                )
                motivo_corto = (
                    _redigi("; ".join(motivi)) if motivi else "copione AI corto"
                )
                migliore["motivo_modello"] = (
                    (migliore.get("motivo_modello") or "")
                    + "; "
                    + motivo_corto
                ).strip("; ")
                return _rifinisci_e_espandi(
                    migliore, selezioni, impostazioni, logger, usa_llm
                )
            motivo = "; ".join(motivi) if motivi else motivo
            logger.warning("Passo al copione di fallback deterministico.")

    copione = _genera_fallback(
        selezioni,
        data_riferimento,
        motivo,
        impostazioni=impostazioni,
        logger=logger,
    )
    copione = _rifinisci_e_espandi(
        copione, selezioni, impostazioni, logger, usa_llm
    )
    logger.info(
        "Copione di fallback: %d parole (target %d, divario %d; %s).",
        conta_parole(copione["testo"]),
        copione["target_parole"],
        copione["divario_parole"],
        motivo,
    )
    return copione


def prova_llm(
    impostazioni: dict[str, Any], logger: logging.Logger | None = None
) -> tuple[bool, str]:
    """Testa la chiave Gemini con una richiesta minima. Non stampa la chiave."""
    logger = logger or logging.getLogger("notiziario")
    chiave = os.environ.get("GEMINI_API_KEY", "").strip()
    if not chiave:
        return (
            False,
            "GEMINI_API_KEY non impostata. In PowerShell, senza scriverla su file: "
            "$env:GEMINI_API_KEY = [Environment]::GetEnvironmentVariable("
            "'GEMINI_API_KEY','User'); python main.py --test-llm",
        )
    prompt = (
        'Rispondi con un oggetto JSON: {"ok": true, "messaggio": '
        '"collegamento funzionante"}'
    )
    try:
        risposta = _chiama_gemini(
            prompt,
            "Rispondi soltanto con JSON valido.",
            impostazioni,
            chiave,
            logger,
        )
        dati = _estrai_json(risposta)
        if dati.get("ok") is not True:
            return False, f"Risposta inattesa: {_redigi(risposta)}"
        return (
            True,
            f"Gemini risponde. Modello: {impostazioni['llm']['modello']}. "
            f"Risposta: {_redigi(risposta)}",
        )
    except Exception as exc:
        return False, f"Gemini non disponibile: {_redigi(exc)}"


def _paragrafi_della_notizia(voce: dict[str, Any]) -> list[str]:
    """Paragrafi espliciti della notizia; fallback al suo testo breve."""
    grezzi = voce.get("paragrafi")
    if isinstance(grezzi, str):
        grezzi = [grezzi]
    paragrafi: list[str] = []
    if isinstance(grezzi, list):
        for grezzo in grezzi:
            normale = _normalizza_blocco(str(grezzo or ""))
            if normale:
                paragrafi.append(normale)
    if not paragrafi:
        testo = str(voce.get("testo", "") or "")
        paragrafi = [
            _normalizza_blocco(paragrafo)
            for paragrafo in re.split(r"\n\s*\n", testo)
            if paragrafo.strip()
        ]
        paragrafi = [p for p in paragrafi if p]
    return paragrafi


def sezioni_tts_strutturate(
    copione: dict[str, Any], pausa_interna: float = 0.3
) -> tuple[list[tuple[str, float]], list[int]]:
    """Blocchi TTS per notizia, con confini espliciti e pause interne.

    Restituisce ``(sezioni, indici_transizioni)``. Gli indici si riferiscono
    alla sezione dopo cui inserire il suono: solo tra notizie diverse.
    La pausa tra due notizie diverse è almeno ``pausa_interna`` (0.3 s),
    perché lì verrà inserito il jingle. Non c'è pausa aggiunta tra intro e
    prima notizia, né dopo l'ultima sezione; prima dell'outro resta la pausa
    interna già prevista. I paragrafi interni mantengono ``pausa_interna``.
    """
    gruppi: list[tuple[str, list[str]]] = []
    incipit = str(copione.get("incipit", "") or "").strip()
    if incipit:
        gruppi.append(("intro", [incipit]))
    for voce in copione.get("notizie") or []:
        if not isinstance(voce, dict):
            continue
        paragrafi = _paragrafi_della_notizia(voce)
        if paragrafi:
            gruppi.append(("notizia", paragrafi))
    outro = str(copione.get("outro", "") or "").strip()
    if outro:
        gruppi.append(("outro", [outro]))
    if not gruppi:
        return [], []

    sezioni: list[tuple[str, float]] = []
    ultimo_del_gruppo: list[int] = []
    for indice_gruppo, (tipo, paragrafi) in enumerate(gruppi):
        for indice_paragrafo, paragrafo in enumerate(paragrafi):
            ultimo = indice_paragrafo == len(paragrafi) - 1
            if ultimo:
                prossimo = (
                    gruppi[indice_gruppo + 1][0]
                    if indice_gruppo + 1 < len(gruppi)
                    else None
                )
                if tipo == "notizia" and prossimo == "notizia":
                    pausa = max(0.0, float(pausa_interna))
                elif prossimo == "outro":
                    # Comportamento storico: pausa prima dell'outro, senza jingle.
                    pausa = max(0.0, float(pausa_interna))
                else:
                    pausa = 0.0
            else:
                pausa = max(0.0, float(pausa_interna))
            sezioni.append((paragrafo, pausa))
        ultimo_del_gruppo.append(len(sezioni) - 1)

    transizioni: list[int] = []
    for indice_gruppo in range(len(gruppi) - 1):
        tipo_corrente = gruppi[indice_gruppo][0]
        tipo_prossimo = gruppi[indice_gruppo + 1][0]
        if tipo_corrente in {"intro", "outro"} or tipo_prossimo == "outro":
            continue
        transizioni.append(ultimo_del_gruppo[indice_gruppo])
    return sezioni, transizioni


def blocchi_per_tts(testo: str) -> list[str]:
    """Divide il copione in blocchi con pause naturali.

    Se il testo ha già paragrafi separati da riga vuota li usa; altrimenti
    raggruppa le frasi in blocchi da circa 70 parole.
    """
    paragrafi = [
        p.strip()
        for p in re.split(r"\n\s*\n", testo or "")
        if p.strip()
    ]
    if len(paragrafi) >= 2:
        return paragrafi
    frasi = estrai_frasi(testo)
    if not frasi:
        return []
    blocchi: list[str] = []
    corrente: list[str] = []
    parole = 0
    for frase in frasi:
        corrente.append(frase)
        parole += conta_parole(frase)
        if parole >= 70:
            blocchi.append(" ".join(corrente))
            corrente = []
            parole = 0
    if corrente:
        blocchi.append(" ".join(corrente))
    return blocchi
