import time
import pandas as pd
import os
import requests
import streamlit as st
import yfinance as yf
import finnhub
import feedparser
import urllib.parse
import json
from google import genai
from pydantic import BaseModel, Field
from datetime import datetime, timedelta

# 1. INDSÆT DINE API-NØGLER HER
GEMINI_API_KEY = st.secrets["GEMINI_API_KEY"]
FINNHUB_API_KEY = st.secrets["FINNHUB_API_KEY"]
NTFY_EMNE = st.secrets["NTFY_EMNE"]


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



ai_client = genai.Client(api_key=GEMINI_API_KEY)
finnhub_client = finnhub.Client(api_key=FINNHUB_API_KEY)

# Sideopsætning
st.set_page_config(page_title="AI Aktieagent", page_icon="📈", layout="wide")

# 2. STRUKTUR FOR AGENTENS SVAR
class AktieVurdering(BaseModel):
    anbefaling: str = Field(description="Skal være enten KØB, HOLD eller SÆLG")
    sentiment_score: int = Field(description="Nyhedernes stemning fra -10 til +10")
    begrundelse: str = Field(description="Grundig sammenfatning på dansk af nøgletal, teknisk momentum og nyheder")
    risici: list[str] = Field(description="De 2-3 største risikofaktorer")

# 3. DATA-, NYHEDS- OG HISTORISK REAKTIONSFUNKTION
def hent_historisk_reaktion(aktie, hist_1y) -> str:
    try:
        earnings = aktie.earnings_dates
        if earnings is None or earnings.empty or hist_1y.empty:
            return "Ingen historiske regnskabsdata tilgængelige."
        
        # Filtrer til afsluttede regnskaber med kendt overraskelse (Surprise %)
        afsluttede = earnings.dropna(subset=['Surprise(%)']).head(5)
        if afsluttede.empty:
            return "Ingen historiske regnskabsoverraskelser fundet."
            
        reaktioner = []
        # Fjern tidszone fra indeks for sikker datosammenligning
        hist_1y.index = hist_1y.index.tz_localize(None)
        
        for dato, row in afsluttede.iterrows():
            regnskabs_dato = dato.tz_localize(None).normalize()
            surprise = row['Surprise(%)']
            
            # Find kursen lige før og dagen efter regnskabet
            efter_dage = hist_1y[hist_1y.index >= regnskabs_dato]
            foer_dage = hist_1y[hist_1y.index < regnskabs_dato]
            
            if not efter_dage.empty and not foer_dage.empty:
                kurs_foer = foer_dage['Close'].iloc[-1]
                kurs_efter = efter_dage['Close'].iloc[0]
                kurs_aendring = ((kurs_efter - kurs_foer) / kurs_foer) * 100
                
                retning = "Positiv nyhed (slog forventning)" if surprise > 0 else "Negativ nyhed (under forventning)"
                reaktioner.append(
                    f"- Dato {regnskabs_dato.strftime('%Y-%m-%d')}: {retning} ({surprise:+.1f}%). Kursreaktion: {kurs_aendring:+.2f}%"
                )
                
        return "\n".join(reaktioner) if reaktioner else "Kunne ikke matche regnskabsdatoer med kurser."
    except Exception:
        return "Historisk reaktionsdata ikke tilgængelig for denne aktie."

def hent_data(ticker: str):
    aktie = yf.Ticker(ticker)
    info = aktie.info
    firmanavn = info.get("shortName", ticker)
    
    # Hent 1 års historik (bruges både til 3 mdr. graf og regnskabs-reaktioner)
    hist_1y = aktie.history(period="1y")
    hist = hist_1y.tail(65) # Ca. 3 måneders handelsdage
    
    teknik_tekst = "Ikke nok historik."
    rsi = None
    sma_50 = None
    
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

    historisk_reaktion = hent_historisk_reaktion(aktie, hist_1y.copy())

    noegletal = {
        "firmanavn": firmanavn,
        "pris": info.get('currentPrice', 'N/A'),
        "valuta": info.get('currency', ''),
        "pe": info.get('trailingPE', 'N/A'),
        "forward_pe": info.get('forwardPE', 'N/A'),
        "vaekst": info.get('revenueGrowth', 'N/A'),
        "udbytte": info.get('dividendYield', 'N/A'),
        "konsensus": info.get('recommendationKey', 'N/A'),
        "rsi": f"{rsi:.1f}" if rsi else "N/A",
        "sma50": f"{sma_50:.2f}" if sma_50 else "N/A",
        "historisk_reaktion": historisk_reaktion,
        "tekst": f"Kurs: {info.get('currentPrice', 'N/A')}, P/E: {info.get('trailingPE', 'N/A')}, Forward P/E: {info.get('forwardPE', 'N/A')}, Vækst: {info.get('revenueGrowth', 'N/A')}, {teknik_tekst}"
    }
    return noegletal, hist

def hent_nyheder(ticker: str, firmanavn: str):
    nyheds_liste = []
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

def kør_ai_analyse(ticker: str, noegletal: dict, nyheder: list):
    prompt = f"""
    Analyser {noegletal['firmanavn']} ({ticker}) på fejlfrit dansk.
    Vurder nøgletal, tekniske indikatorer (RSI/SMA50), aktuelle nyheder samt hvordan aktien historisk har reageret på positive/negative regnskabsnyheder.
    Inddrag i din begrundelse, om aktien historisk har reageret kraftigt eller afdæmpet på nyheder.
    
    --- NØGLETAL & TEKNIK ---
    {noegletal['tekst']}
    
    --- HISTORISK KURSREAKTION VED REGNSKABSNYHEDER ---
    {noegletal['historisk_reaktion']}
    
    --- AKTUELLE NYHEDER ---
    {' | '.join(nyheder)}
    """
    modeller = ["gemini-3.5-flash-lite", "gemini-3.5-flash"]
    for forsoeg in range(3):
        valgt_model = modeller[forsoeg % len(modeller)]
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
            if ("503" in str(e) or "429" in str(e)) and forsoeg < 2:
                time.sleep(10)
                continue
            raise e





# 4. BRUGERFLADE (FRONTEND)
st.title("📈 Din Personlige AI-Aktieagent")

# Danske aktielister (Navn -> Ticker)
C25_AKTIER = {
    "Novo Nordisk B": "NOVO-B.CO",
    "DSV": "DSV.CO",
    "Vestas Wind Systems": "VWS.CO",
    "Ørsted": "ORSTED.CO",
    "Danske Bank": "DANSKE.CO",
    "Carlsberg B": "CARL-B.CO",
    "A.P. Møller - Mærsk B": "MAERSK-B.CO",
    "A.P. Møller - Mærsk A": "MAERSK-A.CO",
    "Novonesis (Novozymes) B": "NSIS-B.CO",
    "Genmab": "GMAB.CO",
    "Pandora": "PNDORA.CO",
    "Coloplast B": "COLO-B.CO",
    "Tryg": "TRYG.CO",
    "Demant": "DEMANT.CO",
    "GN Store Nord": "GN.CO",
    "Ambu B": "AMBU-B.CO",
    "Bavarian Nordic": "BAVA.CO",
    "ISS": "ISS.CO",
    "Jyske Bank": "JYSK.CO",
    "NKT": "NKT.CO",
    "Nordea Bank": "NDA-DK.CO",
    "Rockwool B": "ROCK-B.CO",
    "Royal Unibrew": "RBREW.CO",
    "Sydbank": "SYDB.CO",
    "Zealand Pharma": "ZEAL.CO"
}

ANDRE_DANSKE_AKTIER = {
    "ALK-Abelló B": "ALK-B.CO",
    "Alm. Brand": "ALMB.CO",
    "Bang & Olufsen": "BO.CO",
    "Chemometec": "CHEMM.CO",
    "DFDS": "DFDS.CO",
    "FLSmidth & Co.": "FLS.CO",
    "H+H International": "HH.CO",
    "Lundbeck B": "HLUN-B.CO",
    "Matas": "MATAS.CO",
    "Netcompany Group": "NETC.CO",
    "Nilfisk Holding": "NLFSK.CO",
    "NNIT": "NNIT.CO",
    "NTG Nordic Transport Group": "NTG.CO",
    "Per Aarsleff Holding B": "PAAL-B.CO",
    "Ringkjøbing Landbobank": "RILBA.CO",
    "Scandinavian Tobacco Group": "STG.CO",
    "Schouw & Co.": "SCHO.CO",
    "Solar B": "SOLAR-B.CO",
    "Spar Nord Bank": "SPNO.CO",
    "TORM": "TRMD-A.CO",
    "Topdanmark": "TOP.CO"
}

ALLE_DANSKE = {**C25_AKTIER, **ANDRE_DANSKE_AKTIER}

# Sidepanel med Overvågningsliste (Watchlist)
with st.sidebar:
    st.header("📋 Overvågningsliste")
    
    # Hurtig-knapper til C25 eller valg fra liste
    valgte_danske = st.multiselect(
        "Vælg danske aktier til din liste:",
        options=list(ALLE_DANSKE.keys()),
        default=["Novo Nordisk B", "DSV", "Ørsted"]
    )
    
    ekstra_tickere = st.text_input(
        "Tilføj evt. udenlandske tickere (komma-adskilt):",
        value="NVDA, AAPL"
    )
    
    col_s1, col_s2 = st.columns(2)
    with col_s1:
        koer_watchlist = st.button("🔍 Scan valgte", type="primary", use_container_width=True)
    with col_s2:
        koer_hele_c25 = st.button("🇩🇰 Scan hele C25", use_container_width=True)

    if st.button("🔔 Test mobil-notifikation", use_container_width=True):
        ok, info_tekst = send_mobil_notifikation("TEST", "Test Aktie", "KØB", 100, "DKK", "Dette er en test fra din aktieagent!", tvunget=True)
        if ok:
            st.success("Sendt! Tjek din telefon nu.")
        else:
            st.error(f"Fejl: {info_tekst}")


HISTORIK_FIL = "historik.csv"

def gem_i_historik(ticker, firmanavn, pris, valuta, anbefaling, score, begrundelse):
    ny_raekke = pd.DataFrame([{
        "Dato": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "Ticker": ticker,
        "Virksomhed": firmanavn,
        "Kurs_ved_analyse": float(pris) if pris != "N/A" else None,
        "Valuta": valuta,
        "Anbefaling": anbefaling.upper(),
        "Nyheds_score": score,
        "Begrundelse": begrundelse
    }])
    if os.path.exists(HISTORIK_FIL):
        df = pd.read_csv(HISTORIK_FIL)
        df = pd.concat([df, ny_raekke], ignore_index=True)
    else:
        df = ny_raekke
    df.to_csv(HISTORIK_FIL, index=False)

# Tre faneblade i stedet for to
tab1, tab2, tab3 = st.tabs(["🔎 Enkelt Aktieanalyse", "📊 Resultat af Overvågningsliste", "🎯 Historik & Træfsikkerhed"])

with tab1:
    st.write("Vælg en aktie fra listerne herunder, eller indtast en valgfri udenlandsk ticker:")
    col_kat, col_aktie, col_btn = st.columns([1.5, 2.5, 1])
    
    with col_kat:
        kategori = st.selectbox(
            "Vælg marked / liste:",
            ["🇩🇰 Danske C25 (tidl. C20)", "🇩🇰 Alle danske aktier", "🌍 Indtast selv (USA / Øvrige)"]
        )
        
    with col_aktie:
        if kategori == "🇩🇰 Danske C25 (tidl. C20)":
            valgt_navn = st.selectbox("Søg eller vælg C25-aktie:", options=sorted(C25_AKTIER.keys()))
            ticker_input = C25_AKTIER[valgt_navn]
        elif kategori == "🇩🇰 Alle danske aktier":
            valgt_navn = st.selectbox("Søg eller vælg dansk aktie:", options=sorted(ALLE_DANSKE.keys()))
            ticker_input = ALLE_DANSKE[valgt_navn]
        else:
            ticker_input = st.text_input("Indtast ticker (f.eks. TSLA, MSFT, NVDA):", value="NVDA").strip().upper()
            
    with col_btn:
        st.write("")
        st.write("")
        analyser_knap = st.button("Analyser aktie", type="primary", use_container_width=True)

    # Gem resultatet i session_state så knapper ikke nulstiller visningen
    if analyser_knap and ticker_input:
        with st.spinner(f"Henter tal, kursgraf og nyheder for {ticker_input}..."):
            try:
                data, hist = hent_data(ticker_input)
                nyheder = hent_nyheder(ticker_input, data["firmanavn"])
                vurdering = kør_ai_analyse(ticker_input, data, nyheder)
                st.session_state["seneste_analyse"] = {
                    "ticker": ticker_input,
                    "data": data,
                    "hist": hist,
                    "nyheder": nyheder,
                    "vurdering": vurdering
                }
            except Exception as e:
                st.error(f"Kunne ikke hente data for {ticker_input}. ({e})")

    if "seneste_analyse" in st.session_state:
        res = st.session_state["seneste_analyse"]
        t_kode = res["ticker"]
        data = res["data"]
        hist = res["hist"]
        nyheder = res["nyheder"]
        vurdering = res["vurdering"]

        st.subheader(f"{data['firmanavn']} ({t_kode})")
        
        m1, m2, m3, m4, m5 = st.columns(5)
        m1.metric("Aktuel kurs", f"{data['pris']} {data['valuta']}")
        m2.metric("Anbefaling", vurdering['anbefaling'])
        m3.metric("Nyheds-stemning", f"{vurdering['sentiment_score']} / 10")
        m4.metric("P/E (Historisk)", str(data['pe']))
        m5.metric("RSI (14 dage)", data['rsi'])

        if not hist.empty:
            st.line_chart(hist['Close'], height=250)

        st.info(f"**AI-Begrundelse:**\n\n{vurdering['begrundelse']}")
        st.warning("**Vigtigste risikofaktorer:**\n" + "\n".join([f"- {r}" for r in vurdering['risici']]))

        col_gem1, col_gem2 = st.columns(2)
        with col_gem1:
            if st.button("📌 Gem i historik (til senere opfølgning)", type="primary", use_container_width=True):
                gem_i_historik(t_kode, data["firmanavn"], data["pris"], data["valuta"], vurdering["anbefaling"], vurdering["sentiment_score"], vurdering["begrundelse"])
                st.success(f"Gemt! Du kan nu følge udviklingen for {data['firmanavn']} under fanen '🎯 Historik & Træfsikkerhed'.")

        with col_gem2:
            rapport_tekst = f"ANALYSERAPPORT: {data['firmanavn']} ({t_kode})\nDato: {datetime.now().strftime('%d-%m-%Y %H:%M')}\nKurs: {data['pris']} {data['valuta']}\nAnbefaling: {vurdering['anbefaling']}\nNyheds-stemning: {vurdering['sentiment_score']}/10\n\nBegrundelse:\n{vurdering['begrundelse']}\n\nRisici:\n" + "\n".join([f"- {r}" for r in vurdering['risici']])
            st.download_button(
                label="💾 Download rapport som tekstfil",
                data=rapport_tekst,
                file_name=f"Analyse_{t_kode}_{datetime.now().strftime('%Y%m%d')}.txt",
                mime="text/plain",
                use_container_width=True
            )

        with st.expander("Se de fundne nyhedsoverskrifter og regnskabshistorik"):
            st.write("**Historiske regnskabsreaktioner:**")
            st.text(data["historisk_reaktion"])
            st.write("**Seneste nyheder:**")
            for n in nyheder:
                st.write(f"- {n}")

with tab2:
    aktier_til_scan = []
    if koer_watchlist:
        aktier_til_scan = [ALLE_DANSKE[navn] for navn in valgte_danske]
        aktier_til_scan += [a.strip().upper() for a in ekstra_tickere.split(",") if a.strip()]
    elif koer_hele_c25:
        aktier_til_scan = list(C25_AKTIER.values())

    if aktier_til_scan:
        status_tekst = st.empty()
        resultater = []
        progress = st.progress(0)
        
        for i, aktie_kode in enumerate(aktier_til_scan):
            status_tekst.write(f"⏳ Analyserer **{aktie_kode}** ({i + 1} af {len(aktier_til_scan)})...")
            try:
                data, _ = hent_data(aktie_kode)
                nyheder = hent_nyheder(aktie_kode, data["firmanavn"])
                vurdering = kør_ai_analyse(aktie_kode, data, nyheder)
                
                gem_i_historik(aktie_kode, data["firmanavn"], data["pris"], data["valuta"], vurdering["anbefaling"], vurdering["sentiment_score"], vurdering["begrundelse"])
                send_mobil_notifikation(aktie_kode, data["firmanavn"], vurdering["anbefaling"], data["pris"], data["valuta"], vurdering["begrundelse"])

                resultater.append({
                    "Ticker": aktie_kode,
                    "Virksomhed": data["firmanavn"],
                    "Kurs": f"{data['pris']} {data['valuta']}",
                    "Anbefaling": vurdering["anbefaling"],
                    "Nyheds-score": f"{vurdering['sentiment_score']} / 10",
                    "RSI": data["rsi"],
                    "Kort begrundelse": vurdering["begrundelse"]
                })
            except Exception as e:
                resultater.append({"Ticker": aktie_kode, "Virksomhed": f"Fejl: {e}", "Anbefaling": "-"})
            
            progress.progress((i + 1) / len(aktier_til_scan))
            if i < len(aktier_til_scan) - 1:
                time.sleep(4.5)
                
        status_tekst.success("✅ Scanning færdig! Alle resultater er også automatisk gemt i din historik.")
        st.dataframe(resultater, use_container_width=True)
    else:
        st.write("Brug menuen til venstre til at vælge danske aktier og klik på **'🔍 Scan valgte'** eller **'🇩🇰 Scan hele C25'**.")

with tab3:
    st.subheader("🎯 Opfølgning: Ramte modellen rigtigt?")
    if not os.path.exists(HISTORIK_FIL):
        st.info("Du har ikke gemt nogen analyser endnu. Lav en enkelt-analyse og klik på '📌 Gem i historik', eller kør en watchlist-scanning.")
    else:
        df_hist = pd.read_csv(HISTORIK_FIL)
        if st.button("🔄 Opdater med dagens aktuelle aktiekurser", type="primary"):
            with st.spinner("Henter live-kurser og udregner træfsikkerhed..."):
                opdateret_liste = []
                ramt_rigtigt = 0
                antal_evalueret = 0
                
                for _, row in df_hist.iterrows():
                    ticker = row["Ticker"]
                    gammel_kurs = row["Kurs_ved_analyse"]
                    anbefaling = str(row["Anbefaling"]).upper()
                    
                    try:
                        aktie_nu = yf.Ticker(ticker)
                        ny_kurs = aktie_nu.info.get("currentPrice")
                    except Exception:
                        ny_kurs = None
                        
                    if ny_kurs and pd.notna(gammel_kurs) and gammel_kurs > 0:
                        afkast_pct = ((ny_kurs - gammel_kurs) / gammel_kurs) * 100
                        
                        if "KØB" in anbefaling:
                            antal_evalueret += 1
                            if afkast_pct > 0:
                                status = "✅ Ramte rigtigt (Steget)"
                                ramt_rigtigt += 1
                            else:
                                status = "❌ Ramte forkert (Faldet)"
                        elif "SÆLG" in anbefaling:
                            antal_evalueret += 1
                            if afkast_pct < 0:
                                status = "✅ Ramte rigtigt (Faldet)"
                                ramt_rigtigt += 1
                            else:
                                status = "❌ Ramte forkert (Steget)"
                        else:
                            status = "➖ HOLD (Neutral)"
                            
                        afkast_tekst = f"{afkast_pct:+.2f}%"
                        ny_kurs_tekst = f"{ny_kurs} {row['Valuta']}"
                    else:
                        afkast_tekst = "N/A"
                        ny_kurs_tekst = "Kunne ikke hentes"
                        status = "Afventer data"

                    opdateret_liste.append({
                        "Analysedato": row["Dato"],
                        "Aktie": f"{row['Virksomhed']} ({ticker})",
                        "Anbefaling": anbefaling,
                        "Kurs dengang": f"{gammel_kurs} {row['Valuta']}",
                        "Kurs i dag": ny_kurs_tekst,
                        "Udvikling": afkast_tekst,
                        "Resultat": status
                    })
                    
                if antal_evalueret > 0:
                    traefsikkerhed = (ramt_rigtigt / antal_evalueret) * 100
                    st.metric("Samlet træfsikkerhed (Køb/Sælg-signaler)", f"{traefsikkerhed:.1f}% ({ramt_rigtigt} ud af {antal_evalueret})")
                    
                st.dataframe(opdateret_liste, use_container_width=True)
        else:
            st.write("Her er dine gemte analyser. Klik på knappen ovenfor for at hente dagens kurser og se, om modellen har ramt rigtigt:")
            st.dataframe(df_hist[["Dato", "Ticker", "Virksomhed", "Kurs_ved_analyse", "Valuta", "Anbefaling", "Nyheds_score"]], use_container_width=True)



