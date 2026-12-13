"""Selbsttest für das atomare Zählen in ``rate_limit`` (Prüfen und Eintragen in einem Schritt).

Warum es diese Tests gibt: Ein Fenster, das erst zählt und danach getrennt
einträgt, hält nur nacheinander eintreffende Aufrufe auf. Eine gleichzeitige
Salve liest überall denselben Stand „unter der Grenze“ und kommt vollständig
durch — der Fehler zeigt sich im Betrieb nie, weil Menschen nacheinander
klicken.

Zwei Hälften:

* **Schlüssel, Argumente, Auswertung** sind reine Funktionen und laufen immer.
* **Das Skript selbst** läuft gegen ein echtes Redis (``GLEICHZEITIG_TEST_REDIS_URL``,
  in der CI der Redis-Dienst des Test-Jobs). Ohne Adresse oder Redis wird
  lokal übersprungen, in der CI (``CI=true``) scheitert es laut. Die Tests
  leeren die Datenbank NICHT: Jeder Test benutzt eigene Schlüssel und räumt
  sie selbst weg.
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packages" / "core-py"))

import rate_limit as rl  # noqa: E402
from rate_limit import (  # noqa: E402
    ANTWORT_UNGUELTIG,
    ANTWORT_WIDERSPRUCH,
    FENSTER_SKRIPT,
    FREIGABE_SKRIPT,
    Fenster,
    RateLimitFehler,
    fenster,
    fenster_aufruf,
    fenster_leeren,
    quelltext_funde,
    schluessel,
)

JETZT = 1_000_000.0
URL = os.environ.get("GLEICHZEITIG_TEST_REDIS_URL")


# ---------------------------------------------------------------- IPv6 als /64


def test_ipv6_zaehlt_als_64er_netz():
    """Zwei Adressen desselben Anschlusses teilen sich einen Zähler."""
    a = schluessel("login", "2001:db8:1:2::1")
    b = schluessel("login", "2001:db8:1:2:ffff:ffff:ffff:ffff")
    assert a == b == "rl:login:2001:db8:1:2::/64"


def test_verschiedene_ipv6_anschluesse_bleiben_getrennt():
    assert schluessel("login", "2001:db8:1:2::1") != schluessel("login", "2001:db8:1:3::1")


def test_verpackte_ipv4_ist_ipv4():
    assert schluessel("login", "::ffff:203.0.113.7") == schluessel("login", "203.0.113.7")


@pytest.mark.parametrize("wert", ["203.0.113.9", "a1b2c3d4", "konto:42", "2001:db8::/64", "kein:ip:wert"])
def test_alles_andere_bleibt_wie_es_ist(wert):
    assert schluessel("login", wert) == f"rl:login:{wert}"


# ------------------------------------------------------------- der Aufruf


def test_aufruf_baut_skript_schluessel_und_argumente():
    a = fenster_aufruf([Fenster("rl:x:a", 3, 60)], jetzt=JETZT, mitglied="m1")
    assert a.befehl == (
        "EVAL", FENSTER_SKRIPT, 1, "rl:x:a",
        repr(JETZT), "m1", repr(JETZT - 60), "3", "60",
    )


def test_mitglied_ist_eindeutig():
    a = fenster_aufruf([fenster("login", "a")], jetzt=JETZT)
    b = fenster_aufruf([fenster("login", "a")], jetzt=JETZT)
    assert a.mitglied != b.mitglied
    assert a.mitglied.startswith(repr(JETZT))


def test_fenster_aus_limits():
    f = fenster("passwort_vergessen", "203.0.113.9")
    assert (f.schluessel, f.limit, f.fenster_sekunden) == ("rl:passwort_vergessen:203.0.113.9", 3, 3600)


def test_aufruf_ohne_fenster_oder_mit_doppeltem_schluessel_wirft():
    with pytest.raises(ValueError):
        fenster_aufruf([], jetzt=JETZT)
    with pytest.raises(ValueError):
        fenster_aufruf([Fenster("k", 1, 1), Fenster("k", 2, 2)], jetzt=JETZT)
    with pytest.raises(ValueError):
        Fenster("k", 0, 60)


def test_freigabe_und_leeren():
    a = fenster_aufruf([Fenster("k1", 3, 60), Fenster("k2", 5, 600)], jetzt=JETZT, mitglied="m")
    assert a.freigabe() == ("EVAL", FREIGABE_SKRIPT, 2, "k1", "k2", "m")
    assert fenster_leeren(Fenster("k1", 3, 60), Fenster("k2", 5, 600)) == ("DEL", "k1", "k2")
    with pytest.raises(ValueError):
        fenster_leeren()


# ------------------------------------------------------- die Auswertung


def aufruf(*fenster_):
    return fenster_aufruf(list(fenster_) or [Fenster("k", 3, 60)], jetzt=JETZT, mitglied="m")


def test_eingetragen_heisst_erlaubt_mit_mitglied():
    e = aufruf().auswerten([1, 1, repr(JETZT - 10)])
    assert e.erlaubt and e.verbleibend == 1 and e.retry_after == 0
    assert e.mitglied == "m" and e.treffer_je_fenster == (1,) and e.volle_fenster == ()


def test_nicht_eingetragen_heisst_abgewiesen_mit_wartezeit():
    e = aufruf().auswerten([0, 3, repr(JETZT - 10)])
    assert not e.erlaubt and e.retry_after == 50 and e.mitglied is None
    assert e.volle_fenster == ("k",)


def test_antwort_als_bytes_wie_ohne_decode_responses():
    e = aufruf().auswerten([0, 3, repr(JETZT - 10).encode()])
    assert e.retry_after == 50


def test_leeres_fenster_hat_keinen_zeitpunkt():
    assert aufruf().auswerten([1, 0, ""]).verbleibend == 2
    assert aufruf().auswerten([1, 0, b""]).verbleibend == 2


def test_mehrere_fenster_das_volle_entscheidet():
    a = aufruf(Fenster("weit", 10, 3600), Fenster("eng", 2, 60))
    e = a.auswerten([0, 4, repr(JETZT - 100), 2, repr(JETZT - 30)])
    assert not e.erlaubt and e.volle_fenster == ("eng",) and e.retry_after == 30
    ok = a.auswerten([1, 4, repr(JETZT - 100), 1, repr(JETZT - 30)])
    assert ok.erlaubt and ok.verbleibend == 0 and ok.treffer_je_fenster == (4, 1)


def test_wartezeit_ist_die_laengste_aller_vollen_fenster():
    a = aufruf(Fenster("a", 1, 60), Fenster("b", 1, 600))
    e = a.auswerten([0, 1, repr(JETZT - 10), 1, repr(JETZT - 10)])
    assert e.retry_after == 590


@pytest.mark.parametrize(
    "antwort",
    [None, [], [1, 1], [2, 1, ""], [True, 0, ""], [1, -1, ""], [1, "1", ""], [1, 1, ""], [1, 1, "abc"], [1, 1, 5]],
)
def test_unlesbare_antwort_wirft(antwort):
    with pytest.raises(RateLimitFehler) as fehler:
        aufruf().auswerten(antwort)
    assert fehler.value.code == ANTWORT_UNGUELTIG


@pytest.mark.parametrize("antwort", [[1, 3, repr(JETZT)], [0, 1, repr(JETZT)]])
def test_skript_und_regel_widersprechen_sich(antwort):
    """Eingetragen trotz vollem Fenster (oder abgewiesen trotz Platz) heißt:
    das Skript rechnet mit anderen Grenzen als die App. Laut, nie still."""
    with pytest.raises(RateLimitFehler) as fehler:
        aufruf().auswerten(antwort)
    assert fehler.value.code == ANTWORT_WIDERSPRUCH


# ------------------------------------------------------------ der Wächter


def test_waechter_findet_zaehlen_in_python():
    quelle = (
        "pipe.zremrangebyscore(key, '-inf', grenze)\n"
        "pipe.zcard(key)\n"
        "n = await r.zcard(key)  # zählen\n"
        "await r.execute_command('ZCARD', key)\n"
    )
    assert [f.zeile for f in quelltext_funde(quelle)] == [2, 3, 4]
    assert {f.code for f in quelltext_funde(quelle)} == {"rate_limit:nicht_atomar"}


def test_waechter_laesst_lua_und_kommentare_in_ruhe():
    quelle = (
        "SKRIPT = \"local n = redis.call('ZCARD', KEYS[1])\"\n"
        "# früher: pipe.zcard(key)\n"
        "antwort = await r.execute_command(*aufruf.befehl)\n"
    )
    assert quelltext_funde(quelle) == []


def test_der_baustein_selbst_ist_sauber():
    quelle = Path(rl.__file__).read_text(encoding="utf-8")
    assert quelltext_funde(quelle) == []


# --------------------------------------------------- gegen echtes Redis


@pytest_asyncio.fixture
async def r() -> AsyncIterator[object]:
    aioredis = pytest.importorskip("redis.asyncio")
    from redis.exceptions import ConnectionError as RedisConnectionError

    if not URL:
        if os.environ.get("CI") == "true":
            pytest.fail("GLEICHZEITIG_TEST_REDIS_URL fehlt in der CI")
        pytest.skip("GLEICHZEITIG_TEST_REDIS_URL nicht gesetzt (Wegwerf-Redis)")
    client = aioredis.from_url(URL, decode_responses=True)
    try:
        await client.ping()
    except (RedisConnectionError, OSError) as fehler:
        await client.aclose()
        if os.environ.get("CI") == "true":
            pytest.fail(f"Redis unter {URL} nicht erreichbar: {fehler}")
        pytest.skip(f"kein Redis unter {URL}")
    yield client
    await client.aclose()


@pytest_asyncio.fixture
async def k(r) -> AsyncIterator[str]:
    """Ein eigener Schlüssel-Präfix je Test; danach wird weggeräumt."""
    praefix = f"rltest:{uuid.uuid4().hex[:10]}"
    yield praefix
    async for name in r.scan_iter(f"{praefix}*"):
        await r.delete(name)


async def ausfuehren(r, aufruf_):
    return aufruf_.auswerten(await r.execute_command(*aufruf_.befehl))


async def test_gleichzeitige_salve_haelt_die_grenze(r, k):
    """50 gleichzeitige Aufrufe gegen „3 je Stunde“: genau drei kommen durch."""
    f = Fenster(f"{k}:mail", 3, 3600)
    ergebnisse = await asyncio.gather(
        *(ausfuehren(r, fenster_aufruf([f], jetzt=JETZT + i / 1000)) for i in range(50))
    )
    assert sum(e.erlaubt for e in ergebnisse) == 3
    assert await r.zcard(f.schluessel) == 3


async def test_mehrere_fenster_zaehlen_gemeinsam_oder_gar_nicht(r, k):
    """Ist eines voll, wird in KEINEM eingetragen — sonst fräße ein abgewiesener
    Aufruf das Kontingent des anderen Fensters."""
    weit, eng = Fenster(f"{k}:weit", 50, 3600), Fenster(f"{k}:eng", 2, 60)
    ergebnisse = await asyncio.gather(
        *(ausfuehren(r, fenster_aufruf([weit, eng], jetzt=JETZT + i / 1000)) for i in range(20))
    )
    assert sum(e.erlaubt for e in ergebnisse) == 2
    assert await r.zcard(weit.schluessel) == 2
    assert all(e.volle_fenster == (eng.schluessel,) for e in ergebnisse if not e.erlaubt)


async def test_abgewiesener_aufruf_wird_nicht_eingetragen(r, k):
    f = Fenster(f"{k}:x", 1, 60)
    assert (await ausfuehren(r, fenster_aufruf([f], jetzt=JETZT))).erlaubt
    for i in range(5):
        e = await ausfuehren(r, fenster_aufruf([f], jetzt=JETZT + 10 + i))
        assert not e.erlaubt
    assert await r.zcard(f.schluessel) == 1
    # Die Wartezeit wandert nicht mit: der älteste Eintrag steht still.
    assert e.retry_after == 60 - 14


async def test_abgelaufenes_faellt_heraus(r, k):
    f = Fenster(f"{k}:x", 2, 60)
    await ausfuehren(r, fenster_aufruf([f], jetzt=JETZT))
    await ausfuehren(r, fenster_aufruf([f], jetzt=JETZT + 30))
    assert not (await ausfuehren(r, fenster_aufruf([f], jetzt=JETZT + 59))).erlaubt
    e = await ausfuehren(r, fenster_aufruf([f], jetzt=JETZT + 61))
    assert e.erlaubt and e.treffer_je_fenster == (1,)
    assert await r.zcard(f.schluessel) == 2


async def test_schluessel_laeuft_ab(r, k):
    f = Fenster(f"{k}:x", 2, 60)
    await ausfuehren(r, fenster_aufruf([f], jetzt=JETZT))
    assert 0 < await r.ttl(f.schluessel) <= 60


async def test_belegen_pruefen_freigeben_zaehlt_nur_fehlschlaege(r, k):
    """Das Muster für Fehlversuche: vorher belegen, bei Erfolg freigeben.
    Gleichzeitige Versuche sehen keinen Platz, den ein anderer gerade prüft."""
    f = Fenster(f"{k}:fehl", 3, 900)
    for i in range(10):
        a = fenster_aufruf([f], jetzt=JETZT + i)
        e = await ausfuehren(r, a)
        assert e.erlaubt
        assert await r.execute_command(*a.freigabe()) == 1  # richtiger Code
    assert await r.zcard(f.schluessel) == 0
    aufrufe = [fenster_aufruf([f], jetzt=JETZT + 20 + i / 1000) for i in range(10)]
    ergebnisse = await asyncio.gather(*(ausfuehren(r, a) for a in aufrufe))
    assert sum(e.erlaubt for e in ergebnisse) == 3  # falsche Codes zählen


async def test_freigabe_nimmt_aus_allen_fenstern(r, k):
    a_, b_ = Fenster(f"{k}:a", 5, 60), Fenster(f"{k}:b", 5, 60)
    auf = fenster_aufruf([a_, b_], jetzt=JETZT)
    await ausfuehren(r, auf)
    assert await r.execute_command(*auf.freigabe()) == 2
    assert await r.zcard(a_.schluessel) == 0 and await r.zcard(b_.schluessel) == 0


async def test_fenster_leeren(r, k):
    f = Fenster(f"{k}:x", 1, 60)
    await ausfuehren(r, fenster_aufruf([f], jetzt=JETZT))
    assert not (await ausfuehren(r, fenster_aufruf([f], jetzt=JETZT + 1))).erlaubt
    await r.execute_command(*fenster_leeren(f))
    assert (await ausfuehren(r, fenster_aufruf([f], jetzt=JETZT + 2))).erlaubt


async def test_ohne_decode_responses(k):
    """Bytes-Antworten (Client ohne ``decode_responses``) werten gleich aus."""
    aioredis = pytest.importorskip("redis.asyncio")
    if not URL:
        pytest.skip("GLEICHZEITIG_TEST_REDIS_URL nicht gesetzt")
    roh = aioredis.from_url(URL)
    try:
        f = Fenster(f"{k}:roh", 1, 60)
        assert (await ausfuehren(roh, fenster_aufruf([f], jetzt=JETZT))).erlaubt
        e = await ausfuehren(roh, fenster_aufruf([f], jetzt=JETZT + 5))
        assert not e.erlaubt and e.retry_after == 55
    finally:
        await roh.delete(f"{k}:roh")
        await roh.aclose()
