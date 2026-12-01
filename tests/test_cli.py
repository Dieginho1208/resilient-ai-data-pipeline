import main
from tests.conftest import DOCS_DIR


def run_cli(tmp_path, monkeypatch, *args):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("AI_MODE", "mock")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    return main.main(["--db", str(tmp_path / "state.db"), *args])


def test_docs_source_end_to_end(tmp_path, monkeypatch, capsys):
    code = run_cli(
        tmp_path, monkeypatch, "run", "--source", "docs", "--docs-dir", str(DOCS_DIR), "--out", str(tmp_path / "out")
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "5 completed, 1 failed, 0 pending of 6 items" in out
    assert (tmp_path / "out").is_dir()
    assert list((tmp_path / "out").glob("run_*/report.xlsx"))


def test_status_report_and_reset(tmp_path, monkeypatch, capsys):
    run_cli(tmp_path, monkeypatch, "run", "--source", "docs", "--docs-dir", str(DOCS_DIR), "--quiet")
    capsys.readouterr()

    assert run_cli(tmp_path, monkeypatch, "status") == 0
    status = capsys.readouterr().out
    assert "docs:documents: 5 completed, 1 failed, 0 pending" in status
    assert "COMPLETED" in status

    assert run_cli(tmp_path, monkeypatch, "report") == 0
    assert "report.xlsx" in capsys.readouterr().out

    assert run_cli(tmp_path, monkeypatch, "reset") == 1
    assert (tmp_path / "state.db").exists()
    assert run_cli(tmp_path, monkeypatch, "reset", "--yes") == 0
    assert not (tmp_path / "state.db").exists()


def test_bad_configuration_is_reported(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("BATCH_SIZE", "zero")
    assert run_cli(tmp_path, monkeypatch, "status") == 2
    assert "BATCH_SIZE must be an integer" in capsys.readouterr().err


def test_web_source_needs_url(tmp_path, monkeypatch):
    import pytest

    with pytest.raises(SystemExit, match="--url is required"):
        run_cli(tmp_path, monkeypatch, "run", "--source", "web")
