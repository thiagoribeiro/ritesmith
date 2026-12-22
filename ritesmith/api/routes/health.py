from datetime import UTC, datetime

from fastapi import APIRouter
from pydantic import BaseModel

router = APIRouter(tags=["Health"])


class HealthResponse(BaseModel):
    status: str
    version: str
    time: str
    # "lunardyson <version>": the only script runtime; "unavailable" if not installed.
    script_runtime: str


def _script_runtime() -> str:
    try:
        import lunardyson
    except Exception:
        return "unavailable"
    return f"lunardyson {lunardyson.version()}"


@router.get("/health", response_model=HealthResponse)
async def health_check() -> HealthResponse:
    return HealthResponse(
        status="ok",
        version="0.2.1",
        time=datetime.now(UTC).isoformat(),
        script_runtime=_script_runtime(),
    )
