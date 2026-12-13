"""Wie oft darf dieselbe Herkunft einen Auth-Endpunkt aufrufen?

Flottenweit identische Regel.

Warum es die Regel überhaupt braucht
------------------------------------
Auth-Endpunkte sind die billigste Angriffsfläche einer App, und drei der
Angriffe brauchen keinerlei Zugangsdaten:

* **Brute-Force** gegen ``/login`` — durchprobieren, bis ein Passwort passt.
* **Konto-Aufzählung** gegen ``/register`` und ``/forgot-password`` — wer
  unterschiedliche Antworten für „Adresse bekannt" und „unbekannt" bekommt,
  liest die Nutzerliste aus. Auch wer identisch antwortet, verrät sich über
  die Laufzeit.
* **E-Mail-Bombing** über ``/forgot-password`` und ``/resend-verification``
  — der Angreifer schickt fremde Post, auf Kosten des Zustellrufs der Domain.
  Das ist der teuerste der drei: eine verbrannte Absender-Reputation trifft
  jede Mail der App, nicht nur die missbrauchte.

Eine vollständige Antwort braucht alles zugleich: einen Zähler, der Neustarts
überlebt und über Replicas geteilt ist (also nicht ``memory://``), Grenzen je
Endpunkt, ein gleitendes Fenster und eine übersetzte Meldung. Eine Kopie je
App wäre die falsche Antwort: Sie erbt Fehler, aber keine Korrekturen.

Die Regel
---------
**Je Herkunft und Bucket ein gleitendes Fenster.** Die Grenzen stehen in
``LIMITS`` und werden HIER geändert, nicht pro App.

Vier Entscheidungen, die wichtiger sind als die Zahlen:

1. **Gleitendes Fenster, kein festes.** Ein festes Fenster (INCR + EXPIRE)
   lässt an der Fenstergrenze das Doppelte durch: fünf Versuche um 09:59:59,
   fünf weitere um 10:00:00. Bei „3 Mails pro Stunde" sind das sechs Mails in
   einer Sekunde — genau der Fall, den die Grenze verhindern soll.

2. **Der abgewiesene Versuch zählt nicht mit.** Wer über der Grenze ist,
   bekommt keinen neuen Eintrag ins Fenster. Sonst verlängert jeder Klick auf
   „nochmal senden" die eigene Sperre, und ``Retry-After`` wird zur Lüge.

3. **Bei Redis-Ausfall durchlassen, aber laut protokollieren.** Ein
   Rate-Limiter, der bei Störung sperrt, macht aus einem Redis-Ausfall einen
   Totalausfall der Anmeldung. Das Durchlassen ist bewusst — und muss auf
   ERROR-Ebene ins Log, sonst maskiert es den Redis-Ausfall (Regel #7).

4. **Die 429-Meldung ist übersetzt und nennt eine Wartezeit.** „Too many
   requests" ohne Zahl liest sich wie ein Defekt; die Person klickt weiter und
   verlängert nichts, wundert sich aber. ``Retry-After`` gehört in den Header
   UND in den Satz.

5. **Prüfen und Eintragen sind EIN Schritt.** Wer erst zählt und danach
   getrennt einträgt, lässt eine gleichzeitige Salve vollständig durch: alle
   Aufrufe lesen denselben Stand „unter der Grenze“. Gezählt wird deshalb mit
   ``FENSTER_SKRIPT`` — ein Lua-Skript, das Redis am Stück ausführt
   (``fenster_aufruf``). Ein Zähler, der erst nach der eigentlichen Prüfung
   feststeht („nur Fehlversuche zählen“), belegt den Platz vorher und gibt ihn
   bei Erfolg zurück (``FensterAufruf.freigabe``) — nie „erst prüfen, dann
   zählen“.

Was dieses Modul NICHT tut
--------------------------
Es spricht weder mit Redis noch mit FastAPI und kennt die i18n der App nicht.
Die Apps benutzen unterschiedliche Redis-Clients (synchron und asynchron) und
unterschiedliche i18n — hier steht, was flottenweit gleich sein muss: die
Grenzen, die Schlüsselform, das Skript, seine Argumente und die Auswertung
seiner Antwort. Ausgeführt wird in der App: ``r.execute_command(*befehl)``
geht mit jedem Client gleich.

Woher eine Anfrage kommt, entscheidet dieses Modul nicht: Die Herkunft liefert
``besucher_adresse`` (``Besucher.herkunft``). ``schluessel`` fasst eine
IPv6-Adresse trotzdem selbst auf ihr ``/64`` zusammen — für Aufrufer, die eine
Adresse aus einer anderen Quelle (Protokoll, Webhook-Absender) übergeben.

Nutzt nur die Standardbibliothek.
"""
from __future__ import annotations

import ipaddress
import re
import secrets
from collections.abc import Iterable
from dataclasses import dataclass, field
from math import ceil
from typing import Protocol

#: Herkunft, wenn die App keine IP ermitteln kann. Ein fester Wert ist besser
#: als gar keine Begrenzung: dann teilen sich alle unbekannten Aufrufer ein
#: Kontingent, statt unbegrenzt durchzukommen.
UNBEKANNTE_HERKUNFT = "unbekannt"

#: Präfix aller Schlüssel. Getrennt von anderen Redis-Nutzungen der App, damit
#: ein `FLUSHDB` auf Sperren gezielt möglich ist, ohne Sitzungen zu treffen.
SCHLUESSEL_PRAEFIX = "rl"


@dataclass(frozen=True)
class Regel:
    """Wie viele Aufrufe in welchem Zeitraum."""

    limit: int
    fenster_sekunden: int

    def __post_init__(self) -> None:
        if self.limit < 1:
            raise ValueError("limit muss mindestens 1 sein")
        if self.fenster_sekunden < 1:
            raise ValueError("fenster_sekunden muss mindestens 1 sein")


#: Die flottenweiten Grenzen. Je Bucket eine Regel.
#:
#: Die Zahlen sind an echtem Verhalten ausgerichtet, nicht am Angreifer: wer
#: sein Passwort vergisst, tippt es zwei-, dreimal falsch, nicht elfmal. Wer
#: eine Bestätigungsmail nicht bekommt, klickt zweimal auf „nochmal senden" und
#: schaut dann in den Spam-Ordner. Grenzen, die legitimes Verhalten treffen,
#: werden irgendwann hochgesetzt und schützen dann gar nichts mehr.
LIMITS: dict[str, Regel] = {
    # Anmelden: großzügig, weil Tippfehler + mehrere Geräte + Autofill-Versuche
    # zusammenkommen. Fängt das massenhafte Durchprobieren, nicht den Alltag.
    # Ersetzt KEINE Konto-Sperre nach Fehlversuchen — die zählt je Konto, das
    # hier zählt je Herkunft. Ein Angreifer mit einer Passwortliste gegen 1000
    # Konten löst keine einzige Konto-Sperre aus, wohl aber diese Grenze.
    "login": Regel(limit=10, fenster_sekunden=60),
    # Registrieren: fünf Konten in zehn Minuten aus einer Herkunft ist bereits
    # viel. Bremst Konto-Aufzählung („ist die Adresse vergeben?") spürbar.
    "register": Regel(limit=5, fenster_sekunden=600),
    # Passwort vergessen: verschickt Post an eine FREMDE Adresse. Deshalb die
    # strengste Grenze der Liste — hier zahlt der Zustellruf der Domain.
    "passwort_vergessen": Regel(limit=3, fenster_sekunden=3600),
    # Bestätigung erneut senden: dieselbe Begründung wie oben.
    "bestaetigung_erneut": Regel(limit=3, fenster_sekunden=3600),
    # Passwort zurücksetzen: rät an einem Token. Streng, weil ein Treffer die
    # volle Kontoübernahme ist.
    "passwort_zuruecksetzen": Regel(limit=5, fenster_sekunden=600),
    # E-Mail bestätigen: rät ebenfalls an einem Token, aber ein Treffer bestätigt
    # nur eine Adresse. Etwas lockerer, weil Mail-Clients Links vorab abrufen und
    # eine zu strenge Grenze echte Bestätigungen verschluckt.
    "email_bestaetigen": Regel(limit=10, fenster_sekunden=600),
    # Magic-Link einlösen: rät an einem Token, und ein Treffer ist die volle
    # Anmeldung — also dieselbe Strenge wie das Zurücksetzen. Mail-Clients rufen
    # solche Links vorab ab, deshalb nicht schärfer als 5.
    "magic_login": Regel(limit=5, fenster_sekunden=600),
    # Bestätigungscode eintippen (sechs Ziffern aus der Mail, im selben Fenster
    # wie die Registrierung): Ein Treffer ist die volle Anmeldung, aber der
    # Raum ist klein — eine Million statt 2^256. Deshalb ZWEI Grenzen. Je
    # Herkunft großzügiger als der Magic-Link, weil ein Mensch sich an sechs
    # Ziffern vertippt und ein Seminarraum hinter EINER Adresse sitzt.
    "email_code": Regel(limit=10, fenster_sekunden=600),
    # Dieselbe Eingabe je ZIEL-ADRESSE, gleich aus welcher Herkunft: Wer die
    # Herkunft wechselt, rät trotzdem höchstens zehnmal pro Stunde an einem
    # Konto. Die App übergibt als Herkunft einen Hash der Adresse, nicht die
    # Adresse selbst (Redis-Schlüssel sind keine Ablage für Personendaten).
    "email_code_adresse": Regel(limit=10, fenster_sekunden=3600),
    # SSO-Einstieg (OAuth-Redirect, SAML-Request): billig für den Aufrufer, aber
    # nicht gratis für uns — jeder Aufruf legt einen State in Redis an und fragt
    # die Organisation aus der DB. Locker gehalten, weil ein Mensch beim Anmelden
    # durchaus mehrfach hin- und herspringt (Konto wechseln, Zurück-Taste).
    "sso_start": Regel(limit=20, fenster_sekunden=60),
    # Kündigen und Widerrufen ohne Anmeldung (§312k/§356a BGB, siehe
    # ``vertragsende.py``): verschickt die Bestätigung an eine Adresse, die der
    # Aufrufer nur behauptet — dieselbe Lage wie „Passwort vergessen". Drei je
    # Stunde reichen für den echten Fall (kündigen, vertippt, nochmal; oder
    # widerrufen UND kündigen). Ein Captcha gibt es bewusst nicht: §312k
    # verlangt eine Schaltfläche, die „unmittelbar und leicht zugänglich" ist.
    "vertragserklaerung": Regel(limit=3, fenster_sekunden=3600),
    # Lese-Endpunkt fürs Flotten-Dashboard (FLEET_KPI_SPEC §3.2): kein
    # Auth-Endpunkt, aber ein Schlüssel, an dem man raten könnte. Der Sammler
    # braucht am Monatsersten rund ein Dutzend Abrufe, das Nachholen stündlich
    # bis zu sieben — 60 je Stunde lässt beides durch und bremst Raten.
    "fleet_kpi": Regel(limit=60, fenster_sekunden=3600),
    # Einwilligungs-Nachweis (FLEET_WERBE_TRACKING_SPEC §3.4): öffentlich, ohne
    # Anmeldung. Ein Mensch entscheidet einmal und ändert selten; hinter einer
    # Büro-Adresse sitzen aber viele. Bremst das Fluten der Nachweis-Tabelle.
    "einwilligung": Regel(limit=60, fenster_sekunden=600),
    # Banner-Zählung (§7.2): jeder Seitenaufruf mit offenem Banner meldet
    # „gezeigt“ — deshalb großzügiger. Bremst das Verfälschen der Zustimmungsrate.
    "einwilligung_zaehlung": Regel(limit=300, fenster_sekunden=600),
}


@dataclass(frozen=True)
class Entscheidung:
    """Was die App mit diesem Aufruf tun soll."""

    erlaubt: bool
    #: Wie viele Aufrufe nach diesem noch frei sind. Nie negativ.
    verbleibend: int
    #: Sekunden bis zum nächsten freien Versuch. 0, wenn erlaubt.
    #: Gehört in den ``Retry-After``-Header — und über ``wartezeit_text`` in die Meldung.
    retry_after: int
    #: Nur aus ``FensterAufruf.auswerten``: das eingetragene Mitglied, wenn der
    #: Aufruf erlaubt war — damit lässt sich der Eintrag wieder herausnehmen.
    mitglied: str | None = None
    #: Nur aus ``FensterAufruf.auswerten``: je Fenster (in der Reihenfolge des
    #: Aufrufs) die Treffer VOR diesem Aufruf.
    treffer_je_fenster: tuple[int, ...] = ()
    #: Nur aus ``FensterAufruf.auswerten``: die Schlüssel der Fenster, die voll waren.
    volle_fenster: tuple[str, ...] = ()


#: Bis zu dieser Präfixlänge ist eine IPv6-Adresse **eine** Herkunft — derselbe
#: Wert wie ``besucher_adresse.IPV6_PRAEFIX`` (das Modul gehört nicht zu diesem
#: Paket; der Test, der beide gleich hält, läuft im Fundament).
IPV6_PRAEFIX = 64


def _herkunft_normal(herkunft: str) -> str:
    """Eine IPv6-Adresse wird ihr ``/64``, eine verpackte IPv4-Adresse IPv4.

    Alles andere (IPv4, ein schon zusammengefasstes Netz, ein Hash, eine
    Konto-Kennung) bleibt, wie es ist. Ohne das bekäme jeder IPv6-Anschluss
    2^64 eigene Zähler — und jede Grenze wäre für ihn keine.
    """
    if ":" not in herkunft or "/" in herkunft:
        return herkunft
    try:
        adresse = ipaddress.ip_address(herkunft)
    except ValueError:
        return herkunft
    if isinstance(adresse, ipaddress.IPv6Address):
        if adresse.ipv4_mapped is not None:
            return str(adresse.ipv4_mapped)
        return str(ipaddress.ip_network((adresse, IPV6_PRAEFIX), strict=False))
    return herkunft


def schluessel(bucket: str, herkunft: str) -> str:
    """Redis-Schlüssel für Bucket + Herkunft.

    Flottenweit dieselbe Form, damit ein Blick in Redis in jeder App gleich
    aussieht und Betriebsskripte über alle Apps funktionieren. Eine
    IPv6-Adresse zählt als ihr ``/64`` (siehe ``_herkunft_normal``).
    """
    return f"{SCHLUESSEL_PRAEFIX}:{bucket}:{_herkunft_normal(herkunft) or UNBEKANNTE_HERKUNFT}"


def regel_fuer(bucket: str) -> Regel:
    """Die Regel eines Buckets. Unbekannter Bucket ist ein Programmierfehler.

    Bewusst kein stiller Standardwert (Regel #7): ein vertippter Bucket-Name
    würde sonst lautlos die falsche — womöglich gar keine — Grenze anwenden,
    und das fiele erst beim Vorfall auf.
    """
    try:
        return LIMITS[bucket]
    except KeyError:
        bekannt = ", ".join(sorted(LIMITS))
        raise KeyError(f"Unbekannter Rate-Limit-Bucket {bucket!r}. Bekannt: {bekannt}") from None


def entscheide(
    *,
    treffer_im_fenster: int,
    aeltester_treffer: float | None,
    jetzt: float,
    regel: Regel,
) -> Entscheidung:
    """Darf dieser Aufruf durch?

    ``treffer_im_fenster``
        Anzahl der bereits gezählten Aufrufe im Fenster — **ohne** den
        gerade laufenden.
    ``aeltester_treffer``
        Zeitstempel (Unix-Sekunden) des ältesten Eintrags im Fenster, oder
        ``None``, wenn das Fenster leer ist. Daraus entsteht ``retry_after``:
        frei wird der Platz, sobald dieser Eintrag aus dem Fenster fällt.
    ``jetzt``
        Aktueller Zeitstempel in Unix-Sekunden.

    Die App zählt vorher, entscheidet hier, und trägt den Aufruf **nur bei
    ``erlaubt``** nach (Entscheidung 2 im Modulkopf).
    """
    if treffer_im_fenster < regel.limit:
        return Entscheidung(
            erlaubt=True,
            verbleibend=regel.limit - treffer_im_fenster - 1,
            retry_after=0,
        )

    if aeltester_treffer is None:
        # Voll, aber kein Zeitstempel bekannt — dann ist das ganze Fenster die
        # ehrlichste Auskunft. Sollte nicht vorkommen; lieber zu lang warten
        # lassen als eine erfundene kurze Zahl nennen.
        wartezeit = float(regel.fenster_sekunden)
    else:
        wartezeit = (aeltester_treffer + regel.fenster_sekunden) - jetzt

    # Aufrunden und mindestens 1: eine „0" im Retry-After-Header liest sich als
    # „sofort nochmal", und der nächste Versuch liefe direkt wieder ins 429.
    return Entscheidung(
        erlaubt=False,
        verbleibend=0,
        retry_after=max(1, _aufrunden(wartezeit)),
    )


def _aufrunden(sekunden: float) -> int:
    ganz = int(sekunden)
    return ganz if ganz == sekunden else ganz + 1


# ---------------------------------------------------------------------------
# Die Meldung: wie lange noch?
# ---------------------------------------------------------------------------
#
# „Bitte warte 3600 Sekunden“ ist richtig, aber niemand rechnet das im Kopf
# um. ``Retry-After`` bleibt in Sekunden (das liest eine Maschine); die Meldung
# spricht in der Einheit, in der ein Mensch wartet.
#
# Nur Sekunden und Minuten, keine Stunden: Das größte Fenster in ``LIMITS`` ist
# eine Stunde, und „60 Minuten" ist so klar wie „1 Stunde". Stunden hätten einen
# zweiten Grund gehabt, draußen zu bleiben: Babel (2.18) kennt für Niederländisch
# die lange Form nicht und gibt „2 duration-hour" zurück — ein roher Bezeichner
# in der Meldung, ohne Fehler.

#: Der Schlüssel der Meldung — in jeder App derselbe.
MELDUNG_SCHLUESSEL = "errors.auth.rate_limit.zu_viele_versuche"

#: Der Wortlaut in allen elf Sprachen. ``{dauer}`` kommt aus ``wartezeit_text``.
#:
#: Polnisch steht bewusst anders: „Poczekaj {dauer}" verlangte den Akkusativ
#: („1 minutę"), Babel liefert den Nominativ („1 minuta"). Hinter einem
#: Doppelpunkt ist der Nominativ richtig.
MELDUNG_TEXTE: dict[str, str] = {
    "de": "Zu viele Versuche. Bitte warte {dauer} und probiere es dann erneut.",
    "en": "Too many attempts. Please wait {dauer} and try again.",
    "fr": "Trop de tentatives. Attends {dauer}, puis réessaie.",
    "it": "Troppi tentativi. Attendi {dauer} e riprova.",
    "es": "Demasiados intentos. Espera {dauer} y vuelve a intentarlo.",
    "nl": "Te veel pogingen. Wacht {dauer} en probeer het opnieuw.",
    "pl": "Zbyt wiele prób. Czas oczekiwania: {dauer}. Potem spróbuj ponownie.",
    "sv": "För många försök. Vänta {dauer} och försök igen.",
    "pt": "Demasiadas tentativas. Espera {dauer} e tenta novamente.",
    "no": "For mange forsøk. Vent {dauer}, og prøv igjen.",
    "da": "For mange forsøg. Vent {dauer}, og prøv igen.",
}


@dataclass(frozen=True)
class Wartezeit:
    """Eine Wartezeit, wie ein Mensch sie liest."""

    zahl: int
    #: CLDR-Einheit ohne Präfix: ``second`` oder ``minute``.
    einheit: str


def wartezeit(sekunden: int) -> Wartezeit:
    """``retry_after`` → Zahl und Einheit für die Meldung.

    Unter einer Minute in Sekunden, sonst in Minuten — **aufgerundet**: Wer
    „50 Minuten" liest und nach 50 Minuten zurückkommt, darf nicht wieder
    gesperrt sein. 2986 Sekunden sind also 50 Minuten, nicht 49.
    """
    if sekunden < 1:
        raise ValueError(f"Wartezeit muss mindestens 1 Sekunde sein, war {sekunden}")
    if sekunden < 60:
        return Wartezeit(zahl=sekunden, einheit="second")
    return Wartezeit(zahl=ceil(sekunden / 60), einheit="minute")


def _babel_sprache(sprache: str) -> str:
    # Babel führt Norwegisch als Bokmål; die Flotte schreibt „no".
    return "nb" if sprache == "no" else sprache


def wartezeit_text(sekunden: int, sprache: str) -> str:
    """„50 Minuten", „1 minuta", „45 secondes" — mit der Pluralform der Sprache.

    Babel wird erst hier geladen, damit das Modul ohne Installation importierbar
    bleibt; jede App der Flotte hat Babel. Liefert Babel für eine Sprache nur den
    rohen Einheitennamen, ist das ein Fehler und wird einer (Regel #7) — sonst
    stünde „duration-minute" in der Meldung.
    """
    from babel.units import format_unit

    w = wartezeit(sekunden)
    einheit = f"duration-{w.einheit}"
    text = format_unit(w.zahl, einheit, length="long", locale=_babel_sprache(sprache))
    if einheit in text:
        raise ValueError(f"Babel kennt {einheit!r} für {sprache!r} nicht: {text!r}")
    return text


# ---------------------------------------------------------------------------
# Das Zählen in Redis: ein Skript, ein Aufruf
# ---------------------------------------------------------------------------
#
# Je Fenster ein Sortiersatz: Mitglied = eindeutige Kennung des Aufrufs,
# Punktzahl = Zeitpunkt. Das Skript räumt Abgelaufenes weg, zählt, und trägt
# NUR ein, wenn in JEDEM übergebenen Fenster Platz ist — alles am Stück. Mehrere
# Fenster in einem Aufruf (z. B. „je Konto“ und „je Konto und Herkunft“) sind
# damit gemeinsam atomar: Entweder zählt der Aufruf überall oder nirgends.
#
# Der ``EXPIRE`` bei jedem Eintrag hält den Schlüssel am Leben, solange Verkehr
# da ist, und lässt ihn danach von selbst verschwinden. Das Mitglied ist
# eindeutig (Zeitstempel + Zufall), sonst überschrieben zwei Aufrufe in
# derselben Millisekunde einander und einer würde nicht gezählt.
#
# Alle Schlüssel eines Aufrufs müssen auf demselben Redis liegen (in einem
# Cluster: gleicher Hash-Slot). Die Flotte betreibt je App ein Redis.

#: KEYS[i] = Schlüssel des i-ten Fensters.
#: ARGV[1] = jetzt, ARGV[2] = Mitglied, danach je Fenster drei Werte:
#: Grenze (älter als das fällt heraus), Limit, Fensterlänge in Sekunden.
#: Antwort: {eingetragen (0/1), je Fenster: Treffer vorher, ältester Zeitpunkt oder ""}.
FENSTER_SKRIPT = """\
local frei = 1
local antwort = {0}
for i = 1, #KEYS do
  local b = 2 + (i - 1) * 3
  redis.call('ZREMRANGEBYSCORE', KEYS[i], '-inf', '(' .. ARGV[b + 1])
  local treffer = redis.call('ZCARD', KEYS[i])
  local aeltester = redis.call('ZRANGE', KEYS[i], 0, 0, 'WITHSCORES')
  if treffer >= tonumber(ARGV[b + 2]) then
    frei = 0
  end
  antwort[#antwort + 1] = treffer
  antwort[#antwort + 1] = aeltester[2] or ''
end
if frei == 1 then
  for i = 1, #KEYS do
    local b = 2 + (i - 1) * 3
    redis.call('ZADD', KEYS[i], ARGV[1], ARGV[2])
    redis.call('EXPIRE', KEYS[i], ARGV[b + 3])
  end
  antwort[1] = 1
end
return antwort
"""

#: Nimmt ein Mitglied aus allen übergebenen Fenstern wieder heraus.
#: KEYS = die Fenster, ARGV[1] = Mitglied. Antwort: Zahl der entfernten Einträge.
FREIGABE_SKRIPT = """\
local weg = 0
for i = 1, #KEYS do
  weg = weg + redis.call('ZREM', KEYS[i], ARGV[1])
end
return weg
"""

#: Kurzform des Rezepts — für Kommentare und Betriebsnotizen. Ein Rezept aus
#: getrennten Aufrufen (zählen, entscheiden, eintragen) ist nicht atomar und
#: gilt nicht.
REDIS_REZEPT = "EVAL FENSTER_SKRIPT (räumen, zählen, nur bei Platz eintragen) -> FensterAufruf.auswerten"

#: Fehlercodes dieses Teils — Maschinencodes fürs Log, nie für Menschen.
ANTWORT_UNGUELTIG = "rate_limit:antwort_ungueltig"
ANTWORT_WIDERSPRUCH = "rate_limit:antwort_widerspruch"


class RateLimitFehler(ValueError):
    """Die Antwort aus Redis passt nicht zum Aufruf — ein Programmier- oder Versionsfehler.

    ``code`` ist ``ANTWORT_UNGUELTIG`` oder ``ANTWORT_WIDERSPRUCH``. Bewusst
    eine Ausnahme und kein „im Zweifel erlaubt“: eine Antwort, die sich nicht
    lesen lässt, ist kein Redis-Ausfall, sondern ein falsches Skript.
    """

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code


class FensterArt(Protocol):
    """Was ein Fenster braucht — erfüllt von ``Fenster`` und gleich gebauten
    Klassen anderer Bausteine (``fehlversuche``, ``versand_grenzen``)."""

    @property
    def schluessel(self) -> str: ...

    @property
    def limit(self) -> int: ...

    @property
    def fenster_sekunden(self) -> int: ...


@dataclass(frozen=True)
class Fenster:
    """Ein Schlüssel mit seiner Grenze."""

    schluessel: str
    limit: int
    fenster_sekunden: int

    def __post_init__(self) -> None:
        Regel(self.limit, self.fenster_sekunden)  # dieselben Prüfungen


def fenster(bucket: str, herkunft: str) -> Fenster:
    """Das Fenster eines Buckets aus ``LIMITS`` für eine Herkunft."""
    regel = regel_fuer(bucket)
    return Fenster(schluessel(bucket, herkunft), regel.limit, regel.fenster_sekunden)


def _zahl(wert: float) -> str:
    # repr() ist für float verlustfrei; Redis liest es als double.
    return repr(float(wert))


@dataclass(frozen=True)
class FensterAufruf:
    """Ein fertiger Aufruf von ``FENSTER_SKRIPT`` samt allem, was die Auswertung braucht.

    ``befehl`` geht unverändert an ``r.execute_command(*aufruf.befehl)`` —
    synchron oder asynchron, mit oder ohne ``decode_responses``.
    """

    fenster: tuple[Fenster, ...]
    jetzt: float
    mitglied: str
    befehl: tuple[str | int, ...] = field(repr=False)

    def auswerten(self, antwort: object) -> Entscheidung:
        """Die Antwort des Skripts → ``Entscheidung``. Wirft ``RateLimitFehler``."""
        return _auswerten(self, antwort)

    def freigabe(self) -> tuple[str | int, ...]:
        """Befehl, der diesen Eintrag aus allen Fenstern wieder herausnimmt.

        Für Zähler, die erst nach der Prüfung feststehen: belegen, prüfen, bei
        Erfolg freigeben. So sieht kein gleichzeitiger Versuch einen Platz, den
        ein anderer gerade benutzt.
        """
        schluessel_ = [f.schluessel for f in self.fenster]
        return ("EVAL", FREIGABE_SKRIPT, len(schluessel_), *schluessel_, self.mitglied)


def fenster_aufruf(
    fenster_: Iterable[FensterArt],
    *,
    jetzt: float,
    mitglied: str | None = None,
) -> FensterAufruf:
    """Baut den Aufruf von ``FENSTER_SKRIPT`` für ein oder mehrere Fenster.

    ``jetzt`` in Unix-Sekunden (``time.time()``). ``mitglied`` nur für Tests;
    ohne Angabe Zeitstempel + 64 Bit Zufall.
    """
    liste = list(fenster_)
    if not liste:
        raise ValueError("fenster_aufruf: kein Fenster")
    eigene = tuple(Fenster(f.schluessel, f.limit, f.fenster_sekunden) for f in liste)
    if len({f.schluessel for f in eigene}) != len(eigene):
        raise ValueError("fenster_aufruf: derselbe Schlüssel zweimal")
    mitglied = mitglied or f"{_zahl(jetzt)}:{secrets.token_hex(8)}"
    argumente: list[str] = [_zahl(jetzt), mitglied]
    for f in eigene:
        argumente += [_zahl(jetzt - f.fenster_sekunden), str(f.limit), str(f.fenster_sekunden)]
    befehl = ("EVAL", FENSTER_SKRIPT, len(eigene), *(f.schluessel for f in eigene), *argumente)
    return FensterAufruf(eigene, float(jetzt), mitglied, befehl)


def _text(wert: object) -> str:
    if isinstance(wert, bytes):
        return wert.decode("ascii")
    if isinstance(wert, str):
        return wert
    raise RateLimitFehler(ANTWORT_UNGUELTIG, f"Zeitpunkt ist {type(wert).__name__}")


def _auswerten(aufruf: FensterAufruf, antwort: object) -> Entscheidung:
    if not isinstance(antwort, (list, tuple)) or len(antwort) != 1 + 2 * len(aufruf.fenster):
        raise RateLimitFehler(ANTWORT_UNGUELTIG, f"erwartet {1 + 2 * len(aufruf.fenster)} Werte")
    eingetragen = antwort[0]
    if eingetragen not in (0, 1) or isinstance(eingetragen, bool):
        raise RateLimitFehler(ANTWORT_UNGUELTIG, f"eingetragen={eingetragen!r}")

    treffer_liste: list[int] = []
    volle: list[str] = []
    verbleibend: list[int] = []
    retry_after = 0
    for i, f in enumerate(aufruf.fenster):
        treffer, roh = antwort[1 + 2 * i], antwort[2 + 2 * i]
        if not isinstance(treffer, int) or isinstance(treffer, bool) or treffer < 0:
            raise RateLimitFehler(ANTWORT_UNGUELTIG, f"Treffer={treffer!r}")
        text = _text(roh)
        try:
            aeltester = float(text) if text else None
        except ValueError:
            raise RateLimitFehler(ANTWORT_UNGUELTIG, f"Zeitpunkt={text!r}") from None
        if treffer > 0 and aeltester is None:
            raise RateLimitFehler(ANTWORT_UNGUELTIG, "Treffer ohne Zeitpunkt")
        e = entscheide(
            treffer_im_fenster=treffer,
            aeltester_treffer=aeltester,
            jetzt=aufruf.jetzt,
            regel=Regel(f.limit, f.fenster_sekunden),
        )
        treffer_liste.append(treffer)
        if not e.erlaubt:
            volle.append(f.schluessel)
            retry_after = max(retry_after, e.retry_after)
        verbleibend.append(e.verbleibend)

    # Das Skript und die Regel müssen zum selben Ergebnis kommen. Tun sie es
    # nicht, rechnet das Skript mit anderen Grenzen als die App glaubt.
    if (eingetragen == 1) == bool(volle):
        raise RateLimitFehler(
            ANTWORT_WIDERSPRUCH, f"eingetragen={eingetragen}, volle Fenster={volle}"
        )
    if eingetragen == 1:
        return Entscheidung(
            erlaubt=True,
            verbleibend=min(verbleibend),
            retry_after=0,
            mitglied=aufruf.mitglied,
            treffer_je_fenster=tuple(treffer_liste),
        )
    return Entscheidung(
        erlaubt=False,
        verbleibend=0,
        retry_after=retry_after,
        treffer_je_fenster=tuple(treffer_liste),
        volle_fenster=tuple(volle),
    )


def fenster_leeren(*fenster_: FensterArt) -> tuple[str, ...]:
    """Befehl, der Fenster ganz leert — für den Notfallweg.

    Beispiel: Wer ein Passwort über den Link in der Mail neu setzt, hat sein
    Postfach nachgewiesen; seine Fehlversuchs-Fenster dürfen ihn danach nicht
    weiter aussperren.
    """
    if not fenster_:
        raise ValueError("fenster_leeren: kein Fenster")
    return ("DEL", *(f.schluessel for f in fenster_))


# ---------------------------------------------------------------------------
# Der Wächter für die App
# ---------------------------------------------------------------------------

# Ein ZCARD aus Python heraus heißt: erst zählen, dann (getrennt) eintragen.
# Ein ZCARD im Lua-Skript (``redis.call('ZCARD'``) ist atomar und kein Fund.
_ZCARD_IN_PYTHON = re.compile(r"\.zcard\s*\(", re.IGNORECASE)
_ZCARD_ROH = re.compile(r"""execute_command\(\s*["']ZCARD["']""", re.IGNORECASE)


@dataclass(frozen=True)
class Fund:
    """Eine Stelle, die am atomaren Zählen vorbeigeht."""

    zeile: int
    code: str
    text: str


def quelltext_funde(text: str) -> list[Fund]:
    """Stellen im Python-Code der App, die ein Fenster selbst zählen.

    Wer ``ZCARD`` aus Python aufruft, entscheidet zwischen Zählen und
    Eintragen in Python — eine gleichzeitige Salve kommt dann durch. Die App
    ruft das für jede Datei unter ``app/`` auf, außer für die Kopie dieses
    Moduls, und erwartet eine leere Liste. Kommentare zählen nicht.
    """
    funde = []
    for nummer, zeile in enumerate(text.splitlines(), start=1):
        code = zeile.split("#", 1)[0]
        if _ZCARD_IN_PYTHON.search(code) or _ZCARD_ROH.search(code):
            funde.append(Fund(nummer, "rate_limit:nicht_atomar", zeile.strip()))
    return funde
