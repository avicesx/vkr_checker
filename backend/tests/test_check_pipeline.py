"""Тесты сквозного пайплайна проверки: parse → rules → report → annotation.

Каждый тест работает на отдельной временной базе, созданной рядом с
TEST_DATABASE_URL, поэтому основная тестовая база не меняется. Числа сверяются
с CLI ``manual_test/annotate.py`` на пяти реальных ВКР; если файлов нет, тест
пропускается с явной причиной. Без TEST_DATABASE_URL пропускается весь модуль.
"""

from __future__ import annotations

import json
import os
import re
import stat
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import ProgrammingError

import services.check_pipeline as check_pipeline
from annotation.models import AnnotationError
from api.storage import CheckStore
from app import jobs
from app.artifact_names import user_report_filename
from app.database import create_database_engine, create_session_factory
from app.migrations import apply_migrations
from app.models import Finding, UploadedCheck
from services.check_pipeline import (
    CheckPipelineError,
    OwnershipLostError,
    cleanup_orphaned_temp_dirs,
    run_check,
    sanitize_error_message,
)
from services.document_parsing import DocumentConversionError, DocumentParsingError

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason="Для тестов пайплайна задайте TEST_DATABASE_URL PostgreSQL",
)

MANUAL_TEST_DIR = Path(__file__).resolve().parent.parent / "manual_test"

#: Пять ВКР из backend/manual_test: ключ → имя файла и режим разбора.
DOCUMENTS = {
    "doc3": ("3.docx", "docx_only"),
    "bikchurkina": (
        "2_Бикчуркина_Р_А_РИ_420933_Пояснительная_записка_ВКР.docx",
        "docx_only",
    ),
    "butakov": (
        "2_Бутаков_Н_С_РИ_420932_Пояснительная_записка_ВКР_1.docx",
        "docx_only",
    ),
    "smolina": (
        "2_Смолина_Е_П_РИ_420943_Пояснительная_записка_к_ВКР_1.pdf",
        "pdf_only",
    ),
    "martemyanova": (
        "Мартемьянова_Л_В_РИ_420931_Пояснительная_записка_ФИНАЛ_С_ПОДПИСЯМИ.pdf",
        "pdf_only",
    ),
}

#: Базовый набор 5.3.0 совпадает с CLI ``--ruleset base``.
EXPECTED_BASE = {
    "doc3": 648,
    "bikchurkina": 308,
    "butakov": 311,
    # CLI на текущем коде даёт 39 (docs/RULESET_VERIFICATION.md: 39/39);
    # число 40 в старом плане устарело вместе с профилем Смолиной 122.
    "smolina": 39,
    "martemyanova": 65,
}

#: Профиль УрГПУ 2.7.0 совпадает с CLI ``--ruleset urgpu`` после калибровки T5.
#: Числа сверены с живым ``manual_test/annotate.py`` и пайплайном.
EXPECTED_URGPU = {
    "doc3": 491,
    "bikchurkina": 261,
    "butakov": 441,
    "smolina": 120,
    "martemyanova": 200,
}

BASE_RULESET_ID = "vkr-rule-engine-test"
URGPU_RULESET_ID = "urgpu-vkr-profile"

PIPELINE_CASES = [
    pytest.param(key, "base", None, EXPECTED_BASE[key], BASE_RULESET_ID, id=f"{key}-base")
    for key in DOCUMENTS
] + [
    pytest.param(key, "urgpu", "urgpu", EXPECTED_URGPU[key], URGPU_RULESET_ID, id=f"{key}-urgpu")
    for key in DOCUMENTS
]


def _temporary_database_urls(base_url: str) -> tuple[str, str, str]:
    """Возвращает URL временной базы, её имя и URL служебной базы postgres."""
    url = make_url(base_url)
    if not url.database:
        pytest.skip("TEST_DATABASE_URL не содержит имени базы")
    name = f"{url.database}_pipe_{uuid4().hex[:8]}"
    if not re.fullmatch(r"[a-z0-9_]+", name):
        pytest.skip("Имя базы из TEST_DATABASE_URL не подходит для временной")
    temporary_url = url.set(database=name).render_as_string(hide_password=False)
    admin_url = url.set(database="postgres").render_as_string(hide_password=False)
    return temporary_url, name, admin_url


@pytest.fixture(scope="module")
def pipeline_db() -> tuple[Engine, object]:
    """Одна временная база на модуль: миграции применяются один раз."""
    temporary_url, name, admin_url = _temporary_database_urls(TEST_DATABASE_URL or "")
    admin_engine = create_database_engine(admin_url).execution_options(
        isolation_level="AUTOCOMMIT"
    )
    engine: Engine | None = None
    try:
        try:
            with admin_engine.connect() as connection:
                connection.execute(text(f'CREATE DATABASE "{name}"'))
        except ProgrammingError as exc:
            pytest.skip(f"Нет прав на создание временной базы: {exc}")

        engine = create_database_engine(temporary_url)
        apply_migrations(engine)
        yield engine, create_session_factory(engine)
    finally:
        if engine is not None:
            engine.dispose()
        with admin_engine.connect() as connection:
            connection.execute(
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = :name AND pid <> pg_backend_pid() "
                    "AND backend_type = 'client backend'"
                ),
                {"name": name},
            )
            connection.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
        admin_engine.dispose()


def _new_check(
    session_factory,
    storage_dir: Path,
    source: Path,
    *,
    thesis_pdf_path: Path | None = None,
    ruleset_id: str | None = "base",
) -> str:
    """Ставит в очередь проверку с файлом ``source``.

    Прежние сценарии явно использовали базовые правила; ``ruleset_id=None``
    оставлен для проверки отказа от молчаливого base.
    """
    check_id = str(uuid4())
    now = datetime.now(timezone.utc)
    with session_factory.begin() as session:
        session.add(
            UploadedCheck(
                id=check_id,
                status="queued",
                created_at=now,
                queued_at=now,
                thesis_filename=source.name[:255],
                thesis_path=str(source),
                thesis_pdf_path=(
                    str(thesis_pdf_path) if thesis_pdf_path is not None else None
                ),
                guidelines_filename="metodichka.docx",
                guidelines_path=str(storage_dir / "files" / "metodichka.docx"),
                ruleset_id=ruleset_id,
            )
        )
    return check_id


def _synthetic_docx(path: Path) -> Path:
    """Настоящий DOCX python-docx: валидный пакет и для парсера, и для аннотатора."""
    from docx import Document
    from docx.shared import Pt

    document = Document()
    run = document.add_paragraph().add_run("Проверяемый текст работы.")
    run.font.name = "Arial"
    run.font.size = Pt(10)
    document.save(str(path))
    return path


def _check_state(session_factory, check_id: str) -> SimpleNamespace:
    with session_factory() as session:
        check = session.get(UploadedCheck, check_id)
        assert check is not None
        return SimpleNamespace(
            status=check.status,
            stage=check.stage,
            attempts=check.attempts,
            parse_mode=check.parse_mode,
            ruleset_id=check.ruleset_id,
            finished_at=check.finished_at,
            report_path=check.report_path,
            annotated_path=check.annotated_path,
            total_findings=check.total_findings,
            error_count=check.error_count,
            warning_count=check.warning_count,
            advice_count=check.advice_count,
            unchecked_count=check.unchecked_count,
            error_code=check.error_code,
            error_message=check.error_message,
        )


def _findings(session_factory, check_id: str) -> list[Finding]:
    with session_factory() as session:
        return list(
            session.scalars(
                select(Finding)
                .where(Finding.check_id == check_id)
                .order_by(Finding.position)
            )
        )


def _results_dir(storage_dir: Path, check_id: str) -> Path:
    return storage_dir / "results" / check_id


def _assert_no_artifacts(storage_dir: Path, check_id: str) -> None:
    assert not _results_dir(storage_dir, check_id).exists()
    staging = [
        item
        for item in (storage_dir / "results").iterdir()
        if item.name.startswith(".")
    ] if (storage_dir / "results").exists() else []
    assert staging == []


def _assert_artifacts(
    storage_dir: Path,
    result,
    *,
    expected_total: int,
    parse_mode: str,
    thesis_filename: str,
) -> None:
    results_dir = _results_dir(storage_dir, result.check_id)
    suffix = ".docx" if parse_mode == "docx_only" else ".pdf"
    user_report_name = user_report_filename(thesis_filename)
    #: Пользовательский отчёт лежит рядом с машиночитаемым и пишется всегда.
    artifacts = (
        "report.json",
        "report.md",
        "run.log",
        user_report_name,
        f"annotated{suffix}",
    )
    assert result.report_path == f"results/{result.check_id}/report.json"
    assert result.annotated_path == f"results/{result.check_id}/annotated{suffix}"
    for artifact in artifacts:
        assert (results_dir / artifact).is_file(), artifact

    if os.name == "posix":
        assert stat.S_IMODE(results_dir.stat().st_mode) == 0o700
        for artifact in artifacts:
            assert stat.S_IMODE((results_dir / artifact).stat().st_mode) == 0o600

    payload = json.loads((results_dir / "report.json").read_text(encoding="utf-8"))
    coverage = payload["coverage"]
    assert coverage["parse_mode"] == parse_mode
    assert coverage["rule_findings"] == expected_total
    assert coverage["errors"] + coverage["warnings"] + coverage["advice"] == expected_total

    run_log = (results_dir / "run.log").read_text(encoding="utf-8")
    assert f"check_id: {result.check_id}" in run_log
    assert f"ruleset: {result.ruleset_id}" in run_log
    assert "losses=0" in run_log
    assert user_report_name in run_log

    user_markdown = (results_dir / user_report_name).read_text(encoding="utf-8")
    assert user_markdown.startswith("# Проверка документа «")
    for technical_id in ("p_", "rule_id", "tbl_"):
        assert technical_id not in user_markdown


@pytest.mark.parametrize(
    ("key", "ruleset_name", "ruleset_arg", "expected_total", "expected_ruleset_id"),
    PIPELINE_CASES,
)
def test_pipeline_counts_match_cli(
    pipeline_db,
    tmp_path: Path,
    key: str,
    ruleset_name: str,
    ruleset_arg,
    expected_total: int,
    expected_ruleset_id: str,
) -> None:
    """Пайплайн повторяет счётчики CLI и заполняет finding без потерь."""
    _engine, session_factory = pipeline_db
    filename, parse_mode = DOCUMENTS[key]
    source = MANUAL_TEST_DIR / filename
    if not source.is_file():
        pytest.skip(f"нет файла ВКР backend/manual_test/{filename}")
    storage_dir = tmp_path / "storage"

    check_id = _new_check(session_factory, storage_dir, source)
    result = run_check(check_id, session_factory, storage_dir, ruleset=ruleset_arg)

    assert result.status == "completed", result.error_message
    assert result.error_code is None
    assert result.parse_mode == parse_mode
    assert result.ruleset_id == expected_ruleset_id
    assert result.total_findings == expected_total
    assert result.findings_saved == expected_total

    state = _check_state(session_factory, check_id)
    assert state.status == "completed"
    assert state.stage is None
    assert state.finished_at is not None
    assert state.parse_mode == parse_mode
    assert state.ruleset_id == expected_ruleset_id
    assert state.total_findings == expected_total
    assert state.error_code is None and state.error_message is None
    assert (
        state.error_count + state.warning_count + state.advice_count == expected_total
    )
    assert state.report_path == result.report_path
    assert state.annotated_path == result.annotated_path

    rows = _findings(session_factory, check_id)
    assert len(rows) == expected_total
    assert [row.position for row in rows] == list(range(expected_total))
    kinds = Counter(row.kind for row in rows)
    assert kinds == Counter(
        {
            "error": state.error_count,
            "warning": state.warning_count,
            "advice": state.advice_count,
        }
    ) - Counter({kind: 0 for kind in ("error", "warning", "advice")})
    assert all(row.rule_key and row.code and row.evidence for row in rows)
    assert all(row.kind in {"error", "warning", "advice"} for row in rows)
    assert any(row.block_id for row in rows)

    _assert_artifacts(
        storage_dir,
        result,
        expected_total=expected_total,
        parse_mode=parse_mode,
        thesis_filename=source.name,
    )


def test_rerun_does_not_duplicate_findings(pipeline_db, tmp_path: Path) -> None:
    """Повторный запуск заменяет находки и артефакты, а не добавляет новые."""
    _engine, session_factory = pipeline_db
    source = MANUAL_TEST_DIR / DOCUMENTS["doc3"][0]
    if not source.is_file():
        pytest.skip(f"нет файла ВКР backend/manual_test/{source.name}")
    storage_dir = tmp_path / "storage"
    check_id = _new_check(session_factory, storage_dir, source)

    first = run_check(check_id, session_factory, storage_dir)
    rows_first = _findings(session_factory, check_id)
    assert first.status == "completed"
    assert len(rows_first) == first.total_findings == EXPECTED_BASE["doc3"]

    second = run_check(check_id, session_factory, storage_dir)
    rows_second = _findings(session_factory, check_id)
    assert second.status == "completed"
    assert len(rows_second) == len(rows_first) == EXPECTED_BASE["doc3"]
    assert [row.position for row in rows_second] == list(range(len(rows_second)))

    first_keys = [(row.rule_key, row.code, row.block_id, row.position) for row in rows_first]
    second_keys = [(row.rule_key, row.code, row.block_id, row.position) for row in rows_second]
    assert first_keys == second_keys

    _assert_artifacts(
        storage_dir,
        second,
        expected_total=EXPECTED_BASE["doc3"],
        parse_mode="docx_only",
        thesis_filename=source.name,
    )


def test_stale_attempt_cannot_overwrite_winner(pipeline_db, tmp_path: Path) -> None:
    """Упавшая попытка не перезаписывает итог новой: fencing по attempts."""
    _engine, session_factory = pipeline_db
    source = MANUAL_TEST_DIR / DOCUMENTS["doc3"][0]
    if not source.is_file():
        pytest.skip(f"нет файла ВКР backend/manual_test/{source.name}")
    storage_dir = tmp_path / "storage"
    check_id = _new_check(session_factory, storage_dir, source)

    with session_factory.begin() as session:
        first = jobs.start_attempt(session, check_id, timeout=600)
    assert first == 1

    with session_factory.begin() as session:
        jobs.mark_failed(
            session,
            check_id,
            "internal_error",
            "первая попытка упала",
            expected_attempt=first,
        )
    with session_factory.begin() as session:
        second = jobs.start_attempt(session, check_id, timeout=600)
    assert second == 2

    winner = run_check(
        check_id,
        session_factory,
        storage_dir,
        expected_attempt=second,
    )
    assert winner.status == "completed"

    results_dir = _results_dir(storage_dir, check_id)
    artifacts_before = {
        path.name: path.read_bytes() for path in results_dir.iterdir() if path.is_file()
    }
    findings_before = _findings(session_factory, check_id)
    assert len(findings_before) == EXPECTED_BASE["doc3"]

    with pytest.raises(OwnershipLostError):
        run_check(
            check_id,
            session_factory,
            storage_dir,
            expected_attempt=first,
        )

    state = _check_state(session_factory, check_id)
    assert state.status == "completed"
    assert state.total_findings == EXPECTED_BASE["doc3"]
    assert state.report_path == winner.report_path
    findings_after = _findings(session_factory, check_id)
    assert [row.position for row in findings_after] == [
        row.position for row in findings_before
    ]
    assert {
        path.name: path.read_bytes() for path in results_dir.iterdir() if path.is_file()
    } == artifacts_before
    staging = [
        item
        for item in (storage_dir / "results").iterdir()
        if item.name.startswith(".tmp-")
    ]
    assert staging == []


def test_ownership_lost_before_publication_keeps_target(
    pipeline_db, tmp_path: Path, monkeypatch
) -> None:
    """Потеря владения перед публикацией удаляет только временный каталог."""
    _engine, session_factory = pipeline_db
    source = MANUAL_TEST_DIR / DOCUMENTS["doc3"][0]
    if not source.is_file():
        pytest.skip(f"нет файла ВКР backend/manual_test/{source.name}")
    storage_dir = tmp_path / "storage"
    check_id = _new_check(session_factory, storage_dir, source)

    with session_factory.begin() as session:
        claimed = jobs.start_attempt(session, check_id, timeout=600)
    assert claimed == 1

    final_dir = _results_dir(storage_dir, check_id)
    final_dir.mkdir(parents=True)
    sentinel = final_dir / "report.json"
    sentinel.write_bytes(b"winner-artifact")

    real_annotate = check_pipeline.annotate_document

    def stealing_annotate(*args, **kwargs):
        result = real_annotate(*args, **kwargs)
        # Пока старый исполнитель пишет артефакты, задачу уже перехватили.
        with session_factory.begin() as session:
            check = session.get(UploadedCheck, check_id)
            assert check is not None
            check.attempts = (check.attempts or 0) + 1
        return result

    monkeypatch.setattr(check_pipeline, "annotate_document", stealing_annotate)

    with pytest.raises(OwnershipLostError):
        run_check(
            check_id,
            session_factory,
            storage_dir,
            expected_attempt=claimed,
        )

    assert sentinel.read_bytes() == b"winner-artifact"
    assert sorted(path.name for path in final_dir.iterdir()) == ["report.json"]
    assert _findings(session_factory, check_id) == []
    state = _check_state(session_factory, check_id)
    assert state.status == "processing"
    assert state.attempts == claimed + 1
    staging = [
        item
        for item in (storage_dir / "results").iterdir()
        if item.name.startswith(".tmp-")
    ]
    assert staging == []


@pytest.mark.parametrize(
    ("filename", "payload", "expected_code", "expected_fragment"),
    [
        ("empty.docx", b"", "parse_error", "пуст"),
        (
            "broken.docx",
            b"this is definitely not a docx package",
            "corrupted_docx",
            "Файл повреждён или это не .docx. Пересохраните документ и загрузите снова.",
        ),
    ],
)
def test_broken_file_fails_with_human_error(
    pipeline_db,
    tmp_path: Path,
    filename: str,
    payload: bytes,
    expected_code: str,
    expected_fragment: str,
) -> None:
    """Пустой файл и битый DOCX получают разные понятные коды и тексты."""
    _engine, session_factory = pipeline_db
    source = tmp_path / filename
    source.write_bytes(payload)
    storage_dir = tmp_path / "storage"
    check_id = _new_check(session_factory, storage_dir, source)

    result = run_check(check_id, session_factory, storage_dir)

    assert result.status == "failed"
    assert result.error_code == expected_code
    message = result.error_message or ""
    assert expected_fragment in message
    # Технические подробности исключения остаются в логах, а не в API-поле.
    assert "zip" not in message.lower()
    assert "BadZipFile" not in message
    assert result.total_findings == 0 and result.findings_saved == 0
    assert result.report_path is None and result.annotated_path is None

    state = _check_state(session_factory, check_id)
    assert state.status == "failed"
    assert state.error_code == expected_code
    assert state.error_message == message
    assert state.stage == "parse"
    assert state.total_findings == 0
    assert state.report_path is None and state.annotated_path is None
    assert _findings(session_factory, check_id) == []
    _assert_no_artifacts(storage_dir, check_id)


def test_unknown_format_fails_as_unsupported(pipeline_db, tmp_path: Path) -> None:
    """Формат вне .docx/.pdf не разбирается и получает unsupported_format."""
    _engine, session_factory = pipeline_db
    source = tmp_path / "rabota.txt"
    source.write_text("текст в неподдерживаемом формате", encoding="utf-8")
    storage_dir = tmp_path / "storage"
    check_id = _new_check(session_factory, storage_dir, source)

    result = run_check(check_id, session_factory, storage_dir)

    assert result.status == "failed"
    assert result.error_code == "unsupported_format"
    assert "docx" in (result.error_message or "").lower()
    state = _check_state(session_factory, check_id)
    assert state.status == "failed" and state.error_code == "unsupported_format"
    assert state.parse_mode is None
    assert _findings(session_factory, check_id) == []
    _assert_no_artifacts(storage_dir, check_id)


def test_unknown_ruleset_fails_as_ruleset_error(
    pipeline_db, tmp_path: Path, docx_builder
) -> None:
    """Неизвестный набор правил классифицируется как ruleset_error."""
    _engine, session_factory = pipeline_db
    source = docx_builder.build("rabota.docx")
    storage_dir = tmp_path / "storage"
    check_id = _new_check(session_factory, storage_dir, source)

    result = run_check(
        check_id, session_factory, storage_dir, ruleset="нет-такого-профиля"
    )

    assert result.status == "failed"
    assert result.error_code == "ruleset_error"
    message = result.error_message or ""
    assert "base" in message and "urgpu" in message
    assert _check_state(session_factory, check_id).status == "failed"
    assert _findings(session_factory, check_id) == []
    _assert_no_artifacts(storage_dir, check_id)


def test_pipeline_writes_user_markdown_artifact(
    pipeline_db, tmp_path: Path
) -> None:
    """Пользовательский Markdown лежит рядом с JSON и размеченным документом."""
    _engine, session_factory = pipeline_db
    source = _synthetic_docx(tmp_path / "Очень важная работа.docx")
    storage_dir = tmp_path / "storage"
    check_id = _new_check(session_factory, storage_dir, source)

    result = run_check(check_id, session_factory, storage_dir)

    assert result.status == "completed", result.error_message
    results_dir = _results_dir(storage_dir, check_id)
    markdown_name = user_report_filename(source.name)
    markdown_path = results_dir / markdown_name
    assert markdown_path.is_file()
    body = markdown_path.read_text(encoding="utf-8")
    assert body.startswith("# Проверка документа «")
    first_line = body.splitlines()[0]
    # Заголовок берёт исходное имя работы, а не имя файла в хранилище.
    assert first_line == "# Проверка документа «Очень важная работа»"
    assert "thesis" not in first_line
    for technical_id in ("p_", "rule_id", "tbl_"):
        assert technical_id not in body
    # Пользовательский отчёт не заменяет машиночитаемый: оба лежат рядом.
    report_json = json.loads((results_dir / "report.json").read_text(encoding="utf-8"))
    assert report_json["document_name"] == "Очень важная работа"
    assert (results_dir / "report.md").is_file()
    assert markdown_name in (results_dir / "run.log").read_text(encoding="utf-8")
    # Имя файла для скачивания совпадает с записанным артефактом.
    store = CheckStore(storage_dir, _engine, session_factory)
    assert store.report_markdown_download_name(check_id) == markdown_name
    assert store.read_report_markdown(check_id) == markdown_path.read_bytes()


def test_pipeline_keeps_json_when_user_markdown_fails(
    pipeline_db, tmp_path: Path, monkeypatch, caplog
) -> None:
    """Сбой рендера Markdown не валит проверку: JSON остаётся, пишется warning."""
    _engine, session_factory = pipeline_db
    source = _synthetic_docx(tmp_path / "rabota.docx")
    storage_dir = tmp_path / "storage"
    check_id = _new_check(session_factory, storage_dir, source)

    def _broken_render(report):
        raise RuntimeError("рендер недоступен")

    monkeypatch.setattr(check_pipeline, "render_user_markdown", _broken_render)
    caplog.set_level("WARNING", logger="services.check_pipeline")

    result = run_check(check_id, session_factory, storage_dir)

    assert result.status == "completed"
    results_dir = _results_dir(storage_dir, check_id)
    markdown_name = user_report_filename(source.name)
    assert not (results_dir / markdown_name).exists()
    assert (results_dir / "report.json").is_file()
    assert (results_dir / "annotated.docx").is_file()
    assert markdown_name not in (results_dir / "run.log").read_text(encoding="utf-8")
    assert "Markdown" in caplog.text


def test_annotation_error_is_classified_and_cleaned(
    pipeline_db, tmp_path: Path, monkeypatch
) -> None:
    """Падение писателя даёт annotation_error и не оставляет полузаписанных файлов."""
    _engine, session_factory = pipeline_db
    source = MANUAL_TEST_DIR / DOCUMENTS["doc3"][0]
    if not source.is_file():
        pytest.skip(f"нет файла ВКР backend/manual_test/{source.name}")
    storage_dir = tmp_path / "storage"
    check_id = _new_check(session_factory, storage_dir, source)

    def _broken_annotate(*args, **kwargs):
        raise AnnotationError("писатель недоступен")

    monkeypatch.setattr(check_pipeline, "annotate_document", _broken_annotate)
    result = run_check(check_id, session_factory, storage_dir)

    assert result.status == "failed"
    assert result.error_code == "annotation_error"
    assert "писатель недоступен" in (result.error_message or "")
    state = _check_state(session_factory, check_id)
    assert state.status == "failed" and state.stage == "annotation"
    assert _findings(session_factory, check_id) == []
    _assert_no_artifacts(storage_dir, check_id)


def test_missing_check_raises(pipeline_db, tmp_path: Path) -> None:
    """Несуществующий check_id — ошибка пайплайна, а не тихий failed."""
    _engine, session_factory = pipeline_db
    with pytest.raises(CheckPipelineError):
        run_check(str(uuid4()), session_factory, tmp_path / "storage")


def test_sanitize_error_message_strips_absolute_paths(tmp_path: Path) -> None:
    """Санитайзер убирает Windows/POSIX пути, но не ломает URL и имя файла."""
    source = tmp_path / "files" / "thesis.pdf"
    storage_dir = tmp_path / "store"
    windows = (
        r"Failed to open file 'C:\\code\\vkr_checker\\backend\\manual_test"
        r"\\thesis.pdf' as type pdf."
    )

    message = sanitize_error_message(windows, source=source, storage_dir=storage_dir)
    assert "thesis.pdf" in message
    assert "C:\\" not in message
    assert "vkr_checker" not in message

    posix = sanitize_error_message(
        f"не удалось открыть {source} и {storage_dir}/results/{uuid4()}/report.json; "
        "см. https://example.com/api/v1/checks",
        source=source,
        storage_dir=storage_dir,
    )
    assert str(source) not in posix
    assert str(storage_dir) not in posix
    assert "results/" not in posix
    assert "https://example.com/api/v1/checks" in posix


def test_broken_pdf_error_message_hides_paths(pipeline_db, tmp_path: Path) -> None:
    """Битый PDF даёт понятный текст без абсолютного пути в API-поле."""
    _engine, session_factory = pipeline_db
    source = tmp_path / "files" / "thesis.pdf"
    source.parent.mkdir()
    source.write_bytes(b"%PDF-1.7\nbroken body\n")
    storage_dir = tmp_path / "storage"
    check_id = _new_check(session_factory, storage_dir, source)

    result = run_check(check_id, session_factory, storage_dir)

    assert result.status == "failed"
    assert result.error_code == "corrupted_pdf"
    message = result.error_message or ""
    assert message.strip()
    assert "PDF повреждён или не является корректным PDF" in message
    assert "C:\\" not in message
    assert str(source) not in message
    assert str(storage_dir) not in message

    state = _check_state(session_factory, check_id)
    assert state.error_message == message
    assert _findings(session_factory, check_id) == []
    _assert_no_artifacts(storage_dir, check_id)


def test_cleanup_orphaned_temp_dirs_only_old_known(tmp_path: Path) -> None:
    """Уборка удаляет только старые временные каталоги известных префиксов."""
    results = tmp_path / "results"
    results.mkdir()
    old_tmp = results / ".tmp-deadbeef"
    old_staging = results / f".{uuid4()}.staging-dead"
    fresh_tmp = results / ".tmp-fresh"
    fresh_staging = results / f".{uuid4()}.staging-fresh"
    winner = results / "check-winner"
    unrelated = results / ".other-temp"
    for path in (old_tmp, old_staging, fresh_tmp, fresh_staging, winner, unrelated):
        path.mkdir()
    (winner / "report.json").write_text("{}", encoding="utf-8")

    old_time = time.time() - 1000
    for path in (old_tmp, old_staging, winner, unrelated):
        os.utime(path, (old_time, old_time))

    removed = cleanup_orphaned_temp_dirs(results, max_age_seconds=100)

    assert {path.name for path in removed} == {old_tmp.name, old_staging.name}
    assert not old_tmp.exists()
    assert not old_staging.exists()
    assert fresh_tmp.exists()
    assert fresh_staging.exists()
    assert (winner / "report.json").is_file()
    assert unrelated.exists()


@pytest.mark.parametrize("suffix", [".doc", ".odt"])
def test_legacy_suffix_selects_docx_only_mode(
    pipeline_db, tmp_path: Path, monkeypatch, suffix: str
) -> None:
    """Legacy .doc/.odt идут в docx_only и не читают второй PDF-файл."""
    _engine, session_factory = pipeline_db
    source = tmp_path / f"rabota{suffix}"
    source.write_bytes(b"legacy document body")
    storage_dir = tmp_path / "storage"
    check_id = _new_check(session_factory, storage_dir, source)
    calls: list[tuple[Path, Path | None, str]] = []

    def fake_parse(path, pdf_path=None, mode="docx_only", **kwargs):
        calls.append((Path(path), pdf_path, mode))
        raise DocumentParsingError("заглушка разбора")

    monkeypatch.setattr(check_pipeline, "parse_document", fake_parse)
    result = run_check(check_id, session_factory, storage_dir)

    assert calls, "parse_document не вызывался"
    assert calls[0][0] == source
    assert calls[0][1] is None
    assert calls[0][2] == "docx_only"
    assert result.status == "failed"
    assert result.error_code == "parse_error"
    assert result.parse_mode == "docx_only"
    _assert_no_artifacts(storage_dir, check_id)


@pytest.mark.parametrize("suffix", [".doc", ".odt"])
def test_legacy_conversion_failure_gets_conversion_error(
    pipeline_db, tmp_path: Path, monkeypatch, suffix: str
) -> None:
    """Сбой LibreOffice — отдельный код conversion_error с просьбой пересохранить."""
    _engine, session_factory = pipeline_db
    source = tmp_path / f"rabota{suffix}"
    source.write_bytes(b"legacy document body")
    storage_dir = tmp_path / "storage"
    check_id = _new_check(session_factory, storage_dir, source)
    calls: list[tuple[Path, Path | None, str]] = []

    def failing_parse(path, pdf_path=None, mode="docx_only", **kwargs):
        calls.append((Path(path), pdf_path, mode))
        raise DocumentConversionError("soffice завершился с кодом 1")

    monkeypatch.setattr(check_pipeline, "parse_document", failing_parse)
    result = run_check(check_id, session_factory, storage_dir)

    assert calls and calls[0][2] == "docx_only"
    assert result.status == "failed"
    assert result.error_code == "conversion_error"
    assert result.error_message == (
        "Не удалось сконвертировать документ (.doc/.odt). "
        "Пересохраните файл в .docx и загрузите снова."
    )
    state = _check_state(session_factory, check_id)
    assert state.status == "failed"
    assert state.error_code == "conversion_error"
    assert state.stage == "parse"
    assert _findings(session_factory, check_id) == []
    _assert_no_artifacts(storage_dir, check_id)


def test_runtime_error_from_converter_becomes_conversion_error(
    tmp_path: Path, monkeypatch
) -> None:
    """RuntimeError конвертера (нет soffice, таймаут) — это сбой конвертации."""
    import services.document_parsing as parsing
    from parser.docx import converter as converter_module

    source = tmp_path / "rabota.doc"
    source.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1 legacy body")

    def failing_convert(*args, **kwargs):
        raise RuntimeError(
            "LibreOffice недоступен: нет Docker-демона и локального soffice"
        )

    monkeypatch.setattr(converter_module, "convert_to_docx", failing_convert)

    with pytest.raises(DocumentConversionError) as excinfo:
        parsing.parse_document(source, mode="docx_only")
    assert "soffice" in str(excinfo.value).lower()


def test_docx_with_thesis_pdf_uses_docx_pdf_mode(
    pipeline_db, tmp_path: Path
) -> None:
    """Загруженный PDF-эталон включает docx_pdf: страницы берутся из PDF."""
    _engine, session_factory = pipeline_db
    source = MANUAL_TEST_DIR / DOCUMENTS["doc3"][0]
    reference = MANUAL_TEST_DIR / DOCUMENTS["smolina"][0]
    if not source.is_file() or not reference.is_file():
        pytest.skip("нет файлов ВКР backend/manual_test для пары docx+pdf")
    storage_dir = tmp_path / "storage"
    check_id = _new_check(
        session_factory, storage_dir, source, thesis_pdf_path=reference
    )

    result = run_check(check_id, session_factory, storage_dir)

    assert result.status == "completed", result.error_message
    assert result.parse_mode == "docx_pdf"
    assert result.annotated_path == f"results/{check_id}/annotated.docx"
    results_dir = _results_dir(storage_dir, check_id)
    for artifact in ("report.json", "report.md", "run.log", "annotated.docx"):
        assert (results_dir / artifact).is_file(), artifact
    payload = json.loads((results_dir / "report.json").read_text(encoding="utf-8"))
    assert payload["coverage"]["parse_mode"] == "docx_pdf"
    assert _check_state(session_factory, check_id).parse_mode == "docx_pdf"


@pytest.mark.parametrize("suffix", [".doc", ".odt"])
def test_garbage_legacy_source_with_thesis_pdf_gets_conversion_error(
    pipeline_db, tmp_path: Path, monkeypatch, suffix: str
) -> None:
    """Мусорная конвертация legacy-источника в docx_pdf — conversion_error."""
    _engine, session_factory = pipeline_db
    reference = MANUAL_TEST_DIR / "3.pdf"
    if not reference.is_file():
        pytest.skip("нет файла backend/manual_test/3.pdf")
    source = tmp_path / f"musor{suffix}"
    source.write_bytes(_ole_garbage_bytes() if suffix == ".doc" else _empty_odt_bytes())
    _install_legacy_conversion(monkeypatch, source, paragraphs=[_cjk_garbage_text()])
    storage_dir = tmp_path / "storage"
    check_id = _new_check(
        session_factory, storage_dir, source, thesis_pdf_path=reference
    )

    result = run_check(check_id, session_factory, storage_dir)

    assert result.status == "failed"
    assert result.error_code == "conversion_error"
    assert result.error_message == (
        "Не удалось сконвертировать документ (.doc/.odt). "
        "Пересохраните файл в .docx и загрузите снова."
    )
    assert result.parse_mode == "docx_pdf"
    state = _check_state(session_factory, check_id)
    assert state.status == "failed"
    assert state.error_code == "conversion_error"
    assert state.stage == "parse"
    assert _findings(session_factory, check_id) == []
    _assert_no_artifacts(storage_dir, check_id)


def test_real_legacy_document_with_thesis_pdf_completes(
    pipeline_db, tmp_path: Path, monkeypatch
) -> None:
    """Настоящий 3.doc с PDF-эталоном проходит проверку в режиме docx_pdf."""
    from parser.docx import converter as converter_module

    source = MANUAL_TEST_DIR / "3.doc"
    converted = MANUAL_TEST_DIR / "3.docx"
    reference = MANUAL_TEST_DIR / "3.pdf"
    if not (source.is_file() and converted.is_file() and reference.is_file()):
        pytest.skip("нет файлов backend/manual_test/3.doc, 3.docx и 3.pdf")
    work = tmp_path / "rabota.doc"
    work.write_bytes(source.read_bytes())
    donor = tmp_path / "rabota_converted.docx"
    donor.write_bytes(converted.read_bytes())

    def fake_convert(path, *args, **kwargs):
        target = Path(path).with_suffix(".docx")
        target.write_bytes(donor.read_bytes())
        return converter_module.ConversionResult(
            docx_path=target,
            source_format=Path(path).suffix.lower().lstrip("."),
            converted_via_lo=True,
            tool="local:/usr/bin/soffice",
            duration_ms=7,
            lo_version="26.8.3.1",
        )

    monkeypatch.setattr(converter_module, "convert_to_docx", fake_convert)
    _engine, session_factory = pipeline_db
    storage_dir = tmp_path / "storage"
    check_id = _new_check(
        session_factory, storage_dir, work, thesis_pdf_path=reference
    )

    result = run_check(check_id, session_factory, storage_dir)

    assert result.status == "completed", result.error_message
    assert result.parse_mode == "docx_pdf"
    assert result.annotated_path == f"results/{check_id}/annotated.docx"
    payload = json.loads(
        (_results_dir(storage_dir, check_id) / "report.json").read_text(
            encoding="utf-8"
        )
    )
    assert payload["coverage"]["parse_mode"] == "docx_pdf"


def test_pdf_ignores_thesis_pdf(
    pipeline_db, tmp_path: Path
) -> None:
    """Для одиночного .pdf второй файл игнорируется, режим остаётся pdf_only."""
    _engine, session_factory = pipeline_db
    source = MANUAL_TEST_DIR / DOCUMENTS["smolina"][0]
    if not source.is_file():
        pytest.skip(f"нет файла ВКР backend/manual_test/{source.name}")
    storage_dir = tmp_path / "storage"
    check_id = _new_check(
        session_factory,
        storage_dir,
        source,
        thesis_pdf_path=MANUAL_TEST_DIR / DOCUMENTS["doc3"][0],
    )

    result = run_check(check_id, session_factory, storage_dir)

    assert result.status == "completed", result.error_message
    assert result.parse_mode == "pdf_only"
    assert result.annotated_path == f"results/{check_id}/annotated.pdf"
    payload = json.loads(
        (_results_dir(storage_dir, check_id) / "report.json").read_text(
            encoding="utf-8"
        )
    )
    assert payload["coverage"]["parse_mode"] == "pdf_only"


def test_missing_thesis_pdf_fails_as_parse_error(
    pipeline_db, tmp_path: Path, docx_builder
) -> None:
    """Пропавший PDF-эталон даёт parse_error до разбора, без артефактов."""
    _engine, session_factory = pipeline_db
    source = docx_builder.build("rabota.docx")
    storage_dir = tmp_path / "storage"
    check_id = _new_check(
        session_factory,
        storage_dir,
        source,
        thesis_pdf_path=tmp_path / "files" / "thesis.pdf",
    )

    result = run_check(check_id, session_factory, storage_dir)

    assert result.status == "failed"
    assert result.error_code == "parse_error"
    assert "PDF-эталон" in (result.error_message or "")
    assert result.parse_mode == "docx_pdf"
    assert _findings(session_factory, check_id) == []
    _assert_no_artifacts(storage_dir, check_id)


def test_legacy_document_is_annotated_from_converted_docx(
    pipeline_db, tmp_path: Path, monkeypatch
) -> None:
    """Аннотатор получает сконвертированный .docx, артефакт называется .docx."""
    from docx import Document

    _engine, session_factory = pipeline_db
    source = tmp_path / "rabota.doc"
    source.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1 legacy body")
    converted = source.with_suffix(".docx")
    document = Document()
    document.add_paragraph("Текст после конвертации")
    document.save(converted)
    storage_dir = tmp_path / "storage"
    check_id = _new_check(session_factory, storage_dir, source)

    real_parse = check_pipeline.parse_document
    parsed_from = []

    def fake_parse(path, pdf_path=None, mode="docx_only", **kwargs):
        parsed_from.append((Path(path), mode))
        return real_parse(converted, mode="docx_only")

    annotated_from = []
    real_annotate = check_pipeline.annotate_document

    def recording_annotate(src, *args, **kwargs):
        annotated_from.append(Path(src))
        return real_annotate(src, *args, **kwargs)

    monkeypatch.setattr(check_pipeline, "parse_document", fake_parse)
    monkeypatch.setattr(check_pipeline, "annotate_document", recording_annotate)
    result = run_check(check_id, session_factory, storage_dir)

    assert parsed_from == [(source, "docx_only")]
    assert annotated_from == [converted]
    assert result.status == "completed", result.error_message
    assert result.annotated_path == f"results/{check_id}/annotated.docx"
    assert (_results_dir(storage_dir, check_id) / "annotated.docx").is_file()


def _ole_garbage_bytes() -> bytes:
    """Битый .doc: OLE-заголовок и нули — загрузочный валидатор его пропускает."""
    return bytes.fromhex("d0cf11e0a1b11ae1") + b"\x00" * 512


def _empty_odt_bytes() -> bytes:
    """Пустой, но валидный по сигнатуре .odt: zip с mimetype и пустым content.xml."""
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "mimetype",
            "application/vnd.oasis.opendocument.text",
            compress_type=zipfile.ZIP_STORED,
        )
        archive.writestr(
            "content.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<office:document-content xmlns:office="urn:oasis:names:tc:'
            'opendocument:xmlns:office:1.0"/>',
        )
    return buffer.getvalue()


def _install_legacy_conversion(
    monkeypatch, source: Path, paragraphs: list[str]
) -> Path:
    """Подменяет LibreOffice: пишет .docx с заданными абзацами и возвращает его.

    Пустой список абзацев воспроизводит поведение LibreOffice на битом файле:
    код возврата 0 и пустой .docx вместо ошибки конвертации.
    """
    from docx import Document
    from parser.docx import converter as converter_module

    converted = source.with_suffix(".docx")
    document = Document()
    for paragraph in paragraphs:
        document.add_paragraph(paragraph)
    document.save(converted)

    def fake_convert(path, *args, **kwargs):
        assert Path(path) == source
        return converter_module.ConversionResult(
            docx_path=converted,
            source_format=source.suffix.lower().lstrip("."),
            converted_via_lo=True,
            tool="local:/usr/bin/soffice",
            duration_ms=7,
            lo_version="26.8.3.1",
        )

    monkeypatch.setattr(converter_module, "convert_to_docx", fake_convert)
    return converted


@pytest.mark.parametrize("suffix", [".doc", ".odt"])
def test_empty_legacy_conversion_gets_conversion_error(
    pipeline_db, tmp_path: Path, monkeypatch, suffix: str
) -> None:
    """Пустая конвертация .doc/.odt — conversion_error, а не «успех» с нулями."""
    _engine, session_factory = pipeline_db
    source = tmp_path / f"pustaya{suffix}"
    source.write_bytes(_ole_garbage_bytes() if suffix == ".doc" else _empty_odt_bytes())
    if suffix == ".doc":
        assert source.read_bytes().startswith(bytes.fromhex("d0cf11e0a1b11ae1"))
    _install_legacy_conversion(monkeypatch, source, paragraphs=[])
    storage_dir = tmp_path / "storage"
    check_id = _new_check(session_factory, storage_dir, source)

    result = run_check(check_id, session_factory, storage_dir)

    assert result.status == "failed"
    assert result.error_code == "conversion_error"
    assert result.error_message == (
        "Не удалось сконвертировать документ (.doc/.odt). "
        "Пересохраните файл в .docx и загрузите снова."
    )
    assert result.parse_mode == "docx_only"
    state = _check_state(session_factory, check_id)
    assert state.status == "failed"
    assert state.error_code == "conversion_error"
    assert state.stage == "parse"
    assert _findings(session_factory, check_id) == []
    _assert_no_artifacts(storage_dir, check_id)


@pytest.mark.parametrize("suffix", [".doc", ".odt"])
def test_converted_legacy_document_with_text_completes(
    pipeline_db, tmp_path: Path, monkeypatch, suffix: str
) -> None:
    """Порог текста не мешает обычному документу: конвертация с текстом проходит."""
    _engine, session_factory = pipeline_db
    source = tmp_path / f"rabota{suffix}"
    source.write_bytes(_ole_garbage_bytes() if suffix == ".doc" else _empty_odt_bytes())
    paragraphs = [
        "Введение",
        "Актуальность темы исследования определяется требованиями к оформлению "
        "выпускных квалификационных работ и практикой проверки текстов.",
        "Объектом исследования является процесс подготовки пояснительной записки, "
        "а предметом — оформление её структурных элементов и списка источников.",
        "Цель работы — разработать методику автоматической проверки оформления "
        "документов и подтвердить её применимость на реальных работах.",
        "Задачи исследования: изучить требования, реализовать проверки и оценить "
        "точность найденных нарушений на подготовленном наборе документов.",
    ]
    converted = _install_legacy_conversion(monkeypatch, source, paragraphs=paragraphs)
    assert converted.is_file()
    storage_dir = tmp_path / "storage"
    check_id = _new_check(session_factory, storage_dir, source)

    result = run_check(check_id, session_factory, storage_dir)

    assert result.status == "completed", result.error_message
    assert result.error_code is None
    assert result.parse_mode == "docx_only"
    assert result.annotated_path == f"results/{check_id}/annotated.docx"


def test_empty_native_docx_is_not_conversion_error(tmp_path: Path) -> None:
    """Нативный .docx без текста не считается сбоем конвертации."""
    from docx import Document

    import services.document_parsing as parsing

    source = tmp_path / "pustoy.docx"
    Document().save(source)
    parsed = parsing.parse_document(source, mode="docx_only")

    assert parsed.parse_mode == "docx_only"


def _byte_garbage_text() -> str:
    """Текст, который LibreOffice выдает за содержимое битого .doc.

    Сырые байты OLE-заголовка и нулей попадают в .docx как символы: длина
    превышает порог CONVERTED_TEXT_MIN_CHARS, но букв и цифр в них почти нет.
    """
    return "ÐÏ#à¡±#á" + "#" * 512


@pytest.mark.parametrize("suffix", [".doc", ".odt"])
def test_binary_garbage_legacy_conversion_gets_conversion_error(
    pipeline_db, tmp_path: Path, monkeypatch, suffix: str
) -> None:
    """Конвертация, вернувшая байтовый мусор, — conversion_error, а не «успех»."""
    _engine, session_factory = pipeline_db
    source = tmp_path / f"musor{suffix}"
    source.write_bytes(_ole_garbage_bytes() if suffix == ".doc" else _empty_odt_bytes())
    _install_legacy_conversion(monkeypatch, source, paragraphs=[_byte_garbage_text()])
    storage_dir = tmp_path / "storage"
    check_id = _new_check(session_factory, storage_dir, source)

    result = run_check(check_id, session_factory, storage_dir)

    assert result.status == "failed"
    assert result.error_code == "conversion_error"
    assert result.error_message == (
        "Не удалось сконвертировать документ (.doc/.odt). "
        "Пересохраните файл в .docx и загрузите снова."
    )
    state = _check_state(session_factory, check_id)
    assert state.status == "failed"
    assert state.error_code == "conversion_error"
    assert state.stage == "parse"
    assert _findings(session_factory, check_id) == []
    _assert_no_artifacts(storage_dir, check_id)


def _cjk_garbage_text() -> str:
    """Текст, который LibreOffice выдает за содержимое битого .doc из байтов «garbage».

    Байты декодируются в CJK-иероглифы (U+6761, U+7262, …): isalpha() считает
    их буквами, поэтому проверка доли букв и цифр такой текст проходит, а вот
    кириллицы и латиницы в нём нет. Длина — как у реальной конвертации
    (1054 символа на b"garbage" * 300), но в тесте достаточно 280.
    """
    return "\u6761\u7262\u6167\u6567\u6172\u6261\u6765" * 40


@pytest.mark.parametrize("suffix", [".doc", ".odt"])
def test_cjk_garbage_legacy_conversion_gets_conversion_error(
    pipeline_db, tmp_path: Path, monkeypatch, suffix: str
) -> None:
    """Конвертация в иероглифы — conversion_error, а не «успех» с CJK-текстом."""
    _engine, session_factory = pipeline_db
    source = tmp_path / f"ieroglify{suffix}"
    source.write_bytes(_ole_garbage_bytes() if suffix == ".doc" else _empty_odt_bytes())
    _install_legacy_conversion(monkeypatch, source, paragraphs=[_cjk_garbage_text()])
    storage_dir = tmp_path / "storage"
    check_id = _new_check(session_factory, storage_dir, source)

    result = run_check(check_id, session_factory, storage_dir)

    assert result.status == "failed"
    assert result.error_code == "conversion_error"
    assert result.error_message == (
        "Не удалось сконвертировать документ (.doc/.odt). "
        "Пересохраните файл в .docx и загрузите снова."
    )
    assert result.parse_mode == "docx_only"
    state = _check_state(session_factory, check_id)
    assert state.status == "failed"
    assert state.error_code == "conversion_error"
    assert state.stage == "parse"
    assert _findings(session_factory, check_id) == []
    _assert_no_artifacts(storage_dir, check_id)


def test_real_legacy_document_converted_by_lo_is_not_rejected(
    monkeypatch,
) -> None:
    """Настоящий 3.doc после конвертации — русский текст, проверка проходит."""
    from parser.docx import converter as converter_module

    import services.document_parsing as parsing

    source = MANUAL_TEST_DIR / "3.doc"
    converted = MANUAL_TEST_DIR / "3.docx"
    if not source.is_file() or not converted.is_file():
        pytest.skip("нет файлов backend/manual_test/3.doc и 3.docx")

    def fake_convert(path, *args, **kwargs):
        assert Path(path) == source
        return converter_module.ConversionResult(
            docx_path=converted,
            source_format="doc",
            converted_via_lo=True,
            tool="local:/usr/bin/soffice",
            duration_ms=7,
            lo_version="26.8.3.1",
        )

    monkeypatch.setattr(converter_module, "convert_to_docx", fake_convert)

    parsed = parsing.parse_document(source, mode="docx_only")

    assert parsed.parse_mode == "docx_only"


def test_legacy_conversion_with_symbols_still_completes(
    pipeline_db, tmp_path: Path, monkeypatch
) -> None:
    """Формулы и служебные символы не мешают: букв и цифр всё равно большинство."""
    _engine, session_factory = pipeline_db
    source = tmp_path / "formuly.doc"
    source.write_bytes(_ole_garbage_bytes())
    paragraphs = [
        "Расчёт показателей",
        "Сила давления вычисляется по формуле P = F ÷ S, где F — сила, "
        "а S — площадь поверхности; результат сравнивается с нормативом.",
        "Погрешность оценивается как δ = (x − x₀) ÷ x₀ × 100 %, "
        "допустимое отклонение не должно превышать пяти процентов.",
        "Вывод: при корректных исходных данных расчёт даёт устойчивый "
        "результат, который воспроизводится на контрольных примерах.",
    ]
    _install_legacy_conversion(monkeypatch, source, paragraphs=paragraphs)
    storage_dir = tmp_path / "storage"
    check_id = _new_check(session_factory, storage_dir, source)

    result = run_check(check_id, session_factory, storage_dir)

    assert result.status == "completed", result.error_message
    assert result.parse_mode == "docx_only"
    assert result.annotated_path == f"results/{check_id}/annotated.docx"


def test_native_docx_with_symbol_heavy_text_is_not_conversion_error(
    tmp_path: Path,
) -> None:
    """Проверка доли букв и цифр не применяется к нативному .docx."""
    from docx import Document

    import services.document_parsing as parsing

    source = tmp_path / "simvoly.docx"
    document = Document()
    document.add_paragraph(_byte_garbage_text())
    document.save(source)

    parsed = parsing.parse_document(source, mode="docx_only")

    assert parsed.parse_mode == "docx_only"
