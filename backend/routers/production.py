from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from backend import auth, database, material_usage, models, order_service as service, reservations
from backend.models import OrderStatus
from backend.schemas import PartMaterialUsage, StepCompletion, StepProductionRecord

router = APIRouter(dependencies=[Depends(auth.require_user)])


def get_step(db, step_id):
    # Serialize completion/undo with quality approval and order closure before
    # reading their status, not only when committing an already stale edit.
    reservations.lock_inventory(db)
    step = db.get(models.ProcessStep, step_id)
    if step is None:
        raise HTTPException(status_code=404, detail="Nie znaleziono operacji")
    return step


def require_assigned_operator(step, user):
    auth.require_operator(user)
    part = step.owner_part
    assigned = step.operator or part.operator or part.owner.operator
    if assigned and assigned != user.username:
        raise HTTPException(status_code=403, detail="Tę operację może zmienić przypisany operator")


def set_completion(db, step, completed, user):
    order = step.owner_part.owner
    if order.status == OrderStatus.QUALITY_CHECK and not completed:
        auth.require_quality(user)
    else:
        require_assigned_operator(step, user)
    service.editable(order)
    if completed:
        service.ensure_material_available(db, order)
        if order.status != OrderStatus.IN_PROGRESS:
            raise HTTPException(status_code=400, detail="Wykonanie operacji zapisuje się podczas realizacji zlecenia")
    if step.is_completed == completed:
        return
    step.is_completed = completed
    order.is_approved = False
    if completed:
        step.completed_at = datetime.utcnow()
        step.completed_by = user.full_name
    else:
        # Correcting completion does not erase material consumption or production notes.
        step.completed_at = None
        step.completed_by = None
        if order.status == OrderStatus.QUALITY_CHECK:
            target = OrderStatus.IN_QUEUE if service.has_missing_material(order) else OrderStatus.IN_PROGRESS
            service.change_status(db, order, target, f"Cofnięcie wykonania operacji {step.id}: {step.step_name}")
            order.needs_correction = True


def completion_response(step):
    order = step.owner_part.owner
    return {"is_completed": step.is_completed, "completed_at": step.completed_at,
            "completed_by": step.completed_by, "order_status": order.status.value,
            "is_approved": order.is_approved}


@router.put("/parts/{part_id}/material-usage", tags=["Dane produkcyjne"], dependencies=[Depends(auth.require_operator)])
def part_material_usage(part_id: int, usage: PartMaterialUsage, db: Session = Depends(database.get_db),
                        user=Depends(auth.require_operator)):
    try:
        part = material_usage.reconcile(db, part_id, usage, username=user.username)
        service.commit(db)
        return {"message": "Zapisano zużycie i rozliczono magazyn", "part_id": part.id,
                "material_quantity": part.material_quantity, "material_unit": part.material_unit,
                "material_usage_version": part.material_usage_version, "issued_quantity": part.issued_quantity,
                "reserved_quantity": part.reserved_quantity}
    except Exception:
        db.rollback()
        raise


@router.put("/steps/{step_id}/completion", tags=["Dane produkcyjne"])
def update_completion(step_id: int, payload: StepCompletion, db: Session = Depends(database.get_db), user=Depends(auth.require_user)):
    step = get_step(db, step_id)
    set_completion(db, step, payload.is_completed, user)
    service.commit(db)
    return completion_response(step)


@router.put("/steps/{step_id}/production-record", tags=["Dane produkcyjne"], dependencies=[Depends(auth.require_operator)])
def production_record(step_id: int, record: StepProductionRecord, db: Session = Depends(database.get_db),
                      user=Depends(auth.require_operator)):
    step = get_step(db, step_id)
    require_assigned_operator(step, user)
    order = step.owner_part.owner
    service.ensure_material_available(db, order)
    if order.status != OrderStatus.IN_PROGRESS:
        raise HTTPException(status_code=400, detail="Wykonanie operacji zapisuje się podczas realizacji zlecenia")
    values = record.model_dump()
    values["completed_by"] = user.full_name if record.is_completed else None
    if record.material_quantity is not None and not (record.material_used or step.owner_part.material):
        raise HTTPException(status_code=422, detail="Podaj materiał przy części lub we wpisie produkcyjnym")
    for field, value in values.items():
        setattr(step, field, value)
    if step.is_completed:
        step.completed_at = step.completed_at or datetime.utcnow()
    else:
        step.completed_at = None
        step.completed_by = None
    service.commit(db)
    return {"id": step.id, **values, "completed_at": step.completed_at, "completed_by": step.completed_by}


@router.put("/steps/{step_id}/toggle", tags=["Dane produkcyjne"])
def toggle_step(step_id: int, db: Session = Depends(database.get_db), user=Depends(auth.require_user)):
    step = get_step(db, step_id)
    set_completion(db, step, not step.is_completed, user)
    service.commit(db)
    return completion_response(step)


@router.get("/operators/", tags=["Operatorzy"])
def get_operators(db: Session = Depends(database.get_db)):
    return [{"id": user.id, "name": user.full_name, "username": user.username}
            for user in service.operator_accounts(db).order_by(models.User.full_name, models.User.username)]
