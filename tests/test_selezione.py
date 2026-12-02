from __future__ import annotations

import pytest

from helpers import crea_articolo, crea_cluster
from notiziario.config import carica_impostazioni
from notiziario.selezione import seleziona


SOMMARIO_LUNGO_NEUTRO = (
    "La giornata si è aperta con una lieve crescita dei listini. "
    "Gli operatori hanno seguito l'andamento delle principali piazze europee. "
    "Nel pomeriggio gli scambi sono rimasti regolari. "
    "Gli analisti hanno commentato la seduta con prudenza. "
    "Le prospettive per le prossime settimane restano incerte. "
    "I risparmiatori attendono i prossimi dati economici."
)

SOMMARIO_RICCO = (
    "Il governo ha approvato la manovra dopo una lunga discussione. "
    "Il testo prevede fondi per la scuola, la sanità e i trasporti. "
    "Sono previsti 500 milioni per i laboratori e 300 milioni per le famiglie. "
    "La discussione in Parlamento continuerà nelle prossime settimane. "
    "Il voto finale è atteso entro la fine dell'anno. "
    "Le opposizioni hanno chiesto modifiche al testo. "
    "Il ministro dell'Economia ha difeso le scelte del governo. "
    "Le associazioni dei consumatori chiedono più chiarezza. "
    "I sindacati hanno annunciato un incontro con il governo. "
    "La manovra vale circa 30 miliardi di euro."
)


def multi(titolo, fonti, categoria, ore_fa=1):
    return crea_cluster(
        [
            crea_articolo(
                titolo,
                fonte=fonte,
                categoria=categoria,
                ore_fa=ore_fa + indice * 0.1,
            )
            for indice, fonte in enumerate(fonti)
        ]
    )


def test_copertine_rispettano_categorie_attive():
    preset = carica_impostazioni()["preset"]["standard"]
    clusters = [
        multi(
            "Cop31 nuova bozza sul clima",
            ["ANSA", "Repubblica", "Il Post"],
            "ambiente",
            1,
        ),
        multi(
            "Juve batte il Venezia",
            ["ANSA", "Il Post"],
            "sport",
            2,
        ),
        multi(
            "Premio Strega, la dozzina",
            ["ANSA", "Repubblica"],
            "cultura",
            3,
        ),
        multi("Notizia Italia", ["ANSA", "Repubblica"], "italia", 1),
        multi("Notizia Mondo", ["ANSA", "Il Post"], "mondo", 2),
        crea_cluster([crea_articolo("Notizia Economia", categoria="economia", ore_fa=3)]),
        crea_cluster(
            [crea_articolo("Notizia Tecnologia", categoria="tecnologia", ore_fa=4)]
        ),
        crea_cluster(
            [crea_articolo("Notizia Scienza", categoria="scienza-salute", ore_fa=5)]
        ),
    ]
    attive = [
        "italia",
        "mondo",
        "economia",
        "tecnologia",
        "scienza-salute",
        "cultura",
    ]
    scelte = seleziona(clusters, preset, attive)
    copertine = [s for s in scelte if s.copertina]
    secondarie = [s for s in scelte if not s.copertina]
    assert len(copertine) == 2
    assert {s.categoria for s in copertine} == {"italia", "mondo"}
    assert all(s.categoria in attive for s in scelte)
    assert len(scelte) <= preset["max_notizie"]
    assert len(secondarie) == 4


def test_override_numero_notizie():
    preset = carica_impostazioni()["preset"]["standard"]
    clusters = [
        multi("Prima notizia multi", ["ANSA", "Repubblica"], "italia", 1),
        multi("Seconda notizia multi", ["ANSA", "Il Post"], "mondo", 2),
        crea_cluster([crea_articolo("Terza notizia", categoria="economia")]),
    ]
    scelte = seleziona(clusters, preset, ["italia", "mondo", "economia"], max_notizie=3)
    assert len(scelte) == 3
    assert sum(1 for s in scelte if s.copertina) == 2
    assert sum(1 for s in scelte if not s.copertina) == 1


def test_se_non_ci_sono_multi_completa_con_singoli_recenti():
    preset = carica_impostazioni()["preset"]["svelto"]
    clusters = [
        crea_cluster([crea_articolo("Vecchia", ore_fa=10)]),
        crea_cluster([crea_articolo("Recente", ore_fa=1)]),
        crea_cluster([crea_articolo("Media", ore_fa=5)]),
        crea_cluster([crea_articolo("Altra", ore_fa=2)]),
    ]
    scelte = seleziona(clusters, preset, ["italia"])
    assert scelte[0].copertina is True
    assert scelte[0].titolo == "Recente"
    assert len([s for s in scelte if s.copertina]) == 3
    assert len(scelte) <= preset["max_notizie"]


def test_evita_notizie_quasi_identiche():
    preset = carica_impostazioni()["preset"]["svelto"]
    clusters = [
        crea_cluster([crea_articolo("Juve batte il Venezia", ore_fa=1)]),
        crea_cluster([crea_articolo("Juve batte il Venezia", ore_fa=2)]),
        crea_cluster([crea_articolo("Notizia diversa sul governo", ore_fa=3)]),
    ]
    scelte = seleziona(clusters, preset, ["italia"], max_notizie=3)
    titoli = [s.titolo for s in scelte]
    assert titoli.count("Juve batte il Venezia") == 1


def test_sport_spento_non_entra_in_copertina():
    preset = carica_impostazioni()["preset"]["standard"]
    clusters = [
        multi(
            "Paura per Paredes, sviene in diretta alla festa del Boca",
            ["ANSA", "Repubblica"],
            "sport",
            1,
        ),
        multi("Notizia italiana multi", ["ANSA", "Il Post"], "italia", 2),
        crea_cluster([crea_articolo("Notizia economia", categoria="economia")]),
    ]
    attive = ["italia", "economia", "buone-notizie"]
    scelte = seleziona(clusters, preset, attive)
    assert all(s.categoria != "sport" for s in scelte)
    assert all("Paredes" not in s.titolo for s in scelte)
    assert scelte[0].copertina
    assert scelte[0].categoria == "italia"


def test_buone_notizie_in_chiusura_e_riducono_le_secondarie():
    preset = carica_impostazioni()["preset"]["standard"]
    clusters = [
        multi("Governo approva la manovra", ["ANSA", "Repubblica"], "italia", 1),
        multi("Cop31, nuova bozza sul clima", ["ANSA", "Il Post"], "mondo", 2),
    ]
    titoli = [
        "Borsa di Milano in rialzo",
        "Nuova cura per l'emicrania",
        "Mostra apre a Venezia",
        "Stadio pieno per la finale",
        "Sole e caldo in arrivo",
        "Startup assume cento persone",
        "Treno veloce verso Parigi",
        "Biblioteca apre di sera",
    ]
    for indice, titolo in enumerate(titoli):
        clusters.append(
            crea_cluster(
                [
                    crea_articolo(
                        titolo,
                        categoria="economia" if indice % 2 else "cultura",
                        ore_fa=3 + indice * 0.1,
                    )
                ]
            )
        )
    positive = [
        crea_cluster(
            [
                crea_articolo(
                    "Ragazzi ripuliscono il parco",
                    fonte="Buone Notizie",
                    categoria="buone-notizie",
                    ore_fa=4,
                )
            ]
        ),
        crea_cluster(
            [
                crea_articolo(
                    "Volontari salvano una biblioteca",
                    fonte="Buone Notizie",
                    categoria="buone-notizie",
                    ore_fa=5,
                )
            ]
        ),
    ]
    scelte = seleziona(
        clusters,
        preset,
        ["italia", "mondo", "economia", "cultura", "cronaca", "buone-notizie"],
        buone_notizie=positive,
    )
    assert len(scelte) == 12
    assert len(scelte) <= preset["max_notizie"]
    assert sum(1 for s in scelte if s.copertina) == 2
    positive_scelte = [s for s in scelte if s.blocco == "buone-notizie"]
    assert len(positive_scelte) == 2
    assert [s.blocco for s in scelte[-2:]] == [
        "buone-notizie",
        "buone-notizie",
    ]
    assert scelte[-1].categoria == "buone-notizie"
    assert sum(1 for s in scelte if s.blocco == "secondaria") == 8


def test_buone_notizie_inattive_non_entrano():
    preset = carica_impostazioni()["preset"]["standard"]
    positive = [
        crea_cluster(
            [
                crea_articolo(
                    "Scoperta positiva",
                    fonte="Buone Notizie",
                    categoria="buone-notizie",
                )
            ]
        )
    ]
    clusters = [crea_cluster([crea_articolo("Notizia Italia")]), *positive]
    scelte = seleziona(
        clusters,
        preset,
        ["italia"],
        buone_notizie=positive,
    )
    assert all(s.blocco != "buone-notizie" for s in scelte)


def test_buona_notizia_generalista_resta_nel_blocco_finale():
    preset = {
        **carica_impostazioni()["preset"]["standard"],
        "copertine": 0,
        "secondarie": 1,
        "max_notizie": 2,
        "buone_notizie": 1,
    }
    positiva = crea_cluster(
        [
            crea_articolo(
                "Volontari ripuliscono il parco",
                categoria="italia",
                fonte="ANSA",
            )
        ]
    )
    scelte = seleziona(
        [positiva],
        preset,
        ["italia", "buone-notizie"],
        max_notizie=2,
        buone_notizie=[positiva],
    )
    assert len(scelte) == 1
    assert scelte[0].blocco == "buone-notizie"
    assert scelte[0].categoria == "buone-notizie"
    assert "italia" in scelte[0].categorie
    assert scelte[0].notiziabilita > 0


def test_solo_categorie_attive_per_le_secondarie():
    preset = carica_impostazioni()["preset"]["svelto"]
    clusters = [
        multi("Notizia copertina", ["ANSA", "Repubblica"], "sport", 1),
        crea_cluster([crea_articolo("Notizia cultura", categoria="cultura")]),
        crea_cluster([crea_articolo("Notizia sport", categoria="sport")]),
    ]
    scelte = seleziona(clusters, preset, ["cultura"], max_notizie=6)
    secondarie = [s for s in scelte if not s.copertina]
    assert all(s.categoria == "cultura" for s in secondarie)

def test_sport_da_feed_generalista_escluso_se_categoria_spenta():
    preset = carica_impostazioni()["preset"]["standard"]
    clusters = [
        multi("Festa a Borgo Panigale per Marquez e Ducati", ["ANSA", "Repubblica"], "sport", 1)
    ]
    assert seleziona(clusters, preset, ["italia", "economia"]) == []
    attive = seleziona(clusters, preset, ["sport"])
    assert len(attive) == 1
    assert attive[0].categoria == "sport"


def test_live_blog_escluso_se_ci_sono_alternative():
    preset = carica_impostazioni()["preset"]["svelto"]
    clusters = [
        crea_cluster([crea_articolo("Australian politics live", categoria="mondo", ore_fa=1)]),
        crea_cluster([crea_articolo("Notizia italiana", categoria="italia", ore_fa=2)]),
    ]
    scelte = seleziona(clusters, preset, ["italia", "mondo"], max_notizie=2)
    assert all("live" not in s.titolo.casefold() for s in scelte)
    assert any(s.titolo == "Notizia italiana" for s in scelte)


def test_live_blog_unico_non_viene_selezionato():
    preset = carica_impostazioni()["preset"]["svelto"]
    clusters = [
        crea_cluster([crea_articolo("Politica australiana in diretta", categoria="mondo")])
    ]
    assert seleziona(clusters, preset, ["mondo"]) == []


def test_copertine_scelte_per_notiziabilita_non_per_fonti():
    preset = {**carica_impostazioni()["preset"]["standard"], "copertine": 1}
    cultura = multi(
        "Premio Strega, la dozzina",
        ["ANSA", "Repubblica", "Il Post"],
        "cultura",
        1,
    )
    italia = crea_cluster(
        [
            crea_articolo(
                "Governo approva la manovra",
                categoria="italia",
                sommario=SOMMARIO_RICCO,
                ore_fa=5,
            )
        ]
    )
    scelte = seleziona(
        [cultura, italia],
        preset,
        ["italia", "cultura", "cronaca"],
        max_notizie=3,
    )
    assert scelte[0].copertina
    assert scelte[0].titolo == "Governo approva la manovra"
    assert scelte[0].notiziabilita == 4


def test_secondarie_escludono_notiziabilita_uno():
    preset = {
        **carica_impostazioni()["preset"]["standard"],
        "copertine": 0,
        "secondarie": 2,
        "max_notizie": 2,
        "buone_notizie": 0,
    }
    promozionale = crea_cluster(
        [
            crea_articolo(
                "Esce in libreria il nuovo romanzo",
                categoria="cultura",
                sommario="Presentazione del libro in libreria.",
                ore_fa=1,
            )
        ]
    )
    normale = crea_cluster(
        [
            crea_articolo(
                "Il governo approva la manovra",
                categoria="italia",
                ore_fa=2,
            )
        ]
    )
    scelte = seleziona(
        [promozionale, normale],
        preset,
        ["italia", "cultura", "cronaca", "promozione"],
        max_notizie=2,
    )
    assert scelte
    assert all(s.notiziabilita > 1 for s in scelte)
    assert all(s.titolo != "Esce in libreria il nuovo romanzo" for s in scelte)


def test_hard_exclusion_delle_etichette_disattivate():
    preset = {
        **carica_impostazioni()["preset"]["standard"],
        "copertine": 1,
        "max_notizie": 4,
        "buone_notizie": 0,
    }
    nera = crea_cluster(
        [
            crea_articolo(
                "Femminicidio a Roma, uomo arrestato: ha ucciso la compagna",
                categoria="italia",
            )
        ]
    )
    assert seleziona([nera], preset, ["italia", "cronaca"]) == []
    scelte = seleziona(
        [nera], preset, ["italia", "cronaca", "cronaca-nera"], max_notizie=4
    )
    assert len(scelte) == 1
    assert "cronaca-nera" in scelte[0].categorie

    promozionale = crea_cluster(
        [
            crea_articolo(
                "Esce in libreria il nuovo romanzo",
                categoria="cultura",
                sommario="Presentazione del libro in libreria.",
            )
        ]
    )
    assert seleziona([promozionale], preset, ["cultura"]) == []


def test_notizia_selezionata_espone_le_etichette_multiple():
    preset = carica_impostazioni()["preset"]["svelto"]
    guerra = crea_cluster(
        [
            crea_articolo(
                "Guerra in Medio Oriente, nuova offensiva",
                categoria="mondo",
            )
        ]
    )
    scelte = seleziona(
        [guerra], preset, ["mondo", "cronaca"], max_notizie=2
    )
    assert len(scelte) == 1
    selezione = scelte[0]
    assert selezione.categoria == "mondo"
    assert {"mondo", "cronaca"} <= selezione.categorie
    assert selezione.notiziabilita == 4


def _preset_con_copertine(quante: int = 1) -> dict:
    return {
        **carica_impostazioni()["preset"]["standard"],
        "copertine": quante,
        "buone_notizie": 0,
    }


def test_copertina_single_source_corta_non_scelta_se_esiste_multi_fonte():
    preset = _preset_con_copertine(1)
    importante_corta = crea_cluster(
        [
            crea_articolo(
                "Governo approva la manovra",
                categoria="italia",
                sommario="Il governo ha approvato la manovra.",
                ore_fa=1,
            )
        ]
    )
    materiale = multi(
        "Premio Strega, la dozzina",
        ["ANSA", "Repubblica"],
        "cultura",
        2,
    )
    scelte = seleziona(
        [importante_corta, materiale],
        preset,
        ["italia", "cultura", "cronaca"],
        max_notizie=2,
    )
    assert scelte[0].copertina
    assert scelte[0].titolo == "Premio Strega, la dozzina"


def test_copertina_single_source_corta_scelta_senza_alternative():
    preset = _preset_con_copertine(1)
    unica = crea_cluster(
        [
            crea_articolo(
                "Governo approva la manovra",
                categoria="italia",
                sommario="Il governo ha approvato la manovra.",
                ore_fa=1,
            )
        ]
    )
    scelte = seleziona(
        [unica], preset, ["italia", "cronaca"], max_notizie=1
    )
    assert scelte and scelte[0].copertina
    assert scelte[0].titolo == "Governo approva la manovra"


def test_copertina_single_source_con_sommario_ricco_e_ammessa():
    preset = _preset_con_copertine(1)
    ricca = crea_cluster(
        [
            crea_articolo(
                "Governo approva la manovra",
                categoria="italia",
                sommario=SOMMARIO_RICCO,
                ore_fa=1,
            )
        ]
    )
    materiale = multi(
        "Premio Strega, la dozzina",
        ["ANSA", "Repubblica"],
        "cultura",
        2,
    )
    scelte = seleziona(
        [ricca, materiale],
        preset,
        ["italia", "cultura", "cronaca"],
        max_notizie=2,
    )
    assert scelte[0].copertina
    assert scelte[0].titolo == "Governo approva la manovra"


def test_secondaria_con_sommario_corto_non_scelta_se_ce_un_alternativa():
    preset = {
        **carica_impostazioni()["preset"]["standard"],
        "copertine": 0,
        "secondarie": 1,
        "max_notizie": 1,
        "buone_notizie": 0,
    }
    corta = crea_cluster(
        [
            crea_articolo(
                "Governo approva la manovra",
                fonte="ANSA",
                categoria="italia",
                sommario="Il governo ha approvato la manovra.",
                ore_fa=1,
            ),
            crea_articolo(
                "Governo approva la manovra",
                fonte="Repubblica",
                categoria="italia",
                sommario="Il governo ha approvato la manovra.",
                ore_fa=1.1,
            ),
        ]
    )
    lunga = crea_cluster(
        [
            crea_articolo(
                "La Borsa di Milano chiude in rialzo",
                categoria="economia",
                sommario=SOMMARIO_LUNGO_NEUTRO,
                ore_fa=2,
            )
        ]
    )
    scelte = seleziona(
        [corta, lunga],
        preset,
        ["italia", "economia", "cronaca"],
        max_notizie=1,
    )
    assert len(scelte) == 1
    assert scelte[0].titolo == "La Borsa di Milano chiude in rialzo"


def test_secondaria_con_sommario_corto_scelta_solo_senza_alternative():
    preset = {
        **carica_impostazioni()["preset"]["standard"],
        "copertine": 0,
        "secondarie": 1,
        "max_notizie": 1,
        "buone_notizie": 0,
    }
    corta = crea_cluster(
        [
            crea_articolo(
                "La Borsa di Milano chiude in rialzo",
                categoria="economia",
                sommario="Piazza Affari chiude in rialzo.",
                ore_fa=1,
            )
        ]
    )
    scelte = seleziona(
        [corta], preset, ["economia", "cronaca"], max_notizie=1
    )
    assert len(scelte) == 1
    assert scelte[0].titolo == "La Borsa di Milano chiude in rialzo"


TITOLI_SECONDARIE = [
    "La Borsa di Milano chiude in rialzo",
    "Nuova cura per l'emicrania",
    "Mostra apre a Venezia",
    "Stadio pieno per la finale",
    "Sole e caldo in arrivo",
    "Startup assume cento persone",
    "Treno veloce verso Parigi",
    "Biblioteca apre di sera",
    "Museo gratis la domenica",
    "Corso di cucina online",
    "Sagra del paese rinviata",
    "Ristorante apre in centro",
    "Festa del libro in piazza",
    "Nuovo parco giochi inaugurato",
    "Mercato ortofrutticolo rinnovato",
    "Rinnovato il pronto soccorso",
    "Nuovo ponte ciclabile",
    "Biblioteca digitale ampliata",
    "Raccolta differenziata in crescita",
    "Nuove luci a led in centro",
    "Mense scolastiche biologiche",
    "Tram notturno sperimentale",
]

TITOLI_COPERTINE = [
    "Cop31, nuova bozza sul clima",
    "Governo approva la manovra",
    "Terremoto in Giappone, scossa di magnitudo 7.2",
]

TITOLI_BUONE = [
    "Ragazzi ripuliscono il parco",
    "Volontari salvano una biblioteca",
    "Treno dei bambini parte da Roma",
]


def _scaletta_per_preset(preset):
    categorie = [
        "italia",
        "mondo",
        "economia",
        "cultura",
        "tecnologia",
        "scienza-salute",
        "ambiente",
    ]
    clusters = []
    for indice in range(preset["copertine"]):
        clusters.append(
            multi(
                TITOLI_COPERTINE[indice],
                ["ANSA", "Repubblica"],
                categorie[indice % len(categorie)],
                indice + 1,
            )
        )
    for indice in range(preset["secondarie"]):
        clusters.append(
            crea_cluster(
                [
                    crea_articolo(
                        TITOLI_SECONDARIE[indice],
                        categoria=categorie[indice % len(categorie)],
                        ore_fa=2 + indice * 0.1,
                    )
                ]
            )
        )
    positive = [
        crea_cluster(
            [
                crea_articolo(
                    TITOLI_BUONE[indice],
                    fonte="Buone Notizie",
                    categoria="buone-notizie",
                    ore_fa=4 + indice * 0.1,
                )
            ]
        )
        for indice in range(preset["buone_notizie"])
    ]
    return clusters, positive


@pytest.mark.parametrize(
    ("nome", "minuti"), [("svelto", 5), ("standard", 10), ("completo", 20)]
)
def test_seleziona_usa_secondarie_del_preset_e_rispetta_il_budget(nome, minuti):
    impostazioni = carica_impostazioni()
    preset = impostazioni["preset"][nome]
    assert preset["minuti"] == minuti
    clusters, positive = _scaletta_per_preset(preset)
    attive = [
        "italia",
        "mondo",
        "economia",
        "cultura",
        "tecnologia",
        "scienza-salute",
        "ambiente",
        "cronaca",
        "approfondimento",
        "buone-notizie",
    ]
    scelte = seleziona(clusters, preset, attive, buone_notizie=positive)
    budget = minuti * impostazioni["parole_per_minuto"]
    assert sum(s.parole_target for s in scelte) <= budget
    per_blocco = {"copertina": [], "secondaria": [], "buone-notizie": []}
    for scelta in scelte:
        per_blocco[scelta.blocco].append(scelta)
    assert len(per_blocco["copertina"]) == preset["copertine"]
    assert 0 < len(per_blocco["secondaria"]) <= preset["secondarie"]
    assert len(per_blocco["buone-notizie"]) == preset["buone_notizie"]
    assert all(
        s.parole_target == preset["parole_copertina"]
        for s in per_blocco["copertina"]
    )
    assert all(
        s.parole_target == preset["parole_secondaria"]
        for s in per_blocco["secondaria"]
    )
    assert all(
        s.parole_target == preset["parole_buona_notizia"]
        for s in per_blocco["buone-notizie"]
    )
    assert [s.ordine for s in scelte] == list(range(1, len(scelte) + 1))


