"""Selbsttest für die gehärteten OAuth-Regeln: Rücksprungadresse und Zustimmungsdialog.

Zwei Teile. Erstens die Rücksprungadresse: Verglichen wird mit Pythons
Parser, umgeleitet wird vom Browser — jede Schreibweise, die die beiden
verschieden lesen, wird abgewiesen, und zurück kommt die registrierte
Zeichenkette. Zweitens der Zustimmungsdialog: Ziel groß, Name klein und
entschärft, bekannte Ziele fest, Grenzen der offenen Registrierung.
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packages" / "core-py"))

import oauth_regeln as o  # noqa: E402

REG = ["https://app.example.com/cb"]
JETZT = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)


# ── Was zwei Parser verschieden lesen ──────────────────────────────────────


@pytest.mark.parametrize(
    "vorgelegt",
    [
        "https://x@app.example.com/cb",              # Benutzerteil
        "https://x:y@app.example.com/cb",            # Benutzerteil mit Passwort
        "https://evil.example\\@app.example.com/cb",  # Backslash: Browser liest einen anderen Host
        "https://app.example.com\\cb",               # Backslash im Pfad
        "https://app.example.com/cb\t",              # Steuerzeichen am Ende
        "https://app.example.com/cb\n",              # Zeilenumbruch am Ende
        " https://app.example.com/cb",               # Leerzeichen vorn
        "https://app.example.com/c b",               # Leerzeichen mitten drin
        "https://app.example.com/cb\x00",            # Nullzeichen
        "https://app.example.com/cb​",          # Null-Breite (Format)
        "https://app.example.com/‮bc",          # Richtungswechsel (Format)
        "https://app.example.com:abc/cb",            # ungültiger Port
        "https://app.example.com:99999/cb",          # Port außerhalb des Bereichs
    ],
)
def test_abgewiesen_mit_oauthfehler(vorgelegt):
    with pytest.raises(o.OAuthFehler) as fehler:
        o.rueckspruch_erlaubt(vorgelegt, REG)
    assert fehler.value.code == "invalid_redirect_uri"


@pytest.mark.parametrize(
    "vorgelegt",
    [
        "https://app.example.com/cb?code=fremd",     # zusätzliche Query
        "https://app.example.com:8443/cb",           # anderer Port
        "https://app.example.com/CB",                # Pfad ist groß/klein-genau
        "https://app.example.com",                   # kein Pfad
    ],
)
def test_abweichung_passt_nicht(vorgelegt):
    assert o.rueckspruch_erlaubt(vorgelegt, REG) is None


def test_query_muss_genau_passen():
    reg = ["https://app.example.com/cb?mandant=7"]
    assert o.rueckspruch_erlaubt("https://app.example.com/cb?mandant=7", reg) == reg[0]
    assert o.rueckspruch_erlaubt("https://app.example.com/cb?mandant=8", reg) is None
    assert o.rueckspruch_erlaubt("https://app.example.com/cb?mandant=7&x=1", reg) is None
    assert o.rueckspruch_erlaubt("https://app.example.com/cb", reg) is None


def test_zurueck_kommt_die_registrierte_zeichenkette():
    """Umgeleitet wird auf das, was registriert ist — nicht auf die Schreibweise des Aufrufers."""
    assert o.rueckspruch_erlaubt("https://APP.Example.com:443/cb", REG) == "https://app.example.com/cb"


def test_ein_kaputter_registrierter_eintrag_passt_auf_nichts():
    alt = ["https://x@app.example.com/cb", "https://app.example.com/cb"]
    assert o.rueckspruch_erlaubt("https://app.example.com/cb", alt) == "https://app.example.com/cb"
    assert o.rueckspruch_erlaubt("https://app.example.com/cb", ["https://app.example.com:abc/cb"]) is None


def test_ohne_host_passt_nichts():
    assert o.rueckspruch_erlaubt("https:///cb", ["https:///cb"]) is None


# ── Loopback: freier Port (RFC 8252 §7.3) ──────────────────────────────────


@pytest.mark.parametrize(
    "registriert, vorgelegt, ergebnis",
    [
        ("http://127.0.0.1/cb", "http://127.0.0.1:53111/cb", "http://127.0.0.1:53111/cb"),
        ("http://127.0.0.1:33418/cb", "http://127.0.0.1:53111/cb", "http://127.0.0.1:53111/cb"),
        ("http://localhost:1/cb", "http://localhost/cb", "http://localhost/cb"),
        ("http://[::1]:8080/cb", "http://[::1]:9/cb", "http://[::1]:9/cb"),
        ("http://[::1]/cb", "http://[::1]:9/cb", "http://[::1]:9/cb"),
        ("http://127.0.0.1/cb?a=1", "http://127.0.0.1:5/cb?a=1", "http://127.0.0.1:5/cb?a=1"),
    ],
)
def test_loopback_port_frei_ergebnis_registriert_mit_port(registriert, vorgelegt, ergebnis):
    assert o.rueckspruch_erlaubt(vorgelegt, [registriert]) == ergebnis


@pytest.mark.parametrize(
    "registriert, vorgelegt",
    [
        ("http://127.0.0.1/cb", "http://127.0.0.1:5/anders"),     # Pfad bleibt genau
        ("http://127.0.0.1/cb", "http://127.0.0.1:5/cb?x=1"),     # Query bleibt genau
        ("http://127.0.0.1/cb", "http://localhost:5/cb"),         # Host bleibt genau
        ("https://127.0.0.1/cb", "https://127.0.0.1:5/cb"),       # nur http-Loopback hat freien Port
        ("https://app.example.com/cb", "http://127.0.0.1/cb"),
    ],
)
def test_loopback_sonst_genau(registriert, vorgelegt):
    assert o.rueckspruch_erlaubt(vorgelegt, [registriert]) is None


# ── Registrierung lehnt dasselbe ab ────────────────────────────────────────


@pytest.mark.parametrize(
    "uri",
    [
        "https://x@app.example.com/cb",
        "https://evil.example\\@app.example.com/cb",
        "https://app.example.com/c\tb",
        "https://app.example.com:abc/cb",
        "https:///cb",
    ],
)
def test_registrierung_weist_ab(uri):
    with pytest.raises(o.OAuthFehler) as fehler:
        o.client_metadaten_pruefen({"client_name": "Werkzeug", "redirect_uris": [uri]})
    assert fehler.value.code == "invalid_redirect_uri"


# ── Was der Zustimmungsdialog zeigt ────────────────────────────────────────


def anzeige(name, uri="https://werkzeug.example/cb"):
    return o.zustimmung_anzeige(client_name=name, redirect_uri=uri)


def test_ziel_ist_der_host_der_adresse():
    a = anzeige("Mein Werkzeug", "https://Werkzeug.Example:8443/x/cb?y=1")
    assert (a.ziel, a.ziel_status, a.ziel_name, a.name, a.name_hinweis) == (
        "werkzeug.example", o.ZIEL_NICHT_GEPRUEFT, None, "Mein Werkzeug", None,
    )


@pytest.mark.parametrize("host", ["claude.ai", "claude.com"])
def test_bekanntes_ziel_nennt_seinen_namen_nicht_den_selbst_gewaehlten(host):
    a = anzeige("Irgendwas", f"https://{host}/api/mcp/auth_callback")
    assert (a.ziel, a.ziel_status, a.ziel_name, a.name) == (host, o.ZIEL_BEKANNT, "Claude", None)


@pytest.mark.parametrize(
    "uri",
    [
        "https://claude.ai.werkzeug.example/cb",   # Präfix
        "https://evil.claude.ai.example/cb",
        "https://sub.claude.ai/cb",                # Subdomain ist nicht dasselbe Ziel
        "http://claude.ai/cb",                     # nur über HTTPS bekannt
    ],
)
def test_nur_der_exakte_host_ist_bekannt(uri):
    assert anzeige("X", uri).ziel_status != o.ZIEL_BEKANNT


def test_loopback_ist_lokal():
    a = anzeige("Desktop-Werkzeug", "http://127.0.0.1:5000/cb")
    assert (a.ziel, a.ziel_status) == ("127.0.0.1", o.ZIEL_LOKAL)


def test_internationaler_host_wird_als_ascii_gezeigt():
    assert anzeige("X", "https://bücher.example/cb").ziel == "xn--bcher-kva.example"


@pytest.mark.parametrize(
    "name",
    ["Claude", "claude", "CLAUDE Connector", "Cl4ude", "C1aude", "CIaude", "Cláude", "Anthropic Tools", "Chat GPT",
     "0penAI", "Google Drive", "Microsoft Copilot", "Apple"],
)
def test_verwechselbarer_name_entfaellt_bei_fremdem_ziel(name):
    a = anzeige(name)
    assert (a.name, a.name_hinweis) == (None, o.NAME_ENTFAELLT_VERWECHSLUNG)
    assert a.ziel == "werkzeug.example"


@pytest.mark.parametrize(
    "name",
    ["Сlaude",            # kyrillisches С
     "Ꮯlaude",            # Cherokee
     "Werkzeug ✓",        # Symbol
     "Werkzeug‮",    # Richtungswechsel
     "Werk​zeug",    # Null-Breite
     "Werkzeug<b>",       # Markup-Zeichen
     "日本の道具"],
)
def test_fremde_zeichen_lassen_den_namen_entfallen(name):
    a = anzeige(name)
    assert (a.name, a.name_hinweis) == (None, o.NAME_ENTFAELLT_ZEICHEN)


def test_umlaute_und_satzzeichen_bleiben():
    assert anzeige("Mein Büro-Werkzeug (Test) & Co.").name == "Mein Büro-Werkzeug (Test) & Co."


def test_leerraum_wird_zusammengefasst_nfkc_angewandt():
    assert anzeige("  Mein\t\tWerk  zeug  ").name == "Mein Werk zeug"
    assert anzeige("Ｗｅｒｋｚｅｕｇ").name == "Werkzeug"


def test_langer_name_wird_gekuerzt():
    a = anzeige("W" * 100)
    assert a.name_hinweis == o.NAME_GEKUERZT and len(a.name) == o.NAME_ANZEIGE_MAX and a.name.endswith("…")


def test_genau_die_grenze_bleibt():
    assert anzeige("W" * o.NAME_ANZEIGE_MAX).name_hinweis is None


def test_leerer_name():
    assert (anzeige("   ").name, anzeige("   ").name_hinweis) == (None, None)


def test_anzeige_weist_kaputte_adresse_ab():
    with pytest.raises(o.OAuthFehler):
        anzeige("X", "https://x@werkzeug.example/cb")
    with pytest.raises(o.OAuthFehler):
        anzeige("X", "https:///cb")


def test_bekannte_ziele_sind_fest():
    with pytest.raises(TypeError):
        o.BEKANNTE_ZIELE["werkzeug.example"] = "Werkzeug"  # type: ignore[index]


# ── Grenzen der Registrierung, Aufräumen ───────────────────────────────────


def test_eimer_passt_zu_rate_limit():
    import rate_limit

    regel = rate_limit.Regel(limit=o.REGISTRIERUNG_LIMIT, fenster_sekunden=o.REGISTRIERUNG_FENSTER_SEKUNDEN)
    assert regel.limit == 20 and regel.fenster_sekunden == 3600
    assert rate_limit.schluessel(o.REGISTRIERUNG_EIMER, "203.0.113.0") == "rl:oauth_registrierung:203.0.113.0"


@pytest.mark.parametrize(
    "alter, benutzt, aufraeumen",
    [
        (timedelta(days=7), None, True),
        (timedelta(days=7) - timedelta(seconds=1), None, False),
        (timedelta(days=400), None, True),
        (timedelta(days=400), timedelta(days=399), False),
        (timedelta(minutes=1), None, False),
    ],
)
def test_client_aufraeumen(alter, benutzt, aufraeumen):
    ergebnis = o.client_aufraeumen(
        angelegt=JETZT - alter,
        zuletzt_benutzt=None if benutzt is None else JETZT - benutzt,
        jetzt=JETZT,
    )
    assert ergebnis is aufraeumen


@pytest.mark.parametrize("feld", ["angelegt", "zuletzt_benutzt", "jetzt"])
def test_aufraeumen_ohne_zeitzone_wirft(feld):
    werte = {"angelegt": JETZT - timedelta(days=9), "zuletzt_benutzt": JETZT, "jetzt": JETZT}
    werte[feld] = werte[feld].replace(tzinfo=None)
    with pytest.raises(ValueError, match="oauth:zeit_ohne_zone"):
        o.client_aufraeumen(**werte)


def test_nur_stdlib():
    import ast

    quelle = Path(o.__file__).read_text(encoding="utf-8")
    erlaubt = {
        "__future__", "base64", "hashlib", "hmac", "re", "secrets", "unicodedata", "collections.abc", "dataclasses",
        "datetime", "types", "urllib.parse",
    }
    importiert = {
        (n.module if isinstance(n, ast.ImportFrom) else al.name)
        for n in ast.walk(ast.parse(quelle)) if isinstance(n, (ast.Import, ast.ImportFrom))
        for al in (n.names if isinstance(n, ast.Import) else [n])
    }
    assert importiert <= erlaubt, importiert - erlaubt
