"""Woher das Access-Token einer Anfrage kommt — EINE Antwort für alle Leser.

Spec: ``docs/FLEET_ADMIN_SPEC.md`` §2.2 Punkt 2.

Warum es das gibt
-----------------
Wer ein Token ansieht, muss es dort suchen, wo auch die Auth-Dependency sucht.
Liest die Dependency Header UND Cookie, eine Schreibsperre oder ein Protokoll
aber nur den Header, dann lässt die Dependency eine Anfrage mit HttpOnly-Cookie
herein, und die Sperre sieht „kein Token“ — sie greift für genau diese
Anfragen nicht. Ein Test, der immer einen Header schickt, bleibt dabei grün.

Das Problem ist keine falsche Zeile, sondern **zwei Stellen, die dieselbe Frage
beantworten**. Deshalb gibt es hier keine Sperre, sondern die Frage selbst: die
Auth-Dependency UND jede Middleware, die ein Token ansieht (Write-Guard,
Protokoll, Rate-Limit je Nutzer), rufen :func:`token_der_anfrage`. Dann können
sie nicht mehr auseinanderlaufen.

Reihenfolge: Header vor Cookie. Ein ausdrücklich gesetzter Header ist die
Absicht des Aufrufers (API-Client, Test, MCP-Schlüssel); das Cookie schickt der
Browser ungefragt mit.

Nur stdlib — die App reicht Header- und Cookie-Wert herein, das Modul kennt
weder Starlette noch FastAPI.
"""

from __future__ import annotations

__all__ = ["token_der_anfrage"]


def token_der_anfrage(authorization: str | None, cookie: str | None) -> str | None:
    """Das Access-Token aus ``Authorization: Bearer …`` oder, sonst, dem Cookie.

    ``authorization`` ist der rohe Header-Wert, ``cookie`` der Wert des
    Access-Token-Cookies der App (Name pro App, z. B. ``access_token``).
    Ein Header, der kein Bearer ist (``Basic …``), zählt nicht als Token — das
    Cookie wird dann trotzdem gelesen. Leere Werte sind kein Token.
    """
    if authorization:
        teile = authorization.strip().split(None, 1)
        if len(teile) == 2 and teile[0].lower() == "bearer" and teile[1].strip():
            return teile[1].strip()
    if cookie and cookie.strip():
        return cookie.strip()
    return None
