"""Vertragsende: eine eingetippte Adresse ist kein Nachweis.

Das Formular kennt keine Anmeldung; eine Adresse kann jeder eintragen. Diese
Tests halten fest, was deshalb gilt:

1. Ohne Nachweis wird geplant, nicht umgesetzt.
2. Der Nachweis gilt je Vertrag.
3. Der Eingang wahrt die Frist, nicht die Bestätigung.
4. Ohne Sitzung wird nie von selbst erstattet.
5. Eine unbestätigte Erklärung verfällt nicht.
6. Fremder Freitext steht in keiner Mail an eine frei gewählte Adresse.

Die Gegenprobe steht am Ende: der Aufruf ohne ``sitzung_adressen`` beendet nichts.
"""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packages" / "core-py"))

import pytest  # noqa: E402

from vertragsende import (  # noqa: E402
    AUDIT_AKTIONEN,
    BESTAETIGUNGSFRIST,
    MAIL_VORLAGEN,
    Art,
    Entscheidung,
    Fehler,
    Massnahme,
    Nachweis,
    Pruefgrund,
    Schritt,
    Status,
    Umfang,
    Vertrag,
    Zeitpunkt,
    bestaetigung_gueltig_bis,
    darf_bestaetigen,
    darf_zuruecknehmen,
    entscheide,
    mail_zeigt_freitext,
    nach_bestaetigung,
    ohne_bestaetigung,
    ordne_zu,
    pruefe_erklaerung,
    widerrufsfrist_ende,
)

UTC = timezone.utc
EINGANG = datetime(2026, 9, 29, 10, 0, tzinfo=UTC)
KUNDE = "kunde@example.com"
ENDE = datetime(2026, 10, 20, 12, 0, tzinfo=UTC)


def vertrag(**kw):
    werte = dict(
        id="sub_1",
        umfang=Umfang.PERSONAL,
        emails=frozenset({KUNDE}),
        rechnungsnummern=frozenset({"INV-1"}),
        abgeschlossen_am=datetime(2026, 9, 20, 12, 0, tzinfo=UTC),
        laufzeitende=ENDE,
        intervall_monate=1,
        belehrt_am=datetime(2026, 9, 20, 12, 0, tzinfo=UTC),
    )
    werte.update(kw)
    return Vertrag(**werte)


def beim_eingang(*vertraege, art=Art.ORDINARY, sitzung=(), eingang=EINGANG, email=KUNDE):
    zuordnung = ordne_zu(email=email, umfang=Umfang.ALL, rechnungsnummer=None, kandidaten=list(vertraege))
    return entscheide(
        art=art,
        zeitpunkt=Zeitpunkt.EARLIEST,
        wunschdatum=None,
        zuordnung=zuordnung,
        eingang=eingang,
        sitzung_adressen=sitzung,
    )


# --- 1. ohne Nachweis wird geplant, nicht umgesetzt ---------------------------


@pytest.mark.parametrize("art", list(Art))
def test_ohne_sitzung_wird_nichts_umgesetzt(art):
    e = beim_eingang(vertrag(), art=art)
    assert e.schritte == ()
    assert e.status is Status.AWAITING_CONFIRMATION
    assert e.nachweis is Nachweis.NONE
    assert len(e.vorgesehen) == 1


def test_der_plan_steht_fest_und_nennt_das_ende():
    """Die Eingangsbestätigung muss sagen können, wann der Vertrag enden soll."""
    (plan,) = beim_eingang(vertrag()).vorgesehen
    assert plan == Schritt("sub_1", Massnahme.END_AT, ENDE)
    (plan,) = beim_eingang(vertrag(), art=Art.WITHDRAWAL).vorgesehen
    assert plan == Schritt("sub_1", Massnahme.END_NOW_REFUND, EINGANG)


def test_mit_sitzung_des_vertragspartners_sofort():
    e = beim_eingang(vertrag(), art=Art.WITHDRAWAL, sitzung={KUNDE})
    assert e.vorgesehen == ()
    assert e.status is Status.APPLIED
    assert e.nachweis is Nachweis.SESSION
    assert e.schritte == (Schritt("sub_1", Massnahme.END_NOW_REFUND, EINGANG),)


def test_sitzungsadresse_wird_normalisiert():
    assert beim_eingang(vertrag(), sitzung={"  Kunde@Example.com "}).status is Status.APPLIED


@pytest.mark.parametrize("sitzung", [(), {""}, {"  "}, {"fremd@example.com"}, {"kunde@example.com.evil.test"}])
def test_eine_andere_sitzung_ist_kein_nachweis(sitzung):
    """Angemeldet zu sein genügt nicht — es muss das Konto des Vertrags sein."""
    e = beim_eingang(vertrag(), art=Art.WITHDRAWAL, sitzung=sitzung)
    assert e.schritte == ()
    assert e.status is Status.AWAITING_CONFIRMATION


def test_eine_einzelne_adresse_statt_einer_menge_fliegt_auf():
    """``sitzung_adressen="a@b.de"`` wäre eine Menge einzelner Buchstaben — still kein Nachweis."""
    with pytest.raises(TypeError):
        beim_eingang(vertrag(), sitzung=KUNDE)


def test_ohne_vertrag_bleibt_es_beim_alten():
    """Nichts zugeordnet: nichts zu bestätigen, also auch kein Link."""
    e = beim_eingang(vertrag(), email="niemand@example.com")
    assert e.status is Status.UNMATCHED and e.vorgesehen == () and e.schritte == ()
    assert e.nachweis is Nachweis.NONE


# --- 2. der Nachweis gilt je Vertrag ------------------------------------------


def test_nachweis_gilt_je_vertrag():
    """Wer als Inhaber des einen Vertrags angemeldet ist, hat den anderen nicht belegt.

    Der zweite Vertrag wird unter der Rechnungsadresse geführt, die im Formular
    steht; das angemeldete Konto hat mit ihm nichts zu tun.
    """
    eigener = vertrag(id="sub_eigen", emails=frozenset({KUNDE, "konto@example.com"}))
    fremder = vertrag(id="sub_fremd", umfang=Umfang.ACCOUNT, emails=frozenset({KUNDE}))
    e = beim_eingang(eigener, fremder, sitzung={"konto@example.com"})
    assert [s.vertrag_id for s in e.schritte] == ["sub_eigen"]
    assert [s.vertrag_id for s in e.vorgesehen] == ["sub_fremd"]
    assert e.status is Status.AWAITING_CONFIRMATION
    assert e.nachweis is Nachweis.NONE


# --- 3. der Eingang wahrt die Frist -------------------------------------------


def test_widerruf_am_letzten_tag_bleibt_fristgerecht_auch_bei_spaeter_bestaetigung():
    v = vertrag()
    letzter_moment = widerrufsfrist_ende(v.abgeschlossen_am, v.belehrt_am) - timedelta(minutes=1)
    plan = beim_eingang(v, art=Art.WITHDRAWAL, eingang=letzter_moment).vorgesehen
    assert plan[0].massnahme is Massnahme.END_NOW_REFUND
    # Bestätigt wird fünf Tage später — die Frist ist längst vorbei.
    e = nach_bestaetigung(art=Art.WITHDRAWAL, vorgesehen=plan, vertraege=[v], jetzt=letzter_moment + timedelta(days=5))
    (s,) = e.schritte
    assert s.massnahme is Massnahme.END_NOW
    assert s.zum == letzter_moment  # der Eingang, nicht der Klick
    assert e.nachweis is Nachweis.LINK


def test_kuendigung_vor_der_verlaengerung_bestaetigt_danach():
    """Geplant war das alte Periodenende. Es ist vorbei, der Vertrag wurde verlängert."""
    plan = beim_eingang(vertrag()).vorgesehen
    verlaengert = vertrag(laufzeitende=datetime(2026, 11, 20, 12, 0, tzinfo=UTC))
    e = nach_bestaetigung(art=Art.ORDINARY, vorgesehen=plan, vertraege=[verlaengert], jetzt=ENDE + timedelta(hours=3))
    assert e.schritte == (Schritt("sub_1", Massnahme.END_NOW, ENDE),)
    assert e.pruefgruende == (Pruefgrund.RENEWED_SINCE_RECEIPT,)
    assert e.status is Status.REVIEW


def test_kuendigung_rechtzeitig_bestaetigt_endet_ohne_handgriff():
    plan = beim_eingang(vertrag()).vorgesehen
    e = nach_bestaetigung(art=Art.ORDINARY, vorgesehen=plan, vertraege=[vertrag()], jetzt=EINGANG + timedelta(days=2))
    assert e.schritte == (Schritt("sub_1", Massnahme.END_AT, ENDE),)
    assert e.status is Status.APPLIED and e.pruefgruende == ()
    assert e.nachweis is Nachweis.LINK


def test_genau_auf_der_grenze_ist_schon_vorbei():
    plan = beim_eingang(vertrag()).vorgesehen
    e = nach_bestaetigung(art=Art.ORDINARY, vorgesehen=plan, vertraege=[vertrag()], jetzt=ENDE)
    assert e.schritte[0].massnahme is Massnahme.END_NOW


def test_inzwischen_beendeter_vertrag_wird_uebergangen():
    plan = beim_eingang(vertrag()).vorgesehen
    e = nach_bestaetigung(art=Art.ORDINARY, vorgesehen=plan, vertraege=[], jetzt=EINGANG + timedelta(days=1))
    assert e.schritte == () and e.status is Status.APPLIED


def test_inzwischen_anders_gekuendigt_wird_nicht_verlaengert():
    plan = beim_eingang(vertrag()).vorgesehen
    frueher = vertrag(endet_am=ENDE - timedelta(days=3))
    e = nach_bestaetigung(art=Art.ORDINARY, vorgesehen=plan, vertraege=[frueher], jetzt=EINGANG + timedelta(days=1))
    assert e.schritte == (Schritt("sub_1", Massnahme.ALREADY_ENDING, ENDE - timedelta(days=3)),)


def test_ausserordentlich_geht_nach_der_bestaetigung_an_den_support():
    plan = beim_eingang(vertrag(), art=Art.EXTRAORDINARY).vorgesehen
    e = nach_bestaetigung(art=Art.EXTRAORDINARY, vorgesehen=plan, vertraege=[vertrag()], jetzt=EINGANG + timedelta(hours=1))
    assert e.status is Status.REVIEW
    assert e.pruefgruende == (Pruefgrund.EARLIER_END_REQUESTED,)
    assert e.schritte[0].massnahme is Massnahme.END_AT


def test_bestaetigung_braucht_eine_zeitzone():
    with pytest.raises(ValueError):
        nach_bestaetigung(art=Art.ORDINARY, vorgesehen=(), vertraege=[], jetzt=datetime(2026, 9, 30))


# --- 4. ohne Sitzung wird nie von selbst erstattet ----------------------------


@pytest.mark.parametrize("art", list(Art))
@pytest.mark.parametrize("spaeter", [timedelta(minutes=1), timedelta(days=6), timedelta(days=40)])
def test_nach_bestaetigung_gibt_es_keine_erstattung_von_selbst(art, spaeter):
    plan = beim_eingang(vertrag(), art=art).vorgesehen
    e = nach_bestaetigung(art=art, vorgesehen=plan, vertraege=[vertrag()], jetzt=EINGANG + spaeter)
    assert Massnahme.END_NOW_REFUND not in {s.massnahme for s in e.schritte}


def test_widerruf_per_link_beendet_und_legt_die_erstattung_einem_menschen_vor():
    plan = beim_eingang(vertrag(), art=Art.WITHDRAWAL).vorgesehen
    e = nach_bestaetigung(art=Art.WITHDRAWAL, vorgesehen=plan, vertraege=[vertrag()], jetzt=EINGANG + timedelta(hours=2))
    assert e.schritte == (Schritt("sub_1", Massnahme.END_NOW, EINGANG),)
    assert e.pruefgruende == (Pruefgrund.REFUND_WITHOUT_SESSION,)
    assert e.status is Status.REVIEW


# --- 5. eine unbestätigte Erklärung verfällt nicht -----------------------------


def test_bestaetigen_nur_solange_sie_wartet_und_der_link_traegt():
    bis = bestaetigung_gueltig_bis(EINGANG)
    assert bis == EINGANG + BESTAETIGUNGSFRIST
    wartet = Status.AWAITING_CONFIRMATION
    assert darf_bestaetigen(status=wartet, gueltig_bis=bis, jetzt=EINGANG) is None
    assert darf_bestaetigen(status=wartet, gueltig_bis=bis, jetzt=bis - timedelta(seconds=1)) is None
    assert darf_bestaetigen(status=wartet, gueltig_bis=bis, jetzt=bis) is Fehler.CONFIRMATION_EXPIRED
    for status in Status:
        if status is not wartet:
            assert darf_bestaetigen(status=status, gueltig_bis=bis, jetzt=EINGANG) is Fehler.NOT_CONFIRMABLE


def test_zweiter_klick_setzt_nichts_zweimal_um():
    """Nach der Bestätigung ist der Zustand ein anderer — der Link trägt nicht mehr."""
    bis = bestaetigung_gueltig_bis(EINGANG)
    for nachher in (Status.APPLIED, Status.REVIEW):
        assert darf_bestaetigen(status=nachher, gueltig_bis=bis, jetzt=EINGANG) is Fehler.NOT_CONFIRMABLE


def test_unbestaetigt_geht_nach_der_frist_an_einen_menschen():
    bis = bestaetigung_gueltig_bis(EINGANG)
    wartet = Status.AWAITING_CONFIRMATION
    assert ohne_bestaetigung(status=wartet, gueltig_bis=bis, jetzt=bis - timedelta(seconds=1)) is None
    e = ohne_bestaetigung(status=wartet, gueltig_bis=bis, jetzt=bis)
    assert e == Entscheidung(Status.REVIEW, (), (Pruefgrund.NOT_CONFIRMED,), ())
    # Umgesetzt wird dabei nichts, und nur wartende Erklärungen sind gemeint.
    assert e.schritte == () and e.vorgesehen == ()
    for status in Status:
        if status is not wartet:
            assert ohne_bestaetigung(status=status, gueltig_bis=bis, jetzt=bis + timedelta(days=9)) is None


def test_wartende_erklaerung_ist_nicht_zuruecknehmbar():
    """Es gibt nichts zurückzunehmen — wer sie nicht will, bestätigt nicht."""
    assert (
        darf_zuruecknehmen(art=Art.ORDINARY, status=Status.AWAITING_CONFIRMATION, wirksam_zum=ENDE, jetzt=EINGANG)
        is Fehler.NOT_REVOCABLE
    )


# --- 6. fremder Freitext -------------------------------------------------------


def test_freitext_nur_mit_nachweis_in_der_mail():
    assert mail_zeigt_freitext(Nachweis.NONE) is False
    assert mail_zeigt_freitext(Nachweis.SESSION) is True
    assert mail_zeigt_freitext(Nachweis.LINK) is True
    # … und was ``entscheide`` ohne Sitzung liefert, zeigt ihn nicht:
    assert mail_zeigt_freitext(beim_eingang(vertrag()).nachweis) is False
    assert mail_zeigt_freitext(beim_eingang(vertrag(), email="niemand@example.com").nachweis) is False


def test_es_gibt_eine_eigene_vorlage_fuer_den_eingang():
    assert {"contract_notice_receipt", "contract_notice_confirmation", "contract_notice_support"} <= MAIL_VORLAGEN
    assert "contract_notice.confirm" in AUDIT_AKTIONEN


def _fehler(**kw):
    werte = dict(
        art=Art.EXTRAORDINARY,
        name="Kim Muster",
        email=KUNDE,
        zeitpunkt=Zeitpunkt.EARLIEST,
        wunschdatum=None,
        grund="Die Leistung wurde nicht erbracht.",
        rechnungsnummer="INV-1",
        heute=EINGANG.date(),
    )
    werte.update(kw)
    return pruefe_erklaerung(**werte)


@pytest.mark.parametrize(
    "feld,wert",
    [
        ("name", "Kim\nMuster"),
        ("name", "Kim\x00Muster"),
        ("name", "Kim ‮retsuM"),  # Richtungswechsel: zeigt etwas anderes, als dasteht
        ("name", "Kim⁦Muster"),
        ("rechnungsnummer", "INV-1\r\nBcc: x@example.com"),
        ("rechnungsnummer", "INV\t1"),
        ("grund", "Grund\x1b[2J"),
        ("grund", "Grund‮"),
        ("grund", "Grund\x7f"),
    ],
)
def test_steuerzeichen_im_freitext_sind_ein_eingabefehler(feld, wert):
    assert Fehler.INVALID_CHARACTERS in _fehler(**{feld: wert})


@pytest.mark.parametrize(
    "feld,wert",
    [
        ("name", "Zoë Müller-Öztürk"),
        ("name", "李小龍"),
        ("name", "محمد‌رضا"),  # Bindehemmer, in persischen Namen üblich
        ("name", "Kim 👨‍👩‍👧"),
        ("grund", "Erster Absatz.\n\nZweiter Absatz.\r\n\tEingerückt."),
        ("grund", "Siehe https://example.com/vertrag — dort steht es."),  # Text, kein Fehler
        ("rechnungsnummer", "RE-2026/0042"),
    ],
)
def test_gewoehnlicher_freitext_bleibt_erlaubt(feld, wert):
    assert _fehler(**{feld: wert}) == []


# --- Gegenprobe ----------------------------------------------------------------


def test_gegenprobe_der_alte_aufruf_beendet_nichts_mehr():
    """Der Aufruf ohne ``sitzung_adressen`` — eingetippte Adresse, Widerruf
    in der Frist — liefert keinen Schritt, also auch kein ``END_NOW_REFUND``.
    """
    zuordnung = ordne_zu(email=KUNDE, umfang=Umfang.ALL, rechnungsnummer=None, kandidaten=[vertrag()])
    e = entscheide(
        art=Art.WITHDRAWAL,
        zeitpunkt=Zeitpunkt.EARLIEST,
        wunschdatum=None,
        zuordnung=zuordnung,
        eingang=EINGANG,
    )
    assert e.schritte == ()
    assert e.status is not Status.APPLIED


def test_eine_app_die_nur_schritte_ausfuehrt_erstattet_ohne_sitzung_nie():
    """Durch alle Wege: Eingang ohne Sitzung, Bestätigung früh und spät, Verfall."""
    automatisch = []
    for art in Art:
        erste = beim_eingang(vertrag(), art=art)
        automatisch += [s.massnahme for s in erste.schritte]
        for spaeter in (timedelta(minutes=5), timedelta(days=6), timedelta(days=30)):
            zweite = nach_bestaetigung(art=art, vorgesehen=erste.vorgesehen, vertraege=[vertrag()], jetzt=EINGANG + spaeter)
            automatisch += [s.massnahme for s in zweite.schritte]
        verfall = ohne_bestaetigung(
            status=erste.status, gueltig_bis=bestaetigung_gueltig_bis(EINGANG), jetzt=EINGANG + timedelta(days=8)
        )
        automatisch += [s.massnahme for s in verfall.schritte]
    assert Massnahme.END_NOW_REFUND not in automatisch
