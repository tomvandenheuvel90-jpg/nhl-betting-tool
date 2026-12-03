#!/usr/bin/env python3
"""
Database abstraction voor Bet Analyzer.

Primair  : Supabase (persistente cloud opslag)
Fallback : lokale JSON bestanden (data verdwijnt na Streamlit herstart)

Tabellen in Supabase (maak aan via SQL Editor):

    CREATE TABLE geschiedenis (
        id TEXT PRIMARY KEY,
        datum TEXT,
        tijd TEXT,
        top5_json TEXT
    );

    CREATE TABLE favorieten (
        id TEXT PRIMARY KEY,
        datum TEXT,
        speler TEXT,
        bet TEXT,
        odds REAL,
        ev_score REAL,
        sport TEXT,
        bet365_status TEXT
    );

    CREATE TABLE resultaten (
        id TEXT PRIMARY KEY,
        datum TEXT,
        speler TEXT,
        bet TEXT,
        odds REAL,
        inzet REAL,
        uitkomst TEXT,
        winst_verlies REAL,
        sport TEXT,
        ev_score REAL
    );

    CREATE TABLE settings (
        key   TEXT PRIMARY KEY,
        value TEXT
    );

    CREATE TABLE bankroll_mutations (
        id           TEXT PRIMARY KEY,
        datum        TEXT NOT NULL,
        bedrag       REAL NOT NULL,
        omschrijving TEXT
    );

BELANGRIJK — Streamlit Cloud heeft een ephemeral filesystem.
Alles wat alleen in lokale JSON wordt geschreven (settings.json,
bankroll_mutations.json) verdwijnt bij elke redeploy/herstart.
Bankroll-data MOET dus naar Supabase. De lokale JSON blijft als
read-only fallback voor offline/dev gebruik en als backup-cache.
"""

import json
import hashlib
import datetime
import uuid
import time
import os
from pathlib import Path
from typing import Optional, List, Dict

import tijd

# ─── Tijdzone helper ──────────────────────────────────────────────────────────
# Zie tijd.py — daar staat één definitie van "nu" voor de hele app. De vorige
# implementatie hier had een hardgecodeerde offset van UTC+2 ("Nederland
# zomer"), die de helft van het jaar een uur fout was en 's avonds na 23:00 de
# datum van morgen opleverde.

def _now_local() -> datetime.datetime:
    """Geeft de huidige tijd in de lokale tijdzone van de gebruiker."""
    return tijd.now_local()


# ─── Paden voor lokale JSON fallback ──────────────────────────────────────────

_BASE_DIR    = Path(__file__).parent
HISTORY_FILE = _BASE_DIR / "analyse_geschiedenis.json"
FAV_FILE     = _BASE_DIR / "favorieten.json"
RESULTS_FILE = _BASE_DIR / "resultaten.json"
HISTORY_DAYS = 7

# ─── Lichte TTL-cache voor veelgevraagde tabellen ─────────────────────────────
# Streamlit voert bij elke klik/interactie het volledige script opnieuw uit,
# inclusief de body van élke tab (ook tabs die niet zichtbaar zijn) — en
# load_favorieten()/load_resultaten()/load_parlays() werden tot nu toe 2-6x
# per rerun aangeroepen, elke keer met een live Supabase round-trip. Dat
# verklaart een groot deel van de algehele traagheid. Deze cache onthoudt de
# data kort (60s) in het geheugen van het proces en wordt bij élke eigen
# schrijfactie (toevoegen/wijzigen/verwijderen) direct geleegd, zodat eigen
# wijzigingen altijd meteen zichtbaar zijn — alleen de overbodige herhaal-reads
# binnen dezelfde 60 seconden worden overgeslagen.
_TTL_CACHE: dict = {}
_TTL_SECONDS = 60


def _ttl_get(key: str):
    entry = _TTL_CACHE.get(key)
    if entry is None:
        return None
    ts, data = entry
    if time.time() - ts > _TTL_SECONDS:
        return None
    return data


def _ttl_set(key: str, data) -> None:
    _TTL_CACHE[key] = (time.time(), data)


def _ttl_clear(key: str) -> None:
    _TTL_CACHE.pop(key, None)

# ─── Supabase state ───────────────────────────────────────────────────────────

_supabase     = None
_using_supabase = False
_last_init_error = ""  # laatste reden waarom init() False gaf — alleen voor diagnose (bijv. grade_parlay_legs.py), verandert geen gedrag

_SB_RETRIES = 3
_SB_DELAY   = 1.0  # seconden tussen pogingen

# ─── Schema drift detectie ────────────────────────────────────────────────────
# Wanneer Supabase een upsert weigert omdat een kolom ontbreekt, vallen we
# terug op een beperktere `row_basic`. Die fallback is stil, waardoor
# schema-drift (de Python-code kent een kolom die nog niet in de database is
# aangemaakt) lastig te debuggen is — velden worden ogenschijnlijk opgeslagen
# maar komen nooit terug. We verzamelen meldingen in een module-level set
# zodat streamlit_app.py ze één keer per sessie kan tonen.

_schema_drift_notes: set = set()


def _note_schema_drift(table: str, dropped_cols: tuple, exc: Exception) -> None:
    """Leg vast dat een Supabase-upsert op `table` is mislukt of teruggevallen.

    Postgres-foutcodes worden gebruikt om de juiste oorzaak te tonen:
    - 42501  → Row Level Security blokkeert (geen policy voor anon)
    - 42P01  → tabel bestaat niet
    - 42703  → kolom bestaat niet (echte schema-drift)
    Andere fouten worden generiek getoond zonder valse claims.
    """
    # Probeer de Postgres-foutcode te bemachtigen (supabase-py exceptions
    # hebben vaak een .code attribuut, of een dict met 'code' in de message)
    code = ""
    try:
        code = getattr(exc, "code", "") or ""
        if not code and isinstance(getattr(exc, "args", [None])[0], dict):
            code = exc.args[0].get("code", "") or ""
    except Exception:
        pass
    code = str(code)

    if code == "42501":
        # Belt + suspenders fix: RLS uitzetten EN een permissive policy
        # aanmaken. Zo werkt het ook als de gebruiker later via de Supabase
        # Table Editor RLS per ongeluk weer activeert (wat standaard gebeurt
        # zodra je via de UI 'New table' kiest of een edit-op-tabel doet).
        msg = (
            f"⚠️ Supabase-tabel '{table}': Row Level Security blokkeert het "
            f"schrijven. Plak dit volledige blok in de Supabase SQL editor "
            f"(idempotent — veilig om meerdere keren te draaien):\n\n"
            f"```sql\n"
            f"-- 1. RLS uitschakelen (primaire fix)\n"
            f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY;\n\n"
            f"-- 2. Permissive policy als vangnet — werkt zodra RLS ooit weer\n"
            f"--    aan wordt gezet (bijv. via Supabase Table Editor UI).\n"
            f"DROP POLICY IF EXISTS \"anon_full_access\" ON {table};\n"
            f"CREATE POLICY \"anon_full_access\" ON {table}\n"
            f"    FOR ALL TO anon, authenticated\n"
            f"    USING (true) WITH CHECK (true);\n"
            f"```\n\n"
            f"Open daarna de 📊 Bankroll-tab en klik op '🔬 Test Supabase "
            f"verbinding' om te bevestigen dat het probleem opgelost is. "
            f"Originele fout: {exc}"
        )
    elif code == "42P01":
        msg = (
            f"⚠️ Supabase-tabel '{table}' bestaat nog niet. Maak hem aan "
            f"via de SQL in CLAUDE.md (zie 'Supabase-tabellen die NODIG zijn'). "
            f"Originele fout: {exc}"
        )
    elif code == "42703":
        msg = (
            f"⚠️ Supabase-tabel '{table}' mist één of meerdere kolommen uit "
            f"{list(dropped_cols)}. Die velden worden nu weggegooid bij opslag "
            f"(daardoor blijven ze leeg in de UI). "
            f"Voeg ze toe via `ALTER TABLE {table} ADD COLUMN <naam> <type>` "
            f"in de Supabase SQL editor. Originele fout: {exc}"
        )
    else:
        msg = (
            f"⚠️ Supabase-fout op tabel '{table}': opslag is mislukt. "
            f"Originele fout: {exc}"
        )
    _schema_drift_notes.add(msg)


def get_schema_drift_notes() -> list:
    """Geeft de lijst van schema-drift waarschuwingen uit deze sessie terug."""
    return sorted(_schema_drift_notes)


def _clear_schema_drift_notes_for(table: str) -> None:
    """Verwijder alle eerder geregistreerde fouten voor `table`.

    Wordt aangeroepen wanneer een Supabase-operatie op die tabel WEL slaagt,
    zodat oude rode banners niet eeuwig blijven hangen in een lang-lopend
    Streamlit-proces. Zonder deze cleanup zou de waarschuwing van een eerder
    gefaalde save voor altijd in beeld blijven, ook nadat het probleem
    (RLS, ontbrekende kolom, etc.) is opgelost.
    """
    needle = f"tabel '{table}'"
    stale = [n for n in _schema_drift_notes if needle in n]
    for n in stale:
        _schema_drift_notes.discard(n)


def clear_all_schema_drift_notes() -> None:
    """Wis ALLE schema-drift waarschuwingen — bijv. als de gebruiker
    expliciet op 'verberg' drukt of na een handmatige reload."""
    _schema_drift_notes.clear()


def _sb_call(fn, *args, **kwargs):
    """
    Voer een Supabase-aanroep uit met retry-logica.
    Probeert max _SB_RETRIES keer bij netwerk-/timeout-fouten.
    Gooit de laatste uitzondering door als alle pogingen mislukken.
    """
    last_exc = None
    for attempt in range(1, _SB_RETRIES + 1):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:
            last_exc = exc
            if attempt < _SB_RETRIES:
                time.sleep(_SB_DELAY)
    raise last_exc


def init(url: str = "", key: str = "") -> bool:
    """
    Initialiseer Supabase verbinding.
    Geeft True terug als verbinding geslaagd, anders False (JSON fallback).
    """
    global _supabase, _using_supabase, _last_init_error
    if not url or not key:
        _using_supabase = False
        _last_init_error = "geen url of key opgegeven"
        return False
    try:
        from supabase import create_client
        client = create_client(url, key)
        # Verbinding testen met een minimale query
        client.table("favorieten").select("id").limit(1).execute()
        _supabase = client
        _using_supabase = True
        _last_init_error = ""
        return True
    except Exception as e:
        _supabase = None
        _using_supabase = False
        _last_init_error = f"{type(e).__name__}: {e}"
        return False


def is_cloud() -> bool:
    """True als Supabase verbinding actief is."""
    return _using_supabase


# ── Supabase diagnose / probe-write ───────────────────────────────────────────
#
# Doel: ondubbelzinnig kunnen vaststellen of een tabel daadwerkelijk
# schrijfbaar is met de huidige Supabase-key. RLS-problemen kunnen anders
# pas zichtbaar worden zodra de gebruiker iets probeert op te slaan; deze
# helper laat het probleem op verzoek pro-actief zien.

def supabase_probe_write(table: str = "settings") -> dict:
    """
    Probeer een test-rij in `table` te schrijven en daarna te verwijderen.

    Geeft een dict terug met:
        - ok            : True als upsert+delete beide slaagden
        - stage         : "connect" | "upsert" | "delete" | "done"
        - code          : Postgres SQLSTATE-code ("42501" = RLS, "42P01" = tabel mist, etc.)
        - message       : leesbare foutmelding
        - hint          : actionable next step voor de gebruiker
        - using_supabase: True als Supabase überhaupt is geïnitialiseerd

    Deze helper raakt de schema-drift cache NIET aan — hij is puur diagnose,
    geen bijwerking. Zo kan de UI hem onbeperkt aanroepen zonder rode banners
    te triggeren bij elke klik.
    """
    out = {
        "ok":             False,
        "stage":          "connect",
        "code":           "",
        "message":        "",
        "hint":           "",
        "using_supabase": _using_supabase,
    }
    if not _using_supabase:
        out["message"] = "Supabase is niet geïnitialiseerd (geen SUPABASE_URL/KEY in secrets)."
        out["hint"]    = "Voeg SUPABASE_URL en SUPABASE_KEY toe aan .streamlit/secrets.toml."
        return out

    # Kies een tabelspecifieke probe-row die voldoet aan NOT NULL constraints.
    probe_id = f"__probe_{uuid.uuid4().hex[:8]}"
    if table == "settings":
        row = {"key": probe_id, "value": "probe"}
        id_col = "key"
    elif table == "bankroll_mutations":
        row = {
            "id":           probe_id,
            "datum":        tijd.today_iso(),
            "bedrag":       0.0,
            "omschrijving": "probe",
        }
        id_col = "id"
    else:
        row = {"id": probe_id}
        id_col = "id"

    # ── 1. UPSERT ────────────────────────────────────────────────────────────
    out["stage"] = "upsert"
    try:
        _supabase.table(table).upsert(row).execute()
    except Exception as exc:
        code = ""
        try:
            code = getattr(exc, "code", "") or ""
            if not code and isinstance(getattr(exc, "args", [None])[0], dict):
                code = exc.args[0].get("code", "") or ""
        except Exception:
            pass
        out["code"]    = str(code)
        out["message"] = str(exc)
        if str(code) == "42501":
            out["hint"] = (
                f"Row Level Security blokkeert schrijven op '{table}'. "
                f"Plak de SQL uit de rode banner bovenaan de app in Supabase "
                f"SQL Editor — die zet RLS uit én voegt een permissive policy "
                f"toe zodat je dit nooit meer tegenkomt."
            )
        elif str(code) == "42P01":
            out["hint"] = (
                f"Tabel '{table}' bestaat nog niet in Supabase. Maak hem aan "
                f"via de CREATE TABLE-SQL uit CLAUDE.md."
            )
        elif str(code) == "42703":
            out["hint"] = (
                f"Tabel '{table}' heeft kolommen die afwijken van wat de app "
                f"verwacht. Vergelijk je schema met CLAUDE.md."
            )
        else:
            out["hint"] = (
                "Onverwachte Supabase-fout. Controleer of SUPABASE_URL/KEY "
                "correct zijn en het project niet gepauzeerd is."
            )
        return out

    # ── 2. DELETE ────────────────────────────────────────────────────────────
    out["stage"] = "delete"
    try:
        _supabase.table(table).delete().eq(id_col, probe_id).execute()
    except Exception as exc:
        out["code"]    = str(getattr(exc, "code", "") or "")
        out["message"] = (
            f"Upsert is gelukt maar delete faalde — de probe-rij blijft "
            f"mogelijk achter in de tabel. Fout: {exc}"
        )
        out["hint"] = (
            "Voor settings-functionaliteit is dit niet kritiek, maar het wijst "
            "op een DELETE-policy die alleen INSERT/UPDATE toelaat. Overweeg "
            "de permissive policy uit de rode banner toe te voegen."
        )
        return out

    out["ok"]      = True
    out["stage"]   = "done"
    out["message"] = f"Upsert + delete op '{table}' geslaagd."
    out["hint"]    = ""
    # Eventuele oude rode banner over deze tabel kan weg — alles werkt.
    _clear_schema_drift_notes_for(table)
    return out


# ─── Hulpfuncties ─────────────────────────────────────────────────────────────

def make_fav_id(player: str, bet_type: str) -> str:
    """Stabiele 10-karakter ID op basis van speler + bet type.

    player/bet_type kunnen None zijn (bijv. team-markt legs zonder speler,
    zoals Bet Builder/SGP-props) — daarom defensief naar string omgezet.
    """
    safe_player = str(player or "").strip().lower()
    safe_bet_type = str(bet_type or "").strip().lower()
    return hashlib.md5(
        f"{safe_player}|{safe_bet_type}".encode()
    ).hexdigest()[:10]


# ─── Resultaat-ID's ───────────────────────────────────────────────────────────
# De resultaten-tabel gebruikte make_fav_id(speler, bet_type) als primary key.
# Dat is een UPSERT-sleutel zonder datum, dus een TWEEDE weddenschap op dezelfde
# prop (Connor McDavid — Anytime Goal Scorer, andere wedstrijd) landde op
# DEZELFDE rij: de eerste bet werd stil overschreven in plaats van toegevoegd.
# De inzet/odds van de nieuwe bet kwamen erin, maar de datum van de oude bleef
# staan — vandaar zowel "toevoegen werkt niet" als "de datums zijn verkeerd".
#
# Een geplaatste weddenschap is uniek per prop ÉN wedstrijddatum, dus dat is nu
# de sleutel: "<fav_id>#<YYYY-MM-DD>". Oude rijen (alleen fav_id, zonder '#')
# blijven werken: fav_id_of() leest ze ongewijzigd en ze worden bijgewerkt in
# plaats van gedupliceerd.

_SETTLED = ("gewonnen", "verloren", "void")


def fav_id_of(resultaat_id: str) -> str:
    """Het fav_id achter een resultaat-id, oude en nieuwe stijl."""
    return str(resultaat_id or "").split("#", 1)[0]


def make_resultaat_id(fav_id: str, datum: str) -> str:
    """Sleutel voor één geplaatste weddenschap: prop + wedstrijddatum."""
    d = str(datum or "")[:10]
    if not d or str(fav_id).startswith(("parlay_", "direct_")) or "#" in str(fav_id):
        return str(fav_id)
    return f"{fav_id}#{d}"


def _resolve_resultaat_id(fav_id: str, datum: str, resultaat_id: str = "") -> str:
    """Bepaal onder welk id deze bet geschreven of verwijderd wordt.

    * resultaat_id meegegeven → de aanroeper heeft een bestaande rij in handen
      (dashboard, edit-formulier, Geplaatste Bets) en wil die bijwerken, ook als
      de datum wijzigt. Dat is het verschil tussen "deze bet aanpassen" en "een
      nieuwe bet toevoegen" — zonder dat onderscheid kan geen enkele heuristiek
      de twee betrouwbaar scheiden.
    * anders: bestaat er al een placement van deze prop op deze wedstrijddatum?
      Zo ja die rij bijwerken (open → gewonnen), zo nee een nieuwe rij.
    """
    if resultaat_id:
        return str(resultaat_id)
    fav_id = str(fav_id)
    if fav_id.startswith(("parlay_", "direct_")) or "#" in fav_id:
        return fav_id
    d = str(datum or "")[:10]
    try:
        rijen = load_resultaten()
    except Exception:
        rijen = []

    # 1. Een rij in de oude stijl (id == fav_id, zonder datum in de sleutel) die
    #    nog OPEN staat is dezelfde weddenschap die nu gesettled wordt. Die moet
    #    bijgewerkt worden, anders blijft hij als open spookregel in de bankroll
    #    staan naast de nieuwe rij. De datum wordt daarbij meteen gecorrigeerd
    #    naar de wedstrijddatum.
    #    Staat de oude rij al op gewonnen/verloren/void, dan is die bet klaar en
    #    is dit een NIEUWE weddenschap op dezelfde prop → stap 3.
    for r in rijen:
        if r.get("id") == fav_id and str(r.get("uitkomst") or "").lower() not in _SETTLED:
            return fav_id

    # 2. Bestaat er al een placement van deze prop op deze wedstrijddatum?
    if d:
        for r in rijen:
            if fav_id_of(r.get("id", "")) == fav_id and str(r.get("datum") or "")[:10] == d:
                return str(r.get("id"))

    # 3. Nieuwe weddenschap.
    return make_resultaat_id(fav_id, d)


def index_resultaten(results: Optional[list] = None) -> dict:
    """{fav_id: [rijen]} — rijen gesorteerd op wedstrijddatum, nieuwste eerst.

    Vervangt `{r["id"]: r for r in load_resultaten()}`: één prop kan nu meerdere
    geplaatste weddenschappen hebben, dus een plat id→rij-mapping verliest er
    stilletjes een paar.
    """
    idx: dict = {}
    for r in (results if results is not None else load_resultaten()):
        idx.setdefault(fav_id_of(r.get("id", "")), []).append(r)
    for rijen in idx.values():
        rijen.sort(key=lambda r: str(r.get("datum") or ""), reverse=True)
    return idx


def kies_resultaat(idx: dict, fav_id: str, datum: str = "") -> dict:
    """De resultaat-rij van deze prop op deze wedstrijddatum.

    Zonder datum (of zonder treffer) de rij met de meest recente
    wedstrijddatum, zodat bestaande weergaven blijven werken.
    """
    rijen = idx.get(str(fav_id)) or []
    d = str(datum or "")[:10]
    if d:
        for r in rijen:
            if str(r.get("datum") or "")[:10] == d:
                return r
    return rijen[0] if rijen else {}


def _cutoff_date() -> str:
    return (tijd.today() - datetime.timedelta(days=HISTORY_DAYS)).isoformat()


def _get_used_session_ids() -> set:
    """Geeft alle session_ids terug die zijn gekoppeld aan een geplaatste weddenschap."""
    results = load_resultaten()
    return {r.get("source_session_id") for r in results if r.get("source_session_id")}


# ─── Geschiedenis ─────────────────────────────────────────────────────────────

def load_history() -> list:
    """Laad alle analyses: recent (< 7 dagen) OF gekoppeld aan een geplaatste weddenschap."""
    cutoff    = _cutoff_date()
    used_ids  = _get_used_session_ids()

    if _using_supabase:
        try:
            # Haal alles op; filter client-side op datum of gebruik
            resp = _sb_call(lambda: (
                _supabase.table("geschiedenis")
                .select("*")
                .order("datum", desc=True)
                .order("tijd", desc=True)
                .execute()
            ))
            result = []
            for r in (resp.data or []):
                sid = r.get("session_id", "")
                if r.get("datum", "") < cutoff and sid not in used_ids:
                    continue  # oud en ongebruikt → overslaan
                _ap = r.get("alle_props_json", "[]") or "[]"
                _ps = r.get("parlay_suggesties_json", "[]") or "[]"
                result.append({
                    "datum":             r.get("datum", ""),
                    "tijd":              r.get("tijd", ""),
                    "session_id":        sid,
                    "top5":              json.loads(r.get("top5_json", "[]")),
                    "alle_props_json":   json.loads(_ap),
                    "parlay_suggesties": json.loads(_ps),
                })
            return result
        except Exception:
            pass  # fallback naar JSON

    if not HISTORY_FILE.exists():
        return []
    try:
        entries = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
        return [
            e for e in entries
            if e.get("datum", "") >= cutoff or e.get("session_id", "") in used_ids
        ]
    except Exception:
        return []


def save_to_history(
    enriched: list,
    alle_props: Optional[list] = None,
    parlay_suggesties: Optional[list] = None,
) -> str:
    """Sla analyse op en geef de session_id terug."""
    now        = _now_local()
    datum      = now.strftime("%Y-%m-%d")
    tijd       = now.strftime("%H:%M")
    session_id = uuid.uuid4().hex[:12]
    top5  = enriched[:5]
    top5_data = [
        {
            "rank":     i + 1,
            "speler":   b["player"],
            "bet":      b["bet_type"],
            "odds":     str(b["odds"]),
            "ev_score": f"{b['ev']:+.3f}",
            "rating":   b["rating"],
            # extra velden voor geschiedenis-tab filtering
            "sport":    b.get("sport", ""),
            "composite": b.get("composite", 0),
            "player":   b.get("player", ""),
        }
        for i, b in enumerate(top5)
    ]

    # Alle positieve-EV props bewaren voor de geschiedenis-tab
    _alle = alle_props if alle_props is not None else [
        b for b in enriched if float(b.get("ev") or 0) > 0
    ]
    # Vereenvoudigd formaat zodat het niet te groot wordt
    _alle_compact = [
        {
            "player":    b.get("player", ""),
            "sport":     b.get("sport", ""),
            "bet_type":  b.get("bet_type", ""),
            "odds":      b.get("odds", ""),
            "ev":        round(float(b.get("ev") or 0), 4),
            "composite": round(float(b.get("composite") or 0), 4),
            "rating":    b.get("rating", ""),
        }
        for b in _alle
    ]

    if _using_supabase:
        try:
            entry_id = f"{datum}_{tijd}_{uuid.uuid4().hex[:6]}"
            _supabase.table("geschiedenis").insert({
                "id":                     entry_id,
                "datum":                  datum,
                "tijd":                   tijd,
                "session_id":             session_id,
                "top5_json":              json.dumps(top5_data, ensure_ascii=False),
                "alle_props_json":        json.dumps(_alle_compact, ensure_ascii=False),
                "parlay_suggesties_json": json.dumps(parlay_suggesties or [], ensure_ascii=False),
            }).execute()
            return session_id
        except Exception:
            # Nieuwe kolommen bestaan mogelijk nog niet — probeer met alleen originele kolommen
            try:
                _supabase.table("geschiedenis").insert({
                    "id":        entry_id,
                    "datum":     datum,
                    "tijd":      tijd,
                    "top5_json": json.dumps(top5_data, ensure_ascii=False),
                }).execute()
                return session_id
            except Exception:
                pass  # Supabase volledig onbeschikbaar → lokale fallback

    entry = {
        "datum":             datum,
        "tijd":              tijd,
        "session_id":        session_id,
        "top5":              top5_data,
        "alle_props_json":   _alle_compact,
        "parlay_suggesties": parlay_suggesties or [],
    }

    # Laad alle bestaande entries en prune slim:
    # bewaar alleen entries die recent zijn OF gekoppeld aan een geplaatste bet
    cutoff   = _cutoff_date()
    used_ids = _get_used_session_ids()
    try:
        if HISTORY_FILE.exists():
            all_entries = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
        else:
            all_entries = []
    except Exception:
        all_entries = []

    all_entries.insert(0, entry)
    all_entries = [
        e for e in all_entries
        if e.get("datum", "") >= cutoff or e.get("session_id", "") in used_ids
    ]
    try:
        HISTORY_FILE.write_text(
            json.dumps(all_entries, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        pass
    return session_id


# ─── Favorieten ───────────────────────────────────────────────────────────────

def load_favorieten() -> list:
    _cached = _ttl_get("favorieten")
    if _cached is not None:
        return _cached

    if _using_supabase:
        try:
            resp = _sb_call(lambda: (
                _supabase.table("favorieten")
                .select("*")
                .order("datum", desc=True)
                .execute()
            ))
            result = resp.data or []
            _ttl_set("favorieten", result)
            return result
        except Exception:
            pass

    if not FAV_FILE.exists():
        return []
    try:
        result = json.loads(FAV_FILE.read_text(encoding="utf-8"))
        _ttl_set("favorieten", result)
        return result
    except Exception:
        return []


def _write_favorieten(favs: list) -> str:
    """Schrijf de lokale favorieten-JSON. Geeft "" terug bij succes, anders de
    foutmelding — zelfde patroon als _write_resultaten(), zodat add_favoriet()
    kan melden dat een bet NERGENS is opgeslagen in plaats van stil te falen.
    """
    try:
        FAV_FILE.write_text(
            json.dumps(favs, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception as exc:
        return str(exc)
    finally:
        _ttl_clear("favorieten")
    return ""


def save_favorieten(favs: list) -> None:
    """Alleen gebruikt als Supabase niet beschikbaar is.

    Leegt zelf de TTL-cache. Die stond voorheen alleen bij de aanroepers, dus
    één vergeten _ttl_clear() betekende dat load_favorieten() tot 60 seconden
    verouderde data bleef teruggeven — een toegevoegde bet die "niet
    doorkwam". De cache legen hoort bij het schrijven, niet bij de aanroeper.

    Blijft bewust stil voor oudere aanroepers; wie de fout wil weten gebruikt
    _write_favorieten().
    """
    _write_favorieten(favs)


def add_favoriet(fav_id: str, bet: dict, source_session_id: str = "", game_date: str = "") -> dict:
    """Zet een bet op de shortlist (upsert op fav_id).

    Geeft een status-dict terug — zelfde patroon als upsert_resultaat():
        {"ok": bool, "error": str|None, "degraded": bool}

    * ok=False      -> de bet staat NERGENS.
    * degraded=True -> alleen naar de lokale JSON geschreven terwijl Supabase
                       wel is geconfigureerd. Net als bij save_parlay() is dat
                       hier geen "verdwijnt na een herstart" maar "per direct
                       onzichtbaar": load_favorieten() leest uitsluitend uit
                       Supabase en raakt de lokale JSON nooit aan zolang die
                       read lukt. De UI moet dit dus als FOUT tonen.

    Deze functie retourneerde eerder None en slikte elke fout in, waardoor een
    mislukte Supabase-write een groene "opgeslagen"-melding opleverde terwijl de
    bet nergens in de app te vinden was.
    """
    datum = tijd.today_iso()

    # ── Bestaande waarden beschermen ──────────────────────────────────────────
    # Dit is een UPSERT op make_fav_id(speler, bet_type), dus dezelfde prop die
    # langs twee wegen binnenkomt landt op dezelfde rij. Zet je een prop eerst
    # vanuit de 🔍 Analyse-tab op je shortlist (mét modelvoorspelling) en
    # importeer je later de betslip van diezelfde bet, dan overschreef die
    # import de rij — en screenshot_import.py geeft `composite` expliciet als
    # 0.0 mee, want een betslip van BetCity kent het model niet. Daarmee werd de
    # voorspelling gewist. Dat is precies waarom `composite` in 0 van de 361
    # favorieten stond en modelvalidatie onmogelijk was.
    #
    # Daarom: een leeg binnenkomend veld betekent "onbekend", niet "maak leeg".
    # Alleen een échte waarde mag een bestaande overschrijven.
    _oud = {}
    try:
        _oud = next((f for f in load_favorieten() if f.get("id") == fav_id), {}) or {}
    except Exception:
        _oud = {}

    def _behoud(nieuw, veld, leeg=("", None)):
        return nieuw if nieuw not in leeg else _oud.get(veld, nieuw)

    _composite = round(float(bet.get("composite") or 0), 4)
    if _composite <= 0:
        try:
            _composite = round(float(_oud.get("composite") or 0), 4)
        except (TypeError, ValueError):
            _composite = 0.0

    row = {
        "id":                fav_id,
        "datum":             datum,
        "game_date":         game_date or _oud.get("game_date") or datum,
        "speler":            bet.get("player", ""),
        "team":              _behoud(bet.get("team", ""), "team"),
        "bet":               bet.get("bet_type", ""),
        "odds":              round(float(bet.get("odds", 0)), 2),
        "ev_score":          round(float(bet.get("ev", 0)), 4),
        "sport":             bet.get("sport", ""),
        "bet365_status":     bet.get("bet365", {}).get("status", "unknown"),
        "source_session_id": _behoud(source_session_id, "source_session_id"),
        # Model-kalibratie velden — voor feedback loop in Bankroll tab
        "rating":            _behoud(bet.get("rating", ""), "rating"),
        "composite":         _composite,
        # Screenshot import velden
        "import_method":     _behoud(bet.get("import_method", ""), "import_method"),
        "bookmaker":         _behoud(bet.get("bookmaker", ""), "bookmaker"),
    }
    _sb_error = ""
    if _using_supabase:
        try:
            _supabase.table("favorieten").upsert(row).execute()
            _ttl_clear("favorieten")
            return {"ok": True, "error": None, "degraded": False}
        except Exception as _exc_full:
            # Nieuwe kolommen bestaan mogelijk nog niet — probeer zonder optionele kolommen
            _optional_cols = ("source_session_id", "rating", "composite",
                              "game_date", "import_method", "bookmaker", "team")
            _sb_error = str(_exc_full)
            try:
                row_basic = {k: v for k, v in row.items() if k not in _optional_cols}
                _supabase.table("favorieten").upsert(row_basic).execute()
                _note_schema_drift("favorieten", _optional_cols, _exc_full)
                _ttl_clear("favorieten")
                # Alleen optionele kolommen gemist — de bet zelf staat er wel.
                return {"ok": True, "error": _sb_error, "degraded": False}
            except Exception as _exc_basic:
                import logging; logging.warning(f"Supabase add_favoriet: {_exc_basic}")
                _sb_error = str(_exc_basic)  # Supabase onbeschikbaar → lokale fallback

    # JSON fallback — werk bij als de rij al bestaat, anders toevoegen.
    #
    # Stond hier eerder `if any(...): return` — een bestaande favoriet werd dan
    # stilzwijgend NIET bijgewerkt, terwijl het Supabase-pad hierboven wel een
    # echte upsert doet. Dezelfde aanroep had dus een ander resultaat afhankelijk
    # van welke backend actief was: aangepaste odds kwamen lokaal nooit aan.
    # De bescherming van bestaande waarden zit nu in `row` zelf (zie boven), dus
    # bijwerken is veilig — een leeg veld overschrijft niets meer.
    favs = load_favorieten()
    for _i, _f in enumerate(favs):
        if _f.get("id") == fav_id:
            favs[_i] = row
            break
    else:
        favs.insert(0, row)
    _local_err = _write_favorieten(favs)

    if _local_err:
        return {
            "ok": False,
            "error": (f"Supabase: {_sb_error} | lokaal: {_local_err}"
                      if _sb_error else _local_err),
            "degraded": False,
        }
    if _sb_error:
        return {"ok": True, "error": _sb_error, "degraded": True}
    return {"ok": True, "error": None, "degraded": False}


def remove_favoriet(fav_id: str) -> None:
    if _using_supabase:
        try:
            _supabase.table("favorieten").delete().eq("id", fav_id).execute()
            _ttl_clear("favorieten")
            return
        except Exception:
            pass

    save_favorieten([f for f in load_favorieten() if f.get("id") != fav_id])
    _ttl_clear("favorieten")


# ─── Resultaten ───────────────────────────────────────────────────────────────

def load_resultaten() -> list:
    _cached = _ttl_get("resultaten")
    if _cached is not None:
        return _cached

    if _using_supabase:
        try:
            resp = _sb_call(lambda: _supabase.table("resultaten").select("*").execute())
            result = resp.data or []
            _ttl_set("resultaten", result)
            return result
        except Exception:
            pass

    if not RESULTS_FILE.exists():
        return []
    try:
        result = json.loads(RESULTS_FILE.read_text(encoding="utf-8"))
        _ttl_set("resultaten", result)
        return result
    except Exception:
        return []


def save_resultaten(results: list) -> None:
    """Alleen gebruikt als Supabase niet beschikbaar is."""
    _write_resultaten(results)


def _write_resultaten(results: list):
    """Schrijf de lokale resultaten-JSON. Geeft None terug bij succes,
    anders de foutmelding als tekst.

    Bestaat zodat upsert_resultaat()/remove_resultaat() een mislukte lokale
    write kunnen rapporteren; save_resultaten() slikt de fout nog steeds in
    voor oudere aanroepers die geen status verwachten.
    """
    try:
        RESULTS_FILE.write_text(
            json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return None
    except Exception as e:
        import logging; logging.warning(f"_write_resultaten (lokale JSON): {e}")
        return str(e)
    finally:
        # Zie save_favorieten(): de cache legen hoort bij het schrijven.
        _ttl_clear("resultaten")


def upsert_resultaat(fav_id: str, fav: dict, uitkomst: str, inzet: float,
                     resultaat_id: str = "") -> dict:
    """Schrijf of werk een rij in de resultaten-tabel bij (de enige plek waar
    P&L geboekt wordt).

    Geeft een status-dict terug — zelfde patroon als update_parlay():
        {"ok": bool, "error": str|None, "degraded": bool}

    * ok=False       → de bet is NERGENS opgeslagen; de UI moet dit als fout tonen.
    * degraded=True  → alleen lokaal opgeslagen terwijl Supabase wél is
                       geconfigureerd. Op Streamlit Cloud (ephemeral filesystem)
                       is die rij bij de volgende herstart verdwenen, dus dit
                       verdient een waarschuwing in de UI.

    Reden: de functie retourneerde eerder None en slikte alle excepties in,
    waardoor een mislukte write nergens zichtbaar was en de app een groene
    bevestiging toonde terwijl er niets was geboekt.

    `resultaat_id` geef je mee als je een BESTAANDE rij bijwerkt waarvan je het
    id al hebt (dashboard, edit-formulier, terug-naar-open). Zonder dat
    argument is de aanroep "boek een weddenschap op deze prop + wedstrijddatum":
    bestaat die al dan wordt hij bijgewerkt, bestaat hij niet dan komt er een
    nieuwe rij bij — in plaats van de vorige bet op dezelfde prop te
    overschrijven.
    """
    odds = float(fav.get("odds", 1.0))
    if uitkomst == "gewonnen":
        wl = round(inzet * (odds - 1), 2)
    elif uitkomst == "verloren":
        wl = round(-inzet, 2)
    elif uitkomst == "void":
        wl = 0.0  # inzet teruggestort, netto neutraal
    else:  # "open" — nog niet gesettled, geen P&L boeken
        wl = 0.0
    _is_parlay = str(resultaat_id or fav_id).startswith("parlay_")

    # ── Datum bepalen ─────────────────────────────────────────────────────────
    # `datum` in deze tabel is de WEDSTRIJDDATUM — dat is wat de week- en
    # maandoverzichten en de bankroll nodig hebben om een bet in de juiste
    # periode te boeken.
    #
    # Hier stond eerder: "bestaat de rij al, behoud dan de bestaande datum".
    # Die regel was bedoeld voor een status-update (open → gewonnen), maar sloeg
    # ook toe bij een nieuwe bet op dezelfde prop en bij het edit-formulier —
    # waardoor een datum die de gebruiker zelf invulde stil werd weggegooid. De
    # datum wordt nu altijd overgenomen; welke RIJ je bijwerkt bepaalt
    # `resultaat_id` / de wedstrijddatum, niet dit veld.
    _datum_val = str(fav.get("datum") or tijd.today_iso())[:10]
    _row_id = _resolve_resultaat_id(fav_id, _datum_val, resultaat_id)

    row  = {
        "id":                _row_id,
        "datum":             _datum_val,
        "speler":            fav.get("speler") or fav.get("player", ""),
        "team":              fav.get("team", ""),   # team van speler/bet
        "bet":               fav.get("bet") or fav.get("bet_type", ""),
        "odds":              odds,
        "inzet":             round(inzet, 2),
        "uitkomst":          uitkomst,
        "winst_verlies":     wl,
        "sport":             fav.get("sport", ""),
        "ev_score":          fav.get("ev_score", 0.0),
        "is_parlay":         _is_parlay,
        "source_session_id": fav.get("source_session_id", ""),
        # Model-kalibratie velden — doorgegeven vanuit favoriet voor feedback loop
        "rating":            fav.get("rating", ""),
        "composite":         float(fav.get("composite") or 0),
        # Screenshot import velden
        "import_method":     fav.get("import_method", ""),
        "bookmaker":         fav.get("bookmaker", ""),
    }
    _sb_error = None
    if _using_supabase:
        try:
            _supabase.table("resultaten").upsert(row).execute()
            _ttl_clear("resultaten")
            return {"ok": True, "error": None, "degraded": False}
        except Exception as _exc_full:
            # Kolom bestaat mogelijk nog niet — probeer zonder optionele kolommen
            _optional_cols = ("source_session_id", "is_parlay", "rating",
                              "composite", "import_method", "bookmaker", "team")
            try:
                row_basic = {k: v for k, v in row.items() if k not in _optional_cols}
                _supabase.table("resultaten").upsert(row_basic).execute()
                _note_schema_drift("resultaten", _optional_cols, _exc_full)
                _ttl_clear("resultaten")
                # Alleen optionele kolommen gemist — id/inzet/uitkomst/winst_verlies
                # (alles wat de P&L bepaalt) is wél geboekt, dus dit is geen fout.
                return {"ok": True, "error": None, "degraded": False}
            except Exception as _exc_basic:
                # Supabase volledig onbeschikbaar → lokale fallback
                import logging; logging.warning(f"Supabase upsert_resultaat: {_exc_basic}")
                _sb_error = str(_exc_basic)

    results = [r for r in load_resultaten() if r.get("id") != _row_id]
    results.insert(0, row)
    _local_err = _write_resultaten(results)
    _ttl_clear("resultaten")
    if _local_err:
        return {
            "ok": False,
            "error": (f"Supabase: {_sb_error} | lokaal: {_local_err}"
                      if _sb_error else _local_err),
            "degraded": False,
        }
    if _sb_error:
        return {"ok": True, "error": _sb_error, "degraded": True}
    return {"ok": True, "error": None, "degraded": False}


def remove_resultaat(fav_id: str, datum: str = "") -> dict:
    """Verwijder één rij uit de resultaten-tabel.

    Geeft dezelfde status-dict terug als upsert_resultaat():
    {"ok": bool, "error": str|None, "degraded": bool}

    `fav_id` mag een resultaat-id zijn (Geplaatste Bets heeft dat in handen) of
    een fav_id. In het laatste geval bepaalt `datum` WELKE geplaatste
    weddenschap op die prop verdwijnt; zonder datum de oude-stijl rij. Zo
    verwijdert een 🗑️ op één bet niet langer per ongeluk een andere bet op
    dezelfde prop.
    """
    if datum and "#" not in str(fav_id) and not str(fav_id).startswith(("parlay_", "direct_")):
        _d = str(datum)[:10]
        _treffer = next(
            (str(r.get("id")) for r in load_resultaten()
             if fav_id_of(r.get("id", "")) == str(fav_id)
             and str(r.get("datum") or "")[:10] == _d),
            "",
        )
        fav_id = _treffer or _resolve_resultaat_id(fav_id, datum, "")
    _sb_error = None
    if _using_supabase:
        try:
            _supabase.table("resultaten").delete().eq("id", fav_id).execute()
            _ttl_clear("resultaten")
            return {"ok": True, "error": None, "degraded": False}
        except Exception as e:
            import logging; logging.warning(f"Supabase remove_resultaat: {e}")
            _sb_error = str(e)

    _local_err = _write_resultaten(
        [r for r in load_resultaten() if r.get("id") != fav_id]
    )
    _ttl_clear("resultaten")
    if _local_err:
        return {
            "ok": False,
            "error": (f"Supabase: {_sb_error} | lokaal: {_local_err}"
                      if _sb_error else _local_err),
            "degraded": False,
        }
    if _sb_error:
        return {"ok": True, "error": _sb_error, "degraded": True}
    return {"ok": True, "error": None, "degraded": False}


# ── Parlays ───────────────────────────────────────────────────────────────────

def load_parlays() -> list:
    """Laad alle opgeslagen parlays."""
    _cached = _ttl_get("parlays")
    if _cached is not None:
        return _cached

    if _using_supabase:
        try:
            res = _sb_call(lambda: _supabase.table("parlays").select("*").order("datum", desc=True).execute())
            rows = res.data or []
            for r in rows:
                for field in ("props_json", "legs_json", "legs_auto_json"):
                    if r.get(field) and isinstance(r[field], str):
                        try:
                            r[field] = json.loads(r[field])
                        except Exception:
                            pass
            _ttl_set("parlays", rows)
            return rows
        except Exception as e:
            import logging; logging.warning(f"Supabase load_parlays: {e}")
    path = _local_path("parlays.json")
    if path.exists():
        try:
            result = json.loads(path.read_text())
            # Zelfde string→dict conversie als het Supabase-pad hierboven, zodat
            # legs_json/legs_auto_json/props_json altijd dicts/lijsten zijn,
            # ongeacht welke databron gebruikt is (voorkomt AttributeError
            # verderop in de UI als een van deze velden per ongeluk als
            # JSON-string is opgeslagen).
            for r in result:
                for field in ("props_json", "legs_json", "legs_auto_json"):
                    if r.get(field) and isinstance(r[field], str):
                        try:
                            r[field] = json.loads(r[field])
                        except Exception:
                            pass
            _ttl_set("parlays", result)
            return result
        except Exception:
            pass
    return []


def save_parlay(parlay: dict) -> dict:
    """Sla een parlay op (upsert).

    Geeft een status-dict terug — zelfde patroon als upsert_resultaat() en
    update_parlay():
        {"ok": bool, "error": str|None, "degraded": bool}

    * ok=False      -> de parlay is NERGENS opgeslagen.
    * degraded=True -> alleen naar de lokale JSON geschreven terwijl Supabase
                       wel is geconfigureerd. Bij een parlay is dat erger dan
                       bij een resultaat-rij: load_parlays() leest in dat geval
                       UITSLUITEND uit Supabase en raakt de lokale JSON nooit
                       aan, dus zo'n parlay is METEEN onzichtbaar in de app --
                       niet pas na een herstart van Streamlit Cloud. Dat is
                       precies het "hij zegt dat hij geplaatst is maar hij
                       staat er niet in"-symptoom, dus de UI moet dit als FOUT
                       tonen, niet als waarschuwing.

    Deze functie retourneerde eerder None en slikte elke fout in. Een mislukte
    Supabase-write viel stil terug op de lokale JSON en de UI toonde alsnog een
    groene "parlay opgeslagen"-melding. Zelfde klasse fout als eerder bij
    update_parlay() en upsert_resultaat(); save_parlay() was de laatste.
    """
    import uuid as _uuid
    if "id" not in parlay:
        parlay["id"] = str(_uuid.uuid4())[:8]
    if "datum" not in parlay:
        parlay["datum"] = _now_local().isoformat()

    row = dict(parlay)
    for field in ("props_json", "legs_json", "legs_auto_json"):
        if isinstance(row.get(field), (list, dict)):
            row[field] = json.dumps(row[field], ensure_ascii=False)

    _sb_error = ""
    if _using_supabase:
        try:
            _supabase.table("parlays").upsert(row).execute()
            _ttl_clear("parlays")
            return {"ok": True, "error": None, "degraded": False}
        except Exception as e:
            import logging; logging.warning(f"Supabase save_parlay (full): {e}")
            _sb_error = str(e)
            # Retry zonder legs_json/legs_auto_json — kolommen bestaan mogelijk nog niet in Supabase
            try:
                row_no_legs = {k: v for k, v in row.items() if k not in ("legs_json", "legs_auto_json")}
                _supabase.table("parlays").upsert(row_no_legs).execute()
                _ttl_clear("parlays")
                # De parlay zelf staat er wel; alleen de leg-statussen ontbreken.
                # Dat raakt de P&L niet, dus geen fout.
                return {"ok": True, "error": _sb_error, "degraded": False}
            except Exception as e2:
                import logging; logging.warning(f"Supabase save_parlay (fallback): {e2}")
                _sb_error = str(e2)

    existing = load_parlays()
    existing = [p for p in existing if p.get("id") != parlay["id"]]
    existing.insert(0, parlay)
    _local_err = ""
    try:
        _local_path("parlays.json").write_text(json.dumps(existing, indent=2, ensure_ascii=False))
    except Exception as e3:
        _local_err = str(e3)
    _ttl_clear("parlays")

    if _local_err:
        return {
            "ok": False,
            "error": (f"Supabase: {_sb_error} | lokaal: {_local_err}"
                      if _sb_error else _local_err),
            "degraded": False,
        }
    if _sb_error:
        return {"ok": True, "error": _sb_error, "degraded": True}
    return {"ok": True, "error": None, "degraded": False}


def update_parlay(parlay_id: str, updates: dict) -> dict:
    """Update velden van een parlay.

    Retourneert altijd een status-dict {"ok": bool, "error": str|None} zodat de
    UI een eerlijke melding kan tonen. BELANGRIJK — vroeger gaf deze functie
    niets terug en werd bij een mislukte Supabase-write stilzwijgend
    teruggevallen op een retry ZONDER legs_json/legs_auto_json. Als `updates`
    ALLEEN uit die twee velden bestond (zoals bij het verwerken van
    leg-statussen), was die fallback-retry een complete no-op: er werd
    helemaal niets weggeschreven, maar de functie retourneerde alsnog
    "succes". De UI toonde dan "✅ Leg-statussen bijgewerkt", terwijl de
    leg-status in werkelijkheid nooit was opgeslagen — precies het "alsof er
    niets gebeurt"-symptoom dat Tom meldde. Nu geeft de functie expliciet
    ok=False + de originele foutmelding terug zodra legs_json/legs_auto_json
    niet daadwerkelijk zijn weggeschreven, zodat de aanroepende code dat kan
    tonen in plaats van een valse succesmelding.
    """
    if _using_supabase:
        row = dict(updates)
        for field in ("props_json", "legs_json", "legs_auto_json"):
            if isinstance(row.get(field), (list, dict)):
                row[field] = json.dumps(row[field], ensure_ascii=False)
        try:
            _supabase.table("parlays").update(row).eq("id", parlay_id).execute()
            _ttl_clear("parlays")
            return {"ok": True, "error": None}
        except Exception as e:
            import logging; logging.warning(f"Supabase update_parlay (full): {e}")
            _full_error = str(e)
            _had_legs = any(k in row for k in ("legs_json", "legs_auto_json"))
            # Retry zonder legs_json/legs_auto_json — kolommen bestaan mogelijk nog niet in Supabase
            row_no_legs = {k: v for k, v in row.items() if k not in ("legs_json", "legs_auto_json")}
            try:
                if row_no_legs:
                    _supabase.table("parlays").update(row_no_legs).eq("id", parlay_id).execute()
                _ttl_clear("parlays")
                if _had_legs:
                    # Fallback kan hier een no-op zijn geweest (row_no_legs leeg) —
                    # in beide gevallen zijn legs_json/legs_auto_json niet opgeslagen.
                    return {"ok": False, "error": _full_error}
                return {"ok": True, "error": None}
            except Exception as e2:
                import logging; logging.warning(f"Supabase update_parlay (fallback): {e2}")
                return {"ok": False, "error": str(e2)}
    existing = load_parlays()
    _found = False
    for p in existing:
        if p.get("id") == parlay_id:
            p.update(updates)
            _found = True
    try:
        _local_path("parlays.json").write_text(json.dumps(existing, indent=2, ensure_ascii=False))
    except Exception as e:
        _ttl_clear("parlays")
        return {"ok": False, "error": str(e)}
    _ttl_clear("parlays")
    if not _found:
        return {"ok": False, "error": f"parlay id '{parlay_id}' niet gevonden"}
    return {"ok": True, "error": None}


def delete_parlay(parlay_id: str) -> None:
    """Verwijder een parlay."""
    if _using_supabase:
        try:
            _supabase.table("parlays").delete().eq("id", parlay_id).execute()
            _ttl_clear("parlays")
            return
        except Exception as e:
            import logging; logging.warning(f"Supabase delete_parlay: {e}")
    existing = [p for p in load_parlays() if p.get("id") != parlay_id]
    _local_path("parlays.json").write_text(json.dumps(existing, indent=2, ensure_ascii=False))
    _ttl_clear("parlays")


def _local_path(filename: str) -> Path:
    """Hulpfunctie voor lokale bestandspaden."""
    return _BASE_DIR / filename


# ── Settings (eenvoudige key-value opslag) ────────────────────────────────────
#
# OPMERKING — Streamlit Cloud is ephemeral. settings.json wordt bij elke
# redeploy gewist. Daarom is Supabase de SOURCE OF TRUTH voor settings, en
# blijft de lokale JSON enkel een read-only backup-cache.

_SETTINGS_FILE = _BASE_DIR / "settings.json"

# Process-level cache zodat we transient Supabase-fouten kunnen overleven
# zonder direct terug te vallen op een lege/verouderde lokale JSON.
_settings_cache: dict = {}


def load_settings() -> dict:
    """Laad app-instellingen uit lokale JSON (backup/dev-fallback)."""
    if _SETTINGS_FILE.exists():
        try:
            return json.loads(_SETTINGS_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def save_settings(settings: dict) -> None:
    """Schrijf app-instellingen naar lokale JSON (alleen als backup-cache)."""
    try:
        _SETTINGS_FILE.write_text(
            json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        pass


def get_setting(key: str, default=None):
    """
    Laad een instelling, in volgorde van betrouwbaarheid:

        1. Supabase tabel 'settings'  ← source of truth
        2. process-cache (laatst-bekende waarde uit deze sessie)
        3. lokale settings.json (laatste backup)
        4. default

    Belangrijk: zodra Supabase een waarde teruggeeft, wordt die ook in de
    process-cache én lokale JSON gezet, zodat een volgende request bij een
    transient Supabase-fout niet plotseling een lege waarde krijgt.

    Supabase tabel aanmaken (éénmalig):
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
    """
    if _using_supabase:
        try:
            res = _sb_call(lambda: (
                _supabase.table("settings").select("value").eq("key", key).limit(1).execute()
            ))
            if res.data:
                raw = res.data[0].get("value")
                # Probeer numerieke conversie waar mogelijk
                if raw is None or raw == "":
                    val = default
                else:
                    try:
                        val = float(raw)
                    except (TypeError, ValueError):
                        val = raw
                if val not in (None, default):
                    _settings_cache[key] = val
                    # Lokale backup ook bijwerken zodat we offline iets hebben
                    s = load_settings()
                    s[key] = val
                    save_settings(s)
                return val
            # Key bestaat niet in Supabase — val door naar cache/lokaal
        except Exception:
            # Supabase niet bereikbaar — gebruik cache als die er is
            if key in _settings_cache:
                return _settings_cache[key]
    # Process-cache eerst (de actieve sessie heeft mogelijk al iets gezien)
    if key in _settings_cache:
        return _settings_cache[key]
    # Lokale JSON als laatste redmiddel
    val = load_settings().get(key, None)
    if val is not None:
        _settings_cache[key] = val
        return val
    return default


def set_setting(key: str, value) -> bool:
    """
    Sla een instelling op. Probeert Supabase + lokale JSON + cache.

    Geeft True terug als opslaan minstens ergens lukte. Geeft False terug
    als noch Supabase noch lokale JSON konden schrijven — dat is een
    rampscenario dat de UI aan de gebruiker MOET tonen.

    Bij een Supabase-fout (bijv. tabel ontbreekt of value-kolom is verkeerd
    type) wordt een schema-drift-melding geregistreerd, die bovenaan de app
    als banner verschijnt.
    """
    saved_anywhere = False
    sb_exc = None
    if _using_supabase:
        try:
            _sb_call(lambda: (
                _supabase.table("settings").upsert({"key": key, "value": str(value)}).execute()
            ))
            saved_anywhere = True
            # Supabase werkt weer → eventuele oude rode banner over deze tabel
            # mag verdwijnen; anders blijft die hangen voor de levensduur van
            # het Python-proces (Streamlit Cloud herstart maar zelden).
            _clear_schema_drift_notes_for("settings")
        except Exception as exc:
            sb_exc = exc
            _note_schema_drift("settings", ("key", "value"), exc)
    # Altijd lokaal als backup
    s = load_settings()
    s[key] = value
    try:
        save_settings(s)
        saved_anywhere = True
    except Exception:
        pass
    # Cache bijwerken zodat huidige sessie meteen klopt
    _settings_cache[key] = value
    return saved_anywhere


# ── Bankroll mutaties (opnames / stortingen) ──────────────────────────────────
#
# OPMERKING — Op Streamlit Cloud is bankroll_mutations.json ephemeral. Daarom
# is Supabase tabel 'bankroll_mutations' de source of truth. De lokale JSON
# wordt alleen bijgehouden als backup-cache.

_MUTATIONS_FILE = _BASE_DIR / "bankroll_mutations.json"
_mutations_migrated: bool = False  # one-time copy lokale JSON → Supabase


def _read_local_mutations() -> list:
    if _MUTATIONS_FILE.exists():
        try:
            return json.loads(_MUTATIONS_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return []


def _write_local_mutations(mutations: list) -> None:
    try:
        _MUTATIONS_FILE.write_text(
            json.dumps(mutations, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        pass


def _migrate_local_mutations_if_needed() -> None:
    """
    One-time helper: als er lokale mutations zijn die nog NIET in Supabase
    staan, kopieer ze door. Idempotent — kan veilig elke sessie draaien.
    """
    global _mutations_migrated
    if _mutations_migrated or not _using_supabase:
        return
    _mutations_migrated = True
    local = _read_local_mutations()
    if not local:
        return
    try:
        existing = _sb_call(lambda: _supabase.table("bankroll_mutations").select("id").execute())
        existing_ids = {r.get("id") for r in (existing.data or [])}
    except Exception:
        # Tabel bestaat waarschijnlijk niet — laat schema-drift dat melden
        return
    for m in local:
        mid = m.get("id")
        if not mid or mid in existing_ids:
            continue
        row = {
            "id":           mid,
            "datum":        m.get("datum", ""),
            "bedrag":       float(m.get("bedrag", 0) or 0),
            "omschrijving": m.get("omschrijving", "") or "",
        }
        try:
            _sb_call(lambda r=row: _supabase.table("bankroll_mutations").upsert(r).execute())
        except Exception:
            pass  # individuele rij gefaald — andere proberen we toch


def load_bankroll_mutations() -> list:
    """
    Laad bankroll-mutaties. Supabase is leidend; lokale JSON is fallback
    bij netwerkstoring of als de Supabase-tabel nog niet is aangemaakt.

    Synchroniseert opgehaalde Supabase-data naar de lokale JSON, zodat
    we bij een transient outage niet plotseling 0 mutaties tonen.
    """
    if _using_supabase:
        _migrate_local_mutations_if_needed()
        try:
            res = _sb_call(lambda: _supabase.table("bankroll_mutations").select("*").execute())
            data = res.data or []
            # Lokale backup updaten zodat we bij netwerkfout iets hebben
            _write_local_mutations(data)
            # Werken weer → oude waarschuwing weghalen
            _clear_schema_drift_notes_for("bankroll_mutations")
            return data
        except Exception as exc:
            _note_schema_drift("bankroll_mutations",
                               ("id", "datum", "bedrag", "omschrijving"), exc)
    return _read_local_mutations()


def save_bankroll_mutation(bedrag: float, omschrijving: str, datum: str = "") -> str:
    """
    Voeg een bankroll-mutatie toe. bedrag > 0 = storting, < 0 = opname.

    Schrijft naar Supabase EN naar lokale JSON. Geeft het mutation_id terug.
    Raised RuntimeError als opslaan nergens lukte (zeer zeldzaam — alleen
    als Supabase niet bereikbaar is EN het lokale filesystem read-only is).
    """
    import uuid as _uuid
    mutation_id = str(_uuid.uuid4())[:8]
    row = {
        "id":           mutation_id,
        "datum":        datum or _now_local().strftime("%Y-%m-%d"),
        "bedrag":       float(bedrag),
        "omschrijving": (omschrijving or "").strip() or ("Storting" if bedrag > 0 else "Opname"),
    }
    saved_anywhere = False
    sb_exc = None
    if _using_supabase:
        try:
            _sb_call(lambda: _supabase.table("bankroll_mutations").upsert(row).execute())
            saved_anywhere = True
            _clear_schema_drift_notes_for("bankroll_mutations")
        except Exception as exc:
            sb_exc = exc
            _note_schema_drift("bankroll_mutations",
                               ("id", "datum", "bedrag", "omschrijving"), exc)
    # Lokale backup bijwerken
    mutations = _read_local_mutations()
    if not any(m.get("id") == mutation_id for m in mutations):
        mutations.append(row)
        try:
            _write_local_mutations(mutations)
            saved_anywhere = True
        except Exception:
            pass
    if not saved_anywhere:
        raise RuntimeError(
            f"Mutatie kon nergens worden opgeslagen. Supabase fout: {sb_exc}"
        )
    return mutation_id


def delete_bankroll_mutation(mutation_id: str) -> bool:
    """Verwijder mutatie uit Supabase EN lokale JSON. Returns True als er
    daadwerkelijk iets verwijderd is."""
    deleted_anywhere = False
    if _using_supabase:
        try:
            _sb_call(lambda: (
                _supabase.table("bankroll_mutations").delete().eq("id", mutation_id).execute()
            ))
            deleted_anywhere = True
        except Exception:
            pass  # val terug op lokaal
    mutations = _read_local_mutations()
    new_list  = [m for m in mutations if m.get("id") != mutation_id]
    if len(new_list) != len(mutations):
        _write_local_mutations(new_list)
        deleted_anywhere = True
    return deleted_anywhere


def get_bankroll_mutations_total() -> float:
    """Netto som van alle mutaties (stortingen + opnames). Defensief tegen
    None, NaN, of niet-numerieke waarden die uit een corrupte rij kunnen komen."""
    import math
    total = 0.0
    for m in load_bankroll_mutations():
        raw = m.get("bedrag", 0)
        try:
            v = float(raw if raw not in (None, "") else 0)
            if math.isnan(v) or math.isinf(v):
                continue
            total += v
        except (TypeError, ValueError):
            continue
    return total


# ── Bank account mutaties (apart van de betting bankroll) ─────────────────────
#
# Hetzelfde patroon als bankroll_mutations: Supabase-tabel 'bank_mutations'
# is source of truth, lokale JSON is backup-cache.
#
# Supabase tabel aanmaken (éénmalig — idempotent):
#
#   CREATE TABLE IF NOT EXISTS bank_mutations (
#       id           TEXT PRIMARY KEY,
#       datum        TEXT NOT NULL,
#       bedrag       REAL NOT NULL,
#       omschrijving TEXT
#   );
#   ALTER TABLE bank_mutations DISABLE ROW LEVEL SECURITY;
#   DROP POLICY IF EXISTS "anon_full_access" ON bank_mutations;
#   CREATE POLICY "anon_full_access" ON bank_mutations
#       FOR ALL TO anon, authenticated USING (true) WITH CHECK (true);

_BANK_FILE = _BASE_DIR / "bank_mutations.json"


def _read_local_bank_mutations() -> list:
    if _BANK_FILE.exists():
        try:
            return json.loads(_BANK_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return []


def _write_local_bank_mutations(mutations: list) -> None:
    try:
        _BANK_FILE.write_text(
            json.dumps(mutations, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        pass


def load_bank_mutations() -> list:
    """Laad bankrekening-mutaties. Supabase leidend, lokale JSON als fallback."""
    if _using_supabase:
        try:
            res = _sb_call(lambda: _supabase.table("bank_mutations").select("*").execute())
            data = res.data or []
            _write_local_bank_mutations(data)
            _clear_schema_drift_notes_for("bank_mutations")
            return data
        except Exception as exc:
            _note_schema_drift("bank_mutations",
                               ("id", "datum", "bedrag", "omschrijving"), exc)
    return _read_local_bank_mutations()


def save_bank_mutation(bedrag: float, omschrijving: str, datum: str = "") -> str:
    """
    Voeg een bankrekening-mutatie toe. bedrag > 0 = bijschrijving, < 0 = afschrijving.
    Geeft het mutation_id terug.
    """
    import uuid as _uuid
    mutation_id = str(_uuid.uuid4())[:8]
    row = {
        "id":           mutation_id,
        "datum":        datum or _now_local().strftime("%Y-%m-%d"),
        "bedrag":       float(bedrag),
        "omschrijving": (omschrijving or "").strip() or ("Bijschrijving" if bedrag > 0 else "Afschrijving"),
    }
    saved_anywhere = False
    if _using_supabase:
        try:
            _sb_call(lambda: _supabase.table("bank_mutations").upsert(row).execute())
            saved_anywhere = True
            _clear_schema_drift_notes_for("bank_mutations")
        except Exception as exc:
            _note_schema_drift("bank_mutations",
                               ("id", "datum", "bedrag", "omschrijving"), exc)
    mutations = _read_local_bank_mutations()
    if not any(m.get("id") == mutation_id for m in mutations):
        mutations.append(row)
        try:
            _write_local_bank_mutations(mutations)
            saved_anywhere = True
        except Exception:
            pass
    if not saved_anywhere:
        raise RuntimeError("Bank-mutatie kon nergens worden opgeslagen.")
    return mutation_id


def delete_bank_mutation(mutation_id: str) -> bool:
    """Verwijder een bankrekening-mutatie. Returns True als iets verwijderd is."""
    deleted_anywhere = False
    if _using_supabase:
        try:
            _sb_call(lambda: (
                _supabase.table("bank_mutations").delete().eq("id", mutation_id).execute()
            ))
            deleted_anywhere = True
        except Exception:
            pass
    mutations = _read_local_bank_mutations()
    new_list = [m for m in mutations if m.get("id") != mutation_id]
    if len(new_list) != len(mutations):
        _write_local_bank_mutations(new_list)
        deleted_anywhere = True
    return deleted_anywhere


def get_bank_mutations_total() -> float:
    """Netto som van alle bankrekening-mutaties. Defensief tegen None/NaN."""
    import math
    total = 0.0
    for m in load_bank_mutations():
        raw = m.get("bedrag", 0)
        try:
            v = float(raw if raw not in (None, "") else 0)
            if math.isnan(v) or math.isinf(v):
                continue
            total += v
        except (TypeError, ValueError):
            continue
    return total


# ── Direct bet (gesloten weddenschap direct naar resultaten) ──────────────────

def add_direct_bet(speler: str, sport: str, bet_type: str, odds: float,
                   inzet: float, uitkomst: str, datum: str = "",
                   ev_score: float = 0.0) -> str:
    """Voeg een al gezette weddenschap direct toe aan resultaten, zonder favorieten."""
    import uuid as _uuid
    fav_id = f"direct_{_uuid.uuid4().hex[:10]}"
    fav = {
        "speler":    speler,
        "bet":       bet_type,
        "sport":     sport,
        "odds":      odds,
        "ev_score":  ev_score,
        "datum":     datum or tijd.today_iso(),
    }
    upsert_resultaat(fav_id, fav, uitkomst, inzet)
    return fav_id
