"""Refresh-Token-Rotation: was tun, wenn der vorgelegte Token nicht der aktuelle ist?

FLOTTENWEIT IDENTISCH — nicht pro App editieren (Regel #24).
Quelle: 121apps-foundation/packages/core-py/refresh_rotation.py

Flottenweit identische Entscheidungsregel. Beschlossen am 2026-07-31, nachdem
dieselbe Fehlklasse in paperball-finance an einem Tag fünf Zwangs-Logouts
erzeugt hat.

Warum nur die ENTSCHEIDUNG und nicht die Speicherung
----------------------------------------------------
Die Apps legen Sitzungen unterschiedlich ab: als Hash des Tokens oder als
Kennung des JWT, über ein synchrones oder asynchrones ORM oder mit SQL direkt,
für eine oder zwei Anmeldeflächen. Den Stand je App führt `docs/ROLLOUT.md`
im Fundament („Refresh-Rotation — Karenzfenster je App").

Ein gemeinsames Speicher-Modul müsste all das abbilden und wäre in jeder App
falsch. Der Fehler saß aber ohnehin nicht in der Speicherung, sondern in der
Bewertung: jeder nicht-aktuelle Token galt als Diebstahl, und die Reaktion
darauf war der Widerruf **aller** Sitzungen des Nutzers.

Dieses Modul besitzt deshalb die Regel, die App besitzt ihre Tabellen. Die App
ermittelt drei Tatsachen und bekommt eine Entscheidung zurück. Was sie danach
antwortet und wie sie die drei Tatsachen ermittelt, steht in den Hinweisen am
Ende dieser Datei — dort lagen die Fehler, die die Regel allein nicht verhindert.

Was schiefging (Belege aus Prod)
--------------------------------
Drei völlig legitime Fälle landeten im Diebstahls-Zweig:

1. Zwei Tabs erneuern gleichzeitig — der zweite kommt mit dem Token an, den der
   erste Sekundenbruchteile vorher abgelöst hat.
2. Retry nach einem Netzwerk-Aussetzer: der Server hat rotiert, die Antwort kam
   nie an, der Browser versucht es mit dem alten Token erneut.
3. Ein altes Cookie einer längst beendeten Sitzung.

Am 28.07.2026 standen in `security_audit_logs` sechs Diebstahls-Alarme, kein
einziger echt; zwei davon in derselben Sekunde — die Signatur zweier Tabs.

Nebenbefund: der pauschale Massenwiderruf war zugleich ein Abmelde-Hebel. Wer
irgendeinen alten, noch nicht abgelaufenen Refresh-Token besaß, konnte den
Nutzer beliebig oft aus allen Geräten werfen.

Die Regel
---------
Ein Signal, das sich nicht authentifizieren lässt, darf keine destruktive
Massenaktion auslösen. Erkennung behalten, Reaktion proportional machen.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

# Wie lange ein soeben abgelöster Token noch gilt. Lang genug für parallele
# Tabs und einen Retry, kurz genug, dass ein wirklich gestohlener Token nicht
# nennenswert länger nutzbar bleibt.
DEFAULT_GRACE_SECONDS = 60


class RefreshDecision(str, Enum):
    """Was die App mit diesem Refresh-Versuch tun soll."""

    #: Regulär: neuen Token ausstellen, alten als Vorgänger merken.
    ROTATE = "rotate"

    #: Paralleler Aufruf innerhalb der Karenz. Neuen Access-Token ausstellen —
    #: und sonst nichts: NICHT erneut rotieren, keinen Refresh-Token ausgeben
    #: oder zurückgeben, das Refresh-Cookie nicht anfassen. Siehe Hinweis 1 unten.
    ACCEPT_WITHIN_GRACE = "accept_within_grace"

    #: Ein Token dieser Sitzung, dessen Karenz abgelaufen ist. Das ist echte
    #: Wiederverwendung → NUR diese Sitzung widerrufen, nicht alle Geräte.
    REVOKE_THIS_SESSION = "revoke_this_session"

    #: Gänzlich unbekannt (abgelaufene oder längst beendete Sitzung).
    #: Protokollieren, diesen einen Aufruf ablehnen, sonst nichts anfassen.
    REJECT_ONLY = "reject_only"


@dataclass(frozen=True)
class RefreshOutcome:
    decision: RefreshDecision
    #: Kurzer Grund für das Audit-Log — bewusst maschinenlesbar und stabil.
    audit_code: str | None = None

    @property
    def is_ok(self) -> bool:
        return self.decision in (RefreshDecision.ROTATE, RefreshDecision.ACCEPT_WITHIN_GRACE)


def decide_refresh(
    *,
    matches_current: bool,
    matches_previous: bool = False,
    seconds_since_rotation: float | None = None,
    grace_seconds: int = DEFAULT_GRACE_SECONDS,
) -> RefreshOutcome:
    """Bewertet einen vorgelegten Refresh-Token.

    Die App ermittelt die drei Tatsachen aus ihrer eigenen Speicherung:

    ``matches_current``
        Der Token ist der aktuell gültige dieser Sitzung.
    ``matches_previous``
        Der Token ist der zuletzt abgelöste dieser Sitzung. Wer nur einen
        aktuellen Wert speichert, übergibt hier ``False`` — dann gibt es keine
        Karenz, aber immer noch keinen Massenwiderruf.
    ``seconds_since_rotation``
        Alter der letzten Rotation. ``None`` heißt „unbekannt" und wird
        vorsichtig als *außerhalb* der Karenz gewertet: lieber eine Sitzung zu
        viel widerrufen als einen gestohlenen Token unbegrenzt gelten lassen.

    Reihenfolge zählt: ``matches_current`` gewinnt immer, damit ein Token, der
    zugleich als Vorgänger geführt wird, nicht in der Karenz landet.
    """
    if matches_current:
        return RefreshOutcome(RefreshDecision.ROTATE)

    if matches_previous:
        innerhalb = (
            seconds_since_rotation is not None
            and 0 <= seconds_since_rotation <= grace_seconds
        )
        if innerhalb:
            return RefreshOutcome(RefreshDecision.ACCEPT_WITHIN_GRACE)
        return RefreshOutcome(
            RefreshDecision.REVOKE_THIS_SESSION, audit_code="refresh_token_reuse"
        )

    return RefreshOutcome(RefreshDecision.REJECT_ONLY, audit_code="refresh_token_unknown")


# ---------------------------------------------------------------------------
# Hinweise für Implementierende — vier Denkfallen, alle real aufgetreten
# ---------------------------------------------------------------------------
#
# 1. Bei ACCEPT_WITHIN_GRACE gibt es NUR einen neuen Access-Token
# ---------------------------------------------------------------
#
# Kein zweites Rotieren, kein Refresh-Token in der Antwort, kein Refresh- und
# kein CSRF-Cookie. Der Client behält, was er hat.
#
# Nicht erneut rotieren, weil sich zwei Rotationen überholen: Tab A bekommt T1,
# Tab B bekommt T2, gespeichert ist nur noch T2. Kommt die Antwort von A zuletzt
# an, trägt der Browser einen Token, der weder aktuell noch Vorgänger ist.
#
# Das Refresh-Cookie nicht anfassen, weil zwei Tabs EINES Browsers sich einen
# Cookie-Speicher teilen und die Antwort gewinnt, die zuletzt ankommt. Die
# Karenz-Antwort entsteht erst, nachdem die Rotation gespeichert ist — sie kommt
# deshalb meist als zweite an. Was immer sie ins Refresh-Cookie schreibt,
# überschreibt den eben rotierten Token:
#
# * Ein frisch erzeugter Token, dessen Kennung nirgends gespeichert ist: beim
#   nächsten Erneuern ist er unbekannt (REJECT_ONLY), die Person ist abgemeldet
#   und die Sitzung bleibt als aktive Zeile liegen. So in 121suite — drei
#   Sitzungen in drei Tagen, behoben am 28.11.2026 (marketing-app#732).
# * Der MITGESCHICKTE Token, „unverändert zurückgegeben". So stand es bis zum
#   28.11.2026 in diesem Hinweis, und so hatten es fünf Apps gebaut. Dieser
#   Token ist nur noch der Vorgänger und gilt bis zum Ende der Karenz. Das
#   nächste Erneuern kommt aber erst, wenn der Access-Token abgelaufen ist,
#   also lange danach: REVOKE_THIS_SESSION, die Sitzung ist beendet.
#
# Dasselbe gilt für Clients, die Tokens im Antwortkörper bekommen: die
# Karenz-Antwort enthält keinen Refresh-Token, und der Client lässt seinen
# gespeicherten stehen.
#
# Geht die Antwort der Rotation ganz verloren (Netzaussetzer), behält der
# Client den alten Token. Er gilt bis zum Ende der Karenz, danach endet die
# Sitzung. Das ist gewollt: Wer in der Karenz den AKTUELLEN Token nachreicht,
# händigt ihn jedem aus, der den Vorgänger besitzt.
#
# Woran man den Fehler in der Sitzungstabelle erkennt: `last_used_at` liegt
# wenige Millisekunden nach `rotated_at`, danach wurde die Sitzung nie wieder
# benutzt. Und woran man ihn im Test NICHT erkennt: an zwei Clients mit je
# eigenem Cookie-Speicher. Der Test braucht EINEN Speicher, in den beide
# Antworten nacheinander geschrieben werden.
#
# 2. Die Sitzungszeile beim Bewerten sperren
# ------------------------------------------
#
# `SELECT … FOR UPDATE` auf die Sitzungszeile, gehalten bis zum Commit der
# Rotation. Ohne Sperre lesen zwei gleichzeitige Anfragen denselben Token beide
# als den aktuellen und rotieren beide. Die zweite Rotation überschreibt die
# erste, deren Token damit weder aktuell noch Vorgänger ist — Falle 1 auf
# anderem Weg (nachgestellt in 121suite: von vier gleichzeitigen Anfragen
# rotierten zwei). Mit Sperre wartet die zweite Anfrage, findet den Token danach
# nur noch als Vorgänger und fällt in die Karenz: genau eine rotiert.
#
# Gesperrt wird jede Abfrage, die die drei Tatsachen liefert — die nach dem
# aktuellen Token ebenso wie die nach dem Vorgänger. Die wartende Anfrage muss
# die Zeile so sehen, wie sie NACH dem Commit der ersten aussieht.
#
# 3. Die Zeit erst NACH der gesperrten Abfrage lesen
# --------------------------------------------------
#
# `seconds_since_rotation` ist „jetzt" minus `rotated_at`. Wer „jetzt" vor der
# Abfrage liest und dann auf die Sperre wartet, hat einen Zeitpunkt VOR dem
# `rotated_at` der Anfrage, auf die er gewartet hat. Das Alter ist negativ,
# `decide_refresh` wertet es als außerhalb der Karenz — und beendet die Sitzung,
# statt die Karenz zu geben (nachgestellt in 121suite: 200, 401, 401, 401).
#
# Beide Zeiten aus derselben Uhr nehmen. In SQL ist `now()` der Beginn der
# Transaktion, nicht der Augenblick nach dem Warten: dort `clock_timestamp()`.
#
# 4. Nach dem Rotieren darf nichts mehr werfen
# --------------------------------------------
#
# Aus dem ersten Vorfall gelernt (finance PR #80): Wenn ein Endpoint den Token
# in der Datenbank rotiert UND Cookies setzt, darf danach nichts mehr werfen.
# Eine Ausnahme nach dem Rotieren verwirft das Response-Objekt samt
# Set-Cookie-Headern — der Server ist weiter, der Browser nicht, und beim
# nächsten Versuch sieht der alte Token wie Diebstahl aus. Genau das war die
# eigentliche Ursache der Logouts; das Karenzfenster hat sie nur abgemildert.
# Reihenfolge deshalb: erst alles bauen, was werfen kann, dann rotieren und
# Cookies setzen.
