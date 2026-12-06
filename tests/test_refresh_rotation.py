"""Selbsttest für die Refresh-Rotations-Regel.

Warum das ein Gate braucht: der Fehler, den diese Regel verhindert, ist im
Betrieb unsichtbar. Nutzer melden „ich werde ständig ausgeloggt", die Logs
zeigen Token-Diebstahl, und niemand kommt auf die Idee, dass zwei Tabs genügen.
Wer die Regel später „vereinfacht", merkt es erst an den Beschwerden.

Der zweite Teil prüft die Hinweise am Ende des Bausteins an einem Modell: was
die App um die Regel herum baut. Dort lag der Fehler vom 28.11.2026 — die Regel
entschied richtig, und die Antwort darauf meldete trotzdem ab.
"""
import sys
from dataclasses import dataclass, replace
from pathlib import Path

_CORE = Path(__file__).resolve().parents[1] / "packages" / "core-py"
sys.path.insert(0, str(_CORE))

import pytest  # noqa: E402

from refresh_rotation import (  # noqa: E402
    DEFAULT_GRACE_SECONDS,
    RefreshDecision,
    RefreshOutcome,
    decide_refresh,
)


def test_aktueller_token_rotiert():
    e = decide_refresh(matches_current=True)
    assert e.decision is RefreshDecision.ROTATE
    assert e.is_ok


def test_aktuell_gewinnt_gegen_vorgaenger():
    """Ein Token, der zugleich als Vorgänger geführt wird, darf nicht in der
    Karenz landen — sonst rotiert die Sitzung nie weiter."""
    e = decide_refresh(matches_current=True, matches_previous=True, seconds_since_rotation=0)
    assert e.decision is RefreshDecision.ROTATE


@pytest.mark.parametrize("alter", [0, 1, 30, DEFAULT_GRACE_SECONDS])
def test_vorgaenger_innerhalb_der_karenz_wird_akzeptiert(alter):
    """Der Fall aus dem echten Vorfall: zwei Tabs, zweiter kommt Sekunden später."""
    e = decide_refresh(matches_current=False, matches_previous=True, seconds_since_rotation=alter)
    assert e.decision is RefreshDecision.ACCEPT_WITHIN_GRACE
    assert e.is_ok
    assert e.audit_code is None, "ein legitimer Aufruf darf keinen Alarm ins Audit schreiben"


@pytest.mark.parametrize("alter", [DEFAULT_GRACE_SECONDS + 1, 120, 3600])
def test_vorgaenger_nach_der_karenz_widerruft_nur_diese_sitzung(alter):
    e = decide_refresh(matches_current=False, matches_previous=True, seconds_since_rotation=alter)
    assert e.decision is RefreshDecision.REVOKE_THIS_SESSION
    assert e.audit_code == "refresh_token_reuse"
    assert not e.is_ok


def test_unbekannter_token_fasst_nichts_an():
    """Der Kern des Vorfalls: hier wurden früher ALLE Sitzungen widerrufen."""
    e = decide_refresh(matches_current=False, matches_previous=False)
    assert e.decision is RefreshDecision.REJECT_ONLY
    assert e.audit_code == "refresh_token_unknown"


def test_unbekanntes_alter_gilt_als_ausserhalb():
    """`None` heißt „weiß nicht" — dann lieber eine Sitzung widerrufen als einen
    gestohlenen Token unbegrenzt gelten lassen."""
    e = decide_refresh(matches_current=False, matches_previous=True, seconds_since_rotation=None)
    assert e.decision is RefreshDecision.REVOKE_THIS_SESSION


def test_negatives_alter_gilt_nicht_als_karenz():
    """Uhrensprung oder falsch berechnete Differenz darf die Karenz nicht öffnen."""
    e = decide_refresh(matches_current=False, matches_previous=True, seconds_since_rotation=-5)
    assert e.decision is RefreshDecision.REVOKE_THIS_SESSION


def test_app_ohne_vorgaenger_speicher_bekommt_trotzdem_keinen_massenwiderruf():
    """survey/support/aufträge führen nur einen aktuellen Wert. Sie übergeben
    matches_previous=False — dann gibt es keine Karenz, aber eben auch keine
    Entscheidung, die andere Geräte betrifft."""
    e = decide_refresh(matches_current=False, matches_previous=False)
    assert e.decision is RefreshDecision.REJECT_ONLY


def test_keine_entscheidung_widerruft_mehr_als_eine_sitzung():
    """Gegenprobe zur eigentlichen Regel: es gibt KEINEN Rückgabewert, der einen
    Massenwiderruf bedeutet. Kommt je einer dazu, schlägt dieser Test an."""
    erlaubt = {
        RefreshDecision.ROTATE,
        RefreshDecision.ACCEPT_WITHIN_GRACE,
        RefreshDecision.REVOKE_THIS_SESSION,
        RefreshDecision.REJECT_ONLY,
    }
    assert set(RefreshDecision) == erlaubt


def test_karenz_ist_kurz():
    """Eine großzügige Karenz macht einen gestohlenen Token länger nutzbar."""
    assert 0 < DEFAULT_GRACE_SECONDS <= 120


def test_eigene_karenz_wird_beachtet():
    e = decide_refresh(
        matches_current=False, matches_previous=True, seconds_since_rotation=90, grace_seconds=120
    )
    assert e.decision is RefreshDecision.ACCEPT_WITHIN_GRACE


# ---------------------------------------------------------------------------
# Die Hinweise am Ende des Bausteins, am Modell geprüft
# ---------------------------------------------------------------------------
#
# Das Modell steht für das, was jede App um `decide_refresh` herum baut: eine
# Sitzungszeile, eine Uhr, und die Antwort auf jede der vier Entscheidungen. Es
# prüft nicht den Code einer App (das tun deren eigene Tests gegen die echte
# Datenbank), sondern die Aussagen der Hinweise — damit dort niemand wieder
# eine Anweisung hinschreibt, die im Browser abmeldet.


@dataclass
class _Zeile:
    aktuell: str
    vorgaenger: str | None = None
    rotiert_um: float | None = None
    aktiv: bool = True


#: Was die Karenz-Antwort mit dem Refresh-Token tut. Richtig ist nur das erste.
_KARENZ_ANTWORTEN = ("nichts", "frischer_token", "mitgeschickter_token")


class _Sitzung:
    """Eine Sitzungszeile und die Erneuerung darüber."""

    def __init__(self) -> None:
        self.zeile = _Zeile(aktuell="T0")
        self.uhr = 1_000.0
        self._nr = 0

    def lesen(self) -> _Zeile:
        """Was eine Anfrage aus der Datenbank bekommt: der Stand in diesem Augenblick."""
        return replace(self.zeile)

    def bewerten(self, token: str, gelesen: _Zeile, jetzt: float) -> RefreshOutcome:
        alter = None if gelesen.rotiert_um is None else jetzt - gelesen.rotiert_um
        return decide_refresh(
            matches_current=gelesen.aktiv and token == gelesen.aktuell,
            matches_previous=gelesen.aktiv and token == gelesen.vorgaenger,
            seconds_since_rotation=alter,
        )

    def rotieren(self, gelesen: _Zeile) -> str:
        """Schreibt aus dem GELESENEN Stand, wie ein ORM-Objekt es tut."""
        self._nr += 1
        self.zeile = _Zeile(aktuell=f"T{self._nr}", vorgaenger=gelesen.aktuell, rotiert_um=self.uhr)
        return self.zeile.aktuell

    def erneuern(self, token: str, karenz_antwort: str = "nichts") -> tuple[RefreshDecision, str | None]:
        """Lesen, bewerten und schreiben am Stück — das leistet die Zeilensperre.

        Zurück kommen die Entscheidung und der Refresh-Token, den die Antwort
        setzt; `None` heißt: sie fasst das Refresh-Cookie nicht an.
        """
        gelesen = self.lesen()
        ergebnis = self.bewerten(token, gelesen, self.uhr)
        if ergebnis.decision is RefreshDecision.ROTATE:
            return ergebnis.decision, self.rotieren(gelesen)
        if ergebnis.decision is RefreshDecision.ACCEPT_WITHIN_GRACE:
            gesetzt = {
                "nichts": None,
                "frischer_token": "T-nirgends-gespeichert",
                "mitgeschickter_token": token,
            }[karenz_antwort]
            return ergebnis.decision, gesetzt
        if ergebnis.decision is RefreshDecision.REVOKE_THIS_SESSION:
            self.zeile.aktiv = False
        return ergebnis.decision, None


#: So lange lebt ein Access-Token mindestens — erst danach erneuert der Browser
#: wieder. Weit jenseits der Karenz, und genau deshalb fällt der Fehler so spät auf.
_BIS_ZUM_NAECHSTEN_ERNEUERN = 15 * 60


def _zwei_tabs_ein_cookie_speicher(karenz_antwort: str) -> tuple[_Sitzung, str]:
    """Zwei Tabs EINES Browsers erneuern gleichzeitig.

    Zurück kommt, was danach im gemeinsamen Cookie-Speicher steht.
    """
    sitzung = _Sitzung()
    cookie = "T0"

    # Beide Tabs haben T0 abgeschickt. Tab 1 wird zuerst bewertet und rotiert.
    entscheidung, gesetzt = sitzung.erneuern("T0", karenz_antwort)
    assert entscheidung is RefreshDecision.ROTATE
    assert gesetzt is not None
    cookie = gesetzt

    # Tab 2 wird 30 ms später bewertet und fällt in die Karenz. Seine Antwort
    # kommt als zweite im Browser an: was sie setzt, überschreibt.
    sitzung.uhr += 0.03
    entscheidung, gesetzt = sitzung.erneuern("T0", karenz_antwort)
    assert entscheidung is RefreshDecision.ACCEPT_WITHIN_GRACE
    if gesetzt is not None:
        cookie = gesetzt
    return sitzung, cookie


def test_karenz_antwort_ohne_refresh_token_haelt_die_anmeldung():
    """Hinweis 1, der richtige Weg: neu ist nur der Access-Token."""
    sitzung, cookie = _zwei_tabs_ein_cookie_speicher("nichts")
    assert cookie == sitzung.zeile.aktuell, "der Browser behält den rotierten Token"

    sitzung.uhr += _BIS_ZUM_NAECHSTEN_ERNEUERN
    assert sitzung.erneuern(cookie)[0] is RefreshDecision.ROTATE


def test_frischer_token_in_der_karenz_antwort_meldet_ab():
    """Hinweis 1, der Fehler aus 121suite (marketing-app#732)."""
    sitzung, cookie = _zwei_tabs_ein_cookie_speicher("frischer_token")
    assert cookie not in (sitzung.zeile.aktuell, sitzung.zeile.vorgaenger)

    sitzung.uhr += _BIS_ZUM_NAECHSTEN_ERNEUERN
    assert sitzung.erneuern(cookie)[0] is RefreshDecision.REJECT_ONLY
    assert sitzung.zeile.aktiv, "die Sitzung bleibt als aktive Zeile liegen — ihren Token hält niemand mehr"


def test_mitgeschickter_token_in_der_karenz_antwort_beendet_die_sitzung():
    """Hinweis 1, die Anweisung, die bis 28.11.2026 im Baustein stand."""
    sitzung, cookie = _zwei_tabs_ein_cookie_speicher("mitgeschickter_token")
    assert cookie == "T0", "der alte Token hat den rotierten überschrieben"

    # Innerhalb der Karenz fällt nichts auf. Ein Test, der gleich danach noch
    # einmal erneuert, bleibt deshalb grün …
    sitzung.uhr += 5
    assert sitzung.erneuern(cookie, "mitgeschickter_token")[0] is RefreshDecision.ACCEPT_WITHIN_GRACE

    # … und der Browser erneuert erst, wenn der Access-Token abgelaufen ist.
    sitzung.uhr += _BIS_ZUM_NAECHSTEN_ERNEUERN
    assert sitzung.erneuern(cookie, "mitgeschickter_token")[0] is RefreshDecision.REVOKE_THIS_SESSION
    assert not sitzung.zeile.aktiv


@pytest.mark.parametrize("karenz_antwort", _KARENZ_ANTWORTEN)
def test_nur_eine_karenz_antwort_haelt_die_anmeldung(karenz_antwort):
    """Gegenprobe über alle drei: es gibt genau einen Weg, der nicht abmeldet."""
    sitzung, cookie = _zwei_tabs_ein_cookie_speicher(karenz_antwort)
    sitzung.uhr += _BIS_ZUM_NAECHSTEN_ERNEUERN
    angemeldet = sitzung.erneuern(cookie, karenz_antwort)[0] is RefreshDecision.ROTATE
    assert angemeldet == (karenz_antwort == "nichts")


def test_ohne_zeilensperre_rotieren_beide_und_ein_token_geht_verloren():
    """Hinweis 2: beide Anfragen lesen die Zeile, bevor eine von beiden schreibt."""
    sitzung = _Sitzung()
    gelesen_a, gelesen_b = sitzung.lesen(), sitzung.lesen()
    assert sitzung.bewerten("T0", gelesen_a, sitzung.uhr).decision is RefreshDecision.ROTATE
    assert sitzung.bewerten("T0", gelesen_b, sitzung.uhr).decision is RefreshDecision.ROTATE

    token_a = sitzung.rotieren(gelesen_a)
    token_b = sitzung.rotieren(gelesen_b)
    assert (sitzung.zeile.aktuell, sitzung.zeile.vorgaenger) == (token_b, "T0")

    # Kommt die Antwort von A zuletzt im Browser an, trägt das Cookie ihren
    # Token — und der ist weder aktuell noch Vorgänger.
    sitzung.uhr += _BIS_ZUM_NAECHSTEN_ERNEUERN
    assert sitzung.erneuern(token_a)[0] is RefreshDecision.REJECT_ONLY


def test_mit_zeilensperre_rotiert_genau_eine_anfrage():
    """Hinweis 2: nacheinander bewertet rotiert die erste, die übrigen fallen in die Karenz."""
    sitzung = _Sitzung()
    antworten = []
    for _ in range(4):
        antworten.append(sitzung.erneuern("T0"))
        sitzung.uhr += 0.01

    assert [e for e, _ in antworten] == [RefreshDecision.ROTATE] + [RefreshDecision.ACCEPT_WITHIN_GRACE] * 3
    # Nur eine Antwort setzt einen Refresh-Token: in welcher Reihenfolge sie im
    # Browser ankommen, ist damit gleich.
    assert [t for _, t in antworten if t is not None] == [sitzung.zeile.aktuell]


def test_zeit_vor_dem_warten_gelesen_beendet_die_sitzung():
    """Hinweis 3: wer die Uhr liest und dann auf die Sperre wartet, rechnet ein negatives Alter."""
    sitzung = _Sitzung()

    vor_dem_warten = sitzung.uhr  # Anfrage B liest die Uhr und wartet auf die Sperre
    sitzung.uhr += 0.02
    assert sitzung.erneuern("T0")[0] is RefreshDecision.ROTATE  # Anfrage A rotiert und gibt sie frei
    sitzung.uhr += 0.01
    gelesen = sitzung.lesen()  # B bekommt die Zeile, wie sie nach A aussieht

    assert vor_dem_warten < gelesen.rotiert_um
    assert sitzung.bewerten("T0", gelesen, vor_dem_warten).decision is RefreshDecision.REVOKE_THIS_SESSION
    assert sitzung.bewerten("T0", gelesen, sitzung.uhr).decision is RefreshDecision.ACCEPT_WITHIN_GRACE

