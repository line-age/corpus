"""The ingest CLI's year range options, checked before anything touches the database."""

import pytest
import typer
from corpus_ingest import cli
from corpus_ingest import stages as S
from typer.testing import CliRunner


def test_no_years_means_the_whole_window():
    assert cli._years(None, None) is None


@pytest.mark.parametrize(
    ("from_year", "to_year", "expected"),
    [
        (1929, 1931, (1929, 1931)),
        (1929, None, (1929, 1961)),
        (None, 1931, (1920, 1931)),
        (1930, 1930, (1930, 1930)),
    ],
)
def test_one_side_defaults_to_the_window_edge(from_year, to_year, expected):
    assert cli._years(from_year, to_year) == expected


@pytest.mark.parametrize(
    ("from_year", "to_year", "message"),
    [
        (1931, 1929, "1931 is after --to-year 1929"),
        (1919, 1931, "1919 is outside 1920-1961"),
        (1929, 1962, "1962 is outside 1920-1961"),
    ],
)
def test_a_bad_range_is_refused(from_year, to_year, message):
    with pytest.raises(typer.BadParameter, match=message):
        cli._years(from_year, to_year)


def test_run_refuses_a_backwards_range_before_connecting():
    result = CliRunner().invoke(
        cli.app,
        [
            "run",
            "-c",
            "pub_oil-gas-journal",
            "--from-year",
            "1931",
            "--to-year",
            "1929",
        ],
    )
    assert result.exit_code == 2
    assert "1931 is after --to-year 1929" in result.output


def test_a_stage_command_passes_its_years_on(monkeypatch):
    seen: list[S.Selection] = []

    def fake_stage(_repo, sel: S.Selection) -> S.Result:
        seen.append(sel)
        return S.Result("classify")

    monkeypatch.setattr(cli, "_repo", lambda: None)
    monkeypatch.setattr(S, "classify_stage", fake_stage)
    result = CliRunner().invoke(cli.app, ["classify", "--from-year", "1929"])
    assert result.exit_code == 0, result.output
    [sel] = seen
    assert sel.years == (1929, 1961)


def test_run_parses_pages_with_the_workers_it_is_given(monkeypatch):
    seen: list[int] = []

    def fake_pages(_repo, _store, _sel, workers: int) -> S.Result:
        seen.append(workers)
        return S.Result("pages")

    class FakeIA:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    async def fake_mirror(*_args) -> S.Result:
        return S.Result("mirror")

    monkeypatch.setattr(cli, "_repo", lambda: None)
    monkeypatch.setattr(cli, "_store", lambda: None)
    monkeypatch.setattr(cli, "_ia", FakeIA)
    monkeypatch.setattr(S, "mirror_stage", fake_mirror)
    monkeypatch.setattr(S, "pages_stage", fake_pages)
    for stage in ("classify", "lane", "normalise", "passages", "index"):
        monkeypatch.setattr(
            S, f"{stage}_stage", lambda _repo, _sel, name=stage: S.Result(name)
        )

    result = CliRunner().invoke(
        cli.app,
        ["run", "-c", "pub_oil-gas-journal", "--skip-enumerate", "--workers", "2"],
    )
    assert result.exit_code == 0, result.output
    assert seen == [2]


def test_workers_must_be_at_least_one():
    result = CliRunner().invoke(cli.app, ["pages", "--workers", "0"])
    assert result.exit_code == 2
