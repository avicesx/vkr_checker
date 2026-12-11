"""Разрешение каталога ML в образе и локальном дереве.

В образе extractor код лежит в ``/app`` (``/app/ML``), локально ML — рядом
с ``backend`` (``<repo>/ML``). Раньше путь вычислялся как ``parents[2]/ML``,
что в контейнере давало ``/ML`` и ломалось с «Каталог ML не найден»; здесь
проверяется перебор кандидатов и приоритет ``EXTRACTION_ML_PATH``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from extraction import ml_adapter


def test_env_path_has_priority(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("EXTRACTION_ML_PATH", str(tmp_path))
    assert ml_adapter.ml_dir() == tmp_path.resolve()


def test_first_existing_candidate_wins(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    missing = tmp_path / "missing"
    present = tmp_path / "present"
    present.mkdir()
    monkeypatch.delenv("EXTRACTION_ML_PATH", raising=False)
    monkeypatch.setattr(ml_adapter, "ML_DIR_CANDIDATES", (missing, present))
    assert ml_adapter.ml_dir() == present


def test_missing_candidates_fall_back_to_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EXTRACTION_ML_PATH", raising=False)
    assert ml_adapter.ml_dir() == ml_adapter.DEFAULT_ML_DIR


def test_repo_layout_is_discovered() -> None:
    """Локально ``<repo>/ML`` существует и найден перебором кандидатов."""
    assert ml_adapter.ML_DIR_CANDIDATES[0].is_dir()
