from __future__ import annotations

import hashlib

import pytest

from notiziario import pubblica


class Risposta:
    def __init__(self, status, *, headers=None, payload=None):
        self.status_code = status
        self.headers = headers or {}
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("risposta senza JSON")
        return self._payload


class SessioneFinta:
    def __init__(self, risposte, assets=None):
        self._risposte = list(risposte)
        self._assets = assets or []
        self.post_chiamate = []
        self.contenuti = []

    def get(self, url, **kwargs):
        return Risposta(200, payload=self._assets)

    def delete(self, url, **kwargs):
        return Risposta(204)

    def post(self, url, **kwargs):
        data = kwargs["data"]
        assert hasattr(data, "read")
        self.contenuti.append(data.read())
        self.post_chiamate.append(kwargs)
        return self._risposte.pop(0)


def _file_mp3(tmp_path):
    percorso = tmp_path / "notiziario.mp3"
    contenuto = b"ID3" + b"x" * 256
    percorso.write_bytes(contenuto)
    return percorso, contenuto


def _release():
    return {
        "assets_url": "https://api.github.com/repos/o/r/releases/1/assets",
        "upload_url": (
            "https://uploads.github.com/repos/o/r/releases/1/assets{?name,label}"
        ),
    }


def test_verifica_asset_200(monkeypatch):
    catturato = {}

    def head(url, **kwargs):
        catturato["url"] = url
        catturato["kwargs"] = kwargs
        return Risposta(200)

    monkeypatch.setattr(pubblica.requests, "head", head)
    assert pubblica.verifica_url_asset("https://github.com/o/r/releases/download/x/a.mp3") == 200
    assert catturato["kwargs"]["allow_redirects"] is True


def test_verifica_asset_non_200(monkeypatch):
    monkeypatch.setattr(pubblica.requests, "head", lambda *a, **k: Risposta(404))
    with pytest.raises(pubblica.PubblicazioneError):
        pubblica.verifica_url_asset("https://github.com/o/r/releases/download/x/a.mp3")


def test_verifica_asset_ripiega_su_get_con_range(monkeypatch):
    chiamate = []

    def head(url, **kwargs):
        chiamate.append(("head", kwargs))
        return Risposta(405)

    def get(url, **kwargs):
        chiamate.append(("get", kwargs))
        return Risposta(206)

    monkeypatch.setattr(pubblica.requests, "head", head)
    monkeypatch.setattr(pubblica.requests, "get", get)

    assert pubblica.verifica_url_asset("https://github.com/o/r/a.mp3") == 206
    assert [nome for nome, _ in chiamate] == ["head", "get"]
    assert chiamate[1][1]["headers"] == {"Range": "bytes=0-0"}
    assert chiamate[1][1]["allow_redirects"] is True


def test_verifica_asset_fallback_rifiuta_errore(monkeypatch):
    monkeypatch.setattr(pubblica.requests, "head", lambda *a, **k: Risposta(403))
    monkeypatch.setattr(pubblica.requests, "get", lambda *a, **k: Risposta(404))
    with pytest.raises(pubblica.PubblicazioneError):
        pubblica.verifica_url_asset("https://github.com/o/r/a.mp3")


def test_carica_allegato_streaming_e_verifica_metadati(tmp_path):
    percorso, contenuto = _file_mp3(tmp_path)
    digest = "sha256:" + hashlib.sha256(contenuto).hexdigest()
    sessione = SessioneFinta(
        [Risposta(201, payload={"size": len(contenuto), "digest": digest})]
    )

    asset = pubblica.carica_allegato(sessione, _release(), percorso, "token")

    assert asset["size"] == len(contenuto)
    assert sessione.contenuti == [contenuto]
    chiamata = sessione.post_chiamate[0]
    assert chiamata["headers"]["Content-Length"] == str(len(contenuto))
    assert chiamata["params"] == {"name": percorso.name}


def test_carica_allegato_ritenta_su_429_e_5xx(tmp_path, monkeypatch):
    percorso, contenuto = _file_mp3(tmp_path)
    attese = []
    monkeypatch.setattr(pubblica.time, "sleep", attese.append)
    sessione = SessioneFinta(
        [
            Risposta(429, headers={"Retry-After": "2"}),
            Risposta(503),
            Risposta(201, payload={"size": len(contenuto)}),
        ]
    )

    asset = pubblica.carica_allegato(sessione, _release(), percorso, "token")

    assert asset["size"] == len(contenuto)
    assert attese == [2.0, 2.0]
    assert len(sessione.post_chiamate) == 3


def test_carica_allegato_esaurisce_i_tentativi(tmp_path, monkeypatch):
    percorso, _ = _file_mp3(tmp_path)
    monkeypatch.setattr(pubblica.time, "sleep", lambda *_: None)
    sessione = SessioneFinta([Risposta(500), Risposta(500), Risposta(500)])

    with pytest.raises(pubblica.PubblicazioneError):
        pubblica.carica_allegato(sessione, _release(), percorso, "token")

    assert len(sessione.post_chiamate) == 3


def test_carica_allegato_segnala_dimensione_divergente(tmp_path):
    percorso, contenuto = _file_mp3(tmp_path)
    sessione = SessioneFinta([Risposta(201, payload={"size": len(contenuto) + 1})])

    with pytest.raises(pubblica.PubblicazioneError, match="Dimensione"):
        pubblica.carica_allegato(sessione, _release(), percorso, "token")


def test_carica_allegato_segnala_hash_divergente(tmp_path):
    percorso, contenuto = _file_mp3(tmp_path)
    sessione = SessioneFinta(
        [
            Risposta(
                201,
                payload={"size": len(contenuto), "digest": "sha256:" + "0" * 64},
            )
        ]
    )

    with pytest.raises(pubblica.PubblicazioneError, match="Hash"):
        pubblica.carica_allegato(sessione, _release(), percorso, "token")


def test_cli_verifica_url(monkeypatch, capsys):
    monkeypatch.setattr(pubblica.requests, "head", lambda *a, **k: Risposta(200))
    assert pubblica.main(["--verifica-url", "https://github.com/o/r/x.mp3"]) == 0
    assert "HTTP 200" in capsys.readouterr().out
