"""Load optional reporting integrations only when a report is requested."""
import json
import logging
import os
from functools import partial
from html import escape
from html.parser import HTMLParser
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from fastapi import HTTPException

from backend.settings import GEMINI_MODEL

logger = logging.getLogger(__name__)

GEMINI_ERRORS = {
    400: "Gemini odrzuciło żądanie. Sprawdź klucz API i ustawienia projektu w Google AI Studio.",
    401: "Gemini nie zaakceptowało klucza API.",
    403: "Projekt Google nie ma dostępu do Gemini lub klucz API ma ograniczenia.",
    404: "Skonfigurowany model Gemini jest niedostępny dla tego projektu. Sprawdź GEMINI_MODEL.",
    429: "Gemini zgłosiło limit żądań lub wykorzystania API. Sprawdź limity projektu w Google AI Studio.",
    503: "Gemini nadal jest niedostępne po ponowieniu prób. Spróbuj ponownie za kilka minut.",
}


class ReportMarkup(HTMLParser):
    allowed_tags = {
        "h1", "h2", "h3", "p", "br", "b", "strong", "em", "ol", "ul", "li",
        "table", "thead", "tbody", "tr", "th", "td",
    }

    def __init__(self):
        super().__init__()
        self.content = []

    def handle_starttag(self, tag, attrs):
        if tag in self.allowed_tags:
            self.content.append(f"<{tag}>")

    def handle_endtag(self, tag):
        if tag in self.allowed_tags and tag != "br":
            self.content.append(f"</{tag}>")

    def handle_data(self, data):
        self.content.append(escape(data))


def generate_report_markup(generate, prompt):
    try:
        content = generate(prompt).strip()
        if not content:
            raise ValueError("Empty AI report")
        markup = ReportMarkup()
        markup.feed(content)
        markup.close()
        return "".join(markup.content)
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("Generowanie raportu AI nie powiodło się", exc_info=True)
        raise HTTPException(status_code=502, detail="Nie udało się wygenerować raportu AI") from exc


def generate_gemini_text(prompt, *, api_key, model):
    model_id = quote(model.removeprefix("models/"), safe="")
    request = Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model_id}:generateContent",
        data=json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
    )
    for next_delay in (1, 3, None):
        try:
            with urlopen(request, timeout=45) as response:
                data = json.load(response)
            break
        except HTTPError as exc:
            exc.close()
            logger.warning("Gemini zwróciło HTTP %s", exc.code)
            if exc.code == 503 and next_delay is not None:
                sleep(next_delay)
                continue
            detail = GEMINI_ERRORS.get(exc.code, f"Gemini zwróciło błąd HTTP {exc.code}.")
            status_code = exc.code if exc.code in (429, 503) else 502
            raise HTTPException(status_code=status_code, detail=detail) from None
        except TimeoutError:
            raise HTTPException(status_code=504, detail="Gemini nie odpowiedziało na czas.") from None
        except URLError:
            raise HTTPException(status_code=502, detail="Backend nie mógł połączyć się z Gemini.") from None

    candidates = data.get("candidates") or [{}]
    parts = candidates[0].get("content", {}).get("parts", [])
    text = "".join(part.get("text", "") for part in parts if not part.get("thought"))
    if not text.strip():
        raise HTTPException(status_code=502, detail="Gemini nie zwróciło tekstu raportu.")
    return text


def get_ai_model():
    key = os.getenv("GEMINI_API_KEY", "").strip()
    if not key:
        raise HTTPException(status_code=503, detail="Raporty AI wymagają ustawienia GEMINI_API_KEY w .env")
    return partial(generate_gemini_text, api_key=key, model=GEMINI_MODEL)


def HTML(*args, **kwargs):
    try:
        from weasyprint import HTML as WeasyHTML
    except (ImportError, OSError) as exc:
        raise HTTPException(status_code=503, detail="Brak zależności generatora PDF. Uruchom aplikację przez Docker Compose.") from exc
    return WeasyHTML(*args, **kwargs)
