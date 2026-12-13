# apps121-core

Geteilte Regel-Module der 121-Apps-Flotte. **Reine stdlib** — kein
SQLAlchemy, kein Stripe, kein FastAPI.

```bash
pip install "apps121-core @ git+https://github.com/croeck-pixel/121apps-core.git@main"
```

```python
from apps121_core.gutschein_regeln import pruefen, provision
```

## Warum es das gibt

Die Module beantworten Fragen, die in mehreren Anwendungen **gleich**
beantwortet werden müssen — ob ein Gutscheincode gilt, wie eine Provision
gerechnet wird, wie ein API-Schlüssel aussieht, welches Land zu einer
IP gehört.

Als Kopie verteilt, laufen solche Regeln auseinander: derselbe Baustein liegt
bald in mehreren Fassungen vor, und kein Paar ist mehr identisch. Wo Geld an
der Logik hängt — Rabatt, Beteiligung, Auszahlung — ist das keine Option: eine
Anwendung, die eine halbe Korrektur mitnimmt, rechnet ab da anders ab als die
anderen, und niemand sieht es.

## Der Zuschnitt

**Hier stehen Entscheidungen, nicht Speicher.** Die Tabellen bleiben in der
jeweiligen Anwendung — sie heißen überall anders, und ein gemeinsames
Speichermodul wäre in jeder zweiten falsch. Ein Modul bekommt die Tatsachen
übergeben und gibt eine Entscheidung zurück.

Ablehnungsgründe sind **Maschinencodes**, keine Sätze (`code_expired`,
nicht „Dieser Code ist abgelaufen"): diese Schicht kennt weder Sprache noch
Tonfall des Kunden.

## Module

Beschreibung je Modul in [`MODULE.md`](MODULE.md).

## Tests

```bash
pip install -r tests/requirements-ci.txt
python -m pytest tests/ -q
```

Die Redis-Tests von `rate_limit` laufen gegen ein echtes Redis
(`GLEICHZEITIG_TEST_REDIS_URL`, z. B. `redis://localhost:6379/15`). Ohne die
Variable werden sie lokal übersprungen; in der CI scheitern sie dann. Die
Tests leeren die Datenbank nicht, jeder räumt seine eigenen Schlüssel weg.
