"""Compose the HRMS and public routers after their dependencies are defined."""
from fastapi import APIRouter, Depends, Response

from . import (api, careers, channels, events, files, intake, joining, offers, operations,
               pipeline, prejoin, reports, settings, vacancies)

def private_response(response: Response):
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(dependencies=[Depends(private_response)])
for module in (channels, files, intake, joining, offers, operations, pipeline, prejoin, reports, settings, vacancies):
    api.company.include_router(module.router)
api.router.include_router(api.company)
router.include_router(api.router)
router.include_router(careers.public)
router.include_router(prejoin.public)
router.include_router(events.public)
