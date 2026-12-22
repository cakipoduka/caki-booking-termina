"""
CAKI Upisi u SŠ — pipeline_upisi.py
Pomoćne funkcije za rad s Učenici/Prijave tabovima preko gspread-a.
Isti stack kao baza zadataka (get_credentials/get_gspread_client pattern).
"""
import io
import os
import random
import re
import string
import time
import json
import math
import unicodedata
from decimal import Decimal, ROUND_HALF_UP
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import gspread
import pandas as pd
from google.oauth2.service_account import Credentials
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

# Nazivi komponenti — kod : čitljiva labela za dropdown
KOMPONENTE = {
    "MAT-KRATKI": "Matematika — kratki (20h)",
    "MAT-DUGI": "Matematika — dugi (36h)",
    "PRELOG-KRATKI": "Prelog — kratki (34h)",
    "PRELOG-DUGI": "Prelog — dugi (46h)",
    "HR": "Hrvatski (10h)",
    "ENG": "Engleski (10h)",
    "SIM-A": "Simulacija A — Prelog",
    "SIM-B": "Simulacija B — Matematika (matematičke gimnazije)",
    "SIM-C": "Simulacija C — Matematika i hrvatski (opće gimnazije)",
}

STATUSI_POZIVA = ["Čeka poziv", "Potvrdio", "Čeka", "Odustao"]

# Ista konstanta kao u Apps Scriptu — mijenja se jednom godišnje
SEZONA = "2026/27"

# Koje komponente uopće imaju tjedne termine za booking (SIM-* i HR isključeni — drugi obrasci rasporeda)
KOMPONENTE_ZA_BOOKING = ["MAT-KRATKI", "MAT-DUGI", "PRELOG-KRATKI", "PRELOG-DUGI", "ENG"]

# 14.12.2026.: rok za uplatu rezervacije ("Rezervirano" → "Potvrđeno") je UKINUT (Cakijeva odluka:
# ponude za plaćanje idu naknadno zbog praga PDV-a od 60.000 €). Rezervacija zato drži mjesto
# neograničeno — sve dok je admin ne potvrdi ili dok se ne otkaže. Prijašnje pravilo (istjek
# nakon 5 dana) oslobađalo je mjesta i stvaralo pretrpanost termina.

# Koliko sati nakon telefonske potvrde ("Potvrdio") ponuda smije krenuti (§23.6: jedinstveno 36h
# za sve programe, odluka 22.9.2026.). Mijenja se samo ovdje.
# 1.10.2026.: 0 (bilo 36) — ponuda ionako ne ide u Solo bez pregleda i klika u 💶 Financije,
# pa nema razloga čekati; nacrt se pojavi u roku ~5 min nakon "Potvrdio" (trigger sastaviNacrte).
POSALJI_NAKON_SATI = 0

# Streamlit Cloud radi u UTC vremenu, a Apps Script u zagrebačkom — sva vremena koja
# Apps Script čita (posalji_nakon) moraju biti zagrebačka, inače se ponuda šalje 1-2 h ranije.
ZAGREB = ZoneInfo("Europe/Zagreb")


def sada_zagreb() -> datetime:
    """Trenutno vrijeme u Zagrebu, bez oznake zone (isti oblik koji Apps Script očekuje)."""
    return datetime.now(ZAGREB).replace(tzinfo=None)

# Popis nastavnika — jednostavan popis imena, dovoljno za sad (bez zasebnog Nastavnici taba)
NASTAVNICI = ["Caki (ja)", "Neira", "Slađana", "Mirela", "Ivica", "Martina"]

# --- Matura predmeti (nema Cjenik šifri kao za Upise — v. CRM master §21.2, otvoreno) ---
# Predmeti se dodaju BEZ komponenta/nacin_placanja, isti oblik retka kakav piše
# CAKI_matura_onFormSubmit.gs. Kad Cjenik za Maturu bude definiran, ovo se nadograđuje.
PREDMETI_MATURA = {
    "hrvatski": "Hrvatski",
    "matematika": "Matematika",
    "engleski": "Engleski",
    "fizika": "Fizika",
    "kemija": "Kemija",
    "biologija": "Biologija",
    "fizika_medicina": "Fizika (Paket MEDICINA)",
    "kemija_medicina": "Kemija (Paket MEDICINA)",
    "biologija_medicina": "Biologija (Paket MEDICINA)",
}

# Predmeti za koje se pita razina ispita A/B (v. §21.2)
PREDMETI_S_RAZINOM = ["matematika", "engleski"]

NACINI_PRACENJA = ["uživo", "isključivo online"]
DANI_U_TJEDNU = ["Ponedjeljak", "Utorak", "Srijeda", "Četvrtak", "Petak", "Subota", "Nedjelja"]

# --- Instrukcije (individualne/male-grupne, odvojeno od Upisi grupnih Termina/Dolazaka) ---
INSTRUKCIJE_TRAJANJA = [45, 60, 90, 120]  # minuta
INSTRUKCIJE_OBLICI = ["Individualno", "Grupa", "Online"]  # Online = individualno na daljinu (26.9.2026.)


# --- Autentifikacija (identično baza zadataka) ---

def get_credentials(service_account_info: dict):
    return Credentials.from_service_account_info(service_account_info, scopes=SCOPES)


class PonoviHTTPClient(gspread.http_client.HTTPClient):
    """Google Sheets povremeno odbije zahtjev: previše čitanja u minuti (greška 429) ili kratki
    kvar na Googleovoj strani (5xx). Umjesto crvene greške u aplikaciji pričeka i pokuša ponovno —
    ukupno do ~65 s, jer Googleova kvota (60 čitanja u minuti) se obnavlja svake minute.
    Druge greške (npr. nema pristupa) javlja odmah."""

    CEKANJA = (2, 5, 10, 18, 30, None)

    def request(self, *args, **kwargs):
        for cekanje in self.CEKANJA:
            try:
                return super().request(*args, **kwargs)
            except gspread.exceptions.APIError as e:
                kod = int(getattr(e, "code", 0) or 0)
                if cekanje is None or not (kod in (408, 429) or kod >= 500):
                    raise
                time.sleep(cekanje)


TAB_KES_SEKUNDI = 300


def kesiraj_tabove(spreadsheet, ttl: int = TAB_KES_SEKUNDI):
    """sheet.worksheet("Naziv") svaki put pita Google za popis tabova (1 čitanje). Ovdje se
    rezultat pamti 5 min, pa se broj čitanja po stranici otprilike prepolovi (27.9.2026.)."""
    izvorni = spreadsheet.worksheet
    kes = {}

    def worksheet(title):
        sada = time.time()
        zapis = kes.get(title)
        if zapis and sada - zapis[1] < ttl:
            return zapis[0]
        ws = izvorni(title)
        kes[title] = (ws, sada)
        return ws

    spreadsheet.worksheet = worksheet
    return spreadsheet


def get_gspread_client(service_account_info: dict):
    klijent = gspread.authorize(get_credentials(service_account_info), http_client=PonoviHTTPClient)
    izvorni_open = klijent.open_by_key
    klijent.open_by_key = lambda key: kesiraj_tabove(izvorni_open(key))
    return klijent


# --- Učitavanje podataka ---

def _load_worksheet_df(ws) -> pd.DataFrame:
    """Robustno učitavanje - radi ispravno i kad tab ima samo header, bez ijednog retka podataka.
    Zaglavlje se posebno čita samo kad tab nema redaka (inače 1 čitanje umjesto 2)."""
    records = ws.get_all_records()
    if not records:
        df = pd.DataFrame(columns=ws.row_values(1))
    else:
        df = pd.DataFrame(records)
    df["_row"] = range(2, len(df) + 2)
    return df


def load_ucenici(sheet) -> pd.DataFrame:
    return _load_worksheet_df(sheet.worksheet("Učenici"))


def load_prijave(sheet) -> pd.DataFrame:
    return _load_worksheet_df(sheet.worksheet("Prijave"))


# --- Uređivanje kontakt podataka učenika ---

def azuriraj_ucenika(sheet, row_number: int, polja: dict):
    """polja = {"ime_djeteta": "...", "mobitel_djeteta": "...", ...}

    2.11.2026.: sva polja JEDNIM pozivom i kao čisti tekst (RAW). Prije je svako polje bio poseban
    poziv prema Googleu (spremanje je moglo zapeti na kvoti), a Sheets je broj 0911234567
    pretvarao u 911234567 (izgubila se nula). Stupci kojih nema u tabu se preskaču, kao i prije."""
    ws = sheet.worksheet("Učenici")
    headers = ws.row_values(1)
    polja = {k: ("" if v is None else v if isinstance(v, (int, float)) else str(v))
             for k, v in polja.items() if k in headers}
    _azuriraj_polja(ws, int(row_number), polja, headers)


def ocisti_duplikat_flag(sheet, row_number: int):
    azuriraj_ucenika(sheet, row_number, {"moguci_duplikat_id": ""})


def spoji_ucenike(sheet, primarni_id: str, duplikat_id: str):
    """Prebacuje sve Prijave retke s duplikat_id na primarni_id, briše duplikat iz Učenici."""
    ws_prijave = sheet.worksheet("Prijave")
    prijave = ws_prijave.get_all_records()
    headers = ws_prijave.row_values(1)
    col_ucenik_id = headers.index("ucenik_id") + 1

    for i, red in enumerate(prijave, start=2):
        if red.get("ucenik_id") == duplikat_id:
            ws_prijave.update_cell(i, col_ucenik_id, primarni_id)

    ws_ucenici = sheet.worksheet("Učenici")
    ucenici = ws_ucenici.get_all_records()
    for i, red in enumerate(ucenici, start=2):
        if red.get("ucenik_id") == duplikat_id:
            ws_ucenici.delete_rows(i)
            break


# --- Status poziva ---

def postavi_status_poziva(sheet, ucenik_id: str, novi_status: str):
    """Postavlja status_kontakta na sve 'Čeka poziv' retke tog učenika.
    Ako je novi_status == 'Potvrdio', upisuje i posalji_nakon = sada + POSALJI_NAKON_SATI (0 h od 1.10.2026.)."""
    ws = sheet.worksheet("Prijave")
    prijave = ws.get_all_records()
    headers = ws.row_values(1)
    col_status = headers.index("status_kontakta") + 1
    col_posalji = headers.index("posalji_nakon") + 1 if "posalji_nakon" in headers else None

    posalji_nakon_vrijednost = ""
    if novi_status == "Potvrdio":
        posalji_nakon_vrijednost = (sada_zagreb() + timedelta(hours=POSALJI_NAKON_SATI)).strftime("%Y-%m-%d %H:%M:%S")

    azurirano = 0
    for i, red in enumerate(prijave, start=2):
        if red.get("ucenik_id") == ucenik_id and red.get("status_kontakta") == "Čeka poziv":
            ws.update_cell(i, col_status, novi_status)
            if novi_status == "Potvrdio" and col_posalji:
                ws.update_cell(i, col_posalji, posalji_nakon_vrijednost)
            azurirano += 1

    return azurirano


def oznaci_otkazano(sheet, row_number: int):
    ws = sheet.worksheet("Prijave")
    headers = ws.row_values(1)
    col_status = headers.index("status_kontakta") + 1
    ws.update_cell(row_number, col_status, "Otkazano")


# --- Dodavanje nove komponente postojećem učeniku ---

def kljuc_prijave(red) -> str:
    """Što se NE smije ponoviti kod istog učenika u istoj sezoni: isti Matura predmet (s razinom)
    ili ista komponenta Upisa. 21.10.2026. — dvoklik na „➕ Dodaj predmet” je upisivao dva reda,
    pa se učenik pojavljivao dvaput u slaganju rasporeda i dvaput na ponudi."""
    g = lambda k: _cisto(red.get(k, "")).strip()      # noqa: E731  (_cisto: NaN iz pandasa -> "")
    program = g("program_tip") or ("Upisi" if g("komponenta") else "")
    if program == "Matura":
        return "MATURA|" + g("predmet").lower() + "|" + g("razina_ispita").upper()
    if program == "Instrukcije":
        return "INSTRUKCIJE|" + g("predmet").lower()
    return "UPISI|" + g("komponenta").upper()


def prijava_vec_postoji(df_prijave, ucenik_id: str, kljuc: str, sezona: str = SEZONA) -> bool:
    """True ako učenik u ovoj sezoni već ima AKTIVNU prijavu s istim ključem (otkazane/odustale
    se ne gledaju — predmet se smije ponovno dodati nakon otkazivanja)."""
    if df_prijave is None or getattr(df_prijave, "empty", True):
        return False
    for _, r in df_prijave.iterrows():
        if str(r.get("ucenik_id", "")).strip() != str(ucenik_id).strip():
            continue
        if str(r.get("status_kontakta", "") or "").strip() in STATUSI_NEAKTIVNI:
            continue
        sez = str(r.get("sezona", "") or "").strip()
        if sezona and sez and sez != sezona:
            continue
        if kljuc_prijave(r) == kljuc:
            return True
    return False


def duple_prijave(df_prijave, ucenik_id: str = "", sezona: str = SEZONA) -> list:
    """Postojeći duplikati u tabu Prijave: [{ucenik_id, ime_djeteta, kljuc, opis, zadrzi, duplikati}].
    `zadrzi` = najstariji redak_id (ostaje), `duplikati` = ostali (njih se otkazuje)."""
    if df_prijave is None or getattr(df_prijave, "empty", True):
        return []
    grupe = {}
    for _, r in df_prijave.iterrows():
        uid = str(r.get("ucenik_id", "")).strip()
        if not uid or (ucenik_id and uid != str(ucenik_id).strip()):
            continue
        if str(r.get("status_kontakta", "") or "").strip() in STATUSI_NEAKTIVNI:
            continue
        sez = str(r.get("sezona", "") or "").strip()
        if sezona and sez and sez != sezona:
            continue
        k = kljuc_prijave(r)
        if k.endswith("||") or k in ("UPISI|", "MATURA||", "INSTRUKCIJE|"):
            continue                       # redak bez predmeta/komponente nije duplikat
        grupe.setdefault((uid, k), []).append(r)
    out = []
    for (uid, k), redci in grupe.items():
        if len(redci) < 2:
            continue
        redci = sorted(redci, key=lambda r: str(r.get("timestamp_prijave", "") or ""))
        prvi = redci[0]
        out.append({"ucenik_id": uid, "ime_djeteta": str(prvi.get("ime_djeteta", "")), "kljuc": k,
                    "opis": k.split("|", 1)[1].replace("|", " ").strip() or k,
                    "zadrzi": str(prvi.get("redak_id", "")),
                    "duplikati": [str(r.get("redak_id", "")) for r in redci[1:]]})
    return sorted(out, key=lambda x: (x["ime_djeteta"], x["opis"]))


def arhiviraj_prijavu(sheet, redak_id: str, razlog: str = "") -> None:
    """21.10.2026. (Cakijev zahtjev): makni prijavu s popisa 📥 Upiti, ali ZADRŽI kontakt u bazi.
    Koristi se za stare uvezene prijave i za one koji odustanu nakon prijave. Ništa se ne briše —
    prijava dobije status Otkazano i napomenu, a učenik ostaje u Učenicima sa svim kontaktima."""
    ws = sheet.worksheet("Prijave")
    headers = ws.row_values(1)
    df = _load_worksheet_df(ws)
    red = df[df["redak_id"].astype(str) == str(redak_id)]
    if red.empty:
        raise ValueError("Prijava nije pronađena — osvježi stranicu.")
    r = red.iloc[0]
    stara = _cisto(r.get("napomena"))
    oznaka = "🗄️ Maknuto s upita " + sada_zagreb().strftime("%d.%m.%Y.") + (f" — {razlog}" if razlog else "")
    polja = {"status_kontakta": "Otkazano", "napomena": (oznaka + ". " + stara)[:1000]}
    _azuriraj_polja(ws, int(r["_row"]), {k: v for k, v in polja.items() if k in headers}, headers)


def arhiviraj_prijave(sheet, redak_ids, razlog: str = "") -> int:
    """Skupno maknuće (npr. svi uvezeni upiti stariji od 30 dana). Vraća broj maknutih."""
    n = 0
    for rid in list(redak_ids):
        try:
            arhiviraj_prijavu(sheet, rid, razlog)
            n += 1
        except ValueError:
            continue
    return n


def otkazi_duplu_prijavu(sheet, redak_id: str) -> None:
    """Duplikat se ne briše (povijest ostaje) nego dobiva status Otkazano + napomenu."""
    ws = sheet.worksheet("Prijave")
    headers = ws.row_values(1)
    df = _load_worksheet_df(ws)
    red = df[df["redak_id"].astype(str) == str(redak_id)]
    if red.empty:
        raise ValueError("Prijava nije pronađena — osvježi stranicu.")
    r = red.iloc[0]
    stara = str(r.get("napomena", "") or "")
    polja = {"status_kontakta": "Otkazano",
             "napomena": ("🧹 Duplikat (otkazano " + sada_zagreb().strftime("%d.%m.%Y.") + "). "
                          + stara)[:1000]}
    _azuriraj_polja(ws, int(r["_row"]), {k: v for k, v in polja.items() if k in headers}, headers)


def dodaj_komponentu(sheet, ucenik_id: str, ime_djeteta: str, komponenta_kod: str, nacin_placanja: str, napomena: str = ""):
    ws = sheet.worksheet("Prijave")
    # 21.10.2026.: isti program dvaput kod istog učenika = greška (dvoklik, dvostruka ponuda)
    if prijava_vec_postoji(_load_worksheet_df(ws), ucenik_id,
                           kljuc_prijave({"komponenta": komponenta_kod})):
        raise ValueError(f"{ime_djeteta} već ima aktivnu prijavu za {KOMPONENTE.get(komponenta_kod, komponenta_kod)}. "
                         "Ako je stara prijava pogrešna, prvo je otkaži.")
    redak_id = "".join(random.choices(string.ascii_lowercase + string.digits, k=12))
    ws.append_row([
        redak_id,
        str(ucenik_id),
        str(ime_djeteta),
        str(komponenta_kod),
        str(nacin_placanja),
        "Čeka poziv",
        "Ne",
        str(napomena),
        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "",
        "",
        SEZONA,
    ])


def dodaj_instrukcije_predmet(sheet, ucenik_id: str, ime_djeteta: str, predmet: str,
                             stupanj_skolovanja: str = "", oblik_instrukcija: str = "", napomena: str = ""):
    """21.10.2026.: predmet instrukcija postojećem učeniku — isti obrazac kao Matura/Upisi, da se sva
    tri programa dodaju s jednog mjesta. Učenik SMIJE imati instrukcije uz Maturu ili Upise (maturant
    koji usred godine traži instrukcije, 8. razred s programa Upisi…), samo ne isti predmet dvaput.
    Status je "Čeka poziv" → predmet se odmah vidi u 📥 Upiti za instrukcije i može se dodijeliti."""
    if not str(predmet or "").strip():
        raise ValueError("Odaberi predmet.")
    if not str(stupanj_skolovanja or "").strip():
        raise ValueError("Za instrukcije odaberi i stupanj školovanja (OŠ / SŠ / Fakultet).")
    ws = sheet.worksheet("Prijave")
    headers = ws.row_values(1)
    if prijava_vec_postoji(_load_worksheet_df(ws), ucenik_id,
                           kljuc_prijave({"program_tip": "Instrukcije", "predmet": predmet})):
        raise ValueError(f"{ime_djeteta} već ima aktivnu prijavu za instrukcije iz {predmet}. "
                         "Ako je stara prijava pogrešna, prvo je otkaži.")
    redak_id = "".join(random.choices(string.ascii_lowercase + string.digits, k=12))
    _dodaj_red_po_nazivu(ws, {
        "redak_id": redak_id, "ucenik_id": str(ucenik_id), "ime_djeteta": str(ime_djeteta),
        "program_tip": "Instrukcije", "predmet": str(predmet),
        "stupanj_skolovanja": str(stupanj_skolovanja), "oblik_instrukcija": str(oblik_instrukcija or ""),
        "status_kontakta": "Čeka poziv", "napomena": str(napomena or "")[:1000],
        "timestamp_prijave": sada_zagreb().strftime("%Y-%m-%d %H:%M:%S"), "sezona": SEZONA,
    }, headers)
    return redak_id


def dodaj_maturu_predmet(sheet, ucenik_id: str, ime_djeteta: str, predmet: str,
                          razina_ispita: str = "", nacin_pracenja: str = "", napomena: str = ""):
    """Dodaje jedan Matura predmet postojećem učeniku. Piše po NAZIVU stupca (ne
    pozicijski) da radi bez obzira gdje su stupci program_tip/predmet/... u headeru —
    isti pristup kao CAKI_matura_onFormSubmit.gs."""
    ws = sheet.worksheet("Prijave")
    headers = ws.row_values(1)
    # 21.10.2026.: isti predmet (s razinom) dvaput kod istog učenika = greška (dvoklik je upisivao
    # dva reda → učenik dvaput u slaganju rasporeda i dvaput na ponudi)
    if prijava_vec_postoji(_load_worksheet_df(ws), ucenik_id,
                           kljuc_prijave({"program_tip": "Matura", "predmet": predmet,
                                          "razina_ispita": razina_ispita})):
        naziv = PREDMETI_MATURA.get(predmet, predmet)
        raise ValueError(f"{ime_djeteta} već ima aktivnu prijavu za {naziv}"
                         + (f" ({razina_ispita} razina)" if razina_ispita else "")
                         + ". Ako je stara prijava pogrešna, prvo je otkaži.")

    redak_id = "".join(random.choices(string.ascii_lowercase + string.digits, k=12))
    vrijednosti = {
        "redak_id": redak_id,
        "ucenik_id": str(ucenik_id),
        "ime_djeteta": str(ime_djeteta),
        "status_kontakta": "Čeka poziv",
        "napomena": str(napomena),
        "timestamp_prijave": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "sezona": SEZONA,
        "program_tip": "Matura",
        "predmet": str(predmet),
        "stupanj_skolovanja": "Srednja škola",
        "razina_ispita": str(razina_ispita),
        "nacin_pracenja": str(nacin_pracenja),
    }

    red = ["" for _ in headers]
    for naziv, vrijednost in vrijednosti.items():
        if naziv in headers:
            red[headers.index(naziv)] = vrijednost
    ws.append_row(red)

# ============================================================
# GRUPE / REZERVACIJE — booking sustav
# ============================================================

def postavi_tabove_booking(sheet):
    """Kreira 'Grupe' i 'Rezervacije' tabove ako ne postoje. Pokreni jednom ručno."""
    postojeci = [ws.title for ws in sheet.worksheets()]

    if "Grupe" not in postojeci:
        ws = sheet.add_worksheet(title="Grupe", rows=200, cols=11)
        ws.append_row([
            "grupa_id", "program", "dan", "vrijeme", "ucionica",
            "kapacitet", "tip", "aktivna", "admin_rezervirano", "redovni_nastavnik", "sezona"
        ])

    if "Rezervacije" not in postojeci:
        ws = sheet.add_worksheet(title="Rezervacije", rows=500, cols=8)
        ws.append_row([
            "rezervacija_id", "grupa_id", "ucenik_id", "ime_djeteta",
            "kontakt_roditelja", "vrijeme_rezervacije", "status", "sezona"
        ])


def load_grupe(sheet) -> pd.DataFrame:
    return _load_worksheet_df(sheet.worksheet("Grupe"))


def load_rezervacije(sheet) -> pd.DataFrame:
    return _load_worksheet_df(sheet.worksheet("Rezervacije"))


def kreiraj_grupu(sheet, program, dan, vrijeme, ucionica, kapacitet, tip, aktivna=True, redovni_nastavnik="",
                  nastavnici=None):
    """Redak se slaže PO ZAGLAVLJU taba Grupe. Razdoblje: spremi_razdoblje(grupa_id, ...).
    6.12.2026.: `nastavnici` = profesori s pristupom (višepredmetni programi, npr. PRELOG: dva fizičara,
    biologinja, kemičar) — tada se stupac "nastavnici" po potrebi doda na desni kraj taba."""
    popis = nastavnici_iz_teksta(nastavnici)
    ws = sheet.worksheet("Grupe")
    headers = ws.row_values(1)
    if popis and STUPAC_NASTAVNICI_GRUPE not in headers:
        # zaglavlje je zaštićeno — ne pokušavamo ga mijenjati (APIError 400), a grupu bez popisa ne stvaramo
        raise ValueError(PORUKA_STUPAC_NASTAVNICI.replace("**", ""))
    grupa_id = "".join(random.choices(string.ascii_uppercase + string.digits, k=6))
    vrijednosti = {
        "grupa_id": grupa_id, "program": program, "dan": dan, "vrijeme": vrijeme, "ucionica": ucionica,
        "kapacitet": kapacitet, "tip": tip, "aktivna": "da" if aktivna else "ne", "admin_rezervirano": 0,
        "redovni_nastavnik": str(redovni_nastavnik), "sezona": SEZONA,
        STUPAC_NASTAVNICI_GRUPE: ", ".join(popis),
    }
    ws.append_row([vrijednosti.get(h, "") for h in headers])
    return grupa_id


def azuriraj_grupu(sheet, row_number: int, polja: dict):
    ws = sheet.worksheet("Grupe")
    headers = ws.row_values(1)
    for naziv, vrijednost in polja.items():
        if naziv in headers:
            col = headers.index(naziv) + 1
            ws.update_cell(row_number, col, vrijednost)


def izracunaj_dostupnost(grupa_red: dict, df_rezervacije: pd.DataFrame) -> dict:
    """Vraća {'slobodna': int, 'potvrdjeno': int, 'na_cekanju_uplate': int, 'status_boja': 'zeleno'/'narancasto'/'crveno'}.
    14.12.2026.: "Rezervirano" drži mjesto BEZ roka (uplata ide naknadno) — istjek od 5 dana je ukinut."""
    grupa_id = grupa_red["grupa_id"]
    kapacitet = int(grupa_red.get("kapacitet") or 0)
    admin_rez = int(grupa_red.get("admin_rezervirano") or 0)

    rez_grupe = df_rezervacije[df_rezervacije["grupa_id"] == grupa_id] if not df_rezervacije.empty else df_rezervacije

    potvrdjeno = 0
    na_cekanju = 0
    online = 0
    if not rez_grupe.empty:
        # 21.12.2026.: učenik koji nastavu prati ONLINE (stupac "nacin") ne zauzima mjesto u učionici
        je_onl = rez_grupe.apply(je_online_rezervacija, axis=1) if STUPAC_NACIN_REZERVACIJE in rez_grupe.columns \
            else pd.Series(False, index=rez_grupe.index)
        u_ucionici = rez_grupe[~je_onl]
        potvrdjeno = len(u_ucionici[u_ucionici["status"] == "Potvrđeno"])
        na_cekanju = len(u_ucionici[u_ucionici["status"] == "Rezervirano"])
        online = int((je_onl & rez_grupe["status"].isin(["Potvrđeno", "Rezervirano"])).sum())

    zauzeto = potvrdjeno + na_cekanju + admin_rez
    slobodna = kapacitet - zauzeto

    if slobodna > 0:
        boja = "zeleno"
    elif na_cekanju > 0:
        boja = "narancasto"
    else:
        boja = "crveno"

    return {
        "slobodna": max(slobodna, 0),
        "potvrdjeno": potvrdjeno,
        "na_cekanju_uplate": na_cekanju,
        "status_boja": boja,
        "online": online,
    }


def kreiraj_rezervaciju(sheet, grupa_id, ucenik_id, ime_djeteta, kontakt_roditelja, status="Rezervirano"):
    ws = sheet.worksheet("Rezervacije")
    rezervacija_id = "".join(random.choices(string.ascii_lowercase + string.digits, k=12))
    ws.append_row([
        rezervacija_id,
        str(grupa_id),
        str(ucenik_id),
        str(ime_djeteta),
        str(kontakt_roditelja),
        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        str(status),
        SEZONA,
    ])
    return rezervacija_id


def azuriraj_rezervaciju(sheet, row_number: int, novi_status: str, resetiraj_vrijeme: bool = False):
    ws = sheet.worksheet("Rezervacije")
    headers = ws.row_values(1)
    col_status = headers.index("status") + 1
    ws.update_cell(row_number, col_status, novi_status)

    if resetiraj_vrijeme and "vrijeme_rezervacije" in headers:
        col_vrijeme = headers.index("vrijeme_rezervacije") + 1
        ws.update_cell(row_number, col_vrijeme, datetime.now().strftime("%Y-%m-%d %H:%M:%S"))


# ------------------------------------------------------------------
# ↩️ VRATI NA ODABIR TERMINA (8.12.2026., Cakijev zahtjev: roditelj se predomisli nakon rezervacije)
# "Meko": rezervacija se NE briše, samo dobije status "Otkazano" (povijest ostaje u tabu Rezervacije,
# mjesto u grupi se oslobađa). Portal Moj CAKI tada sam ponovno nudi 📅 Odabir termina, jer prijava
# ostaje "Potvrdio", a učenik više nema AKTIVNU rezervaciju za taj program.
# Pravila (Caki, 8.12.2026.): roditelj sam u Moj CAKI — koliko god puta, ali samo dok mjesto NIJE
# potvrđeno (Rezervirano / Čekanje); potvrđeno (Potvrđeno) mijenja samo admin (kartica učenika).
# 14.12.2026.: "Potvrđeno" više ne znači "plaćeno" — znači da je admin potvrdio mjesto, a ponuda
# za plaćanje ide naknadno (prag PDV-a 60.000 €).
# Novi status se NE uvodi: sav postojeći kod (dostupnost, popis rezervacija u grupi, brisanje grupe)
# već tretira "Otkazano" kao neaktivno. Novi stupac se ne dodaje (zaglavlje Rezervacija je zaštićeno).
# ------------------------------------------------------------------

STATUSI_REZERVACIJE_AKTIVNI = ("Rezervirano", "Potvrđeno", "Čekanje")
STATUSI_REZERVACIJE_NEPLACENI = ("Rezervirano", "Čekanje")
STATUS_REZERVACIJE_VRACENO = "Otkazano"


def rezervacije_za_promjenu(df_rezervacije: pd.DataFrame, df_grupe: pd.DataFrame, ucenik_id: str) -> list:
    """Aktivne rezervacije učenika s podacima grupe: [{rezervacija_id, grupa_id, program, naziv_programa, dan,
    vrijeme, ucionica, status, placeno, vrijeme_rezervacije}]."""
    if df_rezervacije is None or getattr(df_rezervacije, "empty", True) or "status" not in df_rezervacije.columns:
        return []
    uid = str(ucenik_id or "").strip()
    rez = df_rezervacije[(df_rezervacije["ucenik_id"].astype(str).str.strip() == uid)
                         & (df_rezervacije["status"].astype(str).str.strip().isin(STATUSI_REZERVACIJE_AKTIVNI))]
    grupe = {}
    if df_grupe is not None and not getattr(df_grupe, "empty", True):
        grupe = {str(g["grupa_id"]): g for _, g in df_grupe.drop_duplicates("grupa_id").iterrows()}
    out = []
    for _, r in rez.iterrows():
        g = grupe.get(str(r.get("grupa_id", "")), {})
        program = str(g.get("program", "") or "")
        status = str(r.get("status", "")).strip()
        out.append({"rezervacija_id": str(r.get("rezervacija_id", "")), "grupa_id": str(r.get("grupa_id", "")),
                    "program": program, "naziv_programa": KOMPONENTE.get(program, program) or "(grupa ne postoji)",
                    "dan": str(g.get("dan", "") or ""), "vrijeme": str(g.get("vrijeme", "") or ""),
                    "ucionica": str(g.get("ucionica", "") or ""), "status": status,
                    # 14.12.2026.: "Potvrđeno" = mjesto potvrđeno od admina (uplata ide naknadno);
                    # ključ "placeno" ostaje zbog postojećeg koda, ali više ne znači "uplaćeno".
                    "placeno": status == "Potvrđeno", "vrijeme_rezervacije": str(r.get("vrijeme_rezervacije", ""))})
    return out


def vrati_na_odabir_termina(sheet, rezervacija_id: str, ucenik_id: str, samo_neplaceno: bool = True) -> dict:
    """Rezervacija → "Otkazano", pa učenik ponovno bira termin. Čita SVJEŽE stanje taba (dvostruki klik,
    admin je u međuvremenu potvrdio mjesto …). `samo_neplaceno=True` (portal roditelja) odbija potvrđenu
    rezervaciju. ValueError s razlogom ako se ne smije. Vrati stari redak (dict)."""
    df = load_rezervacije(sheet)
    if df.empty or "rezervacija_id" not in df.columns:
        raise ValueError("Rezervacija nije pronađena — osvježite stranicu.")
    red = df[df["rezervacija_id"].astype(str) == str(rezervacija_id)]
    if red.empty:
        raise ValueError("Rezervacija nije pronađena — osvježite stranicu.")
    r = red.iloc[0]
    if str(r.get("ucenik_id", "")).strip() != str(ucenik_id or "").strip():
        raise ValueError("Ta rezervacija ne pripada ovom učeniku.")
    status = str(r.get("status", "")).strip()
    if status not in STATUSI_REZERVACIJE_AKTIVNI:
        raise ValueError("Ta rezervacija je već otkazana — termin možete odabrati ponovno.")
    if samo_neplaceno and status not in STATUSI_REZERVACIJE_NEPLACENI:
        raise ValueError("Mjesto je već potvrđeno — za promjenu nam se javite, rado ćemo pomoći.")
    azuriraj_rezervaciju(sheet, int(r["_row"]), STATUS_REZERVACIJE_VRACENO)
    return r.to_dict()


def prebaci_rezervaciju(sheet, rezervacija_id: str, ucenik_id: str, nova_grupa_id: str,
                        samo_neplaceno: bool = True) -> str:
    """🔀 Prebaci u drugu grupu (9.12.2026., Caki): učenik s rezervacijom (ili na listi čekanja) prelazi u
    drugu grupu ISTOG programa koja ima slobodno mjesto. Redoslijed je namjerno siguran:
      1. svježe pročitaj Rezervacije i Grupe, provjeri staru rezervaciju (kao vrati_na_odabir_termina),
      2. provjeri da nova grupa postoji, aktivna je, istog je programa i SADA ima slobodno mjesto,
      3. upiši NOVU rezervaciju ("Rezervirano" — čeka potvrdu mjesta kao i svaka nova),
      4. tek onda staru stavi na "Otkazano".
    Ako se nova grupa u međuvremenu popuni, ništa se ne mijenja (staro mjesto ostaje).
    ValueError s razlogom ako se ne smije. Vrati rezervacija_id nove rezervacije."""
    df = load_rezervacije(sheet)
    red = df[df["rezervacija_id"].astype(str) == str(rezervacija_id)] if "rezervacija_id" in df.columns else df
    if df.empty or red.empty:
        raise ValueError("Rezervacija nije pronađena — osvježite stranicu.")
    r = red.iloc[0]
    if str(r.get("ucenik_id", "")).strip() != str(ucenik_id or "").strip():
        raise ValueError("Ta rezervacija ne pripada ovom učeniku.")
    status = str(r.get("status", "")).strip()
    if status not in STATUSI_REZERVACIJE_AKTIVNI:
        raise ValueError("Ta rezervacija je već otkazana — termin možete odabrati ponovno.")
    if samo_neplaceno and status not in STATUSI_REZERVACIJE_NEPLACENI:
        raise ValueError("Mjesto je već potvrđeno — za promjenu nam se javite, rado ćemo pomoći.")
    grupe = load_grupe(sheet)
    grupe = grupe.drop_duplicates("grupa_id") if not grupe.empty else grupe
    stara = grupe[grupe["grupa_id"].astype(str) == str(r["grupa_id"])]
    nova = grupe[grupe["grupa_id"].astype(str) == str(nova_grupa_id)]
    if nova.empty:
        raise ValueError("Odabrana grupa ne postoji — osvježite stranicu.")
    nova = nova.iloc[0]
    if str(nova_grupa_id) == str(r["grupa_id"]):
        raise ValueError("Već ste u toj grupi.")
    if not stara.empty and str(nova["program"]) != str(stara.iloc[0]["program"]):
        raise ValueError("Možete prijeći samo u grupu istog programa.")
    if str(nova.get("aktivna", "")).strip().lower() != "da":
        raise ValueError("Ta grupa trenutno nije otvorena za upis.")
    if izracunaj_dostupnost(nova.to_dict(), df)["slobodna"] <= 0:
        raise ValueError(f"Grupa {nova['dan']} {nova['vrijeme']} se u međuvremenu popunila — odaberite drugu.")
    nova_id = kreiraj_rezervaciju(sheet, nova_grupa_id, ucenik_id, r.get("ime_djeteta", ""),
                                  r.get("kontakt_roditelja", ""), status="Rezervirano")
    azuriraj_rezervaciju(sheet, int(r["_row"]), STATUS_REZERVACIJE_VRACENO)
    return nova_id


# ------------------------------------------------------------------
# 💻 UČENIK U GRUPI SAMO ONLINE (21.12.2026., Caki: Ivan Krznar — otac želi da prati petak 19:30 online,
# a grupa je bila popunjena pa se nije mogao sam prijaviti). Admin odabere prijavljenog učenika i upiše ga u
# grupu kao "online": rezervacija je "Potvrđeno" (pa ga vide dolasci, raspored, portal profesora i Moj CAKI
# kao i svakog drugog), a u stupcu "nacin" piše "online" — takav učenik NE zauzima mjesto u učionici
# (izracunaj_dostupnost ga ne broji), pa se može upisati i u popunjenu grupu.
# Zaglavlje taba Rezervacije je zaštićeno: stupac "nacin" (I1) upisuje Caki ručno; bez njega se ništa ne piše.
# ------------------------------------------------------------------

STUPAC_NACIN_REZERVACIJE = "nacin"
NACIN_ONLINE = "online"
PORUKA_STUPAC_NACIN = ("U tabu **Rezervacije** nema stupca **nacin**. Zaglavlje taba je zaštićeno, pa ga "
                       "aplikacija ne smije dodati sama: u Google Sheetu u tabu Rezervacije upiši u prvu praznu "
                       "ćeliju prvog retka (obično **I1**) riječ **nacin** (malim slovima, bez kvačice) i osvježi stranicu.")


def je_online_rezervacija(r) -> bool:
    """Rezervacija učenika koji nastavu prati online (stupac "nacin" = "online")."""
    try:
        v = r.get(STUPAC_NACIN_REZERVACIJE, "")
    except AttributeError:
        return False
    return NACIN_ONLINE in str(v if v is not None else "").strip().lower()


def kandidati_za_online(df_prijave: pd.DataFrame, df_rezervacije: pd.DataFrame, grupa: dict) -> list:
    """Učenici s aktivnom prijavom za program grupe koji u TOJ grupi još nemaju aktivnu rezervaciju:
    [{ucenik_id, ime_djeteta, trenutno}] — `trenutno` = opis postojećeg termina u istom programu (ili "")."""
    program = str(grupa.get("program", "")).strip()
    gid = str(grupa.get("grupa_id", "")).strip()
    if df_prijave is None or getattr(df_prijave, "empty", True) or not program:
        return []
    pr = df_prijave[(df_prijave["komponenta"].astype(str).str.strip() == program)
                    & (~df_prijave["status_kontakta"].astype(str).str.strip().isin(STATUSI_NEAKTIVNI))]
    if "sezona" in pr.columns:
        pr = pr[pr["sezona"].astype(str).str.strip().isin([SEZONA, ""])]
    rez = df_rezervacije if df_rezervacije is not None else pd.DataFrame()
    akt = rez[rez["status"].astype(str).str.strip().isin(STATUSI_REZERVACIJE_AKTIVNI)] if not rez.empty else rez
    out, vidjeni = [], set()
    for _, r in pr.iterrows():
        uid = str(r.get("ucenik_id", "")).strip()
        if not uid or uid in vidjeni:
            continue
        vidjeni.add(uid)
        moje = akt[akt["ucenik_id"].astype(str).str.strip() == uid] if not akt.empty else akt
        if not moje.empty and (moje["grupa_id"].astype(str) == gid).any():
            continue                                              # već je u ovoj grupi
        out.append({"ucenik_id": uid, "ime_djeteta": str(r.get("ime_djeteta", "")).strip(),
                    "trenutno": ", ".join(f"{x['grupa_id']} ({x['status']})" for _, x in moje.iterrows())})
    return sorted(out, key=lambda x: x["ime_djeteta"])


def upisi_online_u_grupu(sheet, grupa_id: str, ucenik_id: str) -> tuple:
    """💻 Admin upisuje prijavljenog učenika u grupu kao ONLINE (21.12.2026.).
    1. stupac "nacin" mora postojati (inače ValueError s uputom — zaglavlje se ne dira),
    2. grupa postoji i nije arhivirana; učenik ima aktivnu prijavu za program grupe,
    3. NOVA rezervacija "Potvrđeno" + nacin "online" (kapacitet se ne provjerava — online ne zauzima mjesto),
    4. TEK ONDA ostale aktivne rezervacije učenika u ISTOM programu → "Otkazano" (ne brišu se).
    Vrati (rezervacija_id, [otkazani rezervacija_id])."""
    ws = sheet.worksheet("Rezervacije")
    headers = ws.row_values(1)
    if STUPAC_NACIN_REZERVACIJE not in headers:
        raise ValueError(PORUKA_STUPAC_NACIN.replace("**", ""))
    uid = str(ucenik_id or "").strip()
    grupe = load_grupe(sheet)
    g = grupe[grupe["grupa_id"].astype(str) == str(grupa_id)] if not grupe.empty else grupe
    if g.empty:
        raise ValueError("Grupa ne postoji — osvježi stranicu.")
    g = g.iloc[0]
    if str(g.get("aktivna", "")).strip().lower() == GRUPA_ARHIVA:
        raise ValueError("Grupa je arhivirana.")
    program = str(g["program"]).strip()
    prijave = load_prijave(sheet)
    kand = [k for k in kandidati_za_online(prijave, load_rezervacije(sheet), g.to_dict()) if k["ucenik_id"] == uid]
    if not kand:
        raise ValueError("Učenik nema aktivnu prijavu za ovaj program ili je već u ovoj grupi — osvježi stranicu.")
    df = load_rezervacije(sheet)
    stare = df[(df["ucenik_id"].astype(str).str.strip() == uid)
               & (df["status"].astype(str).str.strip().isin(STATUSI_REZERVACIJE_AKTIVNI))] if not df.empty else df
    ids_grupa_programa = set(grupe[grupe["program"].astype(str).str.strip() == program]["grupa_id"].astype(str))
    stare = stare[stare["grupa_id"].astype(str).isin(ids_grupa_programa)] if not stare.empty else stare
    kontakt = str(stare.iloc[0].get("kontakt_roditelja", "")) if not stare.empty else ""
    rezervacija_id = "".join(random.choices(string.ascii_lowercase + string.digits, k=12))
    vrijednosti = {"rezervacija_id": rezervacija_id, "grupa_id": str(grupa_id), "ucenik_id": uid,
                   "ime_djeteta": kand[0]["ime_djeteta"], "kontakt_roditelja": kontakt,
                   "vrijeme_rezervacije": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "status": "Potvrđeno",
                   "sezona": SEZONA, STUPAC_NACIN_REZERVACIJE: NACIN_ONLINE}
    ws.append_row([vrijednosti.get(h, "") for h in headers])
    otkazane = []
    for _, r in stare.iterrows():
        azuriraj_rezervaciju(sheet, int(r["_row"]), STATUS_REZERVACIJE_VRACENO)
        otkazane.append(str(r.get("rezervacija_id", "")))
    return rezervacija_id, otkazane


def slobodna_mjesta_programa(df_grupe: pd.DataFrame, df_rezervacije: pd.DataFrame, program: str) -> list:
    """Aktivne grupe programa s brojem slobodnih mjesta (za portal): [{grupa_id, dan, vrijeme, ucionica,
    slobodna, status_boja}], poredano po danu i vremenu."""
    if df_grupe is None or getattr(df_grupe, "empty", True):
        return []
    g = df_grupe[(df_grupe["program"].astype(str) == str(program))
                 & (df_grupe["aktivna"].astype(str).str.strip().str.lower() == "da")].drop_duplicates("grupa_id")
    redoslijed = {d: i for i, d in enumerate(DANI_U_TJEDNU)}
    out = []
    for _, grupa in g.iterrows():
        d = izracunaj_dostupnost(grupa.to_dict(), df_rezervacije if df_rezervacije is not None else pd.DataFrame())
        out.append({"grupa_id": str(grupa["grupa_id"]), "dan": str(grupa["dan"]), "vrijeme": str(grupa["vrijeme"]),
                    "ucionica": str(grupa["ucionica"]), "slobodna": max(int(d["slobodna"]), 0),
                    "status_boja": d["status_boja"]})
    return sorted(out, key=lambda x: (redoslijed.get(x["dan"], 9), x["vrijeme"]))


def dohvati_ucenika_po_id(df_ucenici: pd.DataFrame, ucenik_id: str):
    red = df_ucenici[df_ucenici["ucenik_id"] == ucenik_id]
    return red.iloc[0] if not red.empty else None


# ============================================================
# DOLASCI — Termini / Dolasci / Gostovanja / Zamjene log
# ============================================================

# Zaglavlja tabova na jednom mjestu — koriste ih i postavljanje tabova i popravak pri spremanju.
TERMINI_HEADERS = ["termin_id", "grupa_id", "datum", "nastavnik_odrzao", "sezona"]
DOLASCI_HEADERS = ["dolazak_id", "termin_id", "grupa_id", "ucenik_id", "ime_djeteta", "status", "sezona"]
GOSTOVANJA_HEADERS = ["gostovanje_id", "datum", "ucenik_id", "ime_djeteta", "maticna_grupa",
                      "grupa_gostovanja", "sezona"]
ZAMJENE_LOG_HEADERS = ["datum", "grupa_id", "redovni_nastavnik", "zamjena_nastavnik", "razlog", "iznos_obracuna"]


def _kljuc_stupca(naziv) -> str:
    """Naziv stupca za usporedbu: bez BOM-a/nevidljivih znakova, bez viška razmaka, malim slovima.
    Tako ' Status ', 'STATUS' i 'status' vrijede kao isti stupac (31.10.2026.)."""
    t = unicodedata.normalize("NFKC", str(naziv if naziv is not None else ""))
    t = t.replace("\ufeff", "").replace("\u200b", "").replace("\xa0", " ")
    return re.sub(r"\s+", " ", t).strip().lower()


def _mapa_stupaca(headers) -> dict:
    """{'status': 6, ...} — naziv stupca → redni broj stupca (1 = A). Kod dvostrukih imena vrijedi prvi."""
    mapa = {}
    for i, h in enumerate(headers, start=1):
        k = _kljuc_stupca(h)
        if k and k not in mapa:
            mapa[k] = i
    return mapa


# 10-znakovni id (dolazak_id, termin_id), ISO datum, sezona, status, uuid
_OZNAKA_PODATKA = re.compile(r"^(?:[a-z0-9]{10}|\d{4}-\d{2}-\d{2}|\d{4}/\d{2}|[012]"
                             r"|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$")


def _izgleda_kao_podatak(red) -> bool:
    """Je li red 1 zapis, a ne zaglavlje? (npr. netko je obrisao red zaglavlja pa je podatak došao gore)."""
    return sum(1 for v in red if _OZNAKA_PODATKA.match(str(v).strip().lower())) >= 2


def _osiguraj_sirinu(ws, potrebno: int):
    """Dodaj stupce u mrežu ako ih je manje nego što zaglavlje traži (Sheets inače odbije upis)."""
    try:
        ima = int(getattr(ws, "col_count", 0) or 0)
    except (TypeError, ValueError):
        return
    if ima and ima < potrebno:
        ws.add_cols(potrebno - ima)


def zaglavlje_taba(ws, zadano, popravci: list | None = None):
    """Vrati (headers, stupac) za tab: popis zaglavlja i {'naziv': redni broj stupca}.

    31.10.2026. — zašto postoji: spremanje dolazaka je pucalo na `dolasci_headers.index("status")`
    (ValueError: 'status' is not in list) kad tab Dolasci nema zaglavlje ili se stupac zove
    drugačije. Sada se zaglavlje čita tolerantno (BOM, razmaci, velika/mala slova), a ako nešto
    fali, POPRAVI se — bez brisanja podataka:
      1) prazan red 1 (tab bez zaglavlja)      → upiše se cijelo zadano zaglavlje
      2) red 1 očito nije zaglavlje (obrisano) → zaglavlje se umetne iznad podataka
      3) fali samo koji stupac                 → doda se na desni kraj zaglavlja
    Popravci se (ako je predana lista `popravci`) zabilježe kao čitljive poruke za aplikaciju."""
    zadano = [str(h) for h in zadano]
    headers = [str(h).strip() for h in ws.row_values(1)]
    stupac = _mapa_stupaca(headers)
    kljucevi_zadanog = {_kljuc_stupca(h) for h in zadano}
    if kljucevi_zadanog <= set(stupac):
        return headers, stupac

    naslov = str(getattr(ws, "title", "") or "tab")
    try:
        if not any(_kljuc_stupca(h) for h in headers):
            _osiguraj_sirinu(ws, len(zadano))
            ws.update(range_name="A1", values=[zadano], value_input_option="RAW")
            headers = list(zadano)
            poruka = "nije imao zaglavlje — zaglavlje je upisano"
        elif not (set(stupac) & kljucevi_zadanog) and _izgleda_kao_podatak(headers):
            _osiguraj_sirinu(ws, len(zadano))
            ws.insert_row(list(zadano), 1, value_input_option="RAW")
            headers = list(zadano)
            poruka = "zaglavlje je bilo obrisano — vraćeno je iznad podataka"
        else:
            nove = [h for h in zadano if _kljuc_stupca(h) not in stupac]
            _osiguraj_sirinu(ws, len(headers) + len(nove))
            ws.update(range_name=gspread.utils.rowcol_to_a1(1, len(headers) + 1),
                      values=[nove], value_input_option="RAW")
            headers = headers + nove
            poruka = f"dodani stupci koji su falili: {', '.join(nove)}"
    except Exception as e:  # noqa: BLE001 — Google prava / zaključan Sheet / mreža
        raise ValueError(
            f"Tab '{naslov}' nema zaglavlje koje aplikacija treba, a popravak nije uspio ({e}). "
            "Otvori ⚙️ Postavke → ⚙️ Jednokratno postavljanje → ⚙️ Postavi Dolasci tabove (jednom).") from e

    if popravci is not None:
        popravci.append(f"{naslov}: {poruka}")
    return headers, _mapa_stupaca(headers)


def _red_po_zaglavlju(headers, vrijednosti: dict) -> list:
    """Redak poredan po STVARNOM zaglavlju taba (radi i ako je netko promijenio redoslijed stupaca
    ili velika/mala slova). Vrijednost koje tab nema u zaglavlju se preskače, ostalo ostaje prazno."""
    kljucevi = {_kljuc_stupca(k): v for k, v in vrijednosti.items()}
    return [kljucevi.get(_kljuc_stupca(h), "") for h in headers]


def postavi_tabove_dolasci(sheet) -> list:
    """Kreira Termini, Dolasci, Gostovanja, Zamjene log ako ne postoje; postojećima popravi zaglavlje
    (tab bez zaglavlja, obrisano zaglavlje, stupci koji fale). Sigurno ponoviti — ništa se ne briše.
    Vraća popis promjena (prazan popis = sve je već bilo u redu)."""
    promjene = []
    for naziv, headers, redaka in [
        ("Termini", TERMINI_HEADERS, 1000),
        ("Dolasci", DOLASCI_HEADERS, 5000),
        ("Gostovanja", GOSTOVANJA_HEADERS, 500),
        ("Zamjene log", ZAMJENE_LOG_HEADERS, 500),
    ]:
        try:
            ws = sheet.worksheet(naziv)
        except gspread.exceptions.WorksheetNotFound:
            ws = sheet.add_worksheet(title=naziv, rows=redaka, cols=max(len(headers), 8))
            ws.append_row(list(headers), value_input_option="RAW")
            promjene.append(f"{naziv}: novi tab")
            continue
        zaglavlje_taba(ws, headers, popravci=promjene)      # popravak postojećeg taba
    return promjene


def load_termini(sheet) -> pd.DataFrame:
    return _load_worksheet_df(sheet.worksheet("Termini"))


def load_dolasci(sheet) -> pd.DataFrame:
    return _load_worksheet_df(sheet.worksheet("Dolasci"))


def load_gostovanja(sheet) -> pd.DataFrame:
    return _load_worksheet_df(sheet.worksheet("Gostovanja"))


def pronadji_ili_kreiraj_termin(sheet, grupa_id: str, datum: str, nastavnik_odrzao: str, redovni_nastavnik: str) -> str:
    """Vraća termin_id za (grupa_id, datum) - reuse ako već postoji (npr. nastavnik uređuje isti dan),
    inače kreira novi. Ako nastavnik_odrzao != redovni_nastavnik, upisuje u Zamjene log (samo jednom)."""
    ws_termini = sheet.worksheet("Termini")
    headers, stupac = zaglavlje_taba(ws_termini, TERMINI_HEADERS)      # popravi zaglavlje prije čitanja
    postojeci = ws_termini.get_all_records()

    for i, red in enumerate(postojeci, start=2):
        if str(red.get("grupa_id")) == str(grupa_id) and str(red.get("datum")) == str(datum):
            # Termin već postoji — ažuriraj nastavnika ako se promijenio
            if str(red.get("nastavnik_odrzao")) != str(nastavnik_odrzao) and "nastavnik_odrzao" in stupac:
                col = stupac["nastavnik_odrzao"]
                ws_termini.update_cell(i, col, str(nastavnik_odrzao))
                _mozda_upisi_zamjenu(sheet, grupa_id, datum, redovni_nastavnik, nastavnik_odrzao)
            return red.get("termin_id")

    # Novi termin
    termin_id = "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
    ws_termini.append_row(_red_po_zaglavlju(headers, {
        "termin_id": termin_id, "grupa_id": str(grupa_id), "datum": str(datum),
        "nastavnik_odrzao": str(nastavnik_odrzao), "sezona": SEZONA}), value_input_option="RAW")

    if str(nastavnik_odrzao) != str(redovni_nastavnik):
        _mozda_upisi_zamjenu(sheet, grupa_id, datum, redovni_nastavnik, nastavnik_odrzao)

    return termin_id


def _mozda_upisi_zamjenu(sheet, grupa_id, datum, redovni_nastavnik, zamjena_nastavnik):
    ws = sheet.worksheet("Zamjene log")
    headers, _ = zaglavlje_taba(ws, ZAMJENE_LOG_HEADERS)
    postojeci = ws.get_all_records()
    for red in postojeci:
        if str(red.get("grupa_id")) == str(grupa_id) and str(red.get("datum")) == str(datum):
            return  # već zabilježeno, ne dupliciraj
    ws.append_row(_red_po_zaglavlju(headers, {
        "datum": str(datum), "grupa_id": str(grupa_id), "redovni_nastavnik": str(redovni_nastavnik),
        "zamjena_nastavnik": str(zamjena_nastavnik)}), value_input_option="RAW")


def spremi_dolazak(sheet, termin_id: str, grupa_id: str, ucenik_id: str, ime_djeteta: str, status: str):
    """Upsert - ako već postoji zapis za (termin_id, ucenik_id), ažurira status umjesto duplog upisa.
    NAPOMENA: koristi spremi_cijeli_termin() za spremanje više učenika odjednom - puno manje API poziva."""
    ws = sheet.worksheet("Dolasci")
    headers, stupac = zaglavlje_taba(ws, DOLASCI_HEADERS)             # popravi zaglavlje prije čitanja
    postojeci = ws.get_all_records()

    for i, red in enumerate(postojeci, start=2):
        if str(red.get("termin_id")) == str(termin_id) and str(red.get("ucenik_id")) == str(ucenik_id):
            ws.update_cell(i, stupac["status"], str(status))
            return

    dolazak_id = "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
    ws.append_row(_red_po_zaglavlju(headers, {
        "dolazak_id": dolazak_id, "termin_id": str(termin_id), "grupa_id": str(grupa_id),
        "ucenik_id": str(ucenik_id), "ime_djeteta": str(ime_djeteta), "status": str(status),
        "sezona": SEZONA}), value_input_option="RAW")


def spremi_cijeli_termin(sheet, grupa_id, datum, nastavnik_odrzao, redovni_nastavnik, roster_zapisi, gosti_zapisi):
    """Sprema termin + sve dolaske (roster i goste) u minimalnom broju API poziva - jedan Save klik = par poziva, ne desetci.
    roster_zapisi / gosti_zapisi = liste dictova: {"ucenik_id":..., "ime_djeteta":..., "status":..., "maticna_grupa": (samo gosti)}

    31.10.2026.: zaglavlja se čitaju preko zaglavlje_taba() — tab bez zaglavlja (ili sa 'Status' umjesto
    'status') više ne ruši spremanje greškom ValueError: 'status' is not in list. Zaglavlje se popravi,
    a redak se slaže po STVARNOM zaglavlju taba (ne po pretpostavljenom redoslijedu stupaca)."""

    # --- 1) Termin: jedan get_all_records + jedan append/update ---
    ws_termini = sheet.worksheet("Termini")
    termini_headers, termini_stupac = zaglavlje_taba(ws_termini, TERMINI_HEADERS)
    termini_postojeci = ws_termini.get_all_records()

    termin_id = None
    for i, red in enumerate(termini_postojeci, start=2):
        if str(red.get("grupa_id")) == str(grupa_id) and str(red.get("datum")) == str(datum):
            termin_id = red.get("termin_id")
            if str(red.get("nastavnik_odrzao")) != str(nastavnik_odrzao) and "nastavnik_odrzao" in termini_stupac:
                ws_termini.update_cell(i, termini_stupac["nastavnik_odrzao"], str(nastavnik_odrzao))
            break

    if termin_id is None:
        termin_id = "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
        ws_termini.append_row(_red_po_zaglavlju(termini_headers, {
            "termin_id": termin_id, "grupa_id": str(grupa_id), "datum": str(datum),
            "nastavnik_odrzao": str(nastavnik_odrzao), "sezona": SEZONA}), value_input_option="RAW")

    if str(nastavnik_odrzao) != str(redovni_nastavnik):
        _mozda_upisi_zamjenu(sheet, grupa_id, datum, redovni_nastavnik, nastavnik_odrzao)

    # --- 2) Dolasci: jedan get_all_records, pa batch update + batch append ---
    ws_dolasci = sheet.worksheet("Dolasci")
    dolasci_headers, dolasci_stupac = zaglavlje_taba(ws_dolasci, DOLASCI_HEADERS)
    dolasci_postojeci = ws_dolasci.get_all_records()
    col_status = dolasci_stupac["status"]

    postojeci_lookup = {}
    for i, red in enumerate(dolasci_postojeci, start=2):
        if str(red.get("termin_id")) == str(termin_id):
            postojeci_lookup[str(red.get("ucenik_id"))] = i

    svi_zapisi = list(roster_zapisi) + list(gosti_zapisi)

    batch_update_podaci = []
    novi_redovi = []
    for z in svi_zapisi:
        uid = str(z["ucenik_id"])
        if uid in postojeci_lookup:
            redak = postojeci_lookup[uid]
            batch_update_podaci.append({
                "range": gspread.utils.rowcol_to_a1(redak, col_status),
                "values": [[str(z["status"])]],
            })
        else:
            dolazak_id = "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
            novi_redovi.append(_red_po_zaglavlju(dolasci_headers, {
                "dolazak_id": dolazak_id, "termin_id": str(termin_id), "grupa_id": str(grupa_id),
                "ucenik_id": uid, "ime_djeteta": str(z["ime_djeteta"]), "status": str(z["status"]),
                "sezona": SEZONA}))

    if batch_update_podaci:
        ws_dolasci.batch_update(batch_update_podaci)
    if novi_redovi:
        ws_dolasci.append_rows(novi_redovi)

    # --- 3) Gostovanja: jedan get_all_records, pa batch append (samo novi) ---
    if gosti_zapisi:
        ws_gost = sheet.worksheet("Gostovanja")
        gost_headers, _ = zaglavlje_taba(ws_gost, GOSTOVANJA_HEADERS)
        gost_postojeci = ws_gost.get_all_records()
        gost_postojeci_set = {
            (str(r.get("datum")), str(r.get("ucenik_id")), str(r.get("grupa_gostovanja")))
            for r in gost_postojeci
        }
        novi_gosti = []
        for z in gosti_zapisi:
            kljuc = (str(datum), str(z["ucenik_id"]), str(grupa_id))
            if kljuc not in gost_postojeci_set:
                gostovanje_id = "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
                novi_gosti.append(_red_po_zaglavlju(gost_headers, {
                    "gostovanje_id": gostovanje_id, "datum": str(datum), "ucenik_id": str(z["ucenik_id"]),
                    "ime_djeteta": str(z["ime_djeteta"]), "maticna_grupa": str(z["maticna_grupa"]),
                    "grupa_gostovanja": str(grupa_id), "sezona": SEZONA}))
        if novi_gosti:
            ws_gost.append_rows(novi_gosti)

    return termin_id


def dodaj_gostovanje(sheet, datum: str, ucenik_id: str, ime_djeteta: str, maticna_grupa: str, grupa_gostovanja: str):
    ws = sheet.worksheet("Gostovanja")
    postojeci = ws.get_all_records()
    for red in postojeci:
        if (
            str(red.get("datum")) == str(datum)
            and str(red.get("ucenik_id")) == str(ucenik_id)
            and str(red.get("grupa_gostovanja")) == str(grupa_gostovanja)
        ):
            return  # već zabilježeno ovaj dan za ovu grupu, ne dupliciraj
    gostovanje_id = "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
    ws.append_row([gostovanje_id, str(datum), str(ucenik_id), str(ime_djeteta), str(maticna_grupa), str(grupa_gostovanja), SEZONA])


def roster_grupe(df_rezervacije: pd.DataFrame, grupa_id: str) -> pd.DataFrame:
    """Potvrđeni učenici (platili, mjesto sigurno) za tu grupu - službeni roster za dolaske."""
    if df_rezervacije.empty:
        return df_rezervacije
    return df_rezervacije[
        (df_rezervacije["grupa_id"] == grupa_id) & (df_rezervacije["status"] == "Potvrđeno")
    ]


def izgradi_grid_dolazaka(df_dolasci: pd.DataFrame, df_termini: pd.DataFrame, grupa_id: str):
    """Vraća (grid_df, nastavnici_po_datumu) za pregled - redovi=učenici, stupci=datumi."""
    if df_dolasci.empty or df_termini.empty:
        return pd.DataFrame(), {}

    termini_grupe = df_termini[df_termini["grupa_id"] == grupa_id]
    if termini_grupe.empty:
        return pd.DataFrame(), {}

    termin_id_u_datum = dict(zip(termini_grupe["termin_id"], termini_grupe["datum"]))
    nastavnici_po_datumu = dict(zip(termini_grupe["datum"], termini_grupe["nastavnik_odrzao"]))

    dolasci_grupe = df_dolasci[df_dolasci["termin_id"].isin(termini_grupe["termin_id"])].copy()
    if dolasci_grupe.empty:
        return pd.DataFrame(), nastavnici_po_datumu

    dolasci_grupe["datum"] = dolasci_grupe["termin_id"].map(termin_id_u_datum)

    ikone = {"1": "✅", "0": "❌", "2": "💻"}
    dolasci_grupe["prikaz"] = dolasci_grupe["status"].astype(str).map(ikone).fillna("")

    grid = dolasci_grupe.pivot_table(
        index="ime_djeteta", columns="datum", values="prikaz", aggfunc="first", fill_value=""
    )
    # Sortiraj stupce kronološki
    grid = grid[sorted(grid.columns)]
    return grid, nastavnici_po_datumu


# --- Bilješke / povijest kontakta + follow-up ---

def postavi_tabove_biljeske(sheet):
    """Kreira 'Biljeske' tab ako ne postoji. Pokreni jednom ručno (gumb u sidebaru)."""
    nazivi_tabova = [ws.title for ws in sheet.worksheets()]
    if "Biljeske" not in nazivi_tabova:
        ws = sheet.add_worksheet(title="Biljeske", rows=1000, cols=6)
        ws.append_row(["biljeska_id", "ucenik_id", "datum", "autor", "tekst", "sljedeci_kontakt"])


def load_biljeske(sheet) -> pd.DataFrame:
    return _load_worksheet_df(sheet.worksheet("Biljeske"))


def dodaj_biljesku(sheet, ucenik_id: str, autor: str, tekst: str, sljedeci_kontakt: str = ""):
    ws = sheet.worksheet("Biljeske")
    biljeska_id = "".join(random.choices(string.ascii_lowercase + string.digits, k=12))
    ws.append_row([
        biljeska_id,
        str(ucenik_id),
        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        str(autor),
        str(tekst),
        str(sljedeci_kontakt),
    ])


# --- Obitelj (braća/sestre) — poveznica umjesto spajanja u jedan zapis ---

def osiguraj_stupac_povezani_ucenici(sheet):
    """Dodaje stupac 'povezani_ucenici' na Učenici tab ako ne postoji (na desni kraj headera)."""
    ws = sheet.worksheet("Učenici")
    headers = ws.row_values(1)
    if "povezani_ucenici" not in headers:
        ws.update_cell(1, len(headers) + 1, "povezani_ucenici")


def osiguraj_stupac_skola(sheet):
    """Dodaje stupac 'skola' na Učenici tab ako ne postoji (na desni kraj headera). 28.9.2026. —
    naziv škole koju učenik pohađa (bitno za Maturu, npr. grupiranje MIOC učenika u istu smjenu);
    za OŠ učenike (Upisi program) ostaje prazno dok admin ručno ne dopuni."""
    ws = sheet.worksheet("Učenici")
    headers = ws.row_values(1)
    if "skola" not in headers:
        ws.update_cell(1, len(headers) + 1, "skola")


# ============================================================
# 🎒 ŽIVOTNI CIKLUS UČENIKA — škola · razred · fakultet (21.10.2026., Cakijev zahtjev)
# Razred se NE prepisuje masovno svake godine. Upisuje se razred I školska godina u kojoj je
# taj razred bio (`razred`, `razred_sezona`), a `razred_sada()` doda +1 za svaku proteklu
# sezonu. Tako je prijelaz u novu školsku godinu automatski i ne može se dogoditi dvaput.
# ============================================================
RAZREDI_NIZ = ["1. OŠ", "2. OŠ", "3. OŠ", "4. OŠ", "5. OŠ", "6. OŠ", "7. OŠ", "8. OŠ",
               "1. SŠ", "2. SŠ", "3. SŠ", "4. SŠ", "Student"]
RAZRED_ZAVRSIO = "Završio"
RAZREDI = [""] + RAZREDI_NIZ + [RAZRED_ZAVRSIO]
RAZRED_MATURA = "4. SŠ"            # kad učenik dođe ovdje → ponuda priprema za Maturu
UCENICI_STUPCI_V3 = ["skola", "razred", "razred_sezona", "fakultet", "studij"]


def osiguraj_stupce_ucenika(sheet) -> bool:
    """Dodaje stupce škola/razred/razred_sezona/fakultet/studij na tab Učenici ako ih nema."""
    return _osiguraj_tab_stupce(sheet, "Učenici", UCENICI_STUPCI_V3)


def godina_sezone(sezona: str):
    """'2026/27' -> 2026. Vraća None ako sezona nije u tom obliku."""
    t = str(sezona or "").strip()[:4]
    return int(t) if t.isdigit() else None


def broj_sezona(od_sezone: str, do_sezone: str) -> int:
    """Koliko je školskih godina prošlo (nikad negativno — razred se ne vraća unatrag)."""
    a, b = godina_sezone(od_sezone), godina_sezone(do_sezone)
    return max(0, b - a) if a is not None and b is not None else 0


def pomakni_razred(razred: str, koraka: int = 1) -> str:
    """'8. OŠ' +1 = '1. SŠ'; '4. SŠ' +1 = 'Student'. Student i Završio ostaju (studij traje
    različito, a fakultet se vodi u stupcu `fakultet`). Prazno ostaje prazno."""
    r = str(razred or "").strip()
    if not r or r not in RAZREDI_NIZ or koraka <= 0:
        return r
    i = min(RAZREDI_NIZ.index(r) + koraka, len(RAZREDI_NIZ) - 1)
    return RAZREDI_NIZ[i]


def razred_sada(red, sezona: str = SEZONA) -> str:
    """Razred učenika u traženoj (zadano: tekućoj) školskoj godini — automatski +1 po godini."""
    if red is None:
        return ""
    g = (lambda k: _cisto(red.get(k) if hasattr(red, "get") else "").strip())
    r = g("razred")
    if not r:
        return ""
    return pomakni_razred(r, broj_sezona(g("razred_sezona"), sezona))


def opis_razreda(red, sezona: str = SEZONA) -> str:
    """Kratak tekst za kartice i popise: '4. SŠ · MIOC' ili 'Student · FER (računarstvo)'."""
    g = (lambda k: _cisto(red.get(k) if hasattr(red, "get") else "").strip())
    r = razred_sada(red, sezona)
    if r == "Student":
        fak = " · ".join(x for x in [g("fakultet"), f"({g('studij')})" if g("studij") else ""] if x)
        return ("Student" + (" · " + fak if fak else "")).strip(" ·")
    return " · ".join(x for x in [r, g("skola")] if x)


def azuriraj_ucenika_po_id(sheet, ucenik_id: str, polja: dict) -> int:
    """Kao azuriraj_ucenika, samo po šifri (portal Moj CAKI ne zna broj retka). Vraća broj retka."""
    ws = sheet.worksheet("Učenici")
    headers = ws.row_values(1)
    df = _load_worksheet_df(ws)
    red = df[df["ucenik_id"].astype(str).str.strip().str.upper() == str(ucenik_id).strip().upper()]
    if red.empty:
        raise ValueError("Učenik nije pronađen — osvježi stranicu.")
    r = int(red.iloc[0]["_row"])
    _azuriraj_polja(ws, r, {k: v for k, v in polja.items() if k in headers}, headers)
    return r


def postavi_razred(sheet, ucenik_id: str, razred: str, sezona: str = SEZONA, skola=None,
                   fakultet=None, studij=None) -> int:
    """Upisuje razred ZA ZADANU školsku godinu (sprema i `razred_sezona`, pa +1 dalje ide sam).
    skola/fakultet/studij se upisuju samo kad su zadani (None = ne diraj)."""
    r = str(razred or "").strip()
    if r and r not in RAZREDI:
        raise ValueError(f"Nepoznat razred: {razred}")
    polja = {"razred": r, "razred_sezona": sezona if r else ""}
    for naziv, v in (("skola", skola), ("fakultet", fakultet), ("studij", studij)):
        if v is not None:
            polja[naziv] = str(v).strip()
    return azuriraj_ucenika_po_id(sheet, ucenik_id, polja)


def skole_iz_baze(df_ucenici) -> list:
    """Sve škole koje su već upisane — za padajući izbornik (uz slobodan upis nove)."""
    if df_ucenici is None or getattr(df_ucenici, "empty", True) or "skola" not in df_ucenici.columns:
        return []
    return sorted({str(v).strip() for v in df_ucenici["skola"] if str(v).strip()
                   and str(v).strip().lower() != "nan"})


def maturanti_bez_mature(df_ucenici, df_prijave, sezona: str = SEZONA) -> list:
    """Učenici koji su OVE godine u 4. razredu SŠ, a nemaju aktivnu prijavu za Maturu —
    njima se nudi program priprema (Cakijev zahtjev: 'da znam kad dođe u 4. razred')."""
    if df_ucenici is None or getattr(df_ucenici, "empty", True):
        return []
    s_matura = set()
    if df_prijave is not None and not getattr(df_prijave, "empty", True)             and "program_tip" in df_prijave.columns:
        for _, p_ in df_prijave.iterrows():
            if str(p_.get("program_tip", "") or "").strip() != "Matura":
                continue
            if str(p_.get("status_kontakta", "") or "").strip() in STATUSI_NEAKTIVNI:
                continue
            sez = str(p_.get("sezona", "") or "").strip()
            if sezona and sez and sez != sezona:
                continue
            s_matura.add(str(p_.get("ucenik_id", "")).strip())
    out = []
    for _, u in df_ucenici.iterrows():
        uid = str(u.get("ucenik_id", "")).strip()
        if not uid or uid in s_matura or razred_sada(u, sezona) != RAZRED_MATURA:
            continue
        out.append({"ucenik_id": uid, "ime_djeteta": str(u.get("ime_djeteta", "")),
                    "skola": str(u.get("skola", "") or ""),
                    "mobitel_roditelja": str(u.get("mobitel_roditelja", "") or ""),
                    "mobitel_djeteta": str(u.get("mobitel_djeteta", "") or "")})
    return sorted(out, key=lambda x: x["ime_djeteta"])


def studenti_bez_fakulteta(df_ucenici, sezona: str = SEZONA) -> list:
    """Postali su studenti, a ne znamo što studiraju — bez toga im ne možemo nuditi podršku
    za ispite na fakultetu."""
    if df_ucenici is None or getattr(df_ucenici, "empty", True):
        return []
    out = []
    for _, u in df_ucenici.iterrows():
        if razred_sada(u, sezona) != "Student":
            continue
        if str(u.get("fakultet", "") or "").strip():
            continue
        out.append({"ucenik_id": str(u.get("ucenik_id", "")).strip(),
                    "ime_djeteta": str(u.get("ime_djeteta", ""))})
    return sorted(out, key=lambda x: x["ime_djeteta"])


# ============================================================
# 🆕 STATUS OBRADE PRIJAVE — sve 4 prijavnice na jednom mjestu (21.10.2026., Cakijev zahtjev)
# Namjerno NEMA novog stupca: status se izračuna iz onoga što već imamo, pa ne mogu postojati
# dvije istine o istoj prijavi.
#   Nova       = čeka poziv i nitko još nije zapisao bilješku (nitko nije zvao)
#   U obradi   = čeka poziv, ali postoji bilješka (zvali smo, čekamo odgovor)
#   Potvrđena  = učenik je potvrdio program
#   Odbijena   = otkazano / odustao
# ============================================================
OBRADA_NOVA, OBRADA_U_OBRADI, OBRADA_POTVRDENA, OBRADA_ODBIJENA = (
    "🆕 Nova", "📞 U obradi", "✅ Potvrđena", "🚫 Odbijena")
OBRADA_REDOM = [OBRADA_NOVA, OBRADA_U_OBRADI, OBRADA_POTVRDENA, OBRADA_ODBIJENA]
PRIJAVNICE = {"Upisi": "📘 Upisi u SŠ", "Matura": "🎓 Matura",
              "Instrukcije": "📝 Instrukcije (škola)", "Instrukcije-FAX": "🎓 Instrukcije (fakultet)"}


def prijavnica_prijave(red) -> str:
    """Iz koje je prijavnice redak došao — 4 prijavnice (upisi · matura · instrukcije škola ·
    instrukcije fakultet). Instrukcije se razlikuju po stupnju školovanja."""
    g = (lambda k: _cisto(red.get(k) if hasattr(red, "get") else "").strip())
    program = g("program_tip") or ("Upisi" if g("komponenta") else "")
    if program == "Instrukcije" and g("stupanj_skolovanja").lower().startswith("fakult"):
        return PRIJAVNICE["Instrukcije-FAX"]
    return PRIJAVNICE.get(program, program or "—")


def status_obrade_prijave(red, ima_biljesku: bool = False) -> str:
    """Nova / U obradi / Potvrđena / Odbijena — v. komentar iznad."""
    st_ = _cisto(red.get("status_kontakta") if hasattr(red, "get") else "").strip()
    if st_ in STATUSI_NEAKTIVNI:
        return OBRADA_ODBIJENA
    if st_ == "Potvrdio":
        return OBRADA_POTVRDENA
    return OBRADA_U_OBRADI if ima_biljesku else OBRADA_NOVA


def pregled_obrade_prijava(df_prijave, df_biljeske=None, sezona: str = SEZONA,
                           max_dana: int | None = 30) -> dict:
    """{broj: {status: n}, po_prijavnici: {prijavnica: n_novih}, nove: [{...}]} za 🏠 Danas.
    `max_dana` izbacuje stare prijave (uvoz, prošle godine) iz popisa NOVIH — isto pravilo kao
    📥 Upiti za instrukcije (UPIT_MAX_DANA), da stare prijave ne zatrpaju popis."""
    prazno = {"broj": {k: 0 for k in OBRADA_REDOM}, "po_prijavnici": {}, "nove": []}
    if df_prijave is None or getattr(df_prijave, "empty", True):
        return prazno
    s_biljeske = set()
    if df_biljeske is not None and not getattr(df_biljeske, "empty", True) \
            and "ucenik_id" in df_biljeske.columns:
        s_biljeske = {str(v).strip() for v in df_biljeske["ucenik_id"] if str(v).strip()}
    danas = sada_zagreb().date()
    out = {"broj": {k: 0 for k in OBRADA_REDOM}, "po_prijavnici": {}, "nove": []}
    for _, r in df_prijave.iterrows():
        sez = str(r.get("sezona", "") or "").strip()
        if sezona and sez and sez != sezona:
            continue
        uid = str(r.get("ucenik_id", "")).strip()
        status = status_obrade_prijave(r, uid in s_biljeske)
        out["broj"][status] = out["broj"].get(status, 0) + 1
        if status != OBRADA_NOVA:
            continue
        d = _datum(prikazi_datum(r.get("timestamp_prijave")))
        if max_dana is not None and (d is None or (danas - d).days > max_dana):
            continue
        prij = prijavnica_prijave(r)
        out["po_prijavnici"][prij] = out["po_prijavnici"].get(prij, 0) + 1
        out["nove"].append({"redak_id": str(r.get("redak_id", "")), "ucenik_id": uid,
                            "ime_djeteta": str(r.get("ime_djeteta", "")), "prijavnica": prij,
                            "predmet": str(r.get("predmet", "") or r.get("komponenta", "") or ""),
                            "datum": d})
    out["nove"].sort(key=lambda x: (x["datum"] or date.min), reverse=True)
    return out


def poveci_kao_obitelj(sheet, ucenik_id_1: str, ucenik_id_2: str):
    """Povezuje dva zapisa kao braću/sestre (dvosmjerno), bez spajanja u jedan zapis.
    Zahtijeva stupac 'povezani_ucenici' na Učenici tabu (gumb 'Dodaj povezani_ucenici stupac')."""
    ws = sheet.worksheet("Učenici")
    headers = ws.row_values(1)
    if "povezani_ucenici" not in headers:
        raise ValueError("Nedostaje stupac 'povezani_ucenici' na Učenici tabu — klikni prvo gumb za njegovo dodavanje.")
    col = headers.index("povezani_ucenici") + 1
    ucenici = ws.get_all_records()

    def dodaj_vezu(ciljni_id, novi_id):
        for i, red in enumerate(ucenici, start=2):
            if red.get("ucenik_id") == ciljni_id:
                trenutno = str(red.get("povezani_ucenici", "")).strip()
                popis = [x.strip() for x in trenutno.split(",") if x.strip()]
                if novi_id not in popis:
                    popis.append(novi_id)
                ws.update_cell(i, col, ", ".join(popis))
                return

    dodaj_vezu(ucenik_id_1, ucenik_id_2)
    dodaj_vezu(ucenik_id_2, ucenik_id_1)


# ============================================================
# INSTRUKCIJE — individualne/male-grupne, NAMJERNO odvojeno od
# Upisi grupnih "Termini"/"Dolasci" (druga poslovna logika: naplata
# po terminu, ne po sezonskom paketu; dolazak jednog djeteta, ne
# cijele grupe). Vidi CAKI_MASTER_CRM razgovor o Instrukcije CRM-u.
# ============================================================

def postavi_tab_instrukcije(sheet):
    """Kreira 'Instrukcije_termini' tab ako ne postoji. Pokreni jednom ručno."""
    postojeci = [ws.title for ws in sheet.worksheets()]

    if "Instrukcije_termini" not in postojeci:
        ws = sheet.add_worksheet(title="Instrukcije_termini", rows=2000, cols=13)
        ws.append_row([
            "termin_id", "ucenik_id", "ime_djeteta", "nastavnik", "datum",
            "duljina_min", "oblik", "broj_ucenika_u_grupi",
            "placeno_oznaka_prof", "uplata_potvrdjena_admin",
            "napomena_interna", "napomena_javna", "sezona",
        ])


def load_instrukcije(sheet) -> pd.DataFrame:
    return _load_worksheet_df(sheet.worksheet("Instrukcije_termini"))


def dodaj_instrukciju_termin(
    sheet,
    ucenik_id: str,
    ime_djeteta: str,
    nastavnik: str,
    datum: str,
    duljina_min,
    oblik: str,
    broj_ucenika_u_grupi,
    placeno_oznaka_prof: str,
    napomena_interna: str = "",
    napomena_javna: str = "",
    predmet: str = "",
    stupanj_skolovanja: str = "",
    sifra: str = "",
    cijena_termina=None,
    nacin_naplate: str | None = None,
    status_termina: str = "Održan",
    vrijeme: str = "",
) -> str:
    """Dodaje novi termin instrukcija. Poziva ga i instruktor (nastavnik = iz
    logina, ne uređuje se ručno) i admin (nastavnik bira sam iz padajućeg popisa).
    'uplata_potvrdjena_admin' UVIJEK kreće prazno ('Ne') — to polje smije
    mijenjati isključivo admin preko azuriraj_instrukciju(), nikad ovaj poziv.

    23.9.2026.: piše po NAZIVU stupca (ne pozicijski), pa radi i prije i poslije
    dodavanja naplatnih stupaca (osiguraj_stupce_instrukcije_naplata). Naplatna polja:
      - sifra / cijena_termina: ako nisu zadani, računaju se (odredi_sifru_instrukcije,
        izracunaj_cijenu_termina iz Cjenika). Ako Cjenik još ne postoji, cijena ostaje
        prazna — mjesečni obračun je izračuna kasnije.
      - nacin_naplate: None = naslijedi zadnju vrijednost za tog učenika i predmet
        (§23.3.2), a ako je nema → "Jednokratno". Instruktor ga NE bira (financijska odluka).
    """
    ws = sheet.worksheet("Instrukcije_termini")
    headers = ws.row_values(1)
    termin_id = "".join(random.choices(string.ascii_lowercase + string.digits, k=10))

    ima_naplatu = "status_obracuna" in headers
    if ima_naplatu:
        try:
            df_cjenik = load_cjenik(sheet)
        except Exception:
            df_cjenik = None
        if not sifra:
            sifra = odredi_sifru_instrukcije(oblik, predmet, df_cjenik)
        if cijena_termina in (None, ""):
            try:
                cijena_termina = izracunaj_cijenu_termina(df_cjenik, sifra, duljina_min)
            except Exception:
                cijena_termina = None
        auto_nacin = nacin_naplate is None
        df_postojeci = _load_worksheet_df(ws)
        if nacin_naplate is None:
            nacin_naplate = zadnji_nacin_naplate(df_postojeci, ucenik_id, predmet)

    # 3.10.2026.: status termina (Zakazan / Otkazan… ne ide u obračun) i paket sati (skida se s paketa)
    gotovina = placeno_oznaka_prof == PLACENO_GOTOVINOM
    paket_id = ""
    if ima_naplatu and "paket_id" in headers and auto_nacin and not gotovina \
            and status_termina not in STATUSI_BEZ_NAPLATE:
        try:
            paket_id = paket_za_termin(load_paketi(sheet), df_postojeci, ucenik_id, predmet, datum, duljina_min)
        except Exception:
            paket_id = ""
        if paket_id:
            nacin_naplate = "Paket"

    vrijednosti = {
        "termin_id": termin_id,
        "ucenik_id": str(ucenik_id),
        "ime_djeteta": str(ime_djeteta),
        "nastavnik": str(nastavnik),
        "datum": str(datum),
        "duljina_min": str(duljina_min),
        "oblik": str(oblik),
        "broj_ucenika_u_grupi": str(broj_ucenika_u_grupi or ""),
        "placeno_oznaka_prof": str(placeno_oznaka_prof),
        "uplata_potvrdjena_admin": "Ne",
        "napomena_interna": str(napomena_interna),
        "napomena_javna": str(napomena_javna),
        "sezona": SEZONA,
        "predmet": str(predmet),
        "stupanj_skolovanja": str(stupanj_skolovanja),
        "sifra": str(sifra),
        "nacin_naplate": str(nacin_naplate or ""),
        "cijena_termina": "" if cijena_termina is None else float(cijena_termina),
        "status_obracuna": obracun_za_status(status_termina, gotovina, paket_id),
        "dokument_id": "",
        "status_termina": str(status_termina or "Održan"),
        "vrijeme": str(vrijeme or ""),
        "paket_id": paket_id,
        # 21.10.2026.: vrijeme UPISA — po njemu teče rok u kojem profesor smije sam ispraviti termin
        "kreirano": sada_zagreb().strftime("%Y-%m-%d %H:%M:%S"),
    }
    red = ["" for _ in headers]
    for naziv, vrijednost in vrijednosti.items():
        if naziv in headers:
            red[headers.index(naziv)] = vrijednost
    ws.append_row(red)
    return termin_id


def azuriraj_instrukciju(sheet, row_number: int, polja: dict):
    """Generičko uređivanje retka (isti obrazac kao azuriraj_ucenika).
    polja = {"uplata_potvrdjena_admin": "Da", ...}
    NAPOMENA za UI sloj: stranica za instruktore smije zvati ovo SAMO za
    polja koja instruktor smije mijenjati (napomena_interna, napomena_javna,
    placeno_oznaka_prof) — nikad za uplata_potvrdjena_admin. To ograničenje
    nije tehnički nametnuto ovdje (funkcija je generička), nego mora biti
    nametnuto u Streamlit sučelju (ne nuditi to polje instruktoru u formi)."""
    ws = sheet.worksheet("Instrukcije_termini")
    headers = ws.row_values(1)
    for naziv_polja, vrijednost in polja.items():
        if naziv_polja in headers:
            col = headers.index(naziv_polja) + 1
            ws.update_cell(row_number, col, vrijednost)


OZNAKA_GOTOVINA_ZA_POTVRDU = "treba potvrda admina"


def gotovina_za_potvrdu(df_instrukcije) -> list:
    """21.10.2026.: termini na kojima je profesor BEZ ovlaštenja javio da je plaćeno gotovinom.
    Sat se vodi kao neplaćen dok admin ne potvrdi uplatu — ovo je taj popis (korak 1️⃣ Financija).
    [{_row, termin_id, datum, ime_djeteta, nastavnik, predmet, duljina_min}]"""
    if df_instrukcije is None or getattr(df_instrukcije, "empty", True) \
            or "napomena_interna" not in df_instrukcije.columns:
        return []
    out = []
    for _, r in df_instrukcije.iterrows():
        if OZNAKA_GOTOVINA_ZA_POTVRDU not in _cisto(r.get("napomena_interna")):
            continue
        if _cisto(r.get("uplata_potvrdjena_admin")).strip() == "Da":
            continue
        if _cisto(r.get("placeno_oznaka_prof")).strip() == PLACENO_GOTOVINOM:
            continue
        out.append({"_row": int(r["_row"]) if "_row" in r else 0,
                    "termin_id": _cisto(r.get("termin_id")),
                    "datum": prikazi_datum(r.get("datum"))[:10],
                    "ime_djeteta": _cisto(r.get("ime_djeteta")),
                    "nastavnik": _cisto(r.get("nastavnik")),
                    "predmet": _cisto(r.get("predmet")),
                    "duljina_min": _cisto(r.get("duljina_min"))})
    return sorted(out, key=lambda x: x["datum"], reverse=True)


def potvrdi_gotovinu(sheet, row_number: int, termin_id: str = "") -> None:
    """Admin je primio gotovinu koju je profesor javio → termin se zatvara kao plaćen gotovinom."""
    azuriraj_instrukciju(sheet, row_number, {
        "placeno_oznaka_prof": PLACENO_GOTOVINOM, "uplata_potvrdjena_admin": "Da",
        "status_obracuna": "Naplaćeno gotovinom"})


def instrukcije_za_obracun(df_instrukcije) -> dict:
    """Koliko termina čeka obračun, po načinu naplate (Jednokratno / Mjesečno / Paket).
    Mjesečne obračunava Apps Script 1. u mjesecu, jednokratne admin sam."""
    if df_instrukcije is None or getattr(df_instrukcije, "empty", True) \
            or "status_obracuna" not in df_instrukcije.columns:
        return {}
    out = {}
    for _, r in df_instrukcije.iterrows():
        if _cisto(r.get("status_obracuna")).strip() not in STATUSI_ZA_OBRACUN:
            continue
        if _cisto(r.get("status_termina")).strip() in STATUSI_BEZ_NAPLATE:
            continue
        nacin = _cisto(r.get("nacin_naplate")).strip() or "Jednokratno"
        out[nacin] = out.get(nacin, 0) + 1
    return out


def potvrdeni_bez_ponude(df_prijave, df_racuni, sezona: str = SEZONA) -> list:
    """Programi koje je učenik POTVRDIO, a nijedna ponuda/račun ih ne pokriva (korak 1️⃣):
    [{ucenik_id, ime_djeteta, program_tip, predmet}]. Instrukcije se ne broje (naplata po satu)."""
    if df_prijave is None or getattr(df_prijave, "empty", True):
        return []
    pokriveno = set()
    if df_racuni is not None and not getattr(df_racuni, "empty", True) \
            and "izvorni_redci" in df_racuni.columns:
        for _, d in df_racuni.iterrows():
            if _cisto(d.get("status")).strip() in ("Otkazano", "Obrisano"):
                continue
            for sif in sifre_izvora(_cisto(d.get("izvorni_redci"))):
                pokriveno.add(sif)
    out = []
    for _, r in df_prijave.iterrows():
        if _cisto(r.get("status_kontakta")).strip() != "Potvrdio":
            continue
        program = _cisto(r.get("program_tip")).strip() or ("Upisi" if _cisto(r.get("komponenta")) else "")
        if program == "Instrukcije":
            continue
        sez = _cisto(r.get("sezona")).strip()
        if sezona and sez and sez != sezona:
            continue
        rid = _cisto(r.get("redak_id")).strip()
        if not rid or f"P:{rid}" in pokriveno:
            continue
        out.append({"ucenik_id": _cisto(r.get("ucenik_id")).strip(),
                    "ime_djeteta": _cisto(r.get("ime_djeteta")),
                    "program_tip": program or "—",
                    "predmet": _cisto(r.get("predmet")) or _cisto(r.get("komponenta"))})
    return sorted(out, key=lambda x: x["ime_djeteta"])


def obrisi_instrukciju(sheet, row_number: int):
    """Trajno brisanje retka termina. Samo admin."""
    ws = sheet.worksheet("Instrukcije_termini")
    ws.delete_rows(row_number)


def pretrazi_ucenike(df_ucenici: pd.DataFrame, upit: str) -> pd.DataFrame:
    """Pretraga po imenu ili ucenik_id. Pretraga po školi NAMJERNO izostavljena —
    'skola' polje ne postoji na Učenici tabu, odgođeno na Cakijev zahtjev."""
    if not upit:
        return df_ucenici
    return df_ucenici[
        df_ucenici["ime_djeteta"].str.contains(upit, case=False, na=False)
        | df_ucenici["ucenik_id"].str.contains(upit, case=False, na=False)
    ]


# ============================================================
# NASTAVNICI — upravljanje imenima/šiframa kroz Sheet, ne kroz kod.
# NASTAVNICI konstanta (na vrhu fajla) ostaje SAMO kao početni seed pri
# prvom kreiranju taba i kao fallback ako tab još ne postoji — nakon
# postavljanja, sve stranice čitaju popis odavde, ne iz konstante.
# ============================================================

def postavi_tab_nastavnici(sheet):
    """Kreira 'Nastavnici' tab ako ne postoji, seed-an trenutnom NASTAVNICI
    konstantom sa privremenom lozinkom (svatko je treba promijeniti pri prvom
    korištenju). Pokreni jednom ručno."""
    postojeci = [ws.title for ws in sheet.worksheets()]
    if "Nastavnici" not in postojeci:
        ws = sheet.add_worksheet(title="Nastavnici", rows=50, cols=3)
        ws.append_row(["ime", "lozinka", "aktivan"])
        for ime in NASTAVNICI:
            ws.append_row([ime, "promijeni123", "Da"])


def load_nastavnici(sheet) -> pd.DataFrame:
    return _load_worksheet_df(sheet.worksheet("Nastavnici"))


def nastavnici_aktivni(df_nastavnici: pd.DataFrame) -> list:
    """Popis imena AKTIVNIH nastavnika za padajuće izbornike — zamjena za staru
    hardkodiranu NASTAVNICI konstantu. Fallback na konstantu ako tab još nije
    kreiran (prije prvog klika na setup gumb), da ništa ne pukne u međuvremenu."""
    if df_nastavnici.empty:
        return NASTAVNICI
    aktivni = df_nastavnici[df_nastavnici["aktivan"].astype(str).str.lower() == "da"]
    return aktivni["ime"].tolist() or NASTAVNICI


def provjeri_lozinku_instruktora(df_nastavnici: pd.DataFrame, ime: str, lozinka: str) -> bool:
    """True samo ako ime+lozinka odgovaraju i nastavnik je trenutno aktivan —
    deaktiviran (bivši) nastavnik se više ne može prijaviti čak i sa starom lozinkom."""
    red = df_nastavnici[
        (df_nastavnici["ime"] == ime)
        & (df_nastavnici["lozinka"] == lozinka)
        & (df_nastavnici["aktivan"].astype(str).str.lower() == "da")
    ]
    return not red.empty


def _kljuc_imena(ime) -> str:
    """'  Ivan   HORVÁT ' -> 'ivan horvat'. Za uparivanje imena koje profesor sam upiše:
    mala slova, višak praznina i dijakritika (č ć š ž đ, á é…) se ne gledaju. 'đ' -> 'd'
    jer ga unicodedata ne rastavlja."""
    t = " ".join(str(ime or "").split()).lower().replace("đ", "d")
    return "".join(c for c in unicodedata.normalize("NFKD", t) if not unicodedata.combining(c))


def nastavnik_po_prijavi(df_nastavnici: pd.DataFrame, ime: str, lozinka: str) -> str:
    """21.10.2026. (Cakijev zahtjev): profesor SAM upiše ime i prezime (nema padajuće liste).
    Vraća ime točno kako stoji u tabu Nastavnici (to je ključ svih ostalih tabova) ili "" ako
    ime+lozinka ne odgovaraju ili nastavnik nije aktivan. Lozinka se gleda točno — samo se
    skidaju prazine s krajeva (kopiranje iz poruke)."""
    if df_nastavnici is None or df_nastavnici.empty or "ime" not in df_nastavnici.columns:
        return ""
    kljuc, loz = _kljuc_imena(ime), str(lozinka or "").strip()
    if not kljuc or not loz:
        return ""
    for _, r in df_nastavnici.iterrows():
        if str(r.get("aktivan", "")).strip().lower() != "da":
            continue
        if _kljuc_imena(r.get("ime")) == kljuc and str(r.get("lozinka", "")).strip() == loz:
            return str(r["ime"])
    return ""


def smije_naplatu_gotovinom(df_nastavnici: pd.DataFrame, ime: str) -> bool:
    """Ovlaštenje iz taba Nastavnici (stupac naplata_gotovinom = Da) — postavlja ga admin."""
    if df_nastavnici is None or df_nastavnici.empty or "naplata_gotovinom" not in df_nastavnici.columns:
        return False
    red = df_nastavnici[df_nastavnici["ime"] == ime]
    return not red.empty and str(red.iloc[0]["naplata_gotovinom"]).strip().lower() == "da"


def oznaci_naplatu_gotovinom(sheet, row_number: int, nastavnik: str):
    """Instruktor s ovlaštenjem označi da je termin naplatio gotovinom. Termin više ne ulazi u
    obračun (status_obracuna), a roditelj na portalu vidi "✅ Plaćeno". Radi samo za termin
    tog instruktora koji još nije obračunat."""
    ws = sheet.worksheet("Instrukcije_termini")
    headers = ws.row_values(1)
    red = dict(zip(headers, ws.row_values(row_number) + [""] * len(headers)))
    if red.get("nastavnik") != nastavnik:
        raise ValueError("Možete označiti samo svoje termine.")
    if str(red.get("status_obracuna", "")) not in STATUSI_ZA_OBRACUN:
        raise ValueError("Termin je već obračunat (ponuda) ili naplaćen — javite adminu.")
    polja = {"placeno_oznaka_prof": PLACENO_GOTOVINOM}
    if "status_obracuna" in headers:
        polja["status_obracuna"] = STATUS_OBRACUNA_GOTOVINA
    _azuriraj_polja(ws, row_number, polja, headers)


def postavi_naplatu_gotovinom(sheet, row_number: int, smije: bool):
    """Admin: ovlaštenje instruktora za evidentiranje naplate gotovinom (stupac se doda ako ga nema)."""
    ws = sheet.worksheet("Nastavnici")
    headers = ws.row_values(1)
    if "naplata_gotovinom" not in headers:
        if ws.col_count < len(headers) + 1:
            ws.add_cols(1)
        ws.update_cell(1, len(headers) + 1, "naplata_gotovinom")
        headers = headers + ["naplata_gotovinom"]
    _azuriraj_polja(ws, row_number, {"naplata_gotovinom": "Da" if smije else ""}, headers)


def dodaj_nastavnika(sheet, ime: str, lozinka: str):
    ws = sheet.worksheet("Nastavnici")
    ws.append_row([str(ime), str(lozinka), "Da"])


def azuriraj_nastavnika(sheet, row_number: int, polja: dict):
    """polja = {"lozinka": "...", "aktivan": "Ne", ...} — isti generički obrazac
    kao azuriraj_ucenika/azuriraj_instrukciju."""
    ws = sheet.worksheet("Nastavnici")
    headers = ws.row_values(1)
    for naziv, vrijednost in polja.items():
        if naziv in headers:
            col = headers.index(naziv) + 1
            ws.update_cell(row_number, col, vrijednost)


# ============================================================
# SOLO — pravni subjekti, ručan odabir po prijavi (14.9.2026.)
# 29.9.2026.: dodan treći subjekt "CAKI obrt za poduku (DEDA)" (katalog se postupno puni).
# Naziv MORA biti isti kao ključ u SOLO_SUBJEKTI u Apps Scriptu (CAKI_solo_ponuda_i_mail.gs).
# ============================================================

SOLO_SUBJEKTI = ["CAKI centar d.o.o.", "Caki poduka obrt", "CAKI obrt za poduku (DEDA)"]


def postavi_solo_racun(sheet, row_number: int, subjekt: str):
    """Ručno postavlja koji pravni subjekt izdaje Solo ponudu za taj Prijave redak.
    Prazno/nepostavljeno = solo_ponuda_i_mail.gs preskače redak dok se ne odabere."""
    ws = sheet.worksheet("Prijave")
    headers = ws.row_values(1)
    if "solo_racun" not in headers:
        raise ValueError("Stupac 'solo_racun' ne postoji u Prijave tabu — dodaj ga ručno u header.")
    col = headers.index("solo_racun") + 1
    ws.update_cell(row_number, col, subjekt)


def posalji_ponudu_odmah(sheet, row_number: int):
    """Postavlja status_kontakta na 'Potvrdio' i posalji_nakon na sada — Apps Script
    sastaviNacrte (svakih 5 min) od toga napravi NACRT u 💶 Financije. Ništa ne ide u Solo
    bez admin pregleda i klika "✅ Pošalji"."""
    ws = sheet.worksheet("Prijave")
    headers = ws.row_values(1)
    col_status = headers.index("status_kontakta") + 1
    col_posalji = headers.index("posalji_nakon") + 1
    ws.update_cell(row_number, col_status, "Potvrdio")
    ws.update_cell(row_number, col_posalji, sada_zagreb().strftime("%Y-%m-%d %H:%M:%S"))


def oznaci_placeno_gotovinom(sheet, row_number: int):
    """Označava redak kao plaćen gotovinom — solo_poslano='Da' trajno preskače
    automatsko slanje Solo ponude/računa za taj redak, uz zabilješku u napomeni."""
    ws = sheet.worksheet("Prijave")
    headers = ws.row_values(1)
    col_solo_poslano = headers.index("solo_poslano") + 1
    ws.update_cell(row_number, col_solo_poslano, "Da")

    if "napomena" in headers:
        col_napomena = headers.index("napomena") + 1
        trenutna = ws.cell(row_number, col_napomena).value or ""
        oznaka = f"💵 Plaćeno gotovinom (ručno, {datetime.now().strftime('%d.%m.%Y.')})"
        nova = f"{trenutna} | {oznaka}" if trenutna else oznaka
        ws.update_cell(row_number, col_napomena, nova)


# ============================================================
# PDF IZVOZ — reusable helper (koristi ga "Uredi učenika" izvoz,
# može ga koristiti i bilo koji budući izvoz popisa)
# ============================================================

_DEJAVU_REGULAR = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
_DEJAVU_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
_font_registriran = False


def _osiguraj_pdf_font() -> bool:
    """Registrira DejaVuSans (podržava č,ć,š,đ,ž ispravno — ugrađeni Helvetica ne
    podržava đ/č/ć) ako je dostupan na sustavu. Streamlit Cloud treba paket
    'fonts-dejavu-core' u packages.txt. Ako font nije nađen, tiho vraća False —
    pozivatelj onda koristi Helvetica (PDF se svejedno generira, dijakritici
    mogu biti krivi, ali app ne puca)."""
    global _font_registriran
    if _font_registriran:
        return True
    if os.path.exists(_DEJAVU_REGULAR):
        pdfmetrics.registerFont(TTFont("DejaVuSans", _DEJAVU_REGULAR))
        if os.path.exists(_DEJAVU_BOLD):
            pdfmetrics.registerFont(TTFont("DejaVuSans-Bold", _DEJAVU_BOLD))
        _font_registriran = True
        return True
    return False


def izgradi_pdf_izvoza(naslov: str, stupci: list, retci: list) -> bytes:
    """stupci = ["Ime djeteta", "Mobitel roditelja", ...] (već prevedeni nazivi za prikaz).
    retci = [[vrijednost1, vrijednost2, ...], ...] (isti redoslijed kao stupci).
    Vraća PDF kao bytes — spremno za st.download_button. Landscape A4 jer popisi
    učenika lako imaju 4-6 stupaca."""
    ima_dejavu = _osiguraj_pdf_font()
    font_normal = "DejaVuSans" if ima_dejavu else "Helvetica"
    font_bold = "DejaVuSans-Bold" if ima_dejavu else "Helvetica-Bold"

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer, pagesize=landscape(A4),
        leftMargin=1.5 * cm, rightMargin=1.5 * cm, topMargin=1.5 * cm, bottomMargin=1.5 * cm,
    )

    stilovi = getSampleStyleSheet()
    stil_naslov = stilovi["Title"]
    stil_naslov.fontName = font_bold

    stil_celija = stilovi["Normal"]
    stil_celija.fontName = font_normal
    stil_celija.fontSize = 8
    stil_celija.leading = 10

    stil_zaglavlje = stilovi["Normal"].clone("zaglavlje")
    stil_zaglavlje.fontName = font_bold
    stil_zaglavlje.fontSize = 8
    stil_zaglavlje.textColor = colors.white

    zaglavlje_red = [Paragraph(str(s), stil_zaglavlje) for s in stupci]
    podaci = [zaglavlje_red]
    for redak in retci:
        podaci.append([Paragraph(str(v) if v not in (None, "nan") else "", stil_celija) for v in redak])

    tablica = Table(podaci, repeatRows=1)
    tablica.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#2a3f5f")),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f2f2f2")]),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
    ]))

    elementi = [
        Paragraph(naslov, stil_naslov),
        Spacer(1, 0.3 * cm),
        Paragraph(f"Generirano: {datetime.now().strftime('%d.%m.%Y. %H:%M')}", stil_celija),
        Spacer(1, 0.5 * cm),
        tablica,
    ]
    doc.build(elementi)
    return buffer.getvalue()


# ============================================================
# FINANCIJE — Cjenik, Racuni_i_ponude ("financijska kartica"), Instrukcije naplata
# (§22 / §23.2 / §23.3 MASTER CRM, 23.9.2026.)
#
# Podjela posla (namjerno):
#   Apps Script (CAKI_financije.gs) — sve što ZOVE SOLO: sinkronizacija Cjenika,
#       slanje odobrenih dokumenata, automatski nacrti (Matura, mjesečne Instrukcije).
#       Solo tokeni žive samo tamo (Script Properties), nikad u Streamlitu.
#   Python (ovdje) — sve što radi ČOVJEK u admin panelu: pregled i uređivanje nacrta,
#       podjela na rate, odobravanje ("Odobreno" → Apps Script šalje u roku ~5 min),
#       odbacivanje, označavanje plaćenog, jednokratni obračun Instrukcija.
# ============================================================

CJENIK_TAB = "Cjenik"
LEDGER_TAB = "Racuni_i_ponude"

STATUSI_DOKUMENTA = ["Nacrt", "Odobreno", "Šalje se…", "Poslano", "Greška", "Plaćeno", "Otkazano", "Isteklo",
                     "Za brisanje", "Obrisano", "Brisanje nije uspjelo"]
# Dokumenti koji postoje u Solu i mogu se tamo obrisati (Apps Script posaljiOdobrene, ~5 min)
STATUSI_U_SOLU = ("Poslano", "Isteklo", "Brisanje nije uspjelo")
# Dokumenti koji još NISU u Solu — samo se otkazuju u tablici
STATUSI_PRIJE_SOLA = ("Nacrt", "Odobreno", "Greška")
NACINI_UPLATE = {1: "Transakcijski račun", 2: "Gotovina", 3: "Kartice", 4: "Ček", 5: "Ostalo"}

NACINI_NAPLATE_INSTRUKCIJA = ["Jednokratno", "Mjesečno"]
STUPNJEVI_SKOLOVANJA_INSTR = ["Osnovna škola", "Srednja škola", "Fakultet"]  # Fakultet dodan 26.9.2026.
# Popis predmeta za padajući izbornik — slobodno mijenjati (samo tekst, ne utječe na cijenu,
# osim stranih jezika i međunarodnih ispita, v. odredi_sifru_instrukcije)
INSTRUKCIJE_PREDMETI = [
    "Matematika", "Fizika", "Kemija", "Biologija", "Hrvatski", "Informatika", "Engleski",
    "Matura individualno", "Međunarodni ispit (SAT/IB/Cambridge…)", "Ostalo",
]
INSTRUKCIJE_STRANI_JEZICI = {"Engleski"}
# Posebne šifre koje se koriste SAMO ako postoje u Cjeniku (Solo katalogu); inače individualna cijena
INSTR_SIFRA_MATURA = "INSTR-MATURA"
INSTR_SIFRA_ONLINE = "INSTR-ONLINE"
# Oznaka u placeno_oznaka_prof kad instruktor s ovlaštenjem (Nastavnici.naplata_gotovinom = Da)
# evidentira da je termin naplaćen gotovinom. Taj termin više NE ulazi u obračun ni ponudu.
PLACENO_GOTOVINOM = "Gotovina"
STATUS_OBRACUNA_GOTOVINA = "Naplaćeno gotovinom"
STATUSI_ZA_OBRACUN = ("", "Neobračunato")  # samo takvi termini ulaze u mjesečni / jednokratni obračun
INSTRUKCIJE_SIFRE = {
    "INSTR-IND": "Individualna",
    "INSTR-GRU": "Grupna (cijena po učeniku)",
    "INSTR-STRANI": "Strani jezik",
    "INSTR-MEDJ": "Međunarodni ispit",
    "INSTR-MATURA": "Matura individualno (samo ako postoji u Solu)",
    "INSTR-ONLINE": "Online (samo ako postoji u Solu)",
}
INSTR_IND_90_FIKSNO = 40.0  # §23.3.1 — koristi se samo ako Cjenik nema upisan iznimka_90min
INSTRUKCIJE_NAPLATNI_STUPCI = [
    "predmet", "stupanj_skolovanja", "sifra", "nacin_naplate",
    "cijena_termina", "status_obracuna", "dokument_id",
]
MJESECI_HR = ["siječanj", "veljača", "ožujak", "travanj", "svibanj", "lipanj",
              "srpanj", "kolovoz", "rujan", "listopad", "studeni", "prosinac"]


# --- novac: interno UVIJEK cijeli centi, nikad float zbrajanje ---

def u_cente(v):
    """7 / 7.5 / "7,00" / "1.234,50" / "1,234.50" / "" → cijeli broj centi ili None."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        if isinstance(v, float) and math.isnan(v):
            return None
        return int(math.floor(v * 100 + 0.5))
    s = str(v).strip().replace(" ", "").replace("€", "")
    if not s:
        return None
    zarez, tocka = s.rfind(","), s.rfind(".")
    s = s.replace(".", "").replace(",", ".") if zarez > tocka else s.replace(",", "")
    try:
        return int(math.floor(float(s) * 100 + 0.5))
    except ValueError:
        return None


def centi_u_tekst(c) -> str:
    """36075 → '360,75' (hrvatski prikaz i Solo format)."""
    return "" if c is None else f"{c / 100:.2f}".replace(".", ",")


def _cijena_s_popustom_tocno(bazna_centi, popust_postotak) -> Decimal:
    """Točan (necijeli) iznos u centima: bazna × (100 − popust) / 100, bez grešaka decimalnih brojeva."""
    p = Decimal(str(float(popust_postotak or 0)))
    return Decimal(int(bazna_centi)) * (Decimal(100) - p) / Decimal(100)


def konacna_cijena_centi(bazna_centi, popust_postotak) -> int:
    """Cijena nakon popusta, zaokružena na cent (0,5 centa ide gore) — kao Solo i Apps Script."""
    return int(_cijena_s_popustom_tocno(bazna_centi, popust_postotak).quantize(Decimal(1), rounding=ROUND_HALF_UP))


# --- učitavanje (opcionalni tabovi: prazan DataFrame dok ih Apps Script ne kreira) ---

def _load_df_neformatirano(ws) -> pd.DataFrame:
    """Kao _load_worksheet_df, ali brojeve vraća kao brojeve (ne '360,75' ovisno o jeziku Sheeta)."""
    records = ws.get_all_records(value_render_option="UNFORMATTED_VALUE")
    df = pd.DataFrame(records) if records else pd.DataFrame(columns=ws.row_values(1))
    df["_row"] = range(2, len(df) + 2)
    return df


def load_cjenik(sheet) -> pd.DataFrame:
    try:
        return _load_df_neformatirano(sheet.worksheet(CJENIK_TAB))
    except gspread.exceptions.WorksheetNotFound:
        return pd.DataFrame(columns=["subjekt", "sifra", "cijena", "_row"])


def load_racuni(sheet) -> pd.DataFrame:
    try:
        return _load_df_neformatirano(sheet.worksheet(LEDGER_TAB))
    except gspread.exceptions.WorksheetNotFound:
        return pd.DataFrame(columns=["dokument_id", "ucenik_id", "status", "_row"])


# ============================================================
# PDV PRAG (1.10.2026.) — koliko je računa izdano po subjektu u kalendarskoj godini
# ============================================================
# Tab PDV_prag puni Apps Script CAKI_pdv_prag.gs (svaki sat, samo čita Solo): jedan red po
# subjekt × godina × mjesec (iznos u centima) + red mjesec=0 za tekuću godinu (znak da je provjereno).
# Ovdje je samo izračun za prikaz — bez poziva Sola.
PDV_PRAG_TAB = "PDV_prag"
PDV_PRAG_CENTI = 60_000_00          # prag za ulazak u sustav PDV-a (od 1.1.2025.)
PDV_ZUTO_CENTI = 50_000_00          # Cakijeva odluka 1.10.2026.: žuto od 50.000 €
PDV_CRVENO_CENTI = 57_000_00        # crveno od 57.000 €
PDV_SUBJEKTI_BEZ_PRAGA: list = []   # subjekt koji JE u sustavu PDV-a: samo promet, bez limita
_PDV_STUPCI = ["subjekt", "godina", "mjesec", "broj_racuna", "iznos_centi", "zadnji_racun", "osvjezeno", "greska"]


def load_pdv_prag(sheet) -> pd.DataFrame:
    try:
        return _load_df_neformatirano(sheet.worksheet(PDV_PRAG_TAB))
    except gspread.exceptions.WorksheetNotFound:
        return pd.DataFrame(columns=_PDV_STUPCI)


def _int0(v) -> int:
    try:
        if v is None or (isinstance(v, float) and math.isnan(v)) or str(v).strip() == "":
            return 0
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def pdv_razina(ukupno_centi: int) -> str:
    if ukupno_centi > PDV_PRAG_CENTI:
        return "prekoračeno"
    if ukupno_centi >= PDV_CRVENO_CENTI:
        return "crveno"
    if ukupno_centi >= PDV_ZUTO_CENTI:
        return "žuto"
    return "zeleno"


def izracunaj_pdv_prag(df: pd.DataFrame, danas: date, subjekti: list | None = None) -> list:
    """Po subjektu: izdano ove godine, preostalo do praga, razina upozorenja i procjena do 31.12.

    Procjena: ako postoje računi iz prošle godine → ovogodišnje + ono što je prošle godine izdano
    od današnjeg dana do kraja godine (poduka je sezonska, pa je to točnije od prosjeka);
    inače linearno (prosjek po danu × dana u godini), tek nakon 30 dana u godini."""
    import calendar
    subjekti = subjekti if subjekti is not None else SOLO_SUBJEKTI
    g = danas.year
    dan_u_godini = danas.timetuple().tm_yday
    dana_u_godini = 366 if calendar.isleap(g) else 365
    dana_u_mjesecu = calendar.monthrange(g, danas.month)[1]

    if df is None or df.empty or "subjekt" not in df.columns:
        df = pd.DataFrame(columns=_PDV_STUPCI)
    d = df.copy()
    for k in _PDV_STUPCI:
        if k not in d.columns:
            d[k] = ""
    d["_g"] = d["godina"].apply(_int0)
    d["_m"] = d["mjesec"].apply(_int0)
    d["_c"] = d["iznos_centi"].apply(_int0)
    d["_n"] = d["broj_racuna"].apply(_int0)

    def _tekstovi(serija):
        return [str(x).strip() for x in serija.fillna("") if str(x).strip() not in ("", "nan")]

    rez = []
    for s in subjekti:
        ds = d[d["subjekt"].astype(str).str.strip() == s]
        provjereno = not ds[(ds["_g"] == g) & pd.to_numeric(ds["mjesec"], errors="coerce").notna()].empty
        tek = ds[(ds["_g"] == g) & ds["_m"].between(1, 12)]
        pro = ds[(ds["_g"] == g - 1) & ds["_m"].between(1, 12)]
        ukupno = int(tek["_c"].sum())
        mjesecno = {m: int(tek.loc[tek["_m"] == m, "_c"].sum()) for m in range(1, 13)}
        pro_mj = {m: int(pro.loc[pro["_m"] == m, "_c"].sum()) for m in range(1, 13)}
        proslo_ukupno = int(pro["_c"].sum())

        if proslo_ukupno > 0:
            ostatak = sum(pro_mj[m] for m in range(danas.month + 1, 13))
            ostatak += pro_mj[danas.month] * (1 - danas.day / dana_u_mjesecu)
            procjena, nacin = int(round(ukupno + ostatak)), "po prošlogodišnjem ritmu"
        elif dan_u_godini >= 30 and ukupno > 0:
            procjena, nacin = int(round(ukupno / dan_u_godini * dana_u_godini)), "prosjek po danu"
        else:
            procjena, nacin = None, ""

        bez_praga = s in PDV_SUBJEKTI_BEZ_PRAGA
        zadnji = _tekstovi(tek["zadnji_racun"])
        osv = _tekstovi(ds["osvjezeno"])
        rez.append({
            "subjekt": s,
            "provjereno": provjereno,
            "greska": "; ".join(dict.fromkeys(_tekstovi(ds["greska"]))),
            "ukupno_centi": ukupno,
            "broj_racuna": int(tek["_n"].sum()),
            "preostalo_centi": max(PDV_PRAG_CENTI - ukupno, 0),
            "postotak": min(max(ukupno, 0) / PDV_PRAG_CENTI, 1.0),
            "razina": "bez praga" if bez_praga else pdv_razina(ukupno),
            "procjena_centi": procjena,
            "procjena_nacin": nacin,
            "procjena_preko": procjena is not None and procjena > PDV_PRAG_CENTI and not bez_praga,
            "proslo_ukupno_centi": proslo_ukupno,
            "proslo_preko": proslo_ukupno > PDV_PRAG_CENTI and not bez_praga,
            "mjesecno_centi": mjesecno,
            "zadnji_racun": max(zadnji) if zadnji else "",
            "osvjezeno": max(osv) if osv else "",
        })
    return rez


def _azuriraj_polja(ws, row_number: int, polja: dict, headers: list | None = None):
    """Više ćelija jednog retka u JEDNOM API pozivu, RAW (Sheets ne 'pametuje' vrijednosti)."""
    headers = headers or ws.row_values(1)
    data = []
    for naziv, vrijednost in polja.items():
        if naziv not in headers:
            raise ValueError(f"Stupac '{naziv}' ne postoji u tabu {ws.title}")
        data.append({
            "range": gspread.utils.rowcol_to_a1(row_number, headers.index(naziv) + 1),
            "values": [[vrijednost]],
        })
    if data:
        ws.batch_update(data, raw=True)


def _dodaj_red_po_nazivu(ws, vrijednosti: dict, headers: list | None = None):
    headers = headers or ws.row_values(1)
    ws.append_row([vrijednosti.get(h, "") for h in headers], value_input_option="RAW")


# --- Cjenik i cijena Instrukcija ---

def cijena_iz_cjenika(df_cjenik: pd.DataFrame, sifra: str, subjekt: str = ""):
    """Redak Cjenika za šifru (prvo istog subjekta, inače bilo kojeg) kao dict, ili None."""
    if df_cjenik is None or df_cjenik.empty or "sifra" not in df_cjenik.columns:
        return None
    kandidati = df_cjenik[df_cjenik["sifra"].astype(str) == str(sifra)]
    kandidati = kandidati[kandidati["cijena"].apply(lambda v: u_cente(v) is not None)]
    if kandidati.empty:
        return None
    if subjekt and "subjekt" in kandidati.columns and (kandidati["subjekt"] == subjekt).any():
        kandidati = kandidati[kandidati["subjekt"] == subjekt]
    return kandidati.iloc[0].to_dict()


def naziv_iz_sola(df_cjenik: pd.DataFrame, sifra: str, je90: bool = False) -> str:
    """Točan naziv stavke iz Solo kataloga (Cjenik). Za individualne instrukcije od 90 min koristi
    stavku sa šifrom INSTR-IND-90 ako postoji u Solu, inače naziv stavke INSTR-IND."""
    if je90 and sifra == "INSTR-IND":
        red90 = cijena_iz_cjenika(df_cjenik, "INSTR-IND-90")
        if red90 and str(red90.get("opis", "")).strip():
            return str(red90["opis"]).strip()
    red = cijena_iz_cjenika(df_cjenik, sifra)
    naziv = str((red or {}).get("opis", "") or "").strip() or "Instrukcije"
    return naziv_za_90_min(naziv) if je90 else naziv


def naziv_za_90_min(naziv: str) -> str:
    """22.12.2026.: Solo stavka za 60 min ("Individualne instrukcije 60 min") ne smije na ponudi stajati
    uz termin od 90 min (Vita Merić, D-2sori2ulzxy3). Ako naziv navodi 60 min/minuta → 90; ako ne navodi
    trajanje, doda se " (90 min)". Cijena se NE mijenja (40 € dolazi iz izracunaj_cijenu_termina)."""
    if re.search(r"\b90\s*min", naziv):
        return naziv
    novi, n = re.subn(r"\b60(\s*)min", r"90\1min", naziv)
    return novi if n else f"{naziv} (90 min)"


def odredi_sifru_instrukcije(oblik: str, predmet: str, df_cjenik: pd.DataFrame | None = None) -> str:
    """Pravilo za zadanu šifru (admin je može promijeniti po terminu):
    međunarodni ispit → INSTR-MEDJ; strani jezik → INSTR-STRANI; grupa → INSTR-GRU;
    Matura individualno → INSTR-MATURA, Online → INSTR-ONLINE (SAMO ako ta šifra postoji u Cjeniku,
    inače obična individualna cijena); inače INSTR-IND."""
    predmet = str(predmet or "")

    def postoji(sifra):
        return df_cjenik is not None and cijena_iz_cjenika(df_cjenik, sifra) is not None

    if predmet.startswith("Međunarodni ispit"):
        return "INSTR-MEDJ"
    if predmet in INSTRUKCIJE_STRANI_JEZICI:
        return "INSTR-STRANI"
    if str(oblik) == "Grupa":
        return "INSTR-GRU"
    if predmet == "Matura individualno" and postoji(INSTR_SIFRA_MATURA):
        return INSTR_SIFRA_MATURA
    if str(oblik) == "Online" and postoji(INSTR_SIFRA_ONLINE):
        return INSTR_SIFRA_ONLINE
    return "INSTR-IND"


def izracunaj_cijenu_termina(df_cjenik: pd.DataFrame, sifra: str, duljina_min):
    """§23.3.1: satnica(sifra) × trajanje/60, linearno; iznimka INSTR-IND 90 min = 40 € fiksno.
    Satnica = Cjenik.cijena_po_satu ako je upisana, inače Cjenik.cijena (Solo stavka za 60 min).
    Vraća float (eura) ili None ako cijena nije poznata — NIKAD ne nagađa."""
    try:
        minuta = int(float(duljina_min))
    except (TypeError, ValueError):
        return None
    red = cijena_iz_cjenika(df_cjenik, sifra)
    if red is None or minuta <= 0:
        return None
    if minuta == 90:
        iznimka = u_cente(red.get("iznimka_90min"))
        if iznimka is not None:
            return iznimka / 100
        if sifra == "INSTR-IND":
            return INSTR_IND_90_FIKSNO
    satnica = u_cente(red.get("cijena_po_satu"))
    if satnica is None:
        satnica = u_cente(red.get("cijena"))
    return int(math.floor(satnica * minuta / 60 + 0.5)) / 100


def osiguraj_stupce_instrukcije_naplata(sheet) -> list:
    """Doda naplatne stupce (§23.3.2) na DESNI kraj Instrukcije_termini headera, ako ih nema.
    Postojeći retci dobivaju status_obracuna='Neobračunato' i nacin_naplate='Jednokratno'.
    Vraća popis dodanih stupaca. Sigurno za ponovno pokretanje."""
    ws = sheet.worksheet("Instrukcije_termini")
    headers = ws.row_values(1)
    nedostaju = [h for h in INSTRUKCIJE_NAPLATNI_STUPCI if h not in headers]
    if not nedostaju:
        return []
    if ws.col_count < len(headers) + len(nedostaju):
        ws.add_cols(len(headers) + len(nedostaju) - ws.col_count)
    prvi = len(headers) + 1
    ws.update(
        range_name=gspread.utils.rowcol_to_a1(1, prvi),
        values=[nedostaju],
        value_input_option="RAW",
    )
    headers = headers + nedostaju
    broj_redaka = len(ws.col_values(1))
    if broj_redaka > 1:
        zadano = {"status_obracuna": "Neobračunato", "nacin_naplate": "Jednokratno"}
        data = []
        for stupac, vrijednost in zadano.items():
            if stupac in nedostaju:
                c = headers.index(stupac) + 1
                data.append({
                    "range": f"{gspread.utils.rowcol_to_a1(2, c)}:{gspread.utils.rowcol_to_a1(broj_redaka, c)}",
                    "values": [[vrijednost]] * (broj_redaka - 1),
                })
        if data:
            ws.batch_update(data, raw=True)
    return nedostaju


def zadnji_nacin_naplate(df_instrukcije: pd.DataFrame, ucenik_id: str, predmet: str = "") -> str:
    """§23.3.2: novi termin nasljeđuje zadnji nacin_naplate za istog učenika (i predmet ako
    postoji takav termin). Zadano 'Jednokratno'."""
    if df_instrukcije is None or df_instrukcije.empty or "nacin_naplate" not in df_instrukcije.columns:
        return "Jednokratno"
    df = df_instrukcije[df_instrukcije["ucenik_id"] == ucenik_id]
    df = df[df["nacin_naplate"].isin(NACINI_NAPLATE_INSTRUKCIJA)]
    if predmet and "predmet" in df.columns and (df["predmet"] == predmet).any():
        df = df[df["predmet"] == predmet]
    return df.iloc[-1]["nacin_naplate"] if not df.empty else "Jednokratno"


# --- Racuni_i_ponude: stavke, provjere, odobravanje, rate ---

def parsiraj_stavke(tekst) -> list:
    try:
        stavke = json.loads(tekst) if tekst else []
        return stavke if isinstance(stavke, list) else []
    except (TypeError, ValueError):
        return []


def preracunaj_stavke(stavke: list) -> list:
    """Iz cijena_bazna + popust_postotak izračuna cijena_konacna (tekst '360,75') za svaku stavku.
    Popust je UVIJEK postotak po stavci — isto kako ga bilježi Solo."""
    rezultat = []
    for st in stavke:
        st = dict(st)
        st.pop("popust_iznos", None)
        bazna = u_cente(st.get("cijena_bazna"))
        popust = float(st.get("popust_postotak") or 0)
        st["popust_postotak"] = popust
        st["kolicina"] = st.get("kolicina") or 1
        st["cijena_bazna"] = centi_u_tekst(bazna) if bazna is not None else ""
        st["cijena_konacna"] = centi_u_tekst(konacna_cijena_centi(bazna, popust)) if bazna is not None else ""
        rezultat.append(st)
    return rezultat


def _kolicina(st) -> Decimal:
    return Decimal(str(float(st.get("kolicina") or 1)))


def _puta_kolicina(centi: int, st) -> int:
    return int((Decimal(centi) * _kolicina(st)).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def zbroj_stavki_centi(stavke: list) -> int:
    """Ukupno ZA UPLATU (nakon popusta), u centima."""
    ukupno = 0
    for st in stavke:
        c = u_cente(st.get("cijena_konacna"))
        if c is not None:
            ukupno += _puta_kolicina(c, st)
    return ukupno


def zbroj_osnovica_centi(stavke: list) -> int:
    """Ukupno PRIJE popusta (originalne cijene × količina), u centima."""
    ukupno = 0
    for st in stavke:
        c = u_cente(st.get("cijena_bazna"))
        if c is not None:
            ukupno += _puta_kolicina(c, st)
    return ukupno


def provjeri_za_slanje(stavke: list, solo_racun: str, rate: list | None = None,
                       po_predmetima: bool = False) -> list:
    """Vraća popis grešaka (prazan = smije se poslati). Rate: lista (iznos_centi, date)."""
    greske = []
    if solo_racun not in SOLO_SUBJEKTI:
        greske.append("Odaberi pravni subjekt (Solo račun).")
    if not stavke:
        greske.append("Dokument nema nijednu stavku.")
    for st in stavke:
        c = u_cente(st.get("cijena_konacna"))
        if c is None or c <= 0:
            greske.append(f"Stavka '{st.get('opis', '?')}' nema ispravnu cijenu.")
        if not str(st.get("opis", "")).strip():
            greske.append("Svaka stavka mora imati opis.")
        if not 0 <= float(st.get("popust_postotak") or 0) < 100:
            greske.append(f"Popust za '{st.get('opis', '?')}' mora biti između 0 i 100 %.")
    if rate is not None:
        # Rate se zadaju kao OSNOVICA (originalna cijena prije popusta); popust % ide na svaku ratu posebno
        if len(rate) < 2:
            greske.append("Plaćanje na rate treba barem 2 rate.")
        if any(iznos <= 0 for iznos, _ in rate):
            greske.append("Svaka rata mora biti veća od 0.")
        osnovica = zbroj_osnovica_centi(stavke)
        if sum(iznos for iznos, _ in rate) != osnovica:
            greske.append(
                f"Zbroj rata ({centi_u_tekst(sum(i for i, _ in rate))} €) mora biti jednak ukupnoj cijeni "
                f"prije popusta ({centi_u_tekst(osnovica)} €)."
            )
        elif not greske:
            try:
                raspodjela_rata(stavke, [i for i, _ in rate], po_predmetima)
            except ValueError as e:
                greske.append(str(e))
        rokovi = [r for _, r in rate]
        if any(r is None for r in rokovi):
            greske.append("Svaka rata mora imati rok plaćanja.")
        elif rokovi != sorted(rokovi):
            greske.append("Rokovi rata moraju ići kronološki.")
    return greske


# --- RATE S POPUSTOM (25.9.2026., Caki): na svakoj rati ORIGINALNA cijena (dio) + popust %, ---
# --- tako da roditelj na svakoj ponudi vidi da je popust obračunat.                        ---
# Primjer: 216 € na 4 rate uz 25 % → svaka rata: cijena 54,00 €, popust 25 %, za uplatu 40,50 €.

def _na_pola_centa(bazna_centi: int, popust) -> bool:
    """True ako iznos nakon popusta pada točno na pola centa (npr. 83,75 − 10 % = 75,375) —
    takve iznose izbjegavamo jer bi Solo mogao zaokružiti drugačije od nas."""
    return _cijena_s_popustom_tocno(bazna_centi, popust) % 1 == Decimal("0.5")


def _raspodijeli_stavku(osnovica: int, popust, cilj: int, n: int) -> list:
    """Osnovicu jedne stavke podijeli na n rata tako da:
    1) zbroj osnovica = originalna cijena (točno),
    2) zbroj iznosa za uplatu = iznos kao kod jednokratnog plaćanja (točno, ako je moguće),
    3) nijedna rata ne pada na pola centa, 4) rate su što jednakije."""
    x = [osnovica // n] * n
    x[-1] += osnovica - sum(x)

    def ocjena(v):
        return (abs(cilj - sum(konacna_cijena_centi(c, popust) for c in v)),
                sum(_na_pola_centa(c, popust) for c in v),
                max(v) - min(v))

    najbolja = ocjena(x)
    for _ in range(300):
        if najbolja == (0, 0, 0) or (najbolja[:2] == (0, 0) and najbolja[2] <= 1):
            break
        poboljsano = False
        for korak in (1, 2, 3):
            for a in reversed(range(n)):
                for b in reversed(range(n)):
                    if a == b or x[b] - korak <= 0:
                        continue
                    y = list(x)
                    y[a] += korak
                    y[b] -= korak
                    o = ocjena(y)
                    if o < najbolja:
                        x, najbolja, poboljsano = y, o, True
                        break
                if poboljsano:
                    break
            if poboljsano:
                break
        if not poboljsano:
            break
    return x


def _podaci_stavki(stavke: list) -> list:
    """(osnovica_centi, popust, za_uplatu_centi) po stavci, za cijelu količinu."""
    rez = []
    for st in stavke:
        b = u_cente(st.get("cijena_bazna")) or 0
        p = float(st.get("popust_postotak") or 0)
        rez.append((_puta_kolicina(b, st), p, _puta_kolicina(konacna_cijena_centi(b, p), st)))
    return rez


def _zadana_raspodjela(stavke: list, n: int) -> list:
    """Matrica [stavka][rata] osnovica u centima — zadani (automatski) prijedlog."""
    return [_raspodijeli_stavku(B, p, F, n) for B, p, F in _podaci_stavki(stavke)]


def rate_po_predmetima(stavke, prvi_rok: date) -> list:
    """8.10.2026.: svaki predmet (stavka) = jedna rata — puna originalna cijena tog predmeta,
    rokovi svakih 30 dana. Vraća listu (osnovica_centi, rok) kao predlozi_rate."""
    osnovice = [B for B, _, _ in _podaci_stavki(preracunaj_stavke(stavke))]
    return [(iznos, prvi_rok + timedelta(days=30 * k)) for k, iznos in enumerate(osnovice)]


def raspodjela_rata(stavke: list, osnovice_rata: list, po_predmetima: bool = False) -> list:
    """Za zadane osnovice po ratama (zbroj = ukupna cijena prije popusta) vrati matricu
    [stavka][rata] osnovica. Ako su osnovice jednake automatskom prijedlogu, koristi se on;
    inače (admin je ručno promijenio iznose) svaka se rata dijeli na stavke razmjerno cijeni.
    po_predmetima=True: rata k = cijela stavka k (svaki predmet zasebna rata)."""
    n = len(osnovice_rata)
    if po_predmetima:
        podaci = _podaci_stavki(stavke)
        if n != len(podaci) or list(osnovice_rata) != [B for B, _, _ in podaci]:
            raise ValueError("Kod rata po predmetima svaka rata je točno jedan predmet (broj rata = broj stavki).")
        return [[B if i == k else 0 for k in range(n)] for i, (B, _, _) in enumerate(podaci)]
    zadana = _zadana_raspodjela(stavke, n)
    if [sum(r[k] for r in zadana) for k in range(n)] == list(osnovice_rata):
        return zadana
    podaci = _podaci_stavki(stavke)
    ukupno = sum(B for B, _, _ in podaci)
    if ukupno <= 0 or sum(osnovice_rata) != ukupno:
        raise ValueError("Zbroj rata mora biti jednak ukupnoj cijeni prije popusta.")
    m = [[0] * n for _ in podaci]
    for k in range(n - 1):
        for i, (B, _, _) in enumerate(podaci[:-1]):
            m[i][k] = int((Decimal(osnovice_rata[k]) * B / ukupno).quantize(Decimal(1), rounding=ROUND_HALF_UP))
        m[-1][k] = osnovice_rata[k] - sum(m[i][k] for i in range(len(podaci) - 1))
    for i, (B, _, _) in enumerate(podaci):
        m[i][n - 1] = B - sum(m[i][:n - 1])
    if any(v < 0 for red in m for v in red):
        raise ValueError("Rate su preneravnomjerne da bi se podijelile po stavkama — ujednačite iznose rata.")
    return m


def stavke_za_rate(stavke: list, osnovice_rata: list, po_predmetima: bool = False) -> list:
    """Lista (po ratama) stavki koje idu u Solo: svaka stavka zadržava ORIGINALNI naziv iz Sola
    + "(rata k/N)", cijenu = njezin dio originalne cijene, i ISTI popust % kao na jednokratnoj ponudi."""
    stavke = preracunaj_stavke(stavke)
    n = len(osnovice_rata)
    m = raspodjela_rata(stavke, osnovice_rata, po_predmetima)
    po_ratama = []
    for k in range(n):
        linije = []
        for i, st in enumerate(stavke):
            bazna = m[i][k]
            if bazna <= 0:
                continue
            p = float(st.get("popust_postotak") or 0)
            linija = {
                "sifra": st.get("sifra", ""),
                "opis": f"{str(st.get('opis', ''))[:480]} (rata {k + 1}/{n})",
                "kolicina": 1,
                "cijena_bazna": centi_u_tekst(bazna),
                "popust_postotak": p,
                "cijena_konacna": centi_u_tekst(konacna_cijena_centi(bazna, p)),
            }
            if st.get("izvor"):
                linija["izvor"] = st["izvor"]
            linije.append(linija)
        po_ratama.append(linije)
    return po_ratama


def pregled_rata(stavke: list, osnovice_rata: list, po_predmetima: bool = False) -> list:
    """Za prikaz u adminu: po rati osnovica, popust i iznos za uplatu (centi)."""
    rez = []
    for linije in stavke_za_rate(stavke, osnovice_rata, po_predmetima):
        popusti = sorted({float(l["popust_postotak"]) for l in linije if float(l["popust_postotak"])})
        tekst = " / ".join(f"{p:g}".replace(".", ",") for p in popusti)
        if not popusti:
            tekst = "—"
        elif any(not float(l["popust_postotak"]) for l in linije):
            tekst = f"−{tekst} % (na dio stavki)"
        else:
            tekst = f"−{tekst} %"
        rez.append({
            "osnovica": sum(u_cente(l["cijena_bazna"]) for l in linije),
            "popust": tekst,
            "za_uplatu": sum(u_cente(l["cijena_konacna"]) for l in linije),
        })
    return rez


def predlozi_rate(stavke, broj_rata: int, prvi_rok: date) -> list:
    """Prijedlog rata: lista (osnovica_centi, rok) — osnovica = dio ORIGINALNE cijene (prije popusta),
    rok svakih 30 dana. (Za kompatibilnost: ako se umjesto stavki preda broj centi, dijeli se taj broj.)"""
    if isinstance(stavke, (int, float)):
        ukupno = int(stavke)
        osnovne = [ukupno // broj_rata] * broj_rata
        osnovne[-1] += ukupno - sum(osnovne)
    else:
        m = _zadana_raspodjela(preracunaj_stavke(stavke), broj_rata)
        osnovne = [sum(r[k] for r in m) for k in range(broj_rata)]
    return [(iznos, prvi_rok + timedelta(days=30 * k)) for k, iznos in enumerate(osnovne)]


def _mail_polja(headers: list, mail_predmet, mail_tekst) -> dict:
    """Uređeni mail sprema se samo ako tab već ima te stupce (dodaje ih postaviFinancije)."""
    if mail_tekst is None or "mail_tekst" not in headers:
        return {}
    return {"mail_predmet": str(mail_predmet or "")[:250], "mail_tekst": str(mail_tekst or "")}


def spremi_nacrt(sheet, row_number: int, stavke: list, solo_racun: str, nacin_uplate: int,
                 napomena: str, rok_placanja, mail_predmet=None, mail_tekst=None):
    """Sprema izmjene nacrta BEZ slanja (status ostaje Nacrt)."""
    stavke = preracunaj_stavke(stavke)
    ws = sheet.worksheet(LEDGER_TAB)
    headers = ws.row_values(1)
    _azuriraj_polja(ws, row_number, {**_mail_polja(headers, mail_predmet, mail_tekst), 
        "stavke_snapshot_json": json.dumps(stavke, ensure_ascii=False),
        "iznos_ukupno": zbroj_stavki_centi(stavke) / 100,
        "solo_racun": solo_racun if solo_racun in SOLO_SUBJEKTI else "",
        "nacin_uplate": int(nacin_uplate),
        "napomena": str(napomena or "")[:1000],
        "rok_placanja": rok_placanja.strftime("%Y-%m-%d") if rok_placanja else "",
    }, headers)


def odobri_dokument(sheet, red: dict, stavke: list, solo_racun: str, nacin_uplate: int,
                    napomena: str, rok_placanja, rate: list | None = None,
                    mail_predmet=None, mail_tekst=None, po_predmetima: bool = False) -> list:
    """Admin klikne "✅ Pošalji": dokument (ili više njih, ako su rate) dobiva status
    'Odobreno'. Stvarno slanje u Solo radi Apps Script posaljiOdobrene() u roku ~5 min.
    rate = None (jednokratno) ili lista (iznos_centi, rok: date).
    Vraća listu dokument_id. Baca ValueError s popisom grešaka ako provjera ne prođe."""
    stavke = preracunaj_stavke(stavke)
    greske = provjeri_za_slanje(stavke, solo_racun, rate, po_predmetima)
    if greske:
        raise ValueError(" ".join(greske))

    ws = sheet.worksheet(LEDGER_TAB)
    headers = ws.row_values(1)
    row_number = int(red["_row"])

    # Svježa provjera — da nitko u međuvremenu nije već odobrio/odbacio isti dokument
    trenutni_status = ws.cell(row_number, headers.index("status") + 1).value
    if trenutni_status not in ("Nacrt", "Greška"):
        raise ValueError(f"Dokument je u međuvremenu promijenio status u '{trenutni_status}' — osvježi stranicu.")

    zajednicko = {
        **_mail_polja(headers, mail_predmet, mail_tekst),
        "solo_racun": solo_racun,
        "nacin_uplate": int(nacin_uplate),
        "napomena": str(napomena or "")[:1000],
        "greska_slanja": "",
    }
    stavke_json = json.dumps(stavke, ensure_ascii=False)

    if not rate:
        _azuriraj_polja(ws, row_number, dict(zajednicko, **{
            "stavke_snapshot_json": stavke_json,
            "iznos_ukupno": zbroj_stavki_centi(stavke) / 100,
            "rok_placanja": rok_placanja.strftime("%Y-%m-%d") if rok_placanja else "",
            "status": "Odobreno",
        }), headers)
        return [red["dokument_id"]]

    # --- Rate: svaka rata = zaseban Solo dokument (§22.4), svi odobreni ODJEDNOM ---
    # Na svakoj rati: originalni naziv iz Sola + "(rata k/N)", dio ORIGINALNE cijene i popust %
    # (Solo ga ispisuje na ponudi, pa roditelj vidi da je popust obračunat).
    grupa_id = "G-" + "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
    n = len(rate)
    po_ratama = stavke_za_rate(stavke, [i for i, _ in rate], po_predmetima)
    program = red.get("program_tip", "")
    dokumenti = []
    for k, ((_, rok), stavke_rate) in enumerate(zip(rate, po_ratama), start=1):
        iznos = zbroj_stavki_centi(stavke_rate)
        polja = dict(zajednicko, **{
            "stavke_snapshot_json": json.dumps(stavke_rate, ensure_ascii=False),
            "stavke_izvorno_json": stavke_json,
            "iznos_ukupno": iznos / 100,
            "rok_placanja": rok.strftime("%Y-%m-%d"),
            "rata_grupa_id": grupa_id,
            "rata_broj": k,
            "rata_ukupno_u_grupi": n,
            "status": "Odobreno",
        })
        if k == 1:
            # prva rata = postojeći redak (zadržava dokument_id i izvorni_redci)
            _azuriraj_polja(ws, row_number, polja, headers)
            dokumenti.append(red["dokument_id"])
        else:
            novi_id = f"{red['dokument_id']}-R{k}"
            _dodaj_red_po_nazivu(ws, dict(polja, **{
                "dokument_id": novi_id,
                "ucenik_id": red.get("ucenik_id", ""),
                "ime_djeteta": red.get("ime_djeteta", ""),
                "program_tip": program,
                "tip_dokumenta": red.get("tip_dokumenta", "Ponuda"),
                "izvorni_redci": "",  # izvorni retci vežu se samo uz 1. ratu (sprječava dvostruko brojanje)
                "datum_kreiranja": sada_zagreb().strftime("%Y-%m-%d %H:%M:%S"),
            }), headers)
            dokumenti.append(novi_id)
    return dokumenti


def ponovi_slanje(sheet, row_number: int):
    """Dokument u statusu 'Greška' (npr. Solo nije odgovorio) ponovno stavi u red za slanje."""
    ws = sheet.worksheet(LEDGER_TAB)
    _azuriraj_polja(ws, row_number, {"status": "Odobreno", "greska_slanja": ""})


def _termini_dokumenta(sheet, dokument_id: str):
    """(ws, headers, [row_number, ...]) Instrukcije termina vezanih uz dokument."""
    ws = sheet.worksheet("Instrukcije_termini")
    df = _load_worksheet_df(ws)
    if df.empty or "dokument_id" not in df.columns:
        return ws, ws.row_values(1), []
    return ws, ws.row_values(1), df[df["dokument_id"] == dokument_id]["_row"].tolist()


def odbaci_dokument(sheet, red: dict):
    """"❌ Odbaci": dokument se NE šalje (status Otkazano, ostaje u povijesti).
    Instrukcije: vezani termini se vraćaju u 'Neobračunato' (mogu se obračunati ponovno).
    Matura: prijave ostaju "iskorištene" — Assembler ih neće ponovno ubaciti u nacrt
    (ako roditelj ipak treba ponudu, dodaj predmet ponovno ili je pošalji ručno)."""
    ws = sheet.worksheet(LEDGER_TAB)
    _azuriraj_polja(ws, int(red["_row"]), {"status": "Otkazano"})
    if red.get("program_tip") == "Instrukcije":
        ws_i, h_i, retci = _termini_dokumenta(sheet, red["dokument_id"])
        for r in retci:
            _azuriraj_polja(ws_i, r, {"status_obracuna": "Neobračunato", "dokument_id": ""}, h_i)


def oznaci_dokument_placen(sheet, red: dict):
    """"💶 Plaćeno": status Plaćeno + datum. Za Instrukcije se ujedno potvrđuje uplata
    (uplata_potvrdjena_admin='Da') na svim terminima tog dokumenta."""
    ws = sheet.worksheet(LEDGER_TAB)
    _azuriraj_polja(ws, int(red["_row"]), {
        "status": "Plaćeno",
        "datum_placanja": sada_zagreb().strftime("%Y-%m-%d %H:%M:%S"),
    })
    if red.get("program_tip") == "Instrukcije":
        ws_i, h_i, retci = _termini_dokumenta(sheet, red["dokument_id"])
        for r in retci:
            _azuriraj_polja(ws_i, r, {"uplata_potvrdjena_admin": "Da"}, h_i)


# 22.12.2026.: skupno "💶 Označi plaćeno" — samo dokumenti koji su u Solu kao ponuda i čekaju uplatu
STATUSI_ZA_SKUPNO_PLACENO = ("Poslano", "Isteklo")


def oznaci_vise_placenim(sheet, dokument_ids: list) -> dict:
    """22.12.2026.: isto što i oznaci_dokument_placen, ali za VIŠE dokumenata odjednom i u malo API poziva
    (2 čitanja Racuni_i_ponude + 1 zapis; za Instrukcije još 1 čitanje + 1 zapis termina) — da 30 ponuda
    ne potroši kvotu Sheets API-ja (60 zapisa/min). Status se provjerava SVJEŽE iz tablice: dokument koji
    više nije Poslano/Isteklo (npr. već Plaćeno ili obrisan) se preskače. U Solo se NIŠTA ne šalje.
    Vraća {"oznaceno": [dokument_id, ...], "preskoceno": [tekst, ...]}."""
    rez = {"oznaceno": [], "preskoceno": []}
    ids = [str(d).strip() for d in dict.fromkeys(dokument_ids or []) if str(d).strip()]
    if not ids:
        return rez
    ws = sheet.worksheet(LEDGER_TAB)
    df = _load_worksheet_df(ws)
    headers = ws.row_values(1)   # stvarni položaj stupaca (i ako neki naslov u sredini fali)
    c_status = headers.index("status") + 1
    c_datum = headers.index("datum_placanja") + 1
    sada = sada_zagreb().strftime("%Y-%m-%d %H:%M:%S")
    data, instrukcije = [], []
    for d in ids:
        redovi = df[df["dokument_id"].astype(str) == d]
        if redovi.empty:
            rez["preskoceno"].append(f"{d}: dokument ne postoji u tablici.")
            continue
        r = redovi.iloc[0]
        status = str(r.get("status", ""))
        if status not in STATUSI_ZA_SKUPNO_PLACENO:
            rez["preskoceno"].append(f"{r.get('ime_djeteta', '')} ({d}): status je „{status}” — preskočeno.")
            continue
        red = int(r["_row"])
        data.append({"range": gspread.utils.rowcol_to_a1(red, c_status), "values": [["Plaćeno"]]})
        data.append({"range": gspread.utils.rowcol_to_a1(red, c_datum), "values": [[sada]]})
        rez["oznaceno"].append(d)
        if str(r.get("program_tip", "")) == "Instrukcije":
            instrukcije.append(d)
    if data:
        ws.batch_update(data, raw=True)
    if instrukcije:
        ws_i, h_i, retci = _termini_vise_dokumenata(sheet, instrukcije)
        if retci:
            c_upl = h_i.index("uplata_potvrdjena_admin") + 1
            ws_i.batch_update([{"range": gspread.utils.rowcol_to_a1(int(x), c_upl), "values": [["Da"]]}
                               for x in retci], raw=True)
    return rez


def oznaci_dokument_istekao(sheet, row_number: int):
    _azuriraj_polja(sheet.worksheet(LEDGER_TAB), row_number, {"status": "Isteklo"})


# ============================================================
# BRISANJE POSLANIH PONUDA, ISPRAVAK I ODUSTAJANJE (25.9.2026.)
# Streamlit NE zove Solo izravno (tokeni su samo u Apps Scriptu): admin označi dokument
# "Za brisanje", a Apps Script posaljiOdobrene() ga u roku ~5 min obriše u Solu → "Obrisano".
# Ponuda u Solu nije fiskalizirani dokument, pa se smije obrisati. RAČUN se ne briše (storno u Solu).
# ============================================================

def _stupac_ako_postoji(headers: list, polja: dict) -> dict:
    """Izbaci polja za stupce koje tab još nema (dodaje ih postaviFinancije)."""
    return {k: v for k, v in polja.items() if k in headers}


def dokumenti_grupe(df_racuni: pd.DataFrame, red) -> pd.DataFrame:
    """Sve rate istog dokumenta (isti rata_grupa_id), ili samo taj dokument."""
    grupa = str(red.get("rata_grupa_id") or "")
    if grupa and grupa != "nan" and "rata_grupa_id" in df_racuni.columns:
        return df_racuni[df_racuni["rata_grupa_id"].astype(str) == grupa]
    return df_racuni[df_racuni["dokument_id"] == red["dokument_id"]]


def _termini_vise_dokumenata(sheet, dokument_ids: list):
    ws = sheet.worksheet("Instrukcije_termini")
    df = _load_worksheet_df(ws)
    if df.empty or "dokument_id" not in df.columns:
        return ws, ws.row_values(1), []
    return ws, ws.row_values(1), df[df["dokument_id"].isin(dokument_ids)]["_row"].tolist()


def zatrazi_brisanje(sheet, dokumenti: list, razlog: str = "", termini: str = "otpisi") -> dict:
    """Za svaki dokument (dict s _row, dokument_id, program_tip, ...):
      - Nacrt/Odobreno/Greška (još nije u Solu)  → Otkazano,
      - Poslano/Isteklo/Brisanje nije uspjelo    → Za brisanje (Apps Script ga briše u Solu),
      - Plaćeno / Šalje se… / Račun               → preskače se, uz objašnjenje.
    termini (samo Instrukcije): "otpisi" = termini se više ne naplaćuju (Otpisano),
    "vrati" = natrag u Neobračunato (ući će u sljedeći obračun), "zadrzi" = ne dirati (ispravak).
    Vraća {"za_brisanje": n, "otkazano": n, "preskoceno": [tekst, ...]}."""
    ws = sheet.worksheet(LEDGER_TAB)
    headers = ws.row_values(1)
    svjezi_statusi = ws.col_values(headers.index("status") + 1)  # svježe, ne iz cachea
    rez = {"za_brisanje": 0, "otkazano": 0, "preskoceno": []}
    instrukcije_ids = []
    df_upl = _load_opcionalno(sheet, UPLATE_TAB)   # 31.10.2026.: ponuda s uplatom se ne briše
    for d in dokumenti:
        row = int(d["_row"])
        status = svjezi_statusi[row - 1] if row - 1 < len(svjezi_statusi) else ""
        oznaka = f"{d.get('ime_djeteta', '')} {d.get('broj_dokumenta') or d.get('dokument_id')}".strip()
        if uplaceno_centi(df_upl, d.get("dokument_id", "")) > 0:
            rez["preskoceno"].append(f"{oznaka}: već ima evidentiranu uplatu — ostaje (povrat novca riješite ručno).")
            continue
        if status == "Plaćeno":
            rez["preskoceno"].append(f"{oznaka}: već plaćeno — ostaje (povrat novca riješite ručno).")
            continue
        if status == "Šalje se…":
            rez["preskoceno"].append(f"{oznaka}: upravo se šalje u Solo — pokušajte ponovno za 5 minuta.")
            continue
        if str(d.get("tip_dokumenta", "Ponuda") or "Ponuda") not in ("Ponuda", "nan"):
            rez["preskoceno"].append(f"{oznaka}: račun se ne briše — napravite storno u Solu.")
            continue
        polja = _stupac_ako_postoji(headers, {"razlog_brisanja": str(razlog or "")[:500]})
        if status in STATUSI_PRIJE_SOLA:
            polja["status"] = "Otkazano"
            rez["otkazano"] += 1
        elif status in STATUSI_U_SOLU:
            polja.update({"status": "Za brisanje", "greska_slanja": ""})
            rez["za_brisanje"] += 1
        else:
            continue  # već Otkazano / Obrisano / Za brisanje
        _azuriraj_polja(ws, row, polja, headers)
        if d.get("program_tip") == "Instrukcije":
            instrukcije_ids.append(d["dokument_id"])

    if instrukcije_ids and termini in ("otpisi", "vrati"):
        ws_i, h_i, retci = _termini_vise_dokumenata(sheet, instrukcije_ids)
        for r in retci:
            _azuriraj_polja(ws_i, r, {"status_obracuna": "Otpisano"} if termini == "otpisi"
                            else {"status_obracuna": "Neobračunato", "dokument_id": ""}, h_i)
    return rez


def ispravi_dokument(sheet, df_racuni: pd.DataFrame, red) -> tuple:
    """"✏️ Ispravi": poslana ponuda (sa svim ratama) briše se u Solu, a u Nacrtima nastaje nova
    s istim stavkama, subjektom, načinom uplate i napomenom — admin je ispravi i pošalje.
    Vraća (novi_dokument_id, rezultat zatrazi_brisanje)."""
    grupa = dokumenti_grupe(df_racuni, red).copy()
    df_upl = _load_opcionalno(sheet, UPLATE_TAB)   # 31.10.2026.
    if (grupa["status"] == "Plaćeno").any() or any(uplaceno_centi(df_upl, d) for d in grupa["dokument_id"]):
        raise ValueError("Dio ove ponude (neka rata) je već plaćen ili ima uplatu — ispravak nije moguć. "
                         "Obrišite samo neplaćene rate i napravite novu ponudu ručno.")
    if (grupa["status"] == "Šalje se…").any():
        raise ValueError("Ponuda se upravo šalje u Solo — pokušajte ponovno za 5 minuta.")
    grupa["_k"] = pd.to_numeric(grupa.get("rata_broj", 1), errors="coerce").fillna(1)
    grupa = grupa.sort_values("_k")
    prvi = grupa.iloc[0].to_dict()
    stavke = parsiraj_stavke(prvi.get("stavke_izvorno_json") or prvi.get("stavke_snapshot_json"))
    if not stavke:
        raise ValueError("Ponuda nema zapisane stavke — napravite novu ručno.")
    stavke = preracunaj_stavke(stavke)
    izvorni = next((str(v) for v in grupa.get("izvorni_redci", []) if str(v) not in ("", "nan")), "")
    brojevi = ", ".join(str(b) for b in grupa.get("broj_dokumenta", []) if str(b) not in ("", "nan")) or prvi["dokument_id"]
    n_rata = len(grupa)

    rez = zatrazi_brisanje(sheet, [r.to_dict() for _, r in grupa.iterrows()],
                           razlog="Ispravak — zamijenjeno novom ponudom", termini="zadrzi")

    novi_id = "D-" + "".join(random.choices(string.ascii_lowercase + string.digits, k=12))
    ws = sheet.worksheet(LEDGER_TAB)
    upozorenja = f"✏️ Ispravak ponude {brojevi} (stara se briše u Solu). Promijenite što treba i pošaljite."
    if n_rata > 1:
        upozorenja += f" Prije: NA RATE ({n_rata})."

    def _v(k):
        v = prvi.get(k, "")
        return "" if v is None or (isinstance(v, float) and math.isnan(v)) else v

    _dodaj_red_po_nazivu(ws, {
        "dokument_id": novi_id,
        "ucenik_id": _v("ucenik_id"),
        "ime_djeteta": _v("ime_djeteta"),
        "program_tip": _v("program_tip"),
        "solo_racun": _v("solo_racun"),
        "tip_dokumenta": _v("tip_dokumenta") or "Ponuda",
        "status": "Nacrt",
        "iznos_ukupno": zbroj_stavki_centi(stavke) / 100,
        "stavke_snapshot_json": json.dumps(stavke, ensure_ascii=False),
        "izvorni_redci": izvorni,
        "nacin_uplate": _v("nacin_uplate") or 1,
        "napomena": _v("napomena"),
        "datum_kreiranja": sada_zagreb().strftime("%Y-%m-%d %H:%M:%S"),
        "upozorenja": upozorenja,
    })
    if prvi.get("program_tip") == "Instrukcije":
        ws_i, h_i, retci = _termini_vise_dokumenata(sheet, grupa["dokument_id"].tolist())
        for r in retci:
            _azuriraj_polja(ws_i, r, {"dokument_id": novi_id, "status_obracuna": "Obračunato"}, h_i)
    return novi_id, rez


def ponovi_brisanje(sheet, row_number: int):
    _azuriraj_polja(sheet.worksheet(LEDGER_TAB), row_number, {"status": "Za brisanje", "greska_slanja": ""})


def oznaci_obrisano_rucno(sheet, row_number: int):
    """Admin je ponudu već sam obrisao u Solu (ili je nikad nije bilo) — samo zapiši stanje."""
    _azuriraj_polja(sheet.worksheet(LEDGER_TAB), row_number, {"status": "Obrisano", "greska_slanja": ""})


def odustao_od_programa(sheet, ucenik_id: str, prijave: dict, dokumenti: list,
                        rezervacije_retci: list, razlog: str = "", autor: str = "") -> dict:
    """"🚪 Odustao": odabrane prijave → Odustao, rezervacije termina → Otkazano (mjesto u grupi
    se oslobađa), odabrane ponude → brisanje u Solu / otkazivanje, bilješka u povijesti kontakta.
    Učenik se NE briše iz tablice — ostaje povijest (i ista šifra ako se vrati).
    prijave = {redak_id: čitljiv opis}."""
    opis = []
    redak_ids = list(prijave)
    if redak_ids:
        ws_p = sheet.worksheet("Prijave")
        df_p = _load_worksheet_df(ws_p)
        h_p = ws_p.row_values(1)
        for _, r in df_p[df_p["redak_id"].isin(redak_ids) & (df_p["ucenik_id"] == ucenik_id)].iterrows():
            _azuriraj_polja(ws_p, int(r["_row"]), {"status_kontakta": "Odustao"}, h_p)
            opis.append(str(prijave.get(r["redak_id"]) or r["redak_id"]))
    if rezervacije_retci:
        ws_r = sheet.worksheet("Rezervacije")
        h_r = ws_r.row_values(1)
        for row in rezervacije_retci:
            _azuriraj_polja(ws_r, int(row), {"status": "Otkazano"}, h_r)
    rez = zatrazi_brisanje(sheet, dokumenti, razlog=("Odustao: " + razlog).strip(": "), termini="otpisi")
    rez["prijava"] = len(opis)
    rez["rezervacija"] = len(rezervacije_retci)
    try:
        tekst = "🚪 Odustao" + (f" od: {', '.join(opis)}" if opis else "") + "."
        if razlog:
            tekst += f" Razlog: {razlog}."
        tekst += (f" Ponude: {rez['za_brisanje']} za brisanje u Solu, {rez['otkazano']} otkazano"
                  f"{', ' + str(len(rez['preskoceno'])) + ' preskočeno' if rez['preskoceno'] else ''}.")
        dodaj_biljesku(sheet, ucenik_id, autor or "admin", tekst)
    except gspread.exceptions.WorksheetNotFound:
        pass
    return rez


def kreiraj_nacrt_instrukcije(sheet, df_odabrani: pd.DataFrame, df_cjenik: pd.DataFrame,
                              df_racuni: pd.DataFrame) -> str:
    """Jednokratna naplata (§23.3.4): admin odabere Neobračunate termine JEDNOG učenika →
    nacrt u Racuni_i_ponude, termini → Obračunato + dokument_id. Ista logika grupiranja
    (po predmetu) kao mjesečni obračun u Apps Scriptu. Vraća dokument_id."""
    if df_odabrani.empty:
        raise ValueError("Nije odabran nijedan termin.")
    if df_odabrani["ucenik_id"].nunique() != 1:
        raise ValueError("Jedan nacrt = jedan učenik.")
    if not df_odabrani.get("status_obracuna", pd.Series("", index=df_odabrani.index)).fillna("").isin(STATUSI_ZA_OBRACUN).all():
        raise ValueError("Neki od odabranih termina su već obračunati, otpisani ili naplaćeni gotovinom.")

    ucenik_id = df_odabrani.iloc[0]["ucenik_id"]
    upozorenja, grupe, pregled = [], {}, []
    for _, t in df_odabrani.sort_values("datum").iterrows():
        sifra = str(t.get("sifra", "") or "")
        predmet = str(t.get("predmet", "") or "") or "?"
        minuta = int(float(t.get("duljina_min") or 0))
        centi = u_cente(t.get("cijena_termina"))
        if centi is None:
            centi = u_cente(izracunaj_cijenu_termina(df_cjenik, sifra, minuta))
        if centi is None:
            upozorenja.append(f"Termin {t['datum']} ({predmet}): cijena nepoznata — upiši ručno.")
        datum = str(t["datum"])
        datum_txt = datetime.strptime(datum[:10], "%Y-%m-%d").strftime("%d.%m.") if len(datum) >= 10 and datum[4] == "-" else datum
        pregled.append(f"{datum_txt} {predmet} {minuta} min")
        je90 = minuta == 90
        g = grupe.setdefault((sifra, centi, je90), {"termina": 0})
        g["termina"] += 1

    stavke = []
    for (sifra, centi, je90), g in grupe.items():
        stavke.append({
            "sifra": sifra,
            "opis": naziv_iz_sola(df_cjenik, sifra, je90),   # TOČAN naziv iz Sola, bez dodataka
            "kolicina": g["termina"],
            "cijena_bazna": "" if centi is None else centi_u_tekst(centi),
            "popust_postotak": 0,
            "cijena_konacna": "" if centi is None else centi_u_tekst(centi),
        })
    upozorenja.insert(0, "ℹ️ Termini: " + ", ".join(pregled))

    # Predloži subjekt po zadnjem Instrukcije dokumentu tog učenika (admin ga može promijeniti)
    subjekt = ""
    if not df_racuni.empty and "program_tip" in df_racuni.columns:
        prethodni = df_racuni[(df_racuni["ucenik_id"] == ucenik_id) & (df_racuni["program_tip"] == "Instrukcije")
                              & (df_racuni["solo_racun"].astype(str) != "")]
        if not prethodni.empty:
            subjekt = prethodni.iloc[-1]["solo_racun"]
    if not subjekt:
        upozorenja.append("Odaberi pravni subjekt (solo_racun) prije slanja.")

    dokument_id = "D-" + "".join(random.choices(string.ascii_lowercase + string.digits, k=12))
    ws = sheet.worksheet(LEDGER_TAB)
    _dodaj_red_po_nazivu(ws, {
        "dokument_id": dokument_id,
        "ucenik_id": ucenik_id,
        "ime_djeteta": df_odabrani.iloc[0].get("ime_djeteta", ""),
        "program_tip": "Instrukcije",
        "solo_racun": subjekt,
        "tip_dokumenta": "Ponuda",
        "status": "Nacrt",
        "iznos_ukupno": zbroj_stavki_centi(stavke) / 100,
        "stavke_snapshot_json": json.dumps(stavke, ensure_ascii=False),
        "izvorni_redci": ",".join("I:" + str(t) for t in df_odabrani["termin_id"]),
        "nacin_uplate": 1,
        "datum_kreiranja": sada_zagreb().strftime("%Y-%m-%d %H:%M:%S"),
        "upozorenja": " | ".join(upozorenja),
    })

    ws_i = sheet.worksheet("Instrukcije_termini")
    h_i = ws_i.row_values(1)
    for r in df_odabrani["_row"]:
        _azuriraj_polja(ws_i, int(r), {"status_obracuna": "Obračunato", "dokument_id": dokument_id}, h_i)
    return dokument_id


MAIL_PREDLOZAK_PO_PROGRAMU = {"Matura": "matura_potvrda", "Instrukcije": "instrukcije_obracun", "Upisi": "upisi_potvrda"}


def ucitaj_mail_predlozak(sheet, program_tip: str) -> tuple:
    """(predmet, tijelo) predloška iz taba Mail_predlosci za dani program, ili ('', '') ako ga nema.
    Placeholderi {ime_roditelja}, {ime_djeteta}, {popis_programa}, {link_ponuda} ostaju kakvi jesu —
    popunjava ih Apps Script u trenutku slanja."""
    try:
        ws = sheet.worksheet("Mail_predlosci")
    except gspread.exceptions.WorksheetNotFound:
        return "", ""
    kljuc = MAIL_PREDLOZAK_PO_PROGRAMU.get(program_tip, "")
    for r in ws.get_all_records():
        if r.get("kljuc") == kljuc:
            return str(r.get("predmet", "")), str(r.get("tijelo", ""))
    return "", ""


def popis_programa_za_mail(stavke: list) -> str:
    """{popis_programa} u mailu — isto kao Apps Script popisZaMail_(). Popust se vidi i u mailu:
    "- Naziv — 335,00 € − 10 % = 301,50 €", "- Naziv — 8 × 20,00 € = 160,00 €"."""
    redovi = []
    for st in stavke:
        kol = float(st.get("kolicina") or 1)
        p = float(st.get("popust_postotak") or 0)
        bazna = u_cente(st.get("cijena_bazna"))
        konacna = u_cente(st.get("cijena_konacna"))
        if bazna is None:
            bazna = konacna
        tekst = f"- {st.get('opis', '')} — "
        if kol != 1:
            tekst += f"{kol:g}".replace(".", ",") + " × "
        tekst += f"{centi_u_tekst(bazna)} €"
        if p:
            tekst += f" − {p:g}".replace(".", ",") + " %"
        if p or kol != 1:
            tekst += f" = {centi_u_tekst(_puta_kolicina(konacna or 0, st))} €"
        redovi.append(tekst)
    return "\n".join(redovi)


def naslov_maila(predmet: str, ime_djeteta: str, ucenik_id: str) -> str:
    """Isto kao Apps Script naslovMaila_(): kratko + ime i šifra učenika."""
    p = str(predmet or "").strip()
    m = re.match(r"^Potvrda prijave i ponuda za uplatu\s*[—–-]\s*(.+)$", p, re.IGNORECASE)
    if m:
        p = m.group(1).strip() + " · prijava i ponuda"
    if ime_djeteta and str(ime_djeteta) not in p:
        p += f" — {ime_djeteta} ({ucenik_id})"
    elif ucenik_id not in p:
        p += f" ({ucenik_id})"
    return p


def tekst_moj_caki(ime_djeteta: str, ucenik_id: str, portal_url: str = "[adresa portala Moj CAKI]") -> str:
    """Isto kao Apps Script tekstMojCaki_()."""
    return (f"Učenik: {ime_djeteta} · šifra za pristup: {ucenik_id}\n"
            f"Moj CAKI — raspored nastave, dolasci, uplate i dokumenti na jednom mjestu:\n"
            f"{str(portal_url).rstrip('/')}/?ucenik_id={ucenik_id}")


def tekst_nacin_placanja(ime_djeteta: str, ucenik_id: str, ime_roditelja: str, nacin_placanja: str,
                         portal_url: str = "[adresa portala Moj CAKI]") -> str:
    """🆕 28.9.2026. — WhatsApp/mail podsjetnik roditelju: odabrani način plaćanja (Jednokratno/Na rate,
    iz Prijave.nacin_placanja) + da je ponuda poslana na mail + link na Moj CAKI. NAMJERNO ne ponavlja
    bankovne podatke (IBAN/poziv na broj) — ti podaci su već na Solo ponudi koju je roditelj dobio
    mailom, pa nema rizika da se nešto krivo prepiše/zastari u ovoj poruci."""
    pozdrav = f"Poštovani/a {ime_roditelja}," if str(ime_roditelja or "").strip() else "Poštovani,"
    nacin_recenica = f" Odabrani način plaćanja: *{nacin_placanja}*." if str(nacin_placanja or "").strip() else ""
    dijelovi = [
        pozdrav,
        "",
        f"ponuda za {ime_djeteta} poslana je na mail.{nacin_recenica} Molimo provjerite mail i "
        "uplatite prema uputama na ponudi (rok plaćanja je naveden na njoj).",
        "",
        tekst_moj_caki(ime_djeteta, ucenik_id, portal_url),
        "",
        "Za sva pitanja slobodno nam se javite.",
        "",
        "Lijep pozdrav,\nCAKI centar",
    ]
    return "\n".join(dijelovi)


# --- R1: račun na firmu (26.9.2026.) — podaci u tabu Učenici; Apps Script ih šalje Solu kao kupca ---
R1_STUPCI = ["r1_naziv", "r1_oib", "r1_adresa"]


def spremi_r1(sheet, row_number: int, naziv: str, oib: str, adresa: str):
    """Upiše podatke firme za R1 (prazan OIB = ponude idu na roditelja kao i dosad)."""
    oib = re.sub(r"\s", "", str(oib or ""))
    if oib and not re.fullmatch(r"\d{11}", oib):
        raise ValueError("OIB mora imati točno 11 znamenki.")
    if oib and not str(naziv or "").strip():
        raise ValueError("Upišite naziv firme.")
    ws = sheet.worksheet("Učenici")
    headers = ws.row_values(1)
    nedostaju = [h for h in R1_STUPCI if h not in headers]
    if nedostaju:
        if ws.col_count < len(headers) + len(nedostaju):
            ws.add_cols(len(headers) + len(nedostaju) - ws.col_count)
        ws.update(range_name=gspread.utils.rowcol_to_a1(1, len(headers) + 1), values=[nedostaju], value_input_option="RAW")
        headers = headers + nedostaju
    _azuriraj_polja(ws, row_number, {"r1_naziv": str(naziv or "").strip()[:100], "r1_oib": oib,
                                     "r1_adresa": str(adresa or "").strip()[:255]}, headers)


def popuni_mail_pregled(tekst: str, zamjene: dict) -> str:
    """Isto što radi Apps Script popuniPredlozak — za pregled u admin panelu."""
    for k, v in zamjene.items():
        tekst = tekst.replace("{" + k + "}", str(v))
    return tekst


def prikazi_datum(v) -> str:
    """Datum iz Sheeta za prikaz: tekst ostaje tekst, a Sheets serijski broj (npr. 46290.69)
    pretvara se u '2026-09-25 16:41' (i kad stigne kao tekst '46290.69')."""
    if isinstance(v, str) and re.fullmatch(r"\s*\d{5}(\.\d+)?\s*", v):
        v = float(v)
    if isinstance(v, (int, float)) and not (isinstance(v, float) and math.isnan(v)) and v > 30000:
        return (datetime(1899, 12, 30) + timedelta(days=float(v))).strftime("%Y-%m-%d %H:%M")
    return "" if v is None or (isinstance(v, float) and math.isnan(v)) else str(v)


def dug_ucenika(df_racuni: pd.DataFrame, ucenik_id: str, df_uplate=None) -> int:
    """§24.4: dug = zbroj iznosa dokumenata u statusu Poslano ili Isteklo (centi).
    31.10.2026.: uz df_uplate (tab Uplate) oduzimaju se djelomične uplate (npr. gotovina)."""
    if df_racuni.empty:
        return 0
    df = df_racuni[(df_racuni["ucenik_id"] == ucenik_id) & (df_racuni["status"].isin(["Poslano", "Isteklo"]))]
    if df_uplate is not None and not getattr(df_uplate, "empty", True):
        return sum(preostalo_centi(r, df_uplate) for _, r in df.iterrows())
    return sum(u_cente(v) or 0 for v in df["iznos_ukupno"])


# ============================================================
# PORTAL "Moj CAKI" (§12/§24) — samo ČITANJE, pristup po ucenik_id (bez lozinke,
# svjesna odluka 23.9.2026., §24.5). Funkcije su čiste (DataFrame → DataFrame) radi testiranja.
# NIKAD ne vraćaju interne podatke: napomena_interna, nacrte (Nacrt/Odobreno/Greška), kontakte.
# ============================================================

def _load_opcionalno(sheet, naziv: str) -> pd.DataFrame:
    """Tab koji možda (još) ne postoji → prazan DataFrame umjesto greške."""
    try:
        return _load_worksheet_df(sheet.worksheet(naziv))
    except gspread.exceptions.WorksheetNotFound:
        return pd.DataFrame()


def datum_hr(d) -> str:
    """date → '11.01.2027.' (prazno ako nema datuma)."""
    d = u_datum(d)
    return f"{d:%d.%m.%Y.}" if d else ""


def termini_grupe_za_roditelje(grupa, razdoblja: dict, praznici=None, otkazani=None) -> dict:
    """18.12.2026. (Caki: „da se roditelji mogu organizirati”): kad grupa ima nastavu — ISTO kako aplikacija
    planira termine (Razdoblja_termina: prvi termin + broj termina, ili zadani popis datuma za PRELOG;
    praznici i otkazani termini preskočeni, kao i u kalendaru). Vrati {prvi, zadnji, broj, datumi,
    bez_nastave: [(date, razlog)]} — bez_nastave su dani grupe koji padaju na praznik / otkazani termin
    između prvog i zadnjeg (za PRELOG, koji ide po popisu nedjelja, prazno). Nema razdoblja → prvi None."""
    g = grupa if isinstance(grupa, dict) else dict(grupa)
    gid = str(g.get("grupa_id", "") or "").strip()
    dan = str(g.get("dan", "") or "").strip()
    praznici = praznici or {}
    otkazani = otkazani or {}
    od, do, broj = razdoblje_grupe_upisa(g, razdoblja or {}, praznici)
    popis = datumi_grupe_upisa(gid, razdoblja or {})
    blok = {"id": gid, "dan": dan, "datum_od": od, "datum_do": do, "broj_termina": broj, "datumi": popis}
    datumi = datumi_termina_grupe(blok, praznici, otkazani) if (od or popis) else []
    bez = []
    if datumi and not popis and dan in DANI_U_TJEDNU:
        d = datumi[0]
        while d <= datumi[-1]:
            if d not in datumi:
                razlog = praznici.get(d) or (otkazani.get((gid, d)) or {}).get("razlog") or "nema nastave"
                bez.append((d, razlog))
            d += timedelta(days=7)
    return {"prvi": datumi[0] if datumi else None, "zadnji": datumi[-1] if datumi else None,
            "broj": len(datumi), "datumi": list(datumi), "bez_nastave": bez}


def tablica_termina_grupa(df_grupe: pd.DataFrame, razdoblja: dict, praznici=None, otkazani=None,
                          programi=None) -> pd.DataFrame:
    """CRM (📅 Raspored Upisi): sve AKTIVNE grupe programa s datumima — točno ono što roditelji vide u Moj CAKI."""
    stupci = ["Program", "Dan", "Vrijeme", "Učionica", "Prvi termin", "Zadnji termin", "Br. termina",
              "Bez nastave", "Svi datumi", "_prvi"]
    if df_grupe is None or getattr(df_grupe, "empty", True):
        return pd.DataFrame(columns=stupci)
    g = df_grupe[df_grupe["aktivna"].astype(str).str.strip().str.lower() == "da"].drop_duplicates("grupa_id")
    if programi:
        g = g[g["program"].isin(programi)]
    redoslijed = {d: i for i, d in enumerate(DANI_U_TJEDNU)}
    redci = []
    for _, r in g.iterrows():
        t = termini_grupe_za_roditelje(r.to_dict(), razdoblja, praznici, otkazani)
        redci.append({"Program": KOMPONENTE.get(r["program"], r["program"]), "Dan": r["dan"], "Vrijeme": r["vrijeme"],
                      "Učionica": ucionica_javno(r["ucionica"]), "Prvi termin": datum_hr(t["prvi"]) or "nije upisan",
                      "Zadnji termin": datum_hr(t["zadnji"]), "Br. termina": t["broj"],
                      "Bez nastave": ", ".join(f"{d:%d.%m.} ({n})" for d, n in t["bez_nastave"]),
                      "Svi datumi": ", ".join(f"{d:%d.%m.}" for d in t["datumi"]),
                      "_prvi": (str(r["program"]), redoslijed.get(str(r["dan"]), 9), str(r["vrijeme"]))})
    t = pd.DataFrame(redci, columns=stupci)
    if not t.empty:
        t = t.sort_values("_prvi").reset_index(drop=True)
    return t.drop(columns=["_prvi"])


def portal_raspored_grupa(df_rezervacije: pd.DataFrame, df_grupe: pd.DataFrame, ucenik_id: str,
                          razdoblja=None, praznici=None, otkazani=None) -> pd.DataFrame:
    """§24.2: tjedni raspored grupnih programa (potvrđene + rezervirane, čekaju potvrdu mjesta).
    18.12.2026.: s `razdoblja` (portal Moj CAKI) dobije i stupac „Prvi termin” (između Vrijeme i Učionica);
    bez njega (admin, kartica učenika) stupci su kao prije."""
    if df_rezervacije.empty or df_grupe.empty:
        return pd.DataFrame()
    rez = df_rezervacije[(df_rezervacije["ucenik_id"] == ucenik_id)
                         & (df_rezervacije["status"].isin(["Potvrđeno", "Rezervirano"]))]
    if rez.empty:
        return pd.DataFrame()
    spojeno = rez.merge(df_grupe, on="grupa_id", how="inner", suffixes=("", "_g"))
    redoslijed = {d: i for i, d in enumerate(DANI_U_TJEDNU)}
    spojeno["_dan"] = spojeno["dan"].map(redoslijed).fillna(9)
    spojeno = spojeno.sort_values(["_dan", "vrijeme"])
    online = spojeno.apply(je_online_rezervacija, axis=1) if STUPAC_NACIN_REZERVACIJE in spojeno.columns \
        else pd.Series(False, index=spojeno.index)                       # 21.12.2026.
    out = pd.DataFrame({
        "Program": spojeno["program"].map(lambda k: KOMPONENTE.get(k, k)),
        "Dan": spojeno["dan"],
        "Vrijeme": spojeno["vrijeme"],
        "Učionica": [("💻 Online" if o else ucionica_javno(u)) for u, o in zip(spojeno["ucionica"], online)],
        "Status": spojeno["status"].map({"Potvrđeno": "✅ Potvrđeno", "Rezervirano": "🟠 Čeka potvrdu mjesta"}),
    }).reset_index(drop=True)
    if razdoblja is not None:
        prvi = [datum_hr(termini_grupe_za_roditelje(r.to_dict(), razdoblja, praznici, otkazani)["prvi"]) or "Javit ćemo"
                for _, r in spojeno.iterrows()]
        out.insert(3, "Prvi termin", prvi)
    return out


def portal_dolasci(df_dolasci: pd.DataFrame, df_termini: pd.DataFrame, df_grupe: pd.DataFrame, ucenik_id: str):
    """§24.1: (tablica po datumu, {grupa_labela: postotak}) — uključuje i gostovanja."""
    if df_dolasci.empty or df_termini.empty:
        return pd.DataFrame(), {}
    d = df_dolasci[df_dolasci["ucenik_id"] == ucenik_id]
    if d.empty:
        return pd.DataFrame(), {}
    d = d.merge(df_termini[["termin_id", "datum"]], on="termin_id", how="left")
    labele = {}
    if not df_grupe.empty:
        for _, g in df_grupe.iterrows():
            labele[g["grupa_id"]] = f"{KOMPONENTE.get(g['program'], g['program'])} · {g['dan']} {g['vrijeme']}"
    d["Grupa"] = d["grupa_id"].map(lambda gid: labele.get(gid, labela_matura_grupe(gid)))
    d["Dolazak"] = d["status"].astype(str).map({"1": "✅ Prisutan", "0": "❌ Odsutan", "2": "💻 Online"}).fillna("?")
    tablica = d.sort_values("datum", ascending=False)[["datum", "Grupa", "Dolazak"]].rename(columns={"datum": "Datum"})
    postotci = {}
    for grupa, g in d.groupby("Grupa"):
        prisutan = g["status"].astype(str).isin(["1", "2"]).sum()
        postotci[grupa] = round(100 * prisutan / len(g))
    return tablica.reset_index(drop=True), postotci


_PORTAL_STATUS_DOKUMENTA = {
    "Poslano": "📄 Poslano — čeka uplatu",
    "Isteklo": "⚠️ Rok plaćanja istekao",
    "Plaćeno": "✅ Plaćeno",
}


def portal_instrukcije(df_instrukcije: pd.DataFrame, df_racuni: pd.DataFrame, ucenik_id: str) -> pd.DataFrame:
    """§24.3: odrađene instrukcije + status naplate (bez interne napomene)."""
    if df_instrukcije.empty:
        return pd.DataFrame()
    t = df_instrukcije[df_instrukcije["ucenik_id"] == ucenik_id]
    if t.empty:
        return pd.DataFrame()
    status_dok = {}
    if not df_racuni.empty and "dokument_id" in df_racuni.columns:
        status_dok = dict(zip(df_racuni["dokument_id"], df_racuni["status"]))

    def status(r):
        so = str(r.get("status_obracuna", "") or "")
        if so == STATUS_OBRACUNA_PAKET:
            return "📦 Iz paketa sati"
        if so in STATUSI_BEZ_NAPLATE.values():
            return "—" if so == "Zakazano" else "Bez naplate"
        if str(r.get("uplata_potvrdjena_admin")) == "Da" or str(r.get("placeno_oznaka_prof")) == PLACENO_GOTOVINOM:
            return "✅ Plaćeno"
        dok = str(r.get("dokument_id", "") or "")
        if dok and status_dok.get(dok) in _PORTAL_STATUS_DOKUMENTA:
            return _PORTAL_STATUS_DOKUMENTA[status_dok[dok]]
        if dok:
            return "🕐 Obračun u pripremi"
        return "🕐 Još nije obračunato"

    t = t.sort_values("datum", ascending=False)
    out = pd.DataFrame({
        "Datum": t["datum"],
        "Predmet": t["predmet"] if "predmet" in t.columns else "",
        "Trajanje (min)": t["duljina_min"],
        "Oblik": t["oblik"],
        "Cijena (€)": [(u_cente(v) or 0) / 100 if u_cente(v) is not None else None
                       for v in (t["cijena_termina"] if "cijena_termina" in t.columns else [None] * len(t))],
        "Naplata": [status(r) for _, r in t.iterrows()],
        "📒 Bilješka sa sata": t["napomena_javna"] if "napomena_javna" in t.columns else "",
    })
    if "status_termina" in t.columns:
        out.insert(1, "Termin", [OZNAKE_STATUSA_TERMINA.get(str(v or "Održan"), str(v)).split(" (")[0]
                                 for v in t["status_termina"]])
        if "vrijeme" in t.columns:
            out.insert(1, "Vrijeme", [str(v or "") for v in t["vrijeme"]])
        bez = t["status_obracuna"].isin(list(STATUSI_BEZ_NAPLATE.values()) + [STATUS_OBRACUNA_PAKET]) \
            if "status_obracuna" in t.columns else pd.Series(False, index=t.index)
        out.loc[list(bez.values), "Cijena (€)"] = None
    return out.reset_index(drop=True)


OZNAKA_GOTOVINE_PRIJAVE = "Plaćeno gotovinom"      # upisuje se u Prijave.napomena (ručna gotovina)


def portal_gotovina(df_prijave: pd.DataFrame, ucenik_id: str, sezona: str = SEZONA) -> list:
    """21.10.2026. (Cakijev nalaz): program plaćen GOTOVINOM nema dokument u Solu, pa se u portalu
    nije vidjelo da je plaćen. Vraća [{program, opis}] za takve prijave — portal ih prikazuje kao
    ✅ Plaćeno gotovinom, bez iznosa i bez ičega iz interne evidencije."""
    if df_prijave is None or getattr(df_prijave, "empty", True) or "napomena" not in df_prijave.columns:
        return []
    out, videno = [], set()
    for _, r in df_prijave.iterrows():
        if str(r.get("ucenik_id", "")).strip() != str(ucenik_id).strip():
            continue
        if OZNAKA_GOTOVINE_PRIJAVE.lower() not in _cisto(r.get("napomena")).lower():
            continue
        if _cisto(r.get("status_kontakta")).strip() in STATUSI_NEAKTIVNI:
            continue
        sez = _cisto(r.get("sezona")).strip()
        if sezona and sez and sez != sezona:
            continue
        program = _cisto(r.get("program_tip")).strip() or ("Upisi" if _cisto(r.get("komponenta")) else "—")
        predmet = _cisto(r.get("predmet")).strip() or _cisto(r.get("komponenta")).strip()
        naziv = PREDMETI_MATURA.get(predmet, KOMPONENTE.get(predmet, predmet.replace("_", " ").capitalize()))
        razina = _cisto(r.get("razina_ispita")).strip().upper()
        if razina in ("A", "B"):
            naziv += f" ({razina} razina)"
        kljuc = (program, naziv)
        if kljuc in videno:
            continue
        videno.add(kljuc)
        out.append({"program": program, "opis": naziv})
    return sorted(out, key=lambda x: (x["program"], x["opis"]))


def _vidljivo_na_portalu(red, df_racuni: pd.DataFrame) -> bool:
    """Smije li roditelj u Moj CAKI vidjeti ovaj (Poslano/Isteklo/Plaćeno) dokument?
    2.11.2026. (Cakijeva odluka): ponuda se vidi ČIM JE U SOLU (ima broj dokumenta) — ne čeka se više
    ručni mail (prije: tek uz mail_poslan, pa je 42 od 85 poslanih ponuda bilo skriveno).
    Iznimka ostaje: rata čija grupa još nije cijela poslana u Solo (neka rata je još Nacrt/Odobreno/
    Šalje se…/Greška) se ne prikazuje, da roditelj ne vidi pola plana otplate."""
    if str(red.get("status", "")) == "Plaćeno":
        return True
    if _cisto(red.get("mail_poslan")).strip():
        return True
    if not _cisto(red.get("broj_dokumenta")).strip():
        return False
    grupa = _cisto(red.get("rata_grupa_id")).strip()
    if grupa and "rata_grupa_id" in df_racuni.columns:
        ostali = df_racuni[df_racuni["rata_grupa_id"].astype(str) == grupa]["status"].astype(str)
        if ostali.isin(list(STATUSI_PRIJE_SOLA) + ["Šalje se…"]).any():
            return False
    return True


def portal_naplata(df_racuni: pd.DataFrame, ucenik_id: str, df_uplate=None):
    """§24.4: (tablica poslanih dokumenata, dug u centima). Nacrti/odobreni/greške/otkazani se NE prikazuju.
    31.10.2026.: uz df_uplate još stupci Uplaćeno / Preostalo i status „🟠 Djelomično plaćeno”."""
    if df_racuni.empty or "status" not in df_racuni.columns:
        return pd.DataFrame(), 0
    r = df_racuni[(df_racuni["ucenik_id"] == ucenik_id) & (df_racuni["status"].isin(list(_PORTAL_STATUS_DOKUMENTA)))]
    r = r[[_vidljivo_na_portalu(x, df_racuni) for _, x in r.iterrows()]] if not r.empty else r
    if r.empty:
        return pd.DataFrame(), 0

    def opis(red):
        stavke = parsiraj_stavke(red.get("stavke_izvorno_json") or red.get("stavke_snapshot_json"))
        tekst = ", ".join(str(s.get("opis", "")) for s in stavke)[:120]
        if str(red.get("rata_broj", "")) not in ("", "nan"):
            tekst = f"Rata {red['rata_broj']}/{red['rata_ukupno_u_grupi']} — {tekst}"
        return tekst

    r = r.sort_values("datum_slanja", ascending=False) if "datum_slanja" in r.columns else r
    out = pd.DataFrame({
        "Program": r["program_tip"],
        "Opis": [opis(x) for _, x in r.iterrows()],
        "Iznos (€)": [(u_cente(v) or 0) / 100 for v in r["iznos_ukupno"]],
        "Rok plaćanja": r["rok_placanja"] if "rok_placanja" in r.columns else "",
        "Status": r["status"].map(_PORTAL_STATUS_DOKUMENTA),
        "Dokument": r["link_pdf"] if "link_pdf" in r.columns else "",
    })
    if df_uplate is not None and not getattr(df_uplate, "empty", True):
        uplaceno = [uplaceno_centi(df_uplate, d) for d in r["dokument_id"]]
        if any(uplaceno):
            preostalo = [0 if st_ == "Plaćeno" else max((u_cente(i) or 0) - u_, 0)
                         for st_, i, u_ in zip(r["status"], r["iznos_ukupno"], uplaceno)]
            out.insert(3, "Uplaćeno (€)", [u_ / 100 for u_ in uplaceno])
            out.insert(4, "Preostalo (€)", [p_ / 100 for p_ in preostalo])
            out["Status"] = [("🟠 Djelomično plaćeno" if st_ in ("Poslano", "Isteklo") and u_ > 0 else txt)
                             for st_, u_, txt in zip(r["status"], uplaceno, out["Status"])]
    return out.reset_index(drop=True), dug_ucenika(r, ucenik_id, df_uplate)   # dug samo od prikazanih dokumenata


# ============================================================
# 💵 UPLATE PO PONUDI — djelomične i cijele, npr. GOTOVINA (31.10.2026.)
# ============================================================
# Tab "Uplate": jedan redak = jedna uplata za jednu poslanu ponudu (dokument iz Racuni_i_ponude).
# Ponuda ostaje "Poslano" dok nije cijela plaćena; kad zbroj uplata dosegne iznos ponude → "Plaćeno".
# Račun se NE izdaje automatski (CRM ne izdaje račune — Caki ga izdaje ručno u Solu). Svaka uplata
# GOTOVINOM bez upisanog broja računa stoji na popisu "💵 račun još nije izdan" dok se broj ne upiše.
# Portal Moj CAKI vidi: datum, iznos, način (💵 Gotovina) i preostali dug — NIKAD internu napomenu.
UPLATE_TAB = "Uplate"
UPLATE_HEADERS = ["uplata_id", "dokument_id", "ucenik_id", "datum_uplate", "iznos", "nacin",
                  "broj_racuna", "unio", "vrijeme_unosa", "napomena_interna", "ponisteno"]
NACINI_UPLATE_PONUDE = ["Gotovina", "Uplata na račun"]   # (NACINI_UPLATE je Solo šifrarnik)
NACIN_GOTOVINA = "Gotovina"


def load_uplate(sheet) -> pd.DataFrame:
    """Tab Uplate (ako ga još nema → prazan DataFrame s pravim stupcima)."""
    df = _load_opcionalno(sheet, UPLATE_TAB)
    if df.empty:
        return pd.DataFrame(columns=UPLATE_HEADERS + ["_row"])
    for h in UPLATE_HEADERS:
        if h not in df.columns:
            df[h] = ""
    return df


def _ws_uplate(sheet):
    try:
        ws = sheet.worksheet(UPLATE_TAB)
    except gspread.exceptions.WorksheetNotFound:
        ws = sheet.add_worksheet(title=UPLATE_TAB, rows=500, cols=len(UPLATE_HEADERS))
        ws.append_row(UPLATE_HEADERS)
        return ws, list(UPLATE_HEADERS)
    headers = ws.row_values(1)
    nedostaju = [h for h in UPLATE_HEADERS if h not in headers]
    if nedostaju:
        if ws.col_count < len(headers) + len(nedostaju):
            ws.add_cols(len(headers) + len(nedostaju) - ws.col_count)
        ws.update(range_name=gspread.utils.rowcol_to_a1(1, len(headers) + 1), values=[nedostaju],
                  value_input_option="RAW")
        headers = headers + nedostaju
    return ws, headers


def aktivne_uplate(df_uplate) -> pd.DataFrame:
    """Uplate bez poništenih (2.11.2026.: krivo upisana uplata se poništava, ne briše)."""
    if df_uplate is None or getattr(df_uplate, "empty", True):
        return pd.DataFrame(columns=UPLATE_HEADERS)
    if "ponisteno" not in df_uplate.columns:
        return df_uplate
    return df_uplate[df_uplate["ponisteno"].astype(str).str.strip().str.lower() != "da"]


def uplate_dokumenta(df_uplate, dokument_id: str) -> pd.DataFrame:
    df_uplate = aktivne_uplate(df_uplate)
    if df_uplate.empty or "dokument_id" not in df_uplate.columns:
        return pd.DataFrame(columns=UPLATE_HEADERS)
    return df_uplate[df_uplate["dokument_id"].astype(str) == str(dokument_id)]


def uplaceno_centi(df_uplate, dokument_id: str) -> int:
    return sum(u_cente(v) or 0 for v in uplate_dokumenta(df_uplate, dokument_id)["iznos"])


def preostalo_centi(red, df_uplate) -> int:
    """Iznos ponude − već uplaćeno (nikad ispod 0)."""
    return max((u_cente(red.get("iznos_ukupno")) or 0) - uplaceno_centi(df_uplate, red.get("dokument_id", "")), 0)


def dodaj_uplatu(sheet, red: dict, iznos_centi: int, datum_uplate, nacin: str = NACIN_GOTOVINA,
                 unio: str = "", napomena: str = "", df_uplate=None) -> dict:
    """Evidentira uplatu za POSLANU ponudu (Poslano/Isteklo). Dio ili sve; ne smije prijeći preostali iznos.
    Kad je ponuda cijela plaćena → status Plaćeno (isto kao gumb 💶 Označi plaćeno).
    U Solo se NIŠTA ne šalje. Vraća {"uplata_id", "preostalo_centi", "placeno_sve"}."""
    if str(red.get("status", "")) not in ("Poslano", "Isteklo"):
        raise ValueError("Uplata se evidentira samo za poslanu ponudu (status Poslano ili Isteklo).")
    if nacin not in NACINI_UPLATE_PONUDE:
        raise ValueError(f"Nepoznat način uplate '{nacin}'.")
    iznos_centi = int(iznos_centi or 0)
    if iznos_centi <= 0:
        raise ValueError("Iznos uplate mora biti veći od 0.")
    if df_uplate is None:
        df_uplate = load_uplate(sheet)
    preostalo = preostalo_centi(red, df_uplate)
    if iznos_centi > preostalo:
        raise ValueError(f"Iznos ({centi_u_tekst(iznos_centi)} €) je veći od preostalog duga "
                         f"({centi_u_tekst(preostalo)} €) za ovu ponudu.")
    datum_txt = datum_uplate.strftime("%Y-%m-%d") if hasattr(datum_uplate, "strftime") else str(datum_uplate)[:10]
    ws, headers = _ws_uplate(sheet)
    uid = "U-" + "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
    _dodaj_red_po_nazivu(ws, {
        "uplata_id": uid, "dokument_id": red.get("dokument_id", ""), "ucenik_id": red.get("ucenik_id", ""),
        "datum_uplate": datum_txt, "iznos": iznos_centi / 100, "nacin": nacin, "broj_racuna": "",
        "unio": str(unio or "")[:60], "vrijeme_unosa": sada_zagreb().strftime("%Y-%m-%d %H:%M:%S"),
        "napomena_interna": str(napomena or "")[:500]}, headers)
    ostatak = preostalo - iznos_centi
    if ostatak == 0:
        oznaci_dokument_placen(sheet, red)
    return {"uplata_id": uid, "preostalo_centi": ostatak, "placeno_sve": ostatak == 0}


def gotovina_bez_racuna(df_uplate, df_racuni=None) -> pd.DataFrame:
    """Uplate GOTOVINOM kojima još nije upisan broj računa iz Sola (podsjetnik za admina).
    Uz df_racuni dodaje ime učenika i broj ponude."""
    df_uplate = aktivne_uplate(df_uplate)
    if df_uplate.empty:
        return pd.DataFrame(columns=UPLATE_HEADERS)
    u = df_uplate[(df_uplate["nacin"].astype(str) == NACIN_GOTOVINA)
                  & (df_uplate["broj_racuna"].astype(str).replace("nan", "").str.strip() == "")].copy()
    if df_racuni is not None and not getattr(df_racuni, "empty", True) and not u.empty:
        dod = df_racuni.set_index(df_racuni["dokument_id"].astype(str))
        for stupac in ("ime_djeteta", "broj_dokumenta", "solo_racun"):
            if stupac in dod.columns:
                u[stupac] = [dod[stupac].get(str(d), "") for d in u["dokument_id"]]
    return u.sort_values("datum_uplate") if "datum_uplate" in u.columns else u


def upisi_broj_racuna(sheet, uplata_id: str, broj_racuna: str) -> None:
    """Admin je izdao račun u Solu → upiše njegov broj uz uplatu (podsjetnik nestaje)."""
    broj = str(broj_racuna or "").strip()
    if not broj:
        raise ValueError("Upišite broj računa iz Sola.")
    ws, headers = _ws_uplate(sheet)
    df = _load_worksheet_df(ws)
    red = df[df["uplata_id"].astype(str) == str(uplata_id)] if "uplata_id" in df.columns else df.iloc[0:0]
    if red.empty:
        raise ValueError(f"Uplata {uplata_id} nije pronađena.")
    _azuriraj_polja(ws, int(red.iloc[0]["_row"]), {"broj_racuna": broj[:60]}, headers)


def ponisti_uplatu(sheet, uplata_id: str, razlog: str = "") -> dict:
    """Krivo upisana uplata → poništena (ostaje zapisana radi povijesti, ali se više ne broji).
    Ako je ponuda zbog nje bila ✅ Plaćeno, a sada više nije sve uplaćeno → natrag u Poslano.
    U Solu se ništa ne mijenja. Vraća {"dokument_id", "vraceno_u_poslano"}."""
    ws, headers = _ws_uplate(sheet)
    df = _load_worksheet_df(ws)
    red = df[df["uplata_id"].astype(str) == str(uplata_id)] if "uplata_id" in df.columns else df.iloc[0:0]
    if red.empty:
        raise ValueError(f"Uplata {uplata_id} nije pronađena.")
    r = red.iloc[0]
    if str(r.get("ponisteno", "")).strip().lower() == "da":
        raise ValueError("Ova uplata je već poništena.")
    napomena = " | ".join(x for x in (str(r.get("napomena_interna", "") or "").strip(),
                                      f"poništeno {sada_zagreb().strftime('%d.%m.%Y.')}"
                                      + (f": {razlog.strip()}" if str(razlog or "").strip() else "")) if x)
    _azuriraj_polja(ws, int(r["_row"]), {"ponisteno": "Da", "napomena_interna": napomena[:500]}, headers)
    dok = str(r.get("dokument_id", ""))
    vraceno = False
    df_r = load_racuni(sheet)
    d = df_r[df_r["dokument_id"].astype(str) == dok] if "dokument_id" in df_r.columns else df_r.iloc[0:0]
    if not d.empty and str(d.iloc[0]["status"]) == "Plaćeno":
        if uplaceno_centi(load_uplate(sheet), dok) < (u_cente(d.iloc[0].get("iznos_ukupno")) or 0):
            _azuriraj_polja(sheet.worksheet(LEDGER_TAB), int(d.iloc[0]["_row"]), {"status": "Poslano", "datum_placanja": ""})
            vraceno = True
    return {"dokument_id": dok, "vraceno_u_poslano": vraceno}


def vrati_na_neplaceno(sheet, red: dict) -> None:
    """Ponuda krivo označena kao ✅ Plaćeno (gumb 💶 Označi plaćeno) → natrag u Poslano.
    Samo u CRM-u (Solo se ne dira). Za Instrukcije se poništava i potvrda uplate na terminima."""
    if str(red.get("status", "")) != "Plaćeno":
        raise ValueError("Ponuda nije označena kao plaćena.")
    ws = sheet.worksheet(LEDGER_TAB)
    _azuriraj_polja(ws, int(red["_row"]), {"status": "Poslano", "datum_placanja": ""})
    if red.get("program_tip") == "Instrukcije":
        ws_i, h_i, retci = _termini_dokumenta(sheet, red["dokument_id"])
        for ri in retci:
            _azuriraj_polja(ws_i, ri, {"uplata_potvrdjena_admin": ""}, h_i)


def portal_uplate(df_uplate, df_racuni, ucenik_id: str) -> pd.DataFrame:
    """Moj CAKI → 💶 Plaćanja: evidentirane uplate (datum, iznos, način). Samo za dokumente koje
    roditelj ionako vidi; bez interne napomene, bez broja računa i bez toga tko je unio."""
    df_uplate = aktivne_uplate(df_uplate)
    if df_uplate.empty or df_racuni is None or df_racuni.empty:
        return pd.DataFrame()
    u = df_uplate[df_uplate["ucenik_id"].astype(str) == str(ucenik_id)]
    vidljivi = df_racuni[(df_racuni["ucenik_id"] == ucenik_id)
                         & (df_racuni["status"].isin(list(_PORTAL_STATUS_DOKUMENTA)))]
    u = u[u["dokument_id"].astype(str).isin(vidljivi["dokument_id"].astype(str))]
    if u.empty:
        return pd.DataFrame()
    u = u.sort_values("datum_uplate", ascending=False)
    return pd.DataFrame({
        "Datum uplate": [prikazi_datum(v)[:10] for v in u["datum_uplate"]],
        "Iznos (€)": [(u_cente(v) or 0) / 100 for v in u["iznos"]],
        "Način": ["💵 Gotovina" if str(n) == NACIN_GOTOVINA else "🏦 Uplata na račun" for n in u["nacin"]],
    }).reset_index(drop=True)


def portal_rezultati(df_rezultati: pd.DataFrame, ucenik_id: str) -> pd.DataFrame:
    """§12: tab 'Rezultati' (ucenik_id, program, datum, tip, bodovi, maksimalno_bodova, napomena)."""
    if df_rezultati.empty or "ucenik_id" not in df_rezultati.columns:
        return pd.DataFrame()
    r = df_rezultati[df_rezultati["ucenik_id"] == ucenik_id].copy()
    if r.empty:
        return pd.DataFrame()

    def postotak(x):
        b, m = u_cente(x.get("bodovi")), u_cente(x.get("maksimalno_bodova"))
        return round(100 * b / m) if b is not None and m else None

    r["Postotak"] = [postotak(x) for _, x in r.iterrows()]
    return r.sort_values("datum", ascending=False)[
        [c for c in ["datum", "program", "tip", "bodovi", "maksimalno_bodova", "Postotak", "napomena"] if c in r.columns]
    ].rename(columns={"datum": "Datum", "program": "Program", "tip": "Vrsta", "bodovi": "Bodovi",
                      "maksimalno_bodova": "Od", "napomena": "Napomena"}).reset_index(drop=True)


# ============================================================
# MJESEČNI IZVJEŠTAJ INSTRUKTORA (26.9.2026.)
# Instruktor generira popis odrađenih termina za mjesec (BEZ cijena — financije vide samo admini),
# preuzme PDF i pošalje ga adminu na provjeru. Admin ga potvrdi / označi isplaćenim / vrati.
# ============================================================

IZVJESTAJI_TAB = "Izvjestaji_instruktora"
IZVJESTAJI_HEADERS = ["izvjestaj_id", "nastavnik", "mjesec", "poslano", "broj_instrukcija", "sati_instrukcija",
                      "broj_grupnih_termina", "status", "napomena_admin", "azurirano",
                      "nacin_isplate", "iznos_isplate", "datum_isplate", "honorar_ukupno"]
# Samo admin vidi (portal za profesore prikazuje samo status i napomenu)
NACINI_ISPLATE = ["Ugovor o djelu", "Autorski ugovor", "Račun (obrt / firma)", "Plaća", "Naknada / ostalo"]
STATUSI_IZVJESTAJA = ["Čeka provjeru", "Potvrđeno", "Isplaćeno", "Vraćeno na ispravak"]


def _u_mjesecu(v, godina: int, mjesec: int) -> bool:
    d = pd.to_datetime(str(v)[:10], format="%Y-%m-%d", errors="coerce")
    return pd.notna(d) and d.year == godina and d.month == mjesec


def izvjestaj_instruktora(df_instrukcije: pd.DataFrame, df_termini: pd.DataFrame, df_grupe: pd.DataFrame,
                          nastavnik: str, godina: int, mjesec: int, df_honorari: pd.DataFrame | None = None) -> dict:
    """Odrađeni termini instruktora u mjesecu: instrukcije + grupni termini koje je održao.
    NAMJERNO bez cijena klijentu. 3.10.2026.: bez zakazanih i na vrijeme otkazanih termina; uz df_honorari
    i honorar profesora (njegov iznos — smije ga vidjeti)."""
    instr = pd.DataFrame()
    hon_ukupno, hon_nepoznat = 0, 0
    if not df_instrukcije.empty and "nastavnik" in df_instrukcije.columns:
        t = df_instrukcije[(df_instrukcije["nastavnik"] == nastavnik)
                           & df_instrukcije["datum"].apply(lambda v: _u_mjesecu(v, godina, mjesec))]
        if "status_termina" in t.columns:
            t = t[t["status_termina"].fillna("").isin(STATUSI_TERMINA_ODRADJENI)]
        t = t.sort_values("datum")
        instr = pd.DataFrame({
            "Datum": [str(v)[:10] for v in t["datum"]],
            "Učenik": t["ime_djeteta"],
            "Predmet": t["predmet"] if "predmet" in t.columns else "",
            "Trajanje (min)": [int(float(v or 0)) for v in t["duljina_min"]],
            "Oblik": t["oblik"],
        }).reset_index(drop=True)
        if "status_termina" in t.columns:
            instr["Status"] = [str(v or "Održan") for v in t["status_termina"]]
        if df_honorari is not None:
            hon = [honorar_termina(r, df_honorari) for _, r in t.iterrows()]
            instr["Honorar (€)"] = [centi_u_tekst(c) if c is not None else "—" for c, _ in hon]
            hon_ukupno += sum(c for c, _ in hon if c is not None)
            hon_nepoznat += sum(1 for c, _ in hon if c is None)
    grupni = pd.DataFrame()
    if not df_termini.empty and "nastavnik_odrzao" in df_termini.columns:
        g = df_termini[(df_termini["nastavnik_odrzao"] == nastavnik)
                       & df_termini["datum"].apply(lambda v: _u_mjesecu(v, godina, mjesec))].sort_values("datum")
        labele = {}
        if not df_grupe.empty:
            for _, r in df_grupe.iterrows():
                labele[r["grupa_id"]] = f"{KOMPONENTE.get(r['program'], r['program'])} · {r['dan']} {r['vrijeme']}"
        grupni = pd.DataFrame({
            "Datum": [str(v)[:10] for v in g["datum"]],
            "Grupa": [labele.get(x, labela_matura_grupe(x)) for x in g["grupa_id"]],
        }).reset_index(drop=True)
        if df_honorari is not None:
            vremena = {} if df_grupe.empty else dict(zip(df_grupe["grupa_id"], df_grupe["vrijeme"]))
            hon_g = [honorar_grupnog_sata(nastavnik, d, minute_grupnog_sata(vremena.get(x, "")), df_honorari)
                     for d, x in zip(g["datum"], g["grupa_id"])]
            grupni["Honorar (€)"] = [centi_u_tekst(c) if c is not None else "—" for c, _ in hon_g]
            hon_ukupno += sum(c for c, _ in hon_g if c is not None)
            hon_nepoznat += sum(1 for c, _ in hon_g if c is None)
    minute = int(instr["Trajanje (min)"].sum()) if not instr.empty else 0
    return {
        "nastavnik": nastavnik, "mjesec": f"{godina}-{mjesec:02d}",
        "instrukcije": instr, "grupni": grupni,
        "broj_instrukcija": len(instr), "sati_instrukcija": round(minute / 60, 2),
        "broj_grupnih_termina": len(grupni),
        "honorar_ukupno_centi": hon_ukupno if df_honorari is not None else None,
        "honorar_bez_pravila": hon_nepoznat,
    }


def pdf_izvjestaja_instruktora(izv: dict) -> bytes:
    """PDF za isplatu: sažetak + popis instrukcija + popis grupnih termina (bez cijena)."""
    ima_dejavu = _osiguraj_pdf_font()
    font_n = "DejaVuSans" if ima_dejavu else "Helvetica"
    font_b = "DejaVuSans-Bold" if ima_dejavu else "Helvetica-Bold"
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, leftMargin=1.5 * cm, rightMargin=1.5 * cm,
                            topMargin=1.5 * cm, bottomMargin=1.5 * cm)
    st_ = getSampleStyleSheet()
    naslov = st_["Title"].clone("n_izv"); naslov.fontName = font_b
    h2 = st_["Heading2"].clone("h_izv"); h2.fontName = font_b
    tekst = st_["Normal"].clone("t_izv"); tekst.fontName = font_n; tekst.fontSize = 9; tekst.leading = 12
    zag = tekst.clone("z_izv"); zag.fontName = font_b; zag.textColor = colors.white
    godina, mjesec = izv["mjesec"].split("-")

    def tablica(df):
        podaci = [[Paragraph(str(c), zag) for c in df.columns]]
        podaci += [[Paragraph(str(v), tekst) for v in r] for r in df.values.tolist()]
        t = Table(podaci, repeatRows=1)
        t.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#2a3f5f")),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f2f2f2")]),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ]))
        return t

    el = [
        Paragraph(f"Izvještaj o odrađenim terminima — {MJESECI_HR[int(mjesec) - 1]} {godina}.", naslov),
        Paragraph(f"Instruktor/ica: <b>{izv['nastavnik']}</b>", tekst),
        Paragraph(f"Instrukcije: <b>{izv['broj_instrukcija']}</b> termina, ukupno <b>{izv['sati_instrukcija']:g}</b> h"
                  f" · Grupni termini: <b>{izv['broj_grupnih_termina']}</b>", tekst),
        Paragraph(f"Honorar ukupno: <b>{centi_u_tekst(izv['honorar_ukupno_centi'])} €</b>"
                  + (f" (+ {izv.get('honorar_bez_pravila')} termina bez pravila — upisuje admin)"
                     if izv.get("honorar_bez_pravila") else ""), tekst)
        if izv.get("honorar_ukupno_centi") is not None else Spacer(1, 0),
        Paragraph(f"Generirano: {sada_zagreb().strftime('%d.%m.%Y. %H:%M')}", tekst),
        Spacer(1, 0.4 * cm),
    ]
    if not izv["instrukcije"].empty:
        el += [Paragraph("Instrukcije", h2), tablica(izv["instrukcije"]), Spacer(1, 0.4 * cm)]
    if not izv["grupni"].empty:
        el += [Paragraph("Grupni termini", h2), tablica(izv["grupni"])]
    if izv["instrukcije"].empty and izv["grupni"].empty:
        el.append(Paragraph("U ovom mjesecu nema evidentiranih termina.", tekst))
    doc.build(el)
    return buffer.getvalue()


def load_izvjestaji(sheet) -> pd.DataFrame:
    return _load_opcionalno(sheet, IZVJESTAJI_TAB)


def posalji_izvjestaj_instruktora(sheet, izv: dict) -> str:
    """Upiše (ili osvježi) izvještaj za mjesec. Već potvrđen / isplaćen se ne mijenja."""
    try:
        ws = sheet.worksheet(IZVJESTAJI_TAB)
    except gspread.exceptions.WorksheetNotFound:
        ws = sheet.add_worksheet(title=IZVJESTAJI_TAB, rows=500, cols=len(IZVJESTAJI_HEADERS))
        ws.append_row(IZVJESTAJI_HEADERS)
    headers = ws.row_values(1)
    df = _load_worksheet_df(ws)
    sada = sada_zagreb().strftime("%Y-%m-%d %H:%M")
    polja = {
        "poslano": sada, "broj_instrukcija": izv["broj_instrukcija"], "sati_instrukcija": izv["sati_instrukcija"],
        "broj_grupnih_termina": izv["broj_grupnih_termina"], "status": "Čeka provjeru", "azurirano": sada,
    }
    if izv.get("honorar_ukupno_centi") is not None and "honorar_ukupno" in headers:
        polja["honorar_ukupno"] = izv["honorar_ukupno_centi"] / 100
    if not df.empty:
        postojeci = df[(df["nastavnik"] == izv["nastavnik"]) & (df["mjesec"].astype(str) == izv["mjesec"])]
        if not postojeci.empty:
            r = postojeci.iloc[0]
            if r["status"] in ("Potvrđeno", "Isplaćeno"):
                raise ValueError(f"Izvještaj za {izv['mjesec']} je već {r['status'].lower()} — za izmjene se javite adminu.")
            _azuriraj_polja(ws, int(r["_row"]), polja, headers)
            return r["izvjestaj_id"]
    izv_id = "IZ-" + "".join(random.choices(string.ascii_lowercase + string.digits, k=8))
    _dodaj_red_po_nazivu(ws, dict(polja, izvjestaj_id=izv_id, nastavnik=izv["nastavnik"], mjesec=izv["mjesec"]), headers)
    return izv_id


def azuriraj_izvjestaj(sheet, row_number: int, status: str, napomena: str = "",
                      nacin_isplate: str = "", iznos_isplate=None):
    ws = sheet.worksheet(IZVJESTAJI_TAB)
    headers = ws.row_values(1)
    nedostaju = [h for h in IZVJESTAJI_HEADERS if h not in headers]
    if nedostaju:   # tab napravljen prije 26.9. — dodaj nove stupce
        if ws.col_count < len(headers) + len(nedostaju):
            ws.add_cols(len(headers) + len(nedostaju) - ws.col_count)
        ws.update(range_name=gspread.utils.rowcol_to_a1(1, len(headers) + 1), values=[nedostaju], value_input_option="RAW")
        headers = headers + nedostaju
    sada = sada_zagreb().strftime("%Y-%m-%d %H:%M")
    polja = {"status": status, "napomena_admin": str(napomena or "")[:500], "azurirano": sada}
    if status == "Isplaćeno":
        polja.update({"nacin_isplate": str(nacin_isplate or ""), "datum_isplate": sada[:10],
                      "iznos_isplate": "" if iznos_isplate in (None, "") else float(iznos_isplate)})
    _azuriraj_polja(ws, row_number, polja, headers)


# ============================================================
# MATURA — raspored (tab Raspored_Matura_<sezona>, piše ga admin → 🎓 Raspored Matura) i dolasci
# (26.9.2026.). Dolasci Mature koriste POSTOJEĆE tabove Termini / Dolasci / Gostovanja i funkciju
# spremi_cijeli_termin; grupa_id Matura sata je oznaka kante: "MATURA|Subota|1|A".
# Sve funkcije su čiste (DataFrame → podaci) radi testiranja. v. Claude outputs/CAKI_Matura_Dolasci_Prijedlog.
# ============================================================
MATURA_PREFIKS = "MATURA|"
ROK_PROFESOR_DANA = 14      # profesor smije upisati/ispraviti sat najviše 2 tjedna unatrag (odluka 26.9.2026.)

KRATICE_PREDMETA_MATURA = {
    "hrvatski": "HRV", "matematika": "MAT", "engleski": "ENG", "fizika": "FIZ", "kemija": "KEM",
    "biologija": "BIO", "fizika_medicina": "FIZ-MED", "kemija_medicina": "KEM-MED", "biologija_medicina": "BIO-MED",
}
# Oznake koje se mogu dodijeliti profesoru (⚙️ Postavke → Nastavnici)
OZNAKE_PREDMETA_MATURA = ["MAT-A", "MAT-B", "HRV", "ENG-A", "ENG-B", "FIZ", "KEM", "BIO", "FIZ-MED", "KEM-MED", "BIO-MED"]


def oznaka_predmeta_matura(predmet, razina="") -> str:
    """'matematika' + 'A' -> 'MAT-A'; nepoznat predmet ostaje kakav jest (velikim slovima)."""
    p = str(predmet or "").strip().lower()
    kratica = KRATICE_PREDMETA_MATURA.get(p, p.upper() or "?")
    r = str(razina or "").strip().upper()
    return f"{kratica}-{r}" if r in ("A", "B") else kratica


def naziv_taba_rasporeda_mature(sezona: str = SEZONA) -> str:
    return f"Raspored_Matura_{sezona}"


def load_raspored_matura(sheet, sezona: str = SEZONA) -> pd.DataFrame:
    return _load_opcionalno(sheet, naziv_taba_rasporeda_mature(sezona))


def matura_grupa_id(dan: str, termin, ucionica: str) -> str:
    return f"{MATURA_PREFIKS}{dan}|{int(termin)}|{ucionica}"


def je_matura_grupa(grupa_id) -> bool:
    return str(grupa_id or "").startswith(MATURA_PREFIKS)


def labela_matura_grupe(grupa_id, vrijeme: str = "") -> str:
    """'MATURA|Subota|1|A' -> 'Matura · Subota T1 · Uč. A'. Ostale oznake vraća nepromijenjene."""
    if not je_matura_grupa(grupa_id):
        return grupa_id
    try:
        _p, dan, t, uc = str(grupa_id).split("|")
    except ValueError:
        return grupa_id
    return f"Matura · {dan} T{t}{(' ' + vrijeme) if vrijeme else ''} · Uč. {uc}"


def _je_online(v) -> bool:
    return "online" in str(v or "").lower()


def matura_kante(df_raspored: pd.DataFrame) -> list:
    """Kante (dan × termin × učionica) iz spremljenog rasporeda Mature, poredane po danu i terminu:
    [{grupa_id, dan, termin, vrijeme, ucionica, profesor, predmeti: [oznake], ucenici: [{ucenik_id,
    ime_djeteta, online, predmet}]}]. Retci bez redak_id (kanta samo s profesorom) daju praznu kantu."""
    if df_raspored is None or df_raspored.empty or "dan" not in df_raspored.columns:
        return []
    kante = {}
    for _, r in df_raspored.iterrows():
        dan, uc = str(r.get("dan", "")).strip(), str(r.get("ucionica", "")).strip()
        try:
            t = int(str(r.get("termin", "")).strip())
        except ValueError:
            continue
        if dan not in DANI_U_TJEDNU or not uc:
            continue
        gid = matura_grupa_id(dan, t, uc)
        k = kante.setdefault(gid, {"grupa_id": gid, "dan": dan, "termin": t, "vrijeme": "", "ucionica": uc,
                                    "profesor": "", "predmeti": [], "ucenici": []})
        k["vrijeme"] = k["vrijeme"] or str(r.get("vrijeme", "") or "").strip()
        k["profesor"] = k["profesor"] or str(r.get("profesor", "") or "").strip()
        if str(r.get("redak_id", "") or "").strip() and str(r.get("ucenik_id", "") or "").strip():
            oznaka = oznaka_predmeta_matura(r.get("predmet"), r.get("razina_ispita"))
            if oznaka not in k["predmeti"]:
                k["predmeti"].append(oznaka)
            k["ucenici"].append({"ucenik_id": str(r["ucenik_id"]).strip(), "ime_djeteta": str(r.get("ime_djeteta", "")),
                                 "online": _je_online(r.get("nacin_pracenja")), "predmet": oznaka})
    red_dana = {d: i for i, d in enumerate(DANI_U_TJEDNU)}
    out = sorted(kante.values(), key=lambda k: (red_dana[k["dan"]], k["termin"], k["ucionica"]))
    for k in out:
        k["predmeti"].sort()
        k["ucenici"].sort(key=lambda u: u["ime_djeteta"])
    return out


def grupe_ucenika_upisi(df_rezervacije, ucenik_id: str) -> list:
    """21.10.2026.: grupe Upisa u kojima je učenik (potvrđena ili rezervirana prijava) — [grupa_id].
    Isti posao kao `kante_ucenika` za Maturu: služi za gumb u Moj CAKI koji vidi samo ta grupa."""
    if df_rezervacije is None or getattr(df_rezervacije, "empty", True) \
            or "grupa_id" not in df_rezervacije.columns:
        return []
    out = []
    for _, r in df_rezervacije.iterrows():
        if str(r.get("ucenik_id", "")).strip() != str(ucenik_id).strip():
            continue
        if _cisto(r.get("status")).strip() not in ("Potvrđeno", "Rezervirano"):
            continue
        gid = _cisto(r.get("grupa_id")).strip()
        if gid and gid not in out:
            out.append(gid)
    return out


def kante_ucenika(df_raspored, ucenik_id: str) -> list:
    """21.10.2026.: grupe (kante) u kojima je taj učenik — [(dan, termin, ucionica)].
    Koristi se za ciljanje gumba u Moj CAKI na točno jednu grupu (npr. njezinu WhatsApp grupu)."""
    out = []
    for k in matura_kante(df_raspored):
        if any(str(u["ucenik_id"]) == str(ucenik_id).strip() for u in k["ucenici"]):
            out.append((k["dan"], k["termin"], k["ucionica"]))
    return out


def labela_kante(k: dict, s_profesorom: bool = False) -> str:
    return (f"{k['dan']} T{k['termin']} {k['vrijeme']} · Uč. {k['ucionica']} · "
            f"{' + '.join(k['predmeti']) or '—'} ({len(k['ucenici'])} uč.)"
            + (f" · {k['profesor'] or 'bez profesora'}" if s_profesorom else ""))


def predmeti_nastavnika(df_nastavnici: pd.DataFrame, ime: str) -> list:
    """Predmeti Mature koje profesor predaje (stupac Nastavnici.predmeti, npr. 'MAT-A, MAT-B').
    Prazna lista = nije upisano → profesor vidi sve (da ništa ne pukne prije nego se popuni)."""
    if df_nastavnici is None or df_nastavnici.empty or "predmeti" not in df_nastavnici.columns:
        return []
    red = df_nastavnici[df_nastavnici["ime"] == ime]
    if red.empty:
        return []
    return [p.strip().upper() for p in re.split(r"[,;]", str(red.iloc[0]["predmeti"] or "")) if p.strip()]


# 21.10.2026. (Cakijev zahtjev): profesor smije predavati više PROGRAMA, a ne samo predmeta.
# Stupac Nastavnici.programi (npr. "Matura, Instrukcije"). PRAZNO = radi sve, kao dosad —
# zato se ništa ne mijenja dok Caki ne popuni stupac.
PROGRAMI_NASTAVNIKA = ["Matura", "Instrukcije", "Upisi"]


def programi_nastavnika(df_nastavnici: pd.DataFrame, ime: str) -> list:
    """Programi koje profesor predaje. Prazna lista = sve (ne filtriramo)."""
    if df_nastavnici is None or getattr(df_nastavnici, "empty", True) \
            or "programi" not in df_nastavnici.columns:
        return []
    red = df_nastavnici[df_nastavnici["ime"] == ime]
    if red.empty:
        return []
    nadeno = []
    for dio in re.split(r"[,;]", str(red.iloc[0]["programi"] or "")):
        d = dio.strip().lower()
        for p_ in PROGRAMI_NASTAVNIKA:
            if d and p_.lower().startswith(d[:5]) and p_ not in nadeno:
                nadeno.append(p_)
    return nadeno


def nastavnik_radi_program(df_nastavnici: pd.DataFrame, ime: str, program: str) -> bool:
    """True kad profesor radi taj program (ili kad programi nisu upisani — tada vidi sve)."""
    prog = programi_nastavnika(df_nastavnici, ime)
    return (not prog) or program in prog


ULOGA_ADMIN = "Admin"          # Nastavnici.uloga — Caki i Neira


def je_admin_nastavnik(df_nastavnici: pd.DataFrame, ime: str) -> bool:
    """21.10.2026.: admin (Caki, Neira) u profesorskom portalu vidi pune podatke o upitu
    (ime i prezime učenika), jer ionako sve vidi u admin sučelju. Ostali profesori ne —
    ime i kontakt obitelji dobivaju tek kad im admin dodijeli učenika (odluka 2.10.2026.)."""
    if df_nastavnici is None or getattr(df_nastavnici, "empty", True) \
            or "uloga" not in df_nastavnici.columns:
        return False
    red = df_nastavnici[df_nastavnici["ime"] == ime]
    return not red.empty and _cisto(red.iloc[0]["uloga"]).strip().lower() == ULOGA_ADMIN.lower()


def postavi_ulogu_nastavnika(sheet, row_number: int, je_admin: bool):
    """Admin: označi da je nastavnik ujedno i admin (vidi pune podatke u portalu)."""
    _osiguraj_tab_stupce(sheet, "Nastavnici", ["uloga"])
    ws = sheet.worksheet("Nastavnici")
    headers = ws.row_values(1)
    ws.update_cell(row_number, headers.index("uloga") + 1, ULOGA_ADMIN if je_admin else "")


def postavi_programe_nastavnika(sheet, row_number: int, programi: list):
    """Admin: programi koje nastavnik predaje (stupac 'programi' se doda ako ga nema)."""
    nepoznati = [p_ for p_ in programi if p_ not in PROGRAMI_NASTAVNIKA]
    if nepoznati:
        raise ValueError("Nepoznat program: " + ", ".join(nepoznati))
    _osiguraj_tab_stupce(sheet, "Nastavnici", ["programi"])
    ws = sheet.worksheet("Nastavnici")
    headers = ws.row_values(1)
    ws.update_cell(row_number, headers.index("programi") + 1, ", ".join(programi))


def postavi_predmete_nastavnika(sheet, row_number: int, predmeti: list):
    """Admin: predmeti koje nastavnik predaje (stupac 'predmeti' se doda ako ga nema)."""
    ws = sheet.worksheet("Nastavnici")
    headers = ws.row_values(1)
    if "predmeti" not in headers:
        if ws.col_count < len(headers) + 1:
            ws.add_cols(1)
        ws.update_cell(1, len(headers) + 1, "predmeti")
        headers = headers + ["predmeti"]
    _azuriraj_polja(ws, row_number, {"predmeti": ", ".join(predmeti)}, headers)


def predaje_predmet(predmeti_prof: list, oznaka: str) -> bool:
    """Prazan popis = predaje sve. 'MAT' pokriva MAT-A i MAT-B; 'MAT-A' pokriva samo MAT-A."""
    if not predmeti_prof:
        return True
    o = str(oznaka or "").upper()
    for p in predmeti_prof:
        if o == p or o.split("-")[0] == p:
            return True
    return False


def kante_za_profesora(kante: list, ime: str, predmeti_prof: list):
    """(moje, ostale): moje = kante gdje je upisan kao profesor; ostale = kante NJEGOVIH predmeta
    kod drugih profesora (za "Držim sat umjesto kolege"). Kante drugih predmeta ne vidi."""
    moje = [k for k in kante if k["profesor"] == ime]
    ostale = [k for k in kante if k["profesor"] != ime
              and (any(predaje_predmet(predmeti_prof, o) for o in k["predmeti"])
                   or (not k["predmeti"] and not predmeti_prof))]
    return moje, ostale


def zadnji_datum_dana(dan: str, danas: date) -> date:
    """Najbliži datum <= danas koji pada na zadani dan u tjednu (zadani datum sata)."""
    razlika = (danas.weekday() - DANI_U_TJEDNU.index(dan)) % 7
    return danas - timedelta(days=razlika)


def datum_u_roku(datum: date, danas: date, dana: int = ROK_PROFESOR_DANA) -> bool:
    return danas - timedelta(days=dana) <= datum <= danas


def postojeci_dolasci(df_termini: pd.DataFrame, df_dolasci: pd.DataFrame, grupa_id: str, datum: str) -> dict:
    """{ucenik_id: status} već spremljenog sata (za ispravak), ili {} ako sat još nije zabilježen."""
    if df_termini is None or df_termini.empty or df_dolasci is None or df_dolasci.empty:
        return {}
    t = df_termini[(df_termini["grupa_id"].astype(str) == str(grupa_id))
                   & (df_termini["datum"].astype(str).str[:10] == str(datum)[:10])]
    if t.empty:
        return {}
    tid = str(t.iloc[0]["termin_id"])
    d = df_dolasci[df_dolasci["termin_id"].astype(str) == tid]
    return {str(r["ucenik_id"]): str(r["status"]) for _, r in d.iterrows()}


ZNAK_DOLASKA = {"1": "✅", "0": "❌", "2": "💻"}


def dolasci_matura(df_termini: pd.DataFrame, df_dolasci: pd.DataFrame) -> pd.DataFrame:
    """Svi zapisi dolazaka na Matura satove: grupa_id, datum, ucenik_id, ime_djeteta, status, nastavnik_odrzao."""
    stupci = ["grupa_id", "datum", "ucenik_id", "ime_djeteta", "status", "nastavnik_odrzao"]
    if df_termini is None or df_termini.empty or df_dolasci is None or df_dolasci.empty:
        return pd.DataFrame(columns=stupci)
    d = df_dolasci[df_dolasci["grupa_id"].astype(str).str.startswith(MATURA_PREFIKS)]
    if d.empty:
        return pd.DataFrame(columns=stupci)
    t = df_termini[["termin_id", "datum"] + (["nastavnik_odrzao"] if "nastavnik_odrzao" in df_termini.columns else [])]
    d = d.merge(t, on="termin_id", how="left")
    d["datum"] = d["datum"].astype(str).str[:10]
    d["status"] = d["status"].astype(str)
    if "nastavnik_odrzao" not in d.columns:
        d["nastavnik_odrzao"] = ""
    return d[stupci].reset_index(drop=True)


def tablica_dolazaka_kante(d_matura: pd.DataFrame, kanta: dict) -> pd.DataFrame:
    """Učenik × datum (✅/❌/💻) za jednu kantu + stupac '%' (prisutan ili online / svi zapisi).
    Uključuje učenike iz rasporeda i one koji su bili zapisani (npr. premješteni kasnije)."""
    d = d_matura[d_matura["grupa_id"] == kanta["grupa_id"]] if not d_matura.empty else d_matura
    datumi = sorted(set(d["datum"])) if not d.empty else []
    imena = {u["ucenik_id"]: u["ime_djeteta"] for u in kanta["ucenici"]}
    for _, r in d.iterrows():
        imena.setdefault(str(r["ucenik_id"]), str(r["ime_djeteta"]))
    retci = []
    for uid, ime in sorted(imena.items(), key=lambda x: x[1]):
        du = d[d["ucenik_id"].astype(str) == uid]
        st_po_datumu = dict(zip(du["datum"], du["status"]))
        red = {"Učenik": ime}
        for dt in datumi:
            red[_kratki_datum(dt)] = ZNAK_DOLASKA.get(st_po_datumu.get(dt, ""), "")
        red["%"] = f"{round(100 * du['status'].isin(['1', '2']).sum() / len(du))} %" if len(du) else "—"
        retci.append(red)
    return pd.DataFrame(retci)


def _kratki_datum(iso: str) -> str:
    try:
        return datetime.strptime(str(iso)[:10], "%Y-%m-%d").strftime("%d.%m.")
    except ValueError:
        return str(iso)


def portal_raspored_matura(df_raspored: pd.DataFrame, ucenik_id: str) -> pd.DataFrame:
    """Moj CAKI: tjedni raspored Mature za jednog učenika (bez imena drugih učenika i bez profesora)."""
    retci = []
    for k in matura_kante(df_raspored):
        for u in k["ucenici"]:
            if u["ucenik_id"] == str(ucenik_id):
                retci.append({"Dan": k["dan"], "Vrijeme": k["vrijeme"], "Predmet": u["predmet"],
                              "Učionica": k["ucionica"] + (" (online)" if u["online"] else "")})
    return pd.DataFrame(retci)


def broj_mobitela_za_whatsapp(broj) -> str:
    """'091 234 5678' / '+385 91 234 5678' / '00385912345678' -> '385912345678' (za wa.me link)."""
    b = re.sub(r"\D", "", str(broj or ""))
    if b.startswith("00"):
        b = b[2:]
    if b.startswith("0"):
        b = "385" + b[1:]
    return b if len(b) >= 9 else ""


def whatsapp_link(tekst: str, broj: str = "") -> str:
    """Link koji otvori WhatsApp s pripremljenom porukom. Bez broja: WhatsApp pita kome (grupa,
    zajednica, osoba). S brojem: otvori razgovor s tom osobom. Ništa se ne šalje samo — šalje Caki."""
    from urllib.parse import quote
    return f"https://wa.me/{broj_mobitela_za_whatsapp(broj) if broj else ''}?text={quote(tekst)}"


# ============================================================
# 🆕 30.9.2026. — RUČNO SLANJE MAILA (i WhatsApp poruke) IZ KARTICE UČENIKA
# Tok: admin u kartici odabere program, vrstu i predložak, pregleda tekst i klikne
# "Pošalji" → redak u tabu Mail_dnevnik sa statusom "Za slanje" → Apps Script
# CAKI_mail_rucno.gs (svake minute) pošalje mail s info@ i upiše thread i link.
# Automatskog slanja NEMA: bez klika admina ne odlazi ništa.
# ============================================================

MAIL_DNEVNIK_TAB = "Mail_dnevnik"
MAIL_DNEVNIK_HEADERS = [
    "mail_id", "datum_zahtjeva", "ucenik_id", "ime_djeteta", "program", "vrsta", "predlozak",
    "nacin", "odgovor_na_thread", "prima", "kopija", "predmet", "tijelo",
    "status", "datum_slanja", "gmail_thread_id", "gmail_message_id", "gmail_link", "greska", "poslao",
]
MAIL_PREDLOSCI_TAB = "Mail_predlosci"
MAIL_PREDLOSCI_HEADERS = ["kljuc", "program", "vrsta", "predmet", "tijelo"]
MAIL_VRSTE = ["ponuda", "podsjetnik", "programi/raspored", "promo"]
MAIL_VRSTE_AKTIVNE = ["ponuda", "podsjetnik", "programi/raspored"]   # promo tek uz GDPR privolu
MAIL_PROGRAMI = ["Upisi", "Matura"]                                    # Instrukcije naknadno
MAIL_FAZA_U_NASLOVU = {"ponuda": "ponuda", "podsjetnik": "podsjetnik",
                       "programi/raspored": "programi i raspored", "promo": "novosti"}
MAIL_CC = ["info@cakipoduka.com", "matematika@cakipoduka.com"]
GMAIL_RACUN = "info@cakipoduka.com"
NACIN_NOVI = "novi"
NACIN_ODGOVOR = "odgovor"
THREAD_AUTO = "AUTO"      # Apps Script sam nađe najnoviji razgovor s tim adresama u Gmailu
STATUS_ZA_SLANJE = "Za slanje"
STATUSI_U_TIJEKU = ("Za slanje", "Šalje se…")

# Postojeći predlošci (koristi ih 💶 Financije) — kojem programu i vrsti pripadaju
_VRSTA_POSTOJECIH = {
    "upisi_potvrda": ("Upisi", "ponuda"),
    "matura_potvrda": ("Matura", "ponuda"),
    "instrukcije_obracun": ("Instrukcije", "ponuda"),
}

_POTPIS = "\n\nZa sva pitanja slobodno nam se javite.\n\nSrdačan pozdrav,\nCAKI centar"

# PRIVREMENI tekstovi — admin ih mijenja na ⚙️ Postavke → ✉️ Mail predlošci (bez novog koda)
PRIVREMENI_PREDLOSCI = [
    {"kljuc": "upisi_podsjetnik", "program": "Upisi", "vrsta": "podsjetnik",
     "predmet": "UPISI {skolska_godina}g. - {ime_djeteta} - podsjetnik",
     "tijelo": "Poštovani/a {ime_roditelja},\n\nljubazno podsjećamo da ponuda za {ime_djeteta} još čeka uplatu:\n\n"
               "{link_ponuda}\n\nAko ste već uplatili, zanemarite ovu poruku — uplata će biti vidljiva u "
               "portalu Moj CAKI čim je evidentiramo.\n\n{moj_caki}" + _POTPIS},
    {"kljuc": "upisi_raspored", "program": "Upisi", "vrsta": "programi/raspored",
     "predmet": "UPISI {skolska_godina}g. - {ime_djeteta} - program i raspored",
     "tijelo": "Poštovani/a {ime_roditelja},\n\nšaljemo informacije o programu za {ime_djeteta}:\n\n"
               "{popis_programa}\n\n{odjeljak_termina}\n\n{moj_caki}" + _POTPIS},
    {"kljuc": "matura_podsjetnik", "program": "Matura", "vrsta": "podsjetnik",
     "predmet": "MATURA {skolska_godina}g. - {ime_djeteta} - podsjetnik",
     "tijelo": "Poštovani/a {ime_roditelja},\n\nljubazno podsjećamo da ponuda za pripreme za državnu maturu "
               "({ime_djeteta}) još čeka uplatu:\n\n{link_ponuda}\n\nAko ste već uplatili, zanemarite ovu poruku — "
               "uplata će biti vidljiva u portalu Moj CAKI čim je evidentiramo.\n\n{moj_caki}" + _POTPIS},
    {"kljuc": "matura_raspored", "program": "Matura", "vrsta": "programi/raspored",
     "predmet": "MATURA {skolska_godina}g. - {ime_djeteta} - program i raspored",
     "tijelo": "Poštovani/a {ime_roditelja},\n\nšaljemo informacije o pripremama za državnu maturu za "
               "{ime_djeteta}:\n\n{popis_programa}\n\nRaspored nastave (dan, vrijeme, učionica) vidi se u "
               "portalu Moj CAKI:\n\n{moj_caki}" + _POTPIS},
]

OZNAKE_PREDLOZAKA = {
    "ime_roditelja": "ime roditelja", "ime_djeteta": "ime i prezime djeteta", "sifra": "šifra učenika",
    "program": "Upisi / Matura", "program_veliko": "UPISI / MATURA",
    "skolska_godina": "školska godina iz sezone, npr. 2026.-2027. (u naslov dopiši sam npr. 'g.')",
    "faza": "ponuda / podsjetnik / programi i raspored",
    "moj_caki": "ime, šifra i osobni link na Moj CAKI (dodaje se sam ako ga nema)",
    "popis_programa": "stavke ponude s cijenama", "link_ponuda": "link(ovi) na PDF ponude iz Sola (s ratama i rokovima)",
    "odjeljak_termina": "Upisi: link za odabir termina (ili tekst za online); Matura: prazno",
}


def skolska_godina(sezona: str = "") -> str:
    """'2026/27' → '2026.-2027.' (za naslove, npr. 'MATURA 2026.-2027.g. - Dora Trstenjak')."""
    m = re.match(r"^\s*(\d{4})\s*/\s*(\d{2,4})\s*$", str(sezona or SEZONA))
    if not m:
        return str(sezona or SEZONA)
    g1 = int(m.group(1))
    return f"{g1}.-{g1 + 1}."


def naslov_iz_predloska(predmet_predloska: str, zamjene: dict, program: str, ime_djeteta: str, vrsta: str) -> str:
    """Naslov ručnog maila: iz predloška (s popunjenim oznakama) ili, ako je prazan, "Program, Ime, faza"."""
    p = str(predmet_predloska or "").strip()
    if not p or p.lower() == "nan":
        return naslov_rucnog_maila(program, ime_djeteta, vrsta)
    return re.sub(r"\s{2,}", " ", popuni_mail_pregled(p, zamjene)).strip()


def naslov_rucnog_maila(program: str, ime_djeteta: str, vrsta: str) -> str:
    """Odluka 30.9.2026.: "Program, Ime Prezime djeteta, faza" — bez predmeta u naslovu."""
    faza = MAIL_FAZA_U_NASLOVU.get(vrsta, vrsta)
    return f"{program}, {str(ime_djeteta or '').strip()}, {faza}"


def primatelji_maila(ucenik: dict) -> tuple:
    """(To, Cc): To = dijete + roditelj (bez praznih i duplikata), Cc = info@ i matematika@."""
    to = []
    for kljuc in ("email_djeteta", "email_roditelja"):
        e = str(ucenik.get(kljuc, "") or "").strip()
        if e and e.lower() not in [x.lower() for x in to]:
            to.append(e)
    return to, list(MAIL_CC)


def gmail_link(thread_id: str) -> str:
    """Link koji otvara thread u Gmailu računa info@ (i kad je u pregledniku prijavljeno više računa)."""
    return f"https://mail.google.com/mail/?authuser={GMAIL_RACUN}#all/{thread_id}" if thread_id else ""


def load_mail_predlosci(sheet) -> pd.DataFrame:
    """Svi predlošci; program/vrsta za stare ključeve popunjavaju se sami ako stupci još ne postoje."""
    try:
        df = _load_worksheet_df(sheet.worksheet(MAIL_PREDLOSCI_TAB))
    except gspread.exceptions.WorksheetNotFound:
        return pd.DataFrame(columns=MAIL_PREDLOSCI_HEADERS + ["_row"])
    for h in MAIL_PREDLOSCI_HEADERS:
        if h not in df.columns:
            df[h] = ""
        df[h] = df[h].astype(str).replace("nan", "")
    for i, r in df.iterrows():
        prog, vrsta = _VRSTA_POSTOJECIH.get(r["kljuc"], ("", ""))
        if not r["program"] and prog:
            df.at[i, "program"] = prog
        if not r["vrsta"] and vrsta:
            df.at[i, "vrsta"] = vrsta
    return df


def predlosci_za(df_predlosci: pd.DataFrame, program: str, vrsta: str) -> pd.DataFrame:
    if df_predlosci.empty:
        return df_predlosci
    return df_predlosci[(df_predlosci["program"] == program) & (df_predlosci["vrsta"] == vrsta)]


def osiguraj_mail_predloske(sheet) -> dict:
    """Jednokratno (sigurno ponoviti): tab Mail_predlosci dobiva stupce program i vrsta, stari ključevi
    dobivaju vrstu, a nedostajući PRIVREMENI predlošci se dodaju. Postojeći tekstovi se NE diraju."""
    rez = {"dodani_stupci": [], "dodani_predlosci": [], "popunjena_vrsta": []}
    try:
        ws = sheet.worksheet(MAIL_PREDLOSCI_TAB)
    except gspread.exceptions.WorksheetNotFound:
        ws = sheet.add_worksheet(title=MAIL_PREDLOSCI_TAB, rows=100, cols=len(MAIL_PREDLOSCI_HEADERS))
        ws.append_row(MAIL_PREDLOSCI_HEADERS)
        rez["dodani_stupci"] = list(MAIL_PREDLOSCI_HEADERS)
    headers = ws.row_values(1)
    for h in MAIL_PREDLOSCI_HEADERS:
        if h not in headers:
            ws.update_cell(1, len(headers) + 1, h)
            headers.append(h)
            rez["dodani_stupci"].append(h)
    zapisi = ws.get_all_records()
    for i, r in enumerate(zapisi, start=2):
        prog, vrsta = _VRSTA_POSTOJECIH.get(r.get("kljuc", ""), ("", ""))
        polja = {}
        if prog and not str(r.get("program", "")).strip():
            polja["program"] = prog
        if vrsta and not str(r.get("vrsta", "")).strip():
            polja["vrsta"] = vrsta
        if polja:
            _azuriraj_polja(ws, i, polja, headers)
            rez["popunjena_vrsta"].append(r.get("kljuc", ""))
    postojeci = {str(r.get("kljuc", "")) for r in zapisi}
    for p in PRIVREMENI_PREDLOSCI:
        if p["kljuc"] not in postojeci:
            _dodaj_red_po_nazivu(ws, p, headers)
            rez["dodani_predlosci"].append(p["kljuc"])
    return rez


def spremi_mail_predlozak(sheet, kljuc: str, program: str, vrsta: str, predmet: str, tijelo: str) -> str:
    """Upis ili izmjena predloška po ključu. Vraća 'novi' ili 'izmijenjen'."""
    kljuc = re.sub(r"[^a-z0-9_]", "_", str(kljuc or "").strip().lower())
    if not kljuc:
        raise ValueError("Ključ predloška ne smije biti prazan.")
    if vrsta not in MAIL_VRSTE:
        raise ValueError(f"Nepoznata vrsta '{vrsta}'.")
    if not str(tijelo or "").strip():
        raise ValueError("Tekst predloška ne smije biti prazan.")
    ws = sheet.worksheet(MAIL_PREDLOSCI_TAB)
    headers = ws.row_values(1)
    nedostaju = [h for h in MAIL_PREDLOSCI_HEADERS if h not in headers]
    if nedostaju:
        raise ValueError("Tab Mail_predlosci nema stupce " + ", ".join(nedostaju) +
                         " — klikni prvo '🔧 Pripremi predloške'.")
    polja = {"kljuc": kljuc, "program": program, "vrsta": vrsta, "predmet": predmet, "tijelo": tijelo}
    for i, r in enumerate(ws.get_all_records(), start=2):
        if r.get("kljuc") == kljuc:
            _azuriraj_polja(ws, i, polja, headers)
            return "izmijenjen"
    _dodaj_red_po_nazivu(ws, polja, headers)
    return "novi"


def postavi_tab_mail_dnevnik(sheet) -> bool:
    """Kreira tab Mail_dnevnik ako ne postoji. Vraća True ako je kreiran."""
    if MAIL_DNEVNIK_TAB in [ws.title for ws in sheet.worksheets()]:
        return False
    ws = sheet.add_worksheet(title=MAIL_DNEVNIK_TAB, rows=1000, cols=len(MAIL_DNEVNIK_HEADERS))
    ws.append_row(MAIL_DNEVNIK_HEADERS)
    return True


def load_mail_dnevnik(sheet) -> pd.DataFrame:
    try:
        df = _load_worksheet_df(sheet.worksheet(MAIL_DNEVNIK_TAB))
    except gspread.exceptions.WorksheetNotFound:
        return pd.DataFrame(columns=MAIL_DNEVNIK_HEADERS + ["_row"])
    for h in MAIL_DNEVNIK_HEADERS:
        if h not in df.columns:
            df[h] = ""
        df[h] = df[h].astype(str).replace("nan", "")
    return df


def threadovi_ucenika(df_dnevnik: pd.DataFrame, ucenik_id: str) -> list:
    """Razgovori (threadovi) koje je CRM već poslao ovom učeniku — najnoviji prvi, svaki jednom."""
    if df_dnevnik.empty:
        return []
    df = df_dnevnik[(df_dnevnik["ucenik_id"] == ucenik_id) & (df_dnevnik["status"] == "Poslano")
                    & (df_dnevnik["gmail_thread_id"] != "")]
    df = df.sort_values("datum_slanja", ascending=False)
    out, vidjeni = [], set()
    for _, r in df.iterrows():
        if r["gmail_thread_id"] in vidjeni:
            continue
        vidjeni.add(r["gmail_thread_id"])
        out.append({"thread_id": r["gmail_thread_id"], "predmet": r["predmet"], "datum": r["datum_slanja"],
                    "vrsta": r["vrsta"], "link": r["gmail_link"] or gmail_link(r["gmail_thread_id"])})
    return out


def _datum_kratko(v) -> str:
    d = pd.to_datetime(prikazi_datum(v) or None, errors="coerce")
    return "" if pd.isna(d) else f"{d.day}.{d.month}.{d.year}."


def zamjene_za_rucni_mail(ucenik: dict, df_racuni: pd.DataFrame, program: str,
                          portal_url: str, online: bool = False, vrsta: str = "") -> dict:
    """Vrijednosti za {oznake} u ručnom mailu. link_ponuda/popis_programa dolaze iz poslanih a neplaćenih
    ponuda (status Poslano ili Isteklo) tog programa u Racuni_i_ponude — isti oblik kao automatski mail."""
    uid = str(ucenik.get("ucenik_id", ""))
    ime = str(ucenik.get("ime_djeteta", "") or "")
    z = {
        "ime_roditelja": str(ucenik.get("ime_roditelja", "") or ""),
        "ime_djeteta": ime, "sifra": uid,
        "moj_caki": tekst_moj_caki(ime, uid, portal_url),
        "popis_programa": "", "link_ponuda": "", "odjeljak_termina": "",
        "program": program, "program_veliko": str(program).upper(), "skolska_godina": skolska_godina(),
        "faza": MAIL_FAZA_U_NASLOVU.get(vrsta, vrsta),
    }
    if program == "Upisi":
        if online:
            z["odjeljak_termina"] = ("Budući da pratite nastavu isključivo online, ne trebate birati termin — "
                                     "možete se pridružiti bilo kojem terminu grupe koja vam odgovara.")
        else:
            z["odjeljak_termina"] = (f"Termin nastave birate ovdje (link je personaliziran za {ime}):\n"
                                     f"{str(portal_url).rstrip('/')}/?ucenik_id={uid}\n\n"
                                     f"Rezervaciju termina potvrđujemo mi, a ponudu za plaćanje "
                                     f"šaljemo naknadno (uskoro).")
    if df_racuni is None or df_racuni.empty or "status" not in df_racuni.columns:
        return z
    dok = df_racuni[(df_racuni["ucenik_id"].astype(str) == uid)
                    & (df_racuni.get("program_tip", "").astype(str) == program)
                    & (df_racuni["status"].isin(["Poslano", "Isteklo"]))]
    if dok.empty:
        return z
    grupe = {}
    for _, r in dok.iterrows():
        g = str(r.get("rata_grupa_id", "") or "").strip()
        g = r["dokument_id"] if g in ("", "nan") else g
        grupe.setdefault(g, []).append(r)
    linkovi, popisi = [], []
    for g, retci in grupe.items():
        retci.sort(key=lambda r: float(r.get("rata_broj") or 0) if str(r.get("rata_broj", "")) not in ("", "nan") else 0)
        prvi = retci[0]
        izvorne = parsiraj_stavke(prvi.get("stavke_izvorno_json", "")) or parsiraj_stavke(prvi.get("stavke_snapshot_json", ""))
        if izvorne:
            popisi.append(popis_programa_za_mail(izvorne))
        for r in retci:
            link = str(r.get("link_pdf", "") or "")
            ukupno = str(r.get("rata_ukupno_u_grupi", "") or "")
            if ukupno not in ("", "nan", "0", "1", "1.0") and len(retci) > 1:
                rok = _datum_kratko(r.get("rok_placanja", ""))
                broj = str(r.get("rata_broj", "")).replace(".0", "")
                linkovi.append(f"Rata {broj}/{ukupno.replace('.0', '')} — za uplatu "
                               f"{centi_u_tekst(u_cente(r.get('iznos_ukupno')) or 0)} €"
                               + (f" (rok {rok})" if rok else "") + f":\n{link}")
            else:
                linkovi.append(link)
    z["link_ponuda"] = "\n\n".join(l for l in linkovi if l)
    z["popis_programa"] = "\n".join(p for p in popisi if p)
    return z


def popuni_rucni_mail(tijelo: str, zamjene: dict, vrsta: str = "") -> str:
    """Tekst maila spreman za slanje. Ime, šifra i Moj CAKI uvijek su u mailu (pravilo 27.9.2026.);
    kod ponude i podsjetnika link na ponudu se doda na kraj ako je {link_ponuda} obrisan."""
    t = str(tijelo or "")
    if vrsta in ("ponuda", "podsjetnik") and "{link_ponuda}" not in t and zamjene.get("link_ponuda"):
        t += "\n\nPonuda za uplatu:\n{link_ponuda}"
    if "{moj_caki}" not in t:
        t += "\n\n{moj_caki}"
    t = popuni_mail_pregled(t, zamjene)
    return re.sub(r"\n{3,}", "\n\n", t).strip()


def provjeri_rucni_mail(to: list, predmet: str, tijelo: str, nacin: str, thread: str, vrsta: str = "",
                        ima_ponudu: bool = True) -> list:
    """Popis prepreka slanju (prazan = smije se poslati)."""
    greske = []
    if not to:
        greske.append("Nema email adrese djeteta ni roditelja (upiši je gore i spremi).")
    for e in to:
        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", e):
            greske.append(f"Neispravna email adresa: {e}")
    if nacin == NACIN_NOVI and not str(predmet or "").strip():
        greske.append("Naslov maila je prazan.")
    if nacin == NACIN_NOVI and re.findall(r"\{[a-z_]+\}", str(predmet or "")):
        greske.append("U naslovu su ostale nepopunjene oznake: " +
                      ", ".join(sorted(set(re.findall(r"\{[a-z_]+\}", str(predmet or ""))))))
    if not str(tijelo or "").strip():
        greske.append("Tekst maila je prazan.")
    ostaci = re.findall(r"\{[a-z_]+\}", str(tijelo or ""))
    if ostaci:
        greske.append("U tekstu su ostale nepopunjene oznake: " + ", ".join(sorted(set(ostaci))))
    if nacin == NACIN_ODGOVOR and not str(thread or "").strip():
        greske.append("Odaberi razgovor (thread) na koji se odgovara.")
    if vrsta in ("ponuda", "podsjetnik") and not ima_ponudu:
        greske.append("U mailu nema linka na ponudu — ovaj učenik nema poslanu (neplaćenu) ponudu u 💶 Financije "
                      "za odabrani program. Pošalji ponudu u Solo ili odaberi drugu vrstu maila.")
    return greske


def zatrazi_slanje_maila(sheet, ucenik: dict, program: str, vrsta: str, predlozak: str, nacin: str,
                         thread: str, predmet: str, tijelo: str, poslao: str = "", ima_ponudu: bool = True) -> str:
    """Upisuje zahtjev u Mail_dnevnik (status 'Za slanje'); šalje ga Apps Script u roku ~1 min.
    Zaštita od dvostrukog klika: isti tekst istom učeniku koji još čeka slanje se ne upisuje ponovno."""
    to, cc = primatelji_maila(ucenik)
    greske = provjeri_rucni_mail(to, predmet, tijelo, nacin, thread, vrsta, ima_ponudu)
    if greske:
        raise ValueError(" ".join(greske))
    postavi_tab_mail_dnevnik(sheet)
    ws = sheet.worksheet(MAIL_DNEVNIK_TAB)
    headers = ws.row_values(1)
    uid = str(ucenik.get("ucenik_id", ""))
    for r in ws.get_all_records():
        if (str(r.get("ucenik_id")) == uid and r.get("status") in STATUSI_U_TIJEKU
                and str(r.get("tijelo", "")).strip() == str(tijelo).strip()):
            raise ValueError("Isti mail ovom učeniku već čeka slanje (dvostruki klik?) — pričekaj minutu.")
    mail_id = "M-" + "".join(random.choices(string.ascii_uppercase + string.digits, k=8))
    _dodaj_red_po_nazivu(ws, {
        "mail_id": mail_id, "datum_zahtjeva": sada_zagreb().strftime("%Y-%m-%d %H:%M:%S"),
        "ucenik_id": uid, "ime_djeteta": str(ucenik.get("ime_djeteta", "")), "program": program,
        "vrsta": vrsta, "predlozak": predlozak, "nacin": nacin,
        "odgovor_na_thread": thread if nacin == NACIN_ODGOVOR else "",
        "prima": ", ".join(to), "kopija": ", ".join(cc), "predmet": str(predmet or "").strip(),
        "tijelo": str(tijelo), "status": STATUS_ZA_SLANJE, "poslao": poslao,
    }, headers)
    if vrsta == "ponuda":
        oznaci_ponude_poslane_mailom(sheet, uid, program)
    return mail_id

def oznaci_ponude_poslane_mailom(sheet, ucenik_id: str, program: str) -> int:
    """1.10.2026.: automatski mail nakon Solo ponude je isključen — ponudu roditelju šalje admin ručnim
    mailom (vrsta "ponuda"). Tada se poslane, neplaćene ponude tog učenika i programa (iste one čiji je link
    u mailu) označe mail_poslan = "Da", kao što je prije radio automatski mail. Bez toga ih portal Moj CAKI
    skriva (pravilo za rate: roditelj vidi ponudu tek kad dobije mail). Vraća broj označenih dokumenata."""
    try:
        ws = sheet.worksheet(LEDGER_TAB)
    except Exception:
        return 0
    vrijednosti = ws.get_all_values()
    if not vrijednosti:
        return 0
    h = [str(x).strip() for x in vrijednosti[0]]
    if not all(k in h for k in ("ucenik_id", "program_tip", "status", "mail_poslan")):
        return 0
    i_u, i_p, i_s, i_m = (h.index(k) for k in ("ucenik_id", "program_tip", "status", "mail_poslan"))
    oznaceno = 0
    for broj_retka, r in enumerate(vrijednosti[1:], start=2):
        r = list(r) + [""] * (len(h) - len(r))
        if (str(r[i_u]).strip() == str(ucenik_id) and str(r[i_p]).strip() == program
                and str(r[i_s]).strip() in ("Poslano", "Isteklo") and not str(r[i_m]).strip()):
            _azuriraj_polja(ws, broj_retka, {"mail_poslan": "Da"}, h)
            oznaceno += 1
    return oznaceno


def otkazi_zahtjev_maila(sheet, mail_id: str) -> bool:
    """Zahtjev koji još čeka ('Za slanje') → 'Otkazano'. Već poslani mail se ne može opozvati."""
    ws = sheet.worksheet(MAIL_DNEVNIK_TAB)
    headers = ws.row_values(1)
    for i, r in enumerate(ws.get_all_records(), start=2):
        if r.get("mail_id") == mail_id:
            if r.get("status") != STATUS_ZA_SLANJE:
                return False
            _azuriraj_polja(ws, i, {"status": "Otkazano"}, headers)
            return True
    return False


# ============================================================
# 🆕 1.10.2026. — A) ♻️ VRATI U NACRT  ·  B) DODAJ/UKLONI PREDMET IZRAVNO U NACRTU
# Cilj: ispravak tijekom razgovora s roditeljem bez ponovnog prolaska kroz
# "dodaj komponentu → Potvrdio → Pošalji ponudu".
# ============================================================

STATUSI_ZA_VRACANJE = ("Otkazano", "Obrisano")
OZNAKA_VRACENO = "♻️ Vraćeno iz"

# Šifra iz Solo kataloga → Matura predmet i razina (obrnuto od MATURA_SIFRA_PREDMETA u CAKI_financije.gs)
MATURA_SIFRA_U_PREDMET = {
    "MATURA-HRV": ("hrvatski", ""),
    "MATURA-MAT-A": ("matematika", "A"), "MATURA-MAT-B": ("matematika", "B"),
    "MATURA-ENG-A": ("engleski", "A"), "MATURA-ENG-B": ("engleski", "B"),
    "MATURA-FIZ": ("fizika", ""), "MATURA-FIZ-MED": ("fizika_medicina", ""),
}


def _cisto(v) -> str:
    return "" if v is None or (isinstance(v, float) and math.isnan(v)) or str(v) == "nan" else str(v)


def vec_vraceno(df_racuni: pd.DataFrame, dokument_id: str) -> bool:
    """Je li iz ovog (otkazanog/obrisanog) dokumenta već napravljen novi nacrt?"""
    if df_racuni.empty or "upozorenja" not in df_racuni.columns:
        return False
    return df_racuni["upozorenja"].astype(str).str.contains(f"{OZNAKA_VRACENO} {dokument_id}", regex=False).any()


def dokumenti_za_vracanje(df_racuni: pd.DataFrame) -> pd.DataFrame:
    """Otkazani/obrisani Upisi i Matura dokumenti (po jedan red po grupi rata) koji još nisu vraćeni.
    Instrukcije se NE vraćaju ovako (njihovi termini se pri odbacivanju već vraćaju u obračun)."""
    if df_racuni.empty or "status" not in df_racuni.columns:
        return df_racuni
    df = df_racuni[df_racuni["status"].isin(STATUSI_ZA_VRACANJE)
                   & df_racuni["program_tip"].isin(["Upisi", "Matura"])].copy()
    if df.empty:
        return df
    df["_grupa"] = [(_cisto(g) or d) for g, d in zip(df.get("rata_grupa_id", ""), df["dokument_id"])]
    df = df.drop_duplicates("_grupa")
    return df[[not vec_vraceno(df_racuni, d) for d in df["dokument_id"]]]


def vrati_u_nacrt(sheet, df_racuni: pd.DataFrame, red) -> str:
    """A) ♻️ Otkazani/obrisani dokument (sa svim ratama) → NOVI nacrt s istim stavkama, subjektom,
    načinom uplate i napomenom. Ništa ne ide u Solo; admin ga ispravi i pošalje kao i svaki nacrt.
    Prijave tih predmeta koje su bile Otkazano/Odustao vraćaju se u Potvrdio. Vraća novi dokument_id."""
    red = red.to_dict() if hasattr(red, "to_dict") else dict(red)
    grupa = dokumenti_grupe(df_racuni, pd.Series(red)).copy()
    if not grupa["status"].isin(STATUSI_ZA_VRACANJE).all():
        raise ValueError("Vratiti u nacrt mogu se samo Otkazani ili Obrisani dokumenti (sve rate).")
    if any(vec_vraceno(df_racuni, d) for d in grupa["dokument_id"]):
        raise ValueError("Ovaj dokument je već vraćen u nacrt — pogledaj tab 🟡 Čeka odobrenje.")
    grupa["_k"] = pd.to_numeric(grupa.get("rata_broj", 1), errors="coerce").fillna(1)
    grupa = grupa.sort_values("_k")
    prvi = grupa.iloc[0].to_dict()
    stavke = parsiraj_stavke(_cisto(prvi.get("stavke_izvorno_json")) or prvi.get("stavke_snapshot_json"))
    if not stavke:
        raise ValueError("Dokument nema zapisane stavke — napravi novu ponudu.")
    stavke = preracunaj_stavke(stavke)
    izvori = []
    for v in grupa.get("izvorni_redci", []):
        for s_ in sifre_izvora(_cisto(v)):
            if s_ not in izvori:
                izvori.append(s_)
    stari = ", ".join(grupa["dokument_id"])
    upoz = f"{OZNAKA_VRACENO} {stari}. Provjeri stavke, popust i rate pa pošalji."
    if len(grupa) > 1:
        upoz += f" Prije: NA RATE ({len(grupa)})."

    novi_id = "D-" + "".join(random.choices(string.ascii_lowercase + string.digits, k=12))
    ws = sheet.worksheet(LEDGER_TAB)
    _dodaj_red_po_nazivu(ws, {
        "dokument_id": novi_id, "ucenik_id": _cisto(prvi.get("ucenik_id")), "ime_djeteta": _cisto(prvi.get("ime_djeteta")),
        "program_tip": _cisto(prvi.get("program_tip")), "solo_racun": _cisto(prvi.get("solo_racun")),
        "tip_dokumenta": _cisto(prvi.get("tip_dokumenta")) or "Ponuda", "status": "Nacrt",
        "iznos_ukupno": zbroj_stavki_centi(stavke) / 100,
        "stavke_snapshot_json": json.dumps(stavke, ensure_ascii=False),
        "izvorni_redci": ",".join(izvori), "nacin_uplate": _cisto(prvi.get("nacin_uplate")) or 1,
        "napomena": _cisto(prvi.get("napomena")), "datum_kreiranja": sada_zagreb().strftime("%Y-%m-%d %H:%M:%S"),
        "upozorenja": upoz,
    })
    # Prijave koje su pri otkazivanju označene Otkazano/Odustao → opet Potvrdio
    rids = [s_[2:] for s_ in izvori if s_.startswith("P:")]
    if rids:
        wp = sheet.worksheet("Prijave")
        hp = wp.row_values(1)
        for i, r in enumerate(wp.get_all_records(), start=2):
            if str(r.get("redak_id")) in rids and r.get("status_kontakta") in ("Otkazano", "Odustao"):
                _azuriraj_polja(wp, i, {"status_kontakta": "Potvrdio"}, hp)
    return novi_id


def izdvoji_u_novi_nacrt(sheet, red, stavke: list, indeksi: list, novi_subjekt: str) -> str:
    """8.10.2026. ✂️ Dio stavki nacrta (npr. MAT) premjesti u NOVI nacrt s drugim pravnim subjektom;
    ostale (npr. HRV+ENG) ostaju u ovom nacrtu. Popusti, nazivi i cijene ostaju kakvi jesu.
    Prijave premještenih predmeta ostaju Potvrdio (ne Otkazano!) i dobiju novi subjekt.
    `stavke` = trenutne (i neuspremljene) stavke iz tablice. Vraća novi dokument_id."""
    red = red.to_dict() if hasattr(red, "to_dict") else dict(red)
    if red.get("status") not in ("Nacrt", "Greška"):
        raise ValueError("Izdvajati se može samo iz nacrta.")
    if novi_subjekt not in SOLO_SUBJEKTI:
        raise ValueError("Odaberi pravni subjekt za izdvojenu ponudu.")
    stavke = preracunaj_stavke(stavke)
    indeksi = sorted({int(i) for i in indeksi})
    if not indeksi or any(i < 0 or i >= len(stavke) for i in indeksi):
        raise ValueError("Odaberi barem jednu stavku za izdvajanje.")
    if len(indeksi) == len(stavke):
        raise ValueError("Ne možeš izdvojiti sve stavke — za to samo promijeni pravni subjekt u ovom nacrtu.")
    izdvojene = [st for i, st in enumerate(stavke) if i in indeksi]
    ostaju = [st for i, st in enumerate(stavke) if i not in indeksi]

    izvori = sifre_izvora(_cisto(red.get("izvorni_redci")))
    sele = [str(st.get("izvor", "")) for st in izdvojene if str(st.get("izvor", "")).startswith("P:")]
    sele = [s_ for s_ in sele if s_ in izvori]
    ostaju_izvori = [s_ for s_ in izvori if s_ not in sele]

    ws = sheet.worksheet(LEDGER_TAB)
    headers = ws.row_values(1)
    novi_id = "D-" + "".join(random.choices(string.ascii_lowercase + string.digits, k=12))
    dok = _cisto(red.get("dokument_id"))
    # 1) NOVI nacrt s premještenim stavkama (prvo on — izvori nikad nisu "slobodni" za Assembler)
    _dodaj_red_po_nazivu(ws, {
        "dokument_id": novi_id, "ucenik_id": _cisto(red.get("ucenik_id")), "ime_djeteta": _cisto(red.get("ime_djeteta")),
        "program_tip": _cisto(red.get("program_tip")), "solo_racun": novi_subjekt,
        "tip_dokumenta": _cisto(red.get("tip_dokumenta")) or "Ponuda", "status": "Nacrt",
        "iznos_ukupno": zbroj_stavki_centi(izdvojene) / 100,
        "stavke_snapshot_json": json.dumps(izdvojene, ensure_ascii=False),
        "izvorni_redci": ",".join(sele), "nacin_uplate": _cisto(red.get("nacin_uplate")) or 1,
        "napomena": _cisto(red.get("napomena")), "datum_kreiranja": sada_zagreb().strftime("%Y-%m-%d %H:%M:%S"),
        "upozorenja": f"✂️ Izdvojeno iz nacrta {dok} ({novi_subjekt}). Provjeri i pošalji.",
    }, headers)
    # 2) Ovaj nacrt: ostaju samo preostale stavke i njihovi izvori
    _azuriraj_polja(ws, int(red["_row"]), {
        "stavke_snapshot_json": json.dumps(ostaju, ensure_ascii=False),
        "iznos_ukupno": zbroj_stavki_centi(ostaju) / 100,
        "izvorni_redci": ",".join(ostaju_izvori),
    }, headers)
    # 3) Prijave premještenih predmeta: novi subjekt (status se NE mijenja)
    rids = [s_[2:] for s_ in sele]
    if rids:
        wp = sheet.worksheet("Prijave")
        hp = wp.row_values(1)
        if "solo_racun" in hp:
            for i, r in enumerate(wp.get_all_records(), start=2):
                if str(r.get("redak_id")) in rids:
                    _azuriraj_polja(wp, i, {"solo_racun": novi_subjekt}, hp)
    return novi_id


def sifre_izvora(izvorni_redci: str) -> list:
    return [s_.strip() for s_ in str(izvorni_redci or "").split(",") if s_.strip()]


def stavke_cjenika_za_nacrt(df_cjenik: pd.DataFrame, program: str, subjekt: str = "") -> list:
    """B) Ponuda za "➕ Dodaj iz Cjenika": stavke tog programa (MATURA-… / UPISI-…), samo one koje su u Solu.
    Ako je subjekt odabran, prednost imaju njegove cijene. [{sifra, opis, centi}] po šifri, abecedno po nazivu."""
    if df_cjenik is None or df_cjenik.empty or "sifra" not in df_cjenik.columns:
        return []
    pref = {"Matura": "MATURA-", "Upisi": "UPISI-"}.get(program, "")
    if not pref:
        return []
    df = df_cjenik[df_cjenik["sifra"].astype(str).str.startswith(pref)]
    if "u_solu" in df.columns:
        df = df[df["u_solu"].astype(str) != "Ne"]
    out = {}
    for _, r in df.iterrows():
        sifra = str(r["sifra"])
        centi = u_cente(r.get("cijena"))
        if centi is None:
            continue
        zapis = {"sifra": sifra, "opis": _cisto(r.get("opis")).strip() or sifra, "centi": centi}
        if sifra not in out or (subjekt and r.get("subjekt") == subjekt):
            out[sifra] = zapis
    return sorted(out.values(), key=lambda z: z["opis"].lower())


def dodaj_stavku_u_nacrt(sheet, red: dict, sifra: str, opis: str, centi: int, popust: float = 0) -> str:
    """B) ➕ Predmet/komponenta izravno u nacrt. Za poznate šifre nastaje i redak u Prijave (Potvrdio),
    da predmet postoji i za raspored/dolazke — i odmah je vezan uz OVAJ nacrt, pa ga Assembler ne
    ubacuje u novi. Vraća redak_id nove prijave ili '' (stavka bez prijave, npr. simulacija)."""
    red = red.to_dict() if hasattr(red, "to_dict") else dict(red)
    if red.get("status") not in ("Nacrt", "Greška"):
        raise ValueError("Stavke se mogu dodavati samo u nacrt.")
    program = red.get("program_tip")
    redak_id = ""
    prijava = {}
    if program == "Matura" and sifra in MATURA_SIFRA_U_PREDMET:
        predmet, razina = MATURA_SIFRA_U_PREDMET[sifra]
        prijava = {"program_tip": "Matura", "predmet": predmet, "razina_ispita": razina,
                   "stupanj_skolovanja": "Srednja škola"}
    elif program == "Upisi" and sifra.startswith("UPISI-") and sifra != "UPISI-SIM":
        prijava = {"program_tip": "Upisi", "komponenta": sifra[len("UPISI-"):]}
    if prijava:
        redak_id = "".join(random.choices(string.ascii_lowercase + string.digits, k=12))

    ws = sheet.worksheet(LEDGER_TAB)
    headers = ws.row_values(1)
    stavke = parsiraj_stavke(red.get("stavke_snapshot_json"))
    stavke.append({"sifra": sifra, "opis": opis, "kolicina": 1, "cijena_bazna": centi_u_tekst(centi),
                   "popust_postotak": float(popust or 0), "izvor": f"P:{redak_id}" if redak_id else ""})
    stavke = preracunaj_stavke(stavke)
    izvori = sifre_izvora(_cisto(red.get("izvorni_redci")))
    if redak_id:
        izvori.append(f"P:{redak_id}")
    # PRVO nacrt (izvorni_redci), PA prijava — tako je Assembler nikad ne vidi kao "slobodnu"
    _azuriraj_polja(ws, int(red["_row"]), {
        "stavke_snapshot_json": json.dumps(stavke, ensure_ascii=False),
        "iznos_ukupno": zbroj_stavki_centi(stavke) / 100,
        "izvorni_redci": ",".join(izvori),
    }, headers)
    if redak_id:
        wp = sheet.worksheet("Prijave")
        sada = sada_zagreb().strftime("%Y-%m-%d %H:%M:%S")
        _dodaj_red_po_nazivu(wp, {
            "redak_id": redak_id, "ucenik_id": _cisto(red.get("ucenik_id")), "ime_djeteta": _cisto(red.get("ime_djeteta")),
            "status_kontakta": "Potvrdio", "rani_ispit": "Ne", "timestamp_prijave": sada, "posalji_nakon": sada,
            "sezona": SEZONA, "solo_racun": _cisto(red.get("solo_racun")),
            "napomena": f"➕ dodano izravno u nacrt {red.get('dokument_id')}", **prijava,
        })
    return redak_id


def uklonjeni_izvori(red: dict, nove_stavke: list) -> list:
    """B) Prijave (redak_id) koje su bile u nacrtu, a admin je njihovu stavku obrisao u tablici."""
    red = red.to_dict() if hasattr(red, "to_dict") else dict(red)
    u_nacrtu = [s_[2:] for s_ in sifre_izvora(_cisto(red.get("izvorni_redci"))) if s_.startswith("P:")]
    ostale = {str(s_.get("izvor", ""))[2:] for s_ in nove_stavke if str(s_.get("izvor", "")).startswith("P:")}
    # Samo ako je stavka TOG izvora i prije postojala u nacrtu (stari nacrti nemaju izvor po stavci)
    prije = {str(s_.get("izvor", ""))[2:] for s_ in parsiraj_stavke(red.get("stavke_snapshot_json"))
             if str(s_.get("izvor", "")).startswith("P:")}
    return [r for r in u_nacrtu if r in prije and r not in ostale]


def otkazi_uklonjene_prijave(sheet, redak_ids: list, dokument_id: str) -> int:
    """B) Prijava čiju je stavku admin uklonio iz nacrta → Otkazano (ostaje vezana uz nacrt, pa se ne vraća sama)."""
    if not redak_ids:
        return 0
    wp = sheet.worksheet("Prijave")
    hp = wp.row_values(1)
    n = 0
    for i, r in enumerate(wp.get_all_records(), start=2):
        if str(r.get("redak_id")) in redak_ids and r.get("status_kontakta") not in ("Otkazano", "Odustao"):
            polja = {"status_kontakta": "Otkazano"}
            if "napomena" in hp:
                stara = str(r.get("napomena", "") or "")
                polja["napomena"] = (stara + " | " if stara else "") + f"uklonjeno iz nacrta {dokument_id}"
            _azuriraj_polja(wp, i, polja, hp)
            n += 1
    return n


# ============================================================
# PREDMETI NA KARTICI UČENIKA — "jedna kartica, jedan klik" (2.10.2026.)
# ============================================================
# Stranice Prijave i Učenici su spojene: predmeti se potvrđuju/otkazuju na kartici učenika i
# odabrani se JEDNIM upisom šalju u 💶 Financije (Apps Script sastaviNacrte od toga napravi
# JEDAN nacrt po subjektu). Svaki zapis prvo svježe pročita Sheet — dvostruki klik ne može
# poslati isti predmet dvaput, a predmet koji je već u Financijama više se ne može mijenjati ovdje.
# Kemija / biologija (i medicinske) za Maturu predaju i naplaćuju vanjski profesori:
# bez Solo ponude (0 €), ne smetaju na kartici, a admin im šalje popis učenika.

VANJSKI_PREDMETI = {
    "kemija": "Ivica", "kemija_medicina": "Ivica",
    "biologija": "Mirela", "biologija_medicina": "Mirela",
}
VANJSKI_PROFESORI = ["Ivica", "Mirela"]
STATUSI_PREDMETA = ["Čeka poziv", "Čeka", "Potvrdio", "Otkazano"]
OZNAKE_STATUSA_PREDMETA = {"Čeka poziv": "📞 Čeka poziv", "Čeka": "⏳ Čeka", "Potvrdio": "✅ Potvrdio",
                           "Otkazano": "❌ Otkazao"}
STATUSI_NEAKTIVNI = ["Otkazano", "Odustao"]
_DOK_U_FINANCIJAMA = ["Nacrt", "Odobreno", "Šalje se…", "Greška"]
# 21.10.2026.: odobren dokument čeka da ga Apps Script pošalje u Solo (zna potrajati). Prije je i
# tada pisalo „🟡 Nacrt u Financijama”, pa je izgledalo kao da slanje nije ni pokrenuto.
_DOK_CEKA_SOLO = ["Odobreno", "Šalje se…"]
_DOK_POSLAN = ["Poslano", "Isteklo"]
_DOK_UGASEN = ["Za brisanje", "Obrisano", "Brisanje nije uspjelo", "Otkazano"]


def vanjski_profesor(red) -> str:
    """'Ivica' / 'Mirela' za Matura kemiju/biologiju (i medicinske), inače ''."""
    if str(red.get("program_tip", "") or "").strip() != "Matura":
        return ""
    return VANJSKI_PREDMETI.get(str(red.get("predmet", "") or "").strip(), "")


def je_ceka_poziv(red) -> bool:
    """Redak koji stvarno čeka poziv (vanjski predmeti se ne broje — njih ne zovemo radi ponude).
    20.10.2026.: ni Instrukcije — njih profesori preuzimaju u 📥 Upiti za instrukcije."""
    return (str(red.get("status_kontakta", "")).strip() == "Čeka poziv" and not vanjski_profesor(red)
            and str(red.get("program_tip", "") or "").strip() != "Instrukcije")


def dokumenti_po_retku(df_racuni: pd.DataFrame) -> dict:
    """redak_id Prijave → najnoviji dokument koji ga sadrži: {status, broj_dokumenta, dokument_id}."""
    out = {}
    if df_racuni is None or df_racuni.empty or "izvorni_redci" not in df_racuni.columns:
        return out
    df = df_racuni
    if "datum_kreiranja" in df.columns:
        df = df.assign(_d=df["datum_kreiranja"].astype(str)).sort_values("_d", kind="stable")
    for _, r in df.iterrows():
        for s in str(r.get("izvorni_redci", "") or "").split(","):
            s = s.strip()
            if s.startswith("P:") and len(s) > 2:
                out[s[2:]] = {"status": str(r.get("status", "") or ""), "dokument_id": str(r.get("dokument_id", "")),
                              "broj_dokumenta": str(r.get("broj_dokumenta", "") or "").replace("nan", ""),
                              "mail_poslan": str(r.get("mail_poslan", "") or "").replace("nan", "")}
    return out


def stanje_predmeta(red, dok_po_retku: dict) -> dict:
    """Oznaka i smije li se predmet još mijenjati na kartici.
    kod: neaktivan / vanjski / financije / greska / poslano / placeno / ugasen / gotovina / ide / uredi"""
    status = str(red.get("status_kontakta", "") or "").strip()
    rid = str(red.get("redak_id", "") or "").strip()
    if status in STATUSI_NEAKTIVNI:
        return {"kod": "neaktivan", "oznaka": f"🗄️ {status}", "uredivo": False}
    prof = vanjski_profesor(red)
    if prof:
        return {"kod": "vanjski", "oznaka": f"🧪 {prof} — bez ponude (0 €)", "uredivo": False}
    if str(red.get("program_tip", "") or "").strip() == "Instrukcije" and status not in ("Čeka poziv", "Čeka"):
        # 2.10.2026.: instrukcije nemaju ponudu iz prijave — naplata ide po održanim terminima (📝 Instrukcije)
        return {"kod": "instrukcije", "oznaka": "📝 Instrukcije — naplata po održanim terminima", "uredivo": False}
    dok = dok_po_retku.get(rid) if rid else None
    if dok:
        s, broj = dok["status"], dok["broj_dokumenta"]
        if s == "Greška":
            return {"kod": "greska", "oznaka": "⚠️ Greška slanja — vidi 💶 Financije", "uredivo": False}
        if s in _DOK_CEKA_SOLO:
            return {"kod": "ceka_solo", "oznaka": "⏳ Odobreno — čeka broj ponude iz Sola", "uredivo": False}
        if s in _DOK_U_FINANCIJAMA:
            return {"kod": "financije", "oznaka": "🟡 Nacrt u 💶 Financijama", "uredivo": False}
        if s in _DOK_POSLAN:
            return {"kod": "poslano", "oznaka": "📤 Ponuda poslana" + (f" ({broj})" if broj else "")
                    + (" — rok istekao" if s == "Isteklo" else ""), "uredivo": False}
        if s == "Plaćeno":
            return {"kod": "placeno", "oznaka": "✅ Plaćeno" + (f" ({broj})" if broj else ""), "uredivo": False}
        if s in _DOK_UGASEN:
            # 19.12.2026.: prije je pisalo „novu napravi u Financije (✏️ Ispravi)” — ali ✏️ Ispravi postoji samo
            # za POSLANU ponudu, pa nove ponude nije bilo moguće napraviti (Filip Krznar). Sad: označi i 📤.
            return {"kod": "ugasen", "oznaka": f"🗑️ Ponuda {s.lower()} — označi predmet i klikni 📤 za novu ponudu",
                    "uredivo": False}
    if str(red.get("solo_poslano", "") or "").strip():
        gotovina = "gotovin" in str(red.get("napomena", "") or "").lower()
        return {"kod": "gotovina", "oznaka": "💵 Plaćeno gotovinom" if gotovina else "📤 Ponuda poslana (stari tok)",
                "uredivo": False}
    if status == "Potvrdio" and str(red.get("posalji_nakon", "") or "").strip():
        return {"kod": "ide", "oznaka": "🕓 Ide u 💶 Financije (nacrt za ≤ 5 min)", "uredivo": False}
    if status == "Potvrdio":
        return {"kod": "uredi", "oznaka": "✅ Potvrdio — spremno za ponudu", "uredivo": True}
    return {"kod": "uredi", "oznaka": OZNAKE_STATUSA_PREDMETA.get(status, status or "—"), "uredivo": True}


class _Retci(dict):
    """{redak_id: (broj_retka, dict)} + skup redak_id-eva koji se u Sheetu pojavljuju više puta."""
    def __init__(self):
        super().__init__()
        self.dupli = set()


def _svjeze_prijave(sheet):
    """(ws, headers, {redak_id: (broj_retka, dict)}) — svježe iz Sheeta, jednim čitanjem."""
    ws = sheet.worksheet("Prijave")
    vrijednosti = ws.get_all_values()
    h = [str(x).strip() for x in (vrijednosti[0] if vrijednosti else [])]
    retci = _Retci()
    for i, r in enumerate(vrijednosti[1:], start=2):
        r = list(r) + [""] * (len(h) - len(r))
        d = dict(zip(h, r))
        rid = str(d.get("redak_id", "")).strip()
        if rid:
            if rid in retci:
                retci.dupli.add(rid)   # isti redak_id u dva retka Sheeta → upis bi mogao pasti na krivi redak
            retci[rid] = (i, d)
    return ws, h, retci


def _upisi_prijave(ws, h, izmjene: dict):
    """izmjene = {broj_retka: {stupac: vrijednost}} → JEDAN batch poziv prema Googleu."""
    data = []
    for broj, polja in izmjene.items():
        for naziv, v in polja.items():
            if naziv not in h:
                raise ValueError(f"Stupac '{naziv}' ne postoji u tabu Prijave")
            data.append({"range": gspread.utils.rowcol_to_a1(broj, h.index(naziv) + 1), "values": [[v]]})
    if data:
        ws.batch_update(data, raw=True)
        # Provjera: jesu li vrijednosti STVARNO u Sheetu (inače se gubi tiho — kartica "ništa ne pamti").
        try:
            procitano = ws.batch_get([x["range"] for x in data])
        except Exception:
            procitano = None
        if procitano is not None:
            for x, vr in zip(data, procitano):
                ocekivano = str(x["values"][0][0]).strip()
                dobiveno = str(vr[0][0]).strip() if vr and vr[0] else ""
                if ocekivano != dobiveno:
                    raise ValueError(f"Upis u Google Sheet nije potvrđen (ćelija {x['range']}: očekivano "
                                     f"'{ocekivano}', u Sheetu '{dobiveno}'). Provjeri tab Prijave.")


def spremi_statuse_predmeta(sheet, statusi: dict, subjekt: str = "") -> int:
    """statusi = {redak_id: 'Čeka poziv'|'Čeka'|'Potvrdio'|'Otkazano'}. Mijenja samo predmete koji su
    još uredivi (nisu u Financijama, poslani, vanjski...). 'Potvrdio' ovdje NE šalje u Financije.
    Ako je zadan subjekt, upiše ga potvrđenima (za kasnije 📤 Pošalji sve). Vraća broj izmijenjenih."""
    if subjekt and subjekt not in SOLO_SUBJEKTI:
        raise ValueError("Nepoznat pravni subjekt.")
    ws, h, retci = _svjeze_prijave(sheet)
    dok = dokumenti_po_retku(load_racuni(sheet))
    izmjene = {}
    for rid, novi in statusi.items():
        if novi not in STATUSI_PREDMETA or rid not in retci:
            continue
        if rid in retci.dupli:
            raise ValueError(f"redak_id {rid} postoji u tabu Prijave u više redaka — ispravi duplikat u Sheetu "
                             "(upis bi mogao pasti na krivi redak).")
        broj, red = retci[rid]
        stanje = stanje_predmeta(red, dok)
        if not (stanje["uredivo"] or stanje["kod"] == "ugasen"):   # 19.12.2026.: ugašena ponuda = nema živog dokumenta
            continue
        polja = {}
        if red.get("status_kontakta", "") != novi:
            polja["status_kontakta"] = novi
        if subjekt and novi == "Potvrdio" and "solo_racun" in h and red.get("solo_racun", "") != subjekt:
            polja["solo_racun"] = subjekt
        if polja:
            izmjene[broj] = polja
    _upisi_prijave(ws, h, izmjene)
    return len(izmjene)


def postavi_status_instrukcija(sheet, statusi: dict) -> int:
    """2.11.2026.: status prijave INSTRUKCIJA ({redak_id: 'Čeka poziv'|'Potvrdio'|'Otkazano'…}) — bez ponude,
    bez subjekta. Ostali programi se ovdje ne mijenjaju (za njih je spremi_statuse_predmeta)."""
    ws, h, retci = _svjeze_prijave(sheet)
    izmjene = {}
    for rid, novi in statusi.items():
        if novi not in STATUSI_PREDMETA or rid not in retci:
            continue
        broj, red = retci[rid]
        if str(red.get("program_tip", "") or "").strip() != "Instrukcije":
            continue
        if red.get("status_kontakta", "") != novi:
            izmjene[broj] = {"status_kontakta": novi}
    _upisi_prijave(ws, h, izmjene)
    return len(izmjene)


def posalji_predmete_u_financije(sheet, redak_ids: list, subjekt: str) -> int:
    """📤 Odabrani predmeti → status Potvrdio + solo_racun + posalji_nakon = sada, JEDNIM upisom.
    Apps Script (svakih 5 min) od svih predmeta istog učenika i subjekta napravi JEDAN nacrt."""
    if subjekt not in SOLO_SUBJEKTI:
        raise ValueError("Odaberi pravni subjekt (Solo račun) za ovu ponudu.")
    if not redak_ids:
        raise ValueError("Nijedan predmet nije označen za slanje.")
    ws, h, retci = _svjeze_prijave(sheet)
    dok = dokumenti_po_retku(load_racuni(sheet))
    sada = sada_zagreb().strftime("%Y-%m-%d %H:%M:%S")
    izmjene, preskoceno = {}, []
    for rid in redak_ids:
        if rid not in retci:
            preskoceno.append(rid)
            continue
        if rid in retci.dupli:
            raise ValueError(f"redak_id {rid} postoji u tabu Prijave u više redaka — ispravi duplikat u Sheetu "
                             "(upis bi mogao pasti na krivi redak).")
        broj, red = retci[rid]
        if not stanje_predmeta(red, dok)["uredivo"] or red.get("status_kontakta") == "Otkazano":
            preskoceno.append(rid)
            continue
        if str(red.get("program_tip", "") or "").strip() == "Instrukcije":
            izmjene[broj] = {"status_kontakta": "Potvrdio"}   # 2.10.2026.: samo potvrda, bez nacrta ponude
            continue
        izmjene[broj] = {"status_kontakta": "Potvrdio", "solo_racun": subjekt, "posalji_nakon": sada}
    if not izmjene:
        raise ValueError("Odabrani predmeti su već poslani u Financije (ili otkazani) — osvježi stranicu.")
    _upisi_prijave(ws, h, izmjene)
    return len(izmjene)


def _kratko_ime_predmeta(red) -> str:
    """'matematika A' / 'MAT-DUGI' — za poruke i upozorenja (bez ovisnosti o adminu)."""
    ime = _cisto(red.get("predmet")) or _cisto(red.get("komponenta")) or _cisto(red.get("redak_id"))
    razina = _cisto(red.get("razina_ispita"))
    return f"{ime} {razina}".strip()


def nova_ponuda_iz_ugasene(sheet, redak_ids: list, subjekt: str) -> tuple:
    """19.12.2026. (Filip Krznar): predmet čija je ponuda OBRISANA/OTKAZANA (kod „ugasen”) → NOVI nacrt
    samo s označenim predmetima. Primjer: ponuda MAT+FIZ, učenik se ispiše s fizike, stara ponuda se obriše
    u Solu → nova ponuda samo za MAT, s istom cijenom i popustom kao u staroj.

    Zašto ne preko posalji_nakon (Apps Script sastaviNacrte): taj redak već ima solo_poslano='Da' i
    pripada starom dokumentu, pa ga skripta ne uzima. Zato nacrt pišemo izravno (kao ♻️ Vrati u nacrt),
    ali BEZ predmeta koji nisu označeni — ♻️ Vrati u nacrt vratio bi i fiziku i prepisao joj Otkazano u
    Potvrdio. U Solo se NIŠTA ne šalje: nacrt se pojavi u 💶 Financije → 🟡 Čeka odobrenje.
    Stari dokument dobiva oznaku „♻️ Vraćeno iz …” u novom nacrtu, pa ga ♻️ Vrati u nacrt više ne nudi.
    Vraća (novi_dokument_id, [preskočeni redak_id-evi])."""
    if subjekt not in SOLO_SUBJEKTI:
        raise ValueError("Odaberi pravni subjekt (Solo račun) za ovu ponudu.")
    if not redak_ids:
        raise ValueError("Nijedan predmet nije označen za slanje.")
    ws_p, h, retci = _svjeze_prijave(sheet)
    df_rac = load_racuni(sheet)                       # svježe — dvostruki klik ne smije napraviti dva nacrta
    dok = dokumenti_po_retku(df_rac)
    odabrani, preskoceno = [], []
    for rid in redak_ids:
        if rid not in retci:
            preskoceno.append(rid)
            continue
        if rid in retci.dupli:
            raise ValueError(f"redak_id {rid} postoji u tabu Prijave u više redaka — ispravi duplikat u Sheetu "
                             "(upis bi mogao pasti na krivi redak).")
        broj, red = retci[rid]
        if stanje_predmeta(red, dok)["kod"] != "ugasen" or red.get("status_kontakta") in STATUSI_NEAKTIVNI:
            preskoceno.append(rid)
            continue
        odabrani.append((rid, broj, red))
    if not odabrani:
        raise ValueError("Odabrani predmeti više nemaju obrisanu ponudu (možda je nacrt već napravljen) — "
                         "osvježi stranicu.")
    ucenici = {_cisto(r.get("ucenik_id")) for _, _, r in odabrani}
    programi = {_cisto(r.get("program_tip")) for _, _, r in odabrani}
    if len(ucenici) != 1:
        raise ValueError("Nova ponuda može sadržavati predmete samo jednog učenika.")
    if len(programi) != 1:
        raise ValueError("Maturu i Upise pošalji kao zasebne ponude (označi samo predmete jednog programa).")

    stavke, stari, prvi_dok = [], [], None
    for rid, _, red in odabrani:
        stari_id = dok[rid]["dokument_id"]
        stari_red = df_rac[df_rac["dokument_id"].astype(str) == stari_id]
        if stari_red.empty:
            raise ValueError(f"Ne nalazim staru ponudu {stari_id} u Racuni_i_ponude.")
        grupa = dokumenti_grupe(df_rac, stari_red.iloc[0]).copy()
        grupa["_k"] = pd.to_numeric(grupa.get("rata_broj", 1), errors="coerce").fillna(1)
        prvi = grupa.sort_values("_k").iloc[0].to_dict()
        prvi_dok = prvi_dok or prvi
        for d_ in grupa["dokument_id"].astype(str):
            if d_ not in stari:
                stari.append(d_)
        sve = parsiraj_stavke(_cisto(prvi.get("stavke_izvorno_json")) or prvi.get("stavke_snapshot_json"))
        moje = [s_ for s_ in sve if str(s_.get("izvor", "")) == f"P:{rid}"]
        if not moje:
            raise ValueError(f"U staroj ponudi {prvi.get('broj_dokumenta') or stari_id} nema stavke za "
                             f"{_kratko_ime_predmeta(red)} — napravi ponudu ručno u 💶 Financije.")
        stavke.extend(moje)
    stavke = preracunaj_stavke(stavke)

    novi_id = "D-" + "".join(random.choices(string.ascii_lowercase + string.digits, k=12))
    opis = ", ".join(_kratko_ime_predmeta(r) for _, _, r in odabrani)
    _dodaj_red_po_nazivu(sheet.worksheet(LEDGER_TAB), {
        "dokument_id": novi_id, "ucenik_id": ucenici.pop(), "ime_djeteta": _cisto(prvi_dok.get("ime_djeteta")),
        "program_tip": programi.pop(), "solo_racun": subjekt,
        "tip_dokumenta": _cisto(prvi_dok.get("tip_dokumenta")) or "Ponuda", "status": "Nacrt",
        "iznos_ukupno": zbroj_stavki_centi(stavke) / 100,
        "stavke_snapshot_json": json.dumps(stavke, ensure_ascii=False),
        "izvorni_redci": ",".join(f"P:{rid}" for rid, _, _ in odabrani),
        "nacin_uplate": _cisto(prvi_dok.get("nacin_uplate")) or 1,
        "napomena": _cisto(prvi_dok.get("napomena")), "datum_kreiranja": sada_zagreb().strftime("%Y-%m-%d %H:%M:%S"),
        "upozorenja": f"{OZNAKA_VRACENO} {', '.join(stari)}. Nova ponuda samo za: {opis}. "
                      "Provjeri stavke, popust i rate pa pošalji.",
    })
    izmjene = {}
    for rid, broj, red in odabrani:
        polja = {}
        if red.get("status_kontakta") != "Potvrdio":
            polja["status_kontakta"] = "Potvrdio"
        if "solo_racun" in h and red.get("solo_racun", "") != subjekt:
            polja["solo_racun"] = subjekt
        if polja:
            izmjene[broj] = polja
    if izmjene:
        _upisi_prijave(ws_p, h, izmjene)
    return novi_id, preskoceno


def oznaci_predmete_gotovinom(sheet, redak_ids: list) -> int:
    """💵 Odabrani predmeti plaćeni gotovinom: solo_poslano='Da' (ne ide u ponudu) + zabilješka, jednim upisom."""
    ws, h, retci = _svjeze_prijave(sheet)
    dok = dokumenti_po_retku(load_racuni(sheet))
    oznaka = f"💵 Plaćeno gotovinom (ručno, {sada_zagreb().strftime('%d.%m.%Y.')})"
    izmjene = {}
    for rid in redak_ids:
        if rid in retci and stanje_predmeta(retci[rid][1], dok)["uredivo"]:
            broj, red = retci[rid]
            stara = str(red.get("napomena", "") or "")
            izmjene[broj] = {"solo_poslano": "Da", "napomena": f"{stara} | {oznaka}" if stara else oznaka}
    _upisi_prijave(ws, h, izmjene)
    return len(izmjene)


def kandidati_za_slanje(df_prijave: pd.DataFrame, df_racuni: pd.DataFrame) -> tuple:
    """Za 📤 Pošalji sve: (potvrđeni predmeti spremni za ponudu S odabranim subjektom, broj potvrđenih BEZ subjekta)."""
    if df_prijave is None or df_prijave.empty:
        return pd.DataFrame(), 0
    dok = dokumenti_po_retku(df_racuni)
    maska = df_prijave.apply(lambda r: str(r.get("status_kontakta", "")) == "Potvrdio"
                             and stanje_predmeta(r, dok)["kod"] == "uredi", axis=1)
    spremni = df_prijave[maska]
    if spremni.empty:
        return spremni, 0
    sa_subjektom = spremni["solo_racun"].astype(str).isin(SOLO_SUBJEKTI) if "solo_racun" in spremni.columns \
        else pd.Series(False, index=spremni.index)
    return spremni[sa_subjektom], int((~sa_subjektom).sum())


def posalji_sve_u_financije(sheet) -> tuple:
    """📤 Pošalji sve: svi potvrđeni predmeti s odabranim subjektom idu u Financije jednim upisom.
    Svježe čita Sheet. Vraća (broj učenika, broj predmeta)."""
    df_p = load_prijave(sheet)
    spremni, _ = kandidati_za_slanje(df_p, load_racuni(sheet))
    if spremni.empty:
        return 0, 0
    ws, h, retci = _svjeze_prijave(sheet)
    sada = sada_zagreb().strftime("%Y-%m-%d %H:%M:%S")
    izmjene = {retci[str(r)][0]: {"posalji_nakon": sada} for r in spremni["redak_id"] if str(r) in retci}
    _upisi_prijave(ws, h, izmjene)
    return int(spremni["ucenik_id"].nunique()), len(izmjene)


def popis_za_vanjskog(df_prijave: pd.DataFrame, df_ucenici: pd.DataFrame, profesor: str,
                      samo_novi: bool = True) -> pd.DataFrame:
    """🧪 Popis učenika za Ivicu / Mirelu (oni sami izdaju račune). Bez otkazanih."""
    stupci = ["redak_id", "Ime djeteta", "Šifra", "Predmet", "Način praćenja", "Roditelj", "Mobitel roditelja",
              "Email roditelja", "Email djeteta", "Mobitel djeteta", "Prijava", "Poslano profesoru"]
    if df_prijave is None or df_prijave.empty:
        return pd.DataFrame(columns=stupci)
    p = df_prijave[df_prijave.apply(lambda r: vanjski_profesor(r) == profesor
                                    and str(r.get("status_kontakta", "")) not in STATUSI_NEAKTIVNI, axis=1)]
    if samo_novi and "vanjski_poslano" in p.columns:
        p = p[p["vanjski_poslano"].astype(str).str.strip().replace("nan", "") == ""]
    if p.empty:
        return pd.DataFrame(columns=stupci)
    uc = {str(r["ucenik_id"]): r for _, r in df_ucenici.iterrows()} if df_ucenici is not None and not df_ucenici.empty else {}
    retci = []
    for _, r in p.iterrows():
        u = uc.get(str(r["ucenik_id"]), {})
        g = lambda k: str(u.get(k, "") or "") if len(u) else ""  # noqa: E731
        retci.append({
            "redak_id": r.get("redak_id", ""), "Ime djeteta": g("ime_djeteta") or r.get("ime_djeteta", ""),
            "Šifra": r["ucenik_id"], "Predmet": PREDMETI_MATURA.get(r.get("predmet", ""), r.get("predmet", "")),
            "Način praćenja": r.get("nacin_pracenja", ""), "Roditelj": g("ime_roditelja"),
            "Mobitel roditelja": g("mobitel_roditelja"), "Email roditelja": g("email_roditelja"),
            "Email djeteta": g("email_djeteta"), "Mobitel djeteta": g("mobitel_djeteta"),
            "Prijava": str(r.get("timestamp_prijave", ""))[:10],
            "Poslano profesoru": str(r.get("vanjski_poslano", "") or "").replace("nan", ""),
        })
    return pd.DataFrame(retci, columns=stupci).sort_values("Ime djeteta", key=lambda s: s.str.lower()).reset_index(drop=True)


def tekst_popisa_za_vanjskog(df: pd.DataFrame, profesor: str) -> str:
    """Tekst za kopiranje u mail / WhatsApp profesoru."""
    if df is None or df.empty:
        return ""
    redovi = [f"Pozdrav {profesor}, popis učenika prijavljenih na CAKI Maturu ({len(df)}):", ""]
    for i, r in enumerate(df.itertuples(index=False), start=1):
        d = dict(zip(df.columns, list(r)))
        kontakt = ", ".join(x for x in [d["Roditelj"], d["Mobitel roditelja"], d["Email roditelja"]] if x)
        redovi.append(f"{i}. {d['Ime djeteta']} — {d['Predmet']}"
                      + (f" ({d['Način praćenja']})" if d["Način praćenja"] else "")
                      + (f" — roditelj: {kontakt}" if kontakt else ""))
    return "\n".join(redovi)


def oznaci_vanjske_poslane(sheet, redak_ids: list) -> int:
    """Upiše datum slanja popisa profesoru (stupac vanjski_poslano; doda ga ako ne postoji)."""
    ws, h, retci = _svjeze_prijave(sheet)
    if "vanjski_poslano" not in h:
        if ws.col_count < len(h) + 1:
            ws.add_cols(1)
        ws.update_cell(1, len(h) + 1, "vanjski_poslano")
        h = h + ["vanjski_poslano"]
    danas = sada_zagreb().strftime("%Y-%m-%d")
    izmjene = {retci[r][0]: {"vanjski_poslano": danas} for r in redak_ids if r in retci}
    _upisi_prijave(ws, h, izmjene)
    return len(izmjene)


# ============================================================
# 2.10.2026. (b) — PDV: procjena s poslanim ponudama · oznaka ponude po učeniku · WhatsApp predlošci
# ============================================================

def _godina_roka(v):
    """Godina iz rok_placanja (tekst 'YYYY-MM-DD', 'd.M.yyyy.' ili Sheets serijski broj) ili None."""
    t = prikazi_datum(v).strip()
    m = re.search(r"(20\d{2})", t)
    return int(m.group(1)) if m else None


def ponude_za_pdv(df_racuni: pd.DataFrame, godina: int) -> dict:
    """Po subjektu: poslane a neplaćene ponude (Poslano/Isteklo) koje će — kad se plate — postati računi.
    {subjekt: {"ove_godine": c, "kasnije": c, "nacrti": c, "broj": n}}. Rok u sljedećoj godini → 'kasnije'
    (ne ulazi u limit ove godine). Plaćene se ne broje (račun je već u Solu, tj. u 'Izdano')."""
    out = {}
    if df_racuni is None or df_racuni.empty or "status" not in df_racuni.columns:
        return out
    for _, r in df_racuni.iterrows():
        s = str(r.get("solo_racun", "") or "").strip()
        st_ = str(r.get("status", ""))
        if not s or (st_ not in ("Poslano", "Isteklo", "Nacrt", "Odobreno", "Šalje se…")):
            continue
        if str(r.get("tip_dokumenta", "Ponuda") or "Ponuda") not in ("Ponuda", "nan"):
            continue
        c = u_cente(r.get("iznos_ukupno")) or 0
        d = out.setdefault(s, {"ove_godine": 0, "kasnije": 0, "nacrti": 0, "broj": 0})
        if st_ in ("Poslano", "Isteklo"):
            g = _godina_roka(r.get("rok_placanja", ""))
            if g is not None and g > godina:
                d["kasnije"] += c
            else:
                d["ove_godine"] += c
            d["broj"] += 1
        else:
            d["nacrti"] += c
    return out


OZNAKE_PONUDE_UCENIKA = {"placeno": "✅", "poslano": "📤", "nacrt": "🟡"}


def ponude_po_uceniku(df_racuni: pd.DataFrame) -> dict:
    """ucenik_id → 'poslano' (ima poslanu neplaćenu ponudu) / 'placeno' (sve plaćeno) / 'nacrt' (samo u
    pripremi). Obrisane/otkazane ponude se ne broje. Učenik bez ponude nije u rječniku."""
    out = {}
    if df_racuni is None or df_racuni.empty or "status" not in df_racuni.columns:
        return out
    for uid, g in df_racuni.groupby(df_racuni["ucenik_id"].astype(str)):
        s = set(g["status"].astype(str)) - set(_DOK_UGASEN)
        if s & set(_DOK_POSLAN):
            out[uid] = "poslano"
        elif s and s <= {"Plaćeno"}:
            out[uid] = "placeno"
        elif s & {"Plaćeno"}:
            out[uid] = "placeno" if not (s & set(_DOK_U_FINANCIJAMA)) else "nacrt"
        elif s & set(_DOK_U_FINANCIJAMA):
            out[uid] = "nacrt"
    return out


# --- 📲 WhatsApp predlošci (tab WhatsApp_predlosci; uređuju se u ⚙️ Postavke) ---
WA_PREDLOSCI_TAB = "WhatsApp_predlosci"
WA_PREDLOSCI_HEADERS = ["kljuc", "naziv", "program", "tijelo"]
WA_PROGRAMI = ["Svi", "Upisi", "Matura", "Instrukcije"]
WA_LINK_OZNAKA = "[OVDJE ZALIJEPI LINK"
WA_POCETNI = [
    {"kljuc": "pridruzivanje_grupi", "naziv": "Pridruživanje WhatsApp grupi za nastavu", "program": "Svi",
     "tijelo": "Poštovani/a {ime_roditelja},\n\n{ime_djeteta} je upisan/a u CAKI {program} {skolska_godina}. "
               "Molimo da se pridružite WhatsApp grupi za nastavu — tamo objavljujemo raspored, obavijesti i "
               "promjene termina:\n[OVDJE ZALIJEPI LINK GRUPE]\n\n{moj_caki}\n\nLijep pozdrav,\nCAKI centar"},
    {"kljuc": "pridruzivanje_zajednici", "naziv": "Pridruživanje CAKI WhatsApp zajednici", "program": "Svi",
     "tijelo": "Poštovani/a {ime_roditelja},\n\nPozivamo vas u CAKI WhatsApp zajednicu — sve važne obavijesti "
               "na jednom mjestu:\n[OVDJE ZALIJEPI LINK ZAJEDNICE]\n\nLijep pozdrav,\nCAKI centar"},
]


def load_whatsapp_predlosci(sheet) -> pd.DataFrame:
    try:
        df = _load_worksheet_df(sheet.worksheet(WA_PREDLOSCI_TAB))
    except gspread.exceptions.WorksheetNotFound:
        return pd.DataFrame(columns=WA_PREDLOSCI_HEADERS + ["_row"])
    for h in WA_PREDLOSCI_HEADERS:
        if h not in df.columns:
            df[h] = ""
        df[h] = df[h].astype(str).replace("nan", "")
    return df


def _ws_whatsapp(sheet):
    try:
        return sheet.worksheet(WA_PREDLOSCI_TAB)
    except gspread.exceptions.WorksheetNotFound:
        ws = sheet.add_worksheet(title=WA_PREDLOSCI_TAB, rows=100, cols=len(WA_PREDLOSCI_HEADERS))
        ws.append_row(WA_PREDLOSCI_HEADERS)
        return ws


def osiguraj_whatsapp_predloske(sheet) -> list:
    """Kreira tab (ako ga nema) i doda POČETNE predloške koji nedostaju. Postojeći tekstovi se ne diraju."""
    ws = _ws_whatsapp(sheet)
    headers = ws.row_values(1)
    postojeci = {str(r.get("kljuc", "")) for r in ws.get_all_records()}
    dodani = []
    for p in WA_POCETNI:
        if p["kljuc"] not in postojeci:
            _dodaj_red_po_nazivu(ws, p, headers)
            dodani.append(p["kljuc"])
    return dodani


def spremi_whatsapp_predlozak(sheet, kljuc: str, naziv: str, program: str, tijelo: str) -> str:
    """Upis ili izmjena po ključu → 'novi' / 'izmijenjen'."""
    kljuc = re.sub(r"[^a-z0-9_]", "_", str(kljuc or "").strip().lower()).strip("_")
    if not kljuc:
        raise ValueError("Ključ predloška ne smije biti prazan.")
    if program not in WA_PROGRAMI:
        raise ValueError(f"Nepoznat program '{program}'.")
    if not str(tijelo or "").strip():
        raise ValueError("Tekst poruke ne smije biti prazan.")
    ws = _ws_whatsapp(sheet)
    headers = ws.row_values(1)
    polja = {"kljuc": kljuc, "naziv": str(naziv or kljuc).strip(), "program": program, "tijelo": str(tijelo)}
    for i, r in enumerate(ws.get_all_records(), start=2):
        if r.get("kljuc") == kljuc:
            _azuriraj_polja(ws, i, polja, headers)
            return "izmijenjen"
    _dodaj_red_po_nazivu(ws, polja, headers)
    return "novi"


def whatsapp_predlosci_za(df: pd.DataFrame, program: str) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame(columns=WA_PREDLOSCI_HEADERS)
    return df[df["program"].isin([program, "Svi", ""])]


def popuni_whatsapp(tijelo: str, ucenik: dict, program: str, portal_url: str) -> str:
    """Tekst WhatsApp poruke: iste oznake kao u mailu ({ime_roditelja}, {ime_djeteta}, {sifra}, {moj_caki},
    {program}, {program_veliko}, {skolska_godina})."""
    uid = str(ucenik.get("ucenik_id", ""))
    ime = str(ucenik.get("ime_djeteta", "") or "")
    zamjene = {"ime_roditelja": str(ucenik.get("ime_roditelja", "") or ""), "ime_djeteta": ime, "sifra": uid,
               "moj_caki": tekst_moj_caki(ime, uid, portal_url), "program": program,
               "program_veliko": str(program).upper(), "skolska_godina": skolska_godina()}
    return popuni_mail_pregled(str(tijelo or ""), zamjene).strip()


def provjeri_whatsapp(tekst: str) -> list:
    """Upozorenja prije slanja: nepopunjene oznake ili link koji nije zalijepljen u predložak."""
    upoz = []
    ostaci = sorted(set(re.findall(r"\{[a-z_]+\}", str(tekst or ""))))
    if ostaci:
        upoz.append("Nepopunjene oznake: " + ", ".join(ostaci))
    if WA_LINK_OZNAKA in str(tekst or ""):
        upoz.append("U poruci je još „[OVDJE ZALIJEPI LINK …]” — zalijepi pravi link (najbolje trajno u "
                    "⚙️ Postavke → 📲 WhatsApp predlošci).")
    return upoz


# ============================================================
# 💬 PORUKA IZ PRIJAVNICE ("Vaše pitanje ili poruka za nas.") — 2.10.2026.
# ============================================================
# Matura: onFormSubmit upisuje poruku u Prijave.napomena kao "💬 …" (od 2.10.; stare dopunjava
# ▶ dopuniPorukeIzForme). Upisi: poruka je u tabu "Form responses 1" (Upisi forma piše u CRM Sheet)
# → povezuje se s učenikom po imenu djeteta (+ email roditelja ako ima više istih imena).
FORM_UPISI_TAB = "Form responses 1"
PORUKA_ZNAK = "💬"


def _norm(t) -> str:
    return re.sub(r"\s+", " ", str(t or "")).strip().lower()


def load_form_upisi(sheet) -> pd.DataFrame:
    """Odgovori Upisi forme iz CRM Sheeta (samo čitanje). Prazno ako taba nema."""
    try:
        v = sheet.worksheet(FORM_UPISI_TAB).get_all_values()
    except gspread.exceptions.WorksheetNotFound:
        return pd.DataFrame()
    if not v:
        return pd.DataFrame()
    h = [str(x).strip() for x in v[0]]
    return pd.DataFrame([list(r) + [""] * (len(h) - len(r)) for r in v[1:]], columns=h)


def _stupac_koji_sadrzi(df: pd.DataFrame, *dijelovi) -> str:
    for c in df.columns:
        if all(d in _norm(c) for d in dijelovi):
            return c
    return ""


def poruke_ucenika(df_prijave: pd.DataFrame, df_form: pd.DataFrame, df_ucenici: pd.DataFrame) -> dict:
    """ucenik_id → popis poruka iz prijavnice (bez duplikata, redom kako su stigle)."""
    out = {}

    def dodaj(uid, tekst):
        tekst = str(tekst or "").strip()
        if uid and tekst and tekst not in out.setdefault(uid, []):
            out[uid].append(tekst)

    if df_prijave is not None and not df_prijave.empty and "napomena" in df_prijave.columns:
        for _, r in df_prijave.iterrows():
            for dio in str(r.get("napomena", "") or "").split(" | "):
                dio = dio.strip()
                if dio.startswith(PORUKA_ZNAK):
                    dodaj(str(r["ucenik_id"]), dio[len(PORUKA_ZNAK):].strip())
    if df_form is None or df_form.empty or df_ucenici is None or df_ucenici.empty:
        return out
    c_por = _stupac_koji_sadrzi(df_form, "pitanje ili poruka")
    c_ime = _stupac_koji_sadrzi(df_form, "ime i prezime djeteta")
    c_mail = _stupac_koji_sadrzi(df_form, "e-mail", "roditelja")
    if not c_por or not c_ime:
        return out
    po_imenu = {}
    for _, u in df_ucenici.iterrows():
        po_imenu.setdefault(_norm(u.get("ime_djeteta", "")), []).append(u)
    for _, f in df_form.iterrows():
        poruka = str(f.get(c_por, "") or "").strip()
        if not poruka:
            continue
        kandidati = po_imenu.get(_norm(f.get(c_ime, "")), [])
        if len(kandidati) > 1 and c_mail:
            mail = _norm(f.get(c_mail, ""))
            uz_mail = [u for u in kandidati if _norm(u.get("email_roditelja", "")) == mail]
            kandidati = uz_mail or kandidati
        if len(kandidati) == 1:
            dodaj(str(kandidati[0]["ucenik_id"]), poruka)
    return out


# ============================================================
# ZAUZETOST UČIONICA — Matura + Upisi zajedno (2.10.2026., dorada 2.10. navečer)
# Ista prostorija ima dva naziva: u Rasporedu Mature A/B/C, u Grupama (Upisi) "Učionica 1/2/3".
# Odluka 2.10.2026.: A = Učionica 1 (6), B = Učionica 2 (6), C = Učionica 3 (12); drugih prostorija nema.
# Trajanje: POČETAK + BROJ TERMINA (jednom tjedno, praznici se preskaču) → datum zadnjeg termina.
# Razdoblja se čuvaju u ZASEBNOM tabu Razdoblja_termina (ključ = grupa_id za Upise, "MATURA:MAT" za
# predmet Mature) — tab Grupe se NE mijenja (dodavanje stupaca u Grupe je na Google Sheetu javljalo grešku).
# Neradni dani su u tabu Praznici (uređuje se u 🗓️ Tjedni pregled); dok ga nema, vrijede PRAZNICI_ZADANI.
# Online grupe ne zauzimaju učionicu. Sve funkcije osim čitanja/pisanja Sheeta su čiste (testovi).
# ============================================================
UCIONICE_CENTRA = [("A", "Učionica A", 6), ("B", "Učionica B", 6), ("C", "Učionica C", 12)]
UCIONICE_UPISI_OPCIJE = ["Učionica A", "Učionica B", "Učionica C", "Online"]
GRUPA_ARHIVA = "arhiva"            # Grupe.aktivna = "arhiva": skrivena svima, ne zauzima učionicu
RAZDOBLJA_TAB = "Razdoblja_termina"
STUPCI_RAZDOBLJA = ["kljuc", "datum_od", "broj_termina", "datum_do", "zadnje_azurirano"]
# 6.12.2026.: ZADANI POPIS DATUMA (stupac "datumi", npr. "2027-01-17,2027-01-24,...") — za grupe koje NE
# idu svaki tjedan (PRELOG 2027: dugi i kratki se izmjenjuju po nedjeljama u istim učionicama).
# Kad je popis upisan, on JE raspored grupe: prvi/zadnji termin, broj termina, zauzetost učionica,
# provjera preklapanja i plan za kalendar idu po njemu. Praznici ga NE režu — datum je izabran
# ručno (npr. 30.5.2027. Dan državnosti radi se po Cakijevoj odluci 6.12.2026.).
# Stupac se dodaje na DESNI kraj postojećeg taba, pa stari zapis (A–E) ostaje netaknut.
STUPAC_DATUMI_RAZDOBLJA = "datumi"
STARI_RAZDOBLJA_TAB = "Razdoblja_programa"     # prva verzija (samo 'MATURA' od–do) — čita se kao rezerva

# Prijedlog izmjeničnih nedjelja za PRELOG 2027 (Cakijev navod i odluka 6.12.2026.): dugi 12 dolazaka od
# 17.1., kratki 9 dolazaka od 7.3., nikad ista nedjelja, svi do 13.6. Uskrs 28.3. se preskače, 30.5. se radi.
# Od 17.1. do 13.6. ima 22 nedjelje − Uskrs = 21 = 12 + 9, dakle NEMA rezervne nedjelje.
# Ovo je samo PRIJEDLOG za gumb u adminu — stvarni raspored je ono što se spremi u stupac "datumi".
PRIJEDLOG_PRELOG_2027 = {
    "PRELOG-DUGI": ["2027-01-17", "2027-01-24", "2027-01-31", "2027-02-07", "2027-02-14", "2027-02-21",
                    "2027-02-28", "2027-03-14", "2027-04-04", "2027-05-02", "2027-05-23", "2027-06-13"],
    "PRELOG-KRATKI": ["2027-03-07", "2027-03-21", "2027-04-11", "2027-04-18", "2027-04-25", "2027-05-09",
                      "2027-05-16", "2027-05-30", "2027-06-06"],
}
PRAZNICI_TAB = "Praznici"
STUPCI_PRAZNIKA = ["datum", "naziv"]
TRAJANJE_BEZ_KRAJA_MIN = 90        # "17:00" bez završetka → pretpostavi 90 min
MATURA_KLJUC = "MATURA:"           # + osnovni predmet, npr. "MATURA:MAT", "MATURA:FIZ-MED"

# Državni praznici RH 2026./27. (Uskrs 28.3.2027.). Školski odmori NISU ovdje — dodaju se u tab Praznici
# ako tada nema nastave.
PRAZNICI_ZADANI = [
    ("2026-11-01", "Svi sveti"), ("2026-11-18", "Dan sjećanja"), ("2026-12-25", "Božić"),
    ("2026-12-26", "Sveti Stjepan"), ("2027-01-01", "Nova godina"), ("2027-01-06", "Sveta tri kralja"),
    ("2027-03-28", "Uskrs"), ("2027-03-29", "Uskršnji ponedjeljak"), ("2027-05-01", "Praznik rada"),
    ("2027-05-27", "Tijelovo"), ("2027-05-30", "Dan državnosti"), ("2027-06-22", "Dan antifašističke borbe"),
    ("2027-08-05", "Dan pobjede"), ("2027-08-15", "Velika Gospa"),
]

# Zadani broj termina (jednom tjedno) — prijedlog kod unosa, uvijek se može promijeniti.
# Upisi: MAT-DUGI 18 (odluka 2.10.2026.); ostali = sati programa / 2. Matura: MAT 26, FIZ 25 (odluka 2.10.2026.).
ZADANI_BROJ_TERMINA = {"MAT-DUGI": 18, "MAT-KRATKI": 10, "PRELOG-DUGI": 23, "PRELOG-KRATKI": 17, "HR": 5, "ENG": 5,
                       "MATURA:MAT": 26, "MATURA:FIZ": 25}


def oznaka_ucionice(tekst) -> str:
    """'Učionica 1 (6)' / 'A' / 'Uč. A' / 'U1' -> 'A'; 'Online' ili nepoznato -> ''."""
    t = str(tekst or "").strip().lower()
    if not t or "online" in t:
        return ""
    if t in ("a", "b", "c"):
        return t.upper()
    m = re.search(r"(?:u[čc]ionica|u[čc]\.?|^u)\s*([abc123])\b", t)
    if not m:
        return ""
    z = m.group(1)
    return {"1": "A", "2": "B", "3": "C"}.get(z, z.upper())


def kapacitet_ucionice_centra(oznaka: str) -> int:
    return {o: k for o, _n, k in UCIONICE_CENTRA}.get(oznaka, 0)


def naziv_ucionice_centra(oznaka: str) -> str:
    """'A' -> 'Učionica A (6)'. Admin i profesori — naziv S kapacitetom (17.10.2026.)."""
    for o, n, k in UCIONICE_CENTRA:
        if o == oznaka:
            return f"{n} ({k})"
    return oznaka or "Online"


def naziv_ucionice_javno(oznaka: str) -> str:
    """'A' -> 'Učionica A'. Za roditelje/učenike (Moj CAKI) — BEZ kapaciteta (17.10.2026.):
    kapacitet se namjerno ne pokazuje, roditelj vidi samo broj slobodnih mjesta."""
    for o, n, _k in UCIONICE_CENTRA:
        if o == oznaka:
            return n
    return oznaka or "Online"


def ucionica_javno(tekst) -> str:
    """Sirova vrijednost iz Grupe.ucionica -> naziv bez kapaciteta. Prepoznaje i stare zapise
    ('Učionica 3 (12)' -> 'Učionica C'), pa migracija Sheeta nije potrebna (17.10.2026.)."""
    return naziv_ucionice_javno(oznaka_ucionice(tekst))


def opcija_ucionice_upisi(oznaka: str) -> str:
    """'A' -> 'Učionica A' (vrijednost koju pišemo u Grupe.ucionica); '' -> 'Online'.
    17.10.2026.: u Sheet se više ne upisuje kapacitet u tekstu — on živi u stupcu Grupe.kapacitet."""
    for o, n, _k in UCIONICE_CENTRA:
        if o == oznaka:
            return n
    return "Online"


def vrijeme_u_minute(tekst):
    """'15:00-16:30' / '15.00 – 16.30' -> (900, 990); '17:00' -> (1020, 1110); neispravno -> None."""
    nadjeno = re.findall(r"(\d{1,2})[:.](\d{2})", str(tekst or ""))
    if not nadjeno:
        return None
    minute = [int(h) * 60 + int(m) for h, m in nadjeno if int(h) < 24 and int(m) < 60]
    if not minute:
        return None
    od = minute[0]
    do = minute[1] if len(minute) > 1 and minute[1] > od else od + TRAJANJE_BEZ_KRAJA_MIN
    return od, do


def je_ispravno_vrijeme(tekst) -> bool:
    """Za unos termina: traži se početak I kraj (npr. 15:00-16:30)."""
    return len(re.findall(r"(\d{1,2})[:.](\d{2})", str(tekst or ""))) >= 2 and vrijeme_u_minute(tekst) is not None


def lijepo_vrijeme(tekst) -> str:
    v = vrijeme_u_minute(tekst)
    if not v:
        return str(tekst or "").strip()
    return f"{v[0] // 60:02d}:{v[0] % 60:02d}–{v[1] // 60:02d}:{v[1] % 60:02d}"


def vremena_se_preklapaju(a, b) -> bool:
    return bool(a and b and a[0] < b[1] and b[0] < a[1])


def u_datum(v):
    """'2026-10-31' / '31.10.2026.' / date -> date; prazno/neispravno -> None (= bez ograničenja)."""
    try:
        if pd.isna(v):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    t = str(v or "").strip().rstrip(".")
    if not t or t.lower() in ("nan", "none", "nat"):
        return None
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d. %m. %Y", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(t, fmt).date()
        except ValueError:
            pass
    return None


def u_broj(v) -> int:
    try:
        return max(int(float(str(v).strip().replace(",", "."))), 0)
    except (TypeError, ValueError):
        return 0


def razdoblja_se_preklapaju(od1, do1, od2, do2) -> bool:
    """Prazan datum = otvoreno (od početka / do kraja sezone)."""
    od1, do1, od2, do2 = u_datum(od1), u_datum(do1), u_datum(od2), u_datum(do2)
    if do1 and od2 and do1 < od2:
        return False
    if do2 and od1 and do2 < od1:
        return False
    return True


def ponedjeljak_tjedna(d: date) -> date:
    return d - timedelta(days=d.weekday())


def datumi_termina(datum_od, dan: str, broj: int, praznici=None) -> tuple:
    """(datumi održavanja, preskočeni praznici): `broj` termina jednom tjedno na dan `dan`, od prvog takvog
    dana >= datum_od; dan koji je u `praznici` ({date: naziv}) se preskače i termin se pomiče na kraj."""
    od = u_datum(datum_od)
    broj = u_broj(broj)
    if not od or broj <= 0 or dan not in DANI_U_TJEDNU:
        return [], []
    praznici = praznici or {}
    d = od + timedelta(days=(DANI_U_TJEDNU.index(dan) - od.weekday()) % 7)
    datumi, preskoceni = [], []
    while len(datumi) < broj and len(preskoceni) < 60:
        if d in praznici:
            preskoceni.append((d, praznici[d]))
        else:
            datumi.append(d)
        d += timedelta(days=7)
    return datumi, preskoceni


def datumi_iz_teksta(tekst) -> tuple:
    """'2027-01-17, 17.01.2027., ...' / lista datuma -> sortirana tuple jedinstvenih datuma; () = nema popisa.
    Neispravni dijelovi se tiho preskaču (Sheet može vratiti i prazne ćelije)."""
    if tekst is None:
        return ()
    if isinstance(tekst, (list, tuple, set, frozenset)):
        dijelovi = list(tekst)
    else:
        try:
            if pd.isna(tekst):
                return ()
        except (TypeError, ValueError):
            pass
        dijelovi = re.split(r"[,;\s]+", str(tekst))
    return tuple(sorted({d for d in (u_datum(x) for x in dijelovi) if d}))


def tekst_datuma(datumi) -> str:
    """tuple datuma -> '2027-01-17,2027-01-24' (format za Sheet; ISO da se ne miješa s decimalnim zarezom)."""
    return ",".join(d.isoformat() for d in datumi_iz_teksta(datumi))


def razdoblje_iz_zapisa(zapis, dan: str, praznici=None) -> tuple:
    """zapis = {"od", "broj", "do"[, "datumi"]} -> (od, do) za grupu koja je na dan `dan`.
    Zadani popis datuma (6.12.2026.) ima prednost: (prvi, zadnji) datum s popisa.
    Inače, ako su upisani početak i broj termina, kraj = datum zadnjeg termina (praznici preskočeni)."""
    if not zapis:
        return None, None
    datumi = datumi_iz_teksta(zapis.get("datumi"))
    if datumi:
        return datumi[0], datumi[-1]
    od, broj = u_datum(zapis.get("od")), u_broj(zapis.get("broj"))
    if od and broj:
        datumi, _ = datumi_termina(od, dan, broj, praznici)
        if datumi:
            return datumi[0], datumi[-1]
    return od, u_datum(zapis.get("do"))


def blok_aktivan_u_tjednu(blok: dict, ponedjeljak: date) -> bool:
    datumi = datumi_iz_teksta(blok.get("datumi"))
    if datumi:
        return any(ponedjeljak <= d <= ponedjeljak + timedelta(days=6) for d in datumi)
    return razdoblja_se_preklapaju(blok.get("datum_od"), blok.get("datum_do"), ponedjeljak, ponedjeljak + timedelta(days=6))


def blok_aktivan_na_datum(blok: dict, d: date) -> bool:
    """Održava li se termin tog datuma. Grupa sa zadanim popisom datuma (izmjenične nedjelje) samo na
    datume s popisa — tjedan između je slobodan; ostale po razdoblju od–do."""
    datumi = datumi_iz_teksta(blok.get("datumi"))
    if datumi:
        return u_datum(d) in datumi
    return razdoblja_se_preklapaju(blok.get("datum_od"), blok.get("datum_do"), d, d)


def razdoblja_blokova_se_preklapaju(a: dict, b: dict) -> bool:
    """Dijele li dva termina barem jedan datum. Ako obje grupe imaju zadani popis datuma, gleda se presjek
    popisa (PRELOG dugi i kratki u istoj učionici se NE sukobljavaju jer nikad nisu iste nedjelje);
    ako ga ima jedna, gleda se pada li koji njezin datum u razdoblje druge; inače staro pravilo od–do."""
    da, db = datumi_iz_teksta(a.get("datumi")), datumi_iz_teksta(b.get("datumi"))
    if da and db:
        return bool(set(da) & set(db))
    if da or db:
        popis, drugi = (da, b) if da else (db, a)
        return any(razdoblja_se_preklapaju(d, d, drugi.get("datum_od"), drugi.get("datum_do")) for d in popis)
    return razdoblja_se_preklapaju(a.get("datum_od"), a.get("datum_do"), b.get("datum_od"), b.get("datum_do"))


def tekst_razdoblja(od, do, broj=0) -> str:
    od, do = u_datum(od), u_datum(do)
    if not od and not do:
        return "cijela sezona"
    f = lambda x: x.strftime("%d.%m.%Y.")  # noqa: E731
    return f"{f(od) if od else '…'} – {f(do) if do else '…'}" + (f" ({broj} termina)" if broj else "")


# --- čitanje / pisanje razdoblja i praznika ---

def _osiguraj_tab(sheet, naziv: str, stupci: list):
    """Tab s točno ovim zaglavljem (stvori ga ako ne postoji). Ne dodaje stupce postojećem tabu."""
    try:
        return sheet.worksheet(naziv)
    except gspread.exceptions.WorksheetNotFound:
        ws = sheet.add_worksheet(title=naziv, rows=300, cols=max(len(stupci), 8))
        ws.update(range_name="A1", values=[stupci], value_input_option="RAW")
        return ws


def ucitaj_razdoblja(sheet) -> dict:
    """{kljuc: {"od": date|None, "broj": int, "do": date|None}} — kljuc = grupa_id ili 'MATURA:MAT'.
    Iz stare verzije (Razdoblja_programa) čita 'MATURA' kao rezervu za sve predmete Mature."""
    out = {}
    stari = _load_opcionalno(sheet, STARI_RAZDOBLJA_TAB)
    if stari is not None and not stari.empty and "program" in stari.columns:
        for _, r in stari.iterrows():
            p = str(r.get("program", "")).strip().upper()
            if p:
                out[p] = {"od": u_datum(r.get("datum_od")), "broj": 0, "do": u_datum(r.get("datum_do"))}
    df = _load_opcionalno(sheet, RAZDOBLJA_TAB)
    if df is not None and not df.empty and "kljuc" in df.columns:
        for _, r in df.iterrows():
            k = str(r.get("kljuc", "")).strip()
            if k:
                out[k] = {"od": u_datum(r.get("datum_od")), "broj": u_broj(r.get("broj_termina")),
                          "do": u_datum(r.get("datum_do")),
                          "datumi": datumi_iz_teksta(r.get(STUPAC_DATUMI_RAZDOBLJA))}
    return out


def spremi_datume_razdoblja(sheet, kljuc: str, datumi) -> tuple:
    """6.12.2026.: spremi ZADANI POPIS DATUMA grupe (izmjenične nedjelje). Prazan popis = briše popis i grupa
    se vraća na "prvi termin + broj termina". Uz popis se u A–E upišu i prvi datum / broj / zadnji datum,
    da i tko ne zna za stupac "datumi" vidi ispravan raspon. Vrati spremljene datume."""
    popis = datumi_iz_teksta(datumi)
    kljuc = str(kljuc).strip()
    if popis:
        spremi_razdoblje(sheet, kljuc, popis[0], len(popis), popis[-1])
    _osiguraj_tab(sheet, RAZDOBLJA_TAB, STUPCI_RAZDOBLJA)
    _osiguraj_tab_stupce(sheet, RAZDOBLJA_TAB, STUPCI_RAZDOBLJA + [STUPAC_DATUMI_RAZDOBLJA])
    ws = sheet.worksheet(RAZDOBLJA_TAB)
    kljucevi = [str(k).strip() for k in ws.col_values(1)]
    if kljuc not in kljucevi[1:]:
        return popis            # nema retka i nema popisa — nema se što brisati
    red = kljucevi.index(kljuc) + 1
    stupac = ws.row_values(1).index(STUPAC_DATUMI_RAZDOBLJA) + 1
    ws.update(range_name=gspread.utils.rowcol_to_a1(red, stupac), values=[[tekst_datuma(popis)]],
              value_input_option="RAW")
    return popis


def spremi_razdoblje(sheet, kljuc: str, datum_od, broj_termina=0, datum_do=None) -> None:
    """Upiše/ažurira jedan redak u Razdoblja_termina (tab se stvori ako ne postoji)."""
    ws = _osiguraj_tab(sheet, RAZDOBLJA_TAB, STUPCI_RAZDOBLJA)
    kljuc = str(kljuc).strip()
    od, do = u_datum(datum_od), u_datum(datum_do)
    vrijednosti = [kljuc, od.isoformat() if od else "", u_broj(broj_termina) or "", do.isoformat() if do else "",
                   sada_zagreb().strftime("%Y-%m-%d %H:%M:%S")]
    kljucevi = [str(k).strip() for k in ws.col_values(1)]
    red = kljucevi.index(kljuc) + 1 if kljuc in kljucevi[1:] else max(len(kljucevi), 1) + 1
    if getattr(ws, "row_count", red) < red:
        ws.add_rows(red - ws.row_count + 50)
    ws.update(range_name=f"A{red}", values=[vrijednosti], value_input_option="RAW")


def ucitaj_praznike(sheet) -> dict:
    """{date: naziv} iz taba Praznici; ako taba nema → PRAZNICI_ZADANI."""
    df = _load_opcionalno(sheet, PRAZNICI_TAB)
    if df is None or "datum" not in getattr(df, "columns", []):
        return {u_datum(d): n for d, n in PRAZNICI_ZADANI}
    out = {}
    for _, r in df.iterrows():
        d = u_datum(r.get("datum"))
        if d:
            out[d] = str(r.get("naziv", "") or "").strip() or "praznik"
    return out


def spremi_praznike(sheet, praznici: dict) -> int:
    """Prepiše cijeli tab Praznici (jednim zapisom; višak starih redaka se isprazni)."""
    ws = _osiguraj_tab(sheet, PRAZNICI_TAB, STUPCI_PRAZNIKA)
    stari = len(ws.col_values(1))
    retci = [[d.isoformat(), n] for d, n in sorted(praznici.items())]
    vrijednosti = [STUPCI_PRAZNIKA] + retci + [["", ""]] * max(0, stari - len(retci) - 1)
    if getattr(ws, "row_count", len(vrijednosti)) < len(vrijednosti):
        ws.add_rows(len(vrijednosti) - ws.row_count + 50)
    ws.update(range_name="A1", values=vrijednosti, value_input_option="RAW")
    return len(retci)


# --- blokovi zauzetosti i preklapanja ---

def kljuc_predmeta_mature(oznaka: str) -> str:
    """'MAT-A' -> 'MATURA:MAT', 'FIZ-MED' -> 'MATURA:FIZ-MED' (razina A/B se ne razlikuje)."""
    o = str(oznaka or "").strip().upper()
    if o.endswith("-A") or o.endswith("-B"):
        o = o[:-2]
    return MATURA_KLJUC + o


def razdoblje_grupe_upisa(g, razdoblja: dict, praznici=None) -> tuple:
    """(od, do, broj) grupe Upisa: iz Razdoblja_termina (po grupa_id), inače iz stupaca Grupe (ako postoje)."""
    gid = str(g.get("grupa_id", "")).strip()
    zapis = (razdoblja or {}).get(gid) or {"od": g.get("datum_od"), "broj": 0, "do": g.get("datum_do")}
    od, do = razdoblje_iz_zapisa(zapis, str(g.get("dan", "")).strip(), praznici)
    datumi = datumi_iz_teksta(zapis.get("datumi"))
    return od, do, (len(datumi) if datumi else u_broj(zapis.get("broj")))


def datumi_grupe_upisa(grupa_id, razdoblja: dict) -> tuple:
    """Zadani popis datuma grupe (6.12.2026.); () = grupa ide svaki tjedan po razdoblju."""
    return datumi_iz_teksta(((razdoblja or {}).get(str(grupa_id or "").strip()) or {}).get("datumi"))


def razdoblje_kante_mature(kanta: dict, razdoblja: dict, praznici=None) -> tuple:
    """(od, do) kante Mature: po predmetima u kanti (najraniji početak, najkasniji kraj);
    predmet bez upisanog razdoblja → rezerva 'MATURA' → cijela sezona."""
    razdoblja = razdoblja or {}
    rasponi = []
    for o in kanta.get("predmeti") or [""]:
        zapis = razdoblja.get(kljuc_predmeta_mature(o)) if o else None
        zapis = zapis or razdoblja.get("MATURA")
        rasponi.append(razdoblje_iz_zapisa(zapis, kanta["dan"], praznici) if zapis else (None, None))
    ods, dos = [r[0] for r in rasponi], [r[1] for r in rasponi]
    return (None if None in ods else min(ods)), (None if None in dos else max(dos))


def blokovi_zauzetosti(df_grupe, df_raspored_matura=None, razdoblja: dict | None = None, praznici=None,
                       df_najam=None) -> list:
    """Svi termini koji zauzimaju učionicu: grupe Upisa (osim arhiviranih i online) + kante Mature
    + termini najma (18.10.2026.: suradnici na modelu najma, npr. Slađana — razdoblje im je samo
    taj jedan datum, pa provjera preklapanja i tjedni pregled rade bez nove logike).
    [{izvor 'UPISI'/'MATURA', id, dan, vrijeme, minute (od, do), ucionica 'A'/'B'/'C', kapacitet,
      oznaka, profesor, datum_od, datum_do, broj_termina, broj_ucenika}]"""
    razdoblja = razdoblja or {}
    out = []
    if df_grupe is not None and not getattr(df_grupe, "empty", True):
        for _, g in df_grupe.iterrows():
            if str(g.get("aktivna", "")).strip().lower() == GRUPA_ARHIVA:
                continue
            uc = oznaka_ucionice(g.get("ucionica"))
            if not uc:
                continue
            od, do, broj = razdoblje_grupe_upisa(g, razdoblja, praznici)
            out.append({"izvor": "UPISI", "id": str(g.get("grupa_id", "")), "dan": str(g.get("dan", "")).strip(),
                        "vrijeme": lijepo_vrijeme(g.get("vrijeme")), "minute": vrijeme_u_minute(g.get("vrijeme")),
                        "ucionica": uc, "kapacitet": kapacitet_ucionice_centra(uc),
                        "oznaka": str(g.get("program", "")).strip(),
                        "profesor": str(g.get("redovni_nastavnik", "") or "").strip(),
                        "datum_od": od, "datum_do": do, "broj_termina": broj, "broj_ucenika": None,
                        "datumi": datumi_grupe_upisa(g.get("grupa_id"), razdoblja)})
    for k in matura_kante(df_raspored_matura):
        uc = oznaka_ucionice(k["ucionica"])
        if not uc:
            continue
        od, do = razdoblje_kante_mature(k, razdoblja, praznici)
        out.append({"izvor": "MATURA", "id": k["grupa_id"], "dan": k["dan"], "vrijeme": lijepo_vrijeme(k["vrijeme"]),
                    "minute": vrijeme_u_minute(k["vrijeme"]), "ucionica": uc, "kapacitet": kapacitet_ucionice_centra(uc),
                    "oznaka": " + ".join(k["predmeti"]) or "MATURA", "profesor": k["profesor"],
                    "datum_od": od, "datum_do": do, "broj_termina": 0, "broj_ucenika": len(k["ucenici"])})
    for n in najam_termini(df_najam):
        if n["ucionica"]:
            out.append(blok_iz_najma(n))
    return out


def sukobi_bloka(blok: dict, blokovi: list) -> list:
    """Blokovi koji su u ISTOJ učionici, ISTI dan, vrijeme se preklapa i razdoblje se preklapa."""
    out = []
    for b in blokovi:
        if (b["izvor"], b["id"]) == (blok.get("izvor"), blok.get("id")):
            continue
        if b["dan"] != blok.get("dan") or b["ucionica"] != blok.get("ucionica"):
            continue
        if not vremena_se_preklapaju(b["minute"], blok.get("minute")):
            continue
        if not razdoblja_blokova_se_preklapaju(b, blok):
            continue
        out.append(b)
    return out


def svi_sukobi(blokovi: list) -> list:
    """[(blok1, blok2), ...] — svaki par jednom."""
    out, vidjeno = [], set()
    for b in blokovi:
        for d in sukobi_bloka(b, blokovi):
            par = tuple(sorted([(b["izvor"], b["id"]), (d["izvor"], d["id"])]))
            if par not in vidjeno:
                vidjeno.add(par)
                out.append((b, d))
    return out


def opis_bloka(b: dict, javno: bool = False) -> str:
    """Admin: '15:00–16:30 MATURA BIO (6) · Mirela'. Javno (portal profesora): '15:00–16:30 ZAUZETO – MATURA'."""
    if javno:
        return f"{b['vrijeme']} ZAUZETO – {b['izvor']}"
    return (f"{b['vrijeme']} {b['izvor']} {b['oznaka']} ({b['kapacitet']})"
            + (f" · {b['profesor']}" if b["profesor"] else ""))


def tekst_sukoba(b: dict) -> str:
    return (f"{naziv_ucionice_centra(b['ucionica'])} je {b['dan'].lower()} {b['vrijeme']} zauzeta: "
            f"{b['izvor']} {b['oznaka']}" + (f" · {b['profesor']}" if b["profesor"] else "")
            + f" ({tekst_razdoblja(b['datum_od'], b['datum_do'])})")


def tjedna_mreza(blokovi: list, ponedjeljak: date | None = None) -> dict:
    """{ucionica: {dan: [blokovi po vremenu]}} za tjedan koji počinje 'ponedjeljak' (None = svi blokovi)."""
    mreza = {o: {d: [] for d in DANI_U_TJEDNU} for o, _n, _k in UCIONICE_CENTRA}
    for b in blokovi:
        if b["ucionica"] not in mreza or b["dan"] not in DANI_U_TJEDNU:
            continue
        if ponedjeljak and not blok_aktivan_na_datum(b, ponedjeljak + timedelta(days=DANI_U_TJEDNU.index(b["dan"]))):
            continue
        mreza[b["ucionica"]][b["dan"]].append(b)
    for po_danu in mreza.values():
        for lista in po_danu.values():
            lista.sort(key=lambda x: ((x["minute"] or (9999, 0))[0], x["izvor"]))
    return mreza


def html_tjedne_mreze(blokovi: list, ponedjeljak: date | None = None, javno: bool = False, praznici=None) -> str:
    """HTML tablica: stupci = dani (pon–ned, s datumima ako je zadan tjedan), retci = učionice;
    sukobi crveno obrubljeni; na praznik se termini ne održavaju (stupac je siv, piše 🎄 naziv)."""
    import html
    praznici = praznici or {}
    mreza = tjedna_mreza(blokovi, ponedjeljak)
    aktivni = [b for po in mreza.values() for lista in po.values() for b in lista]
    u_sukobu = {(b["izvor"], b["id"]) for par in svi_sukobi(aktivni) for b in par}
    boje = {"MATURA": "#dbeafe", "UPISI": "#dcfce7"}
    kratko = {"Ponedjeljak": "Pon", "Utorak": "Uto", "Srijeda": "Sri", "Četvrtak": "Čet", "Petak": "Pet",
              "Subota": "Sub", "Nedjelja": "Ned"}
    datum_dana = {d: (ponedjeljak + timedelta(days=i)) if ponedjeljak else None for i, d in enumerate(DANI_U_TJEDNU)}
    praznik_dana = {d: praznici.get(dt) for d, dt in datum_dana.items() if dt and dt in praznici}
    th = "padding:4px;border:1px solid #ccc;background:#f3f4f6;color:#111;font-size:0.8rem"
    zaglavlje = []
    for d in DANI_U_TJEDNU:
        dt = datum_dana[d]
        tekst = kratko[d] + (f" {dt:%d.%m.}" if dt else "")
        if d in praznik_dana:
            tekst += f"<br>🎄 {html.escape(praznik_dana[d])}"
        zaglavlje.append(f"<th style='{th}'>{tekst}</th>")
    redovi = ["<div style='overflow-x:auto'><table style='border-collapse:collapse;width:100%;table-layout:fixed'>",
              f"<tr><th style='{th};width:90px'>Učionica</th>{''.join(zaglavlje)}</tr>"]
    for o, n, k in UCIONICE_CENTRA:
        celije = []
        for d in DANI_U_TJEDNU:
            if d in praznik_dana:
                celije.append("<td style='vertical-align:top;border:1px solid #ccc;padding:2px;background:#e5e7eb;"
                              "color:#555;font-size:0.72rem'>praznik — nema nastave</td>")
                continue
            kartice = []
            for b in mreza[o][d]:
                sukob = (b["izvor"], b["id"]) in u_sukobu and not javno
                tekst = html.escape(opis_bloka(b, javno))
                kartice.append(f"<div style='background:{'#f3f4f6' if javno else boje[b['izvor']]};"
                               f"border:{'2px solid #dc2626' if sukob else '1px solid #bbb'};border-radius:4px;"
                               f"padding:2px 4px;margin:2px 0;font-size:0.72rem;line-height:1.25;color:#111'>"
                               f"{'⛔ ' if sukob else ''}{tekst}</div>")
            celije.append(f"<td style='vertical-align:top;border:1px solid #ccc;padding:2px'>{''.join(kartice)}</td>")
        redovi.append(f"<tr><td style='{th};font-weight:600'>{html.escape(n)}<br>{o} ({k})</td>{''.join(celije)}</tr>")
    redovi.append("</table></div>")
    return "".join(redovi)


def blok_iz_unosa_grupe(grupa_id, dan, vrijeme, ucionica, program="", profesor="", datum_od=None, broj_termina=0,
                        praznici=None, datumi=None) -> dict:
    """Blok za provjeru PRIJE spremanja nove/izmijenjene grupe Upisa (kraj se računa iz broja termina).
    `datumi` = zadani popis datuma grupe (6.12.2026.) — tada vrijedi popis, ne početak + broj."""
    uc = oznaka_ucionice(ucionica)
    popis = datumi_iz_teksta(datumi)
    od, do = razdoblje_iz_zapisa({"od": datum_od, "broj": broj_termina, "datumi": popis}, dan, praznici)
    return {"izvor": "UPISI", "id": str(grupa_id or "__nova__"), "dan": dan, "vrijeme": lijepo_vrijeme(vrijeme),
            "minute": vrijeme_u_minute(vrijeme), "ucionica": uc, "kapacitet": kapacitet_ucionice_centra(uc),
            "oznaka": program, "profesor": profesor, "datum_od": od, "datum_do": do,
            "broj_termina": len(popis) if popis else u_broj(broj_termina), "broj_ucenika": None, "datumi": popis}


def provjeri_grupu_upisa(blok: dict, blokovi: list) -> list:
    """Popis tekstova sukoba ([] = smije se spremiti). Online grupa nikad nema sukob."""
    if not blok.get("ucionica"):
        return []
    return [tekst_sukoba(b) for b in sukobi_bloka(blok, blokovi)]


# ============================================================
# 🧩 BLOKOVI TERMINA (17.10.2026.) — višepredmetni termin, npr. PRELOG
# Jedan termin grupe (npr. 12:00-15:15) dijeli se na blokove po 90 min; svaki blok ima SVOJ
# predmet i SVOG profesora, i razlikuje se od datuma do datuma (Cakijev navod 17.10.2026.:
# "17.1. PRELOG dugi 12:00-15:15 — 2 bloka po 90min, prvi BIO, drugi KEM").
# Grupa ostaje JEDNA jedinica rezervacije (jedan kapacitet, jedna učionica, vrijeme = cijeli
# raspon), pa zauzetost učionica i Moj CAKI rade bez izmjena — raspored UNUTAR termina je ovdje.
# Odluke i otvorena pitanja: "Claude outputs/BRIEF_PRELOG_blokovi_2026-10-17-0922.md".
# ============================================================
BLOKOVI_TAB = "Blokovi_termina"
BLOKOVI_HEADERS = ["blok_id", "grupa_id", "datum", "blok", "vrijeme", "predmet", "nastavnik",
                   "event_id", "azurirano"]
BLOK_TRAJANJE_MIN = 90        # jedan blok = 90 min = 2 školska sata
BLOK_PAUZA_MIN = 15           # pauza između blokova (12:00-13:30 · pauza · 13:45-15:15)

# Kvote u blokovima od 90 min po predmetu (Cakijev navod 17.10.2026., razdoblje 17.1.–31.5.).
# Zbroj je JEDNAK ZADANI_BROJ_TERMINA za taj program: DUGI 7+9+7=23, KRATKI 5+7+5=17 —
# dakle "broj termina" za te programe broji BLOKOVE, ne datume (v. brief §2).
PRELOG_PREDMETI = ["BIO", "FIZ", "KEM"]
KVOTE_BLOKOVA = {"PRELOG-DUGI": {"BIO": 7, "FIZ": 9, "KEM": 7},
                 "PRELOG-KRATKI": {"BIO": 5, "FIZ": 7, "KEM": 5}}


def program_ima_blokove(program) -> bool:
    """Vodi li se raspored tog programa po blokovima (višepredmetni program)."""
    return str(program or "").strip().upper() in KVOTE_BLOKOVA


def kvote_programa(program) -> dict:
    """{predmet: broj blokova} za program; {} ako program nije višepredmetni."""
    return dict(KVOTE_BLOKOVA.get(str(program or "").strip().upper(), {}))


def _hhmm(minuta) -> str:
    return f"{int(minuta) // 60:02d}:{int(minuta) % 60:02d}"


def vremena_blokova(vrijeme, broj_blokova: int = 0, pauza: int = BLOK_PAUZA_MIN) -> list:
    """Raspon termina → vremena pojedinih blokova. '12:00-15:15' → ['12:00-13:30', '13:45-15:15'].
    Broj blokova se izračuna sam iz trajanja ako nije zadan. [] = vrijeme nije ispravno."""
    minute = vrijeme_u_minute(vrijeme)
    if not minute:
        return []
    od, do = minute
    ukupno = do - od
    if ukupno <= 0:
        return []
    n = int(broj_blokova or 0)
    if n <= 0:
        n = max(1, round((ukupno + pauza) / (BLOK_TRAJANJE_MIN + pauza)))
    trajanje = (ukupno - pauza * (n - 1)) / n
    if trajanje <= 0:
        return []
    out = []
    for i in range(n):
        a = od + i * (trajanje + pauza)
        out.append(f"{_hhmm(round(a))}-{_hhmm(round(a + trajanje))}")
    return out


def postavi_tab_blokova(sheet) -> bool:
    """⚙️ Jednokratno (sigurno je ponoviti): tab Blokovi_termina. True = nešto je stvoreno/dodano."""
    return _osiguraj_tab_stupce(sheet, BLOKOVI_TAB, BLOKOVI_HEADERS)


def load_blokovi(sheet) -> pd.DataFrame:
    return _load_opcionalno(sheet, BLOKOVI_TAB)


def _blok_iz_retka(r) -> dict:
    return {"blok_id": str(r.get("blok_id", "") or ""), "grupa_id": str(r.get("grupa_id", "") or ""),
            "datum": _datum(r.get("datum")), "blok": int(u_broj(r.get("blok")) or 1),
            "vrijeme": lijepo_vrijeme(r.get("vrijeme")),
            "predmet": str(r.get("predmet", "") or "").strip().upper(),
            "nastavnik": str(r.get("nastavnik", "") or "").strip(),
            "event_id": str(r.get("event_id", "") or "")}


def blokovi_grupe(df_blokovi, grupa_id, datum=None) -> list:
    """Blokovi jedne grupe, sortirani po datumu pa rednom broju bloka (datum = samo taj dan)."""
    if df_blokovi is None or getattr(df_blokovi, "empty", True) or "grupa_id" not in df_blokovi.columns:
        return []
    d = _datum(datum) if datum else None
    out = [_blok_iz_retka(r) for _, r in df_blokovi.iterrows()
           if str(r.get("grupa_id", "")) == str(grupa_id)]
    if d:
        out = [b for b in out if b["datum"] == d]
    # grupa je treći kriterij: kad profesor drži isti blok u dvije učionice (nedjeljni PRELOG,
    # velika + mala paralelno), redoslijed ne smije ovisiti o poretku redaka u Sheetu.
    out.sort(key=lambda b: (b["datum"] or date.min, b["blok"], b["grupa_id"]))
    return out


def blokovi_nastavnika(df_blokovi, nastavnik: str, datum=None) -> list:
    """Blokovi koje drži zadani profesor — za '⭐ Moje grupe' i karticu 🏠 Danas."""
    if df_blokovi is None or getattr(df_blokovi, "empty", True) or "nastavnik" not in df_blokovi.columns:
        return []
    d = _datum(datum) if datum else None
    out = [_blok_iz_retka(r) for _, r in df_blokovi.iterrows()
           if str(r.get("nastavnik", "") or "").strip() == str(nastavnik).strip() and str(nastavnik).strip()]
    if d:
        out = [b for b in out if b["datum"] == d]
    # grupa je treći kriterij: kad profesor drži isti blok u dvije učionice (nedjeljni PRELOG,
    # velika + mala paralelno), redoslijed ne smije ovisiti o poretku redaka u Sheetu.
    out.sort(key=lambda b: (b["datum"] or date.min, b["blok"], b["grupa_id"]))
    return out


def grupe_nastavnika_s_blokom(df_blokovi, nastavnik: str, datum=None) -> set:
    """grupa_id-evi u kojima profesor drži barem jedan blok (širi filter '⭐ Moje grupe':
    grupa je 'moja' ako sam redovni nastavnik ILI držim blok u njoj)."""
    return {b["grupa_id"] for b in blokovi_nastavnika(df_blokovi, nastavnik, datum)}


def stanje_kvota(df_blokovi, grupa_id, program) -> dict:
    """{predmet: {'kvota', 'rasporedjeno', 'preuzeto', 'ostalo'}} — koliko je blokova po predmetu
    planirano (rasporedjeno) i koliko ih ima profesora (preuzeto). Predmet izvan kvote se također
    prikaže (kvota 0), da se greška u planiranju vidi, a ne sakrije."""
    kvote = kvote_programa(program)
    blokovi = blokovi_grupe(df_blokovi, grupa_id)
    out = {}
    for predmet in list(kvote) + [b["predmet"] for b in blokovi if b["predmet"] and b["predmet"] not in kvote]:
        if predmet in out:
            continue
        svoji = [b for b in blokovi if b["predmet"] == predmet]
        out[predmet] = {"kvota": int(kvote.get(predmet, 0)), "rasporedjeno": len(svoji),
                        "preuzeto": sum(1 for b in svoji if b["nastavnik"]),
                        "ostalo": int(kvote.get(predmet, 0)) - len(svoji)}
    return out


def slobodni_blokovi(df_blokovi, predmeti=None, od_datuma=None) -> list:
    """Blokovi koje je admin OTVORIO (imaju predmet) ali još nemaju profesora — to profesor vidi
    u portalu i preuzima. `predmeti` filtrira po predmetima profesora (prazno/None = vidi sve,
    isto pravilo kao `predmeti_nastavnika`). `od_datuma` izbacuje prošle datume."""
    if df_blokovi is None or getattr(df_blokovi, "empty", True) or "predmet" not in df_blokovi.columns:
        return []
    dopusteni = {str(x).strip().upper() for x in (predmeti or []) if str(x).strip()}
    od = _datum(od_datuma) if od_datuma else None
    out = []
    for _, r in df_blokovi.iterrows():
        b = _blok_iz_retka(r)
        if b["nastavnik"] or not b["predmet"] or not b["datum"]:
            continue
        if od and b["datum"] < od:
            continue
        if dopusteni and b["predmet"] not in dopusteni:
            continue
        out.append(b)
    out.sort(key=lambda b: (b["datum"], b["blok"], b["grupa_id"]))
    return out


# ============================================================
# 📅 PLAN ZA GOOGLE KALENDAR (18.10.2026.) — jedan zapis po ZAUZETOJ UČIONICI i terminu
# CRM izračuna plan OVDJE i zapiše ga u tab Kalendar_plan; Apps Script ga samo prepiše u kalendar
# "Administracija CAKI centar". Tako se logika razdoblja/praznika/blokova ne duplicira u .gs,
# a Caki u Sheetu vidi što ide u kalendar prije nego ode (v. brief §11).
# Imena učenika se NIKAD ne upisuju (odluka O6).
# ============================================================
KALENDAR_PLAN_TAB = "Kalendar_plan"
KALENDAR_PLAN_HEADERS = ["kljuc", "datum", "vrijeme", "ucionica", "naslov", "opis", "event_id",
                         "azurirano"]
PLAN_TJEDANA = 8          # koliko tjedana unaprijed plan pokriva kad granice nisu zadane


def _tjedni_datumi(od, do, dan_indeks: int) -> list:
    """Datumi između `od` i `do` (uključivo) koji padaju na taj dan tjedna (0 = ponedjeljak)."""
    if not od or not do or do < od:
        return []
    out, d = [], od + timedelta(days=(dan_indeks - od.weekday()) % 7)
    while d <= do:
        out.append(d)
        d += timedelta(days=7)
    return out


def plan_kalendara(df_grupe, df_raspored_matura=None, df_blokovi=None, df_instrukcije=None,
                   razdoblja=None, praznici=None, od=None, do=None, df_najam=None,
                   otkazani=None) -> list:
    """[{kljuc, datum, vrijeme, ucionica, naslov, opis}] — što treba stajati u kalendaru centra.

    Jedan zapis = jedna ZAUZETA UČIONICA u jednom terminu (Cakijev zahtjev 18.10.2026.: 3 zapisa
    u terminu znače da su sve učionice pune, 2 da je jedna slobodna za instrukcije). Kod
    višepredmetnih termina (PRELOG) ide jedan zapis PO BLOKU, pa se iz kalendara vidi i koji je
    predmet kada.

    `kljuc` je stabilan (izvor|id|datum|blok) — Apps Script po njemu zna koji event pripada kojem
    zapisu, pa ponovni push ažurira isti event i ne stvara duplikate."""
    praznici = praznici or {}
    od = _datum(od) or sada_zagreb().date()
    do = _datum(do) or (od + timedelta(days=7 * PLAN_TJEDANA))
    out = []
    for b in blokovi_zauzetosti(df_grupe, df_raspored_matura, razdoblja, praznici, df_najam):
        if not b["ucionica"] or b["dan"] not in DANI_U_TJEDNU:
            continue                      # online termin ne zauzima prostoriju
        # datumi_termina_grupe izbacuje praznike I otkazane datume (otkazani s nadoknadom
        # produže seriju za tjedan, oni bez nadoknade samo otpadnu) — v. odluka 18.10.2026.
        for d in datumi_termina_grupe(b, praznici, otkazani, od, do):
            if d < od or d > do:
                continue
            if b["izvor"] == "NAJAM":
                out.append({"kljuc": f"NAJAM|{b['id']}|{d.isoformat()}|0", "datum": d,
                            "vrijeme": b["vrijeme"], "ucionica": b["ucionica"],
                            "naslov": f"Najam — {b['profesor'] or 'suradnik'} — uč. {b['ucionica']}",
                            "opis": ""})
                continue
            blokovi_dana = [x for x in blokovi_grupe(df_blokovi, b["id"], d) if x["predmet"]] \
                if b["izvor"] == "UPISI" else []
            if blokovi_dana:
                for bl in blokovi_dana:
                    out.append({"kljuc": f"{b['izvor']}|{b['id']}|{d.isoformat()}|{bl['blok']}",
                                "datum": d, "vrijeme": bl["vrijeme"], "ucionica": b["ucionica"],
                                "naslov": f"{b['oznaka']} {bl['predmet']} — uč. {b['ucionica']}",
                                "opis": bl["nastavnik"]})
            else:
                out.append({"kljuc": f"{b['izvor']}|{b['id']}|{d.isoformat()}|0",
                            "datum": d, "vrijeme": b["vrijeme"], "ucionica": b["ucionica"],
                            "naslov": f"{b['oznaka']} — uč. {b['ucionica']}",
                            "opis": b["profesor"]})
    # Instrukcije zauzimaju učionicu, ali tab ne zna KOJU (brief O12). Online se preskaču jer ne
    # zauzimaju prostoriju; otkazani termini također.
    if df_instrukcije is not None and not getattr(df_instrukcije, "empty", True) \
            and "datum" in getattr(df_instrukcije, "columns", []):
        for _, r in df_instrukcije.iterrows():
            d = _datum(r.get("datum"))
            if not d or d < od or d > do:
                continue
            if str(r.get("status_termina", "") or "").startswith("Otkazan"):
                continue
            if str(r.get("oblik", "") or "").strip().lower() == "online":
                continue
            prof = str(r.get("nastavnik", "") or "").strip()
            out.append({"kljuc": f"INSTR|{str(r.get('termin_id', '') or '').strip()}|{d.isoformat()}|0",
                        "datum": d, "vrijeme": lijepo_vrijeme(r.get("vrijeme")), "ucionica": "",
                        "naslov": f"Instrukcije — {prof or 'CAKI centar'}", "opis": ""})
    out.sort(key=lambda x: (x["datum"], x["vrijeme"], x["ucionica"], x["kljuc"]))
    return out


def razlika_plana(df_plan, plan: list) -> dict:
    """Koliko se SPREMLJENI tab Kalendar_plan razlikuje od svježe izračunatog plana:
    {novi, promijenjeni, uklonjeni, ukupno}. Sve nule = tab je u skladu s CRM-om.

    `event_id` i `azurirano` se namjerno NE gledaju — njih piše push, a ne CRM; da ih gledamo,
    plan bi ispadao "zastario" pri svakom izvršavanju stranice i bez ikakve stvarne promjene
    (30.10.2026.)."""
    polja = ("datum", "vrijeme", "ucionica", "naslov", "opis")
    stari = {}
    if df_plan is not None and not getattr(df_plan, "empty", True) and "kljuc" in df_plan.columns:
        for _, r in df_plan.iterrows():
            k = str(r.get("kljuc", "") or "").strip()
            if k:
                stari[k] = tuple(str(r.get(p, "") or "").strip() for p in polja)
    svjezi = {z["kljuc"]: (z["datum"].isoformat(), z["vrijeme"], z["ucionica"], z["naslov"], z["opis"])
              for z in (plan or [])}
    novi = [k for k in svjezi if k not in stari]
    uklonjeni = [k for k in stari if k not in svjezi]
    promijenjeni = [k for k in svjezi if k in stari and svjezi[k] != stari[k]]
    return {"novi": len(novi), "promijenjeni": len(promijenjeni), "uklonjeni": len(uklonjeni),
            "ukupno": len(novi) + len(promijenjeni) + len(uklonjeni)}


def spremi_plan_kalendara(sheet, plan: list) -> dict:
    """Prepiše tab Kalendar_plan. `event_id` postojećih ključeva se ČUVA, da Apps Script ažurira
    isti event umjesto da napravi novi. Vraća {dodano, zadrzano, maknuto}."""
    _osiguraj_tab_stupce(sheet, KALENDAR_PLAN_TAB, KALENDAR_PLAN_HEADERS)
    ws = sheet.worksheet(KALENDAR_PLAN_TAB)
    stari = {}
    for _, r in _load_worksheet_df(ws).iterrows():
        k = str(r.get("kljuc", "") or "").strip()
        if k:
            stari[k] = str(r.get("event_id", "") or "")
    sada = sada_zagreb().strftime("%Y-%m-%d %H:%M")
    retci = [[z["kljuc"], z["datum"].isoformat(), z["vrijeme"], z["ucionica"], z["naslov"],
              z["opis"], stari.get(z["kljuc"], ""), sada] for z in plan]
    broj_starih = len(ws.col_values(1))
    vrijednosti = [KALENDAR_PLAN_HEADERS] + retci \
        + [[""] * len(KALENDAR_PLAN_HEADERS)] * max(0, broj_starih - len(retci) - 1)
    if getattr(ws, "row_count", len(vrijednosti)) < len(vrijednosti):
        ws.add_rows(len(vrijednosti) - ws.row_count + 50)
    ws.update(range_name="A1", values=vrijednosti, value_input_option="RAW")
    novi = {z["kljuc"] for z in plan}
    return {"dodano": len(novi - set(stari)), "zadrzano": len(novi & set(stari)),
            "maknuto": len(set(stari) - novi)}


# ============================================================
# 🚫 OTKAZIVANJE TERMINA PO DATUMU · 🔑 NAJAM PROSTORA (18.10.2026.)
#
# OTKAZIVANJE: grupni termin se ponavlja tjedno i nema svoj redak po datumu, pa otkazani datum
# živi u tabu Otkazani_termini. `nadoknadi = Da` se ponaša kao praznik — serija se produži za
# tjedan, da broj odrađenih termina ostane isti; `Ne` znači da termin jednostavno otpada.
# Otkazani datum izlazi iz plana za kalendar, pa push obriše event i učionica se oslobodi.
# Smiju otkazati: admin, profesor koji drži termin, i najmoprimac svoj termin (odluka 18.10.).
#
# NAJAM: Slađana i budući suradnici na modelu najma NISU profesori u ovom sustavu — nemaju
# učenike u CRM-u i ne vide ih. Upisuju samo svoj termin (datum, vrijeme, učionica) da se vidi
# zauzetost prostora i da Caki ima broj odrađenih termina; iznos naknade (npr. 15 % prometa)
# Caki računa SAM, sustav ga ne izračunava jer ne poznaje njihove klijente.
# Zato tab Najam_termini nema ni jedan stupac o učeniku.
# ============================================================
OTKAZANI_TAB = "Otkazani_termini"
OTKAZANI_HEADERS = ["kljuc", "datum", "razlog", "nadoknadi", "otkazao", "kada"]
NAJAM_TAB = "Najam_termini"
NAJAM_HEADERS = ["najam_id", "profesor", "datum", "vrijeme", "ucionica", "status", "napomena",
                 "event_id", "azurirano"]
NAJAM_ODRZAN, NAJAM_OTKAZAN = "Održan", "Otkazan"
# Model suradnje (stupac u Profesori_profil): određuje što suradnik vidi u portalu.
MODEL_UGOVOR = "student/ugovor"          # sadašnji sustav (dodjele, instrukcije, honorari)
MODEL_NAJAM_POSTOTAK = "najam-postotak"  # plaća postotak prometa (Slađana)
MODEL_NAJAM_FIKSNO = "najam-fiksno"      # plaća fiksnu najamninu (obrtnici)
MODELI_SURADNJE = [MODEL_UGOVOR, MODEL_NAJAM_POSTOTAK, MODEL_NAJAM_FIKSNO]
# Tab s profilima profesora (vodi ga profesori.py u adminu); ovdje je naziv da ga mogu
# čitati i portal za profesore i booking, koji taj modul ne uvoze.
PROFILI_PROFESORA_TAB = "Profesori_profil"


def postavi_tab_otkazanih(sheet) -> bool:
    """⚙️ Jednokratno (sigurno je ponoviti)."""
    return _osiguraj_tab_stupce(sheet, OTKAZANI_TAB, OTKAZANI_HEADERS)


def load_otkazane(sheet) -> pd.DataFrame:
    return _load_opcionalno(sheet, OTKAZANI_TAB)


def otkazani_po_kljucu(df_otkazani) -> dict:
    """{(kljuc, datum): {"razlog", "nadoknadi", "otkazao"}} — kljuc je grupa_id grupnog termina."""
    out = {}
    if df_otkazani is None or getattr(df_otkazani, "empty", True) or "kljuc" not in df_otkazani.columns:
        return out
    for _, r in df_otkazani.iterrows():
        k, d = str(r.get("kljuc", "") or "").strip(), _datum(r.get("datum"))
        if not k or not d:
            continue
        out[(k, d)] = {"razlog": str(r.get("razlog", "") or ""),
                       "nadoknadi": str(r.get("nadoknadi", "") or "").strip().lower() in ("da", "true", "1"),
                       "otkazao": str(r.get("otkazao", "") or "")}
    return out


def otkazi_termin(sheet, kljuc: str, datum, razlog: str = "", nadoknadi: bool = False,
                  otkazao: str = "") -> None:
    """Otkaže JEDAN datum termina. Ponovno otkazivanje istog datuma samo osvježi zapis."""
    d = _datum(datum)
    if not d:
        raise ValueError("Otkazivanje treba datum.")
    kljuc = str(kljuc or "").strip()
    if not kljuc:
        raise ValueError("Otkazivanje treba termin (ključ).")
    postavi_tab_otkazanih(sheet)
    ws = sheet.worksheet(OTKAZANI_TAB)
    headers = ws.row_values(1)
    polja = {"kljuc": kljuc, "datum": d.isoformat(), "razlog": str(razlog or "")[:300],
             "nadoknadi": "Da" if nadoknadi else "Ne", "otkazao": str(otkazao or ""),
             "kada": sada_zagreb().strftime("%Y-%m-%d %H:%M")}
    df = _load_worksheet_df(ws)
    for _, r in df.iterrows():
        if str(r.get("kljuc", "")).strip() == kljuc and _datum(r.get("datum")) == d:
            _azuriraj_polja(ws, int(r["_row"]), polja, headers)
            return
    _dodaj_red_po_nazivu(ws, polja, headers)


def vrati_otkazani(sheet, kljuc: str, datum) -> None:
    """Poništi otkazivanje (termin se ponovno održava)."""
    d = _datum(datum)
    ws = sheet.worksheet(OTKAZANI_TAB)
    df = _load_worksheet_df(ws)
    for _, r in df.iterrows():
        if str(r.get("kljuc", "")).strip() == str(kljuc).strip() and _datum(r.get("datum")) == d:
            ws.delete_rows(int(r["_row"]))
            return
    raise ValueError("Taj datum nije otkazan.")


def datumi_termina_grupe(blok: dict, praznici=None, otkazani=None, od=None, do=None) -> list:
    """Datumi na koje se termin STVARNO održava: iz razdoblja, bez praznika i bez otkazanih.
    Otkazani s nadoknadom se ponašaju kao praznik (serija se produži za tjedan), oni bez
    nadoknade samo otpadnu."""
    praznici = dict(praznici or {})
    moji = {d: v for (k, d), v in (otkazani or {}).items() if k == str(blok.get("id", ""))}
    s_nadoknadom = {d: "otkazano (nadoknada)" for d, v in moji.items() if v.get("nadoknadi")}
    dan = str(blok.get("dan", "") or "")
    if dan not in DANI_U_TJEDNU:
        return []
    popis = datumi_iz_teksta(blok.get("datumi"))
    if popis:
        # 6.12.2026.: zadani popis datuma — praznici ga ne režu (datum je izabran ručno), a otkazani
        # datum samo otpadne; "nadoknada" se kod popisa radi tako da admin doda novi datum na popis.
        return [x for x in popis if x not in moji]
    broj = u_broj(blok.get("broj_termina")) or 0
    if broj and blok.get("datum_od"):
        # {**a, **b} a ne dict(a, **b): ključevi su datumi, ne stringovi.
        datumi, _presk = datumi_termina(blok["datum_od"], dan, int(broj),
                                        {**praznici, **s_nadoknadom})
    else:
        pocetak = _datum(blok.get("datum_od")) or _datum(od) or sada_zagreb().date()
        kraj = _datum(blok.get("datum_do")) or _datum(do) or (pocetak + timedelta(days=7 * PLAN_TJEDANA))
        datumi = [x for x in _tjedni_datumi(pocetak, kraj, DANI_U_TJEDNU.index(dan))
                  if x not in praznici and x not in s_nadoknadom]
    return [x for x in datumi if x not in moji]


# ---------------------------------------------------------------- 🔑 najam prostora

def postavi_tab_najma(sheet) -> bool:
    """⚙️ Jednokratno (sigurno je ponoviti)."""
    return _osiguraj_tab_stupce(sheet, NAJAM_TAB, NAJAM_HEADERS)


def load_najam(sheet) -> pd.DataFrame:
    return _load_opcionalno(sheet, NAJAM_TAB)


def _najam_iz_retka(r) -> dict:
    return {"najam_id": str(r.get("najam_id", "") or ""), "profesor": str(r.get("profesor", "") or "").strip(),
            "datum": _datum(r.get("datum")), "vrijeme": lijepo_vrijeme(r.get("vrijeme")),
            "ucionica": oznaka_ucionice(r.get("ucionica")),
            "status": str(r.get("status", "") or NAJAM_ODRZAN).strip(),
            "napomena": str(r.get("napomena", "") or ""), "event_id": str(r.get("event_id", "") or "")}


def najam_termini(df_najam, profesor: str = "", od=None, do=None, samo_odrzani: bool = True) -> list:
    """Termini najma, sortirani po datumu i vremenu. `samo_odrzani` izbacuje otkazane."""
    if df_najam is None or getattr(df_najam, "empty", True) or "najam_id" not in df_najam.columns:
        return []
    od, do = (_datum(od) if od else None), (_datum(do) if do else None)
    out = []
    for _, r in df_najam.iterrows():
        n = _najam_iz_retka(r)
        if not n["datum"] or not n["najam_id"]:
            continue
        if profesor and n["profesor"] != str(profesor).strip():
            continue
        if samo_odrzani and n["status"] == NAJAM_OTKAZAN:
            continue
        if (od and n["datum"] < od) or (do and n["datum"] > do):
            continue
        out.append(n)
    out.sort(key=lambda n: (n["datum"], n["vrijeme"], n["ucionica"]))
    return out


def blok_iz_najma(n: dict) -> dict:
    """Termin najma kao blok zauzetosti — isti oblik kao grupe/Matura, pa provjera preklapanja,
    tjedni pregled i plan rade bez ikakve nove logike. Razdoblje je samo taj jedan datum."""
    return {"izvor": "NAJAM", "id": n["najam_id"],
            "dan": DANI_U_TJEDNU[n["datum"].weekday()] if n["datum"] else "",
            "vrijeme": lijepo_vrijeme(n["vrijeme"]), "minute": vrijeme_u_minute(n["vrijeme"]),
            "ucionica": n["ucionica"], "kapacitet": kapacitet_ucionice_centra(n["ucionica"]),
            "oznaka": "NAJAM", "profesor": n["profesor"],
            "datum_od": n["datum"], "datum_do": n["datum"], "broj_termina": 1, "broj_ucenika": None}


def upisi_najam(sheet, profesor: str, datum, vrijeme: str, ucionica: str, napomena: str = "") -> str:
    """Novi termin najma. Vrati najam_id. Provjeru zauzetosti radi pozivatelj (UI), jer treba
    svježi popis svih blokova zauzetosti."""
    d = _datum(datum)
    if not d:
        raise ValueError("Termin najma treba datum.")
    if not str(profesor or "").strip():
        raise ValueError("Termin najma treba suradnika.")
    if not je_ispravno_vrijeme(vrijeme):
        raise ValueError("Upiši vrijeme s početkom i krajem, npr. 17:00-18:30.")
    uc = oznaka_ucionice(ucionica)
    if not uc:
        raise ValueError("Odaberi učionicu (A, B ili C).")
    postavi_tab_najma(sheet)
    ws = sheet.worksheet(NAJAM_TAB)
    najam_id = _id("NJ-")
    _dodaj_red_po_nazivu(ws, {
        "najam_id": najam_id, "profesor": str(profesor).strip(), "datum": d.isoformat(),
        "vrijeme": lijepo_vrijeme(vrijeme), "ucionica": opcija_ucionice_upisi(uc),
        "status": NAJAM_ODRZAN, "napomena": str(napomena or "")[:300], "event_id": "",
        "azurirano": sada_zagreb().strftime("%Y-%m-%d %H:%M")}, ws.row_values(1))
    return najam_id


def otkazi_najam(sheet, najam_id: str, profesor: str = "") -> None:
    """Otkaže termin najma (status Otkazan) — učionica se oslobodi, event izlazi iz kalendara.
    `profesor` = smije otkazati samo svoj termin."""
    ws = sheet.worksheet(NAJAM_TAB)
    df = _load_worksheet_df(ws)
    red = df[df["najam_id"].astype(str) == str(najam_id)] if "najam_id" in df.columns else df.iloc[0:0]
    if red.empty:
        raise ValueError("Termin najma nije pronađen — osvježi stranicu.")
    if profesor and str(red.iloc[0].get("profesor", "")).strip() != str(profesor).strip():
        raise ValueError("Možete otkazati samo svoj termin.")
    _azuriraj_polja(ws, int(red.iloc[0]["_row"]),
                    {"status": NAJAM_OTKAZAN, "azurirano": sada_zagreb().strftime("%Y-%m-%d %H:%M")},
                    ws.row_values(1))


def najam_sazetak(df_najam, godina: int, mjesec: int) -> list:
    """[{profesor, termina, sati}] za mjesec — podloga za Cakijev izračun naknade.
    Novčani iznos se NE računa: sustav ne poznaje klijente najmoprimaca (odluka 18.10.2026.)."""
    po_profesoru = {}
    for n in najam_termini(df_najam):
        if not n["datum"] or n["datum"].year != int(godina) or n["datum"].month != int(mjesec):
            continue
        m = vrijeme_u_minute(n["vrijeme"])
        x = po_profesoru.setdefault(n["profesor"], {"profesor": n["profesor"], "termina": 0, "minuta": 0})
        x["termina"] += 1
        x["minuta"] += (m[1] - m[0]) if m else 0
    out = [{"profesor": v["profesor"], "termina": v["termina"], "sati": round(v["minuta"] / 60, 2)}
           for v in po_profesoru.values()]
    out.sort(key=lambda v: v["profesor"])
    return out


def model_suradnje(df_profili, ime: str) -> str:
    """Model suradnje iz Profesori_profil.model_suradnje; prazno/nepoznato = sadašnji sustav."""
    if df_profili is None or getattr(df_profili, "empty", True) or "ime" not in df_profili.columns:
        return MODEL_UGOVOR
    red = df_profili[df_profili["ime"].astype(str).str.strip() == str(ime).strip()]
    if red.empty or "model_suradnje" not in df_profili.columns:
        return MODEL_UGOVOR
    v = str(red.iloc[0].get("model_suradnje", "") or "").strip().lower()
    return v if v in MODELI_SURADNJE else MODEL_UGOVOR


def je_najmoprimac(df_profili, ime: str) -> bool:
    """True = suradnik na modelu najma (ne vidi učenike ni financije, samo svoje termine)."""
    return model_suradnje(df_profili, ime) in (MODEL_NAJAM_POSTOTAK, MODEL_NAJAM_FIKSNO)


def _red_bloka(ws, blok_id: str) -> int:
    """Broj retka bloka (čita se svježe — ne oslanja se na stari _row)."""
    ids = [str(v).strip() for v in ws.col_values(1)]
    if str(blok_id) not in ids[1:]:
        raise ValueError(f"Blok {blok_id} nije pronađen (možda je u međuvremenu obrisan).")
    return ids.index(str(blok_id)) + 1


def upisi_blok(sheet, grupa_id: str, datum, blok: int, vrijeme: str, predmet: str,
               nastavnik: str = "") -> str:
    """Upiše ili ažurira JEDAN blok. Ključ je (grupa_id, datum, redni broj bloka) — ponovni upis
    istog ključa mijenja postojeći redak, ne stvara duplikat. Vrati blok_id."""
    d = _datum(datum)
    if not d:
        raise ValueError("Blok mora imati datum.")
    blok = int(u_broj(blok) or 1)
    if blok < 1:
        raise ValueError("Redni broj bloka počinje od 1.")
    predmet = str(predmet or "").strip().upper()
    postavi_tab_blokova(sheet)
    ws = sheet.worksheet(BLOKOVI_TAB)
    headers = ws.row_values(1)
    df = _load_worksheet_df(ws)
    postojeci = [b for b in blokovi_grupe(df, grupa_id, d) if b["blok"] == blok]
    polja = {"grupa_id": str(grupa_id), "datum": d.isoformat(), "blok": blok,
             "vrijeme": lijepo_vrijeme(vrijeme), "predmet": predmet, "nastavnik": str(nastavnik or "").strip(),
             "azurirano": sada_zagreb().strftime("%Y-%m-%d %H:%M")}
    if postojeci:
        blok_id = postojeci[0]["blok_id"]
        _azuriraj_polja(ws, _red_bloka(ws, blok_id), polja, headers)
        return blok_id
    blok_id = _id("BL-")
    _dodaj_red_po_nazivu(ws, {"blok_id": blok_id, "event_id": "", **polja}, headers)
    return blok_id


def preuzmi_blok(sheet, blok_id: str, nastavnik: str) -> None:
    """Profesor preuzima blok (upisuje se kao njegov nositelj). Zauzet blok se ne preotima."""
    nastavnik = str(nastavnik or "").strip()
    if not nastavnik:
        raise ValueError("Nije poznato koji profesor preuzima blok.")
    ws = sheet.worksheet(BLOKOVI_TAB)
    df = _load_worksheet_df(ws)
    red = df[df["blok_id"].astype(str) == str(blok_id)] if "blok_id" in df.columns else df.iloc[0:0]
    if red.empty:
        raise ValueError("Blok nije pronađen — osvježi stranicu.")
    r = _blok_iz_retka(red.iloc[0])
    if r["nastavnik"] and r["nastavnik"] != nastavnik:
        raise ValueError(f"Taj blok već drži {r['nastavnik']} — javite se adminu.")
    if not r["predmet"]:
        raise ValueError("Blok još nema upisan predmet — admin ga mora prvo otvoriti.")
    _azuriraj_polja(ws, _red_bloka(ws, blok_id),
                    {"nastavnik": nastavnik, "azurirano": sada_zagreb().strftime("%Y-%m-%d %H:%M")},
                    ws.row_values(1))


def otpusti_blok(sheet, blok_id: str, nastavnik: str = "") -> None:
    """Profesor se odjavljuje s bloka (ili admin ga prazni). nastavnik = smije samo svoj blok."""
    ws = sheet.worksheet(BLOKOVI_TAB)
    df = _load_worksheet_df(ws)
    red = df[df["blok_id"].astype(str) == str(blok_id)] if "blok_id" in df.columns else df.iloc[0:0]
    if red.empty:
        raise ValueError("Blok nije pronađen — osvježi stranicu.")
    if nastavnik and _blok_iz_retka(red.iloc[0])["nastavnik"] != str(nastavnik).strip():
        raise ValueError("Možete otpustiti samo svoj blok.")
    _azuriraj_polja(ws, _red_bloka(ws, blok_id),
                    {"nastavnik": "", "azurirano": sada_zagreb().strftime("%Y-%m-%d %H:%M")},
                    ws.row_values(1))


def obrisi_blok(sheet, blok_id: str) -> None:
    ws = sheet.worksheet(BLOKOVI_TAB)
    ws.delete_rows(_red_bloka(ws, blok_id))


# ------------------------------------------------------------------
# 🗓️ RASPORED PREDMETA PO DATUMU (6.12.2026., PRELOG 2027 — Cakijeva skica iz bilježnice)
# Jedan datum = najviše DVA predmeta za CIJELI program (npr. BIO + KEM, iduću nedjelju KEM + FIZ).
# Učenici ostaju u svojoj učionici, profesori se sele: profesor jednog predmeta taj dan drži SVE grupe
# programa, u svakoj jedan blok od 90 min. Raspored mjesta je fiksan (v. raspored_slotova_dana):
#
#              učionica B          učionica C
#   12:00      P1 | P2             P2 | P1          (P1, P2 = predmeti abecedno, npr. BIO, KEM)
#   16:00      P2 | P1             P1 | P2
#
# pa profesor P1 ide B 12:00 → C 13:45 → C 16:00 → B 17:45 i nikad nije na dva mjesta odjednom.
# Profesor u portalu uzme "datum + svoj predmet"; aplikacija upiše njegove blokove u sve grupe i pazi
# na kvotu predmeta (broj datuma s tim predmetom), na najviše 2 predmeta po datumu i na preklapanja.
# Spremanje ide u Blokovi_termina (redak po grupi × datumu × bloku); prazno mjesto = redak bez predmeta.
# Redci se NE brišu (pravilo: ne brisati retke u Sheetu) — mjesto se samo isprazni.
# ------------------------------------------------------------------

STUPAC_NASTAVNICI_GRUPE = "nastavnici"      # Grupe: profesori s pristupom grupi (višepredmetni programi)

# 6.12.2026. (18:36): zaglavlje taba Grupe je ZAŠTIĆENO (smije ga mijenjati samo info@cakipoduka.com),
# pa aplikacija ne može sama dodati stupac — to Caki napravi jednom ručno. Poruka je ista u adminu i ovdje.
PORUKA_STUPAC_NASTAVNICI = ("U tabu **Grupe** nema stupca **nastavnici**. Zaglavlje taba je zaštićeno, pa ga "
                            "aplikacija ne može sama dodati: otvori Sheet „CAKI CRM — Prijave i baza” → tab Grupe → "
                            "u prvu praznu ćeliju prvog retka (sada **L1**) upiši `nastavnici` i osvježi stranicu.")

# Termini PRELOG-a (Cakijev naziv: BLOK = 4 školska sata; dijete dolazi na Blok 1 ILI Blok 2).
# Svaki blok ima dva SATA po 90 min (12:00-13:30 i 13:45-15:15), svaki sat drugi predmet.
PRELOG_BLOKOVI = {"Blok 1": "12:00-15:15", "Blok 2": "16:00-19:15"}


def nastavnici_iz_teksta(tekst) -> list:
    """'Ivan, Mirela;Ivica' / lista -> ['Ivan', 'Mirela', 'Ivica'] (redoslijed čuvan, bez duplikata)."""
    if tekst is None:
        return []
    if isinstance(tekst, (list, tuple, set)):
        dijelovi = [str(x) for x in tekst]
    else:
        try:
            if pd.isna(tekst):
                return []
        except (TypeError, ValueError):
            pass
        dijelovi = re.split(r"[,;]", str(tekst))
    out = []
    for x in (d.strip() for d in dijelovi):
        if x and x not in out:
            out.append(x)
    return out


def nastavnici_grupe(g) -> list:
    """Svi profesori s pristupom grupi: redovni nastavnik + popis iz stupca "nastavnici"."""
    g = g if g is not None else {}
    return nastavnici_iz_teksta(nastavnici_iz_teksta(g.get("redovni_nastavnik"))
                                + nastavnici_iz_teksta(g.get(STUPAC_NASTAVNICI_GRUPE)))


def grupe_programa(df_grupe, program) -> list:
    """Aktivne grupe programa, poredane kao u skici: po početku termina, pa po učionici.
    [{grupa_id, vrijeme, ucionica, dan, nastavnici}]"""
    program = str(program or "").strip().upper()
    if df_grupe is None or getattr(df_grupe, "empty", True) or "program" not in df_grupe.columns:
        return []
    out = []
    for _, g in df_grupe.iterrows():
        if str(g.get("program", "")).strip().upper() != program:
            continue
        if str(g.get("aktivna", "")).strip().lower() != "da":
            continue
        out.append({"grupa_id": str(g.get("grupa_id", "")).strip(), "vrijeme": str(g.get("vrijeme", "")),
                    "ucionica": oznaka_ucionice(g.get("ucionica", "")), "dan": str(g.get("dan", "")),
                    "nastavnici": nastavnici_grupe(g)})
    return sorted(out, key=lambda x: ((vrijeme_u_minute(x["vrijeme"]) or (0, 0))[0], x["ucionica"], x["grupa_id"]))


def datumi_programa(df_grupe, program, razdoblja, praznici=None, otkazani=None) -> tuple:
    """Svi datumi nastave programa (unija datuma njegovih aktivnih grupa): zadani popis ako ga grupa ima,
    inače tjedni niz iz Prvi termin + Broj termina. Otkazani datumi (cijeli termin) otpadaju."""
    out = set()
    if df_grupe is None or getattr(df_grupe, "empty", True):
        return ()
    for g in grupe_programa(df_grupe, program):
        red = df_grupe[df_grupe["grupa_id"].astype(str) == g["grupa_id"]].iloc[0]
        od, _do, broj = razdoblje_grupe_upisa(red, razdoblja or {}, praznici or {})
        blok = {"id": g["grupa_id"], "dan": g["dan"], "datum_od": od, "broj_termina": broj,
                "datumi": datumi_grupe_upisa(g["grupa_id"], razdoblja)}
        out |= set(datumi_termina_grupe(blok, praznici or {}, otkazani or {}))
    return tuple(sorted(out))


def raspored_slotova_dana(grupe: list, predmeti) -> list:
    """Raspored jednog datuma po Cakijevoj skici. `grupe` iz grupe_programa, `predmeti` = 1 ili 2 predmeta.
    Vrati [{grupa_id, blok, vrijeme, predmet}] za SVA mjesta (prazno mjesto ima predmet "").
    Termini (12:00, 16:00 …) se broje redom t = 0, 1, …, učionice u terminu k = 0, 1, …;
    (t + k) parno → [P1, P2], neparno → [P2, P1]. Jedan predmet: [P1, —] / [—, P1]."""
    pr = sorted({str(x).strip().upper() for x in (predmeti or []) if str(x).strip()})[:2]
    p1, p2 = (pr + ["", ""])[:2]
    termini = []
    for g in grupe:
        poc = (vrijeme_u_minute(g["vrijeme"]) or (0, 0))[0]
        if poc not in termini:
            termini.append(poc)
    brojac = {}
    out = []
    for g in grupe:
        t = termini.index((vrijeme_u_minute(g["vrijeme"]) or (0, 0))[0])
        k = brojac.get(t, 0)
        brojac[t] = k + 1
        red = [p1, p2] if (t + k) % 2 == 0 else [p2, p1]
        for i, vr in enumerate(vremena_blokova(g["vrijeme"]), start=1):
            out.append({"grupa_id": g["grupa_id"], "blok": i, "vrijeme": lijepo_vrijeme(vr),
                        "predmet": red[i - 1] if i <= len(red) else ""})
    return out


def _termin_grupe(g) -> int:
    """Početak termina grupe u minutama (12:00 → 720) — ključ za 'koji profesor drži koji termin'."""
    return (vrijeme_u_minute(g["vrijeme"]) or (0, 0))[0]


def termini_programa(grupe: list) -> list:
    """Počeci termina programa redom, npr. [720, 960] za 12:00 i 16:00."""
    return sorted({_termin_grupe(g) for g in grupe})


def oznaka_termina(minute: int) -> str:
    return f"{int(minute) // 60:02d}:{int(minute) % 60:02d}"


def naziv_termina(minute: int, termini) -> str:
    """720 uz termine [720, 960] → 'Blok 1 (12:00)' — Cakijev naziv za 4-satni termin grupe."""
    termini = sorted(int(t) for t in termini)
    i = termini.index(int(minute)) + 1 if int(minute) in termini else 0
    return f"Blok {i} ({oznaka_termina(minute)})" if i else oznaka_termina(minute)


def plan_programa(df_blokovi, grupe: list, datumi) -> dict:
    """{datum: {predmet: {termin: nastavnik}}} — tko koji predmet drži kojeg datuma i u kojem terminu
    (12:00 / 16:00). Fiziku npr. mogu istog datuma držati dvojica: jedan 12:00, drugi 16:00.
    Termin bez profesora ima "" (predmet je u rasporedu, ali taj termin još nitko nije uzeo)."""
    termin = {g["grupa_id"]: _termin_grupe(g) for g in grupe}
    plan = {d: {} for d in datumi_iz_teksta(datumi)}
    for gid, t in termin.items():
        for b in blokovi_grupe(df_blokovi, gid):
            if b["datum"] in plan and b["predmet"]:
                po_t = plan[b["datum"]].setdefault(b["predmet"], {})
                if b["nastavnik"] or t not in po_t:
                    po_t[t] = b["nastavnik"] or po_t.get(t, "")
    for dan in plan.values():                 # svaki predmet ima sve termine (i prazne)
        for po_t in dan.values():
            for t in termini_programa(grupe):
                po_t.setdefault(t, "")
    return plan


def tekst_nastavnika(po_terminu: dict) -> str:
    """{720: 'Ivan', 960: 'Marko'} → 'Ivan (Blok 1) · Marko (Blok 2)'; isti svugdje → 'Ivan'."""
    imena = {v for v in po_terminu.values()}
    if len(imena) == 1:
        return next(iter(imena)) or "slobodno"
    return " · ".join(f"{v or 'slobodno'} (Blok {i})" for i, (_t, v) in enumerate(sorted(po_terminu.items()), 1))


def stanje_kvota_programa(plan: dict, program) -> dict:
    """{predmet: {kvota, rasporedjeno, ostalo}} — broji DATUME s predmetom (svaki datum = 1 blok po grupi)."""
    out = {}
    for predmet, kvota in kvote_programa(program).items():
        n = sum(1 for d in plan.values() if predmet in d)
        out[predmet] = {"kvota": kvota, "rasporedjeno": n, "ostalo": kvota - n}
    return out


def provjera_dana(df_blokovi, program, grupe: list, datumi, datum, predmet, nastavnik, termini=None) -> list:
    """Zašto profesor NE smije uzeti `predmet` na `datum` u `termini` (None = svi termini) ([] = smije)."""
    d = _datum(datum)
    predmet = str(predmet or "").strip().upper()
    nastavnik = str(nastavnik or "").strip()
    kvote = kvote_programa(program)
    if not nastavnik:
        return ["Nije poznato koji profesor uzima datum."]
    if predmet not in kvote:
        return [f"Predmet {predmet or '—'} nije u programu {program} ({', '.join(kvote) or 'nema kvota'})."]
    popis = datumi_iz_teksta(datumi)
    if not d or d not in popis:
        return ["Taj datum nije u rasporedu programa."]
    if not grupe:
        return ["Program nema aktivnih grupa."]
    svi_t = termini_programa(grupe)
    termini = [t for t in (termini or svi_t) if t in svi_t]
    if not termini:
        return ["Odaberite blok."]
    greske = []
    dopusteni = set().union(*[set(g["nastavnici"]) for g in grupe])
    if dopusteni and nastavnik not in dopusteni:
        greske.append(f"{nastavnik} nema pristup programu {program} — admin ga dodaje u Profesori programa.")
    plan = plan_programa(df_blokovi, grupe, popis)
    dan = plan.get(d, {})
    po_t = dan.get(predmet, {})
    zauzeto = {t: po_t[t] for t in termini if po_t.get(t) and po_t[t] != nastavnik}
    if zauzeto:
        greske.append(f"{predmet} {d:%d.%m.} već drži " + ", ".join(f"{v} ({naziv_termina(t, svi_t)})"
                                                                  for t, v in zauzeto.items()) + ".")
    elif all(po_t.get(t) == nastavnik for t in termini):
        greske.append(f"Taj datum već imate ({predmet}).")
    drugi = [x for x in dan if x != predmet]
    if predmet not in dan and len(drugi) >= 2:
        greske.append(f"{d:%d.%m.} već ima dva predmeta ({' + '.join(sorted(drugi))}).")
    for x in drugi:
        if any(dan[x].get(t) == nastavnik for t in termini):
            greske.append(f"{d:%d.%m.} u tom bloku već držite {x}.")
    vec = sum(1 for dd, pp in plan.items() if dd != d and predmet in pp)
    if predmet not in dan and vec >= kvote[predmet]:
        greske.append(f"{predmet} već ima svih {kvote[predmet]} datuma — kvota je popunjena.")
    # preklapanje s blokovima u grupama IZVAN ovog programa
    gids = {g["grupa_id"] for g in grupe}
    termin_g = {g["grupa_id"]: _termin_grupe(g) for g in grupe}
    moji = [x for x in raspored_slotova_dana(grupe, list(dan) + [predmet])
            if x["predmet"] == predmet and termin_g[x["grupa_id"]] in termini]
    for b in blokovi_nastavnika(df_blokovi, nastavnik, d):
        if b["grupa_id"] in gids:
            continue
        if any(vremena_se_preklapaju(vrijeme_u_minute(b["vrijeme"]), vrijeme_u_minute(m["vrijeme"])) for m in moji):
            greske.append(f"{d:%d.%m.} u {b['vrijeme']} već držite {b['predmet']} u drugom programu.")
            break
    return greske


def postavi_dan(sheet, grupe: list, datum, plan_dana: dict) -> int:
    """Upiše raspored jednog datuma za sve grupe programa. plan_dana = {predmet: {termin: nastavnik}}
    (ili {predmet: 'ime'} = isti profesor u svim terminima) → mjesta po skici.
    Postojeći redak (grupa × datum × blok) se ažurira, nov se doda; mjesto bez predmeta se isprazni.
    Jedno čitanje taba, jedan batch upis i jedan append. Vrati broj upisanih mjesta."""
    d = _datum(datum)
    if not d:
        raise ValueError("Blok mora imati datum.")
    cist = {}
    for k, v in (plan_dana or {}).items():
        if not str(k).strip():
            continue
        cist[str(k).strip().upper()] = ({int(t): str(n or "").strip() for t, n in v.items()} if isinstance(v, dict)
                                        else {t: str(v or "").strip() for t in termini_programa(grupe)})
    if len(cist) > 2:
        raise ValueError("Najviše dva predmeta po datumu.")
    termin_g = {g["grupa_id"]: _termin_grupe(g) for g in grupe}
    postavi_tab_blokova(sheet)
    ws = sheet.worksheet(BLOKOVI_TAB)
    headers = ws.row_values(1)
    df = _load_worksheet_df(ws)
    ids = [str(x) for x in df["blok_id"]] if "blok_id" in df.columns else []
    sada = sada_zagreb().strftime("%Y-%m-%d %H:%M")
    izmjene, novi, n = [], [], 0
    for m in raspored_slotova_dana(grupe, list(cist)):
        nast = cist.get(m["predmet"], {}).get(termin_g[m["grupa_id"]], "") if m["predmet"] else ""
        polja = {"grupa_id": m["grupa_id"], "datum": d.isoformat(), "blok": m["blok"], "vrijeme": m["vrijeme"],
                 "predmet": m["predmet"], "nastavnik": nast, "azurirano": sada}
        postojeci = [b for b in blokovi_grupe(df, m["grupa_id"], d) if b["blok"] == m["blok"]]
        if postojeci:
            red = ids.index(str(postojeci[0]["blok_id"])) + 2
            n += 1
            for naziv, v in polja.items():
                if naziv in headers:
                    izmjene.append({"range": gspread.utils.rowcol_to_a1(red, headers.index(naziv) + 1),
                                    "values": [[v]]})
        elif m["predmet"]:
            n += 1
            novi.append([{"blok_id": _id("BL-"), "event_id": "", **polja}.get(h, "") for h in headers])
    if izmjene:
        ws.batch_update(izmjene, raw=True)
    if novi:
        ws.append_rows(novi, value_input_option="RAW")
    return n


def preuzmi_dan(sheet, df_grupe, program, datumi, datum, predmet, nastavnik, termini=None) -> None:
    """Profesor uzima `predmet` na `datum` za cijeli program, u svim terminima ili samo u `termini`
    (npr. [960] = samo 16:00 — drugi fizičar drži 12:00). Provjera na SVJEŽE pročitanom tabu.
    ValueError s razlogom ako ne smije."""
    postavi_tab_blokova(sheet)
    df = _load_worksheet_df(sheet.worksheet(BLOKOVI_TAB))
    grupe = grupe_programa(df_grupe, program)
    greske = provjera_dana(df, program, grupe, datumi, datum, predmet, nastavnik, termini)
    if greske:
        raise ValueError(" ".join(greske))
    d = _datum(datum)
    predmet = str(predmet).strip().upper()
    dan = plan_programa(df, grupe, [d]).get(d, {})
    po_t = dan.setdefault(predmet, {t: "" for t in termini_programa(grupe)})
    for t in (termini or termini_programa(grupe)):
        po_t[int(t)] = str(nastavnik).strip()
    postavi_dan(sheet, grupe, d, dan)


def vrati_dan(sheet, df_grupe, program, datum, predmet, nastavnik) -> None:
    """Profesor vraća svoj datum (sve svoje termine tog predmeta). Ako taj predmet tog datuma više nitko
    ne drži, predmet nestaje s datuma, a drugi predmet se po potrebi premjesti na mjesta za jedan predmet."""
    postavi_tab_blokova(sheet)
    df = _load_worksheet_df(sheet.worksheet(BLOKOVI_TAB))
    grupe = grupe_programa(df_grupe, program)
    d = _datum(datum)
    predmet = str(predmet or "").strip().upper()
    nastavnik = str(nastavnik or "").strip()
    dan = plan_programa(df, grupe, [d]).get(d, {})
    po_t = dan.get(predmet, {})
    if nastavnik not in po_t.values():
        raise ValueError("Možete vratiti samo svoj datum.")
    for t in [t for t, v in po_t.items() if v == nastavnik]:
        po_t[t] = ""
    if not any(po_t.values()):
        dan.pop(predmet)
    postavi_dan(sheet, grupe, d, dan)


def upisi_event_id_bloka(sheet, blok_id: str, event_id: str) -> None:
    """Zapamti ID eventa koji je push napravio u Google kalendaru (da update/delete pogodi taj event,
    a ne da nastaju duplikati). Koristi ga Apps Script push — v. brief §7.5."""
    ws = sheet.worksheet(BLOKOVI_TAB)
    _azuriraj_polja(ws, _red_bloka(ws, blok_id), {"event_id": str(event_id or "")}, ws.row_values(1))


# --- uređivanje / brisanje grupa Upisa ---

def _red_grupe(ws, grupa_id: str) -> int:
    """Broj retka grupe u tabu (čita se svježe — ne oslanja se na stari _row)."""
    ids = [str(v).strip() for v in ws.col_values(1)]
    if str(grupa_id) not in ids[1:]:
        raise ValueError(f"Grupa {grupa_id} nije pronađena u tabu Grupe (možda je već obrisana).")
    return ids.index(str(grupa_id)) + 1


def uredi_grupu(sheet, grupa_id: str, polja: dict) -> None:
    """Promjena dana/vremena/učionice/kapaciteta/profesora postojeće grupe (po grupa_id). Upisuju se samo
    stupci koji u tabu Grupe postoje — razdoblje ide u Razdoblja_termina (spremi_razdoblje)."""
    ws = sheet.worksheet("Grupe")
    headers = ws.row_values(1)
    red = _red_grupe(ws, grupa_id)
    polja = {k: (v.isoformat() if isinstance(v, date) else ("" if v is None else v))
             for k, v in polja.items() if k in headers}
    _azuriraj_polja(ws, red, polja, headers)


def brisanje_grupe_dozvoljeno(grupa_id: str, df_rezervacije, df_termini) -> tuple:
    """(True, '') ako grupa nema aktivnih rezervacija ni održanih (evidentiranih) termina;
    inače (False, razlog) — tada se grupa arhivira umjesto brisanja, da se ne izgubi povijest."""
    razlozi = []
    if df_rezervacije is not None and not df_rezervacije.empty and "grupa_id" in df_rezervacije.columns:
        r = df_rezervacije[(df_rezervacije["grupa_id"].astype(str) == str(grupa_id))
                           & (df_rezervacije["status"].astype(str) != "Otkazano")]
        if len(r):
            razlozi.append(f"{len(r)} učenika s rezervacijom (otkaži ih ili premjesti termin)")
    if df_termini is not None and not df_termini.empty and "grupa_id" in df_termini.columns:
        t = df_termini[df_termini["grupa_id"].astype(str) == str(grupa_id)]
        if len(t):
            razlozi.append(f"{len(t)} održanih termina s evidencijom dolazaka")
    return (not razlozi), "; ".join(razlozi)


def obrisi_grupu(sheet, grupa_id: str) -> None:
    ws = sheet.worksheet("Grupe")
    ws.delete_rows(_red_grupe(ws, grupa_id))


# ============================================================
# 🧭 TRAKA STATUSA UČENIKA (2.10.2026.): Prijava → Potvrdio → Nacrt → Solo → Mail → Plaćeno
# Korak učenika = korak njegovog predmeta koji je NAJMANJE odmakao (tamo treba nešto napraviti).
# Vanjski predmeti (Ivica/Mirela), instrukcije i otkazani se ne broje.
# ============================================================
KORACI_UCENIKA = ["Prijava", "Potvrdio", "Nacrt", "Solo", "Mail", "Plaćeno"]


def korak_predmeta(red, dok_po_retku: dict):
    """0..5 (indeks u KORACI_UCENIKA) ili None ako se predmet ne prati na traci.
    20.10.2026.: Instrukcije se NIKAD ne prate na traci (nemaju ponudu iz prijave — naplata ide po
    održanim terminima), pa ni dok im je status „Čeka poziv”."""
    if str(red.get("program_tip", "") or "").strip() == "Instrukcije":
        return None
    s = stanje_predmeta(red, dok_po_retku)
    kod = s["kod"]
    if kod in ("neaktivan", "vanjski", "instrukcije"):
        return None
    if kod in ("placeno", "gotovina"):
        return 5
    if kod == "poslano":
        dok = dok_po_retku.get(str(red.get("redak_id", "") or "").strip()) or {}
        return 4 if str(dok.get("mail_poslan", "") or "").strip().lower() in ("da", "true", "1") else 3
    if kod in ("financije", "greska", "ide", "ceka_solo"):
        return 2
    if kod == "ugasen":
        return 1
    status = str(red.get("status_kontakta", "") or "").strip()
    return 1 if status == "Potvrdio" else 0


def korak_ucenika(prijave_uc: pd.DataFrame, dok_po_retku: dict) -> dict | None:
    """{'korak': 0..5, 'po_predmetu': [(oznaka, korak)], 'n_iza': koliko predmeta je na tom (najnižem) koraku}
    ili None ako učenik nema praćenih predmeta."""
    if prijave_uc is None or prijave_uc.empty:
        return None
    po = []
    for _, r in prijave_uc.iterrows():
        k = korak_predmeta(r, dok_po_retku)
        if k is not None:
            po.append((r, k))
    if not po:
        return None
    najmanji = min(k for _, k in po)
    return {"korak": najmanji, "po_predmetu": po, "n_iza": sum(1 for _, k in po if k == najmanji)}


def html_trake_statusa(korak: int) -> str:
    """Traka Prijava → … → Plaćeno: gotovi koraci zeleni, trenutni (sljedeći za napraviti) narančasti."""
    dijelovi = []
    for i, naziv in enumerate(KORACI_UCENIKA):
        if i < korak or korak == len(KORACI_UCENIKA) - 1:
            stil, znak = "background:#16a34a;color:#fff", "✓ "
        elif i == korak:
            stil, znak = "background:#f59e0b;color:#111;font-weight:700", "● "
        else:
            stil, znak = "background:#e5e7eb;color:#555", ""
        dijelovi.append(f"<span style='{stil};padding:3px 9px;border-radius:12px;font-size:0.8rem;"
                        f"white-space:nowrap'>{znak}{naziv}</span>")
    return ("<div style='display:flex;flex-wrap:wrap;gap:4px;align-items:center;margin:2px 0 6px 0'>"
            + "<span style='color:#888'>→</span>".join(dijelovi) + "</div>")


# ============================================================
# 👩‍🏫 DODJELE · 💰 HONORARI · 📦 PAKETI SATI · 📅 ZAKAZANI TERMINI I OTKAZIVANJE · 📲 PODSJETNICI
# (3.10.2026., Cakijeve odluke 2.–3.10.):
#   - profesor vidi samo učenike koji su mu DODIJELJENI (tab Dodjele) i samo dopuštena polja;
#     kontakt samo ako admin dopusti (radi prvog dogovora); dodjeljuju samo admini (Caki, Neira)
#   - bilješka sa sata = Instrukcije_termini.napomena_javna → vidi je i roditelj u Moj CAKI
#   - honorar profesora po pravilima (tab Honorari: po satu / po terminu / % cijene, vrijedi_od),
#     admin smije ručno prepisati iznos na terminu (honorar_termina); profesor vidi samo svoj iznos
#   - paketi sati unaprijed (tab Paketi_sati): termin se skida s paketa umjesto da ide u obračun
#   - status termina: Zakazan / Održan / Otkazan na vrijeme / Otkazan kasno / Nije došao / Nadoknada
#   - podsjetnik dan prije (pripremljena WhatsApp poruka — šalje admin)
# Sve funkcije su čiste (DataFrame → podaci) osim onih koje pišu u Sheet (imaju `sheet` kao 1. argument).
# ============================================================

DODJELE_TAB = "Dodjele"
DODJELE_HEADERS = ["dodjela_id", "ucenik_id", "ime_djeteta", "profesor", "predmet", "od", "do",
                   "kontakt_dopusten", "napomena_za_profesora", "dodijelio", "azurirano"]
HONORARI_TAB = "Honorari"
HONORARI_HEADERS = ["honorar_id", "profesor", "vrsta", "nacin", "iznos", "vrijedi_od", "aktivan", "napomena"]
HONORAR_VRSTE = ["Sve instrukcije", "Individualno", "Grupa", "Online", "Grupni sat (Upisi/Matura)"]
HONORAR_NACINI = ["Po satu", "Po terminu", "Postotak od cijene"]
PAKETI_TAB = "Paketi_sati"
PAKETI_HEADERS = ["paket_id", "ucenik_id", "ime_djeteta", "predmet", "sati", "datum_kupnje", "vrijedi_do",
                  "cijena", "status", "napomena"]
INSTRUKCIJE_STUPCI_V2 = ["status_termina", "vrijeme", "paket_id", "honorar_termina", "kreirano"]

STATUSI_TERMINA = ["Održan", "Zakazan", "Otkazan na vrijeme", "Otkazan kasno", "Nije došao", "Nadoknada"]
OZNAKE_STATUSA_TERMINA = {
    "Održan": "✅ Održan", "Zakazan": "📅 Zakazan", "Otkazan na vrijeme": "↩️ Otkazan na vrijeme (bez naplate)",
    "Otkazan kasno": "⏰ Otkazan kasno (< 24 h — naplaćuje se)", "Nije došao": "🚫 Nije došao (naplaćuje se)",
    "Nadoknada": "🔁 Nadoknada (bez naplate)",
}
OTKAZ_SATI = 12   # 21.10.2026. (Cakijeva odluka, prije 24): otkazivanje kasnije od toga = naplaćuje se
ROK_ISPRAVKA_SATI = 24   # koliko dugo profesor smije sam ispraviti ili obrisati upisani termin
# Izbornik vremena početka termina — brže i bez tipfelera nego slobodan upis (Cakijev zahtjev)
VREMENA_TERMINA = [f"{h:02d}:{m:02d}" for h in range(8, 22) for m in (0, 15, 30, 45)
                   if not (h == 21 and m > 30)]


def vrijeme_unosa(red):
    """Kad je termin UPISAN (stupac `kreirano`). Za stare retke bez tog stupca uzima se datum
    termina (+ vrijeme ako postoji) — tako rok ispravka radi i unatrag."""
    g = (lambda k: _cisto(red.get(k) if hasattr(red, "get") else "").strip())
    t = g("kreirano")
    for oblik_ in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(t, oblik_)
        except ValueError:
            continue
    d = _datum(prikazi_datum(red.get("datum") if hasattr(red, "get") else None))
    if not d:
        return None
    v = g("vrijeme")
    try:
        h, m = [int(x) for x in v.replace(".", ":").split(":")[:2]]
    except (ValueError, IndexError):
        h, m = 23, 59
    return datetime(d.year, d.month, d.day, min(h, 23), min(m, 59))


def smije_ispraviti_termin(red, nastavnik: str = "", sada=None, rok_sati: int = ROK_ISPRAVKA_SATI):
    """(smije, razlog). Profesor: samo svoj termin, u roku od `rok_sati` i dok nije obračunat.
    Admin (nastavnik='') smije uvijek osim kad je termin već obračunat/otpisan."""
    g = (lambda k: _cisto(red.get(k) if hasattr(red, "get") else "").strip())
    if g("status_obracuna") in ("Obračunato", "Otpisano"):
        return False, "Termin je već obračunat — prvo odbaci njegov dokument u 💶 Financije."
    if not nastavnik:
        return True, ""
    if g("nastavnik") != nastavnik:
        return False, "Možete mijenjati samo svoje termine."
    upisan = vrijeme_unosa(red)
    sada = sada or sada_zagreb().replace(tzinfo=None)
    if upisan and (sada - upisan).total_seconds() > rok_sati * 3600:
        return False, (f"Ispravak je moguć {rok_sati} h nakon upisa termina. Za kasniji ispravak "
                       "javite se adminu (Caki ili Neira).")
    return True, ""


def smije_obrisati_termin(red, nastavnik: str = "", sada=None, rok_sati: int = ROK_ISPRAVKA_SATI):
    """(smije, razlog) za BRISANJE krivo upisanog termina.
    2.12.2026. (Cakijev zahtjev, varijanta B): svoj 📅 Zakazan termin profesor smije obrisati
    BILO KAD — zakazan termin se ne naplaćuje (status_obracuna „Zakazano"), pa brisanje nema
    financijski učinak. Za sve ostale statuse (Održan, Nije došao…) vrijedi isto pravilo kao za
    ispravak: svoj termin, u roku od `rok_sati` od upisa, dok nije obračunat.
    Povod: 4.11.2026. dupli „Zakazan" uz već upisan „Održan" nije se mogao maknuti nakon 24 h.
    NAPOMENA: O22 (2.12.2026.) predviđa poništavanje umjesto brisanja — ovo je privremeno pravilo
    dok se ne izvede O23."""
    g = (lambda k: _cisto(red.get(k) if hasattr(red, "get") else "").strip())
    if nastavnik and g("status_termina") == "Zakazan":
        if g("status_obracuna") in ("Obračunato", "Otpisano"):
            return False, "Termin je već obračunat — prvo odbaci njegov dokument u 💶 Financije."
        if g("nastavnik") != nastavnik:
            return False, "Možete mijenjati samo svoje termine."
        return True, ""
    return smije_ispraviti_termin(red, nastavnik, sada=sada, rok_sati=rok_sati)


POLJA_ISPRAVKA = ("datum", "vrijeme", "duljina_min", "oblik", "broj_ucenika_u_grupi", "predmet",
                  "stupanj_skolovanja", "status_termina", "napomena_javna", "napomena_interna",
                  "placeno_oznaka_prof")


def uredi_termin_instrukcija(sheet, termin_id: str, polja: dict, nastavnik: str = "",
                             rok_sati: int = ROK_ISPRAVKA_SATI, preracunaj: bool = True) -> dict:
    """21.10.2026. (Cakijev zahtjev): ispravak svakog detalja upisanog termina.
    Profesor (nastavnik zadan) smije svoj termin unutar `rok_sati`; admin (nastavnik='') uvijek.
    Kad se promijeni oblik/predmet/duljina, ponovno se računaju šifra i cijena; kad se promijeni
    status ili plaćanje, ponovno se računa status obračuna. Vraća upisana polja."""
    ws = sheet.worksheet("Instrukcije_termini")
    headers = ws.row_values(1)
    df = _load_worksheet_df(ws)
    red = df[df["termin_id"].astype(str) == str(termin_id)]
    if red.empty:
        raise ValueError("Termin nije pronađen — osvježi stranicu.")
    r = red.iloc[0]
    smije, razlog = smije_ispraviti_termin(r, nastavnik, rok_sati=rok_sati)
    if not smije:
        raise ValueError(razlog)
    # 3.11.2026.: admin (nastavnik='') smije promijeniti i profesora termina; profesor ne
    dopusteno = POLJA_ISPRAVKA + (("nastavnik",) if not nastavnik else ())
    novo = {k: v for k, v in polja.items() if k in dopusteno and v is not None}
    if "nastavnik" in novo and not str(novo["nastavnik"]).strip():
        del novo["nastavnik"]
    if not novo:
        return {}
    if "status_termina" in novo and novo["status_termina"] not in STATUSI_TERMINA:
        raise ValueError("Nepoznat status termina.")
    spojeno = {k: _cisto(r.get(k)).strip() for k in POLJA_ISPRAVKA}
    spojeno.update({k: str(v) for k, v in novo.items()})
    if preracunaj and "status_obracuna" in headers:
        gotovina = spojeno["placeno_oznaka_prof"] == PLACENO_GOTOVINOM
        if {"oblik", "predmet", "duljina_min"} & set(novo):
            try:
                df_cjenik = load_cjenik(sheet)
                sifra_nova = odredi_sifru_instrukcije(spojeno["oblik"], spojeno["predmet"], df_cjenik)
                novo["sifra"] = sifra_nova
                cijena = izracunaj_cijenu_termina(df_cjenik, sifra_nova, spojeno["duljina_min"])
                if cijena is not None:
                    novo["cijena_termina"] = float(cijena)
            except Exception:
                pass          # cjenik nije dostupan → cijena ostaje kakva je bila
        novo["status_obracuna"] = obracun_za_status(spojeno["status_termina"], gotovina,
                                                    _cisto(r.get("paket_id")).strip())
    _azuriraj_polja(ws, int(r["_row"]), {k: v for k, v in novo.items() if k in headers or k in POLJA_ISPRAVKA},
                    headers)
    return novo


STATUSI_TERMINA_OTKAZANI = ("Otkazan na vrijeme", "Otkazan kasno")


def isti_termini(df_instr, ucenik_id: str, datum, vrijeme: str = "", bez_id: str = "") -> pd.DataFrame:
    """3.11.2026.: termini istog učenika na isti dan (i u isto vrijeme, ako je zadano), bez otkazanih.
    Služi za upozorenje „ovaj termin već postoji" — da se slučajno ne upiše dvaput."""
    if df_instr is None or getattr(df_instr, "empty", True) or "ucenik_id" not in df_instr.columns:
        return pd.DataFrame()
    d = _datum(datum)
    if d is None:
        return pd.DataFrame()
    df = df_instr[df_instr["ucenik_id"].astype(str).str.strip() == str(ucenik_id).strip()]
    if df.empty:
        return df
    maska = df["datum"].apply(_datum) == d
    if vrijeme and "vrijeme" in df.columns:
        v = str(vrijeme).strip().lstrip("0")
        maska &= df["vrijeme"].astype(str).str.strip().str.lstrip("0").isin(["", v])
    if "status_termina" in df.columns:
        maska &= ~df["status_termina"].astype(str).isin(STATUSI_TERMINA_OTKAZANI)
    if bez_id and "termin_id" in df.columns:
        maska &= df["termin_id"].astype(str) != str(bez_id)
    return df[maska]


def obrisi_termin_instrukcija(sheet, termin_id: str, nastavnik: str = "",
                              rok_sati: int = ROK_ISPRAVKA_SATI) -> None:
    """Brisanje krivo upisanog termina: profesor svoj i u roku (Zakazan bilo kad, v. smije_obrisati_termin),
    admin bilo koji (osim obračunatog)."""
    ws = sheet.worksheet("Instrukcije_termini")
    df = _load_worksheet_df(ws)
    red = df[df["termin_id"].astype(str) == str(termin_id)]
    if red.empty:
        raise ValueError("Termin nije pronađen — osvježi stranicu.")
    r = red.iloc[0]
    smije, razlog = smije_obrisati_termin(r, nastavnik, rok_sati=rok_sati)
    if not smije:
        raise ValueError(razlog)
    ws.delete_rows(int(r["_row"]))
# Termini koji se NE naplaćuju — status_obracuna izvan STATUSI_ZA_OBRACUN, pa ih ni Apps Script
# (mjesečni obračun) ni jednokratni obračun nikad ne uzimaju.
STATUSI_BEZ_NAPLATE = {
    "Zakazan": "Zakazano",
    "Otkazan na vrijeme": "Otkazano – bez naplate",
    "Nadoknada": "Nadoknada – bez naplate",
}
STATUS_OBRACUNA_PAKET = "Iz paketa"
STATUSI_TERMINA_ODRADJENI = ("", "Održan", "Otkazan kasno", "Nije došao", "Nadoknada")   # ulaze u izvještaj
STATUSI_TERMINA_S_HONORAROM = ("", "Održan", "Otkazan kasno", "Nije došao", "Nadoknada")
STATUSI_TERMINA_PRIHOD = ("", "Održan", "Otkazan kasno", "Nije došao")
GRUPNI_SAT_MIN_ZADANO = 90


def _id(prefiks: str) -> str:
    return prefiks + "".join(random.choices(string.ascii_lowercase + string.digits, k=8))


def _datum(v):
    """'2026-10-03', '2026-10-03 17:00', date → date ili None."""
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v or "").strip()
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        try:
            return date(int(m[1]), int(m[2]), int(m[3]))
        except ValueError:
            return None
    m = re.match(r"(\d{1,2})[./](\d{1,2})[./](\d{4})", s)
    if m:
        try:
            return date(int(m[3]), int(m[2]), int(m[1]))
        except ValueError:
            return None
    return None


def _broj(v):
    """'27', '27,5', 27.5 → float ili None."""
    s = str(v if v is not None else "").strip().replace(",", ".")
    if s in ("", "nan", "None"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _osiguraj_tab_stupce(sheet, naziv: str, headers: list) -> bool:
    """Kreira tab s headerom ako ne postoji; postojećem doda stupce koji nedostaju (desni kraj). True = nešto dodano."""
    try:
        ws = sheet.worksheet(naziv)
    except gspread.exceptions.WorksheetNotFound:
        ws = sheet.add_worksheet(title=naziv, rows=500, cols=len(headers))
        ws.append_row(headers, value_input_option="RAW")
        return True
    postojeci = ws.row_values(1)
    nedostaju = [h for h in headers if h not in postojeci]
    if not nedostaju:
        return False
    if ws.col_count < len(postojeci) + len(nedostaju):
        ws.add_cols(len(postojeci) + len(nedostaju) - ws.col_count)
    ws.update(range_name=gspread.utils.rowcol_to_a1(1, len(postojeci) + 1), values=[nedostaju],
              value_input_option="RAW")
    return True


def postavi_tabove_dodjele(sheet) -> list:
    """⚙️ Jednokratno (sigurno ponoviti): tabovi Dodjele, Honorari, Paketi_sati + novi stupci instrukcija."""
    promjene = []
    for naziv, h in [(DODJELE_TAB, DODJELE_HEADERS), (HONORARI_TAB, HONORARI_HEADERS), (PAKETI_TAB, PAKETI_HEADERS)]:
        if _osiguraj_tab_stupce(sheet, naziv, h):
            promjene.append(naziv)
    try:
        if _osiguraj_tab_stupce(sheet, "Instrukcije_termini", INSTRUKCIJE_STUPCI_V2):
            promjene.append("Instrukcije_termini (status_termina, vrijeme, paket_id, honorar_termina)")
    except gspread.exceptions.WorksheetNotFound:
        pass
    return promjene


def tabovi_dodjele_postoje(sheet) -> bool:
    imena = {ws.title for ws in sheet.worksheets()}
    return {DODJELE_TAB, HONORARI_TAB, PAKETI_TAB} <= imena


# ---------------------------------------------------------------- 👩‍🏫 DODJELE

def load_dodjele(sheet) -> pd.DataFrame:
    return _load_opcionalno(sheet, DODJELE_TAB)


def dodjela_aktivna(red, danas: date) -> bool:
    od, do = _datum(red.get("od")), _datum(red.get("do"))
    return (od is None or od <= danas) and (do is None or do >= danas)


def aktivne_dodjele(df_dodjele: pd.DataFrame, danas: date, profesor: str = "", ucenik_id: str = "") -> pd.DataFrame:
    if df_dodjele is None or df_dodjele.empty or "profesor" not in df_dodjele.columns:
        return pd.DataFrame(columns=DODJELE_HEADERS)
    df = df_dodjele[df_dodjele.apply(lambda r: dodjela_aktivna(r, danas), axis=1)]
    if profesor:
        df = df[df["profesor"].astype(str) == profesor]
    if ucenik_id:
        df = df[df["ucenik_id"].astype(str) == str(ucenik_id)]
    return df


def dodaj_dodjelu(sheet, ucenik_id: str, ime_djeteta: str, profesor: str, predmet: str = "",
                  kontakt_dopusten: bool = False, napomena_za_profesora: str = "", od=None, do=None,
                  dodijelio: str = "admin") -> str:
    """Novi red u Dodjele. Ista aktivna dodjela (učenik + profesor + predmet) se ne duplicira."""
    if not str(ucenik_id).strip() or not str(profesor).strip():
        raise ValueError("Odaberi učenika i profesora.")
    _osiguraj_tab_stupce(sheet, DODJELE_TAB, DODJELE_HEADERS)
    ws = sheet.worksheet(DODJELE_TAB)
    danas = sada_zagreb().date()
    postojece = aktivne_dodjele(_load_worksheet_df(ws), danas, profesor, ucenik_id)
    if not postojece.empty and (postojece["predmet"].astype(str).str.lower() == str(predmet).lower()).any():
        raise ValueError(f"{ime_djeteta} je već dodijeljen/a profesoru {profesor}"
                         + (f" za {predmet}" if predmet else "") + ".")
    dodjela_id = _id("DJ-")
    _dodaj_red_po_nazivu(ws, {
        "dodjela_id": dodjela_id, "ucenik_id": str(ucenik_id), "ime_djeteta": str(ime_djeteta),
        "profesor": str(profesor), "predmet": str(predmet or ""),
        "od": str(od or danas), "do": str(do or ""),
        "kontakt_dopusten": "Da" if kontakt_dopusten else "Ne",
        "napomena_za_profesora": str(napomena_za_profesora or "")[:1000],
        "dodijelio": str(dodijelio), "azurirano": sada_zagreb().strftime("%Y-%m-%d %H:%M"),
    })
    return dodjela_id


def azuriraj_dodjelu(sheet, dodjela_id: str, polja: dict):
    """Promjena dopuštenja kontakta, napomene ili kraja dodjele (do = datum)."""
    ws = sheet.worksheet(DODJELE_TAB)
    df = _load_worksheet_df(ws)
    red = df[df["dodjela_id"] == dodjela_id]
    if red.empty:
        raise ValueError("Dodjela nije pronađena — osvježi stranicu.")
    dopusteno = {k: v for k, v in polja.items() if k in ("kontakt_dopusten", "napomena_za_profesora", "do", "predmet")}
    if "kontakt_dopusten" in dopusteno and not isinstance(dopusteno["kontakt_dopusten"], str):
        dopusteno["kontakt_dopusten"] = "Da" if dopusteno["kontakt_dopusten"] else "Ne"
    dopusteno["azurirano"] = sada_zagreb().strftime("%Y-%m-%d %H:%M")
    _azuriraj_polja(ws, int(red.iloc[0]["_row"]), {k: str(v) for k, v in dopusteno.items()})


def zavrsi_dodjelu(sheet, dodjela_id: str):
    """Dodjela vrijedi do jučer → profesor odmah više ne vidi učenika."""
    azuriraj_dodjelu(sheet, dodjela_id, {"do": str(sada_zagreb().date() - timedelta(days=1))})


POLJA_ZA_PROFESORA = ["ucenik_id", "ime_djeteta", "skola", "predmet", "napomena_za_profesora"]
POLJA_KONTAKTA = ["ime_roditelja", "mobitel_roditelja", "mobitel_djeteta"]


def ucenici_profesora(df_dodjele: pd.DataFrame, df_ucenici: pd.DataFrame, profesor: str, danas: date) -> pd.DataFrame:
    """Što profesor smije vidjeti: samo dodijeljeni učenici, samo dopuštena polja.
    Kontakt (roditelj + mobiteli) samo kad je kontakt_dopusten = Da. Nikad mailovi, cijene, financije."""
    stupci = POLJA_ZA_PROFESORA + ["kontakt_dopusten"] + POLJA_KONTAKTA
    dod = aktivne_dodjele(df_dodjele, danas, profesor=profesor)
    if dod.empty:
        return pd.DataFrame(columns=stupci)
    uc = {} if df_ucenici is None or df_ucenici.empty else \
        {str(r["ucenik_id"]): r for _, r in df_ucenici.iterrows()}
    redovi = {}
    for _, d in dod.iterrows():
        uid = str(d["ucenik_id"])
        u = uc.get(uid, {})
        r = redovi.setdefault(uid, {
            "ucenik_id": uid, "ime_djeteta": str(u.get("ime_djeteta", "") or d.get("ime_djeteta", "")),
            "skola": str(u.get("skola", "") or ""), "predmet": [], "napomena_za_profesora": [],
            "kontakt_dopusten": "Ne", **{k: "" for k in POLJA_KONTAKTA}})
        if str(d.get("predmet", "") or "") and d["predmet"] not in r["predmet"]:
            r["predmet"].append(str(d["predmet"]))
        if str(d.get("napomena_za_profesora", "") or "").strip():
            r["napomena_za_profesora"].append(str(d["napomena_za_profesora"]).strip())
        if str(d.get("kontakt_dopusten", "")) == "Da":
            r["kontakt_dopusten"] = "Da"
            for k in POLJA_KONTAKTA:
                r[k] = str(u.get(k, "") or "")
    out = pd.DataFrame([dict(r, predmet=", ".join(r["predmet"]),
                             napomena_za_profesora=" · ".join(r["napomena_za_profesora"])) for r in redovi.values()])
    return out[stupci].sort_values("ime_djeteta").reset_index(drop=True)


# ---------------------------------------------------------------- 🔎 stupanj za filter Učenici

STUPANJ_KRATICE = {"Osnovna škola": "OŠ", "Srednja škola": "SŠ", "Fakultet": "Fakultet"}


def najnoviji_stupanj(df_prijave: pd.DataFrame) -> dict:
    """ucenik_id → 'OŠ' / 'SŠ' / 'Fakultet' iz NAJNOVIJE prijave koja ima stupanj (dijete raste:
    stara prijava ostaje OŠ, nova je SŠ). Matura i Upisi bez stupnja: Matura = SŠ, Upisi = OŠ."""
    out = {}
    if df_prijave is None or df_prijave.empty:
        return out
    df = df_prijave.copy()
    df["_t"] = df.get("timestamp_prijave", pd.Series("", index=df.index)).apply(
        lambda v: _datum(v) or date(1900, 1, 1))
    df = df.reset_index(drop=True).reset_index().sort_values(["_t", "index"], kind="stable")
    for _, r in df.iterrows():
        st_ = str(r.get("stupanj_skolovanja", "") or "").strip()
        tip = str(r.get("program_tip", "") or "").strip()
        if not st_:
            st_ = "Srednja škola" if tip == "Matura" else ("Osnovna škola" if tip == "Upisi" or r.get("komponenta") else "")
        if st_:
            out[str(r["ucenik_id"])] = STUPANJ_KRATICE.get(st_, st_)
    return out


# ---------------------------------------------------------------- 📦 PAKETI SATI

def load_paketi(sheet) -> pd.DataFrame:
    return _load_opcionalno(sheet, PAKETI_TAB)


def dodaj_paket(sheet, ucenik_id: str, ime_djeteta: str, sati, predmet: str = "", datum_kupnje=None,
                vrijedi_do=None, cijena=None, napomena: str = "") -> str:
    sati_f = _broj(sati)
    if not sati_f or sati_f <= 0:
        raise ValueError("Broj sati paketa mora biti veći od 0.")
    _osiguraj_tab_stupce(sheet, PAKETI_TAB, PAKETI_HEADERS)
    paket_id = _id("PK-")
    _dodaj_red_po_nazivu(sheet.worksheet(PAKETI_TAB), {
        "paket_id": paket_id, "ucenik_id": str(ucenik_id), "ime_djeteta": str(ime_djeteta),
        "predmet": str(predmet or ""), "sati": sati_f, "datum_kupnje": str(datum_kupnje or sada_zagreb().date()),
        "vrijedi_do": str(vrijedi_do or ""), "cijena": "" if cijena in (None, "") else float(cijena),
        "status": "Aktivan", "napomena": str(napomena or ""),
    })
    return paket_id


def zatvori_paket(sheet, paket_id: str):
    ws = sheet.worksheet(PAKETI_TAB)
    df = _load_worksheet_df(ws)
    red = df[df["paket_id"] == paket_id]
    if red.empty:
        raise ValueError("Paket nije pronađen.")
    _azuriraj_polja(ws, int(red.iloc[0]["_row"]), {"status": "Zatvoren"})


def _iskoristeno_min(df_instr: pd.DataFrame, paket_id: str) -> float:
    if df_instr is None or df_instr.empty or "paket_id" not in df_instr.columns:
        return 0.0
    t = df_instr[(df_instr["paket_id"].astype(str) == paket_id)
                 & (df_instr.get("status_obracuna", pd.Series("", index=df_instr.index)) == STATUS_OBRACUNA_PAKET)]
    return float(sum(_broj(v) or 0 for v in t["duljina_min"]))


def stanje_paketa(df_paketi: pd.DataFrame, df_instr: pd.DataFrame, ucenik_id: str) -> list:
    """Paketi učenika s potrošnjom: [{paket_id, predmet, sati, iskoristeno_h, preostalo_h, vrijedi_do, status, datum_kupnje}]."""
    if df_paketi is None or df_paketi.empty or "ucenik_id" not in df_paketi.columns:
        return []
    out = []
    for _, p in df_paketi[df_paketi["ucenik_id"].astype(str) == str(ucenik_id)].iterrows():
        sati = _broj(p.get("sati")) or 0
        isk = round(_iskoristeno_min(df_instr, str(p["paket_id"])) / 60, 2)
        out.append({"paket_id": str(p["paket_id"]), "predmet": str(p.get("predmet", "") or ""), "sati": sati,
                    "iskoristeno_h": isk, "preostalo_h": round(sati - isk, 2),
                    "vrijedi_do": str(p.get("vrijedi_do", "") or ""), "status": str(p.get("status", "") or "Aktivan"),
                    "datum_kupnje": str(p.get("datum_kupnje", "") or "")})
    return out


def paket_za_termin(df_paketi: pd.DataFrame, df_instr: pd.DataFrame, ucenik_id: str, predmet: str,
                    datum, duljina_min) -> str:
    """Aktivan paket koji pokriva termin (predmet prazan = svi predmeti; najstariji prvi). '' = nema."""
    d = _datum(datum)
    trebam = _broj(duljina_min) or 0
    kandidati = []
    for p in stanje_paketa(df_paketi, df_instr, ucenik_id):
        if p["status"] != "Aktivan":
            continue
        if p["predmet"] and str(p["predmet"]).strip().lower() != str(predmet or "").strip().lower():
            continue
        kupljen, vrijedi = _datum(p["datum_kupnje"]), _datum(p["vrijedi_do"])
        if d and ((kupljen and kupljen > d) or (vrijedi and vrijedi < d)):
            continue
        if p["preostalo_h"] * 60 + 1e-9 >= trebam:
            kandidati.append((kupljen or date(1900, 1, 1), p["paket_id"]))
    return sorted(kandidati)[0][1] if kandidati else ""


def portal_paketi(df_paketi: pd.DataFrame, df_instr: pd.DataFrame, ucenik_id: str) -> pd.DataFrame:
    stanje = stanje_paketa(df_paketi, df_instr, ucenik_id)
    if not stanje:
        return pd.DataFrame()
    return pd.DataFrame([{
        "Paket": f"{p['sati']:g} h" + (f" · {p['predmet']}" if p["predmet"] else ""),
        "Kupljen": prikazi_datum(p["datum_kupnje"]), "Iskorišteno (h)": p["iskoristeno_h"],
        "Preostalo (h)": p["preostalo_h"], "Vrijedi do": prikazi_datum(p["vrijedi_do"]) if p["vrijedi_do"] else "—",
        "Status": p["status"]} for p in stanje])


# ---------------------------------------------------------------- 📅 STATUS TERMINA

def obracun_za_status(status_termina: str, gotovina: bool = False, paket_id: str = "") -> str:
    """status_obracuna za novi status termina (prije obračuna)."""
    if status_termina in STATUSI_BEZ_NAPLATE:
        return STATUSI_BEZ_NAPLATE[status_termina]
    if gotovina:
        return STATUS_OBRACUNA_GOTOVINA
    if paket_id:
        return STATUS_OBRACUNA_PAKET
    return "Neobračunato"


def promijeni_status_termina(sheet, termin_id: str, novi_status: str, biljeska: str | None = None,
                             nastavnik: str = "", placanje: str | None = None) -> str:
    """Zakazan → Održan / Otkazan… (ili ispravak statusa). Obračunati termin se ne mijenja.
    Kad termin postaje naplativ, prvo pokuša skinuti s paketa. nastavnik = samo svoj termin.

    21.10.2026.: `placanje` = što je profesor označio kad je zakazani termin prebacio u Održan:
    PLACENO_GOTOVINOM (plaćeno njemu na satu) ili "Ne" (ide na obračun). None = ne mijenja se.
    Gotovinu smije upisati samo profesor s ovlaštenjem — portal nedopuštenu gotovinu pretvara u
    "Ne" + internu napomenu za admina, pa se ovdje ne provjerava ponovno."""
    if novi_status not in STATUSI_TERMINA:
        raise ValueError("Nepoznat status termina.")
    ws = sheet.worksheet("Instrukcije_termini")
    headers = ws.row_values(1)
    df = _load_worksheet_df(ws)
    red = df[df["termin_id"] == termin_id]
    if red.empty:
        raise ValueError("Termin nije pronađen — osvježi stranicu.")
    r = red.iloc[0]
    if nastavnik and str(r["nastavnik"]) != nastavnik:
        raise ValueError("Možete mijenjati samo svoje termine.")
    if str(r.get("status_obracuna", "")) in ("Obračunato", "Otpisano"):
        raise ValueError("Termin je već obračunat — promjenu radi admin u 💶 Financije.")
    if novi_status not in ("Zakazan", "Otkazan na vrijeme") and (_datum(r["datum"]) or date.max) > sada_zagreb().date():
        raise ValueError("Termin je u budućnosti — može biti samo Zakazan ili Otkazan na vrijeme.")
    polja = {"status_termina": novi_status}
    if placanje is not None and "placeno_oznaka_prof" in headers:
        polja["placeno_oznaka_prof"] = PLACENO_GOTOVINOM if str(placanje) == PLACENO_GOTOVINOM else "Ne"
    gotovina = str(polja.get("placeno_oznaka_prof", r.get("placeno_oznaka_prof", ""))) == PLACENO_GOTOVINOM
    paket_id = ""
    if novi_status not in STATUSI_BEZ_NAPLATE and not gotovina:
        paket_id = str(r.get("paket_id", "") or "")
        if not paket_id:
            paket_id = paket_za_termin(load_paketi(sheet), df, r["ucenik_id"], r.get("predmet", ""),
                                       r["datum"], r["duljina_min"])
    if "status_obracuna" in headers:
        polja["status_obracuna"] = obracun_za_status(novi_status, gotovina, paket_id)
    if "paket_id" in headers:
        polja["paket_id"] = paket_id if novi_status not in STATUSI_BEZ_NAPLATE else ""
    if paket_id and "nacin_naplate" in headers:
        polja["nacin_naplate"] = "Paket"
    elif "nacin_naplate" in headers and str(r.get("nacin_naplate", "")) == "Paket":
        polja["nacin_naplate"] = zadnji_nacin_naplate(df, r["ucenik_id"], r.get("predmet", ""))
    if biljeska is not None:
        polja["napomena_javna"] = str(biljeska)[:1000]
    _azuriraj_polja(ws, int(r["_row"]), {k: v for k, v in polja.items() if k in headers}, headers)
    return novi_status


def uredi_biljesku_sata(sheet, termin_id: str, javna: str, interna: str | None = None, nastavnik: str = "",
                        rok_dana: int | None = None):
    """📒 Bilješka sa sata (javna — vidi roditelj) i interna napomena. Profesor: samo svoj termin, u roku."""
    ws = sheet.worksheet("Instrukcije_termini")
    headers = ws.row_values(1)
    df = _load_worksheet_df(ws)
    red = df[df["termin_id"] == termin_id]
    if red.empty:
        raise ValueError("Termin nije pronađen — osvježi stranicu.")
    r = red.iloc[0]
    if nastavnik and str(r["nastavnik"]) != nastavnik:
        raise ValueError("Možete uređivati samo svoje termine.")
    if rok_dana is not None:
        d = _datum(r["datum"])
        if d and d < sada_zagreb().date() - timedelta(days=rok_dana):
            raise ValueError(f"Bilješku možete mijenjati najviše {rok_dana} dana nakon termina — javite se adminu.")
    polja = {"napomena_javna": str(javna or "")[:1000]}
    if interna is not None:
        polja["napomena_interna"] = str(interna)[:1000]
    _azuriraj_polja(ws, int(r["_row"]), polja, headers)


# ---------------------------------------------------------------- 📲 PODSJETNICI

PODSJETNIK_TEKST = ("Poštovani, podsjećamo: {kada} {vrijeme_tekst}{ime} ima instrukcije iz predmeta {predmet}"
                    "{profesor}. Ako trebate otkazati, javite nam najkasnije {sati} sati ranije — kasnije "
                    "otkazivanje se naplaćuje. Hvala! CAKI centar")


def podsjetnici_za_datum(df_instr: pd.DataFrame, df_ucenici: pd.DataFrame, datum: date, danas: date | None = None) -> list:
    """Zakazani termini na datum → [{termin_id, ime_djeteta, nastavnik, vrijeme, predmet, tekst, mobitel_roditelja,
    mobitel_djeteta}]. Ništa se ne šalje — admin klikne WhatsApp link."""
    if df_instr is None or df_instr.empty or "status_termina" not in df_instr.columns:
        return []
    danas = danas or sada_zagreb().date()
    t = df_instr[(df_instr["status_termina"] == "Zakazan") & (df_instr["datum"].apply(_datum) == datum)]
    uc = {} if df_ucenici is None or df_ucenici.empty else {str(r["ucenik_id"]): r for _, r in df_ucenici.iterrows()}
    kada = "sutra" if datum == danas + timedelta(days=1) else ("danas" if datum == danas else
                                                               f"{DANI_U_TJEDNU[datum.weekday()].lower()} {datum:%d.%m.}")
    out = []
    for _, r in t.sort_values("vrijeme" if "vrijeme" in t.columns else "datum").iterrows():
        u = uc.get(str(r["ucenik_id"]), {})
        vrijeme = str(r.get("vrijeme", "") or "").strip()
        tekst = PODSJETNIK_TEKST.format(
            kada=kada, vrijeme_tekst=f"u {vrijeme} " if vrijeme else "", ime=r["ime_djeteta"],
            predmet=str(r.get("predmet", "") or "—").lower() if r.get("predmet") else "—",
            profesor=f" (prof. {r['nastavnik']})" if str(r.get("nastavnik", "")).strip() else "", sati=OTKAZ_SATI)
        out.append({"termin_id": r["termin_id"], "ime_djeteta": r["ime_djeteta"], "nastavnik": r["nastavnik"],
                    "vrijeme": vrijeme, "predmet": str(r.get("predmet", "") or ""), "tekst": tekst,
                    "mobitel_roditelja": str(u.get("mobitel_roditelja", "") or ""),
                    "mobitel_djeteta": str(u.get("mobitel_djeteta", "") or "")})
    return out


# ---------------------------------------------------------------- 💰 HONORARI

def load_honorari(sheet) -> pd.DataFrame:
    return _load_opcionalno(sheet, HONORARI_TAB)


def dodaj_honorar(sheet, profesor: str, vrsta: str, nacin: str, iznos, vrijedi_od=None, napomena: str = "") -> str:
    if vrsta not in HONORAR_VRSTE or nacin not in HONORAR_NACINI:
        raise ValueError("Nepoznata vrsta ili način honorara.")
    iz = _broj(iznos)
    if iz is None or iz < 0 or (nacin == "Postotak od cijene" and iz > 100):
        raise ValueError("Iznos nije ispravan (postotak 0–100, ostalo ≥ 0 €).")
    _osiguraj_tab_stupce(sheet, HONORARI_TAB, HONORARI_HEADERS)
    hid = _id("HN-")
    _dodaj_red_po_nazivu(sheet.worksheet(HONORARI_TAB), {
        "honorar_id": hid, "profesor": profesor, "vrsta": vrsta, "nacin": nacin, "iznos": iz,
        "vrijedi_od": str(vrijedi_od or sada_zagreb().date()), "aktivan": "Da", "napomena": str(napomena or "")})
    return hid


def ugasi_honorar(sheet, honorar_id: str):
    ws = sheet.worksheet(HONORARI_TAB)
    df = _load_worksheet_df(ws)
    red = df[df["honorar_id"] == honorar_id]
    if red.empty:
        raise ValueError("Pravilo nije pronađeno.")
    _azuriraj_polja(ws, int(red.iloc[0]["_row"]), {"aktivan": "Ne"})


def pravilo_honorara(df_hon: pd.DataFrame, profesor: str, vrste: list, datum):
    """Najprikladnije pravilo: prva vrsta iz `vrste` koja ima pravilo, najnoviji vrijedi_od ≤ datum."""
    if df_hon is None or df_hon.empty or "profesor" not in df_hon.columns:
        return None
    d = _datum(datum) or date.max
    akt = df_hon["aktivan"].astype(str) if "aktivan" in df_hon.columns else pd.Series("Da", index=df_hon.index)
    df = df_hon[(df_hon["profesor"].astype(str) == profesor) & (akt != "Ne")]
    for vrsta in vrste:
        k = df[df["vrsta"] == vrsta]
        k = k[k["vrijedi_od"].apply(lambda v: (_datum(v) or date.min) <= d)]
        if not k.empty:
            k = k.assign(_od=k["vrijedi_od"].apply(lambda v: _datum(v) or date.min)).sort_values("_od", kind="stable")
            return k.iloc[-1].to_dict()
    return None


def _iznos_po_pravilu(pravilo: dict, minute: float, cijena_centi) -> int | None:
    iz = _broj(pravilo.get("iznos"))
    if iz is None:
        return None
    if pravilo["nacin"] == "Po satu":
        return int(round(iz * 100 * minute / 60))
    if pravilo["nacin"] == "Po terminu":
        return int(round(iz * 100))
    if cijena_centi is None:
        return None
    return int(round(cijena_centi * iz / 100))


def honorar_termina(red, df_hon: pd.DataFrame):
    """(centi, opis) za jedan termin instrukcija. None = nema pravila (admin upiše ručno)."""
    status = str(red.get("status_termina", "") or "")
    if status not in STATUSI_TERMINA_S_HONORAROM:
        return 0, "bez honorara (" + status.lower() + ")"
    rucno = u_cente(red.get("honorar_termina"))
    if rucno is not None and str(red.get("honorar_termina", "")).strip() not in ("", "nan"):
        return rucno, "ručno"
    oblik = str(red.get("oblik", "") or "")
    pravilo = pravilo_honorara(df_hon, str(red.get("nastavnik", "")),
                               [oblik, "Sve instrukcije"] if oblik in HONORAR_VRSTE else ["Sve instrukcije"], red.get("datum"))
    if not pravilo:
        return None, "nema pravila"
    iznos = _iznos_po_pravilu(pravilo, _broj(red.get("duljina_min")) or 0, u_cente(red.get("cijena_termina")))
    if iznos is None:
        return None, "nema cijene termina"
    iz = f"{_broj(pravilo['iznos']):g}".replace(".", ",")
    opis = {"Po satu": f"{iz} €/h", "Po terminu": f"{iz} €/termin",
            "Postotak od cijene": f"{iz} % cijene"}[pravilo["nacin"]]
    return iznos, opis


def minute_grupnog_sata(vrijeme) -> int:
    """'8,30-10,00' / '17:00–18:30' → 90; nepoznato → GRUPNI_SAT_MIN_ZADANO."""
    s = str(vrijeme or "").replace(",", ":").replace(".", ":")
    m = re.findall(r"(\d{1,2}):(\d{2})", s)
    if len(m) >= 2:
        a = int(m[0][0]) * 60 + int(m[0][1])
        b = int(m[1][0]) * 60 + int(m[1][1])
        if b > a:
            return b - a
    return GRUPNI_SAT_MIN_ZADANO


def honorar_grupnog_sata(profesor: str, datum, minute: int, df_hon: pd.DataFrame):
    pravilo = pravilo_honorara(df_hon, profesor, ["Grupni sat (Upisi/Matura)"], datum)
    if not pravilo or pravilo["nacin"] == "Postotak od cijene":
        return None, "nema pravila"
    return _iznos_po_pravilu(pravilo, minute, None), \
        f"{_broj(pravilo['iznos']):g} € {pravilo['nacin'].lower()}".replace(".", ",")


def zarada_instrukcija(df_instr: pd.DataFrame, df_hon: pd.DataFrame, godina: int, mjesec: int) -> pd.DataFrame:
    """📈 Po profesoru i predmetu: termini, sati, prihod (cijena naplativih termina), honorar, razlika.
    Prihod iz paketa računa se po cijeni termina (približno)."""
    stupci = ["Profesor", "Predmet", "Termina", "Sati", "Prihod (€)", "Honorar (€)", "Razlika (€)", "Bez pravila"]
    if df_instr is None or df_instr.empty:
        return pd.DataFrame(columns=stupci)
    t = df_instr[df_instr["datum"].apply(lambda v: _u_mjesecu(v, godina, mjesec))]
    if "status_termina" in t.columns:
        t = t[t["status_termina"].fillna("").isin(STATUSI_TERMINA_ODRADJENI)]
    redovi = {}
    for _, r in t.iterrows():
        k = (str(r["nastavnik"]), str(r.get("predmet", "") or "—"))
        x = redovi.setdefault(k, {"Termina": 0, "min": 0.0, "prihod": 0, "honorar": 0, "bez": 0})
        x["Termina"] += 1
        x["min"] += _broj(r.get("duljina_min")) or 0
        if str(r.get("status_termina", "") or "") in STATUSI_TERMINA_PRIHOD \
                and str(r.get("status_obracuna", "")) != "Otpisano":
            x["prihod"] += u_cente(r.get("cijena_termina")) or 0
        h, _ = honorar_termina(r, df_hon)
        if h is None:
            x["bez"] += 1
        else:
            x["honorar"] += h
    out = [{"Profesor": p, "Predmet": pr, "Termina": x["Termina"], "Sati": round(x["min"] / 60, 2),
            "Prihod (€)": x["prihod"] / 100, "Honorar (€)": x["honorar"] / 100,
            "Razlika (€)": (x["prihod"] - x["honorar"]) / 100, "Bez pravila": x["bez"]}
           for (p, pr), x in sorted(redovi.items())]
    return pd.DataFrame(out, columns=stupci)


def postavi_honorar_termina(sheet, termin_id: str, iznos):
    """Admin ručno prepiše honorar jednog termina (None/'' = vrati na pravilo)."""
    ws = sheet.worksheet("Instrukcije_termini")
    headers = ws.row_values(1)
    if "honorar_termina" not in headers:
        raise ValueError("Nema stupca honorar_termina — ⚙️ Jednokratno postavljanje → Dodjele/Honorari/Paketi.")
    df = _load_worksheet_df(ws)
    red = df[df["termin_id"] == termin_id]
    if red.empty:
        raise ValueError("Termin nije pronađen.")
    _azuriraj_polja(ws, int(red.iloc[0]["_row"]),
                    {"honorar_termina": "" if iznos in (None, "") else float(iznos)}, headers)


# ============================================================
# ➕ RUČNI UNOS UČENIKA (20.10.2026., Cakijev zahtjev)
# Za jednog učenika/studenta kojeg nema u uvozu ni na formi (npr. starija generacija) — bez
# otvaranja cijele baze. Piše u Učenici i, ako je zadan predmet, JEDAN redak u Prijave.
# ============================================================

RUCNI_IZVOR = "Ručni unos"


def _tel_kljuc(v) -> str:
    """Mobitel za usporedbu: samo znamenke, bez +385/00385 i vodeće nule ('091 2' == '+38591 2')."""
    d = re.sub(r"\D", "", str(v or ""))
    if d.startswith("00385"):
        d = d[5:]
    elif d.startswith("385") and len(d) >= 11:
        d = d[3:]
    d = d.lstrip("0")
    return d if len(d) >= 8 else ""


def _mail_kljuc(v) -> str:
    m = str(v or "").strip().lower()
    return m if "@" in m[1:] else ""


def kljucevi_kontakta(*vrijednosti) -> set:
    """Skup kontaktnih ključeva (telefoni + mailovi) za prepoznavanje iste osobe."""
    out = set()
    for v in vrijednosti:
        t = _tel_kljuc(v)
        if t:
            out.add("t" + t)
        m = _mail_kljuc(v)
        if m:
            out.add("m" + m)
    return out


def _ime_kljuc(t) -> str:
    t = re.sub(r"\s+", " ", str(t or "")).strip().lower()
    for a, b in (("č", "c"), ("ć", "c"), ("š", "s"), ("ž", "z"), ("đ", "d")):
        t = t.replace(a, b)
    return t


def generiraj_ucenik_id(ime_djeteta: str, postojeci) -> str:
    """Šifra kao na formama: 2 slova inicijala + 4 znamenke (npr. RV1234), bez ponavljanja."""
    d = [x for x in re.split(r"\s+", str(ime_djeteta or "").strip()) if x]
    inicijali = ""
    for x in (d[0] if d else "X", d[1] if len(d) > 1 else "X"):
        slovo = _ime_kljuc(x[:1]).upper()
        inicijali += slovo if slovo.isalpha() and slovo.isascii() else "X"
    zauzeto = {str(x).strip().upper() for x in (list(postojeci) if postojeci is not None else [])}
    for _ in range(300):
        novi = inicijali + str(random.randint(1000, 9999))
        if novi not in zauzeto:
            return novi
    raise ValueError("Ne mogu generirati slobodnu šifru učenika — javi se Claudeu.")


def nadji_ucenika_po_kontaktu(df_ucenici: pd.DataFrame, ime_djeteta: str, kontakti: set) -> dict:
    """{'tocno': šifra ili '', 'moguce': šifra ili '', 'moguce_ime': ...}
    tocno = isto ime djeteta I zajednički kontakt · moguce = samo zajednički kontakt (brat/sestra?)."""
    prazno = {"tocno": "", "moguce": "", "moguce_ime": ""}
    if df_ucenici is None or df_ucenici.empty or "ucenik_id" not in df_ucenici.columns:
        return prazno
    ime = _ime_kljuc(ime_djeteta)
    moguce = prazno.copy()
    for _, r in df_ucenici.iterrows():
        red_kont = kljucevi_kontakta(r.get("mobitel_djeteta"), r.get("mobitel_roditelja"),
                                     r.get("email_djeteta"), r.get("email_roditelja"))
        if not (red_kont & kontakti):
            continue
        if _ime_kljuc(r.get("ime_djeteta")) == ime:
            return {"tocno": str(r["ucenik_id"]), "moguce": "", "moguce_ime": ""}
        if not moguce["moguce"]:
            moguce = {"tocno": "", "moguce": str(r["ucenik_id"]), "moguce_ime": str(r.get("ime_djeteta", ""))}
    return moguce


def dodaj_ucenika_rucno(sheet, ime_djeteta: str, mobitel_djeteta: str = "", email_djeteta: str = "",
                        ime_roditelja: str = "", mobitel_roditelja: str = "", email_roditelja: str = "",
                        skola: str = "", predmet: str = "", stupanj_skolovanja: str = "",
                        oblik_instrukcija: str = "", napomena: str = "", program_tip: str = "Instrukcije",
                        status_kontakta: str = "Čeka poziv") -> dict:
    """Ručno dodan učenik → Učenici (+ jedan redak u Prijave ako je zadan predmet).
    Vraća {'ucenik_id', 'novi', 'redak_id', 'moguci_duplikat'}. Isti učenik (ime + kontakt) se NE
    duplicira — dopune mu se samo prazni kontakti i doda prijava."""
    ime_djeteta = re.sub(r"\s+", " ", str(ime_djeteta or "")).strip()
    if len(ime_djeteta.split()) < 2:
        raise ValueError("Upiši ime I prezime djeteta/studenta (ime ide na ponudu i u mail).")
    kontakti = kljucevi_kontakta(mobitel_djeteta, mobitel_roditelja, email_djeteta, email_roditelja)
    if not kontakti:
        raise ValueError("Upiši barem jedan kontakt — mobitel ili e-mail (njegov ili roditeljev).")
    if program_tip == "Instrukcije" and predmet and not stupanj_skolovanja:
        raise ValueError("Za predmet odaberi i stupanj školovanja (OŠ / SŠ / Fakultet).")

    ws = sheet.worksheet("Učenici")
    headers = [str(x).strip() for x in ws.row_values(1)]
    df = _load_worksheet_df(ws)
    nadeno = nadji_ucenika_po_kontaktu(df, ime_djeteta, kontakti)
    polja = {"ime_djeteta": ime_djeteta, "mobitel_djeteta": mobitel_djeteta, "email_djeteta": email_djeteta,
             "ime_roditelja": ime_roditelja, "mobitel_roditelja": mobitel_roditelja,
             "email_roditelja": email_roditelja, "skola": skola}
    sada = sada_zagreb()

    if nadeno["tocno"]:
        uid, novi = nadeno["tocno"], False
        red = df[df["ucenik_id"].astype(str) == uid].iloc[0]
        dopune = {k: v for k, v in polja.items()
                  if v and k in headers and not str(red.get(k, "") or "").strip()}
        if dopune:
            _azuriraj_polja(ws, int(red["_row"]), dopune, headers)
    else:
        uid, novi = generiraj_ucenik_id(ime_djeteta, df["ucenik_id"] if "ucenik_id" in df.columns else []), True
        red_novi = {k: v for k, v in polja.items() if v}
        red_novi.update({"ucenik_id": uid, "datum_prvog_upisa": sada.strftime("%Y-%m-%d %H:%M:%S"),
                         "moguci_duplikat_id": nadeno["moguce"], "izvor": RUCNI_IZVOR})
        if stupanj_skolovanja:
            red_novi["stupanj_procjena"] = STUPANJ_KRATICE.get(stupanj_skolovanja, stupanj_skolovanja)
        _dodaj_red_po_nazivu(ws, red_novi, headers)

    redak_id = ""
    if predmet:
        ws_p = sheet.worksheet("Prijave")
        h_p = [str(x).strip() for x in ws_p.row_values(1)]
        redak_id = "".join(random.choices(string.ascii_lowercase + string.digits, k=12))
        _dodaj_red_po_nazivu(ws_p, {
            "redak_id": redak_id, "ucenik_id": uid, "ime_djeteta": ime_djeteta, "program_tip": program_tip,
            "predmet": predmet, "stupanj_skolovanja": stupanj_skolovanja, "oblik_instrukcija": oblik_instrukcija,
            "status_kontakta": status_kontakta, "napomena": str(napomena or "")[:1000],
            "timestamp_prijave": sada.strftime("%Y-%m-%d %H:%M:%S"), "sezona": SEZONA,
        }, h_p)
    return {"ucenik_id": uid, "novi": novi, "redak_id": redak_id, "moguci_duplikat": nadeno["moguce"],
            "moguci_duplikat_ime": nadeno["moguce_ime"]}


def ucenici_programa(df_prijave: pd.DataFrame) -> set:
    """Šifre učenika koji su na TEKUĆIM programima (Upisi / Matura) — oni koji idu kroz traku
    Prijava → … → Plaćeno. Instrukcije nisu tu: one se vode po održanim terminima
    (📝 Instrukcije, 📥 Upiti, 👩‍🏫 Dodjele), pa ne zatrpavaju karticu Učenici (20.10.2026.)."""
    if df_prijave is None or df_prijave.empty or "ucenik_id" not in df_prijave.columns:
        return set()
    out = set()
    for _, r in df_prijave.iterrows():
        if str(r.get("program_tip", "") or "").strip() == "Instrukcije":
            continue
        if str(r.get("status_kontakta", "") or "").strip() in STATUSI_NEAKTIVNI:
            continue
        out.add(str(r.get("ucenik_id", "")))
    return out
def ucenici_samo_instrukcije(df_prijave: pd.DataFrame) -> set:
    """Šifre učenika koji imaju prijave, ali SVE su Instrukcije (nijedan tekući program Upisi/Matura).
    Oni se vode po održanim terminima (📝 Instrukcije · 📥 Upiti · 👩‍🏫 Dodjele), pa ne stoje u popisu
    kartice Učenici ni na traci Prijava → … → Plaćeno (20.10.2026.). Učenik BEZ ijedne prijave se tu
    NE računa — takav ostaje vidljiv (da se nikad ne izgubi iz popisa zbog nepotpunih podataka)."""
    if df_prijave is None or df_prijave.empty or "ucenik_id" not in df_prijave.columns:
        return set()
    instr, programi = set(), set()
    for _, r in df_prijave.iterrows():
        uid = str(r.get("ucenik_id", ""))
        if not uid or str(r.get("status_kontakta", "") or "").strip() in STATUSI_NEAKTIVNI:
            continue
        (instr if str(r.get("program_tip", "") or "").strip() == "Instrukcije" else programi).add(uid)
    return instr - programi
def matura_bez_termina(df_prijave: pd.DataFrame, df_raspored: pd.DataFrame, ucenik_id: str,
                       sezona: str = SEZONA, razdoblja: dict | None = None) -> list:
    """Moj CAKI (21.10.2026.): potvrđeni/prijavljeni Matura predmeti učenika koji JOŠ NISU u rasporedu
    (kanta dan × termin × učionica nije određena — npr. HRV i ENG koji počinju u siječnju).
    Roditelj mora vidjeti da je prijava zaprimljena i da termin slijedi.
    [{oznaka, naziv, pocetak (date|None)}] — otkazani/odustali predmeti se ne broje."""
    if df_prijave is None or df_prijave.empty or "program_tip" not in df_prijave.columns:
        return []
    u_rasporedu = set()
    for k in matura_kante(df_raspored):
        for u in k["ucenici"]:
            if u["ucenik_id"] == str(ucenik_id):
                u_rasporedu.add(u["predmet"])
    out, videno = [], set()
    for _, r in df_prijave.iterrows():
        if str(r.get("ucenik_id", "")) != str(ucenik_id):
            continue
        if str(r.get("program_tip", "") or "").strip() != "Matura":
            continue
        if str(r.get("status_kontakta", "") or "").strip() in STATUSI_NEAKTIVNI:
            continue
        if sezona and str(r.get("sezona", "") or "").strip() and str(r.get("sezona", "")).strip() != sezona:
            continue
        predmet = str(r.get("predmet", "") or "").strip()
        oznaka = oznaka_predmeta_matura(predmet, r.get("razina_ispita"))
        if not predmet or oznaka in u_rasporedu or oznaka in videno:
            continue
        videno.add(oznaka)
        razina = str(r.get("razina_ispita", "") or "").strip().upper()
        naziv = PREDMETI_MATURA.get(predmet, predmet.replace("_", " ").capitalize())
        if razina in ("A", "B"):
            naziv += f" ({razina} razina)"
        # 21.10.2026. (Cakijev ispravak): SAMO razdoblje tog predmeta. Opći „MATURA” se više NE
        # koristi kao rezerva — inače je portal javljao datum koji za HRV i ENG nije točan.
        # Datum se pokazuje samo ako ga Caki sam upiše za taj predmet.
        zapis = (razdoblja or {}).get(kljuc_predmeta_mature(oznaka))
        out.append({"oznaka": oznaka, "naziv": naziv, "pocetak": u_datum(zapis.get("od")) if zapis else None})
    return sorted(out, key=lambda x: x["naziv"])


def tekst_bez_termina(bez: list) -> str:
    """Jedna rečenica za Moj CAKI / mail: koji su predmeti prijavljeni, a termin još nije određen."""
    if not bez:
        return ""
    imena = ", ".join(x["naziv"] for x in bez)
    datumi = sorted({x["pocetak"] for x in bez if x["pocetak"]})
    kada = (f" Nastava za te predmete počinje oko {datumi[0].strftime('%d.%m.%Y.')}"
            if datumi else " Datum početka nastave javit ćemo.")
    return (f"⏳ Prijava je zaprimljena za: {imena}. Termin (dan, vrijeme i učionica) još nije određen — "
            f"javit ćemo vam raspored prije početka nastave.{kada}")


# ============================================================
# ✅ ZADACI — obaveze CAKI centra (2.11.2026., Cakijev zahtjev)
# ============================================================
# Tab "Zadaci" (nastaje sam kod prvog zadatka). Zadatak: tekst, hitnost (boja), kategorija, za koga
# (Caki / Neira / profesor — više imena zarezom), po želji rok i učenik. Nedovršeni gore po hitnosti,
# pa po roku; gotovi dolje. Ništa se ne briše: "obriši" samo sakrije (skriveno = Da).
# Profesor u svom portalu vidi SAMO zadatke u kojima je naveden (bez financija i kontakata).
ZADACI_TAB = "Zadaci"
ZADACI_HEADERS = ["zadatak_id", "tekst", "hitnost", "kategorija", "za", "rok", "ucenik_id", "ime_djeteta",
                  "status", "kreirao", "kreirano", "zavrsio", "zavrseno", "skriveno"]
HITNOSTI_ZADATKA = ["Hitno", "Važno", "Normalno", "Kad stignemo"]
KATEGORIJE_ZADATAKA = ["Učenici i roditelji", "Financije", "Nastava i raspored", "Ostalo / centar"]
ADMINI_ZADATAKA = ["Caki", "Neira"]
ZADATAK_OTVOREN, ZADATAK_GOTOV = "Otvoreno", "Gotovo"


def load_zadaci(sheet) -> pd.DataFrame:
    """Tab Zadaci (bez skrivenih). Ako ga još nema → prazan DataFrame s pravim stupcima."""
    df = _load_opcionalno(sheet, ZADACI_TAB)
    if df.empty:
        return pd.DataFrame(columns=ZADACI_HEADERS + ["_row"])
    for h in ZADACI_HEADERS:
        if h not in df.columns:
            df[h] = ""
        df[h] = df[h].astype(str).replace({"nan": "", "None": ""})
    return df[df["skriveno"].str.strip().str.lower() != "da"]


def _za_lista(za) -> list:
    if isinstance(za, (list, tuple, set)):
        return [str(x).strip() for x in za if str(x).strip()]
    return [x.strip() for x in str(za or "").split(",") if x.strip()]


def dodaj_zadatak(sheet, tekst: str, hitnost: str = "Normalno", kategorija: str = "", za=("Caki",),
                  rok=None, ucenik_id: str = "", ime_djeteta: str = "", kreirao: str = "") -> str:
    tekst = re.sub(r"\s+", " ", str(tekst or "")).strip()
    if not tekst:
        raise ValueError("Upiši što treba napraviti.")
    if hitnost not in HITNOSTI_ZADATKA:
        raise ValueError(f"Nepoznata hitnost '{hitnost}'.")
    za_l = _za_lista(za)
    if not za_l:
        raise ValueError("Odaberi za koga je zadatak.")
    rok_txt = rok.strftime("%Y-%m-%d") if hasattr(rok, "strftime") else str(rok or "")[:10]
    _osiguraj_tab_stupce(sheet, ZADACI_TAB, ZADACI_HEADERS)
    ws = sheet.worksheet(ZADACI_TAB)
    zid = "Z-" + "".join(random.choices(string.ascii_lowercase + string.digits, k=10))
    _dodaj_red_po_nazivu(ws, {
        "zadatak_id": zid, "tekst": tekst[:500], "hitnost": hitnost, "kategorija": str(kategorija or "").strip()[:60],
        "za": ", ".join(za_l), "rok": rok_txt, "ucenik_id": str(ucenik_id or ""), "ime_djeteta": str(ime_djeteta or ""),
        "status": ZADATAK_OTVOREN, "kreirao": str(kreirao or "")[:40],
        "kreirano": sada_zagreb().strftime("%Y-%m-%d %H:%M:%S")})
    return zid


def _redak_zadatka(sheet, zadatak_id: str):
    ws = sheet.worksheet(ZADACI_TAB)
    headers = ws.row_values(1)
    df = _load_worksheet_df(ws)
    red = df[df["zadatak_id"].astype(str) == str(zadatak_id)] if "zadatak_id" in df.columns else df.iloc[0:0]
    if red.empty:
        raise ValueError("Zadatak nije pronađen — osvježi stranicu.")
    return ws, headers, red.iloc[0]


def oznaci_zadatak(sheet, zadatak_id: str, gotovo: bool, tko: str = "") -> None:
    """✓ gotovo (tko i kada se zapišu) ili natrag u otvorene."""
    ws, headers, r = _redak_zadatka(sheet, zadatak_id)
    polja = ({"status": ZADATAK_GOTOV, "zavrsio": str(tko or "")[:40],
              "zavrseno": sada_zagreb().strftime("%Y-%m-%d %H:%M:%S")} if gotovo
             else {"status": ZADATAK_OTVOREN, "zavrsio": "", "zavrseno": ""})
    _azuriraj_polja(ws, int(r["_row"]), polja, headers)


def sakrij_zadatak(sheet, zadatak_id: str) -> None:
    """"Obriši" — zadatak se sakrije (ostaje u tabu radi povijesti)."""
    ws, headers, r = _redak_zadatka(sheet, zadatak_id)
    _azuriraj_polja(ws, int(r["_row"]), {"skriveno": "Da"}, headers)


def zadatak_kasni(red, danas: date | None = None) -> bool:
    danas = danas or sada_zagreb().date()
    rok = pd.to_datetime(str(red.get("rok", "") or "")[:10], format="%Y-%m-%d", errors="coerce")
    return str(red.get("status", "")) != ZADATAK_GOTOV and pd.notna(rok) and rok.date() < danas


def poredaj_zadatke(df: pd.DataFrame) -> pd.DataFrame:
    """Otvoreni: hitnost → rok (bez roka na kraj) → kada su upisani; gotovi ispod, najnoviji prvi."""
    if df is None or df.empty:
        return pd.DataFrame(columns=ZADACI_HEADERS)
    d = df.copy()
    d["_gotov"] = (d["status"] == ZADATAK_GOTOV).astype(int)
    d["_h"] = d["hitnost"].map({h: i for i, h in enumerate(HITNOSTI_ZADATKA)}).fillna(len(HITNOSTI_ZADATKA))
    d["_rok"] = d["rok"].where(d["rok"].str.strip() != "", "9999-99-99")
    otv = d[d["_gotov"] == 0].sort_values(["_h", "_rok", "kreirano"], kind="stable")
    got = d[d["_gotov"] == 1].sort_values("zavrseno", ascending=False, kind="stable")
    return pd.concat([otv, got]).drop(columns=["_gotov", "_h", "_rok"])


def zadaci_za(df: pd.DataFrame, osoba: str = "", profesori: bool = False, ucenik_id: str = "",
              kategorija: str = "") -> pd.DataFrame:
    """Filtar: osoba (ime u "za"), profesori=True (bilo tko osim Caki/Neira), učenik, kategorija."""
    if df is None or df.empty:
        return pd.DataFrame(columns=ZADACI_HEADERS)
    d = df
    if osoba:
        d = d[d["za"].apply(lambda z: osoba in _za_lista(z))]
    if profesori:
        d = d[d["za"].apply(lambda z: any(x not in ADMINI_ZADATAKA for x in _za_lista(z)))]
    if ucenik_id:
        d = d[d["ucenik_id"].astype(str) == str(ucenik_id)]
    if kategorija:
        d = d[d["kategorija"] == kategorija]
    return d


def kategorije_zadataka(df: pd.DataFrame) -> list:
    """Zadane kategorije + one koje su već upisane (nova kategorija se samo upiše kod zadatka)."""
    vec = [] if df is None or df.empty else [k for k in df["kategorija"].dropna().astype(str).str.strip().unique() if k]
    return KATEGORIJE_ZADATAKA + sorted(k for k in vec if k not in KATEGORIJE_ZADATAKA)
