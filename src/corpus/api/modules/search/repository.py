"""Database queries behind search.

pg_search does the matching and ranking. `###` matches a phrase, tokenized by the
passage_bm25 index's tokenizer, and pdb.score() is each passage's BM25 score. A query
combines several `###` conditions with AND, OR and NOT, which pg_search evaluates in the
index as one boolean query. Sorting and paging by the score happen in the same SQL
statement. pdb.snippet_positions() says where the query's words are in each passage, so
the service can cite the match without splitting text into words itself.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date

from corpus_core.db import item, page, passage
from sqlalchemy import Boolean, ColumnElement, and_, func, not_, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

# Splits text into words as passage_bm25 does. The index sets no tokenizer, so it uses
# pg_search's default, unicode_words; change both together.
# One round trip for all of a request's phrases, returned in the order given.
_QUERY_TERMS = text(
    "SELECT CAST(t.query AS pdb.unicode_words)::text[]"
    " FROM unnest(CAST(:queries AS text[])) WITH ORDINALITY AS t(query, n)"
    " ORDER BY t.n"
)

Span = tuple[int, int]


@dataclass(frozen=True)
class PassageQuery:
    """Which passages to find: an AND of OR-groups of phrases, minus excluded phrases,
    within the filters.

    A passage matches when, for every group in `all_of`, it contains at least one of the
    group's phrases, and it contains none of `none_of`. A plain phrase is a group of one.
    """

    all_of: tuple[tuple[str, ...], ...]
    """At least one group, each with at least one phrase."""
    none_of: tuple[str, ...] = ()
    publications: tuple[str, ...] = ()
    """Collection ids to search; empty means every publication."""
    date_from: date | None = None
    """Earliest issue date, inclusive."""
    date_to: date | None = None
    """Latest issue date, inclusive."""

    @classmethod
    def phrase(cls, phrase: str) -> "PassageQuery":
        """A query for one phrase, with no filters."""
        return cls(all_of=((phrase,),))

    def positive_phrases(self) -> tuple[str, ...]:
        """Every phrase a matching passage can contain, in query order, once each."""
        return tuple(dict.fromkeys(p for group in self.all_of for p in group))


@dataclass(frozen=True)
class PassageMatch:
    """A passage that matches the query, with what its citation needs."""

    identifier: str
    title: str
    issue_date: date | None
    volume: str | None
    issue: str | None
    leaf: int
    """0-based position of the passage's page in the scan."""
    printed_page: str | None
    search_text: str
    """The passage's normalised text, as the index holds it."""
    score: float
    """BM25 relevance of the passage to the query; higher is more relevant."""
    word_spans: tuple[Span, ...]
    """Where the query's words occur in `search_text`, as (start, end) character offsets,
    in order. Every occurrence of every word of every phrase is included, not only those
    in a matching phrase."""
    collection: str = field(default="")
    """The publication's collection id."""


def _phrase(phrase: str) -> ColumnElement[bool]:
    """Passages containing `phrase`. The phrase is a bound parameter."""
    return passage.c.search_text.op("###", return_type=Boolean)(phrase)


def _matches(query: PassageQuery) -> ColumnElement[bool]:
    conditions: list[ColumnElement[bool]] = [
        or_(*(_phrase(p) for p in group)) if len(group) > 1 else _phrase(group[0])
        for group in query.all_of
    ]
    conditions += [not_(_phrase(p)) for p in query.none_of]
    if query.publications:
        conditions.append(passage.c.collection.in_(query.publications))
    if query.date_from is not None:
        conditions.append(passage.c.issue_date >= query.date_from)
    if query.date_to is not None:
        conditions.append(passage.c.issue_date <= query.date_to)
    return and_(*conditions)


def _char_spans(
    text: str, byte_spans: Sequence[Sequence[int]] | None
) -> tuple[Span, ...]:
    """pg_search reports positions as UTF-8 byte offsets; Python indexes by character."""
    if not byte_spans:
        return ()
    if text.isascii():
        return tuple((start, end) for start, end in byte_spans)
    encoded = text.encode()

    def chars(offset: int) -> int:
        # Offsets fall between characters; "ignore" keeps a stray one from failing a search.
        return len(encoded[:offset].decode(errors="ignore"))

    return tuple((chars(start), chars(end)) for start, end in byte_spans)


class SearchRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def query_terms(self, queries: Sequence[str]) -> list[list[str]]:
        """The words of each of `queries`, lower-cased, as the search index splits text
        into words, in the order given."""
        if not queries:
            return []
        rows = await self._session.scalars(_QUERY_TERMS, {"queries": list(queries)})
        return [list(terms or []) for terms in rows]

    async def count_passages(self, query: PassageQuery) -> int:
        """How many passages match the query."""
        statement = select(func.count()).select_from(passage).where(_matches(query))
        return await self._session.scalar(statement) or 0

    async def find_passages(
        self, query: PassageQuery, limit: int, offset: int
    ) -> list[PassageMatch]:
        """The passages matching the query, highest BM25 score first, `limit` of them
        from `offset`. Ties are broken by passage id, so paging is stable."""
        score = func.pdb.score(passage.c.id).label("score")

        # Alternative implementation idea:
        # Rewrite this query to use top-K subquery to narrow down the
        # the result set with the `where` filter before joining on other tables.
        # This would ensure that postgres doesn't join every matching row before applying
        # the `limit` on the number of rows to return. Becomes useful when the dataset is
        # larger.
        # (Explore caveats and justify upside before implementing.)
        statement = (
            select(
                passage.c.identifier,
                passage.c.collection,
                item.c.title,
                item.c.issue_date,
                item.c.volume,
                item.c.issue,
                passage.c.leaf,
                page.c.printed_page,
                passage.c.search_text,
                score,
                func.pdb.snippet_positions(passage.c.search_text).label("positions"),
            )
            .join(item, item.c.identifier == passage.c.identifier)
            .join(
                page,
                (page.c.identifier == passage.c.identifier)
                & (page.c.leaf == passage.c.leaf),
            )
            .where(_matches(query))
            .order_by(score.desc(), passage.c.id)
            .limit(limit)
            .offset(offset)
        )
        rows = (await self._session.execute(statement)).mappings()
        return [
            PassageMatch(
                identifier=row["identifier"],
                title=row["title"],
                issue_date=row["issue_date"],
                volume=row["volume"],
                issue=row["issue"],
                leaf=row["leaf"],
                printed_page=row["printed_page"],
                search_text=row["search_text"],
                score=float(row["score"]),
                word_spans=_char_spans(row["search_text"], row["positions"]),
                collection=row["collection"],
            )
            for row in rows
        ]
