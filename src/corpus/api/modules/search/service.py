"""Search logic: cites each passage that pg_search finds for a query.

pg_search does the matching and ranking in the database (see the repository). It finds
the passages that contain the query as a phrase and ranks them by BM25: a passage scores
higher the more often the query's words occur in it, with diminishing returns, the rarer
those words are across the corpus, and the shorter the passage is. This module only turns
each passage into a citation with a snippet for each occurrence of the phrase.

- One result per passage. Passages overlap by 50 words, so a phrase in an overlap can be
  cited twice, once from each passage.
- Snippets are cut from the passage's normalised text (whitespace collapsed, words
  hyphenated across a line break rejoined), which is the text the index matched.
- Where the phrase is comes from pg_search too: the query's words as the index splits
  them, and where each of them occurs in the passage. This module only picks out the
  places those words occur together, in order.
- A query is one phrase (GET) or several combined with AND, OR and NOT (POST). Each
  snippet names the phrase it matched, so a caller can see why a passage matched.
- A phrase with no words (only punctuation) can match nothing: it is dropped from an OR
  group and from the excluded phrases, and a group left with no phrase matches nothing.
- A statement ends at ".", "!" or "?" followed by whitespace. Abbreviations such as "Co."
  end it early; SNIPPET_CONTEXT keeps long ones bounded.
"""

import re
from collections.abc import Sequence
from dataclasses import replace
from itertools import pairwise

from corpus.api.modules.search.dto import (
    DocumentCitation,
    PageCitation,
    Phrase,
    QueryResponse,
    SearchHit,
    SearchRequest,
    SearchResponse,
    Snippet,
)
from corpus.api.modules.search.repository import (
    PassageMatch,
    PassageQuery,
    SearchRepository,
    Span,
)
from corpus.lib.logger import logger

SNIPPET_CONTEXT = 200
"""Most characters of context kept on each side of a match."""
ELLIPSIS = "..."

_WORD_CHARACTER = re.compile(r"\w")

_CLOSERS = re.escape("\"')]’”")
# The end of a statement before a match, through the whitespace that follows it.
_STATEMENT_BREAK = re.compile(rf"[.!?][{_CLOSERS}]*\s+|\n[ \t]*\n\s*")
# The end of a statement after a match: its punctuation, or the start of a blank line.
_STATEMENT_END = re.compile(rf"(?P<stop>[.!?][{_CLOSERS}]*)(?=\s|\Z)|\n[ \t]*\n")
_WHITESPACE = re.compile(r"\s+")


def find_phrases(
    text: str, word_spans: Sequence[Span], terms: Sequence[str]
) -> list[Span]:
    """Every place `terms` occur in `text` one after another, as (start, end) offsets into
    `text`, in order.

    `word_spans` are where pg_search found the query's words in `text`, in order. It marks
    every occurrence of every word, so an occurrence of the phrase is a run of spans that
    spells `terms` in order with no other word between them. Punctuation between them is
    ignored, as pg_search ignores it. Occurrences don't overlap: after one is found, the
    search resumes past it.
    """
    size = len(terms)
    found: list[Span] = []
    if not size:
        return found
    i = 0
    while i <= len(word_spans) - size:
        run = word_spans[i : i + size]
        spells_terms = all(
            text[start:end].lower() == term
            for (start, end), term in zip(run, terms, strict=True)
        )
        adjacent = not any(
            _WORD_CHARACTER.search(text, previous_end, next_start)
            for (_, previous_end), (next_start, _) in pairwise(run)
        )
        if spells_terms and adjacent:
            found.append((run[0][0], run[-1][1]))
            i += size
        else:
            i += 1
    return found


def snippet(text: str, start: int, end: int) -> tuple[str, int, int]:
    """The statement around text[start:end], and where that match lies within it."""
    # Back to the end of the previous statement, or a word boundary within reach.
    lo = max(0, start - SNIPPET_CONTEXT)
    head_cut = False
    previous = None
    for previous in _STATEMENT_BREAK.finditer(text, lo, start):
        pass
    if previous is not None:
        lo = previous.end()
    elif lo > 0:
        head_cut = True
        while lo < start and not text[lo - 1].isspace():
            lo += 1

    # Forward through the end of this statement, or to a word boundary within reach.
    tail_cut = False
    stop = _STATEMENT_END.search(text, end)
    if stop is not None and stop.end() - end <= SNIPPET_CONTEXT:
        hi = stop.end("stop") if stop.group("stop") else stop.start()
    elif len(text) - end <= SNIPPET_CONTEXT:
        hi = len(text)
    else:
        tail_cut = True
        hi = end + SNIPPET_CONTEXT
        while hi > end and not text[hi].isspace():
            hi -= 1
        if hi == end:  # no whitespace within reach; cut mid-word
            hi = end + SNIPPET_CONTEXT

    before = _WHITESPACE.sub(" ", text[lo:start]).lstrip()
    match = _WHITESPACE.sub(" ", text[start:end])
    after = _WHITESPACE.sub(" ", text[end:hi]).rstrip()
    lead = ELLIPSIS if head_cut else ""
    trail = ELLIPSIS if tail_cut else ""
    match_start = len(lead) + len(before)
    return f"{lead}{before}{match}{after}{trail}", match_start, match_start + len(match)


class SearchService:
    def __init__(
        self, repository: SearchRepository, *, archive_org_base_url: str
    ) -> None:
        self._repository = repository
        self._archive_org_base_url = archive_org_base_url.rstrip("/")

    async def search(self, query: str, limit: int, offset: int) -> SearchResponse:
        """The passages containing `query` as a phrase, most relevant first, `limit` of them
        from `offset`, each cited with a snippet around every occurrence of the phrase."""
        total, hits = await self.find(PassageQuery.phrase(query), limit, offset)
        return SearchResponse(
            query=query, total=total, limit=limit, offset=offset, results=hits
        )

    async def query(self, request: SearchRequest) -> QueryResponse:
        """The passages matching a POST /api/v1/search body, most relevant first."""
        total, hits = await self.find(
            passage_query(request), request.size, request.from_
        )
        return QueryResponse(
            total=total, from_=request.from_, size=request.size, results=hits
        )

    async def find(
        self, query: PassageQuery, limit: int, offset: int
    ) -> tuple[int, list[SearchHit]]:
        """How many passages match `query`, and `limit` of them from `offset`, cited."""
        phrases = tuple(dict.fromkeys((*query.positive_phrases(), *query.none_of)))
        terms = dict(
            zip(phrases, await self._repository.query_terms(phrases), strict=True)
        )
        groups = tuple(tuple(p for p in group if terms[p]) for group in query.all_of)
        # A group with no phrase that has words can match nothing, so neither can the
        # query: skip the count and the search.
        if not all(groups):
            return 0, []
        query = replace(
            query, all_of=groups, none_of=tuple(p for p in query.none_of if terms[p])
        )
        total = await self._repository.count_passages(query)
        matches: list[PassageMatch] = []
        if offset < total:
            matches = await self._repository.find_passages(query, limit, offset)
        phrases = [(p, terms[p]) for p in query.positive_phrases()]
        return total, [self._hit(match, phrases) for match in matches]

    def _hit(
        self, match: PassageMatch, phrases: Sequence[tuple[str, Sequence[str]]]
    ) -> SearchHit:
        found = sorted(
            (start, end, phrase)
            for phrase, terms in phrases
            for start, end in find_phrases(match.search_text, match.word_spans, terms)
        )
        if not found:
            # The index matched the passage, but its word positions don't spell any of
            # the phrases. Cite the start of the passage rather than drop the result.
            logger.warning(
                "search match not located in passage",
                extra={"identifier": match.identifier, "leaf": match.leaf},
            )
            found = [(0, 0, phrases[0][0])]
        snippets = []
        for start, end, phrase in found:
            text, match_start, match_end = snippet(match.search_text, start, end)
            snippets.append(
                Snippet(
                    phrase=phrase,
                    text=text,
                    match_start=match_start,
                    match_end=match_end,
                )
            )
        source_url = f"{self._archive_org_base_url}/details/{match.identifier}"
        return SearchHit(
            document=DocumentCitation(
                identifier=match.identifier,
                title=match.title,
                publication_date=match.issue_date,
                volume=match.volume,
                issue=match.issue,
                source_url=source_url,
            ),
            page=PageCitation(
                leaf_number=match.leaf,
                page_number=match.printed_page,
                url=f"{source_url}/page/n{match.leaf}",
            ),
            snippets=snippets,
            score=round(match.score, 4),
        )


def passage_query(request: SearchRequest) -> PassageQuery:
    """The PassageQuery for a POST /api/v1/search body.

    Each `must` phrase is a group of one and each `must` bool is a group of its `should`
    phrases; a top-level `should` is one more group, since `should` always means "at
    least one matches".
    """
    bool_query = request.query.bool
    groups: list[tuple[str, ...]] = []
    for clause in bool_query.must:
        if isinstance(clause, Phrase):
            groups.append((clause.phrase,))
        else:
            groups.append(tuple(p.phrase for p in clause.bool.should))
    if bool_query.should:
        groups.append(tuple(p.phrase for p in bool_query.should))
    filters = bool_query.filter
    dates = filters.date if filters else None
    return PassageQuery(
        all_of=tuple(tuple(dict.fromkeys(group)) for group in groups),
        none_of=tuple(dict.fromkeys(p.phrase for p in bool_query.must_not)),
        publications=tuple(filters.publication or ()) if filters else (),
        date_from=dates.gte if dates else None,
        date_to=dates.lte if dates else None,
    )
