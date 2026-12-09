"""Search endpoints, mounted under /api/v1/search."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from corpus.api.modules.search.dto import (
    QueryResponse,
    SearchParams,
    SearchRequest,
    SearchResponse,
)
from corpus.api.modules.search.repository import SearchRepository
from corpus.api.modules.search.service import SearchService
from corpus.config import get_settings
from corpus.db import get_session

router = APIRouter(prefix="/search", tags=["search"])


def get_search_service(
    session: Annotated[AsyncSession, Depends(get_session)],
) -> SearchService:
    return SearchService(
        SearchRepository(session),
        archive_org_base_url=get_settings().archive_org_base_url,
    )


@router.get("")
async def search(
    params: Annotated[SearchParams, Query()],
    service: Annotated[SearchService, Depends(get_search_service)],
) -> SearchResponse:
    """Find the passages of OCR text that contain a word or phrase, each with a citation:
    the publication, the page and a link to it, and the statement that contains it.

    Results are ordered by relevance (BM25), highest `score` first."""
    return await service.search(params.q, limit=params.limit, offset=params.offset)


@router.post("")
async def search_query(
    request: SearchRequest,
    service: Annotated[SearchService, Depends(get_search_service)],
) -> QueryResponse:
    """Find the passages that match a combination of phrases, within optional filters.

    `must` phrases must all appear, at least one `should` phrase must appear, and no
    `must_not` phrase may appear; a `must` entry can also be a group of `should` phrases
    (an OR inside the AND). `filter` narrows by publication and by issue date. Each result
    cites the passage's publication and page, with a snippet for every occurrence of every
    phrase it contains, and results are ordered by relevance (BM25), highest first."""
    return await service.query(request)
