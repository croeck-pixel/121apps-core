"""Selbsttest für den Abruf mit festgehaltener Adresse.

``test_webhook_ziel.py`` prüft, **welche** Adressen zulässig sind. Hier geht es
um das, was danach kommt und nicht jede App für sich richtig machen soll:

* verbunden wird mit der IP, die geprüft wurde — der Name wird kein zweites
  Mal aufgelöst (das Fenster des Rebinding-Angriffs);
* einer Weiterleitung wird nicht gefolgt;
* die Antwort wird nicht unbegrenzt und nicht unbegrenzt lange gelesen;
* TLS prüft das Zertifikat gegen den Namen, obwohl die Verbindung zur IP steht;
* es gibt keinen Schalter, der eine dieser Regeln abstellt.

Die Abrufe laufen gegen einen echten Server auf 127.0.0.1. Weil eine geprüfte
Adresse nie 127.0.0.1 sein kann, biegt der Test die unterste Stufe um
(``_socket_oeffnen``) und merkt sich, **wohin** der Baustein verbinden wollte.
"""

from __future__ import annotations

import http.client
import http.server
import inspect
import json
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packages" / "core-py"))

import webhook_ziel as wz  # noqa: E402

OEFFENTLICH = "93.184.216.34"
ZWEITE = "151.101.65.69"


def aufloeser_fuer(*adressen):
    def _auf(host, port, **kwargs):
        return [(None, None, None, "", (a, 443)) for a in adressen]

    return _auf


# --- der Empfänger ----------------------------------------------------------


class Empfaenger(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    gesehen: list[dict]  # je Serverklasse gesetzt

    def log_message(self, *args):  # still
        pass

    def _merken(self):
        laenge = int(self.headers.get("Content-Length") or 0)
        koerper = self.rfile.read(laenge) if laenge else b""
        self.gesehen.append(
            {
                "methode": self.command,
                "pfad": self.path,
                "kopf": {k.lower(): v for k, v in self.headers.items()},
                "koerper": koerper.decode("utf-8"),
            }
        )
        return self.gesehen[-1]

    def _antwort(self, status, koerper=b"", kopf=None):
        self.send_response(status)
        for name, wert in (kopf or {}).items():
            self.send_header(name, wert)
        self.send_header("Content-Length", str(len(koerper)))
        self.end_headers()
        self.wfile.write(koerper)

    def do_GET(self):
        eintrag = self._merken()
        pfad = self.path.split("?")[0]
        if pfad == "/echo":
            self._antwort(200, json.dumps(eintrag).encode(), {"Content-Type": "application/json", "X-Doppelt": "b"})
        elif pfad == "/weiter":
            self._antwort(302, b"", {"Location": f"http://127.0.0.1:{self.server.server_port}/intern"})
        elif pfad == "/intern":
            self._antwort(200, b"GEHEIM")
        elif pfad.startswith("/bytes/"):
            self._antwort(200, b"x" * int(pfad.rsplit("/", 1)[1]))
        elif pfad == "/endlos":
            # Ohne Content-Length, in Stücken, ohne Ende.
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            try:
                while True:
                    self.wfile.write(b"400\r\n" + b"y" * 1024 + b"\r\n")
            except OSError:
                pass
        elif pfad == "/tropf":
            # Ein Byte alle 50 ms: Jede einzelne Lesefrist wird eingehalten. Nach
            # drei Sekunden ist Schluss, damit ein kaputter Baustein rot wird statt zu hängen.
            self.send_response(200)
            self.send_header("Content-Length", "100000")
            self.end_headers()
            try:
                for _ in range(60):
                    self.wfile.write(b"z")
                    self.wfile.flush()
                    time.sleep(0.05)
            except OSError:
                pass
            self.close_connection = True
        elif pfad == "/abgebrochen":
            # Kündigt 100 Bytes an, liefert 10 und legt auf.
            self.send_response(200)
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b"0123456789")
            self.close_connection = True
        elif pfad == "/kaputt":
            self.wfile.write(b"das ist kein HTTP\r\n\r\n")
        elif pfad.startswith("/rahmung/"):
            self._rahmung(*pfad.split("/")[2:4])
        else:
            self._antwort(404)

    do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_GET

    def _rahmung(self, art, anzahl):
        """Dieselben Bytes, je nachdem wie ein Empfänger das Ende der Antwort anzeigt.

        ``laenge-schluss`` ist der Normalfall im Netz: Der Baustein schickt
        ``Connection: close``, der Empfänger bestätigt es und nennt die Länge.
        """
        koerper = b"x" * int(anzahl)
        if art.startswith("alt"):
            self.protocol_version = "HTTP/1.0"
        self.send_response(200)
        if art in ("laenge-schluss", "alt-laenge", "zu-kurz-schluss"):
            self.send_header("Content-Length", str(len(koerper) + (90 if art == "zu-kurz-schluss" else 0)))
        if art in ("laenge-schluss", "stuecke-schluss", "zu-kurz-schluss"):
            self.send_header("Connection", "close")
        if art == "stuecke-schluss":
            self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        haelfte = len(koerper) // 2
        for stueck in (koerper[:haelfte], koerper[haelfte:]):
            if not stueck:
                continue
            # In zwei Sendungen: Der Baustein liest dann sicher mehr als einmal.
            if art == "stuecke-schluss":
                stueck = f"{len(stueck):x}\r\n".encode() + stueck + b"\r\n"
            self.wfile.write(stueck)
            self.wfile.flush()
            time.sleep(0.02)
        if art == "stuecke-schluss":
            self.wfile.write(b"0\r\n\r\n")
        self.close_connection = True


class _StillerServer(http.server.ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        """Der Baustein legt mitten in der Antwort auf — das ist hier der Zweck, kein Fehler."""


def _server(kontext=None):
    gesehen: list[dict] = []
    klasse = type("E", (Empfaenger,), {"gesehen": gesehen})
    server = _StillerServer(("127.0.0.1", 0), klasse)
    server.daemon_threads = True
    if kontext is not None:
        server.socket = kontext.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, gesehen


@pytest.fixture
def empfaenger():
    server, gesehen = _server()
    yield server, gesehen
    server.shutdown()
    server.server_close()


@pytest.fixture
def umgebogen(monkeypatch):
    """Biegt ``_socket_oeffnen`` auf den lokalen Server um und merkt sich die Ziele.

    Gibt eine Funktion zurück: ``umgebogen(port)`` → Liste der ``(adresse, port)``,
    zu denen der Baustein verbinden wollte.
    """

    def _biegen(lokaler_port, *, tot=()):
        ziele: list[tuple[str, int]] = []

        def _oeffnen(adresse, port, frist_s):
            ziele.append((adresse, port))
            if adresse in tot:
                raise ConnectionRefusedError("tot")
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(frist_s)
            s.connect(("127.0.0.1", lokaler_port))
            return s

        monkeypatch.setattr(wz, "_socket_oeffnen", _oeffnen)
        return ziele

    return _biegen


@pytest.fixture
def kein_zweites_aufloesen(monkeypatch):
    """Jeder Griff zum echten Resolver wird notiert."""
    aufrufe: list[str] = []
    echt = socket.getaddrinfo

    def _notieren(host, *args, **kwargs):
        aufrufe.append(str(host))
        return echt(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", _notieren)
    return aufrufe


HTTP = {"http"}


# --- 1. verbunden wird mit der geprüften Adresse ---------------------------


def test_verbunden_wird_mit_der_geprueften_adresse(empfaenger, umgebogen, kein_zweites_aufloesen):
    server, gesehen = empfaenger
    ziele = umgebogen(server.server_port)
    aufgeloest: list[str] = []

    def aufloeser(host, port, **kwargs):
        aufgeloest.append(host)
        return [(None, None, None, "", (OEFFENTLICH, 0))]

    antwort = wz.abrufen("http://ziel.test:8080/echo?a=1", schemata=HTTP, aufloeser=aufloeser)

    assert antwort.status == 200 and antwort.adresse == OEFFENTLICH
    assert aufgeloest == ["ziel.test"], "genau eine Auflösung"
    assert ziele == [(OEFFENTLICH, 8080)], "verbunden mit der geprüften IP und dem Port der Adresse"
    assert kein_zweites_aufloesen == [], "der Baustein greift nie selbst zum Resolver"
    # Der Name reist als Host mit, nicht die IP — sonst landet die Anfrage beim falschen vhost.
    assert gesehen[0]["kopf"]["host"] == "ziel.test:8080"
    assert gesehen[0]["pfad"] == "/echo?a=1"


def test_gegenprobe_wer_zweimal_aufloest_landet_innen():
    """Die Bauweise ohne festgehaltene Adresse: ``pruefen``, dann ruft ein Client den NAMEN ab.

    Der Eintrag des Angreifers antwortet beim ersten Mal öffentlich, beim
    zweiten Mal intern. Die Prüfung ist zufrieden, verbunden wird nach innen.
    """
    antworten = iter([OEFFENTLICH, "127.0.0.1"])

    def wechselnd(host, port, **kwargs):
        return [(None, None, None, "", (next(antworten), 0))]

    wz.pruefen("https://rebind.example/h", aufloeser=wechselnd)  # besteht
    zweite_aufloesung = wechselnd("rebind.example", 443)[0][4][0]  # was der Client der App bekäme
    assert zweite_aufloesung == "127.0.0.1"

    # Mit dem Baustein gibt es die zweite Auflösung nicht: Was aufloesen zurückgibt, ist alles.
    antworten = iter([OEFFENTLICH, "127.0.0.1"])
    ziel = wz.aufloesen("https://rebind.example/h", aufloeser=wechselnd)
    assert ziel.adressen == (OEFFENTLICH,)


def test_innen_wird_gar_nicht_erst_verbunden(empfaenger, umgebogen):
    server, gesehen = empfaenger
    ziele = umgebogen(server.server_port)
    with pytest.raises(wz.ZielFehler) as fehler:
        wz.abrufen("http://boese.test/echo", schemata=HTTP, aufloeser=aufloeser_fuer(OEFFENTLICH, "10.0.0.5"))
    assert fehler.value.code == "webhook:host_not_public"
    assert ziele == [] and gesehen == []


def test_ein_von_hand_gebautes_ziel_ist_kein_weg_vorbei(empfaenger, umgebogen):
    server, gesehen = empfaenger
    ziele = umgebogen(server.server_port)
    ziel = wz.Ziel(url="http://x/", schema="http", host="x", port=80, pfad="/intern", adressen=("127.0.0.1",))
    with pytest.raises(wz.ZielFehler):
        wz._anfrage(ziel, "GET", {}, None, 5.0, 1000)
    assert ziele == [] and gesehen == []


@pytest.mark.parametrize("name", ["localhost", "ziel.test", "db", ""])
def test_die_unterste_stufe_nimmt_nur_ip_adressen(name):
    """``_socket_oeffnen`` löst nichts auf — ein Name ist ein Fehler, kein Nachschlagen."""
    with pytest.raises(ValueError):
        wz._socket_oeffnen(name, 80, 1.0)


def test_zweite_adresse_wenn_die_erste_nicht_antwortet(empfaenger, umgebogen):
    server, _ = empfaenger
    ziele = umgebogen(server.server_port, tot={OEFFENTLICH})
    antwort = wz.abrufen("http://ziel.test/echo", schemata=HTTP, aufloeser=aufloeser_fuer(OEFFENTLICH, ZWEITE))
    assert antwort.status == 200 and antwort.adresse == ZWEITE
    assert [a for a, _ in ziele] == [OEFFENTLICH, ZWEITE]


def test_keine_adresse_antwortet(empfaenger, umgebogen):
    server, _ = empfaenger
    umgebogen(server.server_port, tot={OEFFENTLICH, ZWEITE})
    with pytest.raises(wz.AbrufFehler) as fehler:
        wz.abrufen("http://ziel.test/echo", schemata=HTTP, aufloeser=aufloeser_fuer(OEFFENTLICH, ZWEITE))
    assert fehler.value.code == "webhook:connect_failed"
    assert not isinstance(fehler.value, wz.ZielFehler), "ein gescheiterter Abruf ist kein unzulässiges Ziel"


# --- 2. keine Weiterleitungen ----------------------------------------------


def test_einer_weiterleitung_wird_nicht_gefolgt(empfaenger, umgebogen):
    server, gesehen = empfaenger
    umgebogen(server.server_port)
    antwort = wz.abrufen("http://ziel.test/weiter", schemata=HTTP, aufloeser=aufloeser_fuer(OEFFENTLICH))
    assert antwort.status == 302
    assert antwort.weiterleitung == f"http://127.0.0.1:{server.server_port}/intern"
    assert antwort.koerper == b""
    assert [g["pfad"] for g in gesehen] == ["/weiter"], "/intern wurde nie abgerufen"


def test_gegenprobe_ein_gewoehnlicher_client_folgt(empfaenger):
    """Ohne den Baustein: Die erste Adresse ist geprüft, die Antwort kommt von der zweiten."""
    server, gesehen = empfaenger
    with urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}/weiter", timeout=5) as r:  # noqa: S310
        assert r.read() == b"GEHEIM"
    assert [g["pfad"] for g in gesehen] == ["/weiter", "/intern"]


def test_weiterleitung_nur_bei_3xx():
    ok = wz.Antwort(status=200, kopfzeilen={"location": "https://anders.example/"}, koerper=b"", adresse=OEFFENTLICH)
    assert ok.weiterleitung is None


# --- 3. Größe und Frist ----------------------------------------------------


def test_genau_die_grenze_geht_durch(empfaenger, umgebogen):
    server, _ = empfaenger
    umgebogen(server.server_port)
    antwort = wz.abrufen(
        "http://ziel.test/bytes/5000", schemata=HTTP, hoechstgroesse=5000, aufloeser=aufloeser_fuer(OEFFENTLICH)
    )
    assert len(antwort.koerper) == 5000


@pytest.mark.parametrize("pfad", ["/bytes/5001", "/bytes/900000", "/endlos"])
def test_zu_grosse_antwort_bricht_ab(empfaenger, umgebogen, pfad):
    server, _ = empfaenger
    umgebogen(server.server_port)
    with pytest.raises(wz.AbrufFehler) as fehler:
        wz.abrufen(f"http://ziel.test{pfad}", schemata=HTTP, hoechstgroesse=5000, aufloeser=aufloeser_fuer(OEFFENTLICH))
    assert fehler.value.code == "webhook:response_too_large"


def test_vorgabe_der_groessengrenze(empfaenger, umgebogen):
    server, _ = empfaenger
    umgebogen(server.server_port)
    with pytest.raises(wz.AbrufFehler):
        wz.abrufen(
            f"http://ziel.test/bytes/{wz.ANTWORT_HOECHSTGROESSE + 1}",
            schemata=HTTP,
            aufloeser=aufloeser_fuer(OEFFENTLICH),
        )


def test_die_frist_gilt_fuer_den_ganzen_abruf(empfaenger, umgebogen):
    """Der Empfänger hält jede einzelne Lesefrist ein und liefert trotzdem nie zu Ende."""
    server, _ = empfaenger
    umgebogen(server.server_port)
    anfang = time.monotonic()
    with pytest.raises(wz.AbrufFehler) as fehler:
        wz.abrufen("http://ziel.test/tropf", schemata=HTTP, frist_s=0.4, aufloeser=aufloeser_fuer(OEFFENTLICH))
    assert fehler.value.code == "webhook:timeout"
    assert time.monotonic() - anfang < 2.0


RAHMUNGEN = ["laenge-schluss", "alt-laenge", "alt-offen", "stuecke-schluss"]


@pytest.mark.parametrize("art", RAHMUNGEN)
@pytest.mark.parametrize("anzahl", [1, 5000, 200_000])
def test_jede_rahmung_der_antwort_kommt_ganz_an(empfaenger, umgebogen, art, anzahl):
    """Wie der Empfänger das Ende anzeigt, ist seine Sache — die Antwort kommt an.

    ``Content-Length`` zusammen mit ``Connection: close`` ist die Antwort fast
    jedes Servers auf eine Anfrage mit ``Connection: close``; HTTP/1.0 verhält
    sich genauso.
    """
    server, _ = empfaenger
    umgebogen(server.server_port)
    antwort = wz.abrufen(f"http://ziel.test/rahmung/{art}/{anzahl}", schemata=HTTP, aufloeser=aufloeser_fuer(OEFFENTLICH))
    assert antwort.status == 200
    assert antwort.koerper == b"x" * anzahl


@pytest.mark.parametrize("art", RAHMUNGEN)
def test_leere_antwort_in_jeder_rahmung(empfaenger, umgebogen, art):
    server, _ = empfaenger
    umgebogen(server.server_port)
    antwort = wz.abrufen(f"http://ziel.test/rahmung/{art}/0", schemata=HTTP, aufloeser=aufloeser_fuer(OEFFENTLICH))
    assert (antwort.status, antwort.koerper) == (200, b"")


@pytest.mark.parametrize("art", RAHMUNGEN)
def test_die_groessengrenze_gilt_in_jeder_rahmung(empfaenger, umgebogen, art):
    server, _ = empfaenger
    umgebogen(server.server_port)
    genau = wz.abrufen(
        f"http://ziel.test/rahmung/{art}/5000", schemata=HTTP, hoechstgroesse=5000, aufloeser=aufloeser_fuer(OEFFENTLICH)
    )
    assert len(genau.koerper) == 5000
    with pytest.raises(wz.AbrufFehler) as fehler:
        wz.abrufen(
            f"http://ziel.test/rahmung/{art}/5001", schemata=HTTP, hoechstgroesse=5000, aufloeser=aufloeser_fuer(OEFFENTLICH)
        )
    assert fehler.value.code == "webhook:response_too_large"


def test_zu_kurze_antwort_mit_angekuendigtem_schluss(empfaenger, umgebogen):
    """Länge angekündigt, Schluss angekündigt, vorher aufgelegt: keine halbe Antwort."""
    server, _ = empfaenger
    umgebogen(server.server_port)
    with pytest.raises(wz.AbrufFehler) as fehler:
        wz.abrufen("http://ziel.test/rahmung/zu-kurz-schluss/10", schemata=HTTP, aufloeser=aufloeser_fuer(OEFFENTLICH))
    assert fehler.value.code == "webhook:protocol_error"


def test_abgebrochene_antwort_gilt_nicht_als_ganze(empfaenger, umgebogen):
    server, _ = empfaenger
    umgebogen(server.server_port)
    with pytest.raises(wz.AbrufFehler) as fehler:
        wz.abrufen("http://ziel.test/abgebrochen", schemata=HTTP, aufloeser=aufloeser_fuer(OEFFENTLICH))
    assert fehler.value.code == "webhook:protocol_error"


def test_keine_http_antwort(empfaenger, umgebogen):
    server, _ = empfaenger
    umgebogen(server.server_port)
    with pytest.raises(wz.AbrufFehler) as fehler:
        wz.abrufen("http://ziel.test/kaputt", schemata=HTTP, aufloeser=aufloeser_fuer(OEFFENTLICH))
    assert fehler.value.code == "webhook:protocol_error"


# --- 4. was hinausgeht -----------------------------------------------------


def test_post_mit_koerper_und_eigenen_kopfzeilen(empfaenger, umgebogen):
    server, gesehen = empfaenger
    umgebogen(server.server_port)
    antwort = wz.abrufen(
        "http://ziel.test/echo",
        methode="POST",
        koerper=b'{"event":"x"}',
        kopfzeilen={
            "Content-Type": "application/json",
            "X-App-Signature": "sha256=abc",
            "Host": "intern.test",  # der Aufrufer bestimmt den Host nicht
            "connection": "keep-alive",
        },
        schemata=HTTP,
        aufloeser=aufloeser_fuer(OEFFENTLICH),
    )
    assert antwort.status == 200
    g = gesehen[0]
    assert g["methode"] == "POST" and g["koerper"] == '{"event":"x"}'
    assert g["kopf"]["x-app-signature"] == "sha256=abc"
    assert g["kopf"]["host"] == "ziel.test"
    assert g["kopf"]["connection"] == "close"
    assert g["kopf"]["accept-encoding"] == "identity"
    assert antwort.kopfzeilen["content-type"] == "application/json"


@pytest.mark.parametrize("methode", ["get", "TRACE", "CONNECT", "GET /intern HTTP/1.1\r\nX: y"])
def test_unbekannte_methode(methode):
    with pytest.raises(ValueError):
        wz.abrufen("https://ziel.test/", methode=methode, aufloeser=aufloeser_fuer(OEFFENTLICH))


def test_zeilenumbruch_in_einer_kopfzeile_geht_nicht_hinaus(empfaenger, umgebogen):
    server, gesehen = empfaenger
    umgebogen(server.server_port)
    with pytest.raises((ValueError, wz.AbrufFehler)):
        wz.abrufen(
            "http://ziel.test/echo",
            kopfzeilen={"X-Notiz": "a\r\nX-Eingeschleust: 1"},
            schemata=HTTP,
            aufloeser=aufloeser_fuer(OEFFENTLICH),
        )
    assert gesehen == []


async def test_abrufen_async(empfaenger, umgebogen):
    server, _ = empfaenger
    umgebogen(server.server_port)
    antwort = await wz.abrufen_async("http://ziel.test/echo", schemata=HTTP, aufloeser=aufloeser_fuer(OEFFENTLICH))
    assert antwort.status == 200
    ziel = await wz.aufloesen_async("https://ziel.test/x", aufloeser=aufloeser_fuer(OEFFENTLICH))
    assert ziel.adressen == (OEFFENTLICH,)


# --- 5. die Adresse --------------------------------------------------------


def test_ziel_traegt_alles_fuer_die_verbindung():
    ziel = wz.aufloesen(
        "  https://Ziel.Test/hook?x=1  ", aufloeser=aufloeser_fuer(OEFFENTLICH, ZWEITE, OEFFENTLICH)
    )
    assert ziel == wz.Ziel(
        url="https://Ziel.Test/hook?x=1",
        schema="https",
        host="ziel.test",
        port=443,
        pfad="/hook?x=1",
        adressen=(OEFFENTLICH, ZWEITE),
    )
    assert ziel.host_kopfzeile == "ziel.test"
    assert wz.aufloesen("https://ziel.test", aufloeser=aufloeser_fuer(OEFFENTLICH)).pfad == "/"
    assert wz.aufloesen("https://ziel.test:8443/", aufloeser=aufloeser_fuer(OEFFENTLICH)).host_kopfzeile == "ziel.test:8443"


def test_schema_nur_wenn_der_code_es_zulaesst():
    with pytest.raises(wz.ZielFehler) as fehler:
        wz.aufloesen("http://ziel.test/", aufloeser=aufloeser_fuer(OEFFENTLICH))
    assert fehler.value.code == "webhook:scheme_not_allowed"
    assert wz.aufloesen("http://ziel.test/", schemata=HTTP | {"https"}, aufloeser=aufloeser_fuer(OEFFENTLICH)).port == 80
    # Und was kein HTTP ist, geht auch dann nicht, wenn es jemand in die Menge schreibt.
    for schema in ("ftp", "file", "gopher"):
        with pytest.raises(wz.ZielFehler):
            wz.aufloesen(f"{schema}://ziel.test/", schemata={schema, "https"}, aufloeser=aufloeser_fuer(OEFFENTLICH))


@pytest.mark.parametrize("url", ["https://ziel.test:99999/", "https://ziel.test:abc/", "https://ziel.test:-1/"])
def test_port_ungueltig(url):
    with pytest.raises(wz.ZielFehler) as fehler:
        wz.aufloesen(url, aufloeser=aufloeser_fuer(OEFFENTLICH))
    assert fehler.value.code == "webhook:port_invalid"


def test_port_liste():
    erlaubt = {443, 8443}
    assert wz.aufloesen("https://ziel.test:8443/", ports=erlaubt, aufloeser=aufloeser_fuer(OEFFENTLICH)).port == 8443
    with pytest.raises(wz.ZielFehler) as fehler:
        wz.aufloesen("https://ziel.test:6379/", ports=erlaubt, aufloeser=aufloeser_fuer(OEFFENTLICH))
    assert fehler.value.code == "webhook:port_not_allowed"


def test_host_aufloesen_fuer_alles_ohne_http():
    assert wz.host_aufloesen("smtp.kunde.test", aufloeser=aufloeser_fuer(OEFFENTLICH, OEFFENTLICH)) == (OEFFENTLICH,)
    with pytest.raises(wz.ZielFehler):
        wz.host_aufloesen("smtp.kunde.test", aufloeser=aufloeser_fuer("172.19.0.2"))


# --- 6. kein Schalter ------------------------------------------------------


def test_es_gibt_keinen_schalter():
    """Wer hier einen Parameter ergänzt, liest vorher den Modulkopf, Punkt 3."""
    assert list(inspect.signature(wz.abrufen).parameters) == [
        "url",
        "methode",
        "kopfzeilen",
        "koerper",
        "frist_s",
        "hoechstgroesse",
        "schemata",
        "ports",
        "aufloeser",
    ]
    assert list(inspect.signature(wz.aufloesen).parameters) == ["url", "schemata", "ports", "aufloeser"]
    assert list(inspect.signature(wz.httpx_anfrage).parameters) == ["ziel", "kopfzeilen", "adresse"]
    quelle = Path(wz.__file__).read_text(encoding="utf-8")
    # ``create_connection(`` mit Klammer: Der Modulkopf nennt den Namen, um zu sagen, warum er fehlt.
    for verboten in ("CERT_NONE", "check_hostname = False", "_create_unverified_context", "create_connection("):
        assert verboten not in quelle, verboten


@pytest.mark.parametrize(("frist", "groesse"), [(0, 10), (-1, 10), (5, -1)])
def test_unsinnige_grenzen(frist, groesse):
    with pytest.raises(ValueError):
        wz.abrufen("https://ziel.test/", frist_s=frist, hoechstgroesse=groesse, aufloeser=aufloeser_fuer(OEFFENTLICH))


# --- 7. TLS: Zertifikat gegen den Namen, Verbindung zur IP -----------------


@pytest.fixture(scope="module")
def zertifikat(tmp_path_factory):
    """Ein selbst unterschriebenes Zertifikat für ``ziel.test``.

    Fehlt ``openssl``, scheitert der Test — er wird nicht übersprungen: Ein
    Wächter, der nicht läuft, ist keiner.
    """
    ordner = tmp_path_factory.mktemp("tls")
    schluessel, zert = ordner / "k.pem", ordner / "c.pem"
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(schluessel), "-out", str(zert), "-days", "2",
            "-subj", "/CN=ziel.test", "-addext", "subjectAltName=DNS:ziel.test",
        ],
        check=True,
        capture_output=True,
    )
    return schluessel, zert


@pytest.fixture
def tls_empfaenger(zertifikat):
    schluessel, zert = zertifikat
    kontext = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    kontext.load_cert_chain(str(zert), str(schluessel))
    server, gesehen = _server(kontext)
    yield server, gesehen
    server.shutdown()
    server.server_close()


@pytest.fixture
def vertraut(monkeypatch, zertifikat):
    """Der Vorgabe-Kontext, dem zusätzlich das Testzertifikat als Wurzel gilt."""
    _, zert = zertifikat

    def _kontext():
        k = ssl.create_default_context()
        k.load_verify_locations(str(zert))
        return k

    monkeypatch.setattr(wz, "_tls_kontext", _kontext)
    return _kontext


def test_tls_prueft_den_namen_obwohl_die_verbindung_zur_ip_steht(tls_empfaenger, umgebogen, vertraut):
    server, gesehen = tls_empfaenger
    ziele = umgebogen(server.server_port)
    antwort = wz.abrufen("https://ziel.test/echo", aufloeser=aufloeser_fuer(OEFFENTLICH))
    assert antwort.status == 200
    assert ziele == [(OEFFENTLICH, 443)]
    assert gesehen[0]["kopf"]["host"] == "ziel.test"


@pytest.mark.parametrize("art", RAHMUNGEN)
def test_tls_jede_rahmung_der_antwort_kommt_ganz_an(tls_empfaenger, umgebogen, vertraut, art):
    server, _ = tls_empfaenger
    umgebogen(server.server_port)
    antwort = wz.abrufen(f"https://ziel.test/rahmung/{art}/70000", aufloeser=aufloeser_fuer(OEFFENTLICH))
    assert (antwort.status, antwort.koerper) == (200, b"x" * 70000)


def test_tls_falscher_name(tls_empfaenger, umgebogen, vertraut):
    """Dasselbe Zertifikat, anderer Name in der Adresse: abgelehnt."""
    server, gesehen = tls_empfaenger
    umgebogen(server.server_port)
    with pytest.raises(wz.AbrufFehler) as fehler:
        wz.abrufen("https://anderer.test/echo", aufloeser=aufloeser_fuer(OEFFENTLICH))
    assert fehler.value.code == "webhook:tls_failed"
    assert gesehen == []


def test_tls_unbekannter_aussteller(tls_empfaenger, umgebogen):
    """Ohne ``vertraut``: Der Vorgabe-Kontext kennt das Testzertifikat nicht — und prüft wirklich."""
    server, gesehen = tls_empfaenger
    umgebogen(server.server_port)
    with pytest.raises(wz.AbrufFehler) as fehler:
        wz.abrufen("https://ziel.test/echo", aufloeser=aufloeser_fuer(OEFFENTLICH))
    assert fehler.value.code == "webhook:tls_failed"
    assert gesehen == []


def test_der_vorgabe_kontext_prueft():
    kontext = wz._tls_kontext()
    assert kontext.verify_mode == ssl.CERT_REQUIRED and kontext.check_hostname is True


# --- 8. httpx: dieselbe Regel mit dem Client der App -----------------------


def test_httpx_anfrage_form():
    ziel = wz.aufloesen("https://ziel.test:8443/hook?x=1", aufloeser=aufloeser_fuer(OEFFENTLICH, "2606:2800:220::1"))
    angaben = wz.httpx_anfrage(ziel, kopfzeilen={"X-Sig": "1", "host": "intern.test"})
    assert angaben == {
        "url": f"https://{OEFFENTLICH}:8443/hook?x=1",
        "headers": {"X-Sig": "1", "Host": "ziel.test:8443"},
        "extensions": {"sni_hostname": "ziel.test"},
        "follow_redirects": False,
    }
    v6 = wz.httpx_anfrage(ziel, adresse="2606:2800:220::1")
    assert v6["url"] == "https://[2606:2800:220::1]:8443/hook?x=1"
    with pytest.raises(ValueError):
        wz.httpx_anfrage(ziel, adresse="127.0.0.1")


def test_httpx_verbindet_mit_der_ip_und_prueft_den_namen(tls_empfaenger, vertraut, kein_zweites_aufloesen):
    """Mit echtem httpx gegen den TLS-Empfänger.

    Das ``Ziel`` ist hier von Hand gebaut, weil eine geprüfte Adresse nie
    127.0.0.1 wäre — geprüft wird, was httpx aus den Angaben macht.
    """
    httpx = pytest.importorskip("httpx")
    server, gesehen = tls_empfaenger
    ziel = wz.Ziel(
        url="https://ziel.test/weiter", schema="https", host="ziel.test",
        port=server.server_port, pfad="/weiter", adressen=("127.0.0.1",),
    )
    deckel = wz.Deckel()
    with httpx.Client(verify=vertraut(), trust_env=False, timeout=5) as client:
        with client.stream("GET", **wz.httpx_anfrage(ziel)) as antwort:
            for stueck in antwort.iter_raw():
                deckel.nimm(stueck)
            assert antwort.status_code == 302
    assert [g["pfad"] for g in gesehen] == ["/weiter"], "httpx ist der Weiterleitung nicht gefolgt"
    assert gesehen[0]["kopf"]["host"] == f"ziel.test:{server.server_port}"
    assert "ziel.test" not in kein_zweites_aufloesen, "der Name wurde nicht aufgelöst"

    falsch = wz.Ziel(
        url="https://anderer.test/echo", schema="https", host="anderer.test",
        port=server.server_port, pfad="/echo", adressen=("127.0.0.1",),
    )
    with httpx.Client(verify=vertraut(), trust_env=False, timeout=5) as client:
        with pytest.raises(httpx.ConnectError):
            client.get(**wz.httpx_anfrage(falsch))


def test_deckel():
    deckel = wz.Deckel(10)
    deckel.nimm(b"12345")
    deckel.nimm(b"67890")
    assert deckel.inhalt() == b"1234567890"
    with pytest.raises(wz.AbrufFehler) as fehler:
        deckel.nimm(b"!")
    assert fehler.value.code == "webhook:response_too_large"
    assert deckel.inhalt() == b"", "nach dem Abbruch bleibt nichts Halbes liegen"
    with pytest.raises(ValueError):
        wz.Deckel(-1)


def test_http_client_ist_die_einzige_abhaengigkeit_des_abrufs():
    """Der Baustein bleibt Standardbibliothek — httpx ist Sache der App."""
    quelle = Path(wz.__file__).read_text(encoding="utf-8")
    assert "import httpx" not in quelle and "import requests" not in quelle
    assert http.client.HTTPConnection  # der Import oben ist benutzt


# --- 9. Verbindung für alles, was kein HTTP ist ----------------------------


def test_verbindung_oeffnen_nimmt_die_gepruefte_adresse(empfaenger, umgebogen, kein_zweites_aufloesen):
    server, _ = empfaenger
    ziele = umgebogen(server.server_port)
    verbindung = wz.verbindung_oeffnen("smtp.kunde.test", 587, aufloeser=aufloeser_fuer(OEFFENTLICH, ZWEITE))
    verbindung.close()
    assert ziele == [(OEFFENTLICH, 587)]
    assert kein_zweites_aufloesen == []


def test_verbindung_oeffnen_innen(umgebogen):
    ziele = umgebogen(1)
    with pytest.raises(wz.ZielFehler) as fehler:
        wz.verbindung_oeffnen("smtp.kunde.test", 25, aufloeser=aufloeser_fuer("10.0.0.5"))
    assert fehler.value.code == "webhook:host_not_public"
    assert ziele == []


def test_verbindung_oeffnen_zweite_adresse_und_keine(empfaenger, umgebogen):
    server, _ = empfaenger
    umgebogen(server.server_port, tot={OEFFENTLICH})
    wz.verbindung_oeffnen("smtp.kunde.test", 25, aufloeser=aufloeser_fuer(OEFFENTLICH, ZWEITE)).close()
    umgebogen(server.server_port, tot={OEFFENTLICH, ZWEITE})
    with pytest.raises(wz.AbrufFehler) as fehler:
        wz.verbindung_oeffnen("smtp.kunde.test", 25, aufloeser=aufloeser_fuer(OEFFENTLICH, ZWEITE))
    assert fehler.value.code == "webhook:connect_failed"


@pytest.mark.parametrize("port", [0, 65536, -1, "25", True, 2.5])
def test_verbindung_oeffnen_port(port):
    with pytest.raises(wz.ZielFehler) as fehler:
        wz.verbindung_oeffnen("smtp.kunde.test", port, aufloeser=aufloeser_fuer(OEFFENTLICH))
    assert fehler.value.code == "webhook:port_invalid"


def _postfach(kontext=None):
    """Ein Postfach, das gerade genug SMTP spricht: Begrüßung, 250 auf alles, 221 auf QUIT."""
    import socketserver

    class Postfach(socketserver.StreamRequestHandler):
        def handle(self):
            self.wfile.write(b"220 smtp.kunde.test bereit\r\n")
            for zeile in self.rfile:
                wort = zeile.split()[0].upper() if zeile.split() else b""
                self.wfile.write(b"221 bis dann\r\n" if wort == b"QUIT" else b"250 ok\r\n")
                if wort == b"QUIT":
                    return

    class Server(socketserver.ThreadingTCPServer):
        daemon_threads = True

        def handle_error(self, request, client_address):
            """Eine abgelehnte TLS-Verbindung ist hier erwartet."""

        def get_request(self):
            verbindung, adresse = super().get_request()
            return (kontext.wrap_socket(verbindung, server_side=True) if kontext else verbindung), adresse

    server = Server(("127.0.0.1", 0), Postfach)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_smtplib_ueber_die_gepruefte_verbindung(umgebogen, kein_zweites_aufloesen):
    """Das Rezept aus dem README: ``smtplib`` bekommt die Verbindung, löst nicht selbst auf."""
    import smtplib

    server = _postfach()
    ziele = umgebogen(server.server_address[1])

    class GepruefterSMTP(smtplib.SMTP):
        def _get_socket(self, host, port, timeout):
            return wz.verbindung_oeffnen(host, port, frist_s=timeout, aufloeser=aufloeser_fuer(OEFFENTLICH))

    try:
        with GepruefterSMTP("smtp.kunde.test", 587, timeout=5) as smtp:
            assert smtp.noop()[0] == 250
            # Gegen diesen Namen prüft ``starttls`` das Zertifikat — nicht gegen die IP.
            assert smtp._host == "smtp.kunde.test"
    finally:
        server.shutdown()
        server.server_close()
    assert ziele == [(OEFFENTLICH, 587)]
    assert kein_zweites_aufloesen == []


def test_smtplib_ssl_prueft_den_namen(zertifikat, umgebogen, vertraut, kein_zweites_aufloesen):
    """Die zweite Hälfte des Rezepts: ``SMTP_SSL`` über die geprüfte Verbindung, Zertifikat gegen den Namen."""
    import smtplib

    schluessel, zert = zertifikat
    kontext = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    kontext.load_cert_chain(str(zert), str(schluessel))
    server = _postfach(kontext)
    ziele = umgebogen(server.server_address[1])

    class GepruefterSMTPSSL(smtplib.SMTP_SSL):
        def _get_socket(self, host, port, timeout):
            roh = wz.verbindung_oeffnen(host, port, frist_s=timeout, aufloeser=aufloeser_fuer(OEFFENTLICH))
            return self.context.wrap_socket(roh, server_hostname=self._host)

    try:
        # Das Zertifikat lautet auf ziel.test — der Name aus der Einstellung des Kunden.
        with GepruefterSMTPSSL("ziel.test", 465, timeout=5, context=vertraut()) as smtp:
            assert smtp.noop()[0] == 250
        with pytest.raises(ssl.SSLCertVerificationError):
            GepruefterSMTPSSL("anderer.test", 465, timeout=5, context=vertraut())
    finally:
        server.shutdown()
        server.server_close()
    assert ziele == [(OEFFENTLICH, 465), (OEFFENTLICH, 465)]
    assert kein_zweites_aufloesen == []


def test_smtplib_vorgabe_prueft_das_zertifikat_nicht():
    """Warum das Rezept ``context=ssl.create_default_context()`` verlangt.

    Hält fest, was die Standardbibliothek tut. Ändert Python das, wird dieser
    Test rot — dann kann der Satz im README weg.
    """
    import smtplib

    vorgabe = smtplib.SMTP_SSL(timeout=1).context
    assert vorgabe.verify_mode == ssl.CERT_NONE and vorgabe.check_hostname is False


# --- 10. der Wächter: Abrufe, die am Baustein vorbeigehen -------------------


def funde(quelle: str) -> list[tuple[str, str]]:
    return [(f.code, f.funktion) for f in wz.quelltext_funde(quelle)]


NICHT_FEST = "abruf:adresse_nicht_fest"

FEST = {
    "Text im Code": 'import httpx\nhttpx.get("https://api.brevo.com/v3/account")',
    "f-Text, Name abgeschlossen": 'import httpx\ndef f(i):\n    httpx.post(f"https://api.brevo.com/v3/contacts/{i}")',
    "Konstante": 'import requests\nAPI_URL = "https://x.test/"\nrequests.get(API_URL)',
    "settings": "import requests\nfrom app.config import settings\nrequests.get(settings.brevo_url)",
    "settings in der Kette": "import requests\nclass K:\n    def m(self):\n        requests.get(self.settings.api_url)",
    "get_settings()": "import requests\ndef f():\n    requests.get(get_settings().api_url)",
    "settings, dann Pfad": 'import requests\ndef f(i):\n    requests.get(f"{settings.BREVO_URL}/v3/{i}")',
    "settings, dann Abfrage": 'import requests\ndef f(q):\n    requests.get(f"{settings.SUCHE}?q={q}")',
    "Konstante plus Pfad": 'import requests\ndef f(i):\n    requests.get(BASIS + "/v3/" + i)',
    "Text plus Text plus x": 'import requests\ndef f(i):\n    requests.get("https://api.x.test" + "/v3/" + i)',
    "format": 'import requests\ndef f(i):\n    requests.get("https://api.x.test/v3/{}".format(i))',
    "Prozent": 'import requests\ndef f(i):\n    requests.get("https://api.x.test/v3/%s" % i)',
    "Umgebung": 'import os, httpx\nhttpx.get(os.environ["HOOK"])\nhttpx.get(os.getenv("HOOK"))',
    "lokale Variable aus Festem": (
        'import httpx\ndef f(i):\n    url = f"{settings.API}/v3/{i}"\n    return httpx.post(url, json={})'
    ),
    "lokale Basis": 'import httpx\ndef f(i):\n    basis = settings.API\n    return httpx.get(f"{basis}/v3/{i}")',
    "beide Zweige fest": 'import httpx\ndef f(a):\n    httpx.get(A_URL if a else B_URL)',
    "Client mit fester base_url und Pfad": (
        "import httpx\nasync def f(i):\n"
        "    async with httpx.AsyncClient(base_url=settings.API) as client:\n"
        '        await client.get(f"/v3/{i}")'
    ),
    "über den Baustein": (
        "import httpx\nfrom app.utils.fleet import webhook_ziel\nasync def f(client: httpx.AsyncClient, ziel):\n"
        '    async with client.stream("POST", **webhook_ziel.httpx_anfrage(ziel), content=b"") as a:\n        pass'
    ),
    "kein HTTP-Client: dict": "def f(d, k):\n    return d.get(k)",
    "kein HTTP-Client: Redis und DB": (
        "async def f(redis_client, session, key):\n    await redis_client.get(key)\n    return await session.get(Modell, key)"
    ),
    "SMTP mit festem Server": "import smtplib\nsmtplib.SMTP(settings.SMTP_HOST, 587)\nsmtplib.SMTP_SSL(SMTP_HOST)",
    "Verbindung über den Baustein": "def f(host):\n    return webhook_ziel.verbindung_oeffnen(host, 587)",
}


@pytest.mark.parametrize("name", sorted(FEST))
def test_waechter_feste_adresse(name):
    assert funde(FEST[name]) == [], name


OFFEN = {
    "Argument": ("import httpx\ndef f(url):\n    httpx.get(url)", [(NICHT_FEST, "f")]),
    "Feld eines Objekts": ("import requests\ndef f(hook):\n    requests.post(hook.url, json={})", [(NICHT_FEST, "f")]),
    "Name veränderlich": ('import httpx\ndef f(h):\n    httpx.get(f"https://{h}/x")', [(NICHT_FEST, "f")]),
    "Basis ohne Abschluss": ('import httpx\ndef f(p):\n    httpx.get(f"{BASIS}{p}")', [(NICHT_FEST, "f")]),
    "Text ohne Schrägstrich": ('import httpx\ndef f(p):\n    httpx.get("https://api.x.test" + p)', [(NICHT_FEST, "f")]),
    "urljoin": ("import httpx\ndef f(p):\n    httpx.get(urljoin(BASIS, p))", [(NICHT_FEST, "f")]),
    "Client im with": (
        "import httpx\nasync def f(hook):\n    async with httpx.AsyncClient() as client:\n        await client.post(hook.url)",
        [(NICHT_FEST, "f")],
    ),
    "Client direkt": ("import httpx\ndef f(u):\n    httpx.Client().get(u)", [(NICHT_FEST, "f")]),
    "Client als Attribut": (
        "import httpx\nclass K:\n    def __init__(self):\n        self.client = httpx.AsyncClient()\n"
        "    async def hole(self, u):\n        return await self.client.get(u)",
        [(NICHT_FEST, "K.hole")],
    ),
    "Client als Argument mit Typ": (
        "import httpx\nasync def f(client: httpx.AsyncClient | None, u):\n    await client.get(u)",
        [(NICHT_FEST, "f")],
    ),
    "from-Import": ("from httpx import AsyncClient\nasync def f(u):\n    c = AsyncClient()\n    await c.get(u)", [(NICHT_FEST, "f")]),
    "Alias": ("import httpx as hx\ndef f(u):\n    hx.get(u)", [(NICHT_FEST, "f")]),
    "request und stream": (
        'import httpx\ndef f(c: httpx.Client, u):\n    c.request("GET", u)\n    c.stream("GET", url=u)',
        [(NICHT_FEST, "f"), (NICHT_FEST, "f")],
    ),
    "Session": ("import requests\ndef f(u):\n    s = requests.Session()\n    s.get(u)", [(NICHT_FEST, "f")]),
    "urlopen": ("from urllib.request import urlopen\ndef f(u):\n    urlopen(u)", [(NICHT_FEST, "f")]),
    "feedparser": ("import feedparser\ndef f(feed):\n    feedparser.parse(feed.url)", [(NICHT_FEST, "f")]),
    "aus **": ("import httpx\ndef f(c: httpx.Client, kw):\n    c.get(**kw)", [(NICHT_FEST, "f")]),
    "aus *": ("import httpx\ndef f(a):\n    httpx.get(*a)", [(NICHT_FEST, "f")]),
    "base_url vom Mandanten": ("import httpx\ndef f(m):\n    httpx.AsyncClient(base_url=m.url)", [(NICHT_FEST, "f")]),
    "Pfad nur Schrägstrich": (
        'import httpx\ndef f(c: httpx.Client, p):\n    c.get(f"/{p}")',
        [(NICHT_FEST, "f")],
    ),
    "Pfad genügt nicht ohne Client": ('import httpx\ndef f(p):\n    httpx.get(f"/v3/{p}")', [(NICHT_FEST, "f")]),
    "einmal fest, einmal nicht": (
        "import httpx\ndef f(u, a):\n    url = API_URL\n    if a:\n        url = u\n    httpx.get(url)",
        [(NICHT_FEST, "f")],
    ),
    "angehängt": ('import httpx\ndef f(u):\n    url = "https://x.test"\n    url += u\n    httpx.get(url)', [(NICHT_FEST, "f")]),
    "Schleife": ("import httpx\ndef f(urls):\n    for u in urls:\n        httpx.get(u)", [(NICHT_FEST, "f")]),
    "oberste Ebene": ("import httpx, sys\nhttpx.get(sys.argv[1])", [(NICHT_FEST, "<modul>")]),
    "innere Funktion": (
        "import httpx\ndef aussen():\n    def innen(u):\n        httpx.get(u)\n    return innen",
        [(NICHT_FEST, "aussen.innen")],
    ),
    "verify=False": (
        'import httpx\nhttpx.get("https://x.test/", verify=False)\nhttpx.Client(verify=False)',
        [("abruf:zertifikat_ungeprueft", "<modul>"), ("abruf:zertifikat_ungeprueft", "<modul>")],
    ),
    "SMTP mit Server des Kunden": (
        "import smtplib\ndef test(konfig):\n    smtplib.SMTP(konfig.host, konfig.port)",
        [("abruf:host_nicht_fest", "test")],
    ),
    "SMTP connect": (
        "import smtplib\ndef test(host):\n    smtp = smtplib.SMTP()\n    smtp.connect(host, 25)",
        [("abruf:host_nicht_fest", "test")],
    ),
    "SMTP mit zusammengesetztem Namen": (
        'import smtplib\ndef test(k):\n    smtplib.SMTP_SSL(f"{SMTP_HOST}.{k}")',
        [("abruf:host_nicht_fest", "test")],
    ),
    "aiosmtplib": (
        "import aiosmtplib\nasync def f(m, k):\n    await aiosmtplib.send(m, hostname=k.host)\n    aiosmtplib.SMTP(hostname=k.host)",
        [("abruf:host_nicht_fest", "f"), ("abruf:host_nicht_fest", "f")],
    ),
    "Socket": (
        "import socket, asyncio\nasync def f(h):\n    socket.create_connection((h, 25))\n    await asyncio.open_connection(h, 25)",
        [("abruf:host_nicht_fest", "f"), ("abruf:host_nicht_fest", "f")],
    ),
    "IMAP": ("import imaplib\ndef f(k):\n    imaplib.IMAP4_SSL(k.server)", [("abruf:host_nicht_fest", "f")]),
}


@pytest.mark.parametrize("name", sorted(OFFEN))
def test_waechter_meldet(name):
    quelle, erwartet = OFFEN[name]
    assert funde(quelle) == erwartet, name


def test_waechter_fund_traegt_zeile_und_text():
    (fund,) = wz.quelltext_funde("import httpx\n\n\ndef f(u):\n    return httpx.get(u)\n")
    assert fund.zeile == 5 and fund.code == NICHT_FEST and fund.funktion == "f"
    assert "webhook_ziel.abrufen" in fund.text


def test_waechter_ueberspringt_nichts_still():
    with pytest.raises(SyntaxError):
        wz.quelltext_funde("def f(:\n")


def test_request_objekt_wird_nicht_doppelt_gemeldet():
    quelle = (
        "import urllib.request\ndef f(u):\n    anfrage = urllib.request.Request(u)\n"
        "    return urllib.request.urlopen(anfrage)"
    )
    assert [(f.zeile, f.code) for f in wz.quelltext_funde(quelle)] == [(3, NICHT_FEST)]
    fest = 'import urllib.request\nanfrage = urllib.request.Request("https://x.test/")\nurllib.request.urlopen(anfrage)'
    assert wz.quelltext_funde(fest) == []


#: Das Rezept für die App, hier am Paket selbst: jede Stelle, die bleiben
#: darf, mit Grund. Datei und Funktion — Zeilen wandern. Dieses Paket ruft
#: keine Adresse ab, also gibt es keine Ausnahme.
ERLAUBT: dict[tuple[str, str], str] = {}


def test_das_fundament_besteht_seinen_eigenen_waechter():
    gefunden: set[tuple[str, str]] = set()
    for datei in sorted((ROOT / "apps121_core").rglob("*.py")):
        if "node_modules" in datei.parts:
            continue
        for fund in wz.quelltext_funde(datei.read_text(encoding="utf-8")):
            gefunden.add((datei.relative_to(ROOT / "apps121_core").as_posix(), fund.funktion))
    assert gefunden - set(ERLAUBT) == set(), "Abruf an eine nicht feste Adresse — über den Baustein führen oder begründen"
    # Eine Ausnahme, deren Stelle es nicht mehr gibt, ist keine Ausnahme mehr, sondern eine offene Tür.
    assert set(ERLAUBT) - gefunden == set(), "Ausnahme ohne Stelle — streichen"
