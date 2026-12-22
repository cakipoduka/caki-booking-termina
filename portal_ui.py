"""
CAKI — portal_ui.py  (26.9.2026.)
Jedan portal za roditelje i učenike: odabir termina (bivši booking) + Moj CAKI
(raspored, dolasci, instrukcije, plaćanja, rezultati) na jednom mjestu, u karticama.

Koriste ga app_booking.py (glavna adresa, link iz maila) i pages/1_Moj_CAKI.py
(stari linkovi .../Moj_CAKI?ucenik_id=... i dalje rade).

Pristup: samo šifra učenika (ucenik_id), bez lozinke — svjesna odluka (§24.5).
Portal nikad ne prikazuje interne napomene, kontakte, nacrte ponuda ni neposlane dokumente.
"""
import json
import re

import pandas as pd
import streamlit as st

from pipeline_upisi import (
    KOMPONENTE,
    KOMPONENTE_ZA_BOOKING,
    _load_opcionalno,
    centi_u_tekst,
    dohvati_ucenika_po_id,
    get_gspread_client,
    izracunaj_dostupnost,
    ucionica_javno,
    kreiraj_rezervaciju,
    vrati_na_odabir_termina,      # 8.12.2026.: 🔄 Promijeni termin (dok nije plaćeno)
    datum_hr,                     # 18.12.2026.: prvi termin i svi datumi grupe za roditelje
    termini_grupe_za_roditelje,
    load_otkazane,
    otkazani_po_kljucu,
    je_online_rezervacija,        # 21.12.2026.: učenik u grupi samo online (upisuje admin)
    prebaci_rezervaciju,          # 9.12.2026.: 🔀 prijelaz u drugu grupu sa slobodnim mjestom
    slobodna_mjesta_programa,
    load_racuni,
    load_rezervacije,
    load_ucenici,
    portal_dolasci,
    portal_instrukcije,
    portal_paketi,
    PAKETI_TAB,
    portal_naplata,
    portal_uplate,
    portal_raspored_grupa,
    portal_raspored_matura,
    naziv_taba_rasporeda_mature,
    portal_rezultati,
    datumi_termina,
    kljuc_predmeta_mature,
    grupe_ucenika_upisi,
    kante_ucenika,
    matura_bez_termina,
    tekst_bez_termina,
    RAZREDI,
    RAZRED_MATURA,
    portal_gotovina,
    postavi_razred,
    razred_sada,
    skole_iz_baze,
    u_datum,
    ucitaj_praznike,
    ucitaj_razdoblja,
    sada_zagreb,
)
from sat_biljeska import za_roditelja as sat_za_roditelja  # 17.10.2026.: teme i zadaca po satu
import testovi_online as online_testovi  # 19.10.2026.: online testovi (objavljeni iz Test Buildera)
import testovi_v2 as v2_testovi  # 05.11.2026.: most prema caki-testovi (v2) — isti CRM Sheet, nove tablice
import komentar_napretka as osvrt_napretka  # 21.10.2026.: 📈 Napredak — osvrti profesora roditelju
from obavijesti import (  # 15.10.2026.: kartica 📣 Obavijesti (poruke od Cakija, linkovi, komentari)
    MAX_KOMENTAR,
    OD_OPCIJE,
    dodaj_komentar,
    komentari_ucenika,
    linkovi_za_ucenika,
    load_komentare,
    load_linkove,
    load_obavijesti,
    obavijesti_za_ucenika,
    oznake_ucenika,
    previse_komentara,
)

import secrets_json as _sj  # 21.10.2026.: tolerantno čitanje JSON-a iz Secrets
import caki_stil as stil    # 31.10.2026.: CAKI tema (jedna datoteka, brisanjem se vraća staro)  # noqa: F401
import caki_tema as tema    # 3.11.2026.: tema kao CRM admin + traka kartica (iscrtava se samo odabrana)
KONTAKT = "📞 +385 95 900 5611 · ✉️ info@cakipoduka.com"
AKTIVNE_REZERVACIJE = ["Rezervirano", "Potvrđeno", "Čekanje"]


@st.cache_resource
def _init_sheet():
    sa_info = _sj.ucitaj(st, "GOOGLE_SERVICE_ACCOUNT_JSON")
    gc = get_gspread_client(sa_info)
    return gc.open_by_key(st.secrets["SHEET_ID"])


@st.cache_resource
def _init_sheet_testovi():
    # 21.10.2026.: sustav testiranja (Testovi_zakazani/Rezultati_testova) ide preko
    # ZASEBNOG servisnog racuna (v. online_testovi.sa_info_za_testove) da mu se write-
    # kvota ne dijeli s ostatkom portala -- ISTI Sheet (SHEET_ID), druge vjerodajnice.
    sa_info = online_testovi.sa_info_za_testove(st)
    gc = get_gspread_client(sa_info)
    return gc.open_by_key(st.secrets["SHEET_ID"])


# Tabovi se čitaju najviše jednom u minuti i dijele među SVIM posjetiteljima — čuva Google kvotu.
@st.cache_data(ttl=60)
def _ucitaj(naziv: str):
    sheet = _init_sheet()
    if naziv == "Učenici":
        return load_ucenici(sheet)
    return _load_opcionalno(sheet, naziv)


# Slobodna mjesta moraju biti svježija
@st.cache_data(ttl=30)
def _ucitaj_rezervacije():
    return _load_opcionalno(_init_sheet(), "Rezervacije")


@st.cache_data(ttl=60)
def _ucitaj_racune():
    return load_racuni(_init_sheet())


# 12.10.2026.: početak priprema po predmetu (tab Razdoblja_termina) i praznici — isto čitanje kao u adminu
@st.cache_data(ttl=60)
def _ucitaj_razdoblja():
    return ucitaj_razdoblja(_init_sheet())


@st.cache_data(ttl=60)
def _ucitaj_praznike():
    return ucitaj_praznike(_init_sheet())


@st.cache_data(ttl=60)
def _ucitaj_otkazane():
    """18.12.2026.: otkazani datumi grupnih termina (tab Otkazani_termini), isto kao u adminu."""
    try:
        return otkazani_po_kljucu(load_otkazane(_init_sheet()))
    except Exception:                       # noqa: BLE001 — bez taba nema otkazanih
        return {}


def _termini_grupe(grupa) -> dict:
    """Prvi/zadnji/svi datumi grupe (18.12.2026.) — razdoblja, praznici i otkazani iz Sheeta (keš 60 s)."""
    try:
        return termini_grupe_za_roditelje(dict(grupa), _ucitaj_razdoblja(), _ucitaj_praznike(), _ucitaj_otkazane())
    except Exception:                       # noqa: BLE001 — raspored se ne smije srušiti zbog datuma
        return {"prvi": None, "zadnji": None, "broj": 0, "datumi": [], "bez_nastave": []}


def _prvi_termin(grupa) -> str:
    return datum_hr(_termini_grupe(grupa)["prvi"]) or "Javit ćemo"


def pocetak_predmeta(oznaka: str, dan: str, razdoblja: dict, praznici: dict) -> str:
    """Datum prvog sata za predmet Mature na zadani dan u tjednu: prvi takav dan >= datuma početka predmeta
    (praznici se preskaču). Predmet bez upisanog početka koristi opći 'MATURA' unos; ako ni njega nema → 'Javit ćemo'."""
    zapis = (razdoblja or {}).get(kljuc_predmeta_mature(oznaka)) or (razdoblja or {}).get("MATURA")
    od = u_datum(zapis.get("od")) if zapis else None
    if not od:
        return "Javit ćemo"
    datumi, _ = datumi_termina(od, dan, 1, praznici)
    return (datumi[0] if datumi else od).strftime("%d.%m.%Y.")


# 15.10.2026.: Obavijesti — tabovi Obavijesti, Linkovi_portal, Komentari_portal (stvara ih admin kad prvi put nešto spremi)
@st.cache_data(ttl=60)
def _ucitaj_obavijesti():
    return load_obavijesti(_init_sheet())


@st.cache_data(ttl=60)
def _ucitaj_linkove():
    return load_linkove(_init_sheet())


@st.cache_data(ttl=30)
def _ucitaj_komentare():
    return load_komentare(_init_sheet())


# 19.10.2026.: online testovi — tabovi Testovi_zakazani / Rezultati_testova u CRM Sheetu.
# Kratki TTL jer učitelj može objaviti test usred dana; rezultati moraju biti svježi odmah.
@st.cache_data(ttl=60)
def _ucitaj_online_testove():
    return online_testovi.load_testovi(_init_sheet_testovi())


@st.cache_data(ttl=30)
def _ucitaj_online_rezultate():
    return online_testovi.load_rezultati(_init_sheet_testovi())


# 21.10.2026.: 📈 Napredak — osvrti koje profesori pišu roditelju iz kartice 👩‍🎓 Moji učenici.
@st.cache_data(ttl=60)
def _ucitaj_napredak():
    return osvrt_napretka.ucitaj_poruke(_init_sheet())


def _md_sigurno(tekst: str) -> str:
    """Tekst koji je napisao klijent prikazuje se doslovno (bez markdowna, linkova i oznaka)."""
    return re.sub(r"([\\`*_{}\[\]()#+!|<>~$:-])", r"\\\1", str(tekst or "")).replace("\n", "  \n")


def _gumb_link(naziv: str, url: str):
    """Gumb-link preko cijele širine (radi i na starijim i na novijim verzijama Streamlita)."""
    try:
        st.link_button(naziv, url, width="stretch")
    except TypeError:
        st.link_button(naziv, url, width="stretch")


def _poruka(vrsta: str, tekst: str):
    """Poruka koja preživi st.rerun()."""
    st.session_state["_portal_poruka"] = (vrsta, tekst)


# ------------------------------------------------------------------ odabir termina

def komponente_za_odabir(df_prijave: pd.DataFrame, ucenik_id: str) -> list:
    """Potvrđene Upisi komponente koje imaju tjedne termine — svaka samo JEDNOM
    (i kad je ista komponenta u Prijavama dvaput, npr. ponovljena prijava)."""
    if df_prijave.empty or "komponenta" not in df_prijave.columns:
        return []
    k = df_prijave[(df_prijave["ucenik_id"] == ucenik_id)
                   & (df_prijave["status_kontakta"] == "Potvrdio")
                   & (df_prijave["komponenta"].isin(KOMPONENTE_ZA_BOOKING))]
    return list(dict.fromkeys(k["komponenta"]))


def treba_odabrati_termin(komponente: list, df_grupe: pd.DataFrame, df_rez: pd.DataFrame, ucenik_id: str) -> list:
    """Komponente za koje učenik još NEMA aktivnu rezervaciju."""
    if df_grupe.empty:
        return komponente
    moje = df_rez[(df_rez["ucenik_id"] == ucenik_id) & (df_rez["status"].isin(AKTIVNE_REZERVACIJE))] \
        if not df_rez.empty else df_rez
    rez = []
    for komp in komponente:
        grupe = df_grupe[df_grupe["program"] == komp]["grupa_id"]
        if moje.empty or not moje["grupa_id"].isin(grupe).any():
            rez.append(komp)
    return rez


def samo_lista_cekanja(komponente: list, df_grupe: pd.DataFrame, df_rez: pd.DataFrame, ucenik_id: str) -> list:
    """9.12.2026. (US5427): programi za koje dijete ima SAMO rezervaciju "Čekanje" (nema mjesto u grupi).
    Takvo dijete se ne smatra "bez termina", ali mora odmah vidjeti da može prijeći u grupu sa slobodnim
    mjestom — inače mu kartica 📅 Odabir termina stoji zadnja i nitko je ne otvori."""
    if df_grupe.empty or df_rez.empty:
        return []
    moje = df_rez[(df_rez["ucenik_id"] == ucenik_id) & (df_rez["status"].isin(AKTIVNE_REZERVACIJE))]
    out = []
    for komp in komponente:
        grupe = df_grupe[df_grupe["program"] == komp]["grupa_id"]
        statusi = set(moje[moje["grupa_id"].isin(grupe)]["status"])
        if statusi == {"Čekanje"}:
            out.append(komp)
    return out


def _svi_datumi_grupa(df_rez, df_grupe, ucenik_id):
    """18.12.2026. (Caki: „da se roditelji mogu organizirati”): ispod tablice „Grupna nastava” — svi datumi
    nastave za svaku grupu u kojoj dijete ima mjesto ili je na listi čekanja, i dani bez nastave."""
    if df_rez.empty or df_grupe.empty:
        return
    moje = df_rez[(df_rez["ucenik_id"] == ucenik_id) & (df_rez["status"].isin(AKTIVNE_REZERVACIJE))]
    grupe = df_grupe.drop_duplicates("grupa_id")
    for _, r in moje.iterrows():
        g = grupe[grupe["grupa_id"] == r["grupa_id"]]
        if g.empty:
            continue
        g = g.iloc[0]
        t = _termini_grupe(g)
        naslov = f"📆 Svi datumi — {KOMPONENTE.get(g['program'], g['program'])}, {g['dan']} {g['vrijeme']}"
        with st.expander(naslov + (f" ({t['broj']} termina)" if t["broj"] else "")):
            if not t["datumi"]:
                st.caption("Datumi još nisu objavljeni — javit ćemo vam se.")
                continue
            st.markdown(f"**Prvi termin:** {datum_hr(t['prvi'])} · **zadnji termin:** {datum_hr(t['zadnji'])}")
            st.markdown(", ".join(f"{d:%d.%m.}" for d in t["datumi"]))
            if t["bez_nastave"]:
                st.caption("Bez nastave: " + ", ".join(f"{d:%d.%m.} ({n})" for d, n in t["bez_nastave"]))
            if r["status"] == "Čekanje":
                st.caption("Na listi ste čekanja za ovu grupu — datumi vrijede ako dobijete mjesto.")


def raspored_liste_cekanja(df_rez: pd.DataFrame, df_grupe: pd.DataFrame, ucenik_id: str) -> pd.DataFrame:
    """Redci za tablicu „Grupna nastava” u 🗓️ Raspored: termini na kojima je dijete na listi čekanja
    (isti stupci kao portal_raspored_grupa)."""
    if df_rez.empty or df_grupe.empty:
        return pd.DataFrame()
    rez = df_rez[(df_rez["ucenik_id"] == ucenik_id) & (df_rez["status"] == "Čekanje")]
    if rez.empty:
        return pd.DataFrame()
    sp = rez.merge(df_grupe.drop_duplicates("grupa_id"), on="grupa_id", how="inner", suffixes=("", "_g"))
    return pd.DataFrame({"Program": sp["program"].map(lambda k: KOMPONENTE.get(k, k)), "Dan": sp["dan"],
                         "Vrijeme": sp["vrijeme"], "Prvi termin": [_prvi_termin(r_) for _, r_ in sp.iterrows()],
                         "Učionica": sp["ucionica"].map(ucionica_javno),
                         "Status": "🕐 Lista čekanja"}).reset_index(drop=True)


STATUS_REZERVACIJE_PORTAL = {"Rezervirano": "🟠 Čeka potvrdu mjesta", "Čekanje": "🕐 Lista čekanja",
                             "Potvrđeno": "✅ Potvrđeno"}


def _moj_termin(sheet, ucenik_id, komponenta, r, grupe_komp, df_grupe, df_rez):
    """📅 Moj termin (9.12.2026., Caki): tablica s grupom u kojoj je dijete rezerviralo mjesto, slobodna mjesta
    po grupama tog programa, 🔀 prijelaz u grupu sa slobodnim mjestom i ❌ otkazivanje (dok nije plaćeno)."""
    g = grupe_komp[grupe_komp["grupa_id"] == r["grupa_id"]].iloc[0]
    st.dataframe(pd.DataFrame([{"Program": KOMPONENTE.get(komponenta, komponenta), "Dan": g["dan"],
                                "Vrijeme": g["vrijeme"], "Prvi termin": _prvi_termin(g),
                                "Učionica": "💻 Online" if je_online_rezervacija(r) else ucionica_javno(g["ucionica"]),
                                "Status": STATUS_REZERVACIJE_PORTAL.get(r["status"], r["status"])}]),
                 hide_index=True, width="stretch")
    if je_online_rezervacija(r):
        st.info("💻 Nastavu u ovoj grupi pratite **online** — u isto vrijeme kad i grupa u učionici.")
    if r["status"] == "Čekanje":
        st.info("🕐 Na listi ste čekanja za ovaj termin — javit ćemo vam se ako se mjesto oslobodi. "
                "Dok čekate, možete odmah prijeći u grupu koja ima slobodnih mjesta (ispod).")

    grupe = slobodna_mjesta_programa(df_grupe, df_rez, komponenta)
    druge = [x for x in grupe if x["grupa_id"] != str(r["grupa_id"])]
    if druge:
        st.markdown("**Slobodna mjesta po grupama**")
        st.dataframe(pd.DataFrame([{"Dan": x["dan"], "Vrijeme": x["vrijeme"],
                                    "Prvi termin": _prvi_termin(grupe_komp[grupe_komp["grupa_id"].astype(str)
                                                                           == x["grupa_id"]].iloc[0]),
                                    "Učionica": ucionica_javno(x["ucionica"]),
                                    "Slobodno": f"🟢 {x['slobodna']}" if x["slobodna"] > 0 else "🔴 popunjeno"}
                                   for x in druge]), hide_index=True, width="stretch")

    if r["status"] == "Potvrđeno":
        st.caption("Vaše mjesto je potvrđeno — ponudu za plaćanje šaljemo naknadno (uskoro), "
                   "nema razloga za brigu. Ako trebate promijeniti termin, javite nam se — rado ćemo pomoći.")
        return

    slobodne = [x for x in druge if x["slobodna"] > 0]
    if slobodne:
        with st.container(border=True):
            st.markdown("**🔀 Prebaci me u drugu grupu**")
            c1, c2 = st.columns([3, 1])
            izbor = c1.selectbox("Grupa sa slobodnim mjestom", slobodne, key=f"prebaci_{komponenta}_izbor",
                                 format_func=lambda x: f"{x['dan']} {x['vrijeme']} — {ucionica_javno(x['ucionica'])} "
                                                       f"({x['slobodna']} slobodno)")
            c2.write("")
            if c2.button("Prebaci", key=f"prebaci_{komponenta}_gumb", type="primary"):
                try:
                    prebaci_rezervaciju(sheet, r["rezervacija_id"], ucenik_id, izbor["grupa_id"], samo_neplaceno=True)
                    _poruka("success", f"Prebačeni ste u grupu {izbor['dan']} {izbor['vrijeme']} — mjesto je "
                                       "rezervirano; uskoro ćemo ga potvrditi, a ponudu za plaćanje šaljemo naknadno.")
                except ValueError as e:
                    _poruka("warning", str(e))
                st.cache_data.clear()
                st.rerun()
            st.caption("Prijelaz je odmah: novo mjesto se rezervira, a staro oslobađa.")
    _promjena_termina(sheet, ucenik_id, komponenta, r)


def _promjena_termina(sheet, ucenik_id, komponenta, r):
    """🔄 Promijeni termin (8.12.2026.): roditelj koji se predomislio sam vraća rezervaciju i bira ponovno —
    koliko god puta, ali samo dok termin NIJE plaćen. U dva koraka (gumb → potvrda), jer se mjesto
    u starom terminu odmah oslobađa i netko drugi ga može zauzeti."""
    if r["status"] == "Potvrđeno":
        st.caption("Vaše mjesto je potvrđeno — ponudu za plaćanje šaljemo naknadno (uskoro), "
                   "nema razloga za brigu. Ako trebate promijeniti termin, javite nam se — rado ćemo pomoći.")
        return
    kljuc = f"promjena_{komponenta}"
    if not st.session_state.get(kljuc):
        if st.button("❌ Otkaži rezervaciju", key=f"{kljuc}_gumb",
                     help="Odustajete od ovog termina i birate drugi (i one koji su sada popunjeni — lista "
                          "čekanja). Možete dok mjesto nije potvrđeno."):
            st.session_state[kljuc] = True
            st.rerun()
        return
    with st.container(border=True):
        st.markdown("**Želite li otkazati ovu rezervaciju?** Mjesto u sadašnjem terminu odmah se oslobađa — ako ga "
                    "u međuvremenu netko zauzme, nećete se moći vratiti na njega. Odmah zatim birate novi termin.")
        c1, c2 = st.columns(2)
        if c1.button("Da, otkaži i biram drugi termin", key=f"{kljuc}_da", type="primary"):
            try:
                vrati_na_odabir_termina(sheet, r["rezervacija_id"], ucenik_id, samo_neplaceno=True)
                _poruka("info", "Sadašnji termin je oslobođen — odaberite novi termin ispod.")
            except ValueError as e:
                _poruka("warning", str(e))
            st.session_state.pop(kljuc, None)
            st.cache_data.clear()
            st.rerun()
        if c2.button("Ne, ostavljam ovaj termin", key=f"{kljuc}_ne"):
            st.session_state.pop(kljuc, None)
            st.rerun()


def _prikazi_odabir_termina(sheet, ucenik, ucenik_id, komponente, df_grupe, df_rez):
    if not komponente:
        st.info("Nema programa za koje se bira termin (ili je odabir već obavljen).")
        return
    for komponenta in komponente:
        st.markdown(f"#### {KOMPONENTE.get(komponenta, komponenta)}")
        grupe_komp = df_grupe[df_grupe["program"] == komponenta].drop_duplicates("grupa_id") \
            if not df_grupe.empty else df_grupe
        moje = df_rez[(df_rez["ucenik_id"] == ucenik_id) & (df_rez["status"].isin(AKTIVNE_REZERVACIJE))
                      & (df_rez["grupa_id"].isin(grupe_komp.get("grupa_id", [])))] if not df_rez.empty else df_rez

        if not moje.empty:
            _moj_termin(sheet, ucenik_id, komponenta, moje.iloc[0], grupe_komp, df_grupe, df_rez)
            continue

        aktivne = grupe_komp[grupe_komp["aktivna"].astype(str).str.lower() == "da"] if not grupe_komp.empty else grupe_komp
        if aktivne.empty:
            st.info("Termini za ovaj program još nisu otvoreni. Javit ćemo vam se čim budu dostupni.")
            continue

        for _, grupa in aktivne.iterrows():
            dostupnost = izracunaj_dostupnost(grupa.to_dict(), df_rez)
            kljuc = f"rez_{komponenta}_{grupa['grupa_id']}"
            with st.container(border=True):
                c1, c2 = st.columns([3, 1])
                c1.write(f"**{grupa['dan']} {grupa['vrijeme']}** — {ucionica_javno(grupa['ucionica'])} · "
                         f"prvi termin **{_prvi_termin(grupa)}**")
                if dostupnost["status_boja"] == "zeleno":
                    c1.markdown(f":green[🟢 {dostupnost['slobodna']} slobodnih mjesta]")
                    status_nove = "Rezervirano"
                    natpis = "Rezerviraj"
                elif dostupnost["status_boja"] == "narancasto":
                    c1.markdown(f":orange[🟠 Popunjeno — {dostupnost['na_cekanju_uplate']} mjesta čeka potvrdu]")
                    status_nove = "Čekanje"
                    natpis = "Lista čekanja"
                else:
                    c1.markdown(":red[🔴 Popunjeno]")
                    c2.button("Popunjeno", key=kljuc, disabled=True)
                    continue

                if c2.button(natpis, key=kljuc, type="primary" if status_nove == "Rezervirano" else "secondary"):
                    # Svježa provjera iz Sheeta — zaštita od dvostrukog klika
                    svjeze = load_rezervacije(sheet)
                    vec = (not svjeze.empty) and not svjeze[
                        (svjeze["ucenik_id"] == ucenik_id) & (svjeze["grupa_id"] == grupa["grupa_id"])
                        & (svjeze["status"].isin(AKTIVNE_REZERVACIJE))].empty
                    if vec:
                        _poruka("warning", "Rezervacija za ovaj termin je već zabilježena.")
                    else:
                        kreiraj_rezervaciju(sheet, grupa["grupa_id"], ucenik_id, ucenik["ime_djeteta"],
                                            ucenik.get("mobitel_roditelja", ""), status=status_nove)
                        _poruka("success",
                                f"Rezervacija je evidentirana: {grupa['dan']} {grupa['vrijeme']} ({ucionica_javno(grupa['ucionica'])})"
                                " — mjesto ćemo uskoro potvrditi, a ponudu za plaćanje šaljemo naknadno." if status_nove == "Rezervirano"
                                else "Dodani ste na listu čekanja — javit ćemo vam se ako se mjesto oslobodi.")
                    st.cache_data.clear()
                    st.rerun()


# ------------------------------------------------------------------ obavijesti (prva kartica)

def _prikazi_obavijesti(sheet, ucenik, ucenik_id, obavijesti, linkovi, df_komentari, greska=False):
    if greska:
        st.info("Obavijesti trenutno nisu dostupne. Pokušajte malo kasnije ili nas nazovite.")
        return

    if not obavijesti and not linkovi:
        st.caption("Trenutno nema novih obavijesti.")
    for o in obavijesti:
        with st.container(border=True):
            st.markdown(("📌 " if o["vazno"] else "") + f"**{o['naslov']}**")
            if o["datum"]:
                st.caption(o["datum"])
            st.markdown(o["tekst"].replace("\n", "  \n"))

    if linkovi:
        st.markdown("#### 🔗 Važni linkovi")
        for l in linkovi:
            _gumb_link(l["naziv"], l["url"])
            if l["opis"]:
                st.caption(l["opis"])

    st.markdown("#### 💬 Napišite nam")
    st.caption("Komentar, pitanje ili napomena za CAKI — ostaje zabilježena uz učenika, a odgovor vidite ovdje. "
               "Za hitne stvari nazovite nas. Ne upisujte osjetljive osobne podatke.")
    with st.form("obrazac_komentar", clear_on_submit=True):
        od = st.radio("Tko piše?", OD_OPCIJE, horizontal=True)
        tekst = st.text_area("Vaša poruka", max_chars=MAX_KOMENTAR, height=120)
        poslano = st.form_submit_button("Pošalji", type="primary")
    if poslano:
        if not tekst.strip():
            st.warning("Upišite poruku.")
        elif previse_komentara(df_komentari, ucenik_id):
            st.warning("Danas ste već poslali nekoliko poruka. Za hitne stvari nazovite nas.")
        else:
            try:
                dodaj_komentar(sheet, ucenik_id, ucenik["ime_djeteta"], od, tekst)
            except Exception:
                st.error("Poruka nije poslana. Pokušajte ponovno ili nas nazovite.")
            else:
                _ucitaj_komentare.clear()
                _poruka("success", "Hvala! Poruka je zabilježena.")
                st.rerun()

    moji = komentari_ucenika(df_komentari, ucenik_id)
    if moji:
        with st.expander(f"Vaše poruke ({len(moji)})"):
            for k in moji:
                st.markdown(f"**{k['datum']}** · {k['od']}")
                st.markdown(_md_sigurno(k["tekst"]))
                if k["odgovor"]:
                    st.info("💬 **CAKI:** " + k["odgovor"].replace("\n", "  \n"))
                st.divider()


# ------------------------------------------------------------------ portal

def prikazi_portal():
    tema.primijeni()   # 3.11.2026.: tema kao CRM admin — mora biti prije ijednog elementa
    sheet = _init_sheet()

    # 12.10.2026.: veliki brojevi u zaglavlju više se ne režu ("Srijeda 15:0…") — manji font i dopušten prijelom
    st.markdown("""<style>
[data-testid="stMetricValue"] { font-size: 1.7rem; }
[data-testid="stMetricValue"] > div { white-space: normal; overflow: visible; text-overflow: clip; line-height: 1.25; }
</style>""", unsafe_allow_html=True)

    query_id = st.query_params.get("ucenik_id", "")
    # 3.11.2026. (redizajn): kad je šifra već u linku, polje za šifru je sklopljeno (manje nereda);
    # bez šifre u linku portal počinje naslovom i poljem za šifru, kao dosad.
    if query_id:
        with st.expander("🔑 Druga šifra učenika"):
            ucenik_id = st.text_input("Šifra učenika (dobili ste je u mailu)", value=query_id).strip().upper()
    else:
        st.title("📘 Moj CAKI")
        st.caption("Odabir termina, raspored, dolasci, instrukcije i plaćanja — sve na jednom mjestu.")
        ucenik_id = st.text_input("Šifra učenika (dobili ste je u mailu)", value=query_id).strip().upper()
    if not ucenik_id:
        st.info("Upišite šifru učenika.")
        st.stop()

    ucenik = dohvati_ucenika_po_id(_ucitaj("Učenici"), ucenik_id)
    if ucenik is None:
        st.error("Šifra nije pronađena. Provjerite jeste li je točno prepisali iz maila.")
        st.stop()

    if "_portal_poruka" in st.session_state:
        vrsta, tekst = st.session_state.pop("_portal_poruka")
        getattr(st, vrsta)(tekst)

    df_grupe = _ucitaj("Grupe")
    df_rez = _ucitaj_rezervacije()
    df_racuni = _ucitaj_racune()
    df_prijave = _ucitaj("Prijave")
    komponente = komponente_za_odabir(df_prijave, ucenik_id)
    bez_termina = treba_odabrati_termin(komponente, df_grupe, df_rez, ucenik_id)
    na_cekanju = samo_lista_cekanja(komponente, df_grupe, df_rez, ucenik_id)   # 9.12.2026. (US5427)
    raspored = portal_raspored_grupa(df_rez, df_grupe, ucenik_id, _ucitaj_razdoblja(), _ucitaj_praznike(),
                                     _ucitaj_otkazane())          # 18.12.2026.: + stupac „Prvi termin”
    raspored_matura = portal_raspored_matura(_ucitaj(naziv_taba_rasporeda_mature()), ucenik_id)   # 26.9.2026.
    tablica_dol, postotci = portal_dolasci(_ucitaj("Dolasci"), _ucitaj("Termini"), df_grupe, ucenik_id)
    # 31.10.2026.: uplate po ponudi (npr. gotovina, dio ili sve) — ako taba još nema, prazno
    try:
        df_uplate = _ucitaj("Uplate")
    except Exception:
        df_uplate = pd.DataFrame()
    dokumenti, dug = portal_naplata(df_racuni, ucenik_id, df_uplate)
    uplate_tbl = portal_uplate(df_uplate, df_racuni, ucenik_id)

    # --- Online testovi (19.10.2026.): kratice iz Test Buildera; ako tabovi ne postoje, portal radi kao prije ---
    try:
        df_online_testovi = _ucitaj_online_testove()
        df_online_rezultati = _ucitaj_online_rezultate()
        programi_ucenika = set(
            df_prijave.loc[df_prijave["ucenik_id"] == ucenik_id, "program_tip"].astype(str)
        ) if not df_prijave.empty and "program_tip" in df_prijave.columns else set()
        online_dostupni = online_testovi.testovi_za_ucenika(
            df_online_testovi, df_online_rezultati, ucenik_id, programi_ucenika, sada_zagreb().date())
        online_greska = ""
    except Exception:
        df_online_testovi, df_online_rezultati = [], []
        programi_ucenika, online_dostupni = set(), []
        online_greska = "Online testovi trenutno nisu dostupni — pokušajte malo kasnije."
    za_rjesavanje = len([t for t in online_dostupni if not t["rjeseno"]])
    moji_online_rezultati = online_testovi.rezultati_ucenika(df_online_rezultati, ucenik_id)

    # --- 05.11.2026.: CAKI testovi v2 (caki-testovi) — ISTI CRM Sheet, nove tablice
    # (Definicije_testova/Dodjele_ispita/Pokusaji). Moj CAKI ostaje JEDINI ulaz za učenika
    # (Cakijeva odluka 05.11.2026., v. TRACKER §5) — v2 se NE otvara kao zaseban portal, nego
    # se iscrtava OVDJE, unutar iste kartice 📝 Testovi, uz v1. Potpuno defanzivno: ako v2
    # tabovi ne postoje ili Sheet zapne, broji 0 i ne dira v1 ponašanje.
    try:
        v2_za_rjesavanje = v2_testovi.broj_za_rjesavanje(_init_sheet_testovi(), ucenik_id)
        v2_ima_testova = bool(v2_testovi.testovi_za_ucenika(_init_sheet_testovi(), ucenik_id))
    except Exception:                                   # noqa: BLE001
        v2_za_rjesavanje, v2_ima_testova = 0, False
    za_rjesavanje += v2_za_rjesavanje

    # --- Obavijesti (15.10.2026.): ako tabovi ne postoje / Google zapne, ostatak portala radi dalje ---
    try:
        # 21.10.2026.: uz predmete šaljemo i GRUPE učenika (dan × termin × učionica), pa gumb
        # (npr. WhatsApp grupa) može vidjeti samo njegova grupa.
        oznake = oznake_ucenika(_ucitaj("Prijave"), ucenik_id,
                                matura_oznake=list(raspored_matura["Predmet"]) if not raspored_matura.empty else (),
                                matura_kante=kante_ucenika(_ucitaj(naziv_taba_rasporeda_mature()), ucenik_id),
                                grupe_upisa=grupe_ucenika_upisi(df_rez, ucenik_id))
        obavijesti = obavijesti_za_ucenika(_ucitaj_obavijesti(), ucenik_id, oznake)
        linkovi = linkovi_za_ucenika(_ucitaj_linkove(), ucenik_id, oznake)
        df_komentari, obav_greska = _ucitaj_komentare(), False
    except Exception:
        obavijesti, linkovi, df_komentari, obav_greska = [], [], pd.DataFrame(), True

    # --- 📈 Napredak (21.10.2026.): osvrti profesora. Ako tab još ne postoji, kartice nema. ---
    try:
        osvrti = osvrt_napretka.poruke_ucenika(_ucitaj_napredak(), ucenik_id)
    except Exception:
        osvrti = []

    # --- Zaglavlje: tko je i najvažnije u 3 broja (3.11.2026.: bijela kartica kao u CRM-u) ---
    with tema.kutija("mc_zaglavlje"):
        import html as _h
        tema.html_(f'<div class="kc-pozdrav">Moj CAKI · {_h.escape(ucenik_id)}</div>'
                   f'<div class="kc-h1">👋 {_h.escape(str(ucenik["ime_djeteta"]))}</div>')
        m1, m2, m3 = st.columns([2.4, 1, 1.5])
        prvi = raspored if not raspored.empty else raspored_matura
        m1.metric("📅 Grupa", f"{prvi.iloc[0]['Dan']} {prvi.iloc[0]['Vrijeme']}" if not prvi.empty else "—",
                  help="Prvi termin u tjednu, s vremenom (svi termini i datumi početka su u kartici Raspored).")
        ukupno_dol = round(sum(postotci.values()) / len(postotci)) if postotci else None
        m2.metric("✅ Dolasci", f"{ukupno_dol} %" if ukupno_dol is not None else "—")
        m3.metric("💶 Za uplatu", f"{centi_u_tekst(dug)} €" if dug else "0,00 €")
    if bez_termina:
        st.warning("📅 **Odaberite termin nastave** — kartica *📅 Odabir termina* ispod.")
    if na_cekanju:
        st.warning("🕐 **Na listi ste čekanja** (" + ", ".join(KOMPONENTE.get(k, k) for k in na_cekanju) + ") — "
                   "u kartici *📅 Odabir termina* vidite slobodna mjesta i možete odmah prijeći u drugu grupu.")

    naziv_obav = f"📣 Obavijesti ({len(obavijesti)})" if obavijesti else "📣 Obavijesti"
    naziv_testovi = f"📝 Testovi ({za_rjesavanje})" if za_rjesavanje else "📝 Testovi"
    nazivi = [naziv_obav]
    hitno_odabir = bool(bez_termina or na_cekanju)
    if komponente and hitno_odabir:
        nazivi.append("📅 Odabir termina")
    if online_dostupni or moji_online_rezultati or v2_ima_testova:
        nazivi.append(naziv_testovi)
    nazivi += ["🗓️ Raspored", "✅ Dolasci", "💶 Plaćanja"]
    if osvrti:
        nazivi.append("📈 Napredak")
    nazivi.append("🙋 Moji podaci")
    if komponente and not hitno_odabir:
        nazivi.append("📅 Odabir termina")
    # 3.11.2026. (Claude, redizajn): traka kartica od gumba — iscrtava se SAMO odabrana kartica
    # (st.tabs je na svaki klik računao i čitao sve kartice → sporije i više čitanja Sheeta).
    aktivna = tema.nav(nazivi, "mc", zadano="📅 Odabir termina" if hitno_odabir else None)
    kartice = {n_: None for n_ in nazivi}

    def _je(n_):
        return re.sub(r"\s*\(\d+\)$", "", n_) == aktivna

    if _je(naziv_obav):
        _prikazi_obavijesti(sheet, ucenik, ucenik_id, obavijesti, linkovi, df_komentari, obav_greska)

    if naziv_testovi in kartice:
        if _je(naziv_testovi):
            if online_greska:
                st.info(online_greska)
            else:
                # 21.10.2026.: zaseban Sheet-objekt (isti Sheet, drugi servisni racun) da
                # upis rezultata ide preko racuna posvecenog sustavu testiranja, ne preko
                # dijeljenog racuna cijelog portala -- v. _init_sheet_testovi().
                online_testovi.prikazi_testove(
                    st, _init_sheet_testovi(), df_online_testovi, df_online_rezultati, ucenik,
                    ucenik_id, programi_ucenika, sada_zagreb())

            # 05.11.2026.: CAKI testovi v2 — isti ucenik_id, drugi tabovi u istom Sheetu.
            # Ako nešto zapne, ne prikazuje ništa (ne ruši v1 prikaz iznad).
            try:
                v2_testovi.prikazi_testove(st, _init_sheet_testovi(), ucenik_id)
            except Exception as _e_v2:                          # noqa: BLE001
                st.caption(f"⚠️ CAKI testovi v2 trenutno nisu dostupni ({_e_v2}).")

            # 📊 Stari rezultati simulacija (prije su bili u zasebnom tabu `Rezultati`)
            try:
                _stari = portal_rezultati(_ucitaj("Rezultati"), ucenik_id)
                if not _stari.empty:
                    st.divider()
                    st.markdown("#### 📊 Rezultati simulacija")
                    st.dataframe(
                        _stari, hide_index=True, width="stretch",
                        column_config={"Postotak": st.column_config.ProgressColumn(
                            min_value=0, max_value=100, format="%d %%")})
            except Exception:                       # noqa: BLE001
                pass

    if "📅 Odabir termina" in kartice:
        if _je("📅 Odabir termina"):
            _prikazi_odabir_termina(sheet, ucenik, ucenik_id, komponente, df_grupe, df_rez)

    if _je("🗓️ Raspored"):
        razdoblja, praznici = _ucitaj_razdoblja(), _ucitaj_praznike()
        # 21.10.2026.: predmeti Mature koji su prijavljeni, a termin im još nije određen (npr. HRV i ENG
        # koji počinju u siječnju) — roditelj mora vidjeti da je prijava zaprimljena.
        bez_termina_m = matura_bez_termina(_ucitaj("Prijave"), _ucitaj(naziv_taba_rasporeda_mature()), ucenik_id,
                                           razdoblja=razdoblja)
        if not raspored_matura.empty or bez_termina_m:
            st.markdown("#### Pripreme za Maturu")
        if not raspored_matura.empty:
            raspored_matura = raspored_matura.copy()
            raspored_matura["Početak"] = [pocetak_predmeta(r["Predmet"], r["Dan"], razdoblja, praznici)
                                          for _, r in raspored_matura.iterrows()]
            st.dataframe(raspored_matura, hide_index=True, width="stretch")
            st.caption("Tjedni raspored po predmetima. U stupcu *Početak* je datum prvog sata za svaki predmet "
                       "(početak nastave razlikuje se po predmetu). Ako piše „Javit ćemo“, datum još nije određen.")
        if bez_termina_m:
            st.info(tekst_bez_termina(bez_termina_m))
        cekanje_tbl = raspored_liste_cekanja(df_rez, df_grupe, ucenik_id)      # 9.12.2026.
        prikaz_grupa = pd.concat([raspored, cekanje_tbl], ignore_index=True) if not cekanje_tbl.empty else raspored
        if not prikaz_grupa.empty or raspored_matura.empty:
            st.markdown("#### Grupna nastava")
            if prikaz_grupa.empty:
                st.info("Nema rezerviranih termina grupne nastave.")
            else:
                st.dataframe(prikaz_grupa, hide_index=True, width="stretch")
                _svi_datumi_grupa(df_rez, df_grupe, ucenik_id)    # 18.12.2026.
                if "📅 Odabir termina" in kartice:
                    # 9.12.2026.: prijelaz u drugu grupu / otkazivanje je u kartici 📅 Odabir termina
                    st.button("🔀 Promijeni ili otkaži termin grupe", key="raspored_promijeni",
                              on_click=tema.idi_na, args=("mc", "📅 Odabir termina"))
        st.markdown("#### Instrukcije")
        df_instr_p = _ucitaj("Instrukcije_termini")
        instr = portal_instrukcije(df_instr_p, df_racuni, ucenik_id)
        if instr.empty:
            st.info("Nema evidentiranih instrukcija.")
        else:
            st.dataframe(instr, hide_index=True, width="stretch",
                         column_config={"Cijena (€)": st.column_config.NumberColumn(format="%.2f")})
            st.caption("📒 Bilješku sa sata piše profesor (što se radilo, domaća zadaća). Termin otkažite najkasnije "
                       "24 sata ranije — kasnije otkazivanje i nedolazak se naplaćuju.")
        try:  # 17.10.2026.: teme i zadaća po satu (ocjena sata i interna napomena se NE prikazuju)
            sat_tablica = sat_za_roditelja(df_instr_p, ucenik_id)
        except Exception:
            sat_tablica = None
        if sat_tablica is not None and not sat_tablica.empty:
            st.markdown("#### 📚 Što smo radili i zadaća")
            st.dataframe(sat_tablica, hide_index=True, width="stretch")

        paketi = portal_paketi(_ucitaj(PAKETI_TAB), df_instr_p, ucenik_id)
        if not paketi.empty:
            st.markdown("#### 📦 Paket sati")
            st.dataframe(paketi, hide_index=True, width="stretch")

    if _je("✅ Dolasci"):
        if tablica_dol.empty:
            st.info("Još nema evidentiranih dolazaka.")
        else:
            stupci = st.columns(min(len(postotci), 3) or 1)
            for i, (grupa, posto) in enumerate(postotci.items()):
                stupci[i % len(stupci)].metric(grupa, f"{posto} %",
                                               help="Udio termina na kojima je učenik bio prisutan (uživo ili online).")
            st.dataframe(tablica_dol, hide_index=True, width="stretch")

    if _je("💶 Plaćanja"):
        # 21.10.2026. (Cakijev nalaz): program plaćen gotovinom nema dokument u Solu, pa se dosad
        # u portalu nije vidjelo da je plaćen. Prikazuje se samo oznaka — bez iznosa.
        for g_ in portal_gotovina(df_prijave, ucenik_id):
            st.success(f"✅ Plaćeno gotovinom — {g_['program']} · {g_['opis']}")
        if dokumenti.empty:
            st.info("Nema poslanih ponuda ni računa.")
        else:
            if dug > 0:
                st.metric("Otvoreno za uplatu", f"{centi_u_tekst(dug)} €")
            else:
                st.success("Sve poslane ponude su plaćene. Hvala!")
            st.dataframe(dokumenti, hide_index=True, width="stretch", column_config={
                "Iznos (€)": st.column_config.NumberColumn(format="%.2f"),
                "Uplaćeno (€)": st.column_config.NumberColumn(format="%.2f"),
                "Preostalo (€)": st.column_config.NumberColumn(format="%.2f"),
                "Dokument": st.column_config.LinkColumn(display_text="PDF"),
            })
            if not uplate_tbl.empty:
                st.markdown("**Evidentirane uplate**")
                st.dataframe(uplate_tbl, hide_index=True, width="stretch", column_config={
                    "Iznos (€)": st.column_config.NumberColumn(format="%.2f"),
                })

    if _je("🙋 Moji podaci"):
        # 21.10.2026. (Cakijev zahtjev): učenik/roditelj sam dopuni školu, razred i fakultet.
        # Mijenjaju se SAMO ta četiri polja — ime, kontakti i programi ostaju na adminu.
        st.caption("Dopunite podatke o školi i razredu. Ostale podatke (ime, kontakt, programe) "
                   "mijenja CAKI centar — za ispravak nam javite.")
        skole_p = skole_iz_baze(_ucitaj("Učenici"))
        skola_p = str(ucenik.get("skola", "") or "").strip()
        opcije_p = ["— nije upisano —"] + sorted(set(skole_p) | ({skola_p} if skola_p else set())) \
            + ["➕ Druga škola (upišite)"]
        with st.form("moji_podaci"):
            izbor_p = st.selectbox("Škola koju pohađam", opcije_p,
                                   index=opcije_p.index(skola_p) if skola_p in opcije_p else 0)
            druga_p = st.text_input("Ako škole nema na popisu, upišite je ovdje", "")
            razred_p_sad = razred_sada(ucenik)
            razred_p = st.selectbox("Razred (ove školske godine)", RAZREDI,
                                    index=RAZREDI.index(razred_p_sad) if razred_p_sad in RAZREDI else 0,
                                    format_func=lambda r: r or "— nije upisano —")
            fak_p = st.text_input("Fakultet (ako ste student)", str(ucenik.get("fakultet", "") or ""))
            stud_p = st.text_input("Što studirate", str(ucenik.get("studij", "") or ""))
            if st.form_submit_button("💾 Spremi moje podatke", type="primary"):
                nova_skola = druga_p.strip() or ("" if izbor_p.startswith(("—", "➕")) else izbor_p)
                try:
                    postavi_razred(sheet, ucenik_id, razred_p, skola=nova_skola,
                                   fakultet=fak_p.strip(), studij=stud_p.strip())
                    _poruka("success", "Hvala — podaci su spremljeni.")
                except ValueError as e_p:
                    _poruka("error", str(e_p))
                st.cache_data.clear()
                st.rerun()
        if razred_sada(ucenik) == RAZRED_MATURA:
            st.info("🎓 Ove godine ste u 4. razredu — javite nam se za pripreme za Maturu ili za "
                    "ispite na fakultetu.")

    # 01.11.2026.: tab `📊 Rezultati` uklonjen (duplirao je online testove iz `📝 Testovi`).
    # Ostaju samo STARI rezultati simulacija — prikazuju se na kraju kartice `📝 Testovi`.
    _stari_rezultati = None
    try:
        _stari_rezultati = portal_rezultati(_ucitaj("Rezultati"), ucenik_id)
    except Exception:                                   # noqa: BLE001
        _stari_rezultati = None

    if "📈 Napredak" in kartice:
        if _je("📈 Napredak"):
            # 21.10.2026.: profesor piše osvrt iz 👩‍🎓 Moji učenici (baza fraza). Ovdje je samo prikaz;
            # roditelj vidi isključivo poruke namijenjene SVOM djetetu i samo one koje su poslane.
            st.caption("Osvrti profesora na napredak — uz svaki piše razdoblje na koje se odnosi.")
            for o_ in osvrti:
                with st.container(border=True):
                    naslov_o = o_["razdoblje"] or o_["datum"]
                    if o_["predmet"]:
                        naslov_o += f" · {o_['predmet']}"
                    st.markdown(f"**{naslov_o}**")
                    d_o = u_datum(o_["datum"])
                    detalji = " · ".join(x for x in [f"poslano {d_o.strftime('%d.%m.%Y.')}" if d_o else "",
                                                     o_["nastavnik"]] if x)
                    if detalji:
                        st.caption(detalji)
                    st.markdown(o_["tekst"].replace("\n", "  \n"))

    st.divider()
    st.caption(f"Pitanja? {KONTAKT}")
