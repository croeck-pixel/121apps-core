"""Vertragsende ohne Anmeldung: Kündigen (§312k BGB) und Widerrufen (§356a BGB).

Spec: ``docs/FLEET_VERTRAGSENDE_SPEC.md``. Hier stehen die Regeln ohne
Speicher, damit alle Apps sich gleich *entscheiden*: dasselbe Prinzip wie
:mod:`support_zugriff` und :mod:`gutschein_regeln`.

Was hier steht und was nicht
----------------------------
Hier steht: ist eine Erklärung vollständig, welche Verträge meint sie, zu
welchem Zeitpunkt endet jeder davon, läuft die Widerrufsfrist noch, wie viel
wird erstattet, darf eine Kündigung zurückgenommen werden, und wann darf die
Zeile weg. Nicht hier steht die Speicherung (``contract_notices`` in der App),
der Zahlungsanbieter (Stripe ruft die App) und der Mailversand.

Die Entscheidungen, die mehr zählen als der Code
------------------------------------------------
1. **Das Formular verrät nicht, wer Kunde ist.** Die Antwort auf das Absenden
   ist für jede Eingabe dieselbe — Beleg der Erklärung, wie sie abgegeben wurde,
   nie „Vertrag gefunden“. Was gefunden wurde, steht nur in der Mail an die
   angegebene Adresse. Deshalb fragt das Formular nach dem Umfang
   (:class:`Umfang`: „mein persönliches Abo“ / „Abo eines Accounts, dessen
   Inhaber ich bin“ / „alle“) und nie nach einer Auswahl aus einer Liste.
2. **Zugeordnet wird über die E-Mail-Adresse, nie über die Rechnungsnummer
   allein.** Eine Rechnungsnummer lässt sich raten oder steht auf einem
   weitergeleiteten Beleg. Passt nur sie, wird nichts automatisch beendet —
   die Erklärung geht an den Support (:attr:`Pruefgrund.INVOICE_ONLY`).
3. **Eine ordentliche Kündigung endet ohne Handgriff** — immer an einer
   Periodengrenze: frühestens zum Ende des laufenden Abrechnungszeitraums,
   bei einem späteren Wunschtag zum Ende des Zeitraums, in den er fällt
   (:attr:`Hinweis.ENDS_AT_PERIOD_END`). Mitten in einem bezahlten Zeitraum
   zu enden, nähme dem Kunden, wofür er bezahlt hat. Eine außerordentliche
   endet genauso automatisch; nur die Frage nach einem FRÜHEREN Ende und
   einer Erstattung geht an einen Menschen.
4. **Ein Widerruf in der Frist beendet sofort und erstattet** — ganz, solange
   der Kunde nicht ausdrücklich verlangt hat, dass die Leistung vor Ablauf der
   Frist beginnt (§357a Abs. 2); dann anteilig. Ein Widerruf NACH der Frist
   ist keine Sackgasse: er wird als ordentliche Kündigung zum frühestmöglichen
   Zeitpunkt umgesetzt (:attr:`Hinweis.WITHDRAWAL_LATE`), und die Mail sagt es.
   Von selbst erstattet wird nur, wenn die Erklärung aus einer Sitzung des
   Vertragspartners kommt (Entscheidung 8); sonst gibt ein Mensch die
   Erstattung frei.
5. **Die Widerrufsfrist rechnet zugunsten des Kunden.** Ohne Belehrung höchstens
   zwölf Monate und 14 Tage (§356 Abs. 3). Das Fristende fällt nie auf einen
   Samstag, Sonntag oder bundesweiten Feiertag (§193 BGB) — landesweite
   Feiertage verlängern hier nicht, bundesweite schon; im Zweifel länger.
6. **Eine Kündigung lässt sich zurücknehmen, bis sie wirkt.** Ein Widerruf ist
   nicht per Link rücknehmbar (der Vertrag ist beendet).
7. **Fehler sind Codes** (Regel #23). Den Satz baut die App in der Sprache der
   Person.
8. **Eine Adresse einzutragen ist kein Nachweis.** Das Formular kennt keine
   Anmeldung, also kann jeder jede Adresse eintragen. Umgesetzt wird eine
   Erklärung deshalb erst, wenn feststeht, dass sie vom Vertragspartner kommt
   (:class:`Nachweis`): aus einer Sitzung, deren bestätigte Adresse zum Vertrag
   gehört — oder nach dem Klick auf den Link in der Mail an die Adresse, unter
   der der Vertrag geführt wird. Bis dahin steht der Plan in
   :attr:`Entscheidung.vorgesehen`, und :attr:`Entscheidung.schritte` ist für
   diese Verträge leer: Eine App, die nur die Schritte ausführt, beendet nichts.
   Die Rücknahme danach (Entscheidung 6) ersetzt das nicht — sie verlangt, dass
   der Inhaber eine Mail rechtzeitig liest, und beim Widerruf gibt es sie nicht.
9. **Der Eingang wahrt die Frist, nicht die Bestätigung.** Geplant wird beim
   Eingang (:func:`entscheide`), umgesetzt wird der Plan
   (:func:`nach_bestaetigung`). Wer am letzten Tag widerruft und zwei Tage
   später bestätigt, hat fristgerecht widerrufen; wer vor der Verlängerung
   kündigt und danach bestätigt, hat zum alten Periodenende gekündigt — was
   seither berechnet wurde, prüft ein Mensch
   (:attr:`Pruefgrund.RENEWED_SINCE_RECEIPT`). Bestätigt niemand, verfällt die
   Erklärung nicht: Sie ist zugegangen und geht nach
   :data:`BESTAETIGUNGSFRIST` an einen Menschen
   (:attr:`Pruefgrund.NOT_CONFIRMED`).
10. **Was ein Fremder eingetippt hat, steht in keiner Mail an eine Adresse,
    die er gewählt hat.** Name, Grund und Rechnungsnummer erscheinen erst nach
    einem Nachweis (:func:`mail_zeigt_freitext`). Die Eingangsbestätigung
    nennt Art, Umfang, Eingang und Kennung; ohne zugeordneten Vertrag auch
    keinen Link. Sonst verschickt das Formular fremden Text unter dem Absender
    der App an beliebige Postfächer.

Nur stdlib. Kein SQLAlchemy, kein FastAPI, keine App-Importe.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from enum import Enum
from zoneinfo import ZoneInfo

__all__ = [
    "AUDIT_AKTIONEN",
    "BERLIN",
    "BESTAETIGUNGSFRIST",
    "GRUND_MAX",
    "MAIL_VORLAGEN",
    "NAME_MAX",
    "RECHNUNGSNUMMER_MAX",
    "WIDERRUFSFRIST_TAGE",
    "WIEDERHOLUNG_FENSTER",
    "Art",
    "Entscheidung",
    "Fehler",
    "Hinweis",
    "Massnahme",
    "Nachweis",
    "Pruefgrund",
    "Schritt",
    "Status",
    "Umfang",
    "Vertrag",
    "Zeitpunkt",
    "Zuordnung",
    "bestaetigung_gueltig_bis",
    "darf_bestaetigen",
    "darf_zuruecknehmen",
    "ende_des_tages",
    "entscheide",
    "erstattung_cent",
    "ist_honigtopf",
    "loeschbar_ab",
    "mail_zeigt_freitext",
    "nach_bestaetigung",
    "periodenende_ab",
    "normalisiere_email",
    "ohne_bestaetigung",
    "ordne_zu",
    "pruefe_erklaerung",
    "widerrufsfrist_ende",
    "wiederholungs_schluessel",
    "zuruecknahme_gueltig_bis",
]

#: Fristen nach deutschem Recht rechnen in deutschen Kalendertagen, nicht in UTC.
BERLIN = ZoneInfo("Europe/Berlin")

#: §355 Abs. 2 BGB.
WIDERRUFSFRIST_TAGE = 14

#: §356 Abs. 3 S. 2 BGB: ohne Belehrung erlischt das Widerrufsrecht spätestens
#: zwölf Monate und 14 Tage nach Vertragsschluss.
_HOECHSTFRIST_MONATE = 12

#: Längen, die die Oberfläche als ``maxLength`` setzt und das Backend prüft.
NAME_MAX = 200
GRUND_MAX = 2000
RECHNUNGSNUMMER_MAX = 64

#: Dieselbe Erklärung (Adresse + Art + Umfang) innerhalb dieses Fensters ist
#: ein Doppelklick oder ein Neuladen, keine zweite Erklärung: gleicher Beleg,
#: keine zweite Mail.
WIEDERHOLUNG_FENSTER = timedelta(minutes=10)

#: So lange trägt der Link, mit dem eine Erklärung ohne Sitzung bestätigt wird.
#: Lang genug, um eine Mail auch nach einem Wochenende zu lesen; kurz genug,
#: dass dazwischen höchstens eine Verlängerung liegt. Danach entscheidet ein
#: Mensch (:attr:`Pruefgrund.NOT_CONFIRMED`) — verfallen kann die Erklärung
#: nicht, sie ist zugegangen.
BESTAETIGUNGSFRIST = timedelta(days=7)

#: Regelverjährung (§195, §199 BGB): drei Jahre ab Ende des Jahres, in dem die
#: Erklärung einging. So lange ist sie Beweismittel — danach darf sie weg.
_AUFBEWAHRUNG_JAHRE = 3

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class Art(str, Enum):
    """Was erklärt wird. §312k Abs. 3 Nr. 1 verlangt die Art der Kündigung."""

    ORDINARY = "ordinary"  # ordentliche Kündigung
    EXTRAORDINARY = "extraordinary"  # außerordentliche Kündigung, mit Grund
    WITHDRAWAL = "withdrawal"  # Widerruf (§356a)


class Umfang(str, Enum):
    """Welcher Vertrag gemeint ist — ohne eine Kundenliste zu zeigen."""

    PERSONAL = "personal"  # mein persönliches Abo
    ACCOUNT = "account"  # Abo eines Accounts, dessen Inhaber ich bin
    ALL = "all"  # alle meine Verträge


class Zeitpunkt(str, Enum):
    """§312k Abs. 3 Nr. 4: wann der Vertrag enden soll. Fehlt die Angabe,
    gilt der frühestmögliche Zeitpunkt (§312k Abs. 4 S. 2)."""

    EARLIEST = "earliest"
    DATE = "date"


class Status(str, Enum):
    """Die Zustände einer Zeile in ``contract_notices``."""

    RECEIVED = "received"  # gespeichert, Verarbeitung steht aus
    #: Zugeordnet, aber ohne Nachweis: der Link in der Mail ist nicht betätigt.
    AWAITING_CONFIRMATION = "awaiting_confirmation"
    APPLIED = "applied"  # automatisch umgesetzt, nichts offen
    REVIEW = "review"  # umgesetzt, soweit es geht — Rest liegt beim Support
    UNMATCHED = "unmatched"  # kein Vertrag unter dieser Adresse, an Support
    REVOKED = "revoked"  # vom Kunden über den Link zurückgenommen


class Massnahme(str, Enum):
    """Was mit EINEM Vertrag geschieht."""

    END_AT = "end_at"  # endet zum Zeitpunkt ``zum`` (Stripe: cancel_at)
    END_NOW_REFUND = "end_now_refund"  # endet sofort, Erstattung
    #: Endet sofort; die App erstattet NICHTS von selbst. Was zurückzuzahlen
    #: ist, steht in den Prüfgründen und liegt bei einem Menschen.
    END_NOW = "end_now"
    ALREADY_ENDING = "already_ending"  # endet ohnehin zu oder vor ``zum``


class Nachweis(str, Enum):
    """Woher die App weiß, dass die Erklärung vom Vertragspartner kommt.

    Die App speichert den Wert an der Erklärung (``proof``). Eine eingetippte
    Adresse ist keiner davon.
    """

    NONE = "none"  # nur die behauptete Adresse
    #: Angemeldet, und eine BESTÄTIGTE Adresse des Kontos gehört zum Vertrag.
    SESSION = "session"
    #: Klick auf den Link in der Mail an die Adresse, unter der der Vertrag läuft.
    LINK = "link"


class Pruefgrund(str, Enum):
    """Warum ein Mensch draufschauen muss. Beendet wird trotzdem, was geht."""

    EARLIER_END_REQUESTED = "earlier_end_requested"  # außerordentlich
    INVOICE_ONLY = "invoice_only"  # nur die Rechnungsnummer passt
    NO_CONTRACT = "no_contract"  # nichts gefunden
    #: Widerruf in der Frist, bestätigt per Link: beendet ist, erstattet wird
    #: erst nach Freigabe (Betrag: :func:`erstattung_cent`).
    REFUND_WITHOUT_SESSION = "refund_without_session"
    #: Zwischen Eingang und Bestätigung lag das geplante Ende: beendet ist,
    #: was seit dem geplanten Ende berechnet wurde, gehört zurück.
    RENEWED_SINCE_RECEIPT = "renewed_since_receipt"
    #: Niemand hat den Link betätigt. Die Erklärung ist trotzdem zugegangen.
    NOT_CONFIRMED = "not_confirmed"


class Hinweis(str, Enum):
    """Was die Bestätigungsmail zusätzlich sagen muss."""

    WITHDRAWAL_LATE = "withdrawal_late"  # Frist vorbei → als Kündigung umgesetzt
    DATE_BEFORE_EARLIEST = "date_before_earliest"  # Wunschtag zu früh → frühestmöglich
    ENDS_AT_PERIOD_END = "ends_at_period_end"  # Wunschtag mitten im Zeitraum → dessen Ende


class Fehler(str, Enum):
    """Maschinencodes. Die App übersetzt sie als ``errors.contract_notice.<code>``."""

    NAME_REQUIRED = "name_required"  # 422
    EMAIL_INVALID = "email_invalid"  # 422
    REASON_REQUIRED = "reason_required"  # 422, außerordentlich ohne Grund
    DATE_REQUIRED = "date_required"  # 422, „zum Datum“ ohne Datum
    DATE_IN_PAST = "date_in_past"  # 422
    TOO_LONG = "too_long"  # 422
    INVALID_CHARACTERS = "invalid_characters"  # 422, Steuerzeichen im Freitext
    NOTICE_NOT_FOUND = "notice_not_found"  # 404, Rücknahme-Link unbekannt
    NOT_REVOCABLE = "not_revocable"  # 409, Widerruf oder schon zurückgenommen
    ALREADY_EFFECTIVE = "already_effective"  # 409, Vertrag ist schon beendet
    NOT_CONFIRMABLE = "not_confirmable"  # 409, wartet nicht (mehr) auf Bestätigung
    CONFIRMATION_EXPIRED = "confirmation_expired"  # 410, Link abgelaufen → Handprüfung


#: Audit-Aktionen (FLEET_ADMIN_SPEC §4.1, ``<bereich>.<verb>``).
AUDIT_AKTIONEN: frozenset[str] = frozenset(
    {
        "contract_notice.receive",
        "contract_notice.confirm",
        "contract_notice.apply",
        "contract_notice.review",
        "contract_notice.revoke",
        "contract_notice.refund",
    }
)

#: Mail-Vorlagen, die jede App in allen ihren Sprachen führt.
MAIL_VORLAGEN: frozenset[str] = frozenset(
    {
        #: Eingang, sofort, an die angegebene Adresse — ohne Freitext; mit
        #: Bestätigungslink, wenn ein Vertrag ohne Nachweis zugeordnet wurde.
        "contract_notice_receipt",
        #: Umsetzung, erst nach einem Nachweis: Inhalt, Vertragsende, Rücknahme.
        "contract_notice_confirmation",
        "contract_notice_support",  # an den Support bei REVIEW/UNMATCHED
    }
)


# --- Eingabe ---------------------------------------------------------------


def normalisiere_email(email: str | None) -> str:
    """Kleinschreibung, ohne Rand. Für Vergleich UND Speicherung."""
    return (email or "").strip().lower()


def ist_honigtopf(wert: str | None) -> bool:
    """Das unsichtbare Feld ist gefüllt → ein Programm, kein Mensch.

    Die App antwortet trotzdem mit demselben Beleg (Entscheidung 1 gilt auch
    für Programme) und verarbeitet nichts.
    """
    return bool(wert and wert.strip())


def pruefe_erklaerung(
    *,
    art: Art,
    name: str | None,
    email: str | None,
    zeitpunkt: Zeitpunkt,
    wunschdatum: date | None,
    grund: str | None,
    rechnungsnummer: str | None,
    heute: date,
) -> list[Fehler]:
    """Alle Fehler auf einmal — ein Formular, das nur den ersten nennt, schickt
    die Person dreimal zurück. ``heute`` ist das Datum in Berlin."""
    fehler: list[Fehler] = []
    name_s = (name or "").strip()
    if not name_s:
        fehler.append(Fehler.NAME_REQUIRED)
    if not _EMAIL.match(normalisiere_email(email)):
        fehler.append(Fehler.EMAIL_INVALID)
    if art is Art.EXTRAORDINARY and not (grund or "").strip():
        fehler.append(Fehler.REASON_REQUIRED)
    # Ein Widerruf wirkt sofort; ein Wunschtermin dort wäre bedeutungslos.
    if art is not Art.WITHDRAWAL and zeitpunkt is Zeitpunkt.DATE:
        if wunschdatum is None:
            fehler.append(Fehler.DATE_REQUIRED)
        elif wunschdatum < heute:
            fehler.append(Fehler.DATE_IN_PAST)
    if (
        len(name_s) > NAME_MAX
        or len((grund or "").strip()) > GRUND_MAX
        or len((rechnungsnummer or "").strip()) > RECHNUNGSNUMMER_MAX
    ):
        fehler.append(Fehler.TOO_LONG)
    if (
        _steuerzeichen(name_s)
        or _steuerzeichen((rechnungsnummer or "").strip())
        or _steuerzeichen((grund or "").strip(), erlaubt="\n\r\t")
    ):
        fehler.append(Fehler.INVALID_CHARACTERS)
    return fehler


#: Hält Emoji-Folgen zusammen und steht in Namen mancher Schriften.
_VERBINDER = "\u200c\u200d"


def _steuerzeichen(text: str, *, erlaubt: str = "") -> bool:
    """Steuer-, Format- und Privatzeichen (Unicode-Kategorie C*).

    Darunter die Richtungswechsel, mit denen sich ein Text anders anzeigen
    lässt, als er gespeichert ist — in einer Verwaltungsliste oder einer Mail
    an den Support liest dann ein Mensch etwas anderes, als dasteht.
    """
    erlaubt += _VERBINDER
    return any(unicodedata.category(z).startswith("C") and z not in erlaubt for z in text)


def wiederholungs_schluessel(email: str, art: Art, umfang: Umfang) -> str:
    """Womit die App prüft, ob dieselbe Erklärung gerade schon einging."""
    return f"{normalisiere_email(email)}|{art.value}|{umfang.value}"


# --- Zuordnung -------------------------------------------------------------


@dataclass(frozen=True)
class Vertrag:
    """Was die App über einen laufenden Vertrag weiß.

    ``emails`` sind ALLE Adressen, unter denen der Vertrag erkannt wird:
    Anmeldeadresse des Kontos, Rechnungsadresse beim Zahlungsanbieter, beim
    Account die Adresse des Inhabers — normalisiert.
    """

    id: str
    umfang: Umfang  # PERSONAL oder ACCOUNT, nie ALL
    emails: frozenset[str]
    rechnungsnummern: frozenset[str]
    abgeschlossen_am: datetime
    laufzeitende: datetime  # Ende des laufenden Abrechnungszeitraums
    #: Länge eines Abrechnungszeitraums in Monaten (1 = monatlich, 12 = jährlich).
    intervall_monate: int
    endet_am: datetime | None = None  # bereits geplantes Ende
    belehrt_am: datetime | None = None  # Widerrufsbelehrung erteilt
    #: Hat der Kunde ausdrücklich verlangt, dass die Leistung vor Ablauf der
    #: Widerrufsfrist beginnt, und wurde er über den Wertersatz belehrt? Nur
    #: dann wird anteilig erstattet (§357a Abs. 2).
    leistungsbeginn_verlangt: bool = False

    def __post_init__(self) -> None:
        if self.umfang is Umfang.ALL:
            raise ValueError("Ein Vertrag ist persönlich oder ein Account, nie beides.")
        if self.intervall_monate < 1:
            raise ValueError("intervall_monate muss mindestens 1 sein.")
        for feld in ("abgeschlossen_am", "laufzeitende", "endet_am", "belehrt_am"):
            wert = getattr(self, feld)
            if wert is not None and wert.tzinfo is None:
                raise ValueError(f"{feld} braucht eine Zeitzone.")


@dataclass(frozen=True)
class Zuordnung:
    """Welche Verträge eine Erklärung meint."""

    #: Adresse passt und Umfang passt — diese werden automatisch beendet.
    vertraege: tuple[Vertrag, ...]
    #: Nur die Rechnungsnummer passt — NICHT automatisch (Entscheidung 2).
    nur_rechnung: tuple[Vertrag, ...]


def ordne_zu(
    *,
    email: str,
    umfang: Umfang,
    rechnungsnummer: str | None,
    kandidaten: list[Vertrag] | tuple[Vertrag, ...],
) -> Zuordnung:
    """Die App gibt alle Verträge herein, die über Adresse ODER Rechnungsnummer
    in Frage kommen; hier wird entschieden, welche gemeint sind.

    Die Rechnungsnummer ENGT NICHT EIN: wer „alle“ wählt und eine Nummer
    angibt, meint trotzdem alle. Sie hilft nur, wenn die Adresse nichts findet.
    """
    adresse = normalisiere_email(email)
    passend = tuple(
        v
        for v in kandidaten
        if adresse in v.emails and (umfang is Umfang.ALL or v.umfang is umfang)
    )
    if passend:
        return Zuordnung(vertraege=passend, nur_rechnung=())
    nummer = (rechnungsnummer or "").strip()
    if not nummer:
        return Zuordnung(vertraege=(), nur_rechnung=())
    return Zuordnung(
        vertraege=(),
        nur_rechnung=tuple(v for v in kandidaten if nummer in v.rechnungsnummern),
    )


# --- Fristen ---------------------------------------------------------------


def ende_des_tages(tag: date) -> datetime:
    """„Zum 31.10.“ heißt: bis 31.10. 24:00 Berliner Zeit."""
    return datetime.combine(tag + timedelta(days=1), time(0, 0), tzinfo=BERLIN)


def _ostersonntag(jahr: int) -> date:
    # Gaußsche Osterformel in der Fassung von Meeus/Jones/Butcher.
    a = jahr % 19
    b, c = divmod(jahr, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l_ = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l_) // 451
    monat, tag = divmod(h + l_ - 7 * m + 114, 31)
    return date(jahr, monat, tag + 1)


def _bundesweite_feiertage(jahr: int) -> set[date]:
    ostern = _ostersonntag(jahr)
    return {
        date(jahr, 1, 1),
        ostern - timedelta(days=2),  # Karfreitag
        ostern + timedelta(days=1),  # Ostermontag
        date(jahr, 5, 1),
        ostern + timedelta(days=39),  # Christi Himmelfahrt
        ostern + timedelta(days=50),  # Pfingstmontag
        date(jahr, 10, 3),
        date(jahr, 12, 25),
        date(jahr, 12, 26),
    }


def _werktag_ab(tag: date) -> date:
    """§193 BGB: fällt das Fristende auf Samstag, Sonntag oder Feiertag, tritt
    der nächste Werktag an seine Stelle."""
    while tag.weekday() >= 5 or tag in _bundesweite_feiertage(tag.year):
        tag += timedelta(days=1)
    return tag


def _plus_monate(tag: date, monate: int) -> date:
    jahr, monat = divmod(tag.month - 1 + monate, 12)
    jahr += tag.year
    monat += 1
    # §188 Abs. 3: fehlt der Tag im Zielmonat, gilt der letzte des Monats.
    for t in (tag.day, 30, 29, 28):
        try:
            return date(jahr, monat, t)
        except ValueError:
            continue
    raise AssertionError("unerreichbar")


def widerrufsfrist_ende(abgeschlossen_am: datetime, belehrt_am: datetime | None) -> datetime:
    """Bis wann ein Widerruf fristgerecht ist (Zeitpunkt, exklusiv).

    Die Frist beginnt mit dem Vertragsschluss, nicht aber vor der Belehrung
    (§356 Abs. 3 S. 1); der Tag des Ereignisses zählt nicht mit (§187 Abs. 1).
    Ohne Belehrung — oder mit einer, die zu spät kam — ist nach zwölf Monaten
    und 14 Tagen Schluss (§356 Abs. 3 S. 2).
    """
    start = abgeschlossen_am.astimezone(BERLIN).date()
    hoechstens = _plus_monate(start, _HOECHSTFRIST_MONATE) + timedelta(days=WIDERRUFSFRIST_TAGE)
    if belehrt_am is None:
        letzter = hoechstens
    else:
        beginn = max(abgeschlossen_am, belehrt_am).astimezone(BERLIN).date()
        letzter = min(beginn + timedelta(days=WIDERRUFSFRIST_TAGE), hoechstens)
    return ende_des_tages(_werktag_ab(letzter))


def erstattung_cent(
    *,
    gezahlt_cent: int,
    leistungsbeginn_verlangt: bool,
    genutzt: timedelta,
    laufzeit: timedelta,
) -> int:
    """Wie viel ein Widerruf in der Frist zurückzahlt.

    Ohne ausdrückliches Verlangen des Leistungsbeginns (samt Belehrung über den
    Wertersatz) alles. Sonst der Gesamtpreis abzüglich des Anteils der schon
    erbrachten Zeit (§357a Abs. 2 S. 4) — gerundet zugunsten des Kunden.
    """
    if gezahlt_cent < 0:
        raise ValueError("gezahlt_cent darf nicht negativ sein.")
    if not leistungsbeginn_verlangt:
        return gezahlt_cent
    gesamt = laufzeit.total_seconds()
    if gesamt <= 0:
        raise ValueError("laufzeit muss positiv sein.")
    anteil = min(max(genutzt.total_seconds(), 0.0), gesamt)
    wertersatz = int(gezahlt_cent * anteil // gesamt)  # abrunden = Kunde vorn
    return gezahlt_cent - wertersatz


def periodenende_ab(vertrag: Vertrag, fruehestens: datetime) -> datetime:
    """Die erste Periodengrenze des Vertrags an oder nach ``fruehestens``.

    Gezählt wird vom laufenden Periodenende in ganzen Zeiträumen, Uhrzeit wie
    dort. Ein Anker am 31. landet in kürzeren Monaten auf dem letzten Tag
    (so rechnet auch Stripe).
    """
    ende = vertrag.laufzeitende
    n = 0
    while ende < fruehestens:
        n += 1
        anker = vertrag.laufzeitende
        tag = _plus_monate(anker.date(), n * vertrag.intervall_monate)
        ende = anker.replace(year=tag.year, month=tag.month, day=tag.day)
    return ende


# --- Entscheidung ----------------------------------------------------------


@dataclass(frozen=True)
class Schritt:
    """Was mit einem Vertrag geschieht."""

    vertrag_id: str
    massnahme: Massnahme
    #: Ende des Vertrags. Bei ``END_NOW_REFUND`` der Eingang der Erklärung.
    zum: datetime


@dataclass(frozen=True)
class Entscheidung:
    """Was die App umsetzt. ``status`` ist der Zustand NACH erfolgreicher
    Umsetzung; scheitert der Zahlungsanbieter, setzt die App ``REVIEW``."""

    status: Status
    #: Was die App JETZT umsetzt. Nur Verträge mit Nachweis.
    schritte: tuple[Schritt, ...]
    pruefgruende: tuple[Pruefgrund, ...]
    hinweise: tuple[Hinweis, ...]
    #: Der Plan für Verträge ohne Nachweis: speichern, in der
    #: Eingangsbestätigung nennen, NICHT umsetzen. Nach dem Klick auf den Link
    #: geht er an :func:`nach_bestaetigung`.
    vorgesehen: tuple[Schritt, ...] = ()
    #: Der Nachweis, auf dem ``schritte`` beruhen (``NONE``: es gibt keinen —
    #: nichts zugeordnet, oder mindestens ein Vertrag wartet auf den Link).
    nachweis: Nachweis = Nachweis.NONE


def entscheide(
    *,
    art: Art,
    zeitpunkt: Zeitpunkt,
    wunschdatum: date | None,
    zuordnung: Zuordnung,
    eingang: datetime,
    sitzung_adressen: Iterable[str] = (),
) -> Entscheidung:
    """Die ganze Entscheidung für eine Erklärung — beim Eingang.

    ``sitzung_adressen`` sind die BESTÄTIGTEN Adressen des angemeldeten Kontos,
    leer ohne Anmeldung. Die Adresse aus dem Formular gehört nicht hinein, und
    die Adresse eines Kontos, das sie nie bestätigt hat, auch nicht: Ein Konto
    auf eine fremde Adresse anzulegen kostet nichts.

    Ein Vertrag, zu dem keine dieser Adressen gehört, wird geplant und nicht
    umgesetzt (Entscheidung 8): Er steht in ``vorgesehen``, der Zustand ist
    ``AWAITING_CONFIRMATION``. Die Vorgabe ist deshalb die sichere — wer den
    Parameter vergisst, beendet nichts.
    """
    if eingang.tzinfo is None:
        raise ValueError("eingang braucht eine Zeitzone.")
    if isinstance(sitzung_adressen, str):
        raise TypeError("sitzung_adressen ist eine Menge von Adressen, keine einzelne.")
    belegt = {normalisiere_email(a) for a in sitzung_adressen} - {""}

    if not zuordnung.vertraege:
        if zuordnung.nur_rechnung:
            return Entscheidung(Status.REVIEW, (), (Pruefgrund.INVOICE_ONLY,), ())
        return Entscheidung(Status.UNMATCHED, (), (Pruefgrund.NO_CONTRACT,), ())

    schritte: list[Schritt] = []
    vorgesehen: list[Schritt] = []
    hinweise: set[Hinweis] = set()
    for v in zuordnung.vertraege:
        # Nachweis je Vertrag: Wer als Inhaber des einen angemeldet ist, hat
        # für den anderen (fremde Rechnungsadresse, anderer Account) nichts belegt.
        ziel_liste = schritte if belegt & v.emails else vorgesehen
        if art is Art.WITHDRAWAL:
            if eingang < widerrufsfrist_ende(v.abgeschlossen_am, v.belehrt_am):
                ziel_liste.append(Schritt(v.id, Massnahme.END_NOW_REFUND, eingang))
                continue
            # Entscheidung 4: zu spät widerrufen heißt ordentlich gekündigt.
            hinweise.add(Hinweis.WITHDRAWAL_LATE)
            ziel = v.laufzeitende
        else:
            ziel = v.laufzeitende
            if zeitpunkt is Zeitpunkt.DATE and wunschdatum is not None:
                gewuenscht = ende_des_tages(wunschdatum)
                if gewuenscht < v.laufzeitende:
                    hinweise.add(Hinweis.DATE_BEFORE_EARLIEST)
                else:
                    ziel = periodenende_ab(v, gewuenscht)
                    if ziel != gewuenscht:
                        hinweise.add(Hinweis.ENDS_AT_PERIOD_END)
        if v.endet_am is not None and v.endet_am <= ziel:
            ziel_liste.append(Schritt(v.id, Massnahme.ALREADY_ENDING, v.endet_am))
        else:
            ziel_liste.append(Schritt(v.id, Massnahme.END_AT, ziel))

    pruefgruende: tuple[Pruefgrund, ...] = ()
    if art is Art.EXTRAORDINARY:
        pruefgruende = (Pruefgrund.EARLIER_END_REQUESTED,)
    if vorgesehen:
        status = Status.AWAITING_CONFIRMATION
    else:
        status = Status.REVIEW if pruefgruende else Status.APPLIED
    return Entscheidung(
        status=status,
        schritte=tuple(schritte),
        pruefgruende=pruefgruende,
        hinweise=tuple(sorted(hinweise, key=lambda h: h.value)),
        vorgesehen=tuple(vorgesehen),
        nachweis=Nachweis.NONE if vorgesehen else Nachweis.SESSION,
    )


# --- Bestätigen ------------------------------------------------------------


def bestaetigung_gueltig_bis(eingang: datetime) -> datetime:
    """Bis wann der Link aus der Eingangsbestätigung trägt (exklusiv)."""
    return eingang + BESTAETIGUNGSFRIST


def darf_bestaetigen(*, status: Status, gueltig_bis: datetime, jetzt: datetime) -> Fehler | None:
    """``None`` heißt: bestätigen erlaubt.

    Der Link ändert erst auf einen Klick IN der Seite etwas — Mailprogramme
    rufen Links vorab ab, ein GET darf nichts umsetzen.
    """
    if status is not Status.AWAITING_CONFIRMATION:
        return Fehler.NOT_CONFIRMABLE
    if jetzt >= gueltig_bis:
        return Fehler.CONFIRMATION_EXPIRED
    return None


def nach_bestaetigung(
    *,
    art: Art,
    vorgesehen: Iterable[Schritt],
    vertraege: Collection[Vertrag],
    jetzt: datetime,
) -> Entscheidung:
    """Der Plan vom Eingang wird umgesetzt — die Person hat den Link betätigt.

    ``vorgesehen`` ist :attr:`Entscheidung.vorgesehen`, so wie es beim Eingang
    gespeichert wurde; ``vertraege`` sind die HEUTE laufenden Verträge der
    Erklärung. Neu gerechnet wird nichts: Fristen und Vertragsende stehen seit
    dem Eingang fest (Entscheidung 9).

    Erstattet wird auf diesem Weg nie von selbst. Wo Geld zurückgehört, endet
    der Vertrag (:attr:`Massnahme.END_NOW`), und ein Prüfgrund sagt dem
    Support, was zu erstatten ist.
    """
    if jetzt.tzinfo is None:
        raise ValueError("jetzt braucht eine Zeitzone.")
    laufend = {v.id: v for v in vertraege}
    schritte: list[Schritt] = []
    gruende: set[Pruefgrund] = set()
    for plan in vorgesehen:
        v = laufend.get(plan.vertrag_id)
        if v is None:
            continue  # inzwischen beendet — nichts mehr zu tun
        if plan.massnahme in (Massnahme.END_NOW_REFUND, Massnahme.END_NOW):
            schritte.append(Schritt(v.id, Massnahme.END_NOW, plan.zum))
            gruende.add(Pruefgrund.REFUND_WITHOUT_SESSION)
        elif plan.zum <= jetzt:
            # Das geplante Ende lag zwischen Eingang und Bestätigung. Der
            # Vertrag hätte dort geendet; was seither berechnet wurde, prüft
            # ein Mensch.
            schritte.append(Schritt(v.id, Massnahme.END_NOW, plan.zum))
            gruende.add(Pruefgrund.RENEWED_SINCE_RECEIPT)
        elif v.endet_am is not None and v.endet_am <= plan.zum:
            schritte.append(Schritt(v.id, Massnahme.ALREADY_ENDING, v.endet_am))
        else:
            schritte.append(Schritt(v.id, Massnahme.END_AT, plan.zum))
    if art is Art.EXTRAORDINARY:
        gruende.add(Pruefgrund.EARLIER_END_REQUESTED)
    return Entscheidung(
        status=Status.REVIEW if gruende else Status.APPLIED,
        schritte=tuple(schritte),
        pruefgruende=tuple(sorted(gruende, key=lambda g: g.value)),
        hinweise=(),
        nachweis=Nachweis.LINK,
    )


def ohne_bestaetigung(*, status: Status, gueltig_bis: datetime, jetzt: datetime) -> Entscheidung | None:
    """Für den Aufräumlauf: Was geschieht mit einer Erklärung, deren Link
    niemand betätigt hat? ``None``, solange sie noch warten darf.

    Sie geht an einen Menschen. Sie zu löschen wäre der einfachste Weg, eine
    zugegangene Kündigung zu übergehen; sie umzusetzen hieße, eine Erklärung
    ohne Nachweis auszuführen.
    """
    if status is not Status.AWAITING_CONFIRMATION or jetzt < gueltig_bis:
        return None
    return Entscheidung(Status.REVIEW, (), (Pruefgrund.NOT_CONFIRMED,), ())


def mail_zeigt_freitext(nachweis: Nachweis) -> bool:
    """Ob Name, Grund und Rechnungsnummer in einer Mail an die ANGEGEBENE
    Adresse stehen dürfen (Entscheidung 10).

    Die Mail an den Support zeigt sie immer — als Text, nie als Link.
    """
    return nachweis is not Nachweis.NONE


# --- Zurücknehmen und Aufbewahren -----------------------------------------


def zuruecknahme_gueltig_bis(*, wirksam_zum: datetime | None, eingang: datetime) -> datetime:
    """Bis wann der Rücknahme-Link in der Bestätigung trägt: bis der Vertrag
    endet; ohne Vertrag (UNMATCHED) 30 Tage — lange genug, um die Mail zu lesen."""
    return wirksam_zum if wirksam_zum is not None else eingang + timedelta(days=30)


def darf_zuruecknehmen(
    *,
    art: Art,
    status: Status,
    wirksam_zum: datetime | None,
    jetzt: datetime,
) -> Fehler | None:
    """``None`` heißt: zurücknehmen erlaubt.

    Zurücknehmen lässt sich nur, was umgesetzt ist. Eine Erklärung, die noch
    auf ihre Bestätigung wartet, hat nichts beendet — wer sie nicht will,
    betätigt den Link einfach nicht.
    """
    if art is Art.WITHDRAWAL or status in (Status.REVOKED, Status.AWAITING_CONFIRMATION):
        return Fehler.NOT_REVOCABLE
    if wirksam_zum is not None and jetzt >= wirksam_zum:
        return Fehler.ALREADY_EFFECTIVE
    return None


def loeschbar_ab(eingang: datetime) -> datetime:
    """Ab wann eine Erklärung gelöscht werden darf (und soll)."""
    jahr = eingang.astimezone(BERLIN).year + _AUFBEWAHRUNG_JAHRE + 1
    return datetime(jahr, 1, 1, tzinfo=BERLIN)
