#!/usr/bin/env python3
"""Eén bron van waarheid voor "nu" en "vandaag" in de hele app.

WAAROM DIT BESTAAT
------------------
Voor deze module bestonden er drie verschillende definities van vandaag:

  1. db.py  : `_now_local()` met een HARDGECODEERDE offset van UTC+2.
              Dat is alleen in de zomertijd juist. In de wintertijd liep de
              database dus een uur voor op de echte Nederlandse tijd, waardoor
              een bet die om 23:30 werd geboekt de datum van MORGEN kreeg.
  2. db.py  : `datetime.date.today()` op een paar plekken (add_direct_bet,
              add_favoriet, _cutoff_date) — dat is de tijdzone van de SERVER.
  3. streamlit_app.py / screenshot_import.py : 33x `datetime.date.today()`,
              ook servertijd.

Streamlit Cloud draait op UTC en er wordt nergens een TZ-variabele gezet.
Tussen 00:00 en 02:00 Nederlandse tijd zat de UI (UTC) dus op de dag van
gisteren terwijl db.py (UTC+2) al op vandaag zat — en 's avonds precies
andersom. Datumfilters ("bets van vandaag", weekoverzicht) en de datum die
bij een bet werd opgeslagen konden daardoor een dag verschillen.

Gebruik daarom ALTIJD tijd.today() / tijd.today_iso() / tijd.now_local()
en nooit datetime.date.today() of datetime.datetime.now().
"""

import datetime
import os

APP_TZ = "Europe/Amsterdam"


def _eu_offset(nu_utc: datetime.datetime) -> datetime.timedelta:
    """Juiste CET/CEST-offset volgens de EU-zomertijdregel.

    Alleen nodig als de tzdata-database ontbreekt (zeldzaam, maar dan is een
    hardgecodeerde +2 gegarandeerd de helft van het jaar fout). Zomertijd loopt
    van de laatste zondag van maart 01:00 UTC tot de laatste zondag van oktober
    01:00 UTC.
    """
    def laatste_zondag(jaar: int, maand: int) -> datetime.datetime:
        d = datetime.date(jaar + (maand == 12), (maand % 12) + 1, 1) - datetime.timedelta(days=1)
        d -= datetime.timedelta(days=(d.weekday() + 1) % 7)  # terug naar zondag
        return datetime.datetime(d.year, d.month, d.day, 1, 0, tzinfo=datetime.timezone.utc)

    start = laatste_zondag(nu_utc.year, 3)
    eind  = laatste_zondag(nu_utc.year, 10)
    return datetime.timedelta(hours=2) if start <= nu_utc < eind else datetime.timedelta(hours=1)


def now_local() -> datetime.datetime:
    """Huidige tijd in de tijdzone van de gebruiker (tijdzone-bewust)."""
    tz_naam = os.environ.get("TZ", "").strip() or APP_TZ
    try:
        import zoneinfo
        return datetime.datetime.now(zoneinfo.ZoneInfo(tz_naam))
    except Exception:
        nu_utc = datetime.datetime.now(datetime.timezone.utc)
        return nu_utc.astimezone(datetime.timezone(_eu_offset(nu_utc)))


def today() -> datetime.date:
    """Vandaag volgens de tijdzone van de gebruiker."""
    return now_local().date()


def today_iso() -> str:
    """Vandaag als 'YYYY-MM-DD'."""
    return today().isoformat()


def now_iso() -> str:
    """Huidig tijdstip als ISO-string (zonder tijdzone-suffix, voor opslag)."""
    return now_local().replace(tzinfo=None).isoformat(timespec="seconds")


def dagen_sinds(datum_str: str) -> int:
    """Aantal dagen tussen een 'YYYY-MM-DD'-string en vandaag (0 bij onleesbaar)."""
    try:
        return (today() - datetime.date.fromisoformat(str(datum_str)[:10])).days
    except Exception:
        return 0
