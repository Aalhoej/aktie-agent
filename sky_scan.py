import time
import os
import json
import urllib.parse
import requests
import feedparser
import yfinance as yf
import finnhub
import gspread
from google import genai
from google.oauth2.service_account import Credentials
from pydantic import BaseModel, Field
from datetime import datetime, timedelta

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
FINNHUB_API_KEY = os.environ["FINNHUB_API_KEY"]
NTFY_EMNE = os.environ["NTFY_EMNE"]
SHEET_URL = os.environ["SHEET_URL"]
GCP_INFO = json.loads(os.environ["GCP_JSON"])

FAVORIT_AKTIER = ["NOVO-B.CO", "DSV.CO", "ORSTED.CO", "VWS.CO", "DANSKE.CO"]

ai_client = genai.Client(api_key=GEMINI_API_KEY)
finnhub_client = finnhub.Client(api_key=FINNHUB_API_KEY)

s = chr(47)
g_api = "www." + "googleapis." + "com"
scopes = [f"https:{s}{s}{g_api}{s}auth{s}spreadsheets", f"https:{s}{s}{g_api}{s}auth{s}drive"]
creds = Credentials.from_service_account_info(GCP_INFO, scopes=scopes)
sheet = gspread.authorize(creds).open_by_url(SHEET_URL).sheet1

class AktieVurdering(BaseModel):
    anbefaling: str = Field(description="Skal være enten KØB, HOLD eller SÆLG")
    sentiment_score: int = Field(description="Nyhedernes stemning fra -10 til +10")
    begrundelse: str = Field(description="Kort sammenfatning på dansk")
    risici: list[str] = Field(description="De 2 største risikofaktorer")

def send_notifikation(ticker, firmanavn, anbefaling, pris, valuta, begrundelse):
    if "KØB" in anbefaling.upper() or "SÆLG" in anbefaling.upper():
        url = f"https:{s}{s}ntfy.sh{s}{NTFY_EMNE}"
        titel = f"{anbefaling.upper()}: {firmanavn} ({ticker})".encode("utf-8")
        besked = f"Kurs: {pris} {valuta}\n\n{begrundelse[:200]}".encode("utf-8")
        try:
            requests.post(url, data=besked, headers={"Title": titel}, timeout=10)
        except Exception:
            pass

def hent_tidligere_erfaring(records, ticker: str, aktuel_pris) -> str:
    try:
        tidligere = [r for r in records if str(r.get("Ticker")).upper() == ticker.upper()]
        if not tidligere or aktuel_pris == "N/A":
            return "Ingen tidligere analyser af denne aktie."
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
                    f"- Dato {r.get('Dato')}: Anbefalede {anb} ved kurs {gl_kurs}. Kursændring siden: {udvikling:+.2f}% ({dom}). Årsag dengang: '{r.get('Begrundelse')}'"
                )
        return "\n".join(erfaringer) if erfaringer else "Ingen brugbar kurs-historik."
    except Exception:
        return "Ingen tidligere erfaringer."

alle_tidligere_records = sheet.get_all_records()

for i, ticker in enumerate(FAVORIT_AKTIER):
    try:
        info = yf.Ticker(ticker).info
        firmanavn = info.get("shortName", ticker)
        pris = info.get("currentPrice", "N/A")
        valuta = info.get("currency", "")
        
        nyheder = list()
        soegeord = urllib.parse.quote(f"{firmanavn} aktie")
        domaene = "news." + "google." + "com"
        rss_url = f"https:{s}{s}{domaene}{s}rss{s}search?q={soegeord}&hl=da&gl=DK&ceid=DK:da"
        for entry in feedparser.parse(rss_url).entries[:4]:
            nyheder.append(entry.title)

        erfaring = hent_tidligere_erfaring(alle_tidligere_records, ticker, pris)
        prompt = f"""
        Analyser {firmanavn} ({ticker}). Kurs: {pris} {valuta}, P/E: {info.get('trailingPE', 'N/A')}.
        Dine tidligere vurderinger af denne aktie:
        {erfaring}
        Lær af dine tidligere træffere/forbiere og inddrag det i din vurdering.
        Aktuelle nyheder: {' | '.join(nyheder)}
        """
        response = ai_client.models.generate_content(
            model="gemini-3.5-flash-lite",
            contents=prompt,
            config={"response_mime_type": "application/json", "response_schema": AktieVurdering, "temperature": 0.2}
        )
        vurdering = json.loads(response.text)
        
        send_notifikation(ticker, firmanavn, vurdering["anbefaling"], pris, valuta, vurdering["begrundelse"])
        sheet.append_row([
            datetime.now().strftime("%Y-%m-%d %H:%M"),
            ticker,
            firmanavn,
            float(pris) if pris != "N/A" else 0.0,
            valuta,
            vurdering["anbefaling"].upper(),
            int(vurdering["sentiment_score"]),
            vurdering["begrundelse"]
        ])
    except Exception:
        pass
    if i < len(FAVORIT_AKTIER) - 1:
        time.sleep(5)

