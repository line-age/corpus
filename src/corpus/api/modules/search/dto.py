"""Request and response models for the search API."""

import datetime
from typing import Annotated, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)


def _no_nul(value: str) -> str:
    # Postgres text cannot hold NUL, so a query containing one could never match.
    if "\x00" in value:
        raise ValueError("must not contain NUL characters")
    return value


SearchText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=2, max_length=200),
    AfterValidator(_no_nul),
]


class SearchParams(BaseModel):
    """Query parameters of GET /api/v1/search."""

    q: SearchText = Field(description="Words or phrase to find, such as a place name.")
    limit: int = Field(default=20, ge=1, le=100, description="Most results to return.")
    offset: int = Field(default=0, ge=0, description="Results to skip, for paging.")


# The JSON body of POST /api/v1/search: a small subset of Elasticsearch's bool query.
# Unknown keys are rejected, so a typo or an unsupported feature (such as deeper nesting)
# fails with a 422 instead of being ignored.


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Phrase(_Strict):
    """An exact phrase: its words in order, whole words, case ignored."""

    phrase: SearchText = Field(examples=["Kansas Pipe Line"])


class ShouldOnly(_Strict):
    should: list[Phrase] = Field(min_length=1, max_length=20)
    """At least one of these phrases."""


class PhraseGroup(_Strict):
    """A group inside `must` that matches when any one of its phrases does."""

    bool: ShouldOnly


class DateRange(_Strict):
    gte: datetime.date | None = None
    """Earliest issue date, inclusive."""
    lte: datetime.date | None = None
    """Latest issue date, inclusive."""

    @model_validator(mode="after")
    def _check(self) -> Self:
        if self.gte is None and self.lte is None:
            raise ValueError("date needs gte, lte or both")
        if self.gte is not None and self.lte is not None and self.gte > self.lte:
            raise ValueError("date gte must not be after lte")
        return self


class Filters(_Strict):
    """Narrow the results without changing their scores. Each filter is optional."""

    publication: (
        list[Annotated[str, StringConstraints(min_length=1, max_length=255)]] | None
    ) = Field(
        default=None, min_length=1, max_length=50, examples=[["pub_oil-gas-journal"]]
    )
    """Only these publications (collection ids); any of them."""
    date: DateRange | None = None


MAX_PHRASES = 50
"""The most phrases one request may hold, counting every must, should and must_not."""


class BoolQuery(_Strict):
    """(every `must` clause) AND (at least one `should` phrase, if any) AND NOT (any
    `must_not` phrase), within `filter`. `should` always means "at least one matches",
    also next to `must`; unlike Elasticsearch, it never only adds to the score."""

    must: list[Phrase | PhraseGroup] = Field(default_factory=list, max_length=20)
    should: list[Phrase] = Field(default_factory=list, max_length=20)
    must_not: list[Phrase] = Field(default_factory=list, max_length=20)
    filter: Filters | None = None

    @model_validator(mode="after")
    def _check(self) -> Self:
        if not self.must and not self.should:
            raise ValueError("query needs at least one must or should phrase")
        count = len(self.should) + len(self.must_not)
        for clause in self.must:
            count += 1 if isinstance(clause, Phrase) else len(clause.bool.should)
        if count > MAX_PHRASES:
            raise ValueError(f"query has {count} phrases; the limit is {MAX_PHRASES}")
        return self


class Query(_Strict):
    bool: BoolQuery


class SearchRequest(_Strict):
    """Body of POST /api/v1/search."""

    model_config = ConfigDict(
        extra="forbid",
        populate_by_name=True,
        json_schema_extra={
            "examples": [
                {
                    "query": {
                        "bool": {
                            "must": [
                                {
                                    "bool": {
                                        "should": [
                                            {"phrase": "Kansas Pipe Line"},
                                            {"phrase": "Kansas Pipe Line & Gas Co."},
                                        ]
                                    }
                                },
                                {"phrase": "McPherson"},
                            ],
                            "must_not": [{"phrase": "Kansas City"}],
                            "filter": {
                                "publication": ["pub_oil-gas-journal"],
                                "date": {"gte": "1929-01-01", "lte": "1931-12-31"},
                            },
                        }
                    },
                    "from": 0,
                    "size": 10,
                }
            ]
        },
    )

    query: Query
    from_: int = Field(default=0, ge=0, alias="from", description="Results to skip.")
    size: int = Field(default=20, ge=1, le=100, description="Most results to return.")


class DocumentCitation(BaseModel):
    """The publication a result comes from."""

    identifier: str
    title: str
    publication_date: datetime.date | None
    volume: str | None
    issue: str | None
    source_url: str


class PageCitation(BaseModel):
    """The scanned page a result comes from."""

    leaf_number: int
    """0-based position of the page in the scan."""
    page_number: str | None
    """The page number printed on the page, when known."""
    url: str
    """Link to this page of the scan."""


class Snippet(BaseModel):
    """One occurrence of a phrase in a passage, with the statement that contains it."""

    phrase: str
    """The query phrase this occurrence matches, as it was given in the query."""
    text: str
    """The statement containing the match, whitespace collapsed; "..." marks a cut."""
    match_start: int
    """Offset in `text` where the matched text starts."""
    match_end: int
    """Offset in `text` just past the matched text."""


class SearchHit(BaseModel):
    """One passage containing the query, with a snippet for each occurrence of it."""

    document: DocumentCitation
    page: PageCitation
    snippets: list[Snippet]
    """One per occurrence of the query in the passage, in the order they occur. Two
    occurrences in one statement give two snippets with the same `text`."""
    score: float
    """Relevance of the passage to the query (BM25); higher is more relevant. Results are
    ordered by it, highest first."""


class QueryResponse(BaseModel):
    """Response of POST /api/v1/search."""

    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    total: int
    """Every passage matching the query, not only those in `results`."""
    from_: int = Field(alias="from")
    size: int
    results: list[SearchHit]


class SearchResponse(BaseModel):
    query: str
    total: int
    """Every passage containing the query, not only those in `results`."""
    limit: int
    offset: int
    results: list[SearchHit]
