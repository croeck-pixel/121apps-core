"""Teilen-Links: eine Ansicht, ein Link, kein Login — die Regeln als Code.

Umsetzung von `docs/FLEET_SHARED_VIEWS_SPEC.md`. Der Anlass: mehrere Apps
brauchen dasselbe — einem Kunden, einer Geschäftsführung, einem Kollegen ohne
Zugang etwas zeigen, ohne ihn erst anzulegen. Wer das pro App erfindet, erfindet
auch die Fehler pro App neu, und die Fehler dieser Klasse sind still: ein Link
ohne Ablauf lebt für immer in einem Postfach, ein Widerruf mit Karenz nimmt dem
Widerruf genau den Zweck, und eine Fehlermeldung, die „abgelaufen" von
„gibt's nicht" unterscheidet, macht den Link zum Auskunftsdienst.

**Was hier steht und was nicht.** Hier steht die Logik: wie ein Token entsteht,
wie er gehasht und verglichen wird, wann er gilt. Nicht hier steht die
Speicherung — die Apps legen ihre Tabellen unterschiedlich an (verschiedene
Mandanten-Modelle, verschiedene Session-Factories), aber sie sollen sich gleich
*entscheiden*. Dasselbe Prinzip wie bei `locale_resolver` und `api_schluessel`.

**Die Hash-Funktionen sind absichtlich dieselben wie in `api_schluessel`** —
und absichtlich hier nochmal, statt importiert. core-py wird als EINZELNE
DATEI kopiert; ein Import zwänge jede App, die nur Teilen-Links will, auch das
API-Schlüssel-Modul mitzuschleppen. Zwanzig Zeilen Wiederholung sind billiger
als diese Kopplung. Ändert sich das Hash-Verfahren, ändern es beide.

Die fünf Entscheidungen, die mehr zählen als der Code
-----------------------------------------------------

1. **Ablauf ist Pflicht, nicht Option.** Ein Teilen-Link ist eine URL, die
   Zugriff *ist* — sie wandert per Mail und Chat weiter und bleibt dort. Ohne
   Ablaufdatum ist jeder je erzeugte Link auf Dauer gültig. Deshalb gibt es
   keinen Weg, „unbegrenzt" zu wählen; `MAX_GUELTIG` ist die Obergrenze.

2. **Widerruf wirkt sofort, ohne Karenz.** Der API-Schlüssel-Kanon gibt einem
   rotierten Vorgänger 24 Stunden, damit Clients tauschen können. Hier wäre
   dieselbe Karenz falsch: Wer widerruft, will *jetzt*, dass niemand mehr
   hineinsieht — meist genau deshalb, weil der Link an der falschen Stelle
   gelandet ist.

3. **Nach außen sehen alle Fehlzustände gleich aus.** Unbekannt, abgelaufen,
   widerrufen: für den Aufrufer 404. `zustand()` nennt den Grund trotzdem
   genau, weil das Protokoll ihn braucht — aber die Route darf ihn nicht
   ausliefern. Sonst beantwortet der Link die Frage „hat es diesen Bericht
   je gegeben?", und das ist eine Auskunft über fremde Kundschaft.

4. **Der Token gehört in den Pfad, nie in die Query.** Query-Zeichenketten
   landen in Server-Logs, in Analytics und in `Referer`-Kopfzeilen. Die Seite
   MUSS zusätzlich `Referrer-Policy: no-referrer` senden, sonst reicht ein
   eingebettetes Bild von fremdem Host, um den Token weiterzugeben.

5. **Kein Login heißt kein Kontext.** Die Seite zeigt genau die freigegebene
   Ansicht — keinen Workspace-Umschalter, keine Kontodaten, keine Navigation
   in andere Bereiche. Ein Teilen-Link ist eine Fähigkeit für EINE Sache, und
   was er sonst noch zeigt, hat niemand freigegeben.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum

#: 32 Byte aus `secrets` → 43 Zeichen URL-sicheres Base64. Kurz genug für eine
#: Mail, lang genug, dass Raten aussichtslos ist. Weniger nicht: ein Token, der
#: in eine Zeile passen „soll", ist der Anfang von 8 Zeichen und einem Skript.
TOKEN_BYTES = 32

#: `st_` wie *shared token*. Das Präfix ist keine Sicherheit, sondern
#: Auffindbarkeit: taucht es in einem Log oder einem Ticket auf, weiß der
#: Support sofort, worum es sich handelt — und Secret-Scanning kann greifen.
LINK_PRAEFIX = "st_"

_TOKEN_RE = re.compile(r"^st_([A-Za-z0-9_-]{43})$")

#: Voreinstellung, wenn der Aufrufer nichts angibt. 30 Tage decken den
#: Normalfall (ein Bericht, über den man in den nächsten Wochen spricht), ohne
#: dass jemand aktiv aufräumen muss.
DEFAULT_GUELTIG = timedelta(days=30)

#: Die Obergrenze. Ein Jahr ist lang genug für einen Jahresbericht und kurz
#: genug, dass ein vergessener Link irgendwann von selbst stirbt.
MAX_GUELTIG = timedelta(days=365)

#: Aufrufe je Minute und Token. Der Endpunkt ist unangemeldet erreichbar; ohne
#: Grenze ist er ein kostenloser Lastgenerator auf teure Auswertungs-Abfragen.
#: Großzügig genug für eine Seite, die nachlädt, und für ein paar Leute, die
#: gleichzeitig hineinsehen.
RATE_LIMIT_JE_MINUTE = 60


class Zustand(str, Enum):
    """Warum ein Token nicht (mehr) trägt.

    Für das Protokoll gedacht, nicht für die Antwort: die Route macht aus
    allem außer `GUELTIG` ein 404 (siehe Entscheidung 3 im Modulkopf).
    """

    GUELTIG = "gueltig"
    UNBEKANNT = "unbekannt"
    ABGELAUFEN = "abgelaufen"
    WIDERRUFEN = "widerrufen"


class TeilenLinkFehler(ValueError):
    """Ungültige Eingabe beim Erzeugen — kein Zustand eines bestehenden Links."""


@dataclass(frozen=True)
class NeuerLink:
    """Das Ergebnis von :func:`erzeugen`.

    `token` existiert genau einmal: hier. Gespeichert wird `token_hash`.
    Eine Funktion, die den Klartext aus dem Bestand zurückholt, gibt es nicht
    und soll es nicht geben — ein nachträglich anzeigbarer Token ist kein
    Geheimnis mehr.
    """

    token: str
    token_hash: str
    laeuft_ab_am: datetime


def erzeugen(*, jetzt: datetime, gueltig: timedelta = DEFAULT_GUELTIG) -> NeuerLink:
    """Einen neuen Teilen-Link erzeugen.

    ``jetzt`` wird übergeben statt hier gelesen, damit die Funktion prüfbar
    bleibt und die App EINE Zeitquelle behält (Regel: keine versteckte Uhr in
    einer Bibliothek).
    """
    laeuft_ab_am = ablauf(jetzt=jetzt, gueltig=gueltig)
    token = LINK_PRAEFIX + secrets.token_urlsafe(TOKEN_BYTES)
    return NeuerLink(token=token, token_hash=hashen(token), laeuft_ab_am=laeuft_ab_am)


def ablauf(*, jetzt: datetime, gueltig: timedelta) -> datetime:
    """Das Ablaufdatum für eine Gültigkeit ab ``jetzt`` — beim Anlegen UND beim Verlängern.

    Verlängern heißt: ein neues Ablaufdatum ab heute, mit derselben Obergrenze
    wie beim Anlegen. Eine Verlängerung, die auf das alte Datum AUFSCHLÄGT,
    machte aus zwei Klicks auf „ein Jahr" zwei Jahre — und damit die
    Obergrenze aus Regel 1 wirkungslos.
    """
    if gueltig <= timedelta(0):
        raise TeilenLinkFehler("Gueltigkeit muss positiv sein")
    if gueltig > MAX_GUELTIG:
        raise TeilenLinkFehler(f"Gueltigkeit hoechstens {MAX_GUELTIG.days} Tage")
    if jetzt.tzinfo is None:
        raise TeilenLinkFehler("jetzt muss zeitzonenbehaftet sein (UTC)")
    return jetzt + gueltig


def hashen(token: str) -> str:
    """SHA-256 als Hexadezimal. Gespeichert wird nur das."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def passt(token: str, gespeicherter_hash: str) -> bool:
    """Zeitkonstanter Vergleich.

    `hmac.compare_digest` statt `==`: ein Vergleich, der beim ersten
    abweichenden Zeichen abbricht, verrät über die Laufzeit, wie viele Zeichen
    stimmten. Bei 43 Zeichen ist das theoretisch, aber es kostet nichts.
    """
    if not wohlgeformt(token):
        return False
    return hmac.compare_digest(hashen(token), gespeicherter_hash)


def wohlgeformt(token: str) -> bool:
    """Sieht das überhaupt wie ein Token aus?

    Vorgeschaltet, damit offensichtlicher Unsinn gar nicht erst zu einer
    Datenbank-Abfrage führt — der Endpunkt ist öffentlich erreichbar.
    """
    return bool(_TOKEN_RE.match(token or ""))


def zustand(
    *,
    hash_passt: bool,
    widerrufen_am: datetime | None,
    laeuft_ab_am: datetime | None,
    jetzt: datetime,
) -> Zustand:
    """Der genaue Grund, warum ein Token trägt oder nicht.

    Die Reihenfolge ist Absicht: **Widerruf schlägt Ablauf.** Wer einen Link
    widerruft, tut das als Handlung; im Protokoll soll genau die stehen und
    nicht „war ohnehin abgelaufen".

    Ein Datensatz OHNE Ablaufdatum gilt als abgelaufen, nicht als unbegrenzt.
    So kann eine vergessene Migration oder ein `NULL` aus einem Altbestand
    keinen ewigen Zugang erzeugen — im Zweifel zu.
    """
    if not hash_passt:
        return Zustand.UNBEKANNT
    if widerrufen_am is not None:
        return Zustand.WIDERRUFEN
    if laeuft_ab_am is None or laeuft_ab_am <= jetzt:
        return Zustand.ABGELAUFEN
    return Zustand.GUELTIG


def ist_gueltig(
    *,
    hash_passt: bool,
    widerrufen_am: datetime | None,
    laeuft_ab_am: datetime | None,
    jetzt: datetime,
) -> bool:
    """Kurzform für den Normalfall in der Route."""
    return (
        zustand(
            hash_passt=hash_passt,
            widerrufen_am=widerrufen_am,
            laeuft_ab_am=laeuft_ab_am,
            jetzt=jetzt,
        )
        is Zustand.GUELTIG
    )


def verbleibend(laeuft_ab_am: datetime | None, jetzt: datetime) -> timedelta:
    """Wie lange der Link noch trägt — nie negativ.

    Für die Anzeige beim Ersteller („läuft in 12 Tagen ab"). Ein abgelaufener
    Link liefert `0`, damit die Oberfläche keine negative Dauer formatieren
    muss.
    """
    if laeuft_ab_am is None:
        return timedelta(0)
    rest = laeuft_ab_am - jetzt
    return rest if rest > timedelta(0) else timedelta(0)


# ---------------------------------------------------------------------------
# Bindung an eine Mail-Adresse (Spec-Regel 7, beschlossen 20.10.2026)
# ---------------------------------------------------------------------------
#
# Ein Link lässt sich weiterleiten. Wer einer bestimmten Person — und nur ihr —
# etwas zeigen will, bindet den Link beim Anlegen an deren Adresse: Der Inhalt
# erscheint erst, nachdem ein Code an GENAU DIESE Adresse gegangen und auf der
# Seite eingegeben ist. Danach trägt das Gerät eine Freigabe, damit niemand bei
# jedem Aufruf einen neuen Code holen muss.
#
# Drei Entscheidungen, die mehr zählen als der Code:
#
# a) **Die Adresse steht am Link, der Empfänger tippt sie nie.** Die Seite sagt
#    „Code an m…@kunde.de schicken". Gäbe es ein Eingabefeld, wäre der
#    Endpunkt ein Orakel („gehört diese Adresse dazu?") und ein Versandknopf an
#    beliebige Adressen.
# b) **Widerruf wirkt auch auf freigeschaltete Geräte.** Die Freigabe ist kein
#    eigenständiger Zugang; sie gilt nur, solange der Link gilt. Die Route
#    prüft also IMMER erst den Link und dann die Freigabe — nie umgekehrt.
# c) **Der Code ist an den Link gebunden.** Gehasht wird Code PLUS Link-Hash:
#    ein Code aus der Mail zu Link A öffnet Link B nicht, auch wenn beide an
#    dieselbe Adresse gebunden sind.

#: Stellen des Codes. Sechs Ziffern lassen sich vom Telefon abtippen; mit
#: ``CODE_VERSUCHE`` je Code ist die Trefferchance 5 : 1.000.000.
CODE_STELLEN = 6

#: Wie lange ein Code gilt. Lang genug, um die Mail auf einem zweiten Gerät zu
#: öffnen, kurz genug, dass ein liegengebliebener Code nichts mehr wert ist.
CODE_GUELTIG = timedelta(minutes=15)

#: Fehlversuche je Code. Danach ist er verbraucht und ein neuer muss her —
#: der wiederum unter ``CODE_VERSAND_JE_STUNDE`` fällt.
CODE_VERSUCHE = 5

#: Code-Mails je Link und Stunde. Verschickt wird an eine FREMDE Adresse —
#: dieselbe Lage wie „Passwort vergessen" im Rate-Limit-Kanon, dieselbe Zahl.
CODE_VERSAND_JE_STUNDE = 3

#: `sf_` wie *shared freigabe* — Auffindbarkeit im Log, wie ``LINK_PRAEFIX``.
FREIGABE_PRAEFIX = "sf_"

_FREIGABE_RE = re.compile(r"^sf_([A-Za-z0-9_-]{43})$")
_CODE_RE = re.compile(rf"^[0-9]{{{CODE_STELLEN}}}$")
_ADRESSE_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

#: Wie lange ein Gerät nach dem Code freigeschaltet bleibt — höchstens bis zum
#: Ablauf des Links (``freigabe_erzeugen``).
FREIGABE_GUELTIG = timedelta(days=30)


def adresse_normalisieren(adresse: str) -> str:
    """Die Adresse, wie sie gespeichert und verglichen wird: getrimmt, klein.

    Bewusst keine volle RFC-Prüfung — die entscheidet der Mailserver. Hier
    geht es darum, Tippfehler wie ein fehlendes ``@`` beim Anlegen abzulehnen,
    statt einen Link zu erzeugen, dessen Code nie ankommt.
    """
    wert = (adresse or "").strip().lower()
    if len(wert) > 320 or not _ADRESSE_RE.match(wert):
        raise TeilenLinkFehler("keine gueltige Mail-Adresse")
    return wert


def adresse_maskieren(adresse: str) -> str:
    """``max.muster@kunde.de`` → ``m…@kunde.de`` — für die öffentliche Seite.

    Die Seite muss sagen, WOHIN der Code geht (sonst sucht der Empfänger im
    falschen Postfach), darf die Adresse aber nicht ausschreiben: der Link
    selbst ist kein Ausweis, und wer ihn weitergeleitet bekommt, soll die
    Adresse dahinter nicht erfahren. Die Domain bleibt stehen — sie ist bei
    Firmenadressen die nützlichste Hälfte und verrät niemanden persönlich.
    """
    lokal, _, domain = adresse.partition("@")
    return f"{lokal[:1]}…@{domain}"


@dataclass(frozen=True)
class NeuerCode:
    """Ein frisch erzeugter Code. ``code`` geht in die Mail, ``code_hash`` in den Speicher."""

    code: str
    code_hash: str
    laeuft_ab_am: datetime


def code_hashen(code: str, link_hash: str) -> str:
    """SHA-256 über Link-Hash und Code — der Code gilt nur für SEINEN Link (Entscheidung c)."""
    return hashlib.sha256(f"{link_hash}:{code}".encode("utf-8")).hexdigest()


def code_erzeugen(*, link_hash: str, jetzt: datetime) -> NeuerCode:
    """Einen Code für den Link mit ``link_hash`` erzeugen.

    ``secrets.randbelow`` statt ``random``: ein vorhersagbarer Code wäre bei
    sechs Stellen in Minuten durchprobiert.
    """
    if jetzt.tzinfo is None:
        raise TeilenLinkFehler("jetzt muss zeitzonenbehaftet sein (UTC)")
    code = f"{secrets.randbelow(10**CODE_STELLEN):0{CODE_STELLEN}d}"
    return NeuerCode(code=code, code_hash=code_hashen(code, link_hash), laeuft_ab_am=jetzt + CODE_GUELTIG)


def code_wohlgeformt(code: str) -> bool:
    """Genau ``CODE_STELLEN`` Ziffern — Leerzeichen aus dem Abtippen entfernt der Aufrufer."""
    return bool(_CODE_RE.match(code or ""))


def code_passt(code: str, *, link_hash: str, gespeicherter_hash: str) -> bool:
    """Zeitkonstanter Vergleich, wie :func:`passt`."""
    if not code_wohlgeformt(code):
        return False
    return hmac.compare_digest(code_hashen(code, link_hash), gespeicherter_hash)


@dataclass(frozen=True)
class NeueFreigabe:
    """Die Freigabe eines Geräts. ``token`` geht ins Cookie, ``token_hash`` in die Tabelle."""

    token: str
    token_hash: str
    laeuft_ab_am: datetime


def freigabe_erzeugen(*, jetzt: datetime, link_laeuft_ab_am: datetime) -> NeueFreigabe:
    """Eine Gerätefreigabe nach eingegebenem Code.

    Sie endet nach ``FREIGABE_GUELTIG``, aber nie nach dem Link: eine Freigabe,
    die den Link überlebt, wäre ein Zugang ohne Ablauf durch die Hintertür
    (Regel 1). Für den Widerruf braucht es diese Grenze nicht — den prüft die
    Route ohnehin zuerst (Entscheidung b).
    """
    if jetzt.tzinfo is None:
        raise TeilenLinkFehler("jetzt muss zeitzonenbehaftet sein (UTC)")
    if link_laeuft_ab_am <= jetzt:
        raise TeilenLinkFehler("der Link ist bereits abgelaufen")
    token = FREIGABE_PRAEFIX + secrets.token_urlsafe(TOKEN_BYTES)
    return NeueFreigabe(
        token=token,
        token_hash=hashen(token),
        laeuft_ab_am=min(jetzt + FREIGABE_GUELTIG, link_laeuft_ab_am),
    )


def freigabe_wohlgeformt(token: str) -> bool:
    """Sieht der Cookie-Wert wie eine Freigabe aus? Vorgeschaltet wie :func:`wohlgeformt`."""
    return bool(_FREIGABE_RE.match(token or ""))


def freigabe_gilt(*, laeuft_ab_am: datetime | None, jetzt: datetime) -> bool:
    """Trägt eine gespeicherte Freigabe noch? Ohne Ablaufdatum: nein (im Zweifel zu)."""
    return laeuft_ab_am is not None and laeuft_ab_am > jetzt


def utc_jetzt() -> datetime:
    """Eine zeitzonenbehaftete Uhr für Aufrufer, die keine eigene haben."""
    return datetime.now(timezone.utc)
