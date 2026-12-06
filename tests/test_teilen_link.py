"""Selbsttest für den Teilen-Link-Kanon.

Warum das ein Gate braucht: Die Fehler dieser Klasse sind still. Ein Link ohne
Ablauf funktioniert — für immer. Ein Widerruf mit Karenz funktioniert auch,
nur eben nicht sofort, und genau das merkt niemand, solange niemand hinsieht.
Und ein Zustand, der nach außen dringt, sieht aus wie eine hilfreiche
Fehlermeldung, bis jemand damit fremde Berichte abzählt.

Die Tests prüfen deshalb nicht „läuft durch", sondern die vier Entscheidungen,
die den Kanon ausmachen — jede mit ihrer Gegenprobe.
"""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packages" / "core-py"))

import pytest  # noqa: E402

from teilen_link import (  # noqa: E402
    DEFAULT_GUELTIG,
    MAX_GUELTIG,
    RATE_LIMIT_JE_MINUTE,
    LINK_PRAEFIX,
    TeilenLinkFehler,
    Zustand,
    erzeugen,
    hashen,
    ist_gueltig,
    passt,
    utc_jetzt,
    verbleibend,
    wohlgeformt,
    zustand,
)

JETZT = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Erzeugen
# ---------------------------------------------------------------------------


def test_token_traegt_das_praefix_und_ist_wohlgeformt():
    neu = erzeugen(jetzt=JETZT)
    assert neu.token.startswith(LINK_PRAEFIX)
    assert wohlgeformt(neu.token)


def test_zwei_links_sind_verschieden():
    """Klingt banal — wäre die Quelle nicht `secrets`, sondern eine Uhr oder
    ein Zähler, kämen zwei gleichzeitig erzeugte Links identisch heraus."""
    a = erzeugen(jetzt=JETZT)
    b = erzeugen(jetzt=JETZT)
    assert a.token != b.token
    assert a.token_hash != b.token_hash


def test_der_klartext_wird_nicht_gespeichert():
    """Der Hash darf den Token nicht enthalten — sonst wäre die Datenbank ein
    Klartext-Speicher mit Zusatzschritten."""
    neu = erzeugen(jetzt=JETZT)
    assert neu.token not in neu.token_hash
    assert neu.token_hash == hashen(neu.token)
    assert len(neu.token_hash) == 64


def test_ablauf_wird_gesetzt_und_folgt_der_vorgabe():
    neu = erzeugen(jetzt=JETZT)
    assert neu.laeuft_ab_am == JETZT + DEFAULT_GUELTIG


def test_unbegrenzt_gibt_es_nicht():
    """Entscheidung 1: Es MUSS unmöglich sein, einen ewigen Link zu erzeugen."""
    with pytest.raises(TeilenLinkFehler):
        erzeugen(jetzt=JETZT, gueltig=MAX_GUELTIG + timedelta(days=1))
    with pytest.raises(TeilenLinkFehler):
        erzeugen(jetzt=JETZT, gueltig=timedelta(0))
    with pytest.raises(TeilenLinkFehler):
        erzeugen(jetzt=JETZT, gueltig=timedelta(days=-1))


def test_naive_zeit_wird_abgelehnt():
    """Eine Uhr ohne Zeitzone erzeugt einen Ablauf, der je nach Serverstandort
    Stunden daneben liegt — lieber laut scheitern."""
    with pytest.raises(TeilenLinkFehler):
        erzeugen(jetzt=datetime(2026, 6, 15, 12, 0))


# ---------------------------------------------------------------------------
# Vergleichen
# ---------------------------------------------------------------------------


def test_passender_token_passt_und_fremder_nicht():
    neu = erzeugen(jetzt=JETZT)
    assert passt(neu.token, neu.token_hash)
    assert not passt(erzeugen(jetzt=JETZT).token, neu.token_hash)


def test_unsinn_erreicht_die_datenbank_gar_nicht():
    """`wohlgeformt` ist der Türsteher vor dem öffentlichen Endpunkt."""
    for müll in ("", "   ", "sk_mkt_abc", "st_", "st_zu-kurz", "../../etc/passwd", None):
        assert not wohlgeformt(müll)  # type: ignore[arg-type]
        assert not passt(müll, "egal")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Zustand — die eigentliche Fachlogik
# ---------------------------------------------------------------------------


def _zustand(**abweichung):
    basis = dict(
        hash_passt=True,
        widerrufen_am=None,
        laeuft_ab_am=JETZT + timedelta(days=1),
        jetzt=JETZT,
    )
    basis.update(abweichung)
    return zustand(**basis)


def test_gueltiger_link_gilt():
    assert _zustand() is Zustand.GUELTIG
    assert ist_gueltig(
        hash_passt=True, widerrufen_am=None, laeuft_ab_am=JETZT + timedelta(days=1), jetzt=JETZT
    )


def test_unbekannter_hash_ist_unbekannt():
    assert _zustand(hash_passt=False) is Zustand.UNBEKANNT


def test_abgelaufener_link_gilt_nicht():
    assert _zustand(laeuft_ab_am=JETZT - timedelta(seconds=1)) is Zustand.ABGELAUFEN


def test_exakt_zum_ablaufzeitpunkt_ist_schon_zu():
    """Die Grenze gehört nach unten: „gilt bis 12:00" heißt um 12:00:00 nicht
    mehr. Andernfalls hinge die Antwort an der Auflösung der Uhr."""
    assert _zustand(laeuft_ab_am=JETZT) is Zustand.ABGELAUFEN


def test_widerruf_wirkt_sofort_ohne_karenz():
    """Entscheidung 2. Anders als beim rotierten API-Schlüssel gibt es hier
    KEINE Übergangsfrist — der Widerruf ist der Zweck."""
    assert _zustand(widerrufen_am=JETZT) is Zustand.WIDERRUFEN
    assert _zustand(widerrufen_am=JETZT - timedelta(seconds=1)) is Zustand.WIDERRUFEN


def test_widerruf_schlaegt_ablauf():
    """Beides zugleich → im Protokoll steht die HANDLUNG, nicht der Zeitablauf."""
    assert (
        _zustand(widerrufen_am=JETZT - timedelta(days=2), laeuft_ab_am=JETZT - timedelta(days=1))
        is Zustand.WIDERRUFEN
    )


def test_fehlendes_ablaufdatum_gilt_als_zu():
    """Im Zweifel zu: ein `NULL` aus einem Altbestand oder einer vergessenen
    Migration darf keinen ewigen Zugang erzeugen."""
    assert _zustand(laeuft_ab_am=None) is Zustand.ABGELAUFEN


def test_alle_fehlzustaende_sind_fuer_den_aufrufer_ununterscheidbar():
    """Entscheidung 3, als ausführbare Regel: `ist_gueltig` darf nur zwei
    Antworten kennen. Wer den Grund braucht, ruft `zustand` — und zwar fürs
    Protokoll, nicht für die Antwort."""
    faelle = [
        dict(hash_passt=False),
        dict(laeuft_ab_am=JETZT - timedelta(days=1)),
        dict(widerrufen_am=JETZT),
        dict(laeuft_ab_am=None),
    ]
    for fall in faelle:
        basis = dict(
            hash_passt=True, widerrufen_am=None, laeuft_ab_am=JETZT + timedelta(days=1), jetzt=JETZT
        )
        basis.update(fall)
        assert ist_gueltig(**basis) is False
        assert zustand(**basis) is not Zustand.GUELTIG


# ---------------------------------------------------------------------------
# Anzeige
# ---------------------------------------------------------------------------


def test_verbleibende_zeit_wird_nie_negativ():
    assert verbleibend(JETZT + timedelta(days=3), JETZT) == timedelta(days=3)
    assert verbleibend(JETZT - timedelta(days=3), JETZT) == timedelta(0)
    assert verbleibend(None, JETZT) == timedelta(0)


def test_uhr_ist_zeitzonenbehaftet():
    assert utc_jetzt().tzinfo is not None


def test_grenzwerte_sind_gesetzt_und_plausibel():
    """Die Zahlen sind der Kanon. Wer sie ändert, ändert ihn flottenweit —
    dieser Test macht das zu einer bewussten Handlung statt zu einem Tippfehler."""
    assert DEFAULT_GUELTIG == timedelta(days=30)
    assert MAX_GUELTIG == timedelta(days=365)
    assert DEFAULT_GUELTIG < MAX_GUELTIG
    assert RATE_LIMIT_JE_MINUTE == 60


# ---------------------------------------------------------------------------
# Verlängern (Spec-Regel 1)
# ---------------------------------------------------------------------------


def test_verlaengern_rechnet_ab_heute_nicht_ab_dem_alten_datum():
    """Zwei Klicks auf „ein Jahr" dürfen kein zweites Jahr ergeben — sonst ist
    die Obergrenze aus Regel 1 mit einer Schleife umgangen."""
    from teilen_link import ablauf

    assert ablauf(jetzt=JETZT, gueltig=MAX_GUELTIG) == JETZT + MAX_GUELTIG
    with pytest.raises(TeilenLinkFehler):
        ablauf(jetzt=JETZT, gueltig=MAX_GUELTIG + timedelta(days=1))
    with pytest.raises(TeilenLinkFehler):
        ablauf(jetzt=JETZT.replace(tzinfo=None), gueltig=DEFAULT_GUELTIG)


# ---------------------------------------------------------------------------
# Bindung an eine Mail-Adresse (Spec-Regel 7)
# ---------------------------------------------------------------------------


def test_adresse_wird_normalisiert_und_unsinn_abgelehnt():
    from teilen_link import adresse_normalisieren

    assert adresse_normalisieren("  Max.Muster@Kunde.DE ") == "max.muster@kunde.de"
    for falsch in ("", "max", "max@", "@kunde.de", "max@kunde", "a b@kunde.de", "x" * 320 + "@a.de"):
        with pytest.raises(TeilenLinkFehler):
            adresse_normalisieren(falsch)


def test_maskierte_adresse_verraet_den_namen_nicht():
    """Die Seite sagt, wohin der Code geht — aber wer den Link weitergeleitet
    bekommt, erfährt nicht, wem er gehört."""
    from teilen_link import adresse_maskieren

    maskiert = adresse_maskieren("max.muster@kunde.de")
    assert maskiert == "m…@kunde.de"
    assert "muster" not in maskiert


def test_code_hat_sechs_ziffern_und_laeuft_ab():
    from teilen_link import CODE_GUELTIG, CODE_STELLEN, code_erzeugen, code_wohlgeformt

    neu = code_erzeugen(link_hash="a" * 64, jetzt=JETZT)
    assert len(neu.code) == CODE_STELLEN and neu.code.isdigit()
    assert code_wohlgeformt(neu.code)
    assert neu.laeuft_ab_am == JETZT + CODE_GUELTIG
    assert neu.code not in neu.code_hash


def test_code_gilt_nur_fuer_seinen_link():
    """Entscheidung c: zwei Links an dieselbe Adresse — der Code aus der Mail
    zu A darf B nicht öffnen."""
    from teilen_link import code_erzeugen, code_passt

    neu = code_erzeugen(link_hash="a" * 64, jetzt=JETZT)
    assert code_passt(neu.code, link_hash="a" * 64, gespeicherter_hash=neu.code_hash)
    assert not code_passt(neu.code, link_hash="b" * 64, gespeicherter_hash=neu.code_hash)
    falsch = f"{(int(neu.code) + 1) % 10**6:06d}"
    assert not code_passt(falsch, link_hash="a" * 64, gespeicherter_hash=neu.code_hash)
    for unsinn in ("", "12345", "1234567", "abcdef", " 123456"):
        assert not code_passt(unsinn, link_hash="a" * 64, gespeicherter_hash=neu.code_hash)


def test_codes_sind_nicht_vorhersagbar():
    """Kämen die Codes aus einer Uhr oder `random`, wären gleichzeitig erzeugte
    Codes gleich. Hundert Stück ohne Wiederholung ist die Gegenprobe."""
    from teilen_link import code_erzeugen

    codes = {code_erzeugen(link_hash="a" * 64, jetzt=JETZT).code for _ in range(100)}
    assert len(codes) > 95


def test_freigabe_ueberlebt_den_link_nie():
    """Eine Gerätefreigabe, die länger trägt als der Link, wäre ein Zugang ohne
    Ablauf durch die Hintertür (Regel 1)."""
    from teilen_link import FREIGABE_GUELTIG, freigabe_erzeugen, freigabe_gilt, freigabe_wohlgeformt

    lang = freigabe_erzeugen(jetzt=JETZT, link_laeuft_ab_am=JETZT + timedelta(days=300))
    assert lang.laeuft_ab_am == JETZT + FREIGABE_GUELTIG
    kurz = freigabe_erzeugen(jetzt=JETZT, link_laeuft_ab_am=JETZT + timedelta(days=2))
    assert kurz.laeuft_ab_am == JETZT + timedelta(days=2)
    assert freigabe_wohlgeformt(kurz.token) and not wohlgeformt(kurz.token)
    assert kurz.token_hash == hashen(kurz.token)
    with pytest.raises(TeilenLinkFehler):
        freigabe_erzeugen(jetzt=JETZT, link_laeuft_ab_am=JETZT)

    assert freigabe_gilt(laeuft_ab_am=JETZT + timedelta(seconds=1), jetzt=JETZT)
    assert not freigabe_gilt(laeuft_ab_am=JETZT, jetzt=JETZT)
    assert not freigabe_gilt(laeuft_ab_am=None, jetzt=JETZT)


def test_link_und_freigabe_sind_nicht_vertauschbar():
    """Ein Freigabe-Cookie als Link-Token (oder umgekehrt) darf nicht einmal
    wohlgeformt sein — sonst prüft die Route das Falsche gegen die richtige Tabelle."""
    from teilen_link import freigabe_erzeugen, freigabe_wohlgeformt

    link = erzeugen(jetzt=JETZT)
    freigabe = freigabe_erzeugen(jetzt=JETZT, link_laeuft_ab_am=link.laeuft_ab_am)
    assert not freigabe_wohlgeformt(link.token)
    assert not wohlgeformt(freigabe.token)


def test_grenzwerte_der_bindung_sind_gesetzt():
    from teilen_link import CODE_GUELTIG, CODE_STELLEN, CODE_VERSAND_JE_STUNDE, CODE_VERSUCHE, FREIGABE_GUELTIG

    assert CODE_STELLEN == 6
    assert CODE_GUELTIG == timedelta(minutes=15)
    assert CODE_VERSUCHE == 5
    assert CODE_VERSAND_JE_STUNDE == 3
    assert FREIGABE_GUELTIG == timedelta(days=30)
