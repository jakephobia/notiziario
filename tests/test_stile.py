from __future__ import annotations

from notiziario.stile import analizza, registra_avvisi, semplifica_slop


def test_testo_pulito_nessun_avviso():
    testo = (
        "Buongiorno. Oggi parliamo di tre notizie. "
        "La prima riguarda il clima. La seconda riguarda il lavoro. "
        "Chiudiamo con una notizia di cultura."
    )
    assert analizza(testo) == []


def test_espressione_vietata():
    avvisi = analizza("In un mondo in cui tutto cambia, la notizia è questa.")
    assert any("in un mondo in cui" in a for a in avvisi)


def test_frase_troppo_lunga():
    frase = "Questa è una frase molto lunga " + " ".join(["parola"] * 40) + "."
    avvisi = analizza(frase)
    assert any("Frase troppo lunga" in a for a in avvisi)


def test_parentesi_markdown_ed_elenchi():
    avvisi = analizza("- **Notizia** (con parentesi)")
    assert any("parentesi" in a for a in avvisi)
    assert any("markdown" in a for a in avvisi)
    assert any("elenco" in a for a in avvisi)


def test_attacco_frase_ripetuto():
    testo = (
        "La notizia è questa. La seconda è questa. La terza è questa. "
        "La quarta è questa. La quinta è questa."
    )
    avvisi = analizza(testo)
    assert any("Ripetizione di attacco frase" in a for a in avvisi)


def test_frase_ripetuta():
    testo = (
        "Il governo approva la manovra. Il governo approva la manovra. "
        "Poi arriva la replica."
    )
    avvisi = analizza(testo)
    assert any("Frase ripetuta" in a for a in avvisi)


def test_semplifica_correlativa_non_solo_ma_anche():
    assert (
        semplifica_slop("Non solo in Italia, ma anche in Europa.")
        == "In Italia e anche in Europa."
    )


def test_semplifica_non_elimina_negazione_isolata():
    testo = "Il governo ha approvato il piano e non solo la scuola."
    assert "non solo" in semplifica_slop(testo).casefold()


def test_ma_anche_isolato_conserva_anche():
    assert semplifica_slop("Ma anche questo è vero.") == "E anche questo è vero."


def test_registra_avvisi_vede_anche_il_testo_grezzo():
    avvisi = registra_avvisi(
        "Testo finale pulito.",
        testo_grezzo="In un mondo in cui tutto cambia, la notizia è questa.",
    )
    assert any("in un mondo in cui" in avviso for avviso in avvisi)
