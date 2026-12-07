"""Öffentliches Repo: hier steht die Regel, nicht die Geschichte dahinter."""

import os
import re
import subprocess
from pathlib import Path

import pytest

WURZEL = Path(__file__).resolve().parents[1]
SELBST = Path(__file__).resolve()

#: Je Klasse ein Muster. Geprüft wird jede versionierte Textdatei außer dieser.
MUSTER: dict[str, re.Pattern[str]] = {
    # Namen einzelner Anwendungen und Repos der Flotte, auch in Kurzform. Der
    # Name dieses Repos und „die Flotte" als Ganzes gehören nicht dazu.
    # Kurzformen, die zugleich gewöhnliche Wörter sind, erkennt kein Muster —
    # die liest, wer den Beitrag gegenliest.
    "namen": re.compile(
        r"(?i:paperball[a-z.\-]*"
        r"|121(?:vendors|suite|assist|surveys|apps-foundation)"
        r"|vokabero"
        r"|(?:survey|support|marketing|aufträge|auftraege)-app)"
        r"|(?<![A-Za-z0-9ÄÖÜäöüß])(?:pb-)?(?:[Ff]inance|[Ss]urveys?|news)(?![A-Za-z0-9ÄÖÜäöüß])"
    ),
    # Verweise auf Pull-Requests und Tickets: „PR #12", „repo#345", „(#67)".
    # „Regel #7" nennt eine Regel und bleibt erlaubt.
    "verweise": re.compile(r"\bPRs?\s*#?\d+|(?<!Regel )#\d+\b"),
    # Datumsangaben in der Form TT.MM.JJJJ. Rechenbeispiele und Testdaten
    # schreiben ein Datum in ISO-Form (JJJJ-MM-TT).
    "daten": re.compile(r"\b\d{1,2}\.\d{1,2}\.(?:19|20)\d{2}\b"),
}


def _dateien() -> list[Path]:
    """Versionierte und noch nicht versionierte, aber nicht ignorierte Dateien."""
    try:
        ausgabe = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=WURZEL,
            capture_output=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError) as fehler:
        grund = f"ohne git-Arbeitsbaum keine Dateiliste: {fehler}"
        if os.environ.get("CI"):
            pytest.fail(grund)
        pytest.skip(grund)
    pfade = [WURZEL / name for name in ausgabe.decode("utf-8").split("\0") if name]
    return [p for p in pfade if p.is_file() and p.resolve() != SELBST]


def treffer(klasse: str) -> list[str]:
    """Alle Fundstellen einer Klasse als `datei:zeile: fund`."""
    muster = MUSTER[klasse]
    funde: list[str] = []
    for pfad in _dateien():
        try:
            text = pfad.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            continue  # keine Textdatei
        for nummer, zeile in enumerate(text.splitlines(), start=1):
            for fund in muster.finditer(zeile):
                funde.append(f"{pfad.relative_to(WURZEL)}:{nummer}: {fund.group(0)}")
    return funde


def test_es_werden_dateien_geprueft():
    """Gegenprobe: ein Wächter über eine leere Liste wäre immer grün."""
    namen = {p.relative_to(WURZEL).as_posix() for p in _dateien()}
    assert {"README.md", "MODULE.md", "pyproject.toml", "apps121_core/__init__.py"} <= namen
    assert "tests/test_oeffentlich.py" not in namen


@pytest.mark.parametrize(
    ("klasse", "zeile"),
    [
        ("namen", "paperball-finance"),
        ("namen", "Paperball.News"),
        ("namen", "121suite"),
        ("namen", "finance/news"),
        ("namen", "def test_finance_stichtag():"),
        ("namen", "survey_folders"),
        ("verweise", "PR #12"),
        ("verweise", "repo#345"),
        ("verweise", "(#67)"),
        ("daten", "am 01.02.2030"),
    ],
)
def test_muster_erkennt(klasse, zeile):
    """Gegenprobe je Klasse: das Muster schlägt an, wo es anschlagen soll."""
    assert MUSTER[klasse].search(zeile)


@pytest.mark.parametrize(
    ("klasse", "zeile"),
    [
        ("namen", "Geteilte Regel-Module der 121-Apps-Flotte"),
        ("namen", "pip install git+https://github.com/croeck-pixel/121apps-core.git@main"),
        ("namen", "from support_zugriff import darf_impersonieren"),
        ("namen", "News und Newsletter"),
        ("verweise", "Kein stiller Rückfall (Regel #7)."),
        ("verweise", "Fleet-Spec §4.2"),
        ("daten", "datetime(2026, 9, 16, 21, 30)"),
        ("daten", "Bis API-Version 2025-03-31.basil"),
        ("daten", "Version 0.1.0"),
    ],
)
def test_muster_laesst_durch(klasse, zeile):
    """Und es schweigt, wo eine Regel, eine Spec oder ein Rechenwert steht."""
    assert not MUSTER[klasse].search(zeile)


@pytest.mark.parametrize("klasse", sorted(MUSTER))
def test_keine_geschichte_im_oeffentlichen_repo(klasse):
    funde = treffer(klasse)
    assert not funde, f"{len(funde)} Fundstellen ({klasse}):\n" + "\n".join(funde)
