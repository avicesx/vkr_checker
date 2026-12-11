"""Адаптер ML-конвейера: текст методички -> набор правил контракта 2.2.0.

Единственное место, где backend знает про каталог ``ML/``. Контракт тонкий::

    extract(text, model, base_url) -> dict  # {"ruleset": {...}|None, "extraction": {...}}

Внутри — настоящий ``ML/contract_extractor.ContractExtractor``: он режет текст
на смысловые чанки, спрашивает модель, собирает правила и валидирует набор.
Шаги «разобрать файл», «проверить набор» и «сохранить результат» живут в
:mod:`extraction.runner`, статусы и БД — в :mod:`extraction.job`.

Две особенности ML-кода, которые компенсирует адаптер:

* адрес Ollama API в ``ML/methodic_parser.py`` зашит как ``127.0.0.1:11434`` и
  пакет ``ollama`` не нужен, поэтому клиент собирается динамически поверх
  ``ContractOllamaClient`` и ходит по ``OLLAMA_BASE_URL`` обычным ``urllib``;
* ошибки недоступности Ollama ML-клиент перехватывает и превращает в строку
  ошибки чанка, поэтому наш клиент бросает :class:`ExtractionUnavailableError`
  (наследник ``Exception``), а не ``RuntimeError``.

Для тестов и локальной отладки без Ollama есть ``EXTRACTION_FAKE=1``:
:class:`FakeExtractor` возвращает детерминированный набор из строк методички.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .errors import (
    ExtractionError,
    ExtractionTimeoutError,
    ExtractionUnavailableError,
    GuidelineNotRecognizedError,
)

LOGGER = logging.getLogger(__name__)

#: Каталоги ML, которые проверяются по порядку, если ``EXTRACTION_ML_PATH`` не задан.
#: Локально: ``backend/extraction/ml_adapter.py`` -> ``<repo>/ML`` (parents[2]).
#: В образе extractor код лежит в ``/app``, поэтому ML доступен как ``/app/ML``
#: (parents[1] от ``/app/extraction`` и явный ``/app/ML``).
ML_DIR_CANDIDATES = (
    Path(__file__).resolve().parents[2] / "ML",
    Path(__file__).resolve().parents[1] / "ML",
    Path("/app/ML"),
)

#: Историческое имя первого кандидата (локальный репозиторий).
DEFAULT_ML_DIR = ML_DIR_CANDIDATES[0]

#: Адрес Ollama по умолчанию (локальная разработка; в compose — ``http://ollama:11434``).
DEFAULT_OLLAMA_BASE_URL = "http://localhost:11434"

#: Модель извлечения по умолчанию.
DEFAULT_EXTRACTION_MODEL = "qwen3.5:4b"

#: Значения ``EXTRACTION_FAKE``, включающие двойника LLM.
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})

#: Строка методички, похожая на требование: «1. …», «- …», «• …».
_RULE_LINE_RE = re.compile(r"^\s*(?:\d+[.)]|[-*•])\s+(?P<text>\S.*?)\s*$")

#: Кэш динамического класса клиента (ML-каталог грузится лениво, один раз).
_CLIENT_CLASSES: dict[str, type] = {}


def _env_flag(name: str) -> bool:
    """Истина, если переменная окружения задана как ``1/true/yes/on``."""
    return os.environ.get(name, "").strip().lower() in _TRUE_VALUES


def fake_mode() -> bool:
    """Включён ли режим двойника LLM (``EXTRACTION_FAKE=1``)."""
    return _env_flag("EXTRACTION_FAKE")


def ollama_base_url() -> str:
    """Адрес Ollama API из ``OLLAMA_BASE_URL`` без завершающего слэша."""
    value = os.environ.get("OLLAMA_BASE_URL", "").strip()
    return (value or DEFAULT_OLLAMA_BASE_URL).rstrip("/")


def extraction_model() -> str:
    """Модель извлечения из ``EXTRACTION_MODEL`` (по умолчанию ``qwen3.5:4b``)."""
    value = os.environ.get("EXTRACTION_MODEL", "").strip()
    return value or DEFAULT_EXTRACTION_MODEL


def ml_dir() -> Path:
    """Каталог ML: ``EXTRACTION_ML_PATH`` или первый существующий кандидат.

    Порядок кандидатов покрывает и локальное дерево (``<repo>/ML``), и образ
    extractor в compose (``/app/ML``), где ``backend`` скопирован в ``/app``.
    Если ни один каталог не найден, возвращается первый — вызывающий получит
    понятную ошибку ``extraction_unavailable``.
    """
    raw = os.environ.get("EXTRACTION_ML_PATH", "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    for candidate in ML_DIR_CANDIDATES:
        if candidate.is_dir():
            return candidate
    return DEFAULT_ML_DIR


def import_ml(module_name: str):
    """Импортирует модуль ML, добавляя его каталог в ``sys.path`` (как PYTHONPATH=/app/ML)."""
    directory = ml_dir()
    if not directory.is_dir():
        raise ExtractionUnavailableError(
            f"Каталог ML не найден: {directory}. Задайте PYTHONPATH=/app/ML "
            "или EXTRACTION_ML_PATH."
        )
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))
    return __import__(module_name)


def _connect_timeout() -> float:
    """Таймаут проверки доступности Ollama, секунды (``EXTRACTION_CONNECT_TIMEOUT``)."""
    raw = os.environ.get("EXTRACTION_CONNECT_TIMEOUT", "").strip()
    try:
        value = float(raw) if raw else 5.0
    except ValueError:
        value = 5.0
    return value if value > 0 else 5.0


def _request_timeout() -> float:
    """Таймаут одного запроса к Ollama (``EXTRACTION_REQUEST_TIMEOUT``, 300 с)."""
    raw = os.environ.get("EXTRACTION_REQUEST_TIMEOUT", "").strip()
    try:
        value = float(raw) if raw else 300.0
    except ValueError:
        value = 300.0
    return value if value > 0 else 300.0


def _is_rq_timeout(exc: BaseException) -> bool:
    """Является ли исключение таймаутом RQ (``job_timeout``)."""
    try:
        from rq.timeouts import JobTimeoutException
    except Exception:  # pragma: no cover - rq обязателен для воркера
        return False
    return isinstance(exc, JobTimeoutException)


def classify_ml_failure(exc: BaseException) -> ExtractionError:
    """Переводит исключение ML-конвейера в ошибку извлечения по его типу.

    Классификация намеренно опирается только на типы: текст исключения может
    содержать слова «model» или «http» и в ошибке валидации JSON, поэтому
    эвристики по подстрокам давали неверный код ``extraction_unavailable``.

    * :class:`ExtractionError` возвращается как есть;
    * таймаут RQ и :class:`TimeoutError` → ``timeout``;
    * :class:`ConnectionError`, :class:`urllib.error.URLError`, :class:`OSError`
      (сеть, отказ соединения, недоступный сокет) → ``extraction_unavailable``;
    * :class:`ValueError` (включая ошибки JSON и pydantic) → ответ модели не
      соответствует схеме → ``guideline_not_recognized``;
    * всё остальное — непредвиденный сбой конвейера (``internal_error``).
    """
    if isinstance(exc, ExtractionError):
        return exc
    if _is_rq_timeout(exc) or isinstance(exc, TimeoutError):
        return ExtractionTimeoutError(f"Извлечение прервано по таймауту: {exc}")
    if isinstance(exc, (ConnectionError, urllib.error.URLError, OSError)):
        return ExtractionUnavailableError(
            f"Сбой соединения с сервисом извлечения: {exc}"
        )
    if isinstance(exc, ValueError):
        return GuidelineNotRecognizedError(
            f"Ответ модели не соответствует схеме правил: {exc}"
        )
    return ExtractionError(f"ML-конвейер завершился ошибкой: {exc}")


def validate_ruleset(ruleset: dict[str, Any]) -> dict[str, Any]:
    """Проверяет набор правил моделью ML и возвращает сериализуемый словарь.

    :raises GuidelineNotRecognizedError: набор не соответствует контракту 2.2.0
        (неизвестный код, лишний ключ ``params``, дубль ``rule_id`` и т. п.).
    """
    contract_models = import_ml("contract_models")
    try:
        validated = contract_models.validate_ruleset(ruleset)
    except ValueError as exc:  # pydantic.ValidationError — наследник ValueError
        raise GuidelineNotRecognizedError(
            f"Набор правил не прошёл проверку контракта: {exc}"
        ) from exc
    return validated.model_dump(mode="json", exclude_none=True)


def extract(text: str, model: str, base_url: str) -> dict[str, Any]:
    """Извлекает правила из текста методички.

    :param text: плоский текст методички (уже без PDF/DOCX-обёртки).
    :param model: имя модели Ollama, например ``qwen3.5:4b``.
    :param base_url: адрес Ollama API, например ``http://ollama:11434``.
    :returns: словарь ``{"ruleset": dict|None, "extraction": dict}`` — тот же
        формат, что отдаёт ``ML/contract_extractor.py``.
    :raises ExtractionUnavailableError: Ollama недоступна или модели нет.
    :raises ExtractionTimeoutError: модель не ответила за отведённое время.
    :raises GuidelineNotRecognizedError: правил не нашлось или ответ не по схеме.
    """
    if fake_mode():
        return FakeExtractor().extract(text, model=model)
    return _extract_with_ml(text, model=model, base_url=base_url)


def _extract_with_ml(text: str, *, model: str, base_url: str) -> dict[str, Any]:
    """Настоящий прогон ML-конвейера с клиентом, привязанным к ``base_url``."""
    contract_extractor = import_ml("contract_extractor")
    client = contract_client(model=model, base_url=base_url)
    with tempfile.TemporaryDirectory(prefix="extraction-") as workdir:
        # ContractExtractor.parse принимает путь и сам извлекает текст; .txt —
        # штатный вход ML-парсера, поэтому текст не разбирается дважды.
        source = Path(workdir) / "guidelines.txt"
        source.write_text(text, encoding="utf-8")
        extractor = contract_extractor.ContractExtractor(
            model=model,
            client=client,
            cache_dir=workdir,
            no_cache=True,
            delta_extraction=False,
        )
        try:
            result = extractor.parse(str(source))
        except ExtractionError:
            raise
        except Exception as exc:  # тип определяет код ошибки, а не текст
            raise classify_ml_failure(exc) from exc

    if not isinstance(result, dict):
        raise GuidelineNotRecognizedError("ML вернул результат неизвестного формата")
    ruleset = result.get("ruleset")
    if not isinstance(ruleset, dict) or not ruleset.get("rules"):
        extraction = result.get("extraction") or {}
        raise GuidelineNotRecognizedError(
            "Модель не нашла ни одного правила в методичке "
            f"(чанков: {extraction.get('chunks_count', '?')})"
        )
    return result


class _OllamaClientMixin:
    """Подменяет транспорт и проверку доступности в ``ContractOllamaClient``.

    Разбор ответа, ``extract_candidates`` и ``_validate_candidate`` остаются
    из ML: там же лежат повторные попытки и проверка цитат. Собственный
    ``__init__`` не вызывает ML-инициализатор, который импортирует пакет
    ``ollama`` и смотрит только ``127.0.0.1:11434``.
    """

    def __init__(
        self,
        *,
        model: str,
        base_url: str,
        request_timeout_sec: float | None = None,
        num_ctx: int = 16384,
        num_predict: int = 4000,
        temperature: float = 0.1,
    ) -> None:
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.request_timeout_sec = int(request_timeout_sec or _request_timeout())
        self.num_ctx = num_ctx
        self.num_predict = num_predict
        self.temperature = temperature
        self._check_availability()

    # -- доступность ---------------------------------------------------
    def _api_url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    def _check_availability(self) -> None:
        """Проверяет, что Ollama отвечает и модель установлена."""
        url = self._api_url("/api/tags")
        try:
            with urllib.request.urlopen(url, timeout=_connect_timeout()) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise ExtractionUnavailableError(
                f"Ollama API вернула HTTP {exc.code} на {url}"
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise ExtractionUnavailableError(
                f"Ollama недоступна на {self.base_url}: {exc}"
            ) from exc

        installed = _installed_models(payload)
        if installed:
            requested = str(self.model).lower()
            if requested not in installed and f"{requested}:latest" not in installed:
                raise ExtractionUnavailableError(
                    f"Модель Ollama '{self.model}' не установлена. "
                    f"Выполните: ollama pull {self.model}. "
                    f"Доступные модели: {', '.join(sorted(installed))}"
                )

    # -- HTTP-вызов ----------------------------------------------------
    def _chat(
        self,
        prompt: str,
        response_schema: dict[str, Any] | None = None,
        num_predict: int | None = None,
        timeout_sec: int | None = None,
        temperature: float | None = None,
    ) -> str:
        """Отправляет запрос в ``/api/chat`` и возвращает ``message.content``."""
        if response_schema is None:
            response_schema = {"type": "object"}
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            "format": response_schema,
            "think": False,
            "keep_alive": "10m",
            "options": {
                "temperature": self.temperature if temperature is None else temperature,
                "num_ctx": self.num_ctx,
                "num_predict": self.num_predict if num_predict is None else num_predict,
            },
        }
        request = urllib.request.Request(
            self._api_url("/api/chat"),
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        timeout = self.request_timeout_sec if timeout_sec is None else timeout_sec
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                data = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:200]
            raise ExtractionUnavailableError(
                f"Ollama API вернула HTTP {exc.code}: {detail}"
            ) from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            text = str(reason).lower()
            if "timed out" in text or "timeout" in text:
                raise ExtractionTimeoutError(
                    f"Ollama не ответила за {timeout} секунд"
                ) from exc
            raise ExtractionUnavailableError(
                f"Сбой соединения с Ollama {self.base_url}: {reason}"
            ) from exc

        if data.get("done_reason") == "length":  # ML повторит запрос
            raise RuntimeError(
                "Ответ Ollama обрезан ограничением длины генерации (done_reason=length)"
            )
        message = data.get("message") or {}
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str):
            raise RuntimeError("Ollama API вернула ответ без message.content")
        return content


def contract_client_class() -> type:
    """Возвращает (и кэширует) класс клиента — наследник ML ``ContractOllamaClient``."""
    contract_extractor = import_ml("contract_extractor")
    module = contract_extractor.__name__
    if module not in _CLIENT_CLASSES:
        _CLIENT_CLASSES[module] = type(
            "OllamaContractClient",
            (_OllamaClientMixin, contract_extractor.ContractOllamaClient),
            {
                "__module__": __name__,
                "__doc__": "Клиент контрактного извлечения поверх OLLAMA_BASE_URL.",
            },
        )
    return _CLIENT_CLASSES[module]


def contract_client(*, model: str, base_url: str) -> Any:
    """Собирает клиент извлечения с адресом и таймаутами из окружения."""
    return contract_client_class()(model=model, base_url=base_url)


def _installed_models(payload: Any) -> set[str]:
    """Имена моделей из ответа ``/api/tags`` (dict или объект SDK)."""
    models = payload.get("models", []) if isinstance(payload, dict) else []
    installed: set[str] = set()
    for item in models:
        if isinstance(item, dict):
            name = item.get("model") or item.get("name")
        else:  # pragma: no cover - запасной путь для объектов SDK
            name = getattr(item, "model", None) or getattr(item, "name", None)
        if name:
            installed.add(str(name).lower())
    return installed


class FakeExtractor:
    """Детерминированный двойник LLM для тестов и ``EXTRACTION_FAKE=1``.

    Строки методички вида «1. …», «- …» или «• …» становятся правилами кода
    ``font`` с пустыми ``params`` (контракт 2.2.0 это допускает). Если таких
    строк нет, набор не создаётся — воркер пометит извлечение
    ``guideline_not_recognized``.
    """

    def extract(self, text: str, *, model: str = "fake") -> dict[str, Any]:
        rules: list[dict[str, Any]] = []
        for line in text.splitlines():
            match = _RULE_LINE_RE.match(line)
            if not match:
                continue
            rules.append(
                {
                    "rule_id": f"fake-rule-{len(rules) + 1}",
                    "code": "font",
                    "message": f"Требование: {match.group('text')}"[:500],
                    "params": {},
                }
            )
        ruleset = (
            {
                "ruleset_id": "fake-guideline",
                "ruleset_version": "0.1.0",
                "description": "Тестовый набор, собранный FakeExtractor без Ollama.",
                "rules": rules,
            }
            if rules
            else None
        )
        LOGGER.info(
            "FakeExtractor: правил %s, модель %s",
            len(rules),
            model,
            extra={"stage": "extract"},
        )
        return {
            "ruleset": ruleset,
            "extraction": {
                "format": "contract-2.2.0/1",
                "source_file": "guidelines.txt",
                "model": model,
                "text_length": len(text),
                "chunks_count": 1,
                "rules_count": len(rules),
                "processing_time_sec": 0.0,
                "llm_calls": 0,
                "llm_time_sec": 0.0,
                "validation_retries": 0,
                "chunk_splits": 0,
                "review_items": [],
                "status": "completed" if rules else "failed",
                "failed_chunks": (
                    []
                    if rules
                    else [{"title": "fake", "error": "В тексте нет строк-требований"}]
                ),
                "fake": True,
            },
        }
