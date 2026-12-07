"""Platzhalter überleben die Übersetzung — mechanisch, nicht auf Zuruf.

`t('watchlist.count', '{count} Wertpapiere', {count: 3})` ersetzt streng nach
NAMEN. Ein Übersetzer — Mensch wie Maschine — sieht in `{count}` aber ein Wort
und übersetzt es mit. Der Name passt dann nicht mehr, die Ersetzung greift nie,
und der Nutzer liest wörtlich „{compte} cours" statt „2.417 cours".

So sieht das aus, in jeder Sprache außer der, in der geprüft wird:

    fr {compte}   nl {geteld}   pl {liczba}   pt {contagem}
    es {contar}   no {telling}  da {antal}    it {conteggio}

Drei Schadensformen: umbenannter Platzhalter, gar kein Platzhalter mehr,
abweichende Anzahl. Oft fehlt sogar die schließende Klammer (`{Cursussen`,
`{Fuentes`, `{latencia: {latencia}ms`) — das sind dann **gar keine
Platzhalter mehr**, sie tauchen in keiner Platzhalter-Statistik auf und
brauchen einen eigenen Filter über die Klammerbilanz.

**Geprüft wird auf der Pivot-Sprache, kaputt sind die anderen.** Der Fehler
sitzt naturgemäß in den Sprachen, die niemand im Team liest — eine Stichprobe
auf der Pivot-Sprache beweist bei i18n gar nichts.

**Auch Englisch ist nicht immun**, nur unauffälliger: aus `${favoritesCount}`
wird `${favouritesCount}`. Wer „na, EN sieht gut aus“ als Beleg nimmt, hat
dieselbe Mechanik übersehen, nur in britischer Rechtschreibung.

**Eine Bitte ist keine Garantie.** Ein Satz im Prompt („Preserve any
placeholders like {count}“) schützt nichts; nur der mechanische Schutz
(`{x}` → `@@PLACEHOLDER_x@@` → zurück) tut es — für jeden Pfad, der Texte
übersetzen lässt, nicht nur für einen.

Deshalb liegt der Schutz hier und nicht in einer App: Jede App, die Texte durch
DeepL oder ein Modell schickt, braucht dieselben vier Zeilen (Regel #24).

Benutzung — der Anbieter sieht den Namen nie, und das Ergebnis wird gegengeprüft:

    from platzhalter import pruefen, schuetzen, wiederherstellen

    antwort = uebersetzen(schuetzen(quelltext), ziel="fr")
    text = pruefen(quelltext, wiederherstellen(antwort), key, "fr")

**Warum dieses Modul protokolliert, wo die anderen core-py-Bausteine nur
entscheiden:** Der Rückfall auf den Quelltext IST hier die Regel, und ein
stiller Rückfall wäre genau der Fehler, den das Modul verhindern soll
(Regel #7). Wer nur die Entscheidung will, ruft `platzhalter_von()` zweimal.

flottenweit identisch — nicht pro App editieren. Änderungen gehören ins
Fundament (`packages/core-py/platzhalter.py`) und werden von dort verteilt.
"""
import logging
import re

logger = logging.getLogger(__name__)

_PLATZHALTER = re.compile(r"\{(\w+)\}")
_GESCHUETZT = re.compile(r"@@PLACEHOLDER_(\w+)@@")


def platzhalter_von(text: str) -> set[str]:
    """Die Namen aller Platzhalter in einem Text."""
    return set(_PLATZHALTER.findall(text or ""))


def schuetzen(text: str) -> str:
    """`{name}` → `@@PLACEHOLDER_name@@`, damit kein Uebersetzer ihn anfasst."""
    return _PLATZHALTER.sub(r"@@PLACEHOLDER_\1@@", text or "")


def wiederherstellen(text: str) -> str:
    """`@@PLACEHOLDER_name@@` → `{name}`."""
    return _GESCHUETZT.sub(r"{\1}", text or "")


def pruefen(quelle: str, uebersetzung: str, key: str, sprache: str) -> str:
    """Gibt die Uebersetzung zurueck — oder die Quelle, wenn sie kaputt ist.

    Kein stiller Rueckfall (Regel #7): Wenn ein Uebersetzer die Platzhalter
    trotz Schutz verbogen hat, ist das ein Defekt und wird als ERROR geloggt.
    Sichtbarer Quelltext ist immer noch besser als ein `{compte}`, das nie
    ersetzt wird — der Nutzer sieht sonst Maschinerie statt einer Zahl.
    """
    if platzhalter_von(quelle) == platzhalter_von(uebersetzung):
        return uebersetzung
    logger.error(
        "Platzhalter verbogen: key=%s sprache=%s quelle=%r uebersetzung=%r — "
        "Uebersetzung verworfen, Quelltext bleibt stehen.",
        key, sprache, quelle, uebersetzung,
    )
    return quelle
