"""Arricchimento degli articoli selezionati con il testo completo della pagina."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor, wait
from copy import deepcopy
from datetime import datetime, timedelta
from html import unescape
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup

from .config import ROOT
from .fetch import Article
from .selezione import NotiziaSelezionata
from .sicurezza import (
    FetchHttpError,
    UrlRifiutato,
    fetch_con_limite,
    headers_browser,
    valida_url_pubblica,
)
from .tempo import adesso_roma, iso_roma, parse_iso
from .testi import (
    pulisci_testo,
    pulisci_titolo,
    rimuovi_elementi_pubblicitari,
    tronca_a_frase,
)

try:
    import trafilatura

    _HA_TRAFILATURA = True
except ImportError:  # pragma: no cover - fallback documentato
    trafilatura = None
    _HA_TRAFILATURA = False


USER_AGENT = "NotiziarioBot/0.3 (lettore RSS personale)"
_ROBOTS_CACHE: dict[str, tuple[RobotFileParser | None, str]] = {}
_ROBOTS_CACHE_LOCK = threading.Lock()
# Cambiare versione invalida le cache create con estrazioni precedenti.
# La versione 4 esclude gli script dalla rilevazione paywall e distingue
# gli errori di rete transitori (cache negativa breve) dai paywall reali.
_CACHE_VERSION = 4
_TITOLI_PARAGRAFO_XPATH = ["//h1", "//h2", "//h3", "//h4", "//h5", "//h6"]

# Frasi di blocco forti: le singole parole "abbonamento" o "abbonati" non
# bastano, perché compaiono normalmente in articoli che parlano di abbonamenti
# e nei moduli per la newsletter.
PAYWALL_FRASI = (
    "abbonati per continuare",
    "abbonati per leggere",
    "contenuto riservato agli abbonati",
    "riservato agli abbonati",
    "continua a leggere con",
    "accedi per continuare",
    "solo per abbonati",
    "hai raggiunto il limite di articoli",
    "per leggere l'articolo completo",
    "sblocca l'articolo",
    "subscription required",
    "subscribe to continue",
)
# Alias mantenuto per compatibilità con eventuali import interni.
_PAYWALL_FRASI = PAYWALL_FRASI

# Marcatori di markup specifici di un muro paywall. Sono deliberatamente più
# stretti di "paywall|subscription": un widget newsletter con classi come
# "subscription-form" o "newsletter" non deve far scartare un articolo.
_PAYWALL_MARKER = re.compile(
    r"paywall"
    r"|subscriber[-_]only"
    r"|subscription[-_]wall"
    r"|premium[-_]wall"
    r"|content[-_]gate"
    r"|article[-_]gate"
    r"|premium[-_]content",
    re.IGNORECASE,
)
_PAYWALL_ATTRIBUTI = ("class", "id", "data-testid", "data-component", "data-module")
_PAYWALL_ACCESSO_A_PAGAMENTO = re.compile(
    r'["\']?isaccessibleforfree["\']?\s*:\s*["\']?\s*(?:false|0)\b'
    r'|isaccessibleforfree[^>]{0,200}?content\s*=\s*["\']?\s*(?:false|0)\b'
    r'|content\s*=\s*["\']?\s*(?:false|0)\b[^>]{0,200}?isaccessibleforfree',
    re.IGNORECASE,
)


def _cache_dir(impostazioni: dict[str, Any]) -> Path:
    valore = Path(impostazioni.get("arricchimento", {}).get("cache_dir", "cache/articoli"))
    return valore if valore.is_absolute() else ROOT / valore


def _cache_path(url: str, impostazioni: dict[str, Any]) -> Path:
    nome = hashlib.sha256(url.encode("utf-8")).hexdigest()[:32] + ".json"
    return _cache_dir(impostazioni) / nome


def _normalizza_segnale(testo: str) -> str:
    return " ".join(
        unescape(testo or "")
        .replace("\u2019", "'")
        .replace("\xa0", " ")
        .casefold()
        .split()
    )


def _contiene_frase_paywall(testo: str) -> bool:
    normalizzato = _normalizza_segnale(testo)
    return any(frase in normalizzato for frase in PAYWALL_FRASI)


def _valore_jsonld_false(valore: Any) -> bool:
    if isinstance(valore, bool):
        return valore is False
    if isinstance(valore, (int, float)):
        return valore == 0
    if isinstance(valore, str):
        return valore.strip().casefold() in {"false", "0", "no"}
    return False


def _jsonld_blocca_accesso(dati: Any) -> bool:
    if isinstance(dati, dict):
        for chiave, valore in dati.items():
            if str(chiave).casefold() == "isaccessibleforfree":
                if _valore_jsonld_false(valore):
                    return True
            if _jsonld_blocca_accesso(valore):
                return True
    elif isinstance(dati, list):
        return any(_jsonld_blocca_accesso(voce) for voce in dati)
    return False


def _jsonld_segnala_paywall(soup: BeautifulSoup) -> bool:
    for script in soup.find_all("script"):
        tipo = str(script.get("type") or "").casefold()
        if "ld+json" not in tipo:
            continue
        grezzo = script.string or script.get_text() or ""
        if not grezzo.strip():
            continue
        if _PAYWALL_ACCESSO_A_PAGAMENTO.search(grezzo):
            return True
        try:
            dati = json.loads(grezzo)
        except (json.JSONDecodeError, TypeError):
            continue
        if _jsonld_blocca_accesso(dati):
            return True
    return False


def _meta_blocca_accesso(soup: BeautifulSoup) -> bool:
    for meta in soup.find_all("meta"):
        proprieta = " ".join(
            str(meta.get(nome) or "") for nome in ("property", "name", "itemprop")
        ).casefold()
        if "isaccessibleforfree" not in proprieta:
            continue
        contenuto = str(meta.get("content") or "").strip().casefold()
        if contenuto in {"false", "0", "no"}:
            return True
    return False


def _marcatori_paywall(soup: BeautifulSoup) -> bool:
    for tag in soup.find_all(True):
        if tag.name in {"script", "style", "noscript", "template"}:
            continue
        for attributo in _PAYWALL_ATTRIBUTI:
            valore = tag.get(attributo)
            if not valore:
                continue
            pezzi = valore if isinstance(valore, (list, tuple)) else str(valore).split()
            if any(_PAYWALL_MARKER.search(str(pezzo)) for pezzo in pezzi):
                return True
    return False


def _testo_visibile(soup: BeautifulSoup) -> str:
    # Script, widget di iscrizione e navigazione non sono testo dell'articolo:
    # escluderli evita falsi positivi su newsletter e menu.
    for tag in soup.find_all(
        ["script", "style", "noscript", "template", "form", "nav", "footer", "aside"]
    ):
        tag.decompose()
    return soup.get_text(" ")


def _rileva_paywall(html: str, testo: str) -> bool:
    """True se la pagina presenta un blocco paywall o un muro di accesso.

    Guarda solo segnali affidabili: JSON-LD/meta isAccessibleForFree=false,
    contenitori con marcatori paywall specifici e frasi di blocco forti nel
    testo visibile. Script, moduli newsletter e parole come "abbonamento" non
    bastano, per non scartare articoli normali.
    """
    html = html or ""
    if not html:
        return _contiene_frase_paywall(testo)
    soup = BeautifulSoup(html, "html.parser")
    if (
        _jsonld_segnala_paywall(soup)
        or _meta_blocca_accesso(soup)
        or _marcatori_paywall(soup)
    ):
        return True
    visibile = _testo_visibile(soup)
    return _contiene_frase_paywall(f"{testo or ''}\n{visibile}")


def leggi_cache(
    url: str, impostazioni: dict[str, Any], adesso: datetime | None = None
) -> dict[str, Any] | None:
    path = _cache_path(url, impostazioni)
    if not path.exists():
        return None
    try:
        dati = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if dati.get("url") != url:
        return None
    if dati.get("versione") != _CACHE_VERSION:
        return None
    salvato = parse_iso(dati.get("salvato", ""))
    if not salvato:
        return None
    conf = impostazioni.get("arricchimento", {})
    if dati.get("negativo"):
        # Errori HTTP transitori: non restano in cache quanto un articolo.
        minuti = max(1, int(conf.get("ttl_negativo_minuti", 15)))
        scadenza = timedelta(minutes=minuti)
    else:
        ttl = int(conf.get("ttl_ore", 24))
        scadenza = timedelta(hours=ttl)
    if (adesso or adesso_roma()) - salvato > scadenza:
        return None
    return dati


def scrivi_cache(
    url: str,
    impostazioni: dict[str, Any],
    testo: str | None,
    parziale: bool,
    motivo: str,
    adesso: datetime | None = None,
    paywall: bool = False,
    negativo: bool = False,
) -> None:
    path = _cache_path(url, impostazioni)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "url": url,
                "versione": _CACHE_VERSION,
                "testo": testo,
                "parziale": bool(parziale),
                "motivo": motivo,
                "paywall": bool(paywall),
                "negativo": bool(negativo),
                "salvato": iso_roma(adesso or adesso_roma()),
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _robots_url(url: str) -> str:
    parti = urlsplit(url)
    return f"{parti.scheme}://{parti.netloc}/robots.txt"


def robots_consenti(
    url: str,
    impostazioni: dict[str, Any],
    logger: logging.Logger | None = None,
) -> bool:
    logger = logger or logging.getLogger("notiziario")
    if not impostazioni.get("arricchimento", {}).get("rispetta_robots", True):
        return True
    chiave = urlsplit(url).netloc.casefold()
    # La cache è condivisa tra i worker del ThreadPoolExecutor: il lock
    # protegge letture e scritture, il fetch resta fuori dal lock.
    with _ROBOTS_CACHE_LOCK:
        if chiave in _ROBOTS_CACHE:
            parser, _ = _ROBOTS_CACHE[chiave]
            return True if parser is None else parser.can_fetch(USER_AGENT, url)
    parser: RobotFileParser | None = None
    testo = ""
    try:
        contenuto, _, status = fetch_con_limite(
            _robots_url(url),
            timeout=int(impostazioni["arricchimento"]["timeout"]),
            max_bytes=100_000,
            max_redirect=2,
            headers=headers_browser(USER_AGENT),
        )
        testo = contenuto.decode("utf-8", errors="replace")
        parser = RobotFileParser()
        parser.parse(testo.splitlines())
    except (requests.RequestException, UrlRifiutato, FetchHttpError) as exc:
        logger.warning(
            "robots.txt non raggiungibile per %s (%s): consento il fetch per policy.",
            chiave,
            type(exc).__name__,
        )
        parser = None
    with _ROBOTS_CACHE_LOCK:
        _ROBOTS_CACHE[chiave] = (parser, testo)
    consentito = True if parser is None else parser.can_fetch(USER_AGENT, url)
    if not consentito:
        logger.info("Robots.txt vieta %s: uso il summary.", url)
    return consentito


def _estrazione_bs4(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "nav", "footer", "aside", "form"]):
        tag.decompose()
    rimuovi_elementi_pubblicitari(soup)
    for tag in soup(["h1", "h2", "h3", "h4", "h5", "h6"]):
        tag.decompose()
    paragrafi = []
    for p in soup.find_all(["p", "li", "blockquote"]):
        # Una <blockquote> che contiene paragrafi verrebbe contata due volte:
        # il testo dei <p> interni arriva già, nell'ordine del documento.
        if p.name == "blockquote" and p.find(["p", "li", "blockquote"]):
            continue
        testo = pulisci_testo(p.get_text(" "))
        if len(testo) >= 40:
            paragrafi.append(testo)
    return "\n\n".join(paragrafi)


def estrai_da_html(
    html: str,
    titolo: str,
    min_caratteri: int = 300,
) -> tuple[str | None, bool, str]:
    """Restituisce (testo, parziale, motivo). Testo None = usa il summary."""
    if not html:
        return None, True, "HTML vuoto"
    testo = ""
    if _HA_TRAFILATURA:
        try:
            testo = trafilatura.extract(
                html,
                include_comments=False,
                include_tables=False,
                favor_recall=True,
                output_format="txt",
                prune_xpath=_TITOLI_PARAGRAFO_XPATH,
            ) or ""
        except Exception:
            testo = ""
    if len(testo) < min_caratteri:
        testo = _estrazione_bs4(html)
    testo = pulisci_testo(testo)
    titre = pulisci_titolo(titolo)
    if titre and testo.casefold().startswith(titre.casefold()):
        testo = testo[len(titre) :].lstrip(" .:-–—")
    testo = " ".join(testo.split())
    if len(testo) < min_caratteri:
        return None, True, "estratto troppo corto"
    return testo, False, "ok"


def arricchisci_articolo(
    articolo: Article,
    impostazioni: dict[str, Any],
    logger: logging.Logger | None = None,
    adesso: datetime | None = None,
) -> bool:
    """Arricchisce un Article; False se resta il summary."""
    logger = logger or logging.getLogger("notiziario")
    conf = impostazioni.get("arricchimento", {})
    if not conf.get("attivo", True):
        return False
    if articolo.contenuto:
        return True
    cache = leggi_cache(articolo.link, impostazioni, adesso)
    if cache is not None:
        paywall_cache = (
            bool(cache.get("paywall")) or cache.get("motivo") == "paywall"
        )
        articolo.paywall = paywall_cache
        if paywall_cache:
            # Anche una cache incoerente con del testo non deve far riemergere
            # il contenuto riservato: resta valido il solo sommario RSS.
            articolo.contenuto = ""
            articolo.contenuto_parziale = True
            articolo.arricchito = True
            logger.info(
                "Paywall in cache per %s: uso il sommario RSS.", articolo.link
            )
            return False
        if cache.get("testo") and not cache.get("parziale"):
            articolo.contenuto = pulisci_testo(str(cache["testo"]))
            articolo.arricchito = True
            articolo.contenuto_parziale = False
            return True
        articolo.contenuto_parziale = True
        return False

    if not robots_consenti(articolo.link, impostazioni, logger):
        articolo.contenuto_parziale = True
        scrivi_cache(
            articolo.link,
            impostazioni,
            None,
            True,
            "robots",
            adesso,
        )
        return False
    try:
        valida_url_pubblica(articolo.link, risolvi=True)
        html_bytes, _, _ = fetch_con_limite(
            articolo.link,
            timeout=int(conf.get("timeout", 15)),
            max_bytes=int(conf.get("max_bytes", 2_000_000)),
            max_redirect=int(conf.get("max_redirect", 3)),
            headers=headers_browser(USER_AGENT),
        )
        html = html_bytes.decode("utf-8", errors="replace")
    except requests.RequestException as exc:
        # Timeout e errori di rete sono transitori: nessuna cache, così il
        # prossimo giro può ritentare subito.
        motivo = f"fetch: {type(exc).__name__}"
        articolo.contenuto_parziale = True
        logger.info(
            "Arricchimento saltato per %s (%s): nessuna cache.", articolo.link, motivo
        )
        return False
    except (UrlRifiutato, FetchHttpError) as exc:
        motivo = f"fetch: {type(exc).__name__}"
        articolo.contenuto_parziale = True
        scrivi_cache(
            articolo.link,
            impostazioni,
            None,
            True,
            motivo,
            adesso,
            negativo=True,
        )
        logger.info(
            "Arricchimento saltato per %s (%s): cache negativa breve.",
            articolo.link,
            motivo,
        )
        return False

    testo, parziale, motivo = estrai_da_html(
        html,
        articolo.titolo,
        int(conf.get("min_caratteri_estratto", 300)),
    )
    if _rileva_paywall(html, testo or ""):
        articolo.paywall = True
        articolo.contenuto = ""
        articolo.contenuto_parziale = True
        articolo.arricchito = True
        scrivi_cache(
            articolo.link,
            impostazioni,
            None,
            True,
            "paywall",
            adesso,
            paywall=True,
        )
        logger.info("Paywall rilevato per %s: uso il sommario RSS.", articolo.link)
        return False
    articolo.paywall = False
    if testo:
        massimo = int(conf.get("max_caratteri_articolo", 6000))
        testo = tronca_a_frase(testo, massimo)
        articolo.contenuto = testo
        articolo.arricchito = True
        articolo.contenuto_parziale = parziale
    else:
        articolo.contenuto_parziale = True
    scrivi_cache(articolo.link, impostazioni, testo, parziale, motivo, adesso)
    return bool(testo)


def _articoli_da_arricchire(
    selezioni: list[NotiziaSelezionata], massimo: int, per_cluster: int
) -> list[Article]:
    articoli: list[Article] = []
    for selezione in selezioni:
        for articolo in selezione.cluster.ordina_articoli()[:per_cluster]:
            if len(articoli) >= massimo:
                return articoli
            articoli.append(articolo)
    return articoli


def _chiave_host(url: str) -> str:
    return urlsplit(url or "").netloc.casefold()


def _arricchisci_con_limite_host(
    articolo: Article,
    impostazioni: dict[str, Any],
    logger: logging.Logger,
    adesso: datetime | None,
    semafori: dict[str, threading.BoundedSemaphore],
    lock: threading.Lock,
    limite_host: int,
) -> bool:
    chiave = _chiave_host(articolo.link)
    with lock:
        semaforo = semafori.get(chiave)
        if semaforo is None:
            semaforo = threading.BoundedSemaphore(limite_host)
            semafori[chiave] = semaforo
    with semaforo:
        return arricchisci_articolo(articolo, impostazioni, logger, adesso)


def arricchisci_selezioni(
    selezioni: list[NotiziaSelezionata],
    impostazioni: dict[str, Any],
    logger: logging.Logger | None = None,
    adesso: datetime | None = None,
) -> dict[str, Any]:
    logger = logger or logging.getLogger("notiziario")
    conf = impostazioni.get("arricchimento", {})
    riepilogo = {
        "attivo": bool(conf.get("attivo", True)),
        "articoli": 0,
        "arricchiti": 0,
        "parziali": 0,
        "paywall": 0,
        "falliti": 0,
        "non_completati": 0,
        "caratteri": 0,
    }
    if not riepilogo["attivo"]:
        return riepilogo
    massimo = int(conf.get("max_articoli", 20))
    per_cluster = int(conf.get("max_per_cluster", 3))
    articoli = _articoli_da_arricchire(selezioni, massimo, per_cluster)
    riepilogo["articoli"] = len(articoli)
    if not articoli:
        logger.info("Arricchimento: nessun articolo da arricchire.")
        return riepilogo

    worker = max(1, int(conf.get("max_workers", 4)))
    limite_host = max(1, min(int(conf.get("max_per_host", 2)), worker))
    deadline = max(0.0, float(conf.get("deadline_secondi", 120)))
    # I worker lavorano su copie: chi non finisce entro la deadline non può
    # modificare l'articolo dopo il conteggio (risultati stabili e sommario).
    copie = [deepcopy(articolo) for articolo in articoli]
    semafori: dict[str, threading.BoundedSemaphore] = {}
    lock = threading.Lock()
    pool = ThreadPoolExecutor(
        max_workers=min(worker, len(copie)), thread_name_prefix="arricchisci"
    )
    futures = []
    try:
        for copia in copie:
            futures.append(
                pool.submit(
                    _arricchisci_con_limite_host,
                    copia,
                    impostazioni,
                    logger,
                    adesso,
                    semafori,
                    lock,
                    limite_host,
                )
            )
        completati, _ = wait(futures, timeout=deadline)
    finally:
        # I futures non ancora partiti vengono annullati; quelli in corso
        # restano isolati sulle copie e non alterano i risultati.
        pool.shutdown(wait=False, cancel_futures=True)

    for articolo, copia, future in zip(articoli, copie, futures):
        if future not in completati:
            riepilogo["non_completati"] += 1
            riepilogo["parziali"] += 1
            articolo.contenuto_parziale = True
            logger.info(
                "Deadline arricchimento: %s usa il sommario RSS.", articolo.link
            )
            continue
        try:
            arricchito = bool(future.result())
        except Exception as exc:  # pragma: no cover - difesa
            riepilogo["falliti"] += 1
            articolo.contenuto_parziale = True
            logger.warning(
                "Arricchimento fallito per %s (%s).",
                articolo.link,
                type(exc).__name__,
            )
            continue
        articolo.contenuto = copia.contenuto
        articolo.contenuto_parziale = copia.contenuto_parziale
        articolo.arricchito = copia.arricchito
        articolo.paywall = copia.paywall
        if articolo.paywall:
            riepilogo["paywall"] += 1
        if arricchito:
            riepilogo["arricchiti"] += 1
            riepilogo["caratteri"] += len(articolo.contenuto or "")
        elif articolo.contenuto_parziale:
            riepilogo["parziali"] += 1
        else:
            riepilogo["falliti"] += 1

    logger.info(
        "Arricchimento: %d articoli provati, %d arricchiti, %d parziali, "
        "%d paywall (solo sommario RSS), %d falliti, %d non completati "
        "entro la deadline, %d caratteri.",
        riepilogo["articoli"],
        riepilogo["arricchiti"],
        riepilogo["parziali"],
        riepilogo["paywall"],
        riepilogo["falliti"],
        riepilogo["non_completati"],
        riepilogo["caratteri"],
    )
    if riepilogo["paywall"]:
        logger.warning(
            "Paywall: %d articoli su %d usano il solo sommario RSS.",
            riepilogo["paywall"],
            riepilogo["articoli"],
        )
    return riepilogo
