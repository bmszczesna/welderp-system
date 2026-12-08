from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from sqlalchemy import select
from pydantic import ValidationError
from sqlalchemy.orm import Session

from backend import auth, database, models, order_service as service
from backend.schemas import LoginRequest, RegisterRequest, UserRoleUpdate

router = APIRouter()


def credentials(payload, schema, **legacy):
    if payload is not None:
        return payload
    # Keep old query clients working; the UI uses JSON so passwords do not enter URLs.
    try:
        return schema(**legacy)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail="Uzupełnij poprawnie login, hasło i wymagane dane konta") from exc


@router.post("/register/", status_code=201, tags=["Konta"])
def register_user(payload: RegisterRequest | None = Body(default=None), username: str | None = None,
                  password: str | None = None, full_name: str | None = None,
                  db: Session = Depends(database.get_db)):
    data = credentials(payload, RegisterRequest, username=username, password=password, full_name=full_name)
    auth.lock_registration(db)
    if db.query(models.User).filter(models.User.username == data.username).first():
        raise HTTPException(status_code=400, detail="Użytkownik już istnieje")
    is_first_account = db.query(models.User.id).first() is None
    user = models.User(username=data.username, full_name=data.full_name,
                       hashed_password=models.pwd_context.hash(data.password),
                       role="manager" if is_first_account else "operator",
                       quality_role_requested=not is_first_account and data.role == "quality")
    db.add(user)
    service.commit(db)
    if user.quality_role_requested:
        return {"message": "Konto operatora jest aktywne. Prośba o rolę kontroli jakości czeka na decyzję kierownika."}
    if is_first_account:
        return {"message": "Pierwsze konto w systemie otrzymało rolę kierownika."}
    return {"message": "Użytkownik zarejestrowany"}


@router.post("/login/", tags=["Konta"])
def login_user(response: Response, request: Request, payload: LoginRequest | None = Body(default=None),
               username: str | None = None, password: str | None = None,
               db: Session = Depends(database.get_db)):
    data = credentials(payload, LoginRequest, username=username, password=password)
    user = db.query(models.User).filter(models.User.username == data.username).first()
    if user is None or not models.pwd_context.verify(data.password, user.hashed_password):
        raise HTTPException(status_code=401, detail="Nieprawidłowy login lub hasło")
    auth.start_session(db, user, response, request)
    return {"message": "Zalogowano pomyślnie", "user": auth.public_user(user)}


@router.post("/logout/", tags=["Konta"])
def logout(response: Response, request: Request, db: Session = Depends(database.get_db)):
    token = request.cookies.get(auth.COOKIE)
    if token:
        db.query(models.UserSession).filter(models.UserSession.token_hash == auth.token_hash(token)).delete()
        db.commit()
    response.delete_cookie(auth.COOKIE)
    response.delete_cookie("logged_in")
    return {"message": "Wylogowano"}


@router.get("/auth/me", tags=["Konta"])
def current_user(user=Depends(auth.require_user)):
    return auth.public_user(user)


@router.get("/auth/staff", tags=["Konta"], dependencies=[Depends(auth.require_manager)])
def list_staff(db: Session = Depends(database.get_db)):
    users = db.scalars(select(models.User).where(models.User.role != "manager")
                       .order_by(models.User.quality_role_requested.desc(), models.User.username))
    return [{**auth.public_user(user), "quality_role_requested": user.quality_role_requested} for user in users]


@router.put("/auth/staff/{user_id}/role", tags=["Konta"], dependencies=[Depends(auth.require_manager)])
def update_staff_role(user_id: int, payload: UserRoleUpdate, db: Session = Depends(database.get_db)):
    user = db.get(models.User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="Nie znaleziono konta")
    if user.role == "manager":
        raise HTTPException(status_code=403, detail="Roli kierownika nie można zmienić w tym panelu")
    user.role = payload.role
    user.quality_role_requested = False
    db.commit()
    return auth.public_user(user)


@router.get("/metadata/material-catalog", tags=["Zlecenia"])
def material_catalog(db: Session = Depends(database.get_db), user=Depends(auth.require_user)):
    return [{"id": material.id, "name": material.name, "unit": material.unit,
             "available_quantity": material.available_quantity}
            for material in db.scalars(select(models.WarehouseMaterial).order_by(models.WarehouseMaterial.name_key))]
