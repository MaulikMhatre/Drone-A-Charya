from typing import List
from uuid import UUID

from fastapi import APIRouter, Depends

from app.core.security import (
    AuthenticatedUser,
    ensure_part_access,
    get_current_user,
    require_publisher,
)
from app.schemas.publication import (
    CreatePublicationRequest,
    PublicPublicationVersionResponse,
    PublicationVersionResponse,
    RollbackPublicationRequest,
)
from app.services.publication_service import PublicationService

router = APIRouter(prefix="/publications", tags=["publications"])


def get_publication_service() -> PublicationService:
    return PublicationService()


# --- Public read-only endpoints (strictly non-PII) ---

@router.get("/public/{part_id}", response_model=PublicPublicationVersionResponse)
def get_public_current_publication(
    part_id: str,
    service: PublicationService = Depends(get_publication_service),
) -> PublicPublicationVersionResponse:
    return service.get_current_public_publication(part_id)


@router.get("/public/{part_id}/versions", response_model=List[PublicPublicationVersionResponse])
def list_public_publication_versions(
    part_id: str,
    service: PublicationService = Depends(get_publication_service),
) -> List[PublicPublicationVersionResponse]:
    return service.list_public_publications(part_id)


# --- Privileged publication management endpoints (server-verified identity + scope) ---

@router.post("/{part_id}", response_model=PublicationVersionResponse)
def create_publication(
    part_id: str,
    payload: CreatePublicationRequest,
    user: AuthenticatedUser = Depends(require_publisher),
    service: PublicationService = Depends(get_publication_service),
) -> PublicationVersionResponse:
    ensure_part_access(user, part_id)
    return service.create_publication(part_id, payload, user)


@router.get("/{part_id}", response_model=List[PublicationVersionResponse])
def list_part_publications(
    part_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    service: PublicationService = Depends(get_publication_service),
) -> List[PublicationVersionResponse]:
    ensure_part_access(user, part_id)
    return service.list_publications(part_id)


@router.post("/{part_id}/rollback", response_model=PublicationVersionResponse)
def rollback_part_publication(
    part_id: str,
    payload: RollbackPublicationRequest,
    user: AuthenticatedUser = Depends(require_publisher),
    service: PublicationService = Depends(get_publication_service),
) -> PublicationVersionResponse:
    ensure_part_access(user, part_id)
    return service.rollback_publication(part_id, payload, user)


@router.post("/jobs/{publication_id}/retry", response_model=PublicationVersionResponse)
def retry_failed_publication(
    publication_id: UUID,
    user: AuthenticatedUser = Depends(require_publisher),
    service: PublicationService = Depends(get_publication_service),
) -> PublicationVersionResponse:
    pub = service.get_publication(publication_id)
    ensure_part_access(user, pub.part_id)
    return service.retry_publication(publication_id, user)
