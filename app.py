import altair as alt
import time
import os
import json
import urllib.parse
import requests
import feedparser
import yfinance as yf
import finnhub
import pandas as pd
import gspread
import streamlit as st
from google import genai
from google.oauth2.service_account import Credentials
from pydantic import BaseModel, Field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo


GEMINI_API_KEY = st.secrets["GEMINI_API_KEY"]
FINNHUB_API_KEY = st.secrets["FINNHUB_API_KEY"]
NTFY_EMNE = st.secrets["NTFY_EMNE"]
SHEET_URL = st.secrets["SHEET_URL"]

def hent_aktieliste(sheet):
    try:
        ws = sheet.worksheet("Aktieliste")
    except gspread.WorksheetNotFound:
        ws = sheet.add_worksheet(title="Aktieliste", rows=100, cols=3)
        ws.append_row(["Navn", "Ticker", "Aktiv"])
        return pd.DataFrame(columns=["Navn", "Ticker", "Aktiv"]), ws

    data = ws.get_all_records()
    df = pd.DataFrame(data)
    if df.empty or "Aktiv" not in df.columns:
        ws.clear()
        ws.append_row(["Navn", "Ticker", "Aktiv"])
        return pd.DataFrame(columns=["Navn", "Ticker", "Aktiv"]), ws

    df["Aktiv"] = df["Aktiv"].astype(str).str.upper() == "TRUE"
    return df, ws
    
def hent_eksterne_ai_svar(spreadsheet, ticker):
    try:
        ws = spreadsheet.worksheet("Ekstern_AI")
        records = ws.get_all_records()
        relevante = [r for r in records if str(r.get("Ticker", "")).strip() == ticker]
        if not relevante:
            return "Ingen eksterne vurderinger fra ChatGPT/Claude endnu."
        tekst = ""
        for r in relevante[-3:]:  # Tager de 3 nyeste vurderinger med
            tekst += f"- {r.get('Dato')} ({r.get('AI_Model')}): {r.get('Anbefaling')} (Kurs: {r.get('Kurs')}) -> {r.get('Begrundelse')}\n"
        return tekst
    except Exception:
        return "Ingen eksterne vurderinger fra ChatGPT/Claude endnu."
    

def soeg_aktier_yahoo(soegeord):
    if not soegeord or len(soegeord.strip()) < 2:
        return []
    forslag = []
    # 1. Primær søgning via Yahoo Finance
    try:
        url = f"https://yahoo.com{urllib.parse.quote(soegeord)}&quotesCount=8&newsCount=0"
        headers = {"User-Agent": "Mozilla/5.0"}
        res = requests.get(url, headers=headers, timeout=5).json()
        for q in res.get("quotes", []):
            if q.get("quoteType") in ["EQUITY", "ETF"]:
                navn = q.get("shortname") or q.get("longname") or q.get("symbol")
                ticker = q.get("symbol")
                boers = q.get("exchDisp", "")
                forslag.append((f"{navn} ({ticker}) - {boers}", navn, ticker))
    except Exception:
        pass

    # 2. Backup via Finnhub (hvis Yahoo blokerer serverens IP)
    if not forslag:
        try:
            res_fh = finnhub_client.symbol_lookup(soegeord)
            for item in res_fh.get("result", [])[:8]:
                navn = item.get("description") or item.get("symbol")
                ticker = item.get("symbol")
                forslag.append((f"{navn} ({ticker})", navn, ticker))
        except Exception:
            pass

    return forslag


def vis_overvaagningsliste(sheet):
    st.subheader("📋 Overvågningsliste (Køb / Hold / Sælg)")
    df_aktier, ws_aktier = hent_aktieliste(sheet)

    # 1. Formular til at tilføje ny aktie
    with st.expander("➕ Søg og tilføj ny aktie"):
        soegeord = st.text_input("Søg efter firmanavn eller ticker (f.eks. Apple, Vestas, Microsoft):", key="aktie_soeg")
        
        if soegeord:
            forslag = soeg_aktier_yahoo(soegeord)
            if forslag:
                valgt_label = st.selectbox(
                    "Vælg den rigtige aktie fra listen:",
                    options=[f[0] for f in forslag],
                    key="aktie_forslag_valg"
                )
                # Find navn og ticker for det valgte forslag
                valgt_obj = next(f for f in forslag if f[0] == valgt_label)
                ny_navn, ny_ticker = valgt_obj[1], valgt_obj[2]

                if st.button("Tilføj valgte aktie", type="primary"):
                    if not df_aktier.empty and ny_ticker in df_aktier["Ticker"].values:
                        st.warning(f"{ny_navn} ({ny_ticker}) findes allerede på listen.")
                    else:
                        ws_aktier.append_row([ny_navn, ny_ticker, True], value_input_option="USER_ENTERED")
                        st.success(f"{ny_navn} ({ny_ticker}) er tilføjet!")
                        st.rerun()
            else:
                st.info("Ingen aktier fundet – prøv et andet søgeord.")


    # 2. Interaktiv tabel med flueben
    if not df_aktier.empty:
        redigeret_df = st.data_editor(
            df_aktier,
            column_config={
                "Aktiv": st.column_config.CheckboxColumn("Hold øje med", default=True),
                "Navn": st.column_config.TextColumn("Aktie", disabled=True),
                "Ticker": st.column_config.TextColumn("Ticker", disabled=True),
            },
            hide_index=True,
            use_container_width=True,
            key="aktie_editor"
        )

        if st.button("💾 Gem valg"):
            # Overskriv fanen med opdaterede flueben
            ws_aktier.clear()
            ws_aktier.append_row(["Navn", "Ticker", "Aktiv"])
            raekker = [
                [row["Navn"], row["Ticker"], bool(row["Aktiv"])]
                for _, row in redigeret_df.iterrows()
            ]
            if raekker:
                ws_aktier.append_rows(raekker, value_input_option="USER_ENTERED")
            st.success("Overvågningslisten er opdateret i Google Sheets!")
            st.rerun()

        # Returner kun de aktier, hvor der er sat flueben
        aktive_aktier = dict(zip(
            redigeret_df[redigeret_df["Aktiv"]]["Navn"],
            redigeret_df[redigeret_df["Aktiv"]]["Ticker"]
        ))
        return aktive_aktier
    return {}

ai_client = genai.Client(api_key=GEMINI_API_KEY)
finnhub_client = finnhub.Client(api_key=FINNHUB_API_KEY)

st.set_page_config(page_title="AI Aktieagent", page_icon="📈", layout="wide")
@st.cache_resource(ttl=600)
def hent_google_sheet():
    s = chr(47)
    g_api = "www." + "googleapis." + "com"
    o_api = "oauth2." + "googleapis." + "com"
    a_api = "accounts." + "google." + "com"
    scopes = [
        f"https:{s}{s}{g_api}{s}auth{s}spreadsheets",
        f"https:{s}{s}{g_api}{s}auth{s}drive"
    ]
    info = dict(st.secrets["gcp_service_account"])
    info["private_key"] = info["private_key"].replace("\\n", "\n")
    info["token_uri"] = f"https:{s}{s}{o_api}{s}token"
    info["auth_uri"] = f"https:{s}{s}{a_api}{s}o{s}oauth2{s}auth"
    creds = Credentials.from_service_account_info(info, scopes=scopes)
    client = gspread.authorize(creds)
    return client.open_by_url(SHEET_URL).sheet1
@st.cache_resource(ttl=600)
def hent_hele_regnearket():
    s = chr(47)
    g_api = "www." + "googleapis." + "com"
    o_api = "oauth2." + "googleapis." + "com"
    a_api = "accounts." + "google." + "com"
    scopes = [
        f"https:{s}{s}{g_api}{s}auth{s}spreadsheets",
        f"https:{s}{s}{g_api}{s}auth{s}drive"
    ]
    info = dict(st.secrets["gcp_service_account"])
    info["private_key"] = info["private_key"].replace("\\n", "\n")
    info["token_uri"] = f"https:{s}{s}{o_api}{s}token"
    info["auth_uri"] = f"https:{s}{s}{a_api}{s}o{s}oauth2{s}auth"
    creds = Credentials.from_service_account_info(info, scopes=scopes)
    client = gspread.authorize(creds)
    return client.open_by_url(SHEET_URL)


def send_mobil_notifikation(ticker, firmanavn, anbefaling, pris, valuta, begrundelse, tvunget=False):
    if tvunget or "KØB" in anbefaling.upper() or "SÆLG" in anbefaling.upper():
        s = chr(47)
        url = f"https:{s}{s}ntfy.sh{s}{NTFY_EMNE}"
        titel = f"{anbefaling.upper()}: {firmanavn} ({ticker})".encode("utf-8")
        besked = f"Kurs: {pris} {valuta}\n\n{begrundelse[:200]}".encode("utf-8")
        try:
            r = requests.post(url, data=besked, headers={"Title": titel}, timeout=10)
            return r.status_code == 200, f"Statuskode: {r.status_code}"
        except Exception as e:
            return False, str(e)
    return False, "Sprang over (HOLD)"

class AktieVurdering(BaseModel):
    anbefaling: str = Field(description="Skal være enten KØB, HOLD eller SÆLG")
    sentiment_score: int = Field(description="Nyhedernes stemning fra -10 til +10")
    begrundelse: str = Field(description="Grundig sammenfatning på dansk")
    risici: list[str] = Field(description="De 2-3 største risikofaktorer")

def hent_data(ticker: str):
    aktie = yf.Ticker(ticker)
    info = aktie.info
    firmanavn = info.get("shortName", ticker)
    hist_1y = aktie.history(period="1y")
    hist = hist_1y.tail(65)
    teknik_tekst = "Ikke nok historik."
    rsi = None
    if len(hist) > 14:
        start_pris = hist['Close'].iloc[0]
        slut_pris = hist['Close'].iloc[-1]
        udvikling_3m = ((slut_pris - start_pris) / start_pris) * 100
        sma_50 = hist['Close'].tail(50).mean()
        delta = hist['Close'].diff()
        gain = (delta.where(delta > 0, 0)).rolling(window=14).mean()
        loss = (-delta.where(delta < 0, 0)).rolling(window=14).mean()
        rs = gain / loss
        rsi = 100 - (100 / (1 + rs.iloc[-1]))
        teknik_tekst = f"3 mdr. udvikling: {udvikling_3m:.2f}%, SMA50: {sma_50:.2f}, RSI: {rsi:.1f}"

    noegletal = {
        "firmanavn": firmanavn,
        "pris": info.get('currentPrice', 'N/A'),
        "valuta": info.get('currency', ''),
        "pe": info.get('trailingPE', 'N/A'),
        "rsi": f"{rsi:.1f}" if rsi else "N/A",
        "tekst": f"Kurs: {info.get('currentPrice', 'N/A')}, P/E: {info.get('trailingPE', 'N/A')}, {teknik_tekst}"
    }
    return noegletal, hist

def hent_nyheder(ticker: str, firmanavn: str):
    nyheds_liste = list()
    if not ticker.upper().endswith(".CO"):
        i_dag = datetime.now().strftime('%Y-%m-%d')
        syv_dage = (datetime.now() - timedelta(days=7)).strftime('%Y-%m-%d')
        try:
            for a in finnhub_client.company_news(ticker, _from=syv_dage, to=i_dag)[:5]:
                nyheds_liste.append(f"[Finnhub] {a['headline']}: {a['summary']}")
        except Exception:
            pass
    soegeord = urllib.parse.quote(f"{firmanavn} aktie")
    s = chr(47)
    domaene = "news." + "google." + "com"
    rss_url = f"https:{s}{s}{domaene}{s}rss{s}search?q={soegeord}&hl=da&gl=DK&ceid=DK:da"
    for entry in feedparser.parse(rss_url).entries[:5]:
        nyheds_liste.append(f"[Dansk Nyhed] {entry.title}")
    return nyheds_liste if nyheds_liste else ["Ingen nyere nyheder fundet."]

def hent_tidligere_erfaring(ticker: str, aktuel_pris) -> str:
    try:
        sheet = hent_google_sheet()
        records = sheet.get_all_records()
        tidligere = [r for r in records if str(r.get("Ticker")).upper() == ticker.upper()]
        if not tidligere or aktuel_pris == "N/A":
            return "Ingen tidligere analyser af denne aktie i historikken."
        
        erfaringer = list()
        for r in tidligere[-3:]:
            gl_kurs = float(r.get("Kurs_ved_analyse", 0))
            if gl_kurs > 0:
                udvikling = ((float(aktuel_pris) - gl_kurs) / gl_kurs) * 100
                anb = str(r.get("Anbefaling", "")).upper()
                if "KØB" in anb:
                    dom = "RAMTE PLET" if udvikling > 0 else "RAMTE FORKERT"
                elif "SÆLG" in anb:
                    dom = "RAMTE PLET" if udvikling < 0 else "RAMTE FORKERT"
                else:
                    dom = "NEUTRAL (HOLD)"
                erfaringer.append(
                    f"- Dato {r.get('Dato')}: Du anbefalede {anb} ved kurs {gl_kurs}. Kursen har siden ændret sig {udvikling:+.2f}% ({dom}). Din begrundelse dengang var: '{r.get('Begrundelse')}'"
                )
        return "\n".join(erfaringer) if erfaringer else "Ingen brugbar kurs-historik."
    except Exception:
        return "Kunne ikke hente tidligere erfaringer."

def kør_ai_analyse(ticker: str, noegletal: dict, nyheder: list):
    erfaring = hent_tidligere_erfaring(ticker, noegletal['pris'])
    eksterne_svar = hent_eksterne_ai_svar(hent_hele_regnearket(), ticker)
    prompt = f"""
    Analyser {noegletal['firmanavn']} ({ticker}) på fejlfrit dansk.
    Vurder nøgletal, tekniske indikatorer (RSI/SMA50) og aktuelle nyheder.
    
    VIGTIG SELVREFLEKSION (DINE TIDLIGERE VURDERINGER AF DENNE AKTIE):
    {erfaring}
    Brug denne historik aktivt: Hvis dine tidligere anbefalinger ramte forkert, så overvej hvilken årsag eller risiko du overså dengang, og nævn kort i din begrundelse hvordan dine tidligere vurderinger har klaret sig.
    
    EKSTERNE SECOND OPINIONS (ChatGPT / Claude):
    {eksterne_svar}
    (Tag hensyn til eventuelle uenigheder eller pointer fra ChatGPT/Claude i din vurdering).
    
    --- NØGLETAL & TEKNIK ---
    {noegletal['tekst']}
    
    --- AKTUELLE NYHEDER ---
    {' | '.join(nyheder)}
    """
    modeller = [
        "gemini-3.5-flash-lite",
        "gemini-3.5-flash",
        "gemini-3.5-flash-lite",
        "gemini-3.5-flash"
    ]
    
    sidste_fejl = ""
    for valgt_model in modeller:
        try:
            response = ai_client.models.generate_content(
                model=valgt_model,
                contents=prompt,
                config={
                    "response_mime_type": "application/json",
                    "response_schema": AktieVurdering,
                    "temperature": 0.2
                }
            )
            return json.loads(response.text)
        except Exception as e:
            sidste_fejl = f"{valgt_model}: {e}"
            time.sleep(5)



    # Automatisk backup via Mistral AI hvis Gemini fejler
    mistral_key = st.secrets.get("MISTRAL_API_KEY", "")
    if mistral_key:
        try:
            m_prompt = prompt + '\n\nSvar UDELUKKENDE med valid JSON i dette format: {"anbefaling": "KØB/HOLD/SÆLG", "sentiment_score": 0, "begrundelse": "...", "risici": ["...", "..."]}'
            m_res = requests.post(
                "https://api." + "mistral.ai/v1/chat/completions",
                headers={"Authorization": f"Bearer {mistral_key}", "Content-Type": "application/json"},
                json={
                    "model": "mistral-small-latest",
                    "messages": [{"role": "user", "content": m_prompt}],
                    "response_format": {"type": "json_object"},
                    "temperature": 0.2
                },
                timeout=20
            )
            if m_res.status_code == 200:
                return json.loads(m_res.json()["choices"][0]["message"]["content"])
        except Exception as me:
            sidste_fejl += f" | Mistral: {me}"

    st.error(f"AI-fejl: {sidste_fejl}")
    return None




st.title("📈 Din Personlige AI-Aktieagent")


def gem_i_historik(ticker, firmanavn, pris, valuta, anbefaling, score, begrundelse):
    sheet = hent_google_sheet()
    pris_str = str(round(float(pris), 2)).replace(".", ",") if pris != "N/A" else "0"
    sheet.append_row([
    datetime.now(ZoneInfo("Europe/Copenhagen")).strftime("%Y-%m-%d %H:%M"), ticker, firmanavn,
        pris_str, valuta,
        anbefaling.upper(), int(score), begrundelse
    ], value_input_option="USER_ENTERED")



with st.sidebar:
    regneark = hent_hele_regnearket()
    C25_AKTIER = vis_overvaagningsliste(regneark)
    
    st.divider()
    valgte_danske = st.multiselect(
        "Vælg aktier til hurtig-scan:",
        options=list(C25_AKTIER.keys()),
        default=list(C25_AKTIER.keys())[:3]
    )
    ekstra_tickere = st.text_input("Ekstra tickere (engangstjek):", value="")
    koer_watchlist = st.button("🔍 Scan valgte", type="primary", use_container_width=True)
    koer_hele_c25 = st.button("📋 Scan hele overvågningslisten", use_container_width=True)

C25_NORMAL_PRIS = {
    "NOVO-B.CO": 300, "DSV.CO": 1400, "VWS.CO": 160, "ORSTED.CO": 150,
    "DANSKE.CO": 350, "CARL-B.CO": 1000, "MAERSK-B.CO": 12000, "MAERSK-A.CO": 12000,
    "NSIS-B.CO": 450, "GMAB.CO": 370, "PNDORA.CO": 900, "COLO-B.CO": 470,
    "TRYG.CO": 170, "DEMANT.CO": 380, "GN.CO": 135, "AMBU-B.CO": 90,
    "BAVA.CO": 260, "ISS.CO": 310, "JYSK.CO": 550, "NKT.CO": 760,
    "NDA-DK.CO": 115, "ROCK-B.CO": 175, "RBREW.CO": 500, "SYDB.CO": 400, "ZEAL.CO": 230
}

def rens_og_ret_kurser(df):
    if df.empty or "Kurs_ved_analyse" not in df.columns:
        return df

    def ret_tal(row):
        s = str(row["Kurs_ved_analyse"]).strip()
        if not s or s.lower() == "nan":
            return 0.0
        if "," in s and "." not in s:
            s = s.replace(",", ".")
        elif "." in s and "," in s:
            s = s.replace(".", "").replace(",", ".")
        try:
            kurs = float(s)
        except Exception:
            return 0.0

        ticker = str(row.get("Ticker", ""))
        valuta = str(row.get("Valuta", ""))

        # Ret C25-aktier mod deres normalpris (f.eks. 14065 -> 1406.5)
        if ticker in C25_NORMAL_PRIS:
            normal = C25_NORMAL_PRIS[ticker]
            while kurs > normal * 4:
                kurs /= 10.0
        # Ret udenlandske aktier (f.eks. NVDA = 14144 -> 141.44)
        elif valuta == "USD" and kurs > 2500:
            while kurs > 2500:
                kurs /= 10.0

        return round(kurs, 2)

    df["Kurs_ved_analyse"] = df.apply(ret_tal, axis=1)
    df["Kurs_num"] = df["Kurs_ved_analyse"]
    return df





# --- FORSIDE: LIVE CIRKELDIAGRAM OVER TRÆFSIKKERHED ---
try:
    _sheet = hent_google_sheet()
    _l_records = _sheet.spreadsheet.worksheet("Læringslog").get_all_records()
    if _l_records:
        _df_l = pd.DataFrame(_l_records)
        rigtige = int((_df_l["Resultat"].astype(str).str.upper() == "RIGTIGT").sum())
        forkerte = int((_df_l["Resultat"].astype(str).str.upper() == "FORKERT").sum())
        total = rigtige + forkerte

        if total > 0:
            col_chart, col_stats = st.columns([1.2, 1])
            with col_chart:
                st.markdown("#### 🎯 AI Træfsikkerhed (KØB/SÆLG)")
                pie_df = pd.DataFrame({
                    "Resultat": ["✅ Ramt rigtigt", "❌ Ramt forkert"],
                    "Antal": [rigtige, forkerte]
                })
                cirkel = (
                    alt.Chart(pie_df)
                    .mark_arc(innerRadius=38, outerRadius=65)
                    .encode(
                        theta=alt.Theta(field="Antal", type="quantitative"),
                        color=alt.Color(
                            field="Resultat",
                            type="nominal",
                            scale=alt.Scale(
                                domain=["✅ Ramt rigtigt", "❌ Ramt forkert"],
                                range=["#2ecc71", "#e74c3c"]
                            ),
                            legend=alt.Legend(
                                title=None,
                                orient="bottom",
                                direction="vertical",
                                padding=12
                            )
                        ),
                        tooltip=["Resultat", "Antal"]
                    )
                    .properties(height=280)
                )
                st.altair_chart(cirkel, use_container_width=True)


            with col_stats:
                st.markdown("### 📊 Samlet Score")
                hitrate = (rigtige / total) * 100
                st.metric("Træfsikkerhed", f"{hitrate:.1f}%", f"{rigtige} af {total} kald ramt")
                st.caption("Opdateres automatisk hver dag efter kl. 16:30 ud fra dagens evaluerede KØB- og SÆLG-signaler.")
except Exception:
    pass


tab1, tab2, tab3, tab4 = st.tabs(["🔎 Analyse", "📊 Watchlist", "🎯 Træfsikkerhed", "📅 Morgen vs. Eftermiddag"])

with tab1:
    valgt_navn = st.selectbox("Vælg aktie fra overvågningslisten:", options=sorted(C25_AKTIER.keys()))
    ekstra_kode = st.text_input("Eller indtast anden ticker (valgfri, f.eks. TSLA):").strip().upper()
    ticker_input = ekstra_kode if ekstra_kode else (C25_AKTIER[valgt_navn] if valgt_navn else "")

    
    if st.button("Analyser aktie", type="primary"):
        with st.spinner(f"Analyserer {ticker_input}..."):
            data, hist = hent_data(ticker_input)
            nyheder = hent_nyheder(ticker_input, data["firmanavn"])
            vurdering = kør_ai_analyse(ticker_input, data, nyheder)
            if vurdering:
                gem_i_historik(ticker_input, data["firmanavn"], data["pris"], data["valuta"], vurdering["anbefaling"], vurdering["sentiment_score"], vurdering["begrundelse"])
                st.session_state["seneste"] = (ticker_input, data, hist, vurdering)


    if "seneste" in st.session_state:
        t_kode, data, hist, vurdering = st.session_state["seneste"]
        st.subheader(f"{data['firmanavn']} ({t_kode})")
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Kurs", f"{data['pris']} {data['valuta']}")
        c2.metric("Anbefaling", vurdering['anbefaling'])
        c3.metric("Nyheds-score", f"{vurdering['sentiment_score']}/10")
        c4.metric("RSI", data['rsi'])
        if not hist.empty:
            st.line_chart(hist['Close'], height=220)
        st.info(vurdering['begrundelse'])
        if st.button("📌 Gem i Google Sheet", type="primary"):
            gem_i_historik(t_kode, data["firmanavn"], data["pris"], data["valuta"], vurdering["anbefaling"], vurdering["sentiment_score"], vurdering["begrundelse"])
            st.success("Gemt i Google Sheet!")
                    st.divider()
        st.subheader("🤝 Second Opinion: Spørg ChatGPT eller Claude (Gratis via kopi)")
        st.caption("Kopier teksten herunder ind i ChatGPT eller Claude, og gem derefter deres svar i systemets hukommelse.")

        ekstern_prompt = f"""Jeg bruger et dansk aktie-analysesystem og vil gerne have din 'Second Opinion' på følgende aktie:

Aktie: {data['firmanavn']} ({t_kode})
Aktuel kurs: {data['pris']} {data['valuta']}
Vores AI's vurdering: {vurdering['anbefaling']} (Nyheds-score: {vurdering['sentiment_score']}/10)
Vores AI's begrundelse: {vurdering['begrundelse']}

Seneste nyheder:
{nyheder}

Opgave:
1. Er du enig i anbefalingen ({vurdering['anbefaling']})? Svar tydeligt med KØB, HOLD eller SÆLG.
2. Giv en kort begrundelse (max 3-4 linjer) med fokus på risici, værdiansættelse og momentum, som vores system kan gemme til næste analyse."""

        st.code(ekstern_prompt, language="text")

        with st.form("gem_ekstern_ai_form", clear_on_submit=True):
            col_ai1, col_ai2 = st.columns(2)
            valgt_ai = col_ai1.selectbox("Hvilken AI spurgte du?", ["ChatGPT", "Claude", "Mistral", "Anden"])
            ekstern_anb = col_ai2.selectbox("Hvad anbefalede den?", ["KØB", "HOLD", "SÆLG"])
            ekstern_tekst = st.text_area("Indsæt svaret / begrundelsen fra ChatGPT eller Claude her:")
            gem_ekstern = st.form_submit_button("💾 Gem svar i AI-hukommelsen")

            if gem_ekstern and ekstern_tekst.strip():
                regneark = hent_hele_regnearket()
                try:
                    ws_ekstern = regneark.worksheet("Ekstern_AI")
                except gspread.WorksheetNotFound:
                    ws_ekstern = regneark.add_worksheet(title="Ekstern_AI", rows=200, cols=6)
                    ws_ekstern.append_row(["Dato", "Ticker", "AI_Model", "Anbefaling", "Kurs", "Begrundelse"])

                nu_tid = datetime.now(ZoneInfo("Europe/Copenhagen")).strftime("%Y-%m-%d %H:%M")
                ws_ekstern.append_row(
                    [nu_tid, t_kode, valgt_ai, ekstern_anb, f"{data['pris']} {data['valuta']}", ekstern_tekst.strip()],
                    value_input_option="USER_ENTERED"
                )
                st.success(f"Svaret fra {valgt_ai} på {t_kode} er gemt og bruges automatisk fremover!")


with tab2:
    aktier = list(C25_AKTIER.values()) if koer_hele_c25 else ([C25_AKTIER[n] for n in valgte_danske] + [a.strip().upper() for a in ekstra_tickere.split(",") if a.strip()] if koer_watchlist else list())
    if aktier:
        resultater = list()
        for i, kode in enumerate(aktier):
            data, _ = hent_data(kode)
            nyheder = hent_nyheder(kode, data["firmanavn"])
            vurdering = kør_ai_analyse(kode, data, nyheder)
            if vurdering:
                gem_i_historik(kode, data["firmanavn"], data["pris"], data["valuta"], vurdering["anbefaling"], vurdering["sentiment_score"], vurdering["begrundelse"])
                send_mobil_notifikation(kode, data["firmanavn"], vurdering["anbefaling"], data["pris"], data["valuta"], vurdering["begrundelse"])
                resultater.append({"Ticker": kode, "Anbefaling": vurdering["anbefaling"], "Score": vurdering["sentiment_score"], "Begrundelse": vurdering["begrundelse"]})
            else:
                resultater.append({"Ticker": kode, "Anbefaling": "FEJL (Prøv igen)", "Score": 0, "Begrundelse": "AI-serveren svarede ikke i tide."})
            if i < len(aktier) - 1:
                time.sleep(4.5)
        st.dataframe(resultater, use_container_width=True)

with tab3:
    st.subheader("🎯 Opfølgning: Ramte modellen rigtigt?")
    sheet = hent_google_sheet()
    records = sheet.get_all_records()
    if not records:
        st.info("Google Sheet er tomt endnu.")
    else:
        df_hist = pd.DataFrame(records)
        df_hist = rens_og_ret_kurser(df_hist)
        kun_koeb_saelg = st.checkbox("Vis kun KØB og SÆLG signaler", value=False)
        
        if st.button("🔄 Opdater med dagens aktuelle aktiekurser", type="primary"):
            opdateret = list()
            ramt, eval_antal = 0, 0
            
            unikke_tickere = df_hist["Ticker"].dropna().unique()
            live_kurser = {}
            with st.spinner("Henter live-kurser..."):
                for t in unikke_tickere:
                    try:
                        info = yf.Ticker(str(t)).info
                        live_kurser[str(t)] = info.get("currentPrice") or info.get("regularMarketPrice")
                    except Exception:
                        live_kurser[str(t)] = None

            for _, row in df_hist.iterrows():
                t = str(row["Ticker"])
                anb = str(row["Anbefaling"]).upper()
                
                if kun_koeb_saelg and "HOLD" in anb:
                    continue
                
                gl_kurs = row["Kurs_num"]
                ny_kurs = live_kurser.get(t)

                if ny_kurs is None or isinstance(ny_kurs, str) or ny_kurs <= 0 or gl_kurs <= 0:
                    continue

                pct = ((ny_kurs - gl_kurs) / gl_kurs) * 100
                if "KØB" in anb:
                    eval_antal += 1
                    status = "✅ Rigtigt" if pct > 0 else "❌ Forkert"

                    if pct > 0:
                        ramt += 1
                elif "SÆLG" in anb:
                    eval_antal += 1
                    status = "✅ Rigtigt" if pct < 0 else "❌ Forkert"
                    if pct < 0:
                        ramt += 1
                else:
                    status = "➖ HOLD"
                opdateret.append({

                    "Dato": row["Dato"], "Aktie": t, "Anbefaling": anb,
                    "Dengang": round(gl_kurs, 2), "I dag": round(ny_kurs, 2),
                    "Valuta": row.get("Valuta", "DKK"),
                    "Udvikling": f"{pct:+.2f}%", "Resultat": status
                })

                    
            if eval_antal > 0:
                st.metric("Samlet træfsikkerhed (KØB/SÆLG)", f"{(ramt / eval_antal) * 100:.1f}% ({ramt}/{eval_antal})")
            
            if opdateret:
                st.dataframe(pd.DataFrame(opdateret).iloc[::-1], use_container_width=True, hide_index=True)
            else:
                st.warning("Ingen gyldige rækker at vise med det valgte filter.")
        else:
            df_vis = df_hist.copy()
            df_vis["Kurs_ved_analyse"] = df_vis["Kurs_num"].round(2)
            st.dataframe(df_vis.drop(columns=["Kurs_num"]).iloc[::-1], use_container_width=True, hide_index=True)


with tab4:
    st.subheader("📅 Dagens udvikling: Morgen vs. Eftermiddag")
    sheet = hent_google_sheet()
    records = sheet.get_all_records()
    
    if not records:
        st.info("Ingen data i Google Sheet endnu.")
    else:
        df = pd.DataFrame(records)
        df = rens_og_ret_kurser(df)
        df = df[df["Kurs_num"] > 0].copy()
        
        df["Tidspunkt"] = pd.to_datetime(df["Dato"], errors="coerce")
        df = df.dropna(subset=["Tidspunkt"]).sort_values("Tidspunkt")
        df["Kun_dato"] = df["Tidspunkt"].dt.strftime("%Y-%m-%d")
        
        tilgaengelige_datoer = sorted(df["Kun_dato"].unique(), reverse=True)
        valgt_dato = st.selectbox("Vælg dato:", options=tilgaengelige_datoer)
        
        df_dag = df[df["Kun_dato"] == valgt_dato]
        sammenligning = []
        
        for ticker, gruppe in df_dag.groupby("Ticker"):
            morgen = gruppe.iloc[0]
            eftermiddag = gruppe.iloc[-1]
            
            m_tid = morgen["Tidspunkt"].strftime("%H:%M")
            e_tid = eftermiddag["Tidspunkt"].strftime("%H:%M")
            
            m_kurs = morgen["Kurs_num"]
            e_kurs = eftermiddag["Kurs_num"]
            diff_kr = e_kurs - m_kurs
            diff_pct = ((e_kurs - m_kurs) / m_kurs) * 100
            
            anb_morgen = str(morgen["Anbefaling"]).upper()
            
            if m_tid == e_tid:
                retning = "⏳ Afventer eftermiddag"
                dom = "-"
            else:
                if diff_pct > 0.05:
                    retning = f"📈 Op (+{diff_pct:.2f}%)"
                elif diff_pct < -0.05:
                    retning = f"📉 Ned ({diff_pct:.2f}%)"
                else:
                    retning = f"➡️ Uændret ({diff_pct:+.2f}%)"
                    
                if "KØB" in anb_morgen:
                    dom = "✅ Ramte plet" if diff_pct > 0 else "❌ Ramte forkert"
                elif "SÆLG" in anb_morgen:
                    dom = "✅ Ramte plet" if diff_pct < 0 else "❌ Ramte forkert"
                else:
                    dom = "➖ HOLD"
                
        sammenligning.append({
            "Aktie": f"{morgen['Virksomhed']} ({ticker})",
            "Ticker": ticker,
            "Tidspunkter": f"{m_tid} -> {e_tid}" if m_tid != e_tid else m_tid,
            "Anbefaling (Morgen)": anb_morgen,
            "Morgenkurs": round(m_kurs, 2),
            "Eftermiddagskurs": round(e_kurs, 2) if m_tid != e_tid else None,
            "Valuta": morgen.get("Valuta", "DKK"),
            "Ændring": round(diff_kr, 2) if m_tid != e_tid else 0.0,
            "Ændring (%)": round(diff_pct, 2),
            "Udvikling": retning,
            "Dom": dom
        })

            
        if sammenligning:
            df_res = pd.DataFrame(sammenligning)
            
            st.markdown("#### 📊 Visuel oversigt: Dagens kursudvikling (%)")
            chart_data = df_res.set_index("Ticker")["Ændring (%)"]
            st.bar_chart(chart_data, color="#29b5e8")
            
            st.markdown("#### 📋 Detaljeret tabel")
            st.dataframe(
                df_res.drop(columns=["Ticker", "Ændring (%)"]),
                use_container_width=True,
                hide_index=True
            )

            
            st.markdown("#### 🧠 AI'ens Dagens Læringslog & Second Opinion")
            try:
                l_sheet = hent_google_sheet().spreadsheet.worksheet("Læringslog")
                l_records = l_sheet.get_all_records()
                if l_records:

                    df_l = pd.DataFrame(l_records).iloc[::-1]
                    st.dataframe(df_l, use_container_width=True, hide_index=True)
    
                    with st.expander("📋 Spørg ChatGPT eller Claude (1-kliks kopiering)"):
                        valg_liste = [f"{r['Dato']} | {r['Ticker']} ({r['Anbefaling']} -> {r['Resultat']})" for _, r in df_l.iterrows()]
                        valgt_eval = st.selectbox("Vælg en evaluering at tjekke:", options=valg_liste)
                        valgt_idx = valg_liste.index(valgt_eval)
                        r = df_l.iloc[valgt_idx]
    
                        prompt_til_kopi = (
                            f"Jeg tester en AI-aktieagent på det danske C25-indeks. Vil du give en uvildig 'second opinion' på denne evaluering?\n\n"
                            f"- Dato: {r.get('Dato')}\n"
                            f"- Aktie: {r.get('Ticker')}\n"
                            f"- Morgenens anbefaling: {r.get('Anbefaling')}\n"
                            f"- Kursudvikling frem til eftermiddag: {r.get('Udvikling_pct')}%\n"
                            f"- Resultat: {r.get('Resultat')}\n"
                            f"- Geminis egen årsagsforklaring: \"{r.get('Laeringsnote')}\"\n\n"
                            f"Er du enig i Geminis forklaring på, hvorfor kaldet ramte {r.get('Resultat')}, eller overser den vigtige faktorer?"
                        )
                        st.caption("Tryk på kopier-ikonet øverst til højre i boksen og sæt teksten ind i ChatGPT eller Claude:")
                        st.code(prompt_til_kopi, language="markdown")
                else:
                    st.info("Ingen læringsnoter oprettet endnu (oprettes automatisk efter kl. 16:30 på dage med KØB/SÆLG-kald).")
            except Exception:
                st.info("Fanen 'Læringslog' er ikke oprettet i Google Sheet endnu.")

