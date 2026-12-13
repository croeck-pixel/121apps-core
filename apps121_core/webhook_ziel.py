"""Wohin ein ausgehender Webhook gehen darf — und wohin nie.

Ergänzung zu §6 der Fleet-Spec: Der Kanon beschreibt Signatur,
Wiederholung und Abschaltung, aber **nicht die Zieladresse**. Und genau die ist
das gefährliche Stück.

**Warum das ein eigenes Modul ist.** Eine Webhook-Adresse gibt der Kunde vor,
aufgerufen wird sie von **unserem** Server — aus dem Rechenzentrum heraus,
hinter jeder Firewall, mit allen internen Namen auflösbar. Das ist die
Lehrbuchform von Server-Side Request Forgery:

* `http://169.254.169.254/latest/meta-data/` — die Metadaten des Hosters, bei
  vielen Anbietern samt Zugangsdaten.
* `http://localhost:8000/api/admin/...` — die eigene Verwaltung, von innen
  aufgerufen, wo keine Anmeldung davorsteht.
* `http://db:5432` — der Dienstname im Compose-Netz. Ein Portscan über
  Antwortzeiten ist damit gratis.

Der Angriff besteht darin, **dass** wir die Adresse aufrufen, nicht darin, was
zurückkommt. Der Empfänger sieht die Antwort ohnehin; wir schicken sie ihm.

**Zweimal prüfen, nicht einmal.** Beim Anlegen, damit der Kunde sofort eine
Meldung bekommt statt eines stummen Abonnements. Und vor **jedem** Versand,
weil zwischen Anlegen und Zustellen ein DNS-Eintrag umziehen kann — genau das
ist der Rebinding-Angriff, und ein Türsteher, der nur beim Einlass hinsieht,
hält ihn nicht auf.

**Prüfen allein reicht nicht — verbunden wird mit der geprüften Adresse.**
Ein Abruf mit einem eigenen Client der App löst den Namen **ein zweites Mal**
auf. Zwischen beiden Auflösungen liegt das Fenster, in dem ein DNS-Eintrag mit
kurzer Lebensdauer die erste Antwort öffentlich und die zweite intern ausfallen
lässt. Dazu kommen zwei Dinge, die nicht jede App für sich richtig machen soll:
einer Weiterleitung nicht folgen (ein ``302`` auf eine interne Adresse umgeht
jede Prüfung der ersten) und die Antwort nicht unbegrenzt lesen.

Deshalb gilt für **jeden** Abruf einer Adresse, die ein Kunde bestimmt —
Webhook, Bild, Feed, Sitemap, Metadaten, Verbindungstest:

1. ``aufloesen`` löst **einmal** auf, prüft jede Adresse und gibt sie als
   ``Ziel`` zurück. Verbunden wird nur mit ``Ziel.adressen``.
2. ``abrufen`` tut genau das: Es verbindet mit der geprüften IP, lässt TLS das
   Zertifikat gegen den **Namen** prüfen, folgt keiner Weiterleitung und
   bricht ab, wenn die Antwort größer ist als erlaubt oder die Frist abläuft.
3. Es gibt **keinen Schalter**, der eine dieser Regeln abstellt — kein
   ``verify=False``, kein „private Adressen erlauben", kein
   „Weiterleitungen folgen". Was es nicht gibt, kann keine Einstellung eines
   Mandanten und kein Feld in einer Tabelle einschalten.
4. Was kein HTTP ist (der SMTP-Test, ein IMAP-Abruf), bekommt seine
   Verbindung über ``verbindung_oeffnen`` — dieselbe Prüfung, dieselbe
   festgehaltene Adresse.
5. ``quelltext_funde`` findet in der App die Abrufe, die an alldem
   vorbeigehen. Ein Baustein, den man umgehen kann, ohne dass es auffällt,
   wird umgangen — nicht aus Absicht, sondern weil ``httpx.get(url)`` kürzer ist.

Nutzt nur die Standardbibliothek. Die Endpunkte, die Speicherung und das
Zustell-Protokoll gehören in die App; diese Regel unterscheidet sich nicht.
"""

from __future__ import annotations

import ast
import asyncio
import http.client
import ipaddress
import re
import socket
import ssl
import time
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

__all__ = [
    "ANTWORT_HOECHSTGROESSE",
    "ERLAUBTE_SCHEMATA",
    "FRIST_S",
    "HOECHSTLAENGE",
    "METHODEN",
    "AbrufFehler",
    "Antwort",
    "Deckel",
    "Fund",
    "Ziel",
    "ZielFehler",
    "abrufen",
    "abrufen_async",
    "adresse_pruefen",
    "aufloesen",
    "aufloesen_async",
    "host_aufloesen",
    "httpx_anfrage",
    "nicht_erreichbar_von_aussen",
    "pruefen",
    "quelltext_funde",
    "verbindung_oeffnen",
]


class ZielFehler(ValueError):
    """Die Adresse ist nicht zulässig. Trägt den Maschinencode (Regel #23)."""

    def __init__(self, code: str, meldung: str) -> None:
        super().__init__(meldung)
        self.code = code


#: Nur HTTPS.
#:
#: Ein Webhook trägt Kundendaten und eine Signatur. Über HTTP läge beides im
#: Klartext auf der Leitung, und die Signatur schützt vor Fälschung, nicht vor
#: Mitlesen. Für lokale Entwicklung gibt es bewusst keine Ausnahme: Eine
#: Ausnahme, die man im Code findet, findet auch jemand anders.
ERLAUBTE_SCHEMATA = frozenset({"https"})

#: Länger als das ist keine Adresse mehr, sondern ein Transportmittel.
HOECHSTLAENGE = 500


#: Antworten über dieser Größe werden nicht zu Ende gelesen (1 MiB).
#:
#: Ein Webhook-Empfänger antwortet mit ein paar Bytes; ein Feed oder eine
#: Sitemap passt bequem hinein. Wer mehr braucht (Bilder), übergibt
#: ``hoechstgroesse`` an der Aufrufstelle — als Konstante im Code, nie aus
#: einer Einstellung des Mandanten.
ANTWORT_HOECHSTGROESSE = 1024 * 1024

#: Gesamtfrist eines Abrufs in Sekunden: Verbinden, TLS, Senden und Lesen
#: zusammen. Eine Frist je Lesevorgang reicht nicht — ein Empfänger, der alle
#: neun Sekunden ein Byte schickt, hielte den Worker sonst beliebig lange.
FRIST_S = 10.0

#: Was ein Abruf an Methoden kennt. Alles andere ist ein Programmierfehler.
METHODEN = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"})

_STANDARD_PORT = {"https": 443, "http": 80}


class AbrufFehler(Exception):
    """Der Abruf ist gescheitert, obwohl die Adresse zulässig war.

    Getrennt von ``ZielFehler``: Ein unzulässiges Ziel meldet man dem Kunden
    und stellt nicht erneut zu; ein gescheiterter Abruf wird wiederholt.
    Trägt wie ``ZielFehler`` einen Maschinencode (Regel #23):
    ``webhook:connect_failed``, ``webhook:tls_failed``, ``webhook:timeout``,
    ``webhook:response_too_large``, ``webhook:protocol_error``.
    """

    def __init__(self, code: str, meldung: str) -> None:
        super().__init__(meldung)
        self.code = code


@dataclass(frozen=True)
class Ziel:
    """Eine geprüfte Adresse — samt den IPs, mit denen verbunden werden darf."""

    #: Die Adresse, wie sie eingegeben wurde (ohne Leerraum am Rand).
    url: str
    schema: str
    #: Der Name aus der Adresse. Gegen ihn prüft TLS das Zertifikat.
    host: str
    port: int
    #: Pfad samt Abfrage, mindestens ``/``.
    pfad: str
    #: Jede Adresse hinter dem Namen, alle öffentlich, in der Reihenfolge des
    #: Resolvers. **Verbunden wird nur hiermit** — kein zweites Auflösen.
    adressen: tuple[str, ...]

    @property
    def host_kopfzeile(self) -> str:
        """Der Wert für ``Host``: der Name, mit Port nur wenn er vom Standard abweicht."""
        name = f"[{self.host}]" if ":" in self.host else self.host
        return name if self.port == _STANDARD_PORT.get(self.schema) else f"{name}:{self.port}"


@dataclass(frozen=True)
class Antwort:
    """Was zurückkam. Nie mehr als die erlaubte Größe."""

    status: int
    #: Kopfzeilen, Namen klein geschrieben. Bei doppelten gewinnt die letzte.
    kopfzeilen: Mapping[str, str]
    koerper: bytes
    #: Die IP, mit der tatsächlich verbunden wurde — fürs Zustell-Protokoll.
    adresse: str

    @property
    def weiterleitung(self) -> str | None:
        """Wohin der Empfänger weiterleiten wollte. **Gefolgt wird dem nie.**

        Nur zur Anzeige im Zustell-Protokoll. Wer das neue Ziel abrufen will,
        ruft ``abrufen`` mit ihm auf — dann wird es geprüft wie jedes andere.
        """
        return self.kopfzeilen.get("location") if 300 <= self.status < 400 else None


def pruefen(url: str, *, aufloeser=socket.getaddrinfo) -> None:
    """Die Adresse prüfen. Wirft `ZielFehler`, wenn sie nicht taugt.

    Für den Moment des **Anlegens**: Der Kunde bekommt sofort eine Meldung.
    Vor dem Versand prüft ``abrufen`` selbst — und hält die Adresse fest.

    `aufloeser` ist nur für Tests da — im Betrieb bleibt es `getaddrinfo`.
    """
    aufloesen(url, aufloeser=aufloeser)


def aufloesen(
    url: str,
    *,
    schemata: Collection[str] = ERLAUBTE_SCHEMATA,
    ports: Collection[int] | None = None,
    aufloeser=socket.getaddrinfo,
) -> Ziel:
    """Die Adresse prüfen und **einmal** auflösen. Wirft `ZielFehler`.

    ``schemata``
        Vorgabe nur HTTPS. Ein älterer Pfad, der ``http`` zulassen muss,
        übergibt ``{"http", "https"}`` — als Konstante an der Aufrufstelle.
    ``ports``
        ``None`` lässt jeden Port zu (mit öffentlicher Adresse ist ein freier
        Port kein Weg nach innen); eine Menge beschränkt darauf.

    Beides legt der **Code** fest, nie ein Wert aus der Datenbank: Eine
    Zieladresse, die ihre eigene Prüfung lockert, ist keine Prüfung.
    """
    roh = url.strip()
    teile = urlsplit(roh)

    if teile.scheme not in schemata or teile.scheme not in _STANDARD_PORT:
        raise ZielFehler(
            "webhook:scheme_not_allowed",
            f"{teile.scheme or 'ohne Schema'} — nur {' oder '.join(sorted(s.upper() for s in schemata))}",
        )
    if not teile.hostname:
        raise ZielFehler("webhook:host_missing", "Keine Adresse angegeben")
    if teile.username or teile.password:
        # `https://user:pass@ziel/` — Zugangsdaten in der Adresse landen in
        # jedem Log, das die URL enthält, auch im Zustell-Protokoll des Kunden.
        raise ZielFehler(
            "webhook:credentials_in_url",
            "Zugangsdaten gehören nicht in die Adresse",
        )
    if len(url) > HOECHSTLAENGE:
        raise ZielFehler(
            "webhook:url_too_long", f"{len(url)} Zeichen, erlaubt {HOECHSTLAENGE}"
        )
    try:
        port = teile.port or _STANDARD_PORT[teile.scheme]
    except ValueError as fehler:
        raise ZielFehler("webhook:port_invalid", "Der Port ist keine Zahl zwischen 1 und 65535") from fehler
    if ports is not None and port not in ports:
        raise ZielFehler("webhook:port_not_allowed", f"Port {port} ist für diesen Abruf nicht zugelassen")

    adressen = host_aufloesen(teile.hostname, aufloeser=aufloeser)
    pfad = teile.path or "/"
    if teile.query:
        pfad = f"{pfad}?{teile.query}"
    return Ziel(url=roh, schema=teile.scheme, host=teile.hostname, port=port, pfad=pfad, adressen=adressen)


def adresse_pruefen(host: str, *, aufloeser=socket.getaddrinfo) -> None:
    """Jede Adresse, auf die der Name zeigt, muss öffentlich sein.

    Wie ``host_aufloesen``, nur ohne Ergebnis — für Stellen, die nur fragen,
    ob ein Name zulässig ist. Wer danach **verbindet**, nimmt
    ``host_aufloesen`` und dessen Adressen.
    """
    host_aufloesen(host, aufloeser=aufloeser)


def host_aufloesen(host: str, *, aufloeser=socket.getaddrinfo) -> tuple[str, ...]:
    """Die Adressen hinter einem Namen — jede geprüft, sonst `ZielFehler`.

    Für alles, was kein HTTP ist (der SMTP-Verbindungstest): mit einer der
    zurückgegebenen IPs verbinden, nicht mit dem Namen, und TLS den Namen
    prüfen lassen.

    **Jede, nicht die erste.** Ein Name kann auf mehrere Adressen zeigen, und
    wer nur den ersten Treffer prüft, lässt einen Angreifer durch, der eine
    öffentliche und eine private hinterlegt — spätestens beim zweiten Versuch,
    wenn der Resolver anders sortiert.

    Ein Auflösungsfehler ist eine Absage, kein Durchwinken: Was wir nicht
    prüfen können, rufen wir nicht auf.
    """
    try:
        treffer = aufloeser(host, None, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError) as fehler:
        raise ZielFehler(
            "webhook:host_unresolvable", f"{host} ist nicht auflösbar"
        ) from fehler

    if not treffer:
        raise ZielFehler(
            "webhook:host_unresolvable", f"{host} löst auf nichts auf"
        )

    adressen: list[str] = []
    for eintrag in treffer:
        roh = eintrag[4][0]
        adresse = ipaddress.ip_address(roh)
        if nicht_erreichbar_von_aussen(adresse):
            raise ZielFehler(
                "webhook:host_not_public",
                f"{host} zeigt auf {roh} — das ist keine öffentliche Adresse",
            )
        if str(adresse) not in adressen:
            adressen.append(str(adresse))
    return tuple(adressen)


def nicht_erreichbar_von_aussen(adresse) -> bool:
    """Ist diese IP etwas, das nur von innen erreichbar ist?

    **`is_global` statt einer Aufzählung.** Die naheliegende Fassung listet
    `is_private or is_loopback or is_link_local or is_reserved or
    is_multicast or is_unspecified` auf — und übersieht `100.64.0.0/10`, den
    Adressbereich für Carrier-Grade-NAT (RFC 6598). Der ist in Pythons Sinn
    **nicht privat**, aber sehr wohl das Netz des Providers; in einem
    Rechenzentrum liegen dort reale Nachbarn. Genau dieser Fall stand in der
    ersten Fassung offen und fiel erst in der Testtabelle hier auf.

    `is_global` kennt darüber hinaus die Bereiche für Benchmarking
    (`198.18.0.0/15`) und Dokumentation (`192.0.2.0/24`) — eine Aufzählung
    müsste jede davon einzeln nachziehen.

    **Multicast bleibt trotzdem verboten.** `224.0.0.1` meldet
    `is_global=True`, weil es routbar ist. Ein Webhook an eine
    Multicast-Adresse ist gleichwohl keiner.

    **Reservierte Bereiche auch.** `is_global` allein lässt zwei IPv6-Formen
    durch, die eine IPv4-Adresse in sich tragen: `64:ff9b::7f00:1` (NAT64,
    RFC 6052 — der Übersetzer macht daraus `127.0.0.1`) und `::7f00:1`
    (die abgekündigte „IPv4-kompatible" Form). Beide liegen in `::/8`, das
    Python als reserviert führt, nicht als privat — deshalb sperrt der
    Baustein zusätzlich `is_reserved`.

    **IPv4-gemappte Adressen entscheidet die IPv4-Adresse darin.**
    `::ffff:127.0.0.1` ist `127.0.0.1`. Python hat die Eigenschaften
    gemappter Adressen über die Versionen hinweg geändert (anfangs galt der
    ganze Bereich `::ffff:0:0/96` als privat, später wird hineingeschaut) —
    hier hängt die Antwort nicht davon ab.
    """
    if isinstance(adresse, ipaddress.IPv6Address) and adresse.ipv4_mapped:
        return nicht_erreichbar_von_aussen(adresse.ipv4_mapped)
    return not adresse.is_global or adresse.is_multicast or adresse.is_reserved


# ---------------------------------------------------------------------------
# Der Abruf: verbunden wird mit der geprüften Adresse
# ---------------------------------------------------------------------------


def abrufen(
    url: str,
    *,
    methode: str = "GET",
    kopfzeilen: Mapping[str, str] | None = None,
    koerper: bytes | None = None,
    frist_s: float = FRIST_S,
    hoechstgroesse: int = ANTWORT_HOECHSTGROESSE,
    schemata: Collection[str] = ERLAUBTE_SCHEMATA,
    ports: Collection[int] | None = None,
    aufloeser=socket.getaddrinfo,
) -> Antwort:
    """Die Adresse prüfen, **einmal** auflösen und genau dort abrufen.

    Wirft ``ZielFehler``, wenn die Adresse nicht zulässig ist, und
    ``AbrufFehler``, wenn der Abruf scheitert. Eine Antwort mit Status 4xx/5xx
    oder 3xx ist **kein** Fehler dieses Moduls — die App entscheidet, was ein
    Zustellfehler ist. Einer Weiterleitung wird nie gefolgt.

    Blockiert. In einem Worker direkt aufrufen, aus ``async def`` über
    ``abrufen_async``.
    """
    if methode not in METHODEN:
        raise ValueError(f"Unbekannte Methode {methode!r}")
    if frist_s <= 0 or hoechstgroesse < 0:
        raise ValueError("frist_s muss positiv sein, hoechstgroesse darf nicht negativ sein")
    ziel = aufloesen(url, schemata=schemata, ports=ports, aufloeser=aufloeser)
    return _anfrage(ziel, methode, kopfzeilen or {}, koerper, frist_s, hoechstgroesse)


async def abrufen_async(url: str, **angaben) -> Antwort:
    """``abrufen`` für ``async def``: läuft in einem Faden, der Event-Loop bleibt frei.

    Dieselben Angaben wie ``abrufen``. Auch die Namensauflösung blockiert und
    gehört deshalb mit in den Faden.
    """
    return await asyncio.to_thread(abrufen, url, **angaben)


async def aufloesen_async(url: str, **angaben) -> Ziel:
    """``aufloesen`` für ``async def`` — für Apps, die mit ``httpx_anfrage`` selbst abrufen."""
    return await asyncio.to_thread(aufloesen, url, **angaben)


def _socket_oeffnen(adresse: str, port: int, frist_s: float) -> socket.socket:
    """Eine TCP-Verbindung zu genau dieser IP. Nimmt nichts an, was aufgelöst werden müsste.

    Mit Absicht nicht ``socket.create_connection``: Das nähme auch einen Namen
    und löste ihn auf. ``ip_address`` wirft für alles, was keine IP ist.
    """
    ip = ipaddress.ip_address(adresse)
    familie = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
    verbindung = socket.socket(familie, socket.SOCK_STREAM)
    try:
        verbindung.settimeout(frist_s)
        verbindung.connect((adresse, port))
    except BaseException:
        verbindung.close()
        raise
    return verbindung


def _tls_kontext() -> ssl.SSLContext:
    """Der Vorgabe-Kontext: Zertifikatskette **und** Name werden geprüft. Kein Schalter."""
    return ssl.create_default_context()


def _verbinden(ziel: Ziel, adresse: str, ende: float) -> socket.socket:
    # Ein von Hand gebautes ``Ziel`` soll nicht der Weg an der Prüfung vorbei
    # sein — die IP wird hier noch einmal angesehen. Kostet keine Auflösung.
    if nicht_erreichbar_von_aussen(ipaddress.ip_address(adresse)):
        raise ZielFehler("webhook:host_not_public", f"{ziel.host} zeigt auf {adresse} — das ist keine öffentliche Adresse")
    verbindung = _socket_oeffnen(adresse, ziel.port, _rest(ende))
    if ziel.schema != "https":
        return verbindung
    try:
        # server_hostname ist der NAME: Er geht als SNI hinaus, und gegen ihn
        # prüft TLS das Zertifikat — obwohl die Verbindung zur IP steht.
        return _tls_kontext().wrap_socket(verbindung, server_hostname=ziel.host)
    except BaseException:
        verbindung.close()
        raise


def _rest(ende: float) -> float:
    rest = ende - time.monotonic()
    if rest <= 0:
        raise TimeoutError
    return rest


def _anfrage(
    ziel: Ziel,
    methode: str,
    kopfzeilen: Mapping[str, str],
    koerper: bytes | None,
    frist_s: float,
    hoechstgroesse: int,
) -> Antwort:
    ende = time.monotonic() + frist_s
    kopf = {name: wert for name, wert in kopfzeilen.items() if name.lower() not in {"host", "connection"}}
    kopf.setdefault("User-Agent", "121apps-abruf/1")
    # Unkomprimiert: Die Größengrenze zählt dann, was wirklich ankommt, und
    # niemand entpackt später ein paar Kilobyte zu Gigabytes.
    kopf.setdefault("Accept-Encoding", "identity")
    kopf["Host"] = ziel.host_kopfzeile
    kopf["Connection"] = "close"

    letzter: AbrufFehler | None = None
    for adresse in ziel.adressen:
        try:
            verbindung = _verbinden(ziel, adresse, ende)
        except ssl.SSLError as fehler:
            # Ein falsches Zertifikat wird nicht durch die nächste Adresse besser —
            # und soll im Protokoll nicht als „nicht erreichbar" stehen.
            raise AbrufFehler("webhook:tls_failed", f"TLS zu {ziel.host} gescheitert: {fehler.reason or fehler}") from fehler
        except TimeoutError as fehler:
            letzter = AbrufFehler("webhook:timeout", f"{ziel.host} hat nicht in {frist_s:g} s geantwortet")
            letzter.__cause__ = fehler
            continue
        except OSError as fehler:
            letzter = AbrufFehler("webhook:connect_failed", f"Keine Verbindung zu {ziel.host} ({adresse})")
            letzter.__cause__ = fehler
            continue
        return _austausch(ziel, adresse, verbindung, methode, kopf, koerper, ende, frist_s, hoechstgroesse)
    assert letzter is not None  # Ziel.adressen ist nie leer
    raise letzter


def _austausch(
    ziel: Ziel,
    adresse: str,
    verbindung: socket.socket,
    methode: str,
    kopf: Mapping[str, str],
    koerper: bytes | None,
    ende: float,
    frist_s: float,
    hoechstgroesse: int,
) -> Antwort:
    # HTTPConnection bekommt die fertige Verbindung untergeschoben: Mit
    # gesetztem ``sock`` verbindet es nicht selbst — und löst nichts auf.
    gespraech = http.client.HTTPConnection(ziel.host, ziel.port)
    gespraech.sock = verbindung
    try:
        verbindung.settimeout(_rest(ende))
        gespraech.request(methode, ziel.pfad, body=koerper, headers=dict(kopf))
        verbindung.settimeout(_rest(ende))
        antwort = gespraech.getresponse()
        teile: list[bytes] = []
        gelesen = 0
        while True:
            # Kündigt der Empfänger das Ende der Verbindung an (``Connection:
            # close`` oder HTTP/1.0), gehört sie der Antwort — und die schließt
            # sie, sobald das letzte angekündigte Byte gelesen ist. Auf einer
            # geschlossenen Verbindung lässt sich keine Frist mehr setzen.
            if antwort.isclosed():
                break
            verbindung.settimeout(_rest(ende))
            # Ein Byte mehr als erlaubt anfordern: Kommt es, ist die Antwort zu groß.
            stueck = antwort.read1(min(65536, hoechstgroesse + 1 - gelesen))
            if not stueck:
                break
            gelesen += len(stueck)
            if gelesen > hoechstgroesse:
                raise AbrufFehler(
                    "webhook:response_too_large",
                    f"{ziel.host} antwortet mit mehr als {hoechstgroesse} Bytes",
                )
            teile.append(stueck)
        # ``read1`` meldet ein vorzeitiges Ende nicht selbst: Bricht der Empfänger
        # vor der angekündigten Länge ab, bleibt ``length`` über null stehen. Eine
        # halbe Antwort als ganze weiterzugeben wäre ein stiller Fehler.
        if antwort.length:
            raise http.client.IncompleteRead(b"", antwort.length)
        return Antwort(
            status=antwort.status,
            kopfzeilen={name.lower(): wert for name, wert in antwort.getheaders()},
            koerper=b"".join(teile),
            adresse=adresse,
        )
    except TimeoutError as fehler:
        raise AbrufFehler("webhook:timeout", f"{ziel.host} hat nicht in {frist_s:g} s geantwortet") from fehler
    except ssl.SSLError as fehler:
        raise AbrufFehler("webhook:tls_failed", f"TLS zu {ziel.host} gescheitert: {fehler.reason or fehler}") from fehler
    except (http.client.HTTPException, OSError) as fehler:
        raise AbrufFehler("webhook:protocol_error", f"{ziel.host} hat keine gültige HTTP-Antwort geliefert") from fehler
    finally:
        gespraech.close()


# ---------------------------------------------------------------------------
# Für Apps, die mit httpx selbst abrufen
# ---------------------------------------------------------------------------


def httpx_anfrage(ziel: Ziel, *, kopfzeilen: Mapping[str, str] | None = None, adresse: str | None = None) -> dict:
    """Die Angaben für ``client.stream(methode, **httpx_anfrage(ziel), content=…)``.

    Die Adresse der Anfrage ist die **IP**; der Name reist als ``Host`` und
    als ``sni_hostname`` mit — httpx prüft das Zertifikat dann gegen den Namen
    und löst nichts auf. ``follow_redirects`` ist ausgeschaltet.

    Drei Dinge bleiben bei der App, weil sie am Client hängen: Er wird **ohne**
    ``verify=False`` und mit ``trust_env=False`` gebaut (sonst geht der Abruf
    über einen Proxy aus der Umgebung, der selbst auflöst), er bekommt ein
    ``timeout``, und die Antwort wird über ``Deckel`` gelesen — ``.content``
    und ``.text`` lesen ohne Grenze.
    """
    ip = adresse if adresse is not None else ziel.adressen[0]
    if ip not in ziel.adressen:
        raise ValueError(f"{ip} gehört nicht zu den geprüften Adressen von {ziel.host}")
    literal = f"[{ip}]" if ":" in ip else ip
    kopf = {name: wert for name, wert in (kopfzeilen or {}).items() if name.lower() != "host"}
    kopf["Host"] = ziel.host_kopfzeile
    return {
        "url": f"{ziel.schema}://{literal}:{ziel.port}{ziel.pfad}",
        "headers": kopf,
        "extensions": {"sni_hostname": ziel.host},
        "follow_redirects": False,
    }


class Deckel:
    """Die Größengrenze für eine Antwort, die in Stücken ankommt.

        deckel = Deckel()
        async with client.stream("POST", **httpx_anfrage(ziel), content=body) as antwort:
            async for stueck in antwort.aiter_raw():
                deckel.nimm(stueck)
        koerper = deckel.inhalt()
    """

    def __init__(self, hoechstgroesse: int = ANTWORT_HOECHSTGROESSE) -> None:
        if hoechstgroesse < 0:
            raise ValueError("hoechstgroesse darf nicht negativ sein")
        self.hoechstgroesse = hoechstgroesse
        self._teile: list[bytes] = []
        self._gelesen = 0

    def nimm(self, stueck: bytes) -> None:
        """Ein Stück anhängen. Wirft ``AbrufFehler``, sobald die Grenze überschritten ist."""
        self._gelesen += len(stueck)
        if self._gelesen > self.hoechstgroesse:
            self._teile.clear()
            raise AbrufFehler(
                "webhook:response_too_large",
                f"Die Antwort ist größer als {self.hoechstgroesse} Bytes",
            )
        self._teile.append(stueck)

    def inhalt(self) -> bytes:
        return b"".join(self._teile)


# ---------------------------------------------------------------------------
# Für alles, was kein HTTP ist
# ---------------------------------------------------------------------------


def verbindung_oeffnen(
    host: str,
    port: int,
    *,
    frist_s: float = FRIST_S,
    aufloeser=socket.getaddrinfo,
) -> socket.socket:
    """Eine TCP-Verbindung zu einer **geprüften** Adresse des Hosts.

    Für den SMTP-Verbindungstest, einen IMAP-Abruf und alles andere, wofür ein
    Kunde einen Servernamen einträgt. Löst einmal auf, prüft jede Adresse und
    verbindet mit der ersten, die antwortet. Wirft ``ZielFehler`` oder
    ``AbrufFehler`` wie ``abrufen``.

    TLS legt der Aufrufer selbst darüber — mit dem **Namen** als
    ``server_hostname``, nicht mit der IP. Wie das mit ``smtplib`` geht, steht
    im README des Bausteins.
    """
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ZielFehler("webhook:port_invalid", "Der Port ist keine Zahl zwischen 1 und 65535")
    if frist_s <= 0:
        raise ValueError("frist_s muss positiv sein")
    ende = time.monotonic() + frist_s
    letzter: AbrufFehler | None = None
    for adresse in host_aufloesen(host, aufloeser=aufloeser):
        try:
            return _socket_oeffnen(adresse, port, _rest(ende))
        except TimeoutError as fehler:
            letzter = AbrufFehler("webhook:timeout", f"{host} hat nicht in {frist_s:g} s geantwortet")
            letzter.__cause__ = fehler
        except OSError as fehler:
            letzter = AbrufFehler("webhook:connect_failed", f"Keine Verbindung zu {host} ({adresse})")
            letzter.__cause__ = fehler
    assert letzter is not None  # host_aufloesen gibt nie nichts zurück
    raise letzter


# ---------------------------------------------------------------------------
# Der Wächter für die App: Abrufe, die am Baustein vorbeigehen
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Fund:
    """Eine Stelle im Quelltext, die an eine nicht feste Adresse verbindet."""

    zeile: int
    #: ``abruf:adresse_nicht_fest``, ``abruf:host_nicht_fest`` oder
    #: ``abruf:zertifikat_ungeprueft``.
    code: str
    text: str
    #: Die umgebende Funktion (``Klasse.methode``), ``<modul>`` auf oberster
    #: Ebene. Daran hängt die Ausnahmeliste der App — Zeilen wandern, Namen nicht.
    funktion: str


#: Klassen, deren Objekte HTTP sprechen.
_CLIENTS = frozenset(
    {"httpx.Client", "httpx.AsyncClient", "requests.Session", "requests.session", "aiohttp.ClientSession"}
)

#: Methode eines Clients → Stelle des Adress-Arguments.
_VERBEN = {
    "get": 0, "post": 0, "put": 0, "patch": 0, "delete": 0, "head": 0, "options": 0,
    "request": 1, "stream": 1, "build_request": 1,
}  # fmt: skip

#: Funktionen, die selbst abrufen → Stelle des Adress-Arguments.
_ABRUFER = {
    **{f"httpx.{verb}": stelle for verb, stelle in _VERBEN.items() if verb != "build_request"},
    **{f"requests.{verb}": stelle for verb, stelle in _VERBEN.items() if verb not in {"stream", "build_request"}},
    "aiohttp.request": 1,
    "urllib.request.urlopen": 0,
    "urllib.request.urlretrieve": 0,
    "urllib.request.Request": 0,
    # Nimmt Text ODER Adresse — und ruft ab, wenn der Text wie eine aussieht.
    "feedparser.parse": 0,
    "trafilatura.fetch_url": 0,
}

#: Was ohne HTTP verbindet → Stelle des Host-Arguments (``None``: nur per Schlüsselwort).
_VERBINDER = {
    "smtplib.SMTP": 0, "smtplib.SMTP_SSL": 0, "smtplib.LMTP": 0,
    "imaplib.IMAP4": 0, "imaplib.IMAP4_SSL": 0,
    "poplib.POP3": 0, "poplib.POP3_SSL": 0,
    "ftplib.FTP": 0, "ftplib.FTP_TLS": 0,
    "aiosmtplib.SMTP": None, "aiosmtplib.send": None,
    "asyncio.open_connection": 0,
    "socket.create_connection": 0,
}  # fmt: skip

_GROSS = re.compile(r"^[A-Z][A-Z0-9_]*$")
#: Schema und Name vollständig, mit Schrägstrich abgeschlossen. Ohne den
#: Schrägstrich hängt, was folgt, noch am Namen: ``"https://api.x.de" + pfad``
#: mit ``pfad = "@innen/"`` ist eine andere Adresse.
_NAME_ZU = re.compile(r"^https?://[^/?#@\s{}%]+[/?#]")
#: Ein Pfad für einen Client mit ``base_url``. Nicht ``/`` allein und nicht
#: ``//``: ``f"/{x}"`` mit ``x = "/innen/"`` wäre wieder ein Servername.
_PFAD = re.compile(r"^/[^/]")


def quelltext_funde(text: str) -> list[Fund]:
    """Abrufe im Quelltext einer App, deren Adresse nicht im Code feststeht.

    Gemeldet wird jeder Aufruf von ``httpx``, ``requests``, ``aiohttp``,
    ``urllib.request`` (auch über einen Client oder eine Session) und jede
    Verbindung über ``smtplib``, ``imaplib``, ``socket.create_connection`` und
    Verwandte, bei dem die Adresse **nicht fest** ist. Fest heißt: ein
    Text im Code, eine Konstante in Großbuchstaben, ein Wert aus ``settings``
    oder der Umgebung — oder eine Zusammensetzung, die mit so etwas beginnt
    und in der der Servername abgeschlossen ist, bevor etwas Veränderliches
    folgt (``f"{settings.API}/v3/{id}"`` ja, ``f"{BASIS}{pfad}"`` nein).

    Dazu ``verify=False`` an jedem dieser Aufrufe.

    Die App ruft das in einem Test über ihre Quelltexte und führt daneben
    eine Liste der Stellen, die bleiben dürfen — je Datei und Funktion, mit
    Begründung (Rezept im README). **Kein Fund heißt nicht „sicher"**: Ein
    Client, der ohne Typangabe als Argument hereingereicht wird, und ein
    fremdes SDK mit eigener ``base_url`` fallen hier nicht auf.

    Wirft ``SyntaxError``, wenn der Text kein Python ist — ein Wächter, der
    eine Datei still überspringt, hat sie nicht geprüft.
    """
    baum = ast.parse(text)
    pruefer = _Pruefer(baum)
    pruefer.bereich(baum, _Bereich(None, "<modul>"))
    return sorted(pruefer.funde, key=lambda fund: (fund.zeile, fund.code))


class _Bereich:
    """Ein Sichtbarkeitsbereich: was hier ein Client ist, und was woraus zugewiesen wurde."""

    def __init__(self, aussen: _Bereich | None, name: str) -> None:
        self.aussen = aussen
        self.name = name
        self.clients: set[str] = set()
        self.verbinder: set[str] = set()
        #: Name → alle Werte, die ihm hier zugewiesen werden. ``None`` steht
        #: für „unbekannt" (Argument, Schleifenvariable, ``+=``).
        self.werte: dict[str, list[ast.expr | None]] = {}

    def ist(self, art: str, name: str | None) -> bool:
        bereich: _Bereich | None = self
        while bereich is not None and name is not None:
            if name in getattr(bereich, art):
                return True
            bereich = bereich.aussen
        return False

    def zuweisungen(self, name: str) -> list[ast.expr | None] | None:
        bereich: _Bereich | None = self
        while bereich is not None:
            if name in bereich.werte:
                return bereich.werte[name]
            bereich = bereich.aussen
        return None


class _Pruefer:
    def __init__(self, baum: ast.Module) -> None:
        self.funde: list[Fund] = []
        self.alias: dict[str, str] = {}
        #: ``self.client`` gilt in der ganzen Datei: gesetzt in ``__init__``, benutzt woanders.
        self.eigene_clients: set[str] = set()
        self.eigene_verbinder: set[str] = set()
        for knoten in ast.walk(baum):
            if isinstance(knoten, ast.Import):
                for eintrag in knoten.names:
                    wurzel = eintrag.name.split(".")[0]
                    self.alias[eintrag.asname or wurzel] = eintrag.name if eintrag.asname else wurzel
            elif isinstance(knoten, ast.ImportFrom) and knoten.module and not knoten.level:
                for eintrag in knoten.names:
                    self.alias[eintrag.asname or eintrag.name] = f"{knoten.module}.{eintrag.name}"
        for knoten in ast.walk(baum):
            if isinstance(knoten, ast.Assign | ast.AnnAssign) and knoten.value is not None:
                ziele = knoten.targets if isinstance(knoten, ast.Assign) else [knoten.target]
                art = self._art(knoten.value)
                for ziel in ziele:
                    if art and isinstance(ziel, ast.Attribute):
                        getattr(self, f"eigene_{art}").add(self._punkt(ziel) or "")

    # -- Namen ---------------------------------------------------------------

    def _punkt(self, knoten: ast.AST) -> str | None:
        """``a.b.c`` als Text, die Wurzel über die Importe aufgelöst (``hx.get`` → ``httpx.get``)."""
        teile: list[str] = []
        while isinstance(knoten, ast.Attribute):
            teile.append(knoten.attr)
            knoten = knoten.value
        if not isinstance(knoten, ast.Name):
            return None
        teile.append(self.alias.get(knoten.id, knoten.id))
        return ".".join(reversed(teile))

    def _art(self, wert: ast.AST | None) -> str | None:
        """``clients`` oder ``verbinder``, wenn der Ausdruck ein solches Objekt baut."""
        if isinstance(wert, ast.Await):
            wert = wert.value
        if not isinstance(wert, ast.Call):
            return None
        name = self._punkt(wert.func)
        if name in _CLIENTS:
            return "clients"
        if name in _VERBINDER and name not in {"aiosmtplib.send", "asyncio.open_connection", "socket.create_connection"}:
            return "verbinder"
        return None

    # -- Bereiche ------------------------------------------------------------

    def bereich(self, wurzel: ast.AST, bereich: _Bereich) -> None:
        eigene = list(_ohne_innere(wurzel))
        for knoten in eigene:
            self._binden(knoten, bereich)
        for knoten in eigene:
            if isinstance(knoten, ast.Call):
                self._aufruf(knoten, bereich)
        for knoten in eigene:
            if isinstance(knoten, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) and knoten is not wurzel:
                vorsatz = "" if bereich.name == "<modul>" else f"{bereich.name}."
                innen = _Bereich(bereich, f"{vorsatz}{knoten.name}")
                if not isinstance(knoten, ast.ClassDef):
                    argumente = knoten.args
                    for argument in (
                        *argumente.posonlyargs, *argumente.args, *argumente.kwonlyargs,
                        *filter(None, (argumente.vararg, argumente.kwarg)),
                    ):  # fmt: skip
                        innen.werte[argument.arg] = [None]
                        if argument.annotation is not None and any(
                            self._punkt(teil) in _CLIENTS for teil in ast.walk(argument.annotation)
                        ):
                            innen.clients.add(argument.arg)
                self.bereich(knoten, innen)

    def _binden(self, knoten: ast.AST, bereich: _Bereich) -> None:
        if isinstance(knoten, ast.Assign | ast.AnnAssign | ast.NamedExpr):
            ziele = knoten.targets if isinstance(knoten, ast.Assign) else [knoten.target]
            for ziel in ziele:
                name = self._punkt(ziel) if isinstance(ziel, ast.Name | ast.Attribute) else None
                if name is None:
                    for teil in ast.walk(ziel):  # Entpacken: a, b = …
                        if isinstance(teil, ast.Name):
                            bereich.werte.setdefault(teil.id, []).append(None)
                    continue
                if knoten.value is not None:
                    bereich.werte.setdefault(name, []).append(knoten.value)
                art = self._art(knoten.value)
                if art:
                    getattr(bereich, art).add(name)
        elif isinstance(knoten, ast.AugAssign):
            name = self._punkt(knoten.target)
            if name:
                bereich.werte.setdefault(name, []).append(None)
        elif isinstance(knoten, ast.With | ast.AsyncWith):
            for eintrag in knoten.items:
                if eintrag.optional_vars is None:
                    continue
                art = self._art(eintrag.context_expr)
                for teil in ast.walk(eintrag.optional_vars):
                    if isinstance(teil, ast.Name):
                        bereich.werte.setdefault(teil.id, []).append(None)
                        if art:
                            getattr(bereich, art).add(teil.id)
        elif isinstance(knoten, ast.For | ast.AsyncFor | ast.comprehension):
            for teil in ast.walk(knoten.target):
                if isinstance(teil, ast.Name):
                    bereich.werte.setdefault(teil.id, []).append(None)

    # -- Aufrufe -------------------------------------------------------------

    def _aufruf(self, aufruf: ast.Call, bereich: _Bereich) -> None:
        name = self._punkt(aufruf.func)
        empfaenger = aufruf.func.value if isinstance(aufruf.func, ast.Attribute) else None
        methode = aufruf.func.attr if isinstance(aufruf.func, ast.Attribute) else None
        empfaenger_name = self._punkt(empfaenger) if empfaenger is not None else None

        def ist(art: str) -> bool:
            return (
                self._art(empfaenger) == art
                or bereich.ist(art, empfaenger_name)
                or empfaenger_name in getattr(self, f"eigene_{art}")
            )

        if name in _CLIENTS:
            basis = _schluessel(aufruf, "base_url")
            if basis is not None and not self._fest(basis, bereich, relativ=False):
                self._melden(aufruf, bereich, "abruf:adresse_nicht_fest", "base_url steht nicht im Code fest")
            self._zertifikat(aufruf, bereich)
            return

        stelle: int | None = None
        http_aufruf = False
        if name in _ABRUFER:
            stelle, http_aufruf = _ABRUFER[name], True
        elif methode in _VERBEN and ist("clients"):
            stelle, http_aufruf = _VERBEN[methode], True
        if http_aufruf:
            self._zertifikat(aufruf, bereich)
            adresse = _argument(aufruf, stelle, ("url", "url_file_stream_or_string"))
            if adresse is None:
                offen = [k.value for k in aufruf.keywords if k.arg is None]
                gestreut = any(isinstance(a, ast.Starred) for a in aufruf.args)
                # ``**httpx_anfrage(ziel)`` ist der Weg über den Baustein.
                if gestreut or any(not _ist_baustein(wert) for wert in offen):
                    self._melden(
                        aufruf, bereich, "abruf:adresse_nicht_fest", "Die Adresse kommt aus * oder ** — nicht nachvollziehbar"
                    )
                return
            if not self._fest(adresse, bereich, relativ=name not in _ABRUFER):
                self._melden(
                    aufruf, bereich, "abruf:adresse_nicht_fest",
                    "Die Adresse steht nicht im Code fest — über webhook_ziel.abrufen bzw. httpx_anfrage abrufen",
                )  # fmt: skip
            return

        host: ast.expr | None = None
        if name in _VERBINDER:
            host = _argument(aufruf, _VERBINDER[name], ("host", "hostname", "address"))
            if name == "socket.create_connection" and isinstance(host, ast.Tuple) and host.elts:
                host = host.elts[0]
        elif methode == "connect" and ist("verbinder"):
            host = _argument(aufruf, 0, ("host", "hostname"))
        if host is not None and not self._fest(host, bereich, relativ=False, nur_ganz=True):
            self._melden(
                aufruf, bereich, "abruf:host_nicht_fest",
                "Der Servername steht nicht im Code fest — Verbindung über webhook_ziel.verbindung_oeffnen",
            )  # fmt: skip

    def _zertifikat(self, aufruf: ast.Call, bereich: _Bereich) -> None:
        wert = _schluessel(aufruf, "verify")
        if isinstance(wert, ast.Constant) and wert.value is False:
            self._melden(aufruf, bereich, "abruf:zertifikat_ungeprueft", "verify=False schaltet die Zertifikatsprüfung ab")

    def _melden(self, knoten: ast.AST, bereich: _Bereich, code: str, text: str) -> None:
        self.funde.append(Fund(zeile=knoten.lineno, code=code, text=text, funktion=bereich.name))

    # -- Was ist fest? -------------------------------------------------------

    def _fest(
        self,
        knoten: ast.expr | None,
        bereich: _Bereich,
        *,
        relativ: bool,
        nur_ganz: bool = False,
        gesehen: frozenset[str] = frozenset(),
    ) -> bool:
        """Steht dieser Ausdruck im Code fest?

        ``relativ``: ein Pfad ohne Servernamen genügt (Client mit ``base_url``).
        ``nur_ganz``: keine Zusammensetzung mit veränderlichem Ende (Servernamen).
        """
        if knoten is None:
            return False
        weiter = {"relativ": relativ, "nur_ganz": nur_ganz, "gesehen": gesehen}
        if self._basis(knoten, bereich, gesehen):
            return True
        if isinstance(knoten, ast.Call) and self._punkt(knoten.func) == "urllib.request.Request":
            return True  # wird an seinem eigenen Aufruf beurteilt — nicht doppelt melden
        if isinstance(knoten, ast.Name):
            return self._name_fest(knoten.id, bereich, lambda wert, g: self._fest(wert, bereich, **{**weiter, "gesehen": g}), gesehen)
        if isinstance(knoten, ast.IfExp):
            return self._fest(knoten.body, bereich, **weiter) and self._fest(knoten.orelse, bereich, **weiter)
        if nur_ganz:
            return False
        teile: list[ast.expr] | None = None
        if isinstance(knoten, ast.JoinedStr):
            teile = [t.value if isinstance(t, ast.FormattedValue) else t for t in knoten.values]
        elif isinstance(knoten, ast.BinOp) and isinstance(knoten.op, ast.Add):
            teile = list(_summanden(knoten))
        elif isinstance(knoten, ast.BinOp) and isinstance(knoten.op, ast.Mod) and _ist_text(knoten.left):
            teile = [ast.Constant(knoten.left.value.split("%")[0]), ast.Name("?", ast.Load())]
        elif (
            isinstance(knoten, ast.Call)
            and isinstance(knoten.func, ast.Attribute)
            and knoten.func.attr == "format"
            and _ist_text(knoten.func.value)
        ):
            teile = [ast.Constant(knoten.func.value.value.split("{")[0]), ast.Name("?", ast.Load())]
        if teile is None:
            return False
        return self._anfang_fest(teile, bereich, relativ, gesehen)

    def _anfang_fest(self, teile: list[ast.expr], bereich: _Bereich, relativ: bool, gesehen: frozenset[str]) -> bool:
        """Ist der Servername abgeschlossen, bevor das erste veränderliche Stück kommt?"""
        anfang = ""
        nach_basis = False
        for teil in teile:
            if _ist_text(teil):
                if nach_basis and teil.value[:1] in {"/", "?", "#"}:
                    return True  # feste Basis, dann Pfad oder Abfrage: Der Name ist zu
                anfang += teil.value
                nach_basis = False
                if _NAME_ZU.match(anfang) or (relativ and _PFAD.match(anfang)):
                    return True
                continue
            if self._basis(teil, bereich, gesehen) or self._name_als_basis(teil, bereich, gesehen):
                nach_basis = True
                continue
            return False  # etwas Veränderliches, bevor der Name abgeschlossen ist
        return True  # nur Festes

    def _name_als_basis(self, knoten: ast.expr, bereich: _Bereich, gesehen: frozenset[str]) -> bool:
        return isinstance(knoten, ast.Name) and self._name_fest(
            knoten.id, bereich, lambda wert, g: self._basis(wert, bereich, g) or self._name_als_basis(wert, bereich, g), gesehen
        )

    def _name_fest(self, name: str, bereich: _Bereich, urteil, gesehen: frozenset[str]) -> bool:
        """Ein Name ist fest, wenn **jede** Zuweisung an ihn es ist."""
        werte = bereich.zuweisungen(name)
        if not werte or name in gesehen:
            return False
        gesehen = gesehen | {name}
        return all(wert is not None and urteil(wert, gesehen) for wert in werte)

    def _basis(self, knoten: ast.expr, bereich: _Bereich, gesehen: frozenset[str]) -> bool:
        """Ein Wert, den der Betreiber festlegt: Text im Code, Konstante, ``settings``, Umgebung."""
        if _ist_text(knoten):
            return True
        if isinstance(knoten, ast.Name):
            return bool(_GROSS.match(knoten.id))
        if isinstance(knoten, ast.Attribute):
            return bool(_GROSS.match(knoten.attr)) or _aus_settings(knoten)
        if isinstance(knoten, ast.Subscript):
            return self._punkt(knoten.value) == "os.environ"
        if isinstance(knoten, ast.Call):
            return self._punkt(knoten.func) in {"os.getenv", "os.environ.get"}
        return False


def _ohne_innere(wurzel: ast.AST) -> Iterator[ast.AST]:
    """Alle Knoten unter ``wurzel`` — innere Funktionen und Klassen nur als Knoten, nicht ihr Inhalt."""
    stapel = list(ast.iter_child_nodes(wurzel))
    while stapel:
        knoten = stapel.pop()
        yield knoten
        if not isinstance(knoten, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            stapel.extend(ast.iter_child_nodes(knoten))


def _summanden(knoten: ast.expr) -> Iterator[ast.expr]:
    if isinstance(knoten, ast.BinOp) and isinstance(knoten.op, ast.Add):
        yield from _summanden(knoten.left)
        yield from _summanden(knoten.right)
    else:
        yield knoten


def _aus_settings(knoten: ast.expr) -> bool:
    """``settings.x``, ``self.settings.x``, ``get_settings().x`` — der Name zählt, nicht der Importpfad."""
    while isinstance(knoten, ast.Attribute):
        knoten = knoten.value
        if isinstance(knoten, ast.Attribute) and knoten.attr == "settings":
            return True
    if isinstance(knoten, ast.Call):
        knoten = knoten.func
        return (knoten.attr if isinstance(knoten, ast.Attribute) else getattr(knoten, "id", "")) == "get_settings"
    return isinstance(knoten, ast.Name) and knoten.id == "settings"


def _ist_text(knoten: ast.AST) -> bool:
    return isinstance(knoten, ast.Constant) and isinstance(knoten.value, str)


def _schluessel(aufruf: ast.Call, name: str) -> ast.expr | None:
    return next((k.value for k in aufruf.keywords if k.arg == name), None)


def _argument(aufruf: ast.Call, stelle: int | None, namen: tuple[str, ...]) -> ast.expr | None:
    if stelle is not None and len(aufruf.args) > stelle and not any(isinstance(a, ast.Starred) for a in aufruf.args):
        return aufruf.args[stelle]
    return next((k.value for k in aufruf.keywords if k.arg in namen), None)


def _ist_baustein(wert: ast.expr) -> bool:
    if not isinstance(wert, ast.Call):
        return False
    name = wert.func.attr if isinstance(wert.func, ast.Attribute) else getattr(wert.func, "id", "")
    return name == "httpx_anfrage"
