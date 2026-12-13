"""OAuth 2.1 für MCP — die Regeln, an denen es schiefgeht.

Umsetzung von §4.2 der Fleet-Spec: Authorization Code + PKCE, Dynamic Client
Registration (RFC 7591), damit Kunden die Apps als Custom Connector in
claude.ai per Klick verbinden können. Der Kanon verlangt das ausdrücklich als
**wiederverwendbares Modul** — „einmal richtig, viermal portieren, nicht
fünfmal erfinden".

**Hier stehen die Entscheidungen, nicht die Endpunkte.** Was eine gültige
Rücksprungadresse ist, wann ein Code verfällt, ob ein Prüfwert passt, wie weit
ein Geltungsbereich reichen darf. Die Endpunkte, die Speicherung und der
Zustimmungsdialog gehören in die App — sie unterscheiden sich, die Regeln
nicht.

**Warum ausgerechnet diese Funktionen.** OAuth geht fast immer an denselben
vier Stellen schief, und keine davon fällt im Betrieb auf:

1. *Offene Weiterleitung.* Wer `redirect_uri` unscharf vergleicht — Präfix,
   Teilzeichenkette, Platzhalter — verschenkt den Autorisierungscode an eine
   fremde Seite. Hier wird exakt verglichen, nach Normalisierung.
2. *PKCE-Abwertung.* Ein Client, der `plain` statt `S256` verlangt, hebt den
   Schutz auf. OAuth 2.1 kennt nur `S256`; `plain` wird abgelehnt.
3. *Wiederverwendung des Codes.* Ein Code, der zweimal eingelöst werden kann,
   ist ein zweiter Zugang. Er gilt einmal und kurz.
4. *Ausweitung des Geltungsbereichs.* Was am Ende im Token steht, darf nie
   mehr sein als das, was der Nutzer gesehen und bestätigt hat.

**Dazu die offene Registrierung.** Jeder darf sich als Client eintragen und
den Namen frei wählen. Ein Mensch, der im Zustimmungsdialog „Claude“ liest,
glaubt dem Namen — entscheidend ist aber, wohin der Code danach geht. Deshalb
stehen hier auch die Regeln für den Dialog (:func:`zustimmung_anzeige`: das
Ziel groß, der Name nur als Nebenangabe und entschärft), die festen bekannten
Ziele (:data:`BEKANNTE_ZIELE`), der Eimer für die Registrierung
(:data:`REGISTRIERUNG_EIMER`) und wann ein nie benutzter Client wieder
verschwindet (:func:`client_aufraeumen`).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import MappingProxyType
from urllib.parse import SplitResult, urlsplit, urlunsplit

__all__ = [
    "OAuthFehler",
    "CODE_LEBENSDAUER",
    "pruefwert_passt",
    "verifier_erzeugen",
    "challenge_aus",
    "rueckspruch_erlaubt",
    "code_erzeugen",
    "code_gueltig",
    "scopes_eingrenzen",
    "scope_abweichungen",
    "client_metadaten_pruefen",
    "BEKANNTE_ZIELE",
    "NAME_ANZEIGE_MAX",
    "NAME_ENTFAELLT_VERWECHSLUNG",
    "NAME_ENTFAELLT_ZEICHEN",
    "NAME_GEKUERZT",
    "REGISTRIERUNG_EIMER",
    "REGISTRIERUNG_FENSTER_SEKUNDEN",
    "REGISTRIERUNG_LIMIT",
    "UNBENUTZT_FRIST",
    "VERWECHSELBARE_NAMEN",
    "ZIEL_BEKANNT",
    "ZIEL_LOKAL",
    "ZIEL_NICHT_GEPRUEFT",
    "Zustimmungsanzeige",
    "client_aufraeumen",
    "zustimmung_anzeige",
]


class OAuthFehler(ValueError):
    """Trägt den Fehlercode, den die Spezifikation vorsieht.

    `code` ist einer aus RFC 6749 §4.1.2.1 (`invalid_request`,
    `invalid_grant`, `invalid_scope`, `invalid_redirect_uri`). Der Client
    wertet ihn aus; die Meldung ist für Menschen.
    """

    def __init__(self, code: str, meldung: str) -> None:
        super().__init__(meldung)
        self.code = code


#: Wie lange ein Autorisierungscode gilt.
#:
#: Eine Minute. Der Code wandert durch den Browser des Nutzers und wird
#: unmittelbar danach eingelöst; alles darüber ist nur Zeit, in der ein
#: abgefangener Code noch trägt. RFC 6749 empfiehlt höchstens zehn Minuten —
#: das ist die Obergrenze für langsame Menschen, nicht für Maschinen.
CODE_LEBENSDAUER = timedelta(minutes=1)


# ── PKCE ───────────────────────────────────────────────────────────────────


def verifier_erzeugen() -> str:
    """Ein Code-Verifier nach RFC 7636 §4.1 — 43 bis 128 Zeichen."""
    return secrets.token_urlsafe(64)[:96]


def challenge_aus(verifier: str) -> str:
    """Die Challenge zu einem Verifier: base64url(sha256(verifier)), ohne `=`.

    Nur `S256`. OAuth 2.1 hat `plain` gestrichen, und das aus gutem Grund: Bei
    `plain` ist die Challenge der Verifier, also schützt sie gegen niemanden,
    der den Autorisierungsaufruf mitliest.
    """
    verdaut = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(verdaut).decode("ascii").rstrip("=")


def pruefwert_passt(*, verifier: str, challenge: str, methode: str = "S256") -> bool:
    """Ob der beim Einlösen vorgelegte Verifier zur Challenge gehört.

    **`plain` wird abgelehnt, nicht durchgewinkt.** Ein Client, der es
    verlangt, bekommt eine Absage — sonst genügt es, `code_challenge_method`
    im Autorisierungsaufruf umzubiegen, um PKCE auszuhebeln. Genau das ist der
    Angriff, gegen den OAuth 2.1 die Methode gestrichen hat.
    """
    if methode != "S256":
        raise OAuthFehler(
            "invalid_request",
            f"code_challenge_method {methode!r} — OAuth 2.1 kennt nur S256.",
        )
    if not 43 <= len(verifier) <= 128:
        raise OAuthFehler(
            "invalid_grant", f"code_verifier hat {len(verifier)} Zeichen, erlaubt 43–128"
        )
    return hmac.compare_digest(challenge_aus(verifier), challenge)


# ── Rücksprungadresse ──────────────────────────────────────────────────────

#: Loopback-Adressen, die ein lokaler Client benutzen darf (RFC 8252 §7.3).
_LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})


def _zerlegen(uri: str) -> SplitResult:
    """Zerlegt eine Adresse — und weist ab, was zwei Parser verschieden lesen.

    Verglichen wird mit Pythons Parser, umgeleitet wird vom Browser. Wo die
    beiden auseinandergehen, entscheidet der Browser über das Ziel:

    * **Backslash** — für Browser ein ``/``, für ``urlsplit`` ein Zeichen im
      Benutzerteil; Host und Ziel fallen auseinander.
    * **Leer-, Steuer- und Formatzeichen** — Browser entfernen manche
      stillschweigend (Tab, Zeilenumbruch) oder zeigen sie nicht an; eine
      Rücksprungadresse hat keine.
    * **Benutzerteil** (``nutzer@host``) — gehört zu keiner Rücksprungadresse.
    * **Ungültiger Port** — ``urlsplit`` wirft erst beim Lesen von ``.port``
      einen ``ValueError``; hier wird daraus die Absage, die der Aufrufer erwartet.
    """
    if any(z == "\\" or z.isspace() or unicodedata.category(z) in ("Cc", "Cf") for z in uri):
        raise OAuthFehler(
            "invalid_redirect_uri",
            "redirect_uri enthält Backslash, Leer- oder Steuerzeichen",
        )
    teile = urlsplit(uri)
    if "@" in teile.netloc:
        raise OAuthFehler("invalid_redirect_uri", "redirect_uri darf keinen Benutzerteil enthalten")
    try:
        _ = teile.port
    except ValueError:
        raise OAuthFehler("invalid_redirect_uri", "redirect_uri hat einen ungültigen Port") from None
    return teile


def _ist_loopback(teile: SplitResult) -> bool:
    return teile.scheme.lower() == "http" and (teile.hostname or "") in _LOOPBACK


def _vergleichsform(teile: SplitResult, *, port_frei: bool) -> tuple[str, str, int | None, str, str]:
    """Schema und Host klein, Standardport weg; Pfad und Query exakt."""
    schema = teile.scheme.lower()
    port = teile.port
    if port_frei or (schema == "https" and port == 443) or (schema == "http" and port == 80):
        port = None
    return (schema, teile.hostname or "", port, teile.path, teile.query)


def _mit_port(teile: SplitResult, port: int | None) -> str:
    """Die registrierte Loopback-Adresse mit dem Port, auf dem der Client gerade lauscht."""
    ort = teile.netloc if teile.port is None else teile.netloc[: teile.netloc.rfind(":")]
    if port is not None:
        ort = f"{ort}:{port}"
    return urlunsplit((teile.scheme, ort, teile.path, teile.query, ""))


def rueckspruch_erlaubt(vorgelegt: str, registriert: list[str]) -> str | None:
    """Wohin zurückgeleitet wird — die **registrierte** Adresse, oder ``None``.

    **Exakter Vergleich nach Normalisierung — kein Präfix, kein Platzhalter.**
    Das ist die Stelle, an der OAuth am häufigsten aufgebrochen wird: Wer
    „beginnt mit" prüft, lässt `https://app.example.com.angreifer.test`
    durch; wer `*` erlaubt, verschenkt jeden Code. Verglichen werden Schema,
    Host, Port, Pfad **und Query**; eine abweichende Query ist eine andere
    Adresse.

    Normalisiert wird trotzdem, weil sonst `https://App.Example.com/cb` und
    `https://app.example.com:443/cb` als verschieden gelten — dieselbe Adresse
    in anderer Schreibweise, und der Kunde sucht stundenlang.

    **Loopback** (``http`` auf ``localhost``, ``127.0.0.1``, ``::1``): Der Port
    ist frei (RFC 8252 §7.3) — ein lokaler Client lauscht auf dem Port, den das
    System ihm gibt. Zurück kommt dann die registrierte Adresse mit dem
    vorgelegten Port.

    **Umgeleitet wird auf den Rückgabewert, nie auf die vorgelegte
    Zeichenkette.** ``None`` ist falsch-artig wie früher ``False``;
    ``if not rueckspruch_erlaubt(...)`` bleibt richtig.

    Abgewiesen mit :class:`OAuthFehler` (``invalid_redirect_uri``): Fragment
    (RFC 6749 §3.1.2, nicht abgeschnitten), Backslash, Leer- und
    Steuerzeichen, Benutzerteil, ungültiger Port.
    """
    if "#" in vorgelegt:
        raise OAuthFehler(
            "invalid_redirect_uri", "redirect_uri darf kein Fragment enthalten"
        )
    teile = _zerlegen(vorgelegt)
    if not registriert or not teile.hostname:
        return None
    lokal = _ist_loopback(teile)
    ziel = _vergleichsform(teile, port_frei=lokal)
    for eintrag in registriert:
        if "#" in eintrag:
            continue
        try:
            reg = _zerlegen(eintrag)
        except OAuthFehler:
            # Ein Eintrag, der heute nicht mehr durch die Registrierung käme, passt auf nichts.
            continue
        if _vergleichsform(reg, port_frei=lokal and _ist_loopback(reg)) != ziel:
            continue
        return _mit_port(reg, teile.port) if lokal else eintrag
    return None


def _ist_sicher(uri: str) -> bool:
    """HTTPS — oder Loopback, wo es keine Leitung zum Abhören gibt.

    `http://localhost:1234/cb` ist der Weg, den lokale Clients (Claude
    Desktop) nehmen müssen: Sie haben kein Zertifikat. Ein `http` auf einen
    fremden Host wäre dagegen ein Code im Klartext über fremde Netze.
    """
    teile = urlsplit(uri)
    if not teile.hostname:
        return False
    if teile.scheme == "https":
        return True
    return teile.scheme == "http" and teile.hostname in _LOOPBACK


# ── Autorisierungscode ─────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Autorisierungscode:
    klartext: str
    hash: str


def code_erzeugen() -> Autorisierungscode:
    """Ein Code samt Hash.

    Gespeichert wird nur der Hash — derselbe Gedanke wie beim API-Schlüssel:
    Wer die Datenbank liest, soll damit keinen Zugang einlösen können.
    """
    klartext = secrets.token_urlsafe(32)
    return Autorisierungscode(
        klartext=klartext,
        hash=hashlib.sha256(klartext.encode("ascii")).hexdigest(),
    )


def code_gueltig(
    *, ausgestellt: datetime, jetzt: datetime, eingeloest: bool
) -> bool:
    """Ob ein Code noch eingelöst werden darf.

    Einmal und kurz. Ein Code, der zweimal gilt, ist ein zweiter Zugang; einer,
    der lange gilt, ist ein Zugang für jeden, der die Browser-Historie sieht.

    Ein bereits eingelöster Code ist nicht nur ungültig — nach RFC 6749
    §4.1.2 soll der Server dann **alle** aus ihm entstandenen Token
    widerrufen. Das kann diese Funktion nicht tun; sie sagt nur, dass der Fall
    eingetreten ist, und der Aufrufer muss handeln.
    """
    if eingeloest:
        return False
    if ausgestellt.tzinfo is None or jetzt.tzinfo is None:
        raise OAuthFehler(
            "invalid_grant", "Zeitstempel ohne Zeitzone — der Vergleich wäre geraten"
        )
    return jetzt - ausgestellt < CODE_LEBENSDAUER


# ── Geltungsbereiche ───────────────────────────────────────────────────────


def scopes_eingrenzen(
    *, angefragt: list[str], erlaubt: set[str], zugestimmt: set[str] | None = None
) -> list[str]:
    """Was am Ende im Token steht.

    Drei Grenzen, alle nach unten: Was der Client anfragt, was die Person
    überhaupt darf, und — sofern es einen Zustimmungsdialog gab — was sie
    tatsächlich angehakt hat.

    **Nie mehr, nie stillschweigend.** Fragt ein Client etwas an, das die
    Person nicht darf, wird der Rest erteilt und das Übrige fällt weg
    (RFC 6749 §3.3 lässt das ausdrücklich zu). Fällt dabei ALLES weg, ist das
    ein Fehler und kein leeres Token: Ein Zugang ohne jeden Geltungsbereich
    sieht aus wie einer, der funktioniert, und kann nichts.
    """
    if not angefragt:
        raise OAuthFehler("invalid_scope", "Keine Geltungsbereiche angefragt")

    ergebnis = set(angefragt) & erlaubt
    if zugestimmt is not None:
        ergebnis &= zugestimmt
    if not ergebnis:
        raise OAuthFehler(
            "invalid_scope",
            f"Von {sorted(angefragt)} bleibt nichts übrig — der Zugang wäre leer.",
        )
    return sorted(ergebnis)


def scope_abweichungen(
    *,
    schluessel: Iterable[str],
    oauth: Iterable[str],
    nur_schluessel: Mapping[str, str] | None = None,
    nur_oauth: Mapping[str, str] | None = None,
) -> list[str]:
    """Wo OAuth-Freigabe und API-Schlüssel verschiedene Rechte kennen — leer = gleich.

    Ein Connector (claude.ai) und ein Schlüssel (n8n, Skript) sollen dieselben
    Tools erreichen können. Kennt eine Seite einen Scope, den die andere nicht
    hat, sind die Tools dahinter über einen der beiden Wege unerreichbar — ohne
    dass ein Test rot wird.

    Eine Abweichung ist erlaubt, wenn sie **benannt und begründet** ist:
    ``nur_schluessel={"admin": "…"}`` bzw. ``nur_oauth={…}``. Eine leere
    Begründung zählt nicht; eine Ausnahme für einen Scope, den es auf beiden
    Seiten gibt (oder auf keiner), ist selbst eine Abweichung — sonst bleibt sie
    nach dem Angleichen als toter Freibrief stehen.
    """
    key = set(schluessel)
    oa = set(oauth)
    ausnahmen_key = dict(nur_schluessel or {})
    ausnahmen_oauth = dict(nur_oauth or {})
    fehler: list[str] = []
    for scope in sorted(key - oa):
        if not (ausnahmen_key.get(scope) or "").strip():
            fehler.append(f"{scope!r}: API keys can carry it, OAuth grants cannot")
    for scope in sorted(oa - key):
        if not (ausnahmen_oauth.get(scope) or "").strip():
            fehler.append(f"{scope!r}: OAuth grants can carry it, API keys cannot")
    for scope in sorted(ausnahmen_key):
        if scope not in key - oa:
            fehler.append(f"{scope!r}: listed as key-only, but it is not (stale exception)")
    for scope in sorted(ausnahmen_oauth):
        if scope not in oa - key:
            fehler.append(f"{scope!r}: listed as OAuth-only, but it is not (stale exception)")
    return fehler


# ── Dynamic Client Registration (RFC 7591) ─────────────────────────────────

#: Ein Client-Name, den man einem Menschen zeigen kann.
_NAME_RE = re.compile(r"^[\w \-.()/+]{1,120}$", re.UNICODE)


def client_metadaten_pruefen(metadaten: dict) -> dict:
    """Eine Registrierung annehmen — oder begründet ablehnen.

    **DCR ist ein offener Endpunkt.** Jeder darf sich registrieren; das ist der
    Sinn (claude.ai tut es unaufgefordert). Genau deshalb wird hier streng
    geprüft: Was hier durchkommt, steht später in einem Zustimmungsdialog vor
    einem Menschen, der dem Namen glaubt.

    Geprüft wird, was Schaden anrichten kann:

    * mindestens eine Rücksprungadresse, und jede davon sicher
    * ein anzeigbarer Name ohne Steuerzeichen — sonst steht im Dialog etwas
      anderes, als der Nutzer liest
    * nur der Ablauf, den wir unterstützen (`authorization_code`)

    Zurück kommt die geprüfte Fassung, nicht die eingereichte: Was nicht
    geprüft wurde, wird auch nicht übernommen.
    """
    uris = metadaten.get("redirect_uris")
    if not isinstance(uris, list) or not uris:
        raise OAuthFehler("invalid_redirect_uri", "redirect_uris fehlt oder ist leer")
    if len(uris) > 10:
        raise OAuthFehler(
            "invalid_redirect_uri", f"{len(uris)} Rücksprungadressen — höchstens 10"
        )

    geprueft: list[str] = []
    for uri in uris:
        if not isinstance(uri, str) or not uri.strip():
            raise OAuthFehler("invalid_redirect_uri", "Leere Rücksprungadresse")
        if "#" in uri:
            raise OAuthFehler(
                "invalid_redirect_uri", f"Fragment in {uri!r} (RFC 6749 §3.1.2)"
            )
        _zerlegen(uri.strip())
        if not _ist_sicher(uri):
            raise OAuthFehler(
                "invalid_redirect_uri",
                f"{uri!r} ist weder HTTPS noch Loopback — der Code liefe im "
                f"Klartext über fremde Netze.",
            )
        geprueft.append(uri.strip())

    name = str(metadaten.get("client_name", "")).strip()
    if not _NAME_RE.match(name):
        # Ein Name mit Zeilenumbruch oder Steuerzeichen kann im
        # Zustimmungsdialog etwas anderes vortäuschen, als er ist.
        raise OAuthFehler(
            "invalid_request",
            "client_name fehlt oder enthält Zeichen, die im Dialog täuschen könnten",
        )

    typen = metadaten.get("grant_types") or ["authorization_code"]
    if set(typen) - {"authorization_code", "refresh_token"}:
        raise OAuthFehler(
            "invalid_request",
            f"Nicht unterstützter Ablauf: {sorted(set(typen))}. "
            f"Nur authorization_code (mit PKCE) und refresh_token.",
        )

    return {
        "client_name": name,
        "redirect_uris": geprueft,
        "grant_types": sorted(set(typen)),
        # OAuth 2.1: öffentliche Clients ohne Geheimnis, dafür mit PKCE. Ein
        # Geheimnis in einer Desktop-Anwendung ist keines.
        "token_endpoint_auth_method": "none",
    }


# ── Zustimmungsdialog ──────────────────────────────────────────────────────
#
# Der Name eines Clients ist frei gewählt; die Rücksprungadresse ist das, was
# zählt — dorthin geht der Code. Der Dialog zeigt deshalb das Ziel als
# Hauptangabe und den Namen nur als Nebenangabe.

#: Ziel-Hosts, die als „bekannt“ gekennzeichnet werden, mit dem Namen, der dann
#: statt des selbst gewählten erscheint. Exakter Host über HTTPS, keine
#: Subdomains. Fest im Code, nicht je App einstellbar — eine Erweiterung ist
#: eine Entscheidung für die ganze Flotte.
BEKANNTE_ZIELE: Mapping[str, str] = MappingProxyType(
    {
        "claude.ai": "Claude",
        "claude.com": "Claude",
    }
)

#: Das Ziel steht in :data:`BEKANNTE_ZIELE`.
ZIEL_BEKANNT = "bekannt"
#: Loopback: ein Programm auf dem Gerät der Person — welches, weiß der Server nicht.
ZIEL_LOKAL = "lokal"
#: Alles andere. Der Dialog sagt das ausdrücklich.
ZIEL_NICHT_GEPRUEFT = "nicht_geprueft"

#: Länger wird ein selbst gewählter Name im Dialog nicht gezeigt.
NAME_ANZEIGE_MAX = 40

#: Namen, die ein Client mit unbekanntem Ziel nicht tragen darf. Verglichen
#: wird über ein Skelett (Groß/klein, Akzente, Ziffern statt Buchstaben).
#: Trägt er einen trotzdem, entfällt der Name im Dialog — das Ziel bleibt.
VERWECHSELBARE_NAMEN: frozenset[str] = frozenset(
    {"claude", "anthropic", "chatgpt", "openai", "gemini", "google", "microsoft", "copilot", "apple"}
)

#: Zeichen außer lateinischen Buchstaben und Ziffern, die ein Name tragen darf.
_NAME_ZEICHEN = frozenset(" -._()/+&'")

_AEHNLICH = str.maketrans(
    {"0": "o", "1": "l", "i": "l", "|": "l", "!": "l", "3": "e", "4": "a", "5": "s", "$": "s", "@": "a", "7": "t", "8": "b"}
)

#: Codes in :attr:`Zustimmungsanzeige.name_hinweis` — für die App, nie als Text für Menschen.
NAME_ENTFAELLT_ZEICHEN = "oauth:name_zeichen"
NAME_ENTFAELLT_VERWECHSLUNG = "oauth:name_verwechselbar"
NAME_GEKUERZT = "oauth:name_gekuerzt"


@dataclass(frozen=True, slots=True)
class Zustimmungsanzeige:
    """Was der Zustimmungsdialog zeigen MUSS."""

    #: Der Host, an den der Code geht (ASCII; internationalisierte Namen als
    #: ``xn--…``). Die Hauptangabe des Dialogs.
    ziel: str
    #: :data:`ZIEL_BEKANNT`, :data:`ZIEL_LOKAL` oder :data:`ZIEL_NICHT_GEPRUEFT`.
    ziel_status: str
    #: Der Name aus :data:`BEKANNTE_ZIELE`, wenn das Ziel bekannt ist.
    ziel_name: str | None
    #: Der selbst gewählte Name, entschärft — oder ``None``, wenn er entfällt.
    #: Nur als Nebenangabe zeigen, nie als Überschrift.
    name: str | None
    #: Warum der Name fehlt oder gekürzt ist (``oauth:…``), sonst ``None``.
    name_hinweis: str | None


def _skelett(text: str) -> str:
    zerlegt = unicodedata.normalize("NFKD", text).casefold()
    ohne_akzente = "".join(z for z in zerlegt if not unicodedata.combining(z))
    angeglichen = ohne_akzente.translate(_AEHNLICH).replace("rn", "m").replace("vv", "w")
    return "".join(z for z in angeglichen if z.isalnum())


def _erlaubtes_namenszeichen(zeichen: str) -> bool:
    if zeichen in _NAME_ZEICHEN or zeichen in "0123456789":
        return True
    return zeichen.isalpha() and unicodedata.name(zeichen, "").startswith("LATIN ")


def _ascii_host(host: str) -> str:
    if host.isascii():
        return host
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        raise OAuthFehler("invalid_redirect_uri", "Host der redirect_uri ist nicht darstellbar") from None


def zustimmung_anzeige(*, client_name: str, redirect_uri: str) -> Zustimmungsanzeige:
    """Was der Dialog zeigt, bevor eine Person einem Client Zugang gibt.

    ``redirect_uri`` ist die Adresse, die :func:`rueckspruch_erlaubt`
    zurückgegeben hat. **Hauptangabe ist ihr Host** — dorthin geht der Code.
    Ist er bekannt, erscheint der Name aus :data:`BEKANNTE_ZIELE`, und der
    selbst gewählte entfällt. Sonst wird der selbst gewählte Name entschärft:
    NFKC, Leerraum zusammengefasst, nur lateinische Buchstaben, Ziffern und
    wenige Satzzeichen (sonst entfällt er — ein kyrillisches „а“ sieht aus wie
    ein lateinisches), nie ein Name, der wie einer aus
    :data:`VERWECHSELBARE_NAMEN` aussieht, höchstens :data:`NAME_ANZEIGE_MAX`
    Zeichen.
    """
    teile = _zerlegen(redirect_uri)
    if not teile.hostname:
        raise OAuthFehler("invalid_redirect_uri", "redirect_uri ohne Host")
    ziel = _ascii_host(teile.hostname)
    if ziel in BEKANNTE_ZIELE and teile.scheme.lower() == "https":
        return Zustimmungsanzeige(ziel, ZIEL_BEKANNT, BEKANNTE_ZIELE[ziel], None, None)
    status = ZIEL_LOKAL if _ist_loopback(teile) else ZIEL_NICHT_GEPRUEFT

    name = " ".join(unicodedata.normalize("NFKC", client_name).split())
    if not name:
        return Zustimmungsanzeige(ziel, status, None, None, None)
    if not all(_erlaubtes_namenszeichen(z) for z in name):
        return Zustimmungsanzeige(ziel, status, None, None, NAME_ENTFAELLT_ZEICHEN)
    skelett = _skelett(name)
    if any(_skelett(geschuetzt) in skelett for geschuetzt in VERWECHSELBARE_NAMEN):
        return Zustimmungsanzeige(ziel, status, None, None, NAME_ENTFAELLT_VERWECHSLUNG)
    if len(name) > NAME_ANZEIGE_MAX:
        gekuerzt = name[: NAME_ANZEIGE_MAX - 1].rstrip() + "…"
        return Zustimmungsanzeige(ziel, status, None, gekuerzt, NAME_GEKUERZT)
    return Zustimmungsanzeige(ziel, status, None, name, None)


# ── Grenzen der offenen Registrierung ──────────────────────────────────────

#: Name des Eimers für die Registrierung (RFC 7591) in ``rate_limit.LIMITS``,
#: gezählt je ``besucher_adresse.Besucher.herkunft``. Die Zählung macht
#: ``rate_limit``; hier stehen nur Name und Werte.
REGISTRIERUNG_EIMER = "oauth_registrierung"
#: Registrierungen je Herkunft im Fenster. Großzügig, weil eine Plattform für
#: alle ihre Nutzer aus wenigen Adressen registriert; eng genug, dass niemand
#: die Client-Tabelle in einer Stunde füllt.
REGISTRIERUNG_LIMIT = 20
REGISTRIERUNG_FENSTER_SEKUNDEN = 3600

#: Ein Client, über den nie ein Code ausgestellt wurde, verschwindet nach
#: dieser Frist. Die Registrierung ist offen; ohne Aufräumen ist sie ein
#: Speicher-Endpunkt für jeden. Ein echter Client registriert sich neu.
UNBENUTZT_FRIST = timedelta(days=7)


def client_aufraeumen(*, angelegt: datetime, zuletzt_benutzt: datetime | None, jetzt: datetime) -> bool:
    """Ob ein Client gelöscht wird: nie benutzt und mindestens :data:`UNBENUTZT_FRIST` alt.

    „Benutzt“ heißt: Über ihn wurde mindestens einmal ein Code ausgestellt —
    die App setzt ``zuletzt_benutzt`` dann. Ein benutzter Client wird hier nie
    aufgeräumt; seine Freigaben widerruft die Person selbst.
    """
    if angelegt.tzinfo is None or jetzt.tzinfo is None or (
        zuletzt_benutzt is not None and zuletzt_benutzt.tzinfo is None
    ):
        raise ValueError("oauth:zeit_ohne_zone")
    return zuletzt_benutzt is None and jetzt - angelegt >= UNBENUTZT_FRIST
