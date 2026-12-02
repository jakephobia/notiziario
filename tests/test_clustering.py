from __future__ import annotations

from datetime import timedelta

from helpers import crea_articolo
from notiziario.clustering import clusterizza
from notiziario.fetch import Article


def test_stesso_evento_fonti_diverse():
    articoli = [
        crea_articolo(
            "Cop31, nuova bozza sul clima",
            fonte="ANSA",
            categoria="mondo",
            ore_fa=1,
        ),
        crea_articolo(
            "Cop31: la Ue respinge la nuova bozza sul clima",
            fonte="Repubblica",
            categoria="mondo",
            ore_fa=2,
        ),
        crea_articolo(
            "Cop31, la Ue si oppone alla bozza sul clima",
            fonte="Il Post",
            categoria="mondo",
            ore_fa=3,
        ),
    ]
    clusters = clusterizza(articoli, soglia=0.58)
    assert len(clusters) == 1
    assert clusters[0].numero_fonti == 3
    assert clusters[0].fonti == ["ANSA", "Il Post", "Repubblica"]
    assert clusters[0].categoria == "mondo"


def test_stessa_fonte_conta_una_volta():
    articoli = [
        crea_articolo(
            "Meloni incontra Trump alla Casa Bianca",
            fonte="ANSA",
            categoria="mondo",
            ore_fa=1,
        ),
        crea_articolo(
            "Meloni e Trump, incontro alla Casa Bianca",
            fonte="ANSA",
            categoria="mondo",
            ore_fa=2,
        ),
    ]
    clusters = clusterizza(articoli, soglia=0.58)
    assert len(clusters) == 1
    assert clusters[0].numero_fonti == 1
    assert clusters[0].fonti == ["ANSA"]
    assert not clusters[0].multi_fonte


def test_notizie_diverse_restano_separate():
    articoli = [
        crea_articolo("Juve batte il Venezia 2-0", fonte="ANSA", categoria="sport"),
        crea_articolo(
            "Nuova bozza Cop31 sul clima", fonte="Repubblica", categoria="mondo"
        ),
    ]
    clusters = clusterizza(articoli, soglia=0.58)
    assert len(clusters) == 2


def test_ordinamento_per_fonti_poi_freschezza():
    articoli = [
        crea_articolo("Cop31 nuova bozza sul clima", fonte="ANSA", ore_fa=10),
        crea_articolo("Cop31 nuova bozza sul clima", fonte="Repubblica", ore_fa=11),
        crea_articolo("Cop31 nuova bozza sul clima", fonte="Il Post", ore_fa=12),
        crea_articolo("Manovra approvata dal governo", fonte="ANSA", ore_fa=1),
        crea_articolo("Manovra approvata dal governo", fonte="Repubblica", ore_fa=2),
        crea_articolo("Juve batte il Venezia", fonte="ANSA", ore_fa=0.1),
    ]
    clusters = clusterizza(articoli, soglia=0.58)
    assert clusters[0].numero_fonti == 3
    assert clusters[1].numero_fonti == 2
    assert clusters[2].numero_fonti == 1


def test_titoli_vuoti_non_si_fondono():
    articoli = [
        crea_articolo("", fonte="ANSA", ore_fa=1),
        crea_articolo("", fonte="Repubblica", ore_fa=2),
    ]
    clusters = clusterizza(articoli, soglia=0.58)
    assert len(clusters) == 2


def test_nessun_articolo():
    assert clusterizza([]) == []


def test_non_unisce_categorie_diverse_senza_segnali_forti():
    articoli = [
        crea_articolo(
            "Nuova bozza sul clima",
            fonte="ANSA",
            categoria="mondo",
            ore_fa=1,
        ),
        crea_articolo(
            "Nuova bozza sul clima",
            fonte="Repubblica",
            categoria="ambiente",
            ore_fa=2,
        ),
    ]
    clusters = clusterizza(articoli, soglia=0.5)
    assert len(clusters) == 2
    assert {c.categoria for c in clusters} == {"mondo", "ambiente"}


def test_categorie_diverse_con_due_entita_si_fondono():
    articoli = [
        crea_articolo(
            "Meloni incontra Trump alla Casa Bianca",
            fonte="ANSA",
            categoria="mondo",
            ore_fa=1,
        ),
        crea_articolo(
            "Vertice Meloni-Trump alla Casa Bianca",
            fonte="Repubblica",
            categoria="italia",
            ore_fa=2,
        ),
    ]
    clusters = clusterizza(articoli, soglia=0.58)
    assert len(clusters) == 1
    assert clusters[0].numero_fonti == 2


def test_politica_e_economia_stessa_manovra_si_fondono():
    articoli = [
        crea_articolo(
            "Manovra, Meloni annuncia 30 miliardi per le imprese",
            fonte="ANSA",
            categoria="italia",
            ore_fa=1,
        ),
        crea_articolo(
            "Manovra da 30 miliardi, l'annuncio di Meloni alle imprese",
            fonte="Il Sole 24 Ore",
            categoria="economia",
            ore_fa=2,
        ),
    ]
    clusters = clusterizza(articoli, soglia=0.58)
    assert len(clusters) == 1
    assert clusters[0].numero_fonti == 2


def test_manovra_30_e_35_miliardi_restano_separate():
    articoli = [
        crea_articolo(
            "Manovra da 30 miliardi per le imprese",
            fonte="ANSA",
            categoria="economia",
            ore_fa=1,
        ),
        crea_articolo(
            "Manovra da 35 miliardi per le imprese",
            fonte="Repubblica",
            categoria="economia",
            ore_fa=2,
        ),
    ]
    clusters = clusterizza(articoli, soglia=0.5)
    assert len(clusters) == 2


def test_manovra_con_gli_stessi_numeri_si_unisce():
    articoli = [
        crea_articolo(
            "Manovra da 30 miliardi per le imprese",
            fonte="ANSA",
            categoria="economia",
            ore_fa=1,
        ),
        crea_articolo(
            "Manovra, 30 miliardi per imprese e famiglie",
            fonte="Repubblica",
            categoria="economia",
            ore_fa=2,
        ),
    ]
    clusters = clusterizza(articoli, soglia=0.58)
    assert len(clusters) == 1
    assert clusters[0].numero_fonti == 2


def test_secondo_passaggio_unisce_sommari_quasi_identici():
    sommario = (
        "La Banca centrale europea ha aumentato i tassi di interesse di 25 "
        "punti base per contrastare l'inflazione e sostenere la crescita."
    )
    articoli = [
        crea_articolo(
            "Bce alza i tassi di interesse",
            fonte="ANSA",
            categoria="economia",
            sommario=sommario,
            ore_fa=1,
        ),
        crea_articolo(
            "Eurozona, stretta monetaria della Bce",
            fonte="Repubblica",
            categoria="economia",
            sommario=sommario,
            ore_fa=2,
        ),
    ]
    clusters = clusterizza(articoli, soglia=0.58)
    assert len(clusters) == 1
    assert clusters[0].numero_fonti == 2


def test_secondo_passaggio_non_unisce_numeri_incompatibili():
    sommario = (
        "Il governo ha presentato la manovra con risorse per imprese, "
        "famiglie e riduzione delle tasse nel prossimo anno."
    )
    articoli = [
        crea_articolo(
            "Manovra da 30 miliardi per le imprese",
            fonte="ANSA",
            categoria="economia",
            sommario=sommario,
            ore_fa=1,
        ),
        crea_articolo(
            "Manovra da 35 miliardi per le imprese",
            fonte="Repubblica",
            categoria="economia",
            sommario=sommario,
            ore_fa=2,
        ),
    ]
    clusters = clusterizza(articoli, soglia=0.5)
    assert len(clusters) == 2


def test_sommari_con_importi_diversi_non_si_fondono():
    articoli = [
        crea_articolo(
            "Manovra approvata dal governo",
            fonte="ANSA",
            categoria="economia",
            sommario="La manovra vale 30 miliardi per imprese e famiglie.",
            ore_fa=1,
        ),
        crea_articolo(
            "Manovra approvata dal governo",
            fonte="Repubblica",
            categoria="economia",
            sommario="La manovra vale 35 miliardi per imprese e famiglie.",
            ore_fa=2,
        ),
    ]
    clusters = clusterizza(articoli, soglia=0.5)
    assert len(clusters) == 2


def test_secondo_passaggio_rispetta_il_confine_di_categoria():
    sommario = (
        "La Banca centrale europea ha aumentato i tassi di interesse di 25 "
        "punti base per contrastare l'inflazione e sostenere la crescita."
    )
    articoli = [
        crea_articolo(
            "Bce alza i tassi di interesse",
            fonte="ANSA",
            categoria="economia",
            sommario=sommario,
            ore_fa=1,
        ),
        crea_articolo(
            "Bce alza i tassi di interesse",
            fonte="Repubblica",
            categoria="mondo",
            sommario=sommario,
            ore_fa=2,
        ),
    ]
    clusters = clusterizza(articoli, soglia=0.5)
    assert len(clusters) == 2
