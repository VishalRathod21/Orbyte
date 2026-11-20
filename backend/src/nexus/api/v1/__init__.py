"""Versioned public API. Module routers are mounted here from M1 onward (composition only)."""

from fastapi import APIRouter

router = APIRouter(prefix="/v1")
