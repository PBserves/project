from fastapi import APIRouter

from .customer_api import router as customer_router
from .imports import handle_import
from .imports import router as import_router
from .query import segment_customer_ids, segment_predicate
from .segments import router as segment_router
from .templates import get_template_version, render_template, template_variables
from .templates import router as template_router

router = APIRouter()
router.include_router(customer_router)
router.include_router(segment_router)
router.include_router(template_router)
router.include_router(import_router)

__all__ = [
    "get_template_version",
    "handle_import",
    "render_template",
    "router",
    "segment_customer_ids",
    "segment_predicate",
    "template_variables",
]
