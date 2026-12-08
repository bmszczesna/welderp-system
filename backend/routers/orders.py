from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from sqlalchemy.orm import Session

from backend import auth, database, file_storage, models, order_service as service, settings, warehouse, reservations
from backend.models import OrderStatus
from backend.schemas import MATERIAL_UNITS, OrderCorrection, OrderCreate, OrderResponse, OrderUpdate, StatusEventResponse

router = APIRouter(dependencies=[Depends(auth.require_user)])


@router.get("/metadata/material-units", tags=["Dane produkcyjne"])
def material_units():
    return {"units": MATERIAL_UNITS, "max_pdf_bytes": settings.MAX_PDF_BYTES}


@router.post("/orders/", status_code=201, tags=["Zlecenia"])
def create_order(payload: OrderCreate, db: Session = Depends(database.get_db), user=Depends(auth.require_manager)):
    order = service.create_order(db, payload, user)
    return {"message": "Zlecenie utworzone", "order_id": order.id,
            "order_number": order.order_number, "parts": service.created_parts(order, payload),
            "materials_ready": order.materials_ready, "material_warnings": order.material_warnings}


@router.get("/orders/", response_model=list[OrderResponse], tags=["Zlecenia"])
def get_orders(db: Session = Depends(database.get_db)):
    return service.with_operator_names(db, service.order_query(db).order_by(models.Order.id).all())


@router.get("/orders/{order_id}", response_model=OrderResponse, tags=["Zlecenia"])
def get_order(order_id: int, db: Session = Depends(database.get_db)):
    return service.with_operator_names(db, [service.get_order(db, order_id)])[0]


@router.get("/orders/{order_id}/history", response_model=list[StatusEventResponse], tags=["Zlecenia"])
def order_history(order_id: int, db: Session = Depends(database.get_db)):
    return service.get_order(db, order_id).status_events


@router.put("/orders/{order_id}", tags=["Zlecenia"])
def update_order(order_id: int, payload: OrderUpdate, db: Session = Depends(database.get_db), user=Depends(auth.require_manager)):
    reservations.lock_inventory(db)
    order = service.get_order(db, order_id)
    paths = service.update_order(db, order, payload, user)
    file_storage.remove_files(paths)
    return {"message": "Zlecenie zaktualizowane", "order_id": order.id, "edit_version": order.edit_version,
            "parts": service.created_parts(order, payload), "materials_ready": order.materials_ready,
            "material_warnings": order.material_warnings}


@router.put("/orders/{order_id}/status", tags=["Zlecenia"])
def update_status(order_id: int, status: str, db: Session = Depends(database.get_db), user=Depends(auth.require_user)):
    try:
        target = OrderStatus(status)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Nieprawidłowy status") from exc
    if target == OrderStatus.ARCHIVED:
        auth.manager(user)
    elif target == OrderStatus.COMPLETED:
        auth.require_quality(user)
    else:
        auth.require_operator(user)
    reservations.lock_inventory(db)
    order = service.get_order(db, order_id)
    if target == OrderStatus.QUALITY_CHECK and order.operator and order.operator != user.username:
        raise HTTPException(status_code=403, detail="Do kontroli jakości przekazuje operator przypisany do zlecenia")
    if target != order.status:
        if target == OrderStatus.ARCHIVED:
            if order.status != OrderStatus.COMPLETED:
                raise HTTPException(status_code=400, detail="Można archiwizować tylko zakończone zlecenia")
        else:
            service.editable(order)
        if order.status == OrderStatus.QUALITY_CHECK and target in (OrderStatus.IN_QUEUE, OrderStatus.IN_PROGRESS):
            raise HTTPException(status_code=400, detail="Do realizacji można wrócić po decyzji kontroli jakości")
        if target != OrderStatus.IN_QUEUE:
            service.ensure_material_available(db, order)
        if target == OrderStatus.QUALITY_CHECK:
            if order.status != OrderStatus.IN_PROGRESS:
                raise HTTPException(status_code=400, detail="Do kontroli jakości można przekazać tylko zlecenie w realizacji")
            service.ensure_production_finished(order)
        if target == OrderStatus.COMPLETED:
            if order.status != OrderStatus.QUALITY_CHECK or not order.is_approved:
                raise HTTPException(status_code=400, detail="Wymagane jest zatwierdzenie jakości przed zakończeniem")
            service.ensure_production_finished(order)
        service.change_status(db, order, target, "Zmiana statusu na tablicy Kanban")
        service.commit(db)
    return {"message": "Status zaktualizowany", "status": order.status.value}


@router.delete("/orders/{order_id}", tags=["Zlecenia"], dependencies=[Depends(auth.require_manager)])
def delete_order(order_id: int, db: Session = Depends(database.get_db)):
    reservations.lock_inventory(db)
    order = service.get_order(db, order_id)
    if order.status != OrderStatus.IN_QUEUE:
        raise HTTPException(status_code=400, detail="Można usunąć tylko zlecenie oczekujące")
    paths = [pdf.file_path for part in order.parts for pdf in part.pdfs]
    for part in order.parts:
        warehouse.detach_part_history(db, part.id)
    db.delete(order)
    service.commit(db)
    file_storage.remove_files(paths)
    return {"message": "Zlecenie usunięte"}


@router.put("/orders/{order_id}/operator", tags=["Zlecenia"], dependencies=[Depends(auth.require_manager)])
def assign_operator(order_id: int, operator_name: str, db: Session = Depends(database.get_db)):
    reservations.lock_inventory(db)
    order = service.get_order(db, order_id)
    service.editable(order)
    logins = {account.username for account in service.operator_accounts(db)}
    order.operator = service.operator_value(operator_name.strip() or None, logins, order.operator)
    order.edit_version += 1
    service.commit(db)
    return {"message": "Operator przypisany"}


@router.put("/orders/{order_id}/approve", tags=["Zlecenia"], dependencies=[Depends(auth.require_quality)])
def approve_order(order_id: int, db: Session = Depends(database.get_db)):
    reservations.lock_inventory(db)
    order = service.get_order(db, order_id)
    if order.status != OrderStatus.QUALITY_CHECK:
        raise HTTPException(status_code=400, detail="Zlecenie musi być w kontroli jakości")
    service.ensure_material_available(db, order)
    service.ensure_production_finished(order)
    order.is_approved, order.needs_correction = True, False
    service.commit(db)
    return {"message": "Zlecenie zatwierdzone"}


@router.put("/orders/{order_id}/needs-correction", tags=["Zlecenia"], dependencies=[Depends(auth.require_quality)])
def needs_correction(order_id: int, payload: OrderCorrection | None = None, db: Session = Depends(database.get_db)):
    reservations.lock_inventory(db)
    order = service.get_order(db, order_id)
    if order.status != OrderStatus.QUALITY_CHECK:
        raise HTTPException(status_code=400, detail="Zlecenie musi być w kontroli jakości")
    parts = order.parts
    reason = "Wynik kontroli jakości: do poprawy"
    if payload is not None:
        scope = "Całe zlecenie"
        if not payload.all_parts:
            selected_ids = set(payload.part_ids) if payload.part_ids is not None else {payload.part_id}
            parts = [part for part in parts if part.id in selected_ids]
            if len(parts) != len(selected_ids):
                raise HTTPException(status_code=422, detail="Co najmniej jedna wskazana część nie należy do tego zlecenia")
            scope = ", ".join(part.part_name for part in parts)
        reason = f"Do poprawy: {scope} — {payload.reason}"
    for part in parts:
        for step in part.steps:
            step.is_completed = False
            step.completed_by = None
            step.completed_at = None
    order.is_approved, order.needs_correction = False, True
    service.change_status(db, order, OrderStatus.IN_QUEUE, reason)
    service.commit(db)
    return {"message": "Zlecenie przeniesione do oczekujących", "status": order.status.value}


@router.put("/parts/{part_id}/material-missing", tags=["Dane produkcyjne"], dependencies=[Depends(auth.require_operator)])
def material_missing(part_id: int, missing: bool = True, db: Session = Depends(database.get_db)):
    reservations.lock_inventory(db)
    part = db.get(models.OrderPart, part_id)
    if part is None:
        raise HTTPException(status_code=404, detail="Nie znaleziono części")
    service.editable(part.owner)
    if part.owner.status == OrderStatus.QUALITY_CHECK:
        raise HTTPException(status_code=400, detail="Najpierw kontroler musi zwrócić zlecenie do poprawy")
    part.material_missing = missing
    if missing:
        part.owner.is_approved = False
        service.change_status(db, part.owner, OrderStatus.IN_QUEUE, f"Brak materiału przy części {part.id}")
    service.commit(db)
    return {"message": "Stan materiału zapisany", "part_id": part.id,
            "material_missing": part.material_missing, "order_status": part.owner.status.value}


@router.post("/parts/{part_id}/upload-pdf", status_code=201, tags=["Dokumentacja PDF"], dependencies=[Depends(auth.require_manager)])
async def upload_pdf(part_id: int, file: UploadFile = File(...), db: Session = Depends(database.get_db)):
    part = db.get(models.OrderPart, part_id)
    if part is None:
        raise HTTPException(status_code=404, detail="Nie znaleziono części")
    service.editable(part.owner)
    name, path = await file_storage.save_pdf(file)
    pdf = models.PartPDF(part=part, file_name=name, file_path=path)
    db.add(pdf)
    try:
        service.commit(db)
    except BaseException:
        file_storage.remove_files([path])
        raise
    return {"message": "Plik dodany", "id": pdf.id, "file_name": pdf.file_name, "url": pdf.url}


@router.delete("/parts/pdf/{pdf_id}", tags=["Dokumentacja PDF"], dependencies=[Depends(auth.require_manager)])
def delete_pdf(pdf_id: int, db: Session = Depends(database.get_db)):
    pdf = db.get(models.PartPDF, pdf_id)
    if pdf is None:
        raise HTTPException(status_code=404, detail="Nie znaleziono pliku")
    service.editable(pdf.part.owner)
    path = pdf.file_path
    db.delete(pdf)
    service.commit(db)
    file_storage.remove_files([path])
    return {"message": "Plik usunięty"}
