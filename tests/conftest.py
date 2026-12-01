from __future__ import annotations

from pathlib import Path

import pytest

from pipeline.ai_processor import AIProcessor
from pipeline.checkpoint import CheckpointStore
from pipeline.config import Settings
from pipeline.extractor import WebCatalogSource
from pipeline.fetchers import HttpFetcher
from pipeline.mock_site import MockSite
from pipeline.runner import PipelineRunner

ROOT = Path(__file__).resolve().parent.parent
DOCS_DIR = ROOT / "samples" / "documents"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        state_db=tmp_path / "state.db",
        output_dir=tmp_path / "out",
        batch_size=5,
        fetch_backoff_base=0.0,
        fetch_backoff_max=0.0,
        ai_mode="mock",
    )


@pytest.fixture
def site():
    with MockSite() as running:
        yield running


@pytest.fixture
def store(settings: Settings):
    with CheckpointStore(settings.state_db) as s:
        yield s


def make_runner(settings: Settings, store: CheckpointStore, base_url: str, **kwargs) -> PipelineRunner:
    fetcher = HttpFetcher(settings, sleep=lambda _s: None)
    source = WebCatalogSource(base_url, fetcher, source_id="mock-catalog")
    return PipelineRunner(settings, store, source, AIProcessor(settings), **kwargs)
