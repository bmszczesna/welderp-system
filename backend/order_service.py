"""Transactional writes shared by the order and production endpoints."""
from datetime import datetime
from decimal import Decimal, InvalidOperation

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from backend import auth, material_usage, models, warehouse, reservations
from backend.models import OrderStatus
from backend.schemas import PartMaterialUsage


def order_query(db):
    return db.query(models.Order).options(
        selectinload(models.Order.parts).selectinload(models.OrderPart.steps),
        selectinload(models.Order.parts).selectinload(models.OrderPart.pdfs),
        selectinload(models.Order.parts).selectinload(models.OrderPart.planned_material),
    )


def get_order(db, order_id):
    order = order_query(db).filter(models.Order.id == order_id).first()
    if order is None:
        raise HTTPException(status_code=404, detail="Nie znaleziono zlecenia")
    return order


def operator_accounts(db):
    return db.query(models.User).filter(models.User.role == "operator")


def operator_value(value, logins, previous=None):
    if value and value != previous and value not in logins:
        raise HTTPException(status_code=422, detail="Wybierz istniejące konto z rolą operatora")
    return value


def with_operator_names(db, orders):
    entities = list(orders)
    for order in orders:
        for part in order.parts:
            entities.append(part)
            entities.extend(part.steps)
    logins = {entity.operator for entity in entities if entity.operator}
    names = dict(db.query(models.User.username, models.User.full_name)
                 .filter(models.User.username.in_(logins)).all()) if logins else {}
    for entity in entities:
        entity.operator_display = names.get(entity.operator, entity.operator)
    return orders


def commit(db):
    try:
        reservations.synchronize(db)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail="Numer zlecenia lub nazwa użytkownika/operatora już istnieje") from exc
    except Exception:
        db.rollback()
        raise


def editable(order):
    if order.status in (OrderStatus.COMPLETED, OrderStatus.ARCHIVED):
        raise HTTPException(status_code=400, detail="Zakończone i zarchiwizowane zlecenia są tylko do odczytu")


def change_status(db, order, target, reason):
    if order.status == target:
        return
    now = datetime.utcnow()
    db.add(models.OrderStatusEvent(order=order, from_status=order.status,
                                  to_status=target, occurred_at=now, reason=reason))
    order.status = target
    order.status_changed_at = now
    if target == OrderStatus.COMPLETED:
        order.completed_at = now
    elif target != OrderStatus.ARCHIVED:
        order.completed_at = None
    if target not in (OrderStatus.QUALITY_CHECK, OrderStatus.COMPLETED, OrderStatus.ARCHIVED):
        order.is_approved = False


def has_missing_material(order):
    return any(part.material_missing for part in order.parts)


def ensure_material_available(db, order):
    reservations.ensure_order_ready(db, order)
    if has_missing_material(order):
        raise HTTPException(status_code=400, detail="Najpierw uzupełnij brakujący materiał przy wszystkich częściach")


def ensure_production_finished(order):
    """Validate actual production and its ledger without issuing stock implicitly.

    Call after ensure_material_available, under the inventory transaction lock,
    so consumption, reservations and the production records are freshly loaded.
    Actual consumption may be lower than the plan; only unused stock is released.
    """
    problems = []
    if not order.parts:
        problems.append("Zlecenie nie zawiera części.")
    for part in order.parts:
        unfinished = [step.step_name for step in part.steps if not step.is_completed]
        if not part.steps:
            problems.append(f"{part.part_name}: dodaj i wykonaj operacje.")
        elif unfinished:
            problems.append(f"{part.part_name}: niewykonane operacje: {', '.join(unfinished)}.")
        try:
            quantity = Decimal(str(part.material_quantity))
        except (InvalidOperation, TypeError, ValueError):
            quantity = Decimal("NaN")
        if not quantity.is_finite() or quantity <= 0:
            problems.append(f"{part.part_name}: zapisz zużycie materiału większe od zera podczas realizacji.")
        elif (not part.planned_material or part.material_unit != part.planned_unit
              or quantity != part.issued_quantity):
            problems.append(f"{part.part_name}: zużycie nie jest rozliczone z magazynem. "
                            "Wróć do realizacji i użyj „Zapisz zużycie”.")
    if problems:
        raise HTTPException(status_code=400, detail="Nie można zatwierdzić produkcji. " + " ".join(problems))


def duplicate_number(db, number, exclude=None):
    query = db.query(models.Order).filter(models.Order.order_number == number)
    if exclude is not None:
        query = query.filter(models.Order.id != exclude)
    if query.first() is not None:
        raise HTTPException(status_code=400, detail="Numer zlecenia już istnieje")


def write_step(step, payload, position, operator_logins):
    completion = {"is_completed", "completed_by", "completed_at"}
    for field in completion & payload.model_fields_set:
        previous = getattr(step, field)
        if field == "is_completed":
            previous = bool(previous)
        if getattr(payload, field) != previous:
            raise HTTPException(status_code=403, detail="Wykonanie operacji zapisuje się w rejestrze produkcji")
    values = payload.model_dump(exclude_unset=True, exclude=completion | {"id"})
    if "operator" in values:
        values["operator"] = operator_value(values["operator"], operator_logins, step.operator)
    for field, value in values.items():
        setattr(step, field, value)
    step.position = position


def created_parts(order, payload):
    return [{"id": part.id, "client_key": data.client_key,
             "steps": [{"id": step.id} for step in part.steps]}
            for part, data in zip(order.parts, payload.parts)]


def validate_step_material(part, step):
    if step.material_quantity is not None and not (step.material_used or part.material):
        raise HTTPException(status_code=422, detail="Podaj materiał przy części lub operacji z podaną ilością")


def create_order(db, payload, user=None):
    reservations.lock_inventory(db)
    duplicate_number(db, payload.order_number)
    operator_logins = {account.username for account in operator_accounts(db)}
    order = models.Order(order_number=payload.order_number, client_name=payload.client_name,
                         date_received=payload.date_received, date_deadline=payload.date_deadline,
                         operator=operator_value(payload.operator, operator_logins), status=OrderStatus.IN_QUEUE,
                         status_changed_at=datetime.utcnow())
    db.add(order)
    db.add(models.OrderStatusEvent(order=order, from_status=None, to_status=OrderStatus.IN_QUEUE,
                                  reason="Utworzenie zlecenia"))
    for index, data in enumerate(payload.parts):
        part = models.OrderPart(part_name=data.part_name, material=data.material,
                                operator=operator_value(data.operator, operator_logins), position=index,
                                material_quantity=data.material_quantity, material_unit=data.material_unit)
        order.parts.append(part)
        if part.material_quantity is not None:
            material_usage.require_part_operator(part, user.username if user else None)
        warehouse.apply_part_plan(db, part, data, user)
        for step_index, step_data in enumerate(data.steps):
            step = models.ProcessStep()
            write_step(step, step_data, step_index, operator_logins)
            validate_step_material(part, step)
            part.steps.append(step)
    commit(db)
    return order


def update_order(db, order, payload, user=None):
    reservations.lock_inventory(db)
    editable(order)
    if order.status == OrderStatus.QUALITY_CHECK:
        raise HTTPException(status_code=400, detail="Edycja planu jest dostępna po zwrocie zlecenia z kontroli jakości")
    if payload.expected_version is not None and payload.expected_version != order.edit_version:
        raise HTTPException(status_code=409, detail="Zlecenie zmieniło się od otwarcia formularza. Otwórz edycję ponownie.")
    duplicate_number(db, payload.order_number, exclude=order.id)
    if order.date_received and payload.date_deadline.date() < order.date_received.date():
        raise HTTPException(status_code=422, detail="Termin realizacji nie może być wcześniejszy niż data otrzymania")

    existing_parts = {part.id: part for part in order.parts}
    # Check ownership of every ID before changing any object.
    for data in payload.parts:
        if data.id is not None and data.id not in existing_parts:
            raise HTTPException(status_code=400, detail="Część nie należy do tego zlecenia")
        if data.id is not None and {"material_quantity", "material_unit"} & data.model_fields_set:
            material_usage.require_part_operator(existing_parts[data.id], user.username if user else None)
        step_ids = {step.id for step in existing_parts[data.id].steps} if data.id is not None else set()
        if any(step.id is not None and step.id not in step_ids for step in data.steps):
            raise HTTPException(status_code=400, detail="Operacja nie należy do wskazanej części")

    order.order_number = payload.order_number
    order.client_name = payload.client_name
    order.date_deadline = payload.date_deadline
    operator_logins = {account.username for account in operator_accounts(db)}
    order.operator = operator_value(payload.operator, operator_logins, order.operator)
    order.is_approved = False
    order.edit_version += 1
    removed_paths = []
    updated_parts = []
    usage_updates = []
    for position, data in enumerate(payload.parts):
        part = existing_parts.get(data.id)
        if part is None:
            part = models.OrderPart()
        part.part_name, part.material, part.operator, part.position = (
            data.part_name, data.material, operator_value(data.operator, operator_logins, part.operator), position)
        warehouse.apply_part_plan(db, part, data, user)
        if {"material_quantity", "material_unit"} & data.model_fields_set:
            auth.require_user(user)
            usage_updates.append((part, PartMaterialUsage(
                material_quantity=data.material_quantity, material_unit=data.material_unit)))
        if part.material_quantity is not None and not part.material:
            raise HTTPException(status_code=422, detail="Podaj materiał części z zapisaną ilością")
        existing_steps = {step.id: step for step in part.steps}
        updated_steps = []
        for step_position, step_data in enumerate(data.steps):
            step = existing_steps.get(step_data.id) or models.ProcessStep()
            write_step(step, step_data, step_position, operator_logins)
            validate_step_material(part, step)
            updated_steps.append(step)
        part.steps = updated_steps
        updated_parts.append(part)
    kept_ids = {part.id for part in updated_parts if part.id is not None}
    for old_part in order.parts:
        if old_part.id not in kept_ids:
            warehouse.detach_part_history(db, old_part.id)
            removed_paths.extend(pdf.file_path for pdf in old_part.pdfs)
    order.parts = updated_parts
    reservations.synchronize(db)
    for part, usage in usage_updates:
        material_usage.reconcile(db, part.id, usage, username=user.username)
    if not order.materials_ready:
        change_status(db, order, OrderStatus.IN_QUEUE, "Edycja zlecenia z brakującym materiałem")
    commit(db)
    return removed_paths
