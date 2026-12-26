from fastapi import APIRouter, status

from app.core.security import Principal, create_access_token
from app.dependencies import CurrentPrincipal, Session
from app.modules.auth import service
from app.modules.auth.schemas import LoginRequest, RegisterRequest, TokenResponse

router = APIRouter(prefix="/api/auth", tags=["auth"])


def _token(principal: Principal) -> TokenResponse:
    return TokenResponse(
        access_token=create_access_token(principal),
        role=principal.role,
        user_id=principal.user_id,
        actor_id=principal.actor_id,
    )


@router.post("/register", status_code=status.HTTP_201_CREATED)
async def register(body: RegisterRequest, session: Session) -> TokenResponse:
    return _token(await service.register(session, body))


@router.post("/login")
async def login(body: LoginRequest, session: Session) -> TokenResponse:
    return _token(await service.login(session, body.email, body.password))


@router.get("/me")
async def me(principal: CurrentPrincipal) -> dict[str, str]:
    return {
        "user_id": str(principal.user_id),
        "role": principal.role,
        "actor_id": str(principal.actor_id),
    }
