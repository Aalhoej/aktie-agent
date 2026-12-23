import time
import os
import json
import socket
import urllib.parse
import requests
import feedparser
import yfinance as yf
import gspread
from google import genai
from google.oauth2.service_account import Credentials
from pydantic import BaseModel, Field
from datetime import datetime
from zoneinfo import ZoneInfo


def hent_aktive_aktier_fra_sheet(sheet):
    ws = sheet.worksheet("Aktieliste")
    records = ws.get_all_records()
    aktive = {}
    for r in records:
        if str(r.get("Aktiv", "")).upper() == "TRUE":
            aktive[str(r["Ticker"]).strip()] = str(r["Navn"]).strip()
    return aktive
    
def hent_eksterne_ai_svar(spreadsheet, ticker):
    try:
        ws = spreadsheet.worksheet("Ekstern_AI")
        records = ws.get_all_records()
        relevante = [r for r in records if str(r.get("Ticker", "")).strip() == ticker]
        if not relevante:
            return "Ingen eksterne vurderinger fra ChatGPT/Claude endnu."
        tekst = ""
        for r in relevante[-3:]:
            tekst += f"- {r.get('Dato')} ({r.get('AI_Model')}): {r.get('Anbefaling')} (Kurs: {r.get('Kurs')}) -> {r.get('Begrundelse')}\n"
        return tekst
    except Exception:
        return "Ingen eksterne vurderinger fra ChatGPT/Claude endnu."    


socket.setdefaulttimeout(15)

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
NTFY_EMNE = os.environ["NTFY_EMNE"]
SHEET_URL = os.environ["SHEET_URL"]
GCP_INFO = json.loads(os.environ["GCP_JSON"])

ai_client = genai.Client(api_key=GEMINI_API_KEY)

s = chr(47)
g_api = "www." + "googleapis." + "com"
scopes = [f"https:{s}{s}{g_api}{s}auth{s}spreadsheets", f"https:{s}{s}{g_api}{s}auth{s}drive"]
creds = Credentials.from_service_account_info(GCP_INFO, scopes=scopes)
spreadsheet = gspread.authorize(creds).open_by_url(SHEET_URL)
sheet = spreadsheet.sheet1

C25_AKTIER = hent_aktive_aktier_fra_sheet(spreadsheet)

# Hent eller opret fanen 'Læringslog' automatisk
try:
    laerings_sheet = spreadsheet.worksheet("Læringslog")
except gspread.WorksheetNotFound:
    laerings_sheet = spreadsheet.add_worksheet(title="Læringslog", rows="1000", cols="6")
    laerings_sheet.append_row(["Dato", "Ticker", "Anbefaling", "Udvikling_pct", "Resultat", "Laeringsnote"])

class AktieVurdering(BaseModel):
    anbefaling: str = Field(description="Skal være enten KØB, HOLD eller SÆLG")
    sentiment_score: int = Field(description="Nyhedernes stemning fra -10 til +10")
    begrundelse: str = Field(description="Grundig sammenfatning på dansk inkl. refleksion over tidligere kald")
    risici: list[str] = Field(description="De 2 største risikofaktorer")

def send_notifikation(titel_tekst, besked_tekst):
    url = f"https:{s}{s}ntfy.sh{s}{NTFY_EMNE}"
    try:
        requests.post(
            url,
            data=besked_tekst.encode("utf-8"),
            headers={"Title": titel_tekst.encode("utf-8")},
            timeout=10
        )
    except Exception:
        pass

def hent_generelle_laeringsnoter() -> str:
    try:
        noter = laerings_sheet.get_all_records()
        if not noter:
            return "Ingen tværgående læringsnoter gemt endnu."
        linjer = []
        for n in noter[-10:]:
            linjer.append(f"- [{n.get('Dato')}] {n.get('Ticker')} ({n.get('Anbefaling')} -> {n.get('Resultat')}, {n.get('Udvikling_pct')}%): {n.get('Laeringsnote')}")
        return "\n".join(linjer)
    except Exception:
        return "Kunne ikke indlæse læringslog."

def hent_tidligere_erfaring(records, ticker: str, aktuel_pris) -> str:
    try:
        tidligere = [r for r in records if str(r.get("Ticker")).upper() == ticker.upper()]
        if not tidligere or aktuel_pris == "N/A":
            return "Ingen tidligere analyser af denne aktie i databasen."
        erfaringer = []
        for r in tidligere[-5:]:
            ra_val = str(r.get("Kurs_ved_analyse", 0)).replace(",", ".")
            gl_kurs = float(ra_val) if ra_val else 0.0
            if gl_kurs > 0:
                udvikling = ((float(aktuel_pris) - gl_kurs) / gl_kurs) * 100
                anb = str(r.get("Anbefaling", "")).upper()
                if "KØB" in anb:
                    dom = "RAMTE RIGTIGT (Steget)" if udvikling > 0 else "RAMTE FORKERT (Faldet)"
                elif "SÆLG" in anb:
                    dom = "RAMTE RIGTIGT (Faldet)" if udvikling < 0 else "RAMTE FORKERT (Steget)"
                else:
                    dom = "NEUTRAL (HOLD)"
                erfaringer.append(
                    f"- {r.get('Dato')}: Du anbefalede {anb} ved kurs {gl_kurs}. Kursen har siden ændret sig {udvikling:+.2f}% ({dom}). Begrundelse dengang: '{r.get('Begrundelse')}'"
                )
        return "\n".join(erfaringer) if erfaringer else "Ingen brugbar kurs-historik."
    except Exception:
        return "Ingen tidligere erfaringer."

alle_tidligere_records = sheet.get_all_records()
generel_laering = hent_generelle_laeringsnoter()
dagens_nye_kurser = {}

for i, ticker in enumerate(C25_AKTIER):
    print(f"[{i+1}/{len(C25_AKTIER)}] Henter data for {ticker}...", flush=True)
    try:
        aktie = yf.Ticker(ticker)
        hist = aktie.history(period="3mo")
        if hist.empty:
            print(f"Ingen kursdata for {ticker}, springer over.", flush=True)
            continue
            
        pris = round(float(hist['Close'].iloc[-1]), 2)
        dagens_nye_kurser[ticker] = pris
            firmanavn = C25_AKTIER.get(ticker, ticker)
            try:
                valuta = aktie.fast_info.get("currency")
            except Exception:
                valuta = None
            if not valuta:
                if ticker.endswith(".CO"):
                    valuta = "DKK"
                elif ticker.endswith(".ST"):
                    valuta = "SEK"
                elif ticker.endswith(".OL"):
                    valuta = "NOK"
                elif ticker.endswith((".DE", ".PA", ".AS")):
                    valuta = "EUR"
                else:
                    valuta = "USD"
        
        teknik_info = ""
        if len(hist) > 14:
            udvikling_3m = ((hist['Close'].iloc[-1] - hist['Close'].iloc[0]) / hist['Close'].iloc[0]) * 100
            delta = hist['Close'].diff()
            gain = (delta.where(delta > 0, 0)).rolling(window=14).mean()
            loss = (-delta.where(delta < 0, 0)).rolling(window=14).mean()
            rsi = 100 - (100 / (1 + (gain / loss).iloc[-1]))
            teknik_info = f"3 mdr. udvikling: {udvikling_3m:.2f}%, RSI(14): {rsi:.1f}"

        nyheder = []
        soegeord = urllib.parse.quote(f"{firmanavn} aktie")
        domaene = "news." + "google." + "com"
        rss_url = f"https:{s}{s}{domaene}{s}rss{s}search?q={soegeord}&hl=da&gl=DK&ceid=DK:da"
        feed = feedparser.parse(rss_url)
        for entry in feed.entries[:5]:
            nyheder.append(entry.title)

        erfaring = hent_tidligere_erfaring(alle_tidligere_records, ticker, pris)
        eksterne_svar = hent_eksterne_ai_svar(spreadsheet, ticker)
        prompt = f"""
        EKSTERNE SECOND OPINIONS (ChatGPT / Claude):
        {eksterne_svar}
        (Tag hensyn til eventuelle uenigheder eller pointer fra ChatGPT/Claude i din vurdering).

        Du er en selvlærende aktieanalytiker. Analyser {firmanavn} ({ticker}) på fejlfrit dansk.
        
        NØGLETAL & TEKNIK:
        Kurs: {pris} {valuta}, {teknik_info}
        
        DINE TIDLIGERE KALD PÅ DENNE AKTIE:
        {erfaring}
        
        TVÆRGÅENDE LÆRINGSNOTER FRA TIDLIGERE DAGES EVALUERINGER (BRUG DISSE AKTIVT):
        {generel_laering}
        
        INSTRUKTION OM BESLUTNING:
        Brug både din historik på denne specifikke aktie og de tværgående læringsnoter ovenfor til at undgå gentagne fejl (f.eks. at købe for tidligt på faldende trend eller overvurdere nøgletal uden momentum).
        
        SENESTE DANSKE NYHEDER:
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

                
        if vurdering:
            anb = vurdering["anbefaling"].upper()
            if "KØB" in anb or "SÆLG" in anb:
                send_notifikation(f"{anb}: {firmanavn} ({ticker})", f"Kurs: {pris} {valuta}\n\n{vurdering['begrundelse'][:220]}")
            sheet.append_row([
            datetime.now(ZoneInfo("Europe/Copenhagen")).strftime("%Y-%m-%d %H:%M"),
                ticker,
                firmanavn,
                str(pris).replace(".", ","),
                valuta,
                anb,
                int(vurdering["sentiment_score"]),
                vurdering["begrundelse"]
            ], value_input_option="USER_ENTERED")
            print(f"Færdig med {ticker}: {anb}", flush=True)
    except Exception as e:
        print(f"Sprang over {ticker} pga. fejl: {e}", flush=True)
        
    if i < len(C25_AKTIER) - 1:
        time.sleep(4)
# --- DAGENS EVALUERING & LÆRINGSNOTER (Kører ved eftermiddagsscanningen) ---
nu = datetime.now(ZoneInfo("Europe/Copenhagen"))
if nu.hour >= 14:  # Kører ved eftermiddagsscanningen kl. 14:00+ dansk tid
if nu.hour >= 13:  # UTC tid >= 13 svarer til kl. 14:00+ dansk tid
    print("Evaluerer dagens morgen-anbefalinger og genererer læringsnoter...", flush=True)
    i_dag_str = nu.strftime("%Y-%m-%d")
    eksisterende_noter = laerings_sheet.get_all_records()
    allerede_evalueret = {(str(n.get("Dato")), str(n.get("Ticker"))) for n in eksisterende_noter}
    
    # Find dagens tidligste måling for hver aktie
    dagens_records = [r for r in alle_tidligere_records if str(r.get("Dato", "")).startswith(i_dag_str)]
    morgen_kald = {}
    for r in dagens_records:
        t = str(r.get("Ticker"))
        if t not in morgen_kald:
            morgen_kald[t] = r

    dagens_opsummering_besked = []
    for ticker, m_row in morgen_kald.items():
        anb = str(m_row.get("Anbefaling", "")).upper()
        if ("KØB" in anb or "SÆLG" in anb) and ticker in dagens_nye_kurser and (i_dag_str, ticker) not in allerede_evalueret:
            ra_m = str(m_row.get("Kurs_ved_analyse", 0)).replace(",", ".")
            m_kurs = float(ra_m) if ra_m else 0.0
            e_kurs = dagens_nye_kurser[ticker]
            
            if m_kurs > 0:
                pct = ((e_kurs - m_kurs) / m_kurs) * 100
                ramte_rigtigt = (pct > 0) if "KØB" in anb else (pct < 0)
                resultat_tekst = "RIGTIGT" if ramte_rigtigt else "FORKERT"
                
                eval_prompt = (
                    f"Du anbefalede {anb} på {ticker} i morges ved kurs {m_kurs}. "
                    f"Her til eftermiddag er kursen {e_kurs} (en ændring på {pct:+.2f}%), så dit kald ramte {resultat_tekst}. "
                    f"Din oprindelige begrundelse i morges var: '{m_row.get('Begrundelse')}'. "
                    f"Skriv en konkret læringsnote på maks 2 sætninger på dansk: "
                    f"1) Vurder om udfaldet skyldtes nyheder/markedsmomentum eller teknisk RSI/trend, og "
                    f"2) Angiv én konkret regel til fremtidige kald uden at gøre strategien så passiv, at gode muligheder misses."
                )

                try:
                    res = ai_client.models.generate_content(
                        model="gemini-3.5-flash",
                        contents=eval_prompt,
                        config={"temperature": 0.2}
                    )
                    note = res.text.strip().replace("\n", " ")

                    # Automatisk Second Opinion via gratis Mistral AI API
                    second_opinion = "Ikke tilgængelig"
                    mistral_key = os.environ.get("MISTRAL_API_KEY")
                    if mistral_key:
                        try:
                            dommer_prompt = (
                                f"En aktie-AI anbefalede {anb} på {ticker} ved kurs {m_kurs}. "
                                f"Kursen endte på {e_kurs} ({pct:+.2f}%), så kaldet ramte {resultat_tekst}. "
                                f"AI'ens egen forklaring er: '{note}'. "
                                f"Er du ENIG eller UENIG i denne forklaring? Svar på dansk i maks 2 korte sætninger startende med 'ENIG:' eller 'UENIG:'."
                            )
                            m_res = requests.post(
                                "https://api." + "mistral.ai/v1/chat/completions",
                                headers={"Authorization": f"Bearer {mistral_key}", "Content-Type": "application/json"},
                                json={
                                    "model": "mistral-small-latest",
                                    "messages": [{"role": "user", "content": dommer_prompt}],
                                    "temperature": 0.2
                                },
                                timeout=15
                            )
                            if m_res.status_code == 200:
                                second_opinion = m_res.json()["choices"][0]["message"]["content"].strip().replace("\n", " ")
                        except Exception:
                            second_opinion = "Mistral timeout"

                    laerings_sheet.append_row(
                        [i_dag_str, ticker, anb, round(pct, 2), resultat_tekst, note, second_opinion],
                        value_input_option="USER_ENTERED"
                    )
                    ikon = "✅" if ramte_rigtigt else "❌"
                    dagens_opsummering_besked.append(f"{ikon} {ticker} ({anb} -> {pct:+.2f}%):\nGemini: {note}\nMistral: {second_opinion}")
                except Exception as e:
                    print(f"Kunne ikke generere læringsnote for {ticker}: {e}", flush=True)


    if dagens_opsummering_besked:
        send_notifikation(
            f"📊 Dagens Læringslog ({i_dag_str})",
            "\n\n".join(dagens_opsummering_besked)[:900]
        )
