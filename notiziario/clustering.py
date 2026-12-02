"""Raggruppamento degli articoli che raccontano lo stesso evento."""

from __future__ import annotations

import hashlib
import logging
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime

from .fetch import Article
from .testi import (
    estrai_entita_forti,
    firma_numerica,
    firme_numeriche_compatibili,
    normalizza_titolo,
    similarita_normalizzate,
    token_significativi,
)


@dataclass
class Cluster:
    articoli: list[Article] = field(default_factory=list)

    @property
    def fonti(self) -> list[str]:
        return sorted({a.fonte for a in self.articoli})

    @property
    def numero_fonti(self) -> int:
        return len(self.fonti)

    @property
    def multi_fonte(self) -> bool:
        return self.numero_fonti >= 2

    @property
    def freschezza(self) -> datetime:
        return max(a.pubblicato for a in self.articoli)

    @property
    def titolo(self) -> str:
        """Titolo dell'articolo più fresco; è la voce del cluster."""
        return max(self.articoli, key=lambda a: a.pubblicato).titolo

    @property
    def sommario(self) -> str:
        for articolo in sorted(self.articoli, key=lambda a: a.pubblicato, reverse=True):
            if articolo.sommario:
                return articolo.sommario
        return ""

    @property
    def categoria(self) -> str:
        conteggi = Counter(a.categoria for a in self.articoli)
        massimo = max(conteggi.values())
        candidate = {c for c, n in conteggi.items() if n == massimo}
        if len(candidate) == 1:
            return next(iter(candidate))
        for articolo in sorted(self.articoli, key=lambda a: a.pubblicato, reverse=True):
            if articolo.categoria in candidate:
                return articolo.categoria
        return next(iter(candidate))

    @property
    def categorie(self) -> set[str]:
        """Categoria base più le etichette sovrapposte (cronaca, PR, ...)."""
        # Import locale: classificazione usa i campi del cluster e non deve
        # creare un ciclo all'import del modulo.
        from .classificazione import categorie_cluster

        return categorie_cluster(self)

    @property
    def notiziabilita(self) -> int:
        """Punteggio strutturale 1-5, senza entità specifiche del ciclo news."""
        from .classificazione import notiziabilita_cluster

        return notiziabilita_cluster(self)

    @property
    def id(self) -> str:
        base = "|".join(sorted(a.id for a in self.articoli))
        return hashlib.sha1(base.encode("utf-8")).hexdigest()[:16]

    @property
    def link_principale(self) -> str:
        return max(self.articoli, key=lambda a: a.pubblicato).link

    def ordina_articoli(self) -> list[Article]:
        return sorted(self.articoli, key=lambda a: a.pubblicato, reverse=True)


class _UnionFind:
    def __init__(self, dimensione: int) -> None:
        self._padre = list(range(dimensione))
        self._rango = [0] * dimensione

    def trova(self, nodo: int) -> int:
        while self._padre[nodo] != nodo:
            self._padre[nodo] = self._padre[self._padre[nodo]]
            nodo = self._padre[nodo]
        return nodo

    def unisci(self, primo: int, secondo: int) -> None:
        radice_a = self.trova(primo)
        radice_b = self.trova(secondo)
        if radice_a == radice_b:
            return
        if self._rango[radice_a] < self._rango[radice_b]:
            radice_a, radice_b = radice_b, radice_a
        self._padre[radice_b] = radice_a
        if self._rango[radice_a] == self._rango[radice_b]:
            self._rango[radice_a] += 1


_MIN_SEGNALI_FORTI_CROSS_CATEGORIA = 2
_SOGLIA_CONTENUTI = 0.75
_MIN_TOKEN_CONTENUTI = 10
_MIN_TOKEN_COMUNI_CONTENUTI = 8
_MIN_TOKEN_RARI_CONTENUTI = 6


def _testo_secondo_passaggio(articolo: Article) -> str:
    """Sommario e contenuto, quando presenti, per il confronto prudente."""
    parti = [articolo.sommario or "", articolo.contenuto or ""]
    return " ".join(parte for parte in parti if parte.strip())


def _firma_numerica_forte(
    firma: frozenset[tuple[str, str]],
) -> frozenset[tuple[str, str]]:
    """Importi e misure; gli anni da soli sono segnali troppo deboli."""
    return frozenset(
        (valore, unita)
        for valore, unita in firma
        if unita or not (valore.isdigit() and 1900 <= int(valore) <= 2100)
    )


def _numeri_forti(firma: frozenset[tuple[str, str]]) -> set[str]:
    return {valore for valore, _ in _firma_numerica_forte(firma)}


def _firme_forti_compatibili(
    prima: frozenset[tuple[str, str]],
    seconda: frozenset[tuple[str, str]],
) -> bool:
    """Basta un numero forte in comune; nessun numero non blocca.

    È più permissiva dell'uguaglianza usata sui titoli: nei sommari possono
    comparire dettagli numerici in più, ma due importi chiave diversi (30 e 35
    miliardi) non devono fondere la stessa notizia.
    """
    if not prima or not seconda:
        return True
    for valore_prima, unita_prima in prima:
        for valore_seconda, unita_seconda in seconda:
            if valore_prima != valore_seconda:
                continue
            if not unita_prima or not unita_seconda or unita_prima == unita_seconda:
                return True
    return False


def _segnali_forti_condivisi(
    entita_prima: frozenset[str],
    entita_seconda: frozenset[str],
    numeri_prima: set[str],
    numeri_seconda: set[str],
) -> int:
    return len(entita_prima & entita_seconda) + len(numeri_prima & numeri_seconda)


def clusterizza(
    articoli: list[Article],
    soglia: float = 0.58,
    logger: logging.Logger | None = None,
    max_per_feed: int = 30,
    max_totale: int = 3000,
    soglia_contenuti: float = _SOGLIA_CONTENUTI,
) -> list[Cluster]:
    """Raggruppa per titoli compatibili e, in seconda battuta, per contenuti.

    Il confronto sui titoli richiede la stessa categoria, salvo che due
    articoli di categorie diverse condividano almeno due segnali forti
    (entità o numeri). La firma numerica evita che titoli identici dopo la
    rimozione dei numeri — per esempio "manovra da 30 miliardi" e "manovra da
    35 miliardi" — finiscano nello stesso cluster.

    Il numero di "fonti distinte" è sempre calcolato sull'insieme dei nomi
    delle testate, quindi più articoli della stessa fonte contano una volta.
    """
    logger = logger or logging.getLogger("notiziario")
    if not articoli:
        return []

    # Cap per feed e totale: la freschezza decide cosa resta.
    ordinati = sorted(articoli, key=lambda a: a.pubblicato, reverse=True)
    contatori: Counter[str] = Counter()
    limitati: list[Article] = []
    for articolo in ordinati:
        if max_per_feed > 0 and contatori[articolo.feed_url or articolo.fonte] >= max_per_feed:
            continue
        limitati.append(articolo)
        contatori[articolo.feed_url or articolo.fonte] += 1
        if len(limitati) >= max_totale:
            break
    if len(limitati) != len(articoli):
        logger.info(
            "Clustering: limito da %d a %d articoli (max %d per feed, %d totali).",
            len(articoli),
            len(limitati),
            max_per_feed,
            max_totale,
        )
    articoli = limitati

    normalizzati = [normalizza_titolo(a.titolo) for a in articoli]
    entita = [estrai_entita_forti(a.titolo) for a in articoli]
    firme = [firma_numerica(a.titolo) for a in articoli]
    firme_forti_sommario = [
        _firma_numerica_forte(firma_numerica(a.sommario or "")) for a in articoli
    ]
    numeri_forti = [_numeri_forti(firma) for firma in firme]
    unione = _UnionFind(len(articoli))

    # Blocking sui titoli: coppie con almeno 2 token rari condivisi.
    frequenza: Counter[str] = Counter()
    for titolo in normalizzati:
        frequenza.update(set(titolo.split()))
    soglia_raro = max(50, int(len(normalizzati) * 0.05))
    indice_token: dict[str, list[int]] = defaultdict(list)
    for indice, titolo in enumerate(normalizzati):
        for token in set(titolo.split()):
            if len(token) >= 4 and frequenza[token] <= soglia_raro:
                indice_token[token].append(indice)

    coppie_titolo: Counter[tuple[int, int]] = Counter()
    for lista in indice_token.values():
        for posizione, primo in enumerate(lista):
            for secondo in lista[posizione + 1 :]:
                coppie_titolo[(primo, secondo)] += 1
    candidati = {
        coppia for coppia, token_comuni in coppie_titolo.items() if token_comuni >= 2
    }

    # Le entità e i numeri forti aprono solo coppie cross-categoria: il
    # confronto tra categorie diverse richiede almeno due segnali condivisi.
    frequenza_entita: Counter[str] = Counter()
    for insieme in entita:
        frequenza_entita.update(insieme)
    indice_entita: dict[str, list[int]] = defaultdict(list)
    for indice, insieme in enumerate(entita):
        for nome in insieme:
            if frequenza_entita[nome] <= soglia_raro:
                indice_entita[nome].append(indice)

    frequenza_numeri: Counter[str] = Counter()
    for valori in numeri_forti:
        frequenza_numeri.update(valori)
    indice_numeri: dict[str, list[int]] = defaultdict(list)
    for indice, valori in enumerate(numeri_forti):
        for valore in valori:
            if frequenza_numeri[valore] <= soglia_raro:
                indice_numeri[valore].append(indice)

    for indice in (indice_entita, indice_numeri):
        for lista in indice.values():
            for posizione, primo in enumerate(lista):
                for secondo in lista[posizione + 1 :]:
                    if articoli[primo].categoria != articoli[secondo].categoria:
                        candidati.add((primo, secondo))

    confronti_titoli = 0
    for i, j in candidati:
        if not firme_numeriche_compatibili(firme[i], firme[j]):
            continue
        if not _firme_forti_compatibili(
            firme_forti_sommario[i], firme_forti_sommario[j]
        ):
            continue
        if articoli[i].categoria != articoli[j].categoria:
            segnali = _segnali_forti_condivisi(
                entita[i], entita[j], numeri_forti[i], numeri_forti[j]
            )
            if segnali < _MIN_SEGNALI_FORTI_CROSS_CATEGORIA:
                continue
        confronti_titoli += 1
        if similarita_normalizzate(normalizzati[i], normalizzati[j]) >= soglia:
            unione.unisci(i, j)

    # Secondo passaggio prudente: solo coppie con molti token rari condivisi,
    # titoli numericamente compatibili e alta similarità a token su
    # sommario/contenuto. Non basta una somiglianza generica per unire.
    testi_contenuto = [_testo_secondo_passaggio(a) for a in articoli]
    token_contenuto = [token_significativi(testo) for testo in testi_contenuto]
    frequenza_contenuto: Counter[str] = Counter()
    for tokens in token_contenuto:
        frequenza_contenuto.update(tokens)
    indice_contenuto: dict[str, list[int]] = defaultdict(list)
    for indice, tokens in enumerate(token_contenuto):
        if len(tokens) < _MIN_TOKEN_CONTENUTI:
            continue
        for token in tokens:
            if len(token) >= 4 and frequenza_contenuto[token] <= soglia_raro:
                indice_contenuto[token].append(indice)

    coppie_contenuto: Counter[tuple[int, int]] = Counter()
    for lista in indice_contenuto.values():
        for posizione, primo in enumerate(lista):
            for secondo in lista[posizione + 1 :]:
                coppie_contenuto[(primo, secondo)] += 1

    confronti_contenuti = 0
    unioni_contenuti = 0
    for (i, j), token_rari_comuni in coppie_contenuto.items():
        if token_rari_comuni < _MIN_TOKEN_RARI_CONTENUTI:
            continue
        if unione.trova(i) == unione.trova(j):
            continue
        if not firme_numeriche_compatibili(firme[i], firme[j]):
            continue
        if not _firme_forti_compatibili(
            firme_forti_sommario[i], firme_forti_sommario[j]
        ):
            continue
        if articoli[i].categoria != articoli[j].categoria:
            segnali = _segnali_forti_condivisi(
                entita[i], entita[j], numeri_forti[i], numeri_forti[j]
            )
            if segnali < _MIN_SEGNALI_FORTI_CROSS_CATEGORIA:
                continue
        primo = token_contenuto[i]
        secondo = token_contenuto[j]
        if len(primo) < _MIN_TOKEN_CONTENUTI or len(secondo) < _MIN_TOKEN_CONTENUTI:
            continue
        comuni = len(primo & secondo)
        if comuni < _MIN_TOKEN_COMUNI_CONTENUTI:
            continue
        similarita = comuni / len(primo | secondo)
        if similarita < soglia_contenuti:
            continue
        confronti_contenuti += 1
        unione.unisci(i, j)
        unioni_contenuti += 1

    gruppi: dict[int, list[Article]] = {}
    for indice, articolo in enumerate(articoli):
        radice = unione.trova(indice)
        gruppi.setdefault(radice, []).append(articolo)

    clusters = []
    for gruppo in gruppi.values():
        gruppo.sort(key=lambda a: a.pubblicato, reverse=True)
        clusters.append(Cluster(articoli=gruppo))

    clusters.sort(key=lambda c: (-c.numero_fonti, -c.freschezza.timestamp(), c.titolo))
    multi = sum(1 for c in clusters if c.multi_fonte)
    logger.info(
        "Clustering: %d articoli, %d confronti titoli, %d confronti contenuti "
        "(%d unioni), %d notizie, %d con più fonti (soglia %.2f, contenuti %.2f).",
        len(articoli),
        confronti_titoli,
        confronti_contenuti,
        unioni_contenuti,
        len(clusters),
        multi,
        soglia,
        soglia_contenuti,
    )
    return clusters
