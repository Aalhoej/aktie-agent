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

# Tving alle netværkskald til at stoppe efter maks. 15 sekunder, så scriptet aldrig hænger
socket.setdefaulttimeout(15)

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
NTFY_EMNE = os.environ["NTFY_EMNE"]
SHEET_URL = os.environ["SHEET_URL"]
GCP_INFO = json.loads(os.environ["GCP_JSON"])

C25_AKTIER = [
    "NOVO-B.CO", "DSV.CO", "VWS.CO", "ORSTED.CO", "DANSKE.CO",
    "CARL-B.CO", "MAERSK-B.CO", "MAERSK-A.CO", "NSIS-B.CO", "GMAB.CO",
    "PNDORA.CO", "COLO-B.CO", "TRYG.CO", "DEMANT.CO", "GN.CO",
    "AMBU-B.CO", "BAVA.CO", "ISS.CO", "JYSK.CO", "NKT.CO",
    "NDA-DK.CO", "ROCK-B.CO", "RBREW.CO", "SYDB.CO", "ZEAL.CO"
]

ai_client = genai.Client(api_key=GEMINI_API_KEY)

s = chr(47)
g_api = "www." + "googleapis." + "com"
scopes = [f"https:{s}{s}{g_api}{s}auth{s}spreadsheets", f"https:{s}{s}{g_api}{s}auth{s}drive"]
creds = Credentials.from_service_account_info(GCP_INFO, scopes=scopes)
sheet = gspread.authorize(creds).open_by_url(SHEET_URL).sheet1

class AktieVurdering(BaseModel):
    anbefaling: str = Field(description="Skal være enten KØB, HOLD eller SÆLG")
    sentiment_score: int = Field(description="Nyhedernes stemning fra -10 til +10")
    begrundelse: str = Field(description="Grundig sammenfatning på dansk inkl. refleksion over tidligere kald")
    risici: list[str] = Field(description="De 2 største risikofaktorer")

def send_notifikation(ticker, firmanavn, anbefaling, pris, valuta, begrundelse):
    if "KØB" in anbefaling.upper() or "SÆLG" in anbefaling.upper():
        url = f"https:{s}{s}ntfy.sh{s}{NTFY_EMNE}"
        titel = f"{anbefaling.upper()}: {firmanavn} ({ticker})".encode("utf-8")
        besked = f"Kurs: {pris} {valuta}\n\n{begrundelse[:220]}".encode("utf-8")
        try:
            requests.post(url, data=besked, headers={"Title": titel}, timeout=10)
        except Exception:
            pass

def hent_tidligere_erfaring(records, ticker: str, aktuel_pris) -> str:
    try:
        tidligere = [r for r in records if str(r.get("Ticker")).upper() == ticker.upper()]
        if not tidligere or aktuel_pris == "N/A":
            return "Ingen tidligere analyser af denne aktie i databasen."
        erfaringer = list()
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

for i, ticker in enumerate(C25_AKTIER):
    print(f"[{i+1}/{len(C25_AKTIER)}] Henter data for {ticker}...", flush=True)
    try:
        aktie = yf.Ticker(ticker)
        hist = aktie.history(period="3mo")
        if hist.empty:
            print(f"Ingen kursdata for {ticker}, springer over.", flush=True)
            continue
            
        pris = round(float(hist['Close'].iloc[-1]), 2)
        info = aktie.info
        firmanavn = info.get("shortName", ticker)
        valuta = info.get("currency", "DKK")
        
        teknik_info = ""
        if len(hist) > 14:
            udvikling_3m = ((hist['Close'].iloc[-1] - hist['Close'].iloc[0]) / hist['Close'].iloc[0]) * 100
            delta = hist['Close'].diff()
            gain = (delta.where(delta > 0, 0)).rolling(window=14).mean()
            loss = (-delta.where(delta < 0, 0)).rolling(window=14).mean()
            rsi = 100 - (100 / (1 + (gain / loss).iloc[-1]))
            teknik_info = f"3 mdr. udvikling: {udvikling_3m:.2f}%, RSI(14): {rsi:.1f}"

        nyheder = list()
        soegeord = urllib.parse.quote(f"{firmanavn} aktie")
        domaene = "news." + "google." + "com"
        rss_url = f"https:{s}{s}{domaene}{s}rss{s}search?q={soegeord}&hl=da&gl=DK&ceid=DK:da"
        feed = feedparser.parse(rss_url)
        for entry in feed.entries[:5]:
            nyheder.append(entry.title)

        erfaring = hent_tidligere_erfaring(alle_tidligere_records, ticker, pris)
        prompt = f"""
        Du er en selvlærende aktieanalytiker. Analyser {firmanavn} ({ticker}) på fejlfrit dansk.
        
        NØGLETAL & TEKNIK:
        Kurs: {pris} {valuta}, P/E: {info.get('trailingPE', 'N/A')}, Forward P/E: {info.get('forwardPE', 'N/A')}, {teknik_info}
        
        DINE TIDLIGERE KALD PÅ DENNE AKTIE (SELVREFLEKSION):
        {erfaring}
        
        INSTRUKTION OM LÆRING:
        Gennemgå dine tidligere kald ovenfor. Hvis du tidligere anbefalede KØB eller SÆLG og ramte forkert, skal du analysere hvorfor og justere din dømmekraft denne gang. Nævn kort i din begrundelse hvad du har lært af tidligere kald.
        
        SENESTE DANSKE NYHEDER:
        {' | '.join(nyheder)}
        """

        modeller = ["gemini-3.5-flash-lite", "gemini-3.5-flash"]
        vurdering = None
        for forsoeg in range(3):
            valgt_model = modeller[forsoeg % len(modeller)]
            try:
                response = ai_client.models.generate_content(
                    model=valgt_model,
                    contents=prompt,
                    config={"response_mime_type": "application/json", "response_schema": AktieVurdering, "temperature": 0.2}
                )
                vurdering = json.loads(response.text)
                break
            except Exception as e:
                print(f"AI-fejl for {ticker} (forsøg {forsoeg+1}): {e}", flush=True)
                time.sleep(5)
                
        if vurdering:
            send_notifikation(ticker, firmanavn, vurdering["anbefaling"], pris, valuta, vurdering["begrundelse"])
            sheet.append_row([
                datetime.now().strftime("%Y-%m-%d %H:%M"),
                ticker,
                firmanavn,
                pris,
                valuta,
                vurdering["anbefaling"].upper(),
                int(vurdering["sentiment_score"]),
                vurdering["begrundelse"]
            ])
            print(f"Færdig med {ticker}: {vurdering['anbefaling']}", flush=True)
    except Exception as e:
        print(f"Sprang over {ticker} pga. fejl: {e}", flush=True)
        
    if i < len(C25_AKTIER) - 1:
        time.sleep(4)
