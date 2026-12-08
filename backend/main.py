"""WeldERP API entry point and existing PDF reports.

Order/production validation and transactional writes live in dedicated modules.
Database upgrades run at application startup, not during module import.
"""
import json
from collections import Counter
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from html import escape
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.orm import Session

from backend import auth, database, models, order_service, settings
from backend.integrations import HTML, generate_report_markup, get_ai_model
from backend.migrations import initialize_database
from backend.models import OrderStatus
from backend.routers import alerts, orders, production, users, warehouse

settings.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)


@asynccontextmanager
async def lifespan(app):
    initialize_database(database.engine)
    yield


app = FastAPI(title="WeldERP - Order Management API", version="0.3.0", lifespan=lifespan)
app.include_router(orders.router)
app.include_router(production.router)
app.include_router(users.router)
app.include_router(alerts.router)
app.include_router(warehouse.router)
app.mount("/frontend", StaticFiles(directory=settings.ROOT_DIR / "frontend"), name="frontend")


@app.get("/uploads/{filename}", dependencies=[Depends(auth.require_user)], include_in_schema=False)
def download_attachment(filename: str):
    root = settings.UPLOAD_DIR.resolve()
    path = (root / filename).resolve()
    if path.suffix.casefold() != ".pdf" or not path.is_relative_to(root) or not path.is_file():
        raise HTTPException(status_code=404, detail="Nie znaleziono załącznika")
    return FileResponse(path, media_type="application/pdf")


@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    # Error contexts may contain exceptions/NaN; do not serialize raw inputs.
    errors = [{"loc": error["loc"], "msg": error["msg"], "type": error["type"]}
              for error in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": errors})


@app.get("/health", tags=["Uruchomienie"])
def health(db: Session = Depends(database.get_db)):
    db.execute(text("SELECT 1"))
    return {"status": "ok", "database": "ok"}


@app.get("/")
def serve_login():
    return FileResponse(settings.ROOT_DIR / "frontend/login.html")


@app.get("/index.html")
def serve_order_form():
    return FileResponse(settings.ROOT_DIR / "frontend/index.html")


@app.get("/kanban.html")
def serve_kanban(user=Depends(auth.optional_user)):
    if user is None:
        return RedirectResponse(url="/frontend/login.html")
    return FileResponse(settings.ROOT_DIR / "frontend/kanban.html")


@app.get("/archive.html")
def serve_archive():
    return FileResponse(settings.ROOT_DIR / "frontend/archive.html")


@app.get("/orders/{order_id}/pdf", dependencies=[Depends(auth.require_user)])
def generate_order_pdf(order_id: int, db: Session = Depends(database.get_db)):
    order = db.query(models.Order).filter(models.Order.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
    order_service.with_operator_names(db, [order])

    status_labels = {
        "IN_QUEUE": "Oczekujące",
        "IN_PROGRESS": "W realizacji",
        "QUALITY_CHECK": "Kontrola jakości",
        "COMPLETED": "Zakończone",
        "ARCHIVED": "Archiwum",
    }

    def status_text(status):
        if not status:
            return "-"
        value = status.value if hasattr(status, "value") else str(status)
        return status_labels.get(value, value)

    def format_date(value):
        return value.strftime("%Y-%m-%d") if value else "-"

    def format_datetime(value):
        return value.strftime("%Y-%m-%d %H:%M") if value else "-"

    def yes_no(value):
        return "Tak" if value else "Nie"

    missing_parts = [part for part in order.parts if part.material_missing]
    missing_parts_html = (
        "".join(f"<li>{escape(part.part_name)}</li>" for part in missing_parts)
        if missing_parts
        else "<li>Brak zgłoszonych braków materiałowych</li>"
    )

    correction_html = (
        "<span class='badge badge-danger'>Do poprawy</span>"
        if order.needs_correction
        else "<span class='badge badge-ok'>Brak aktywnej poprawki</span>"
    )

    parts_html = ""
    for part_index, part in enumerate(order.parts, start=1):
        part_quantity = (
            f"{part.material_quantity:g} {escape(part.material_unit or '')}".strip()
            if part.material_quantity is not None
            else "-"
        )
        attachment_html = (
            "".join(
                f"""
                <li>
                    <strong>{escape(pdf.file_name)}</strong>
                    <span class="muted">{escape(pdf.url)}</span>
                </li>
                """
                for pdf in part.pdfs
            )
            if part.pdfs
            else "<li>Brak załączników PDF dla tej części</li>"
        )

        steps_rows = ""
        for step in part.steps:
            step_status = "Wykonany" if step.is_completed else "Niewykonany"

            steps_rows += f"""
                <tr>
                    <td>{escape(step.step_name)}</td>
                    <td>{escape(step.operator_display or "-")}</td>
                    <td>
                        <span class="badge {'badge-ok' if step.is_completed else 'badge-muted'}">
                            {step_status}
                        </span>
                    </td>
                    <td>{format_datetime(step.completed_at)}</td>
                </tr>
            """

        if not steps_rows:
            steps_rows = """
                <tr>
                    <td colspan="4" class="empty-cell">Brak kroków technologicznych dla tej części</td>
                </tr>
            """

        material_status = (
            "<span class='badge badge-danger'>Brak materiału</span>"
            if part.material_missing
            else "<span class='badge badge-ok'>Materiał dostępny</span>"
        )

        parts_html += f"""
            <section class="part-section">
                <h3>Część {part_index}: {escape(part.part_name)}</h3>
                <table class="summary-table">
                    <tr>
                        <th>Materiał</th>
                        <td>{escape(part.material or "-")}</td>
                        <th>Zużyta ilość</th>
                        <td>{part_quantity}</td>
                    </tr>
                    <tr>
                        <th>Status materiału</th>
                        <td>{material_status}</td>
                        <th>Operator części</th>
                        <td>{escape(part.operator_display or "-")}</td>
                    </tr>
                </table>

                <h4>Kroki procesu</h4>
                <table class="steps-table">
                    <thead>
                        <tr>
                            <th>Krok</th>
                            <th>Operator</th>
                            <th>Status</th>
                            <th>Data wykonania</th>
                        </tr>
                    </thead>
                    <tbody>
                        {steps_rows}
                    </tbody>
                </table>

                <h4>Załączniki PDF</h4>
                <ul class="attachments-list">
                    {attachment_html}
                </ul>
            </section>
        """

    full_html = f"""
    <!DOCTYPE html>
    <html lang="pl">
        <head>
            <meta charset="UTF-8">
            <style>
                @page {{ size: A4; margin: 15mm; }}
                body {{
                    font-family: DejaVu Sans, sans-serif;
                    color: #111827;
                    font-size: 12px;
                    line-height: 1.45;
                }}
                h1 {{
                    color: #991b1b;
                    border-bottom: 2px solid #ef4444;
                    padding-bottom: 8px;
                    margin: 0 0 14px;
                }}
                h2 {{
                    margin: 18px 0 8px;
                    color: #111827;
                    font-size: 16px;
                }}
                h3 {{
                    background: #f3f4f6;
                    border-left: 4px solid #ef4444;
                    padding: 8px 10px;
                    margin: 18px 0 10px;
                    font-size: 14px;
                }}
                h4 {{
                    margin: 12px 0 6px;
                    color: #374151;
                    font-size: 12px;
                    text-transform: uppercase;
                }}
                table {{
                    width: 100%;
                    border-collapse: collapse;
                    margin: 6px 0 12px;
                    page-break-inside: avoid;
                }}
                th, td {{
                    border: 1px solid #e5e7eb;
                    padding: 6px 7px;
                    vertical-align: top;
                }}
                th {{
                    background: #f9fafb;
                    color: #374151;
                    font-weight: 700;
                    text-align: left;
                }}
                .summary-table th {{
                    width: 22%;
                }}
                .steps-table {{
                    font-size: 10px;
                }}
                .steps-table th {{
                    background: #fee2e2;
                }}
                .header-grid {{
                    display: grid;
                    grid-template-columns: 1fr 1fr;
                    gap: 10px;
                    margin-bottom: 12px;
                }}
                .info-box {{
                    border: 1px solid #e5e7eb;
                    background: #f9fafb;
                    padding: 10px;
                    border-radius: 6px;
                }}
                .info-box span {{
                    display: block;
                    color: #6b7280;
                    font-size: 10px;
                    text-transform: uppercase;
                    font-weight: 700;
                    margin-bottom: 3px;
                }}
                .info-box strong {{
                    font-size: 13px;
                }}
                .badge {{
                    display: inline-block;
                    padding: 2px 7px;
                    border-radius: 999px;
                    font-size: 10px;
                    font-weight: 700;
                    white-space: nowrap;
                }}
                .badge-ok {{
                    color: #047857;
                    background: #d1fae5;
                    border: 1px solid #86efac;
                }}
                .badge-danger {{
                    color: #991b1b;
                    background: #fee2e2;
                    border: 1px solid #fecaca;
                }}
                .badge-muted {{
                    color: #4b5563;
                    background: #f3f4f6;
                    border: 1px solid #d1d5db;
                }}
                .alerts {{
                    border: 1px solid #fecaca;
                    background: #fff7ed;
                    padding: 10px;
                    border-radius: 6px;
                    margin: 12px 0;
                }}
                .alerts ul {{
                    margin: 6px 0 0 18px;
                    padding: 0;
                }}
                .part-section {{
                    page-break-inside: avoid;
                    margin-top: 14px;
                }}
                .attachments-list {{
                    margin: 0 0 10px 18px;
                    padding: 0;
                }}
                .attachments-list li {{
                    margin-bottom: 4px;
                }}
                .muted {{
                    color: #6b7280;
                    font-size: 10px;
                    margin-left: 6px;
                }}
                .empty-cell {{
                    color: #6b7280;
                    font-style: italic;
                    text-align: center;
                }}
                .footer {{
                    margin-top: 20px;
                    padding-top: 8px;
                    border-top: 1px solid #e5e7eb;
                    color: #6b7280;
                    font-size: 10px;
                    text-align: center;
                }}
            </style>
        </head>
        <body>
            <h1>Karta zlecenia: {escape(order.order_number)}</h1>

            <div class="header-grid">
                <div class="info-box">
                    <span>Klient</span>
                    <strong>{escape(order.client_name or "-")}</strong>
                </div>
                <div class="info-box">
                    <span>Status zlecenia</span>
                    <strong>{escape(status_text(order.status))}</strong>
                </div>
                <div class="info-box">
                    <span>Operator główny</span>
                    <strong>{escape(order.operator_display or "-")}</strong>
                </div>
                <div class="info-box">
                    <span>Kontrola jakości</span>
                    <strong>{yes_no(order.is_approved)}</strong>
                </div>
                <div class="info-box">
                    <span>Data przyjęcia</span>
                    <strong>{format_date(order.date_received)}</strong>
                </div>
                <div class="info-box">
                    <span>Termin realizacji</span>
                    <strong>{format_date(order.date_deadline)}</strong>
                </div>
            </div>

            <div class="alerts">
                <strong>Braki i poprawki:</strong>
                <p>Poprawka jakościowa: {correction_html}</p>
                <p>Braki materiałowe:</p>
                <ul>{missing_parts_html}</ul>
            </div>

            {parts_html}

            <div class="footer">
                Wygenerowano automatycznie w WeldERP: {datetime.now().strftime('%Y-%m-%d %H:%M')}
            </div>
        </body>
    </html>
    """

    pdf_bytes = HTML(string=full_html).write_pdf()

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f"attachment; filename=zlecenie_{order.order_number}.pdf"
        }
    )


REPORT_STATUS_LABELS = {
    OrderStatus.IN_QUEUE: "Oczekujące",
    OrderStatus.IN_PROGRESS: "W realizacji",
    OrderStatus.QUALITY_CHECK: "Kontrola jakości",
    OrderStatus.COMPLETED: "Zakończone",
    OrderStatus.ARCHIVED: "Zarchiwizowane",
}

REPORT_FACTS_CSS = """
    .report-note { margin: 0 0 12pt; color: #475569; font-size: 9pt; }
    .report-facts { width: 100%; margin: 0; border-collapse: collapse; table-layout: fixed; }
    .report-facts th, .report-facts td {
        padding: 8pt 10pt;
        border: 0;
        border-bottom: 1px solid #e2e8f0;
        text-align: left;
        vertical-align: top;
        overflow-wrap: break-word;
    }
    .report-facts th { width: 29%; background: #f1f5f9; color: #334155; font-weight: 600; }
"""


def report_markup(ai_model, prompt, facts):
    try:
        return generate_report_markup(ai_model, prompt), True
    except HTTPException as error:
        if error.status_code not in (429, 503):
            raise
        reason = "Gemini zgłosiło limit użycia." if error.status_code == 429 else "Gemini jest chwilowo niedostępne."
        rows = "".join(f'<tr><th scope="row">{escape(label)}</th><td>{escape(str(value))}</td></tr>'
                       for label, value in facts)
        note = f'<p class="report-note">{reason} Raport bez analizy AI.</p>'
        return f'{note}<table class="report-facts"><tbody>{rows}</tbody></table>', False


@app.get("/reports/ai-pdf", dependencies=[Depends(auth.require_user)])
def get_ai_report_pdf(db: Session = Depends(database.get_db)):
    # 1. Pobieranie danych z bazy
    ai_model = get_ai_model()
    orders = db.query(models.Order).all()

    production_data = []
    for o in orders:
        production_data.append({
            "nr": o.order_number,
            "klient": o.client_name,
            "status": o.status.value if o.status else "Brak",
            "termin": str(o.date_deadline) if o.date_deadline else "Brak",
            "czesci": [p.part_name for p in o.parts]
        })

    # 2. Generowanie analizy przez AI
    prompt = f"""
    Jesteś ekspertem ds. produkcji WeldERP. Przeanalizuj te dane: {production_data}
    Przygotuj raport:
    1. Statystyki statusów.
    2. Zlecenia zagrożone (terminy).
    3. Wąskie gardła.
    4. Wniosek optymalizacyjny.
    Użyj formatowania HTML (p, br, b, ul, li) w odpowiedzi.
    """

    counts = Counter(order.status for order in orders)
    today = datetime.now().date()
    overdue = sum(
        order.status in (OrderStatus.IN_QUEUE, OrderStatus.IN_PROGRESS, OrderStatus.QUALITY_CHECK)
        and order.date_deadline is not None and order.date_deadline.date() < today
        for order in orders
    )
    ai_analysis_html, used_ai = report_markup(ai_model, prompt, [
        ("Liczba zleceń", len(orders)),
        *((label, counts[status]) for status, label in REPORT_STATUS_LABELS.items()),
        ("Aktywne zlecenia po terminie", overdue),
    ])
    title = "Raport produkcyjny WeldERP AI" if used_ai else "Raport produkcyjny WeldERP"

    # 3. Tworzenie szablonu HTML dla PDF
    report_html = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="UTF-8">
        <style>
            @page {{ size: A4; margin: 20mm; }}
            body {{ font-family: DejaVu Sans, sans-serif; line-height: 1.6; color: #1f2937; }}
            h1 {{ color: #8b5cf6; border-bottom: 2px solid #8b5cf6; padding-bottom: 10px; }}
            .report-box {{ background: #f9fafb; padding: 20px; border-radius: 8px; border: 1px solid #e5e7eb; }}
            .footer {{ margin-top: 30px; font-size: 10px; text-align: center; color: #9ca3af; }}
            {REPORT_FACTS_CSS}
        </style>
    </head>
    <body>
        <h1>{title}</h1>
        <div class="report-box">
            {ai_analysis_html}
        </div>
        <div class="footer">
            WeldERP • {datetime.now().strftime('%Y-%m-%d %H:%M')}
        </div>
    </body>
    </html>
    """

    # 4. Generowanie PDF
    pdf_bytes = HTML(string=report_html).write_pdf()

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f"attachment; filename=raport_produkcji_{datetime.now():%d_%m_%Y}.pdf",
            "X-WeldERP-Report-Mode": "ai" if used_ai else "local",
        }
    )


@app.get("/orders/{order_id}/ai-summary", dependencies=[Depends(auth.require_user)])
def generate_order_ai_summary(
        order_id: int,
        db: Session = Depends(database.get_db)
):
    ai_model = get_ai_model()
    order = db.query(models.Order) \
        .filter(models.Order.id == order_id) \
        .first()

    if not order:
        raise HTTPException(
            status_code=404,
            detail="Order not found"
        )

    order_data = _build_order_ai_data(order, datetime.now().astimezone())
    order_data_json = json.dumps(order_data, ensure_ascii=False, indent=2, default=str)

    prompt = f"""
    Jesteś ekspertem produkcji WeldERP.

    Przeanalizuj poniższe dane zlecenia w formacie JSON:

    {order_data_json}

    Przygotuj profesjonalne podsumowanie:

    1. Fakty o zleceniu, jego terminie i aktualnym postępie.
    2. Wykonane i niewykonane operacje oraz zarejestrowane zużycie materiałów.
    3. Historię statusów i decyzje kontroli jakości.
    4. Ryzyka i zalecane działania, wyraźnie oddzielone od faktów.

    Zasady:
    - Użyj daty raportu z danych JSON do oceny, czy termin minął.
    - Data przyjęcia nie oznacza daty rozpoczęcia produkcji.
    - Null oznacza brak zapisanej informacji; nie uzupełniaj jej domysłem.
    - Nie wnioskuj o pracy równoległej, czasach operacji ani obciążeniu maszyn,
      jeśli dane tego nie potwierdzają.
    - Oddziel fakty zapisane w ERP od przypuszczeń i rekomendacji.
    - Zwróć HTML używający wyłącznie: h2, h3, p, ul, li, strong.
    """

    steps = [step for part in order.parts for step in part.steps]
    operations_done = sum(bool(step.is_completed) for step in steps)
    ai_html, used_ai = report_markup(ai_model, prompt, [
        ("Klient", order.client_name or "Brak danych"),
        ("Status", REPORT_STATUS_LABELS.get(order.status, "Brak danych")),
        ("Termin", order.date_deadline.date() if order.date_deadline else "Brak danych"),
        ("Wykonane operacje", f"{operations_done} z {len(steps)}"),
        ("Zatwierdzono jakość", "Tak" if order.is_approved else "Nie"),
        ("Materiały", "; ".join(order.material_warnings) or "Brak zgłoszonych braków"),
    ])
    title = "Raport AI zlecenia" if used_ai else "Podsumowanie zlecenia"
    full_html = f"""
    <!doctype html>
    <html lang="pl">
    <head>
        <meta charset="UTF-8">
        <title>{title} — {escape(order.order_number)}</title>
        <style>
            @page {{ size: A4; margin: 17mm; }}
            body {{ margin: 0; font: 10.5pt/1.5 DejaVu Sans, sans-serif; color: #172433; }}
            header {{ border-bottom: 2pt solid #273b51; padding-bottom: 12pt; margin-bottom: 20pt; }}
            .brand {{ margin: 0 0 8pt; color: #475569; font-size: 10pt; font-weight: 700; }}
            h1 {{ margin: 0; font-size: 22pt; line-height: 1.2; }}
            h2 {{ margin: 16pt 0 5pt; font-size: 14pt; break-after: avoid; }}
            h3 {{ margin: 12pt 0 5pt; font-size: 11pt; break-after: avoid; }}
            .order-number {{ color: #475569; margin: 5pt 0 0; font-size: 12pt; overflow-wrap: break-word; }}
            {REPORT_FACTS_CSS}
        </style>
    </head>
    <body>
        <header>
            <p class="brand">WeldERP</p>
            <h1>{title}</h1>
            <p class="order-number">{escape(order.order_number)}</p>
        </header>
        <main>{ai_html}</main>
    </body>
    </html>
    """

    pdf_bytes = HTML(
        string=full_html
    ).write_pdf()

    return Response(

        content=pdf_bytes,

        media_type="application/pdf",

        headers={
            "Content-Disposition":
                f"attachment; filename=raport_zlecenia_{order.id}.pdf",
            "X-WeldERP-Report-Mode": "ai" if used_ai else "local",
        }
    )


def _build_order_ai_data(order: models.Order, generated_at: datetime) -> dict:
    def isoformat(value):
        return value.isoformat() if value is not None else None

    def enum_value(value):
        return value.value if value is not None else None

    return {
        "data_raportu": isoformat(generated_at),
        "numer": order.order_number,
        "klient": order.client_name,
        "operator_zlecenia": order.operator,
        "status": enum_value(order.status),
        "data_otrzymania": isoformat(order.date_received),
        "termin": isoformat(order.date_deadline),
        "completed_at": isoformat(order.completed_at),
        "status_changed_at": isoformat(order.status_changed_at),
        "kontrola_jakosci": {
            "zatwierdzono": order.is_approved,
            "wymaga_poprawy": order.needs_correction,
        },
        "gotowosc_materialow": {
            "gotowe": order.materials_ready,
            "ostrzezenia": order.material_warnings,
        },
        "historia_statusow": [
            {
                "z": enum_value(event.from_status),
                "na": enum_value(event.to_status),
                "data": isoformat(event.occurred_at),
                "powod": event.reason,
            }
            for event in order.status_events
        ],
        "czesci": [
            {
                "nazwa": part.part_name,
                "operator": part.operator,
                "plan_materialowy": {
                    "material": part.planned_material_name,
                    "ilosc_planowana": part.planned_quantity,
                    "jednostka": part.planned_unit,
                    "zarezerwowano": part.reserved_quantity,
                    "pozostalo_do_wydania": part.remaining_quantity,
                    "niedobor": part.shortage_quantity,
                },
                "rzeczywiste_zuzycie": {
                    "material": part.material,
                    "ilosc": part.material_quantity,
                    "jednostka": part.material_unit,
                    "zgloszono_brak": part.material_missing,
                },
                "operacje": [
                    {
                        "nazwa": step.step_name,
                        "status": enum_value(step.status),
                        "wykonano": step.is_completed,
                        "data_wykonania": isoformat(step.completed_at),
                        "wykonal": step.completed_by,
                        "operator": step.operator,
                        "notatki": step.production_notes,
                        "material": step.material_used,
                        "ilosc_materialu": step.material_quantity,
                        "jednostka_materialu": step.material_unit,
                    }
                    for step in part.steps
                ],
            }
            for part in order.parts
        ],
    }


@app.get("/reports/archive-ai-pdf", dependencies=[Depends(auth.require_user)])
def get_archive_ai_report(

        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        client: Optional[str] = None,
        db: Session = Depends(database.get_db)
):
    ai_model = get_ai_model()
    query = db.query(models.Order).filter(
        models.Order.status == OrderStatus.ARCHIVED
    )

    # FILTR PO NAZWIE KLIENTA

    if client and client.strip():
        query = query.filter(
            models.Order.client_name.ilike(
                f"%{client.strip()}%"
            )
        )

    # FILTR DAT OD

    if date_from:
        query = query.filter(

            models.Order.completed_at >=
            datetime.fromisoformat(date_from)
        )

    # FILTR DAT DO

    if date_to:
        end_date = datetime.fromisoformat(date_to) + timedelta(days=1)

        query = query.filter(

            models.Order.completed_at < end_date
        )

    orders = query.all()

    if not orders:
        raise HTTPException(
            status_code=404,
            detail="Brak zarchiwizowanych zleceń spełniających wybrane filtry."
        )

    # STATYSTYKI ERP

    total_orders = len(orders)

    operators = {}

    all_parts = []

    completed_on_time = 0

    orders_with_timing_data = 0

    total_steps = 0

    for o in orders:

        # operatorzy

        if o.operator:
            operators[o.operator] = (

                    operators.get(o.operator, 0) + 1
            )

        # terminowość

        if o.date_deadline and o.completed_at:
            orders_with_timing_data += 1
            if o.completed_at.date() <= o.date_deadline.date():
                completed_on_time += 1

        # części i kroki

        for p in o.parts:
            all_parts.append(p.part_name)

            total_steps += len(p.steps)

    # najaktywniejszy operator

    most_common_operator = (

        max(operators, key=operators.get)

        if operators

        else "Brak"
    )

    # procent terminowości

    on_time_percent = 0

    if orders_with_timing_data > 0:
        on_time_percent = round(

            (completed_on_time / orders_with_timing_data) * 100,
            2
        )

    # średnia liczba kroków

    avg_steps = 0

    if total_orders > 0:
        avg_steps = round(
            total_steps / total_orders,
            2
        )

    # dane dla AI

    stats = {

        "liczba_zlecen":
            total_orders,

        "operatorzy":
            operators,

        "najaktywniejszy_operator":
            most_common_operator,

        "liczba_czesci":
            len(all_parts),

        "najczestsze_czesci":
            list(set(all_parts)),

        "procent_terminowych":
            on_time_percent,

        "liczba_zlecen_z_mierzalnym_terminem":
            orders_with_timing_data,

        "liczba_zlecen_bez_danych_o_terminowosci":
            total_orders - orders_with_timing_data,

        "liczba_krokow_produkcyjnych":
            total_steps,

        "srednia_liczba_krokow":
            avg_steps
    }

    # PROMPT AI

    prompt = f"""
    Jesteś analitykiem biznesowym systemu ERP
    dla firmy produkcyjnej.

    Przeanalizuj dane produkcyjne:

    {stats}

    Przygotuj profesjonalny raport zarządczy.

    Raport ma zawierać:

    1. Podsumowanie operacyjne.
    2. Analizę wydajności operatorów.
    3. Analizę terminowości produkcji.
    4. KPI produkcyjne.
    5. Możliwe ryzyka organizacyjne.
    6. Wąskie gardła produkcyjne.
    7. Rekomendacje optymalizacyjne.
    8. Executive summary.

    Wymagania:

    - używaj procentów,
    - używaj danych liczbowych,
    - używaj języka biznesowego ERP,
    - twórz profesjonalne wnioski,
    - NIE wymyślaj danych,
    - analizuj wyłącznie dostarczone statystyki.

    Użyj HTML:
    h1, h2, h3, p, ul, li, table.
    """

    ai_html, used_ai = report_markup(ai_model, prompt, [
        ("Liczba zarchiwizowanych zleceń", total_orders),
        ("Liczba części", len(all_parts)),
        ("Liczba operacji", total_steps),
        ("Zrealizowano terminowo", f"{completed_on_time} z {orders_with_timing_data}" if orders_with_timing_data else "Brak danych"),
        ("Zlecenia bez danych o terminowości", total_orders - orders_with_timing_data),
    ])
    title = "Raport archiwum WeldERP AI" if used_ai else "Raport archiwum WeldERP"

    # HTML PDF

    full_html = f"""
    <html>

        <head>

            <meta charset="UTF-8">

            <style>

                @page {{
                    size: A4;
                    margin: 20mm;
                }}

                body {{
                    font-family: DejaVu Sans, sans-serif;
                    line-height: 1.6;
                    color: #1f2937;
                }}

                h1 {{
                    color: #8b5cf6;
                    border-bottom: 2px solid #8b5cf6;
                    padding-bottom: 10px;
                }}

                h2 {{
                    color: #111827;
                    margin-top: 25px;
                }}

                .box {{
                    background: #f9fafb;
                    border: 1px solid #e5e7eb;
                    border-radius: 10px;
                    padding: 24px;
                }}

                table {{
                    width: 100%;
                    border-collapse: collapse;
                    margin-top: 15px;
                }}

                th, td {{
                    border: 1px solid #d1d5db;
                    padding: 10px;
                    text-align: left;
                }}

                th {{
                    background: #ede9fe;
                }}

                .footer {{
                    margin-top: 30px;
                    font-size: 10px;
                    color: #9ca3af;
                    text-align: center;
                }}

                {REPORT_FACTS_CSS}

            </style>

        </head>

        <body>

            <h1>
                {title}
            </h1>

            <div class="box">

                <p>

                    <strong>
                        Zakres raportu:
                    </strong>

                    {date_from or "początek"}
                    -
                    {date_to or "koniec"}

                </p>

                <p>

                    <strong>
                        Liczba analizowanych zleceń:
                    </strong>

                    {total_orders}

                </p>

                {ai_html}

            </div>

            <div class="footer">

                Wygenerowano automatycznie przez
                WeldERP •
                {datetime.now().strftime('%Y-%m-%d %H:%M')}

            </div>

        </body>

    </html>
    """

    pdf_bytes = HTML(
        string=full_html
    ).write_pdf()

    return Response(

        content=pdf_bytes,

        media_type="application/pdf",

        headers={

            "Content-Disposition":
                "attachment; filename=raport_archiwum.pdf",
            "X-WeldERP-Report-Mode": "ai" if used_ai else "local",
        }
    )
