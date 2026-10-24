"""A portfolio is a directory with a manifest. Nothing else is a portfolio.

The scan resolves paths through this module, so a mis-typed name must fail
loudly here rather than resolve to a half-empty directory that then reports a
clean scan over no positions.
"""
import pytest

from portfolio_ledger.portfolio import MANIFEST, Portfolio, PortfolioError, _main, discover, load

MANIFEST_BODY = """\
enabled: true
ibkr:
  token_env: IBKR_FLEX_TOKEN
  query_id_env: IBKR_FLEX_QUERY_ID
sheet_id: sheet-id-for-tests
"""


def make_portfolio(portfolios_dir, name, body=MANIFEST_BODY):
    root = portfolios_dir / name
    root.mkdir(parents=True)
    (root / MANIFEST).write_text(body)
    return root


def test_load_reads_paths_and_wiring(tmp_path):
    make_portfolio(tmp_path, "alpha")
    p = load(tmp_path, "alpha")
    assert p == Portfolio(
        name="alpha",
        root=tmp_path / "alpha",
        enabled=True,
        token_env="IBKR_FLEX_TOKEN",
        query_id_env="IBKR_FLEX_QUERY_ID",
        sheet_id="sheet-id-for-tests",
    )


def test_an_unknown_name_fails_loudly_and_names_what_exists(tmp_path):
    """A typo must not resolve to anything. With two books, a run intended for
    one silently scanning the other produces a plausible clean result for a
    book nobody checked."""
    make_portfolio(tmp_path, "alpha")
    with pytest.raises(PortfolioError) as exc:
        load(tmp_path, "bostjaan")
    assert "bostjaan" in str(exc.value)
    assert "alpha" in str(exc.value)


def test_a_missing_enabled_key_fails_loudly(tmp_path):
    make_portfolio(tmp_path, "x", "ibkr:\n  token_env: A\n  query_id_env: Y\n")
    with pytest.raises(PortfolioError, match="enabled"):
        load(tmp_path, "x")


def test_a_missing_token_env_fails_loudly(tmp_path):
    make_portfolio(tmp_path, "x", "enabled: true\nibkr:\n  query_id_env: Y\n")
    with pytest.raises(PortfolioError, match="token_env"):
        load(tmp_path, "x")


def test_a_non_mapping_ibkr_block_fails_loudly(tmp_path):
    make_portfolio(tmp_path, "x", "enabled: true\nibkr: IBKR_FLEX_TOKEN\n")
    with pytest.raises(PortfolioError, match="ibkr"):
        load(tmp_path, "x")


def test_sheet_id_is_none_when_absent(tmp_path):
    """An absent sheet is an explicit None. An explicit absence beats a placeholder."""
    make_portfolio(tmp_path, "beta",
                   "enabled: false\nibkr:\n  token_env: A\n  query_id_env: Y\nsheet_id: null\n")
    assert load(tmp_path, "beta").sheet_id is None


def test_discover_skips_directories_without_a_manifest(tmp_path):
    """This is what keeps a half-built folder out of a scheduled run."""
    make_portfolio(tmp_path, "alpha")
    (tmp_path / "scratch").mkdir()
    (tmp_path / "notes.txt").write_text("not a portfolio")
    assert [p.name for p in discover(tmp_path)] == ["alpha"]


def test_discover_returns_disabled_portfolios_too(tmp_path):
    """CI must tell 'absent' from 'present but disabled' to report the second
    as a dated fact rather than an absence."""
    make_portfolio(tmp_path, "alpha")
    make_portfolio(tmp_path, "beta",
                   "enabled: false\nibkr:\n  token_env: A\n  query_id_env: Y\n")
    assert [(p.name, p.enabled) for p in discover(tmp_path)] == [
        ("alpha", True), ("beta", False)
    ]


def test_discover_is_sorted_by_name(tmp_path):
    for name in ("zed", "alpha", "mid"):
        make_portfolio(tmp_path, name)
    assert [p.name for p in discover(tmp_path)] == ["alpha", "mid", "zed"]


def test_discover_on_a_missing_directory_is_empty_not_an_error(tmp_path):
    assert discover(tmp_path / "nope") == []


def test_main_enabled_lists_only_enabled_portfolios(tmp_path, monkeypatch, capsys):
    """--enabled prints one enabled portfolio name per line."""
    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir()
    make_portfolio(portfolios_dir, "alpha", MANIFEST_BODY)
    make_portfolio(portfolios_dir, "beta",
                   "enabled: false\nibkr:\n  token_env: A\n  query_id_env: Y\n")
    monkeypatch.chdir(tmp_path)
    result = _main(["--enabled"])
    assert result == 0
    captured = capsys.readouterr()
    assert captured.out == "alpha\n"


def test_main_all_lists_all_portfolios_with_status(tmp_path, monkeypatch, capsys):
    """--all prints '<name> enabled|disabled' for all portfolios, sorted by name."""
    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir()
    make_portfolio(portfolios_dir, "zulu", MANIFEST_BODY)
    make_portfolio(portfolios_dir, "alpha",
                   "enabled: false\nibkr:\n  token_env: A\n  query_id_env: Y\n")
    monkeypatch.chdir(tmp_path)
    result = _main(["--all"])
    assert result == 0
    captured = capsys.readouterr()
    assert captured.out == "alpha disabled\nzulu enabled\n"


def test_main_neither_flag_raises_systemexit(tmp_path, monkeypatch):
    """Passing neither --enabled nor --all exits non-zero via argparse."""
    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir()
    make_portfolio(portfolios_dir, "alpha")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit):
        _main([])


def test_main_both_flags_raises_systemexit(tmp_path, monkeypatch):
    """--enabled and --all are mutually exclusive; passing both exits non-zero."""
    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir()
    make_portfolio(portfolios_dir, "alpha")
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit):
        _main(["--enabled", "--all"])


def test_main_returns_zero_on_success(tmp_path, monkeypatch, capsys):
    """_main returns 0 on successful execution."""
    portfolios_dir = tmp_path / "portfolios"
    portfolios_dir.mkdir()
    make_portfolio(portfolios_dir, "alpha")
    monkeypatch.chdir(tmp_path)
    result = _main(["--enabled"])
    assert result == 0
    # Verify it actually printed something to confirm success path
    captured = capsys.readouterr()
    assert "alpha" in captured.out
