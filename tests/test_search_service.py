"""SearchService against a mocked repository: citations, snippets and paging.

Matching, ranking and splitting text into words happen in pg_search; test_search.py
covers them against the database. Here the mock stands in for it: query_terms() splits
the query on non-word characters, and each match carries the positions pg_search would
report, every occurrence of every query word.
"""

import asyncio
import logging
import re
from collections.abc import Sequence
from datetime import date
from unittest.mock import create_autospec

import pytest

from corpus.api.modules.search.dto import SearchRequest
from corpus.api.modules.search.repository import (
    PassageMatch,
    PassageQuery,
    SearchRepository,
)
from corpus.api.modules.search.service import (
    SNIPPET_CONTEXT,
    SearchService,
    find_phrases,
    passage_query,
    snippet,
)

BASE_URL = "https://archive.example"


def word_spans(text: str, words: Sequence[str]) -> tuple[tuple[int, int], ...]:
    """Where each of `words` occurs in `text`, ignoring case, as pg_search reports it."""
    spans = (
        match.span()
        for word in {w.lower() for w in words}
        for match in re.finditer(
            rf"(?<!\w){re.escape(word)}(?!\w)", text, re.IGNORECASE
        )
    )
    return tuple(sorted(spans))


def make_match(
    text: str,
    words: Sequence[str] = ("martin", "county"),
    leaf: int = 0,
    printed_page: str | None = None,
    score: float = 1.0,
) -> PassageMatch:
    return PassageMatch(
        identifier="oilgasjournal-test",
        title="The Oil and Gas Journal",
        issue_date=date(1951, 6, 7),
        volume="50",
        issue="5",
        leaf=leaf,
        printed_page=printed_page,
        search_text=text,
        score=score,
        word_spans=word_spans(text, words),
    )


@pytest.fixture
def repository():
    """A SearchRepository mock that finds nothing. Autospec limits it to the real class's
    methods and signatures, so a renamed or removed method fails the test."""
    mock = create_autospec(SearchRepository, instance=True)
    mock.query_terms.side_effect = lambda queries: [
        re.findall(r"\w+", query.lower()) for query in queries
    ]
    mock.count_passages.return_value = 0
    mock.find_passages.return_value = []
    return mock


def found(repository, *matches: PassageMatch, total: int | None = None) -> None:
    repository.find_passages.return_value = list(matches)
    repository.count_passages.return_value = len(matches) if total is None else total


def search(repository, query: str, limit: int = 20, offset: int = 0):
    service = SearchService(repository, archive_org_base_url=BASE_URL)
    return asyncio.run(service.search(query, limit=limit, offset=offset))


def matched(snip) -> str:
    return snip.text[snip.match_start : snip.match_end]


def test_no_matches(repository):
    result = search(repository, "Martin County")

    assert result.total == 0
    assert result.results == []
    repository.query_terms.assert_awaited_once_with(("Martin County",))
    repository.count_passages.assert_awaited_once_with(
        PassageQuery.phrase("Martin County")
    )
    # Nothing to fetch when nothing matches.
    repository.find_passages.assert_not_awaited()


def test_passes_the_query_limit_and_offset_to_the_repository(repository):
    found(repository, make_match("Martin County well."), total=30)

    result = search(repository, "Martin County", limit=5, offset=10)

    repository.find_passages.assert_awaited_once_with(
        PassageQuery.phrase("Martin County"), 5, 10
    )
    assert (result.total, result.limit, result.offset) == (30, 5, 10)


def test_offset_past_the_end_returns_the_total_without_fetching(repository):
    repository.count_passages.return_value = 2

    result = search(repository, "Martin", offset=2)

    assert result.total == 2
    assert result.results == []
    repository.find_passages.assert_not_awaited()


def test_a_query_without_words_skips_the_search(repository):
    repository.query_terms.side_effect = None
    repository.query_terms.return_value = [[]]

    result = search(repository, "%%")

    assert (result.query, result.total, result.results) == ("%%", 0, [])
    repository.count_passages.assert_not_awaited()
    repository.find_passages.assert_not_awaited()


def test_results_keep_the_repository_order_and_scores(repository):
    found(
        repository,
        make_match("Tulsa, Tulsa and Tulsa.", ["tulsa"], leaf=2, score=1.234567),
        make_match("Tulsa once.", ["tulsa"], leaf=1, score=0.5),
    )

    result = search(repository, "Tulsa")

    assert [hit.page.leaf_number for hit in result.results] == [2, 1]
    assert [hit.score for hit in result.results] == [1.2346, 0.5]


def test_citation_links_to_the_page(repository):
    found(repository, make_match("Martin County.", leaf=148, printed_page="145"))

    hit = search(repository, "Martin County").results[0]

    assert hit.document.identifier == "oilgasjournal-test"
    assert hit.document.title == "The Oil and Gas Journal"
    assert hit.document.publication_date == date(1951, 6, 7)
    assert (hit.document.volume, hit.document.issue) == ("50", "5")
    assert hit.document.source_url == f"{BASE_URL}/details/oilgasjournal-test"
    assert hit.page.leaf_number == 148
    assert hit.page.page_number == "145"
    assert hit.page.url == f"{BASE_URL}/details/oilgasjournal-test/page/n148"


def test_a_trailing_slash_on_the_base_url_is_ignored(repository):
    found(repository, make_match("Martin.", ["martin"]))
    service = SearchService(repository, archive_org_base_url=f"{BASE_URL}/")

    hit = asyncio.run(service.search("Martin", limit=20, offset=0)).results[0]

    assert hit.document.source_url == f"{BASE_URL}/details/oilgasjournal-test"


def test_every_occurrence_in_the_passage_gets_a_snippet(repository):
    found(
        repository,
        make_match(
            "First sentence here! Then a second about Martin County, which ends? "
            "Then Martin County again."
        ),
    )

    hit = search(repository, "Martin County").results[0]

    assert [s.text for s in hit.snippets] == [
        "Then a second about Martin County, which ends?",
        "Then Martin County again.",
    ]
    assert all(matched(s) == "Martin County" for s in hit.snippets)


def test_words_that_occur_alone_get_no_snippet(repository):
    found(
        repository,
        make_match("County news first. Martin said so. Then Martin County well."),
    )

    hit = search(repository, "Martin County").results[0]

    assert [s.text for s in hit.snippets] == ["Then Martin County well."]


def test_two_occurrences_in_one_statement_share_its_text(repository):
    found(repository, make_match("Martin County and East Martin County wells."))

    snippets = search(repository, "Martin County").results[0].snippets

    assert [s.text for s in snippets] == [
        "Martin County and East Martin County wells."
    ] * 2
    assert [(s.match_start, s.match_end) for s in snippets] == [(0, 13), (23, 36)]


def test_matching_ignores_case_and_keeps_the_original_text(repository):
    found(repository, make_match("A MARTIN county well."))

    [snip] = search(repository, "martin COUNTY").results[0].snippets

    assert matched(snip) == "MARTIN county"


def test_a_match_the_service_cannot_locate_cites_the_start_of_the_passage(
    repository, caplog
):
    # The index matched, but reported no positions that spell the phrase.
    found(repository, make_match("Opening statement. Nothing like the query here."))

    with caplog.at_level(logging.WARNING, logger="corpus"):
        [snip] = search(repository, "Martin County").results[0].snippets

    assert snip.text == "Opening statement."
    assert snip.match_start == snip.match_end == 0
    assert any(
        r.getMessage() == "search match not located in passage" for r in caplog.records
    )
    # The query is not logged.
    assert "Martin" not in caplog.text


# Finding the phrase among pg_search's word positions


def phrases_in(text: str, *terms: str) -> list[str]:
    return [
        text[start:end]
        for start, end in find_phrases(text, word_spans(text, terms), terms)
    ]


def test_find_phrases_returns_every_occurrence_in_order():
    text = "Martin County well. Another Martin County test. Third in Martin County."

    spans = find_phrases(
        text, word_spans(text, ["martin", "county"]), ["martin", "county"]
    )

    assert [text[start:end] for start, end in spans] == ["Martin County"] * 3
    assert [start for start, _ in spans] == [0, 28, 57]


def test_find_phrases_skips_words_that_occur_alone():
    assert phrases_in(
        "County news first. Martin said so. Then Martin County.", "martin", "county"
    ) == ["Martin County"]


def test_find_phrases_requires_the_words_in_order():
    assert phrases_in("County Martin. Later Martin County.", "martin", "county") == [
        "Martin County"
    ]
    assert phrases_in("County of Martin", "martin", "county") == []


def test_find_phrases_rejects_another_word_between():
    assert phrases_in("Martin oil County. Martin County.", "martin", "county") == [
        "Martin County"
    ]


def test_find_phrases_ignores_punctuation_between_the_words():
    assert phrases_in("Drilled in Martin, County Clare.", "martin", "county") == [
        "Martin, County"
    ]


def test_find_phrases_does_not_overlap_occurrences():
    # "gas gas gas" holds one "gas gas", then a lone "gas".
    assert phrases_in("Gas, then gas gas gas.", "gas", "gas") == ["gas gas"]
    assert phrases_in("gas gas gas gas", "gas", "gas") == ["gas gas", "gas gas"]


def test_find_phrases_without_terms_or_positions():
    assert find_phrases("Martin County", (), ["martin", "county"]) == []
    assert find_phrases("Martin County", ((0, 6), (7, 13)), []) == []


# Snippets


def test_a_blank_line_ends_a_statement():
    text = "HEADLINE ABOUT DRILLING\n\nMartin County wildcat spudded\n\nNext item"
    start = text.index("Martin")

    assert snippet(text, start, start + 13)[0] == "Martin County wildcat spudded"


def test_snippet_ends_with_a_closing_quote(repository):
    found(repository, make_match('He said "drill in Martin County." Then left.'))

    [snip] = search(repository, "Martin County").results[0].snippets

    assert snip.text == 'He said "drill in Martin County."'


def test_long_statements_are_cut_at_word_boundaries(repository):
    words = " ".join(f"word{i}" for i in range(200))
    found(repository, make_match(f"{words} Martin County {words}"))

    [snip] = search(repository, "Martin County").results[0].snippets

    assert snip.text.startswith("...word")
    assert snip.text.endswith("...")
    assert matched(snip) == "Martin County"
    before = snip.text[3 : snip.match_start]
    after = snip.text[snip.match_end : -3]
    assert len(before) <= SNIPPET_CONTEXT
    assert len(after) <= SNIPPET_CONTEXT
    # No word is split by the cut.
    assert set(before.split()) <= set(words.split())
    assert set(after.split()) <= set(words.split())


def test_short_passage_without_sentence_ends_is_kept_whole(repository):
    found(repository, make_match("a Martin County b"))

    [snip] = search(repository, "Martin County").results[0].snippets

    assert snip.text == "a Martin County b"
    assert (snip.match_start, snip.match_end) == (2, 15)


# Queries with several phrases (POST /api/v1/search).


def run_query(repository, query: PassageQuery, limit: int = 20, offset: int = 0):
    service = SearchService(repository, archive_org_base_url=BASE_URL)
    return asyncio.run(service.find(query, limit, offset))


def test_maps_a_request_body_to_a_passage_query():
    request = SearchRequest.model_validate(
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
                    "should": [
                        {"phrase": "Barber County"},
                        {"phrase": "Medicine Lodge"},
                    ],
                    "must_not": [{"phrase": "Kansas City"}, {"phrase": "Kansas City"}],
                    "filter": {
                        "publication": ["pub_oil-gas-journal"],
                        "date": {"gte": "1929-01-01", "lte": "1931-12-31"},
                    },
                }
            },
            "from": 10,
            "size": 5,
        }
    )

    assert passage_query(request) == PassageQuery(
        all_of=(
            ("Kansas Pipe Line", "Kansas Pipe Line & Gas Co."),
            ("McPherson",),
            ("Barber County", "Medicine Lodge"),
        ),
        none_of=("Kansas City",),
        publications=("pub_oil-gas-journal",),
        date_from=date(1929, 1, 1),
        date_to=date(1931, 12, 31),
    )
    assert (request.from_, request.size) == (10, 5)


def test_maps_a_body_without_filters():
    request = SearchRequest.model_validate(
        {"query": {"bool": {"should": [{"phrase": "Tulsa"}]}}}
    )

    assert passage_query(request) == PassageQuery(all_of=(("Tulsa",),))
    assert (request.from_, request.size) == (0, 20)


def test_query_drops_phrases_without_words_from_or_groups_and_exclusions(repository):
    query = PassageQuery(
        all_of=(("%%", "Martin County"),),
        none_of=("--", "Tulsa"),
    )

    run_query(repository, query)

    repository.count_passages.assert_awaited_once_with(
        PassageQuery(all_of=(("Martin County",),), none_of=("Tulsa",))
    )


def test_query_with_a_group_of_only_wordless_phrases_matches_nothing(repository):
    total, hits = run_query(
        repository, PassageQuery(all_of=(("Martin County",), ("%%", "..")))
    )

    assert (total, hits) == (0, [])
    repository.count_passages.assert_not_awaited()


def test_snippets_cover_every_phrase_in_text_order_and_name_it(repository):
    text = "Tulsa line. Martin County well. Another Tulsa line."
    found(repository, make_match(text, ["tulsa", "martin", "county"]))

    _, [hit] = run_query(
        repository, PassageQuery(all_of=(("Martin County",), ("Tulsa", "Osage")))
    )

    assert [(s.phrase, matched(s)) for s in hit.snippets] == [
        ("Tulsa", "Tulsa"),
        ("Martin County", "Martin County"),
        ("Tulsa", "Tulsa"),
    ]
