from fastapi import APIRouter

from app.api.v1.endpoints import (
    admin,
    auth,
    explore,
    features,
    jobs,
    publications,
    reconciliation,
    references,
    reports,
    tiles,
    uploads,
)

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(admin.router)
api_router.include_router(uploads.router)
api_router.include_router(jobs.router)
api_router.include_router(features.router)
api_router.include_router(publications.router)
api_router.include_router(references.router)
api_router.include_router(reconciliation.router)
api_router.include_router(reports.router)
api_router.include_router(explore.router)
api_router.include_router(tiles.router)
