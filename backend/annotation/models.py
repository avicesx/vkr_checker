"""Модели ядра аннотаций: параметры прогона, группы находок и результат.

Ядро не зависит от формата документа: DOCX-писатель и PDF-писатель получают
один и тот же ``AnnotationOptions`` и возвращают один и тот же
``AnnotationResult``. Модели собраны на dataclasses, а не на pydantic: пакет
``annotation`` импортируется без python-docx, PyMuPDF и схем парсера, поэтому
его можно поднять в воркере, в тестах и в песочнице.

Нарушения принимаются как есть из ``rule_engine.findings``: ядро читает только
поля, нужные для адреса и текста (``code``, ``severity``, ``message``,
``quote``, ``expected_text``, ``found_text``, ``location.block_id``,
``location.page_start_est``). Этого достаточно и для объекта ``Violation``, и
для его сериализованной копии, поэтому форматный слой не обязан тянуть движок.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

__all__ = [
    "AnnotationError",
    "EXISTING_COMMENTS_MODES",
    "EXISTING_COMMENTS_REPLACE",
    "EXISTING_COMMENTS_SKIP",
    "REASON_EMPTY_ANCHOR",
    "REASON_NO_BLOCK_ID",
    "REASON_UNRESOLVED_ADDRESS",
    "AnnotationGroup",
    "AnnotationOptions",
    "AnnotationResult",
    "Granularity",
    "SummaryMode",
    "UncheckedRule",
    "UnplacedFinding",
    "block_id_of",
    "code_of",
    "message_of",
    "page_of",
    "text_value",
]


class AnnotationError(RuntimeError):
    """Ошибка аннотации: неподдерживаемый формат или недоступный писатель.

    Отдельный тип нужен API и воркеру, чтобы отличать «документ нельзя
    аннотировать» от падения парсера или движка правил.
    """


class Granularity(str, Enum):
    """Во что превращается группа находок: в комментарий к блоку или к таблице.

    ``BLOCK`` — максимальная точность: отдельный комментарий на каждый абзац
    или ячейку таблицы. ``TABLE`` (по умолчанию) — находки в ячейках одной
    таблицы собираются в один комментарий, чтобы документ с 300 нарушенными
    ячейками не превращался в 300 комментариев.
    """

    BLOCK = "block"
    TABLE = "table"


class SummaryMode(str, Enum):
    """Как размещать замечания без точного места в начале документа.

    ``COMMENT_ON_FIRST`` (по умолчанию) — комментарий к первому абзацу тела:
    текст документа не меняется, нумерация страниц не сдвигается.
    ``INSERT_BLOCK`` — отдельный абзац-сводка в начале тела; даёт видимый текст,
    но сдвигает страницы на единицу, поэтому включается осознанно.
    """

    COMMENT_ON_FIRST = "comment_on_first"
    INSERT_BLOCK = "insert_block"


#: Существующие комментарии автора не трогаем, только предупреждаем.
EXISTING_COMMENTS_SKIP = "skip"
#: Удаляем только свои комментарии и добавляем заново; чужие не трогаем.
EXISTING_COMMENTS_REPLACE = "replace"
EXISTING_COMMENTS_MODES = frozenset({EXISTING_COMMENTS_SKIP, EXISTING_COMMENTS_REPLACE})

#: У нарушения нет ``block_id``: адресовать не к чему (документные проверки).
REASON_NO_BLOCK_ID = "no_block_id"
#: Адрес есть, но форматный слой не нашёл его в документе (рассинхронизация).
REASON_UNRESOLVED_ADDRESS = "unresolved_address"
#: Блок найден, но в нём нет текста, к которому можно прицепить комментарий,
#: и рядом нет подходящего непустого блока.
REASON_EMPTY_ANCHOR = "empty_anchor"


def text_value(value: Any) -> str:
    """Строковое значение поля: поддерживает Enum и ``None`` без сюрпризов.

    ``code`` и ``severity`` сейчас объявлены как строковые литералы, но модель
    не должна падать, если движок однажды отдаст ``str``-enum: у enum берётся
    ``value``, остальное приводится к строке.
    """
    if value is None:
        return ""
    return str(getattr(value, "value", value))


def block_id_of(violation: Any) -> Optional[str]:
    """Адрес находки (``location.block_id``) или ``None``, если адреса нет."""
    location = getattr(violation, "location", None)
    block_id = getattr(location, "block_id", None)
    return text_value(block_id).strip() or None


def page_of(violation: Any) -> Optional[int]:
    """Страница находки: начало адреса, иначе конец; ``None``, если неизвестна."""
    location = getattr(violation, "location", None)
    for attribute in ("page_start_est", "page_end_est"):
        value = getattr(location, attribute, None)
        if value is None:
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return None


def code_of(violation: Any) -> str:
    """Код вида проверки находки (``rule_type.code``)."""
    return text_value(getattr(violation, "code", ""))


def message_of(violation: Any) -> str:
    """Сообщение находки без ведущих и хвостовых пробелов."""
    return text_value(getattr(violation, "message", "")).strip()


@dataclass(frozen=True)
class AnnotationGroup:
    """Находки, которые получат один комментарий (или одну подсветку в PDF).

    ``key`` — ключ группы: ``block_id`` в режиме ``BLOCK`` либо ``tbl_NNNN`` для
    таблицы в режиме ``TABLE``. ``anchor_block_id`` — адрес блока, к которому
    писатель цепляет комментарий; это всегда адрес первой находки группы, уже
    проверенный резолвером. ``table_id`` заполнен, если группа относится к
    таблице (в режиме ``BLOCK`` — если сам блок находится в ячейке).
    """

    key: str
    anchor_block_id: str
    findings: Tuple[Any, ...]
    granularity: Granularity = Granularity.TABLE
    table_id: Optional[str] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "findings", tuple(self.findings))

    @property
    def is_table(self) -> bool:
        """True, если группа описывает находки в таблице."""
        return self.table_id is not None

    @property
    def block_ids(self) -> Tuple[str, ...]:
        """Адреса всех находок группы в порядке появления."""
        return tuple(block_id_of(finding) or "" for finding in self.findings)

    @property
    def codes(self) -> Tuple[str, ...]:
        """Коды всех находок группы в порядке появления."""
        return tuple(code_of(finding) for finding in self.findings)


@dataclass(frozen=True)
class UnplacedFinding:
    """Находка, которой не нашлось места в документе.

    Такие находки не теряются: форматный слой собирает их в сводку в начале
    документа. ``reason`` — одна из констант ``REASON_*``; ``page`` может быть
    ``None``, если страница неизвестна (документные проверки).
    """

    code: str
    message: str
    page: Optional[int] = None
    reason: str = REASON_NO_BLOCK_ID

    def __post_init__(self) -> None:
        if self.page is not None:
            object.__setattr__(self, "page", int(self.page))


@dataclass(frozen=True)
class UncheckedRule:
    """Правило, которое автоматически не проверялось в этом разборе.

    Это не находка: подсвечивать нечего, поэтому ``unchecked`` уходят в сводку
    отдельным списком. ``reason`` — ``'format_limit'`` (формат не хранит
    свойство) или ``'no_objects'`` (в документе нечего проверять); ``name`` —
    человеческое название правила, ``text`` — формулировка из
    ``rule_engine.verification.unchecked_hint`` (общий источник для отчёта и
    аннотации, чтобы текст не расходился).
    """

    rule_id: str
    name: str
    reason: str = "format_limit"
    code: str = ""
    text: str = ""


@dataclass(frozen=True)
class AnnotationOptions:
    """Параметры аннотации, общие для DOCX и PDF.

    ``existing_comments`` принимает ``'skip'`` (по умолчанию: свои комментарии
    не трогаем, возвращаем предупреждение) или ``'replace'`` (удаляем только
    комментарии автора и ставим заново; чужие не трогаем).
    """

    granularity: Granularity = Granularity.TABLE
    summary_mode: SummaryMode = SummaryMode.COMMENT_ON_FIRST
    author: str = "Нормоконтроль"
    initials: str = "НК"
    max_comment_chars: int = 1200
    existing_comments: str = EXISTING_COMMENTS_SKIP

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "granularity", _coerce_enum(Granularity, self.granularity, "granularity")
        )
        object.__setattr__(
            self, "summary_mode", _coerce_enum(SummaryMode, self.summary_mode, "summary_mode")
        )
        existing = text_value(self.existing_comments).strip().lower()
        if existing not in EXISTING_COMMENTS_MODES:
            raise ValueError(
                "existing_comments: ожидается 'skip' или 'replace', "
                f"получено {self.existing_comments!r}"
            )
        object.__setattr__(self, "existing_comments", existing)
        if int(self.max_comment_chars) < 2:
            raise ValueError(
                "max_comment_chars: нужен предел не меньше 2 знаков с учётом «…», "
                f"получено {self.max_comment_chars!r}"
            )
        object.__setattr__(self, "max_comment_chars", int(self.max_comment_chars))


def _coerce_enum(enum_type: type, value: Any, field_name: str) -> Any:
    """Принимает и член enum, и его строковое значение (в любом регистре)."""
    if isinstance(value, enum_type):
        return value
    text = text_value(value).strip()
    for candidate in (text.lower(), text.upper()):
        try:
            return enum_type(candidate)
        except ValueError:
            continue
    allowed = ", ".join(member.value for member in enum_type)
    raise ValueError(f"{field_name}: ожидается одно из {allowed}; получено {value!r}")


@dataclass
class AnnotationResult:
    """Итог прогона аннотатора — один и тот же для DOCX и PDF.

    ``comments_added`` — сколько комментариев (в PDF — аннотаций) добавлено,
    включая сводку, если она создавалась. ``groups`` — группы, получившие
    комментарий; ``unplaced`` — находки, ушедшие в сводку. Инвариант:
    ``findings_anchored + findings_unplaced == findings_total``; ``losses``
    показывает, сколько находок потеряно, и должен быть нулём.

    ``kind_counts`` — счётчики находок по типу (``error``/``warning``/
    ``advice``), ``unchecked`` — правила, которые в этом разборе не
    проверялись (они не находки и в ``findings_total`` не входят).
    """

    out_path: str
    comments_added: int = 0
    findings_anchored: int = 0
    findings_unplaced: int = 0
    findings_total: int = 0
    groups: List[AnnotationGroup] = field(default_factory=list)
    unplaced: List[UnplacedFinding] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    kind_counts: Dict[str, int] = field(default_factory=dict)
    unchecked: List[UncheckedRule] = field(default_factory=list)
    parse_mode: str = ""

    def __post_init__(self) -> None:
        self.out_path = text_value(self.out_path)
        self.kind_counts = {
            text_value(kind): int(count) for kind, count in (self.kind_counts or {}).items()
        }

    @property
    def error_count(self) -> int:
        """Сколько находок-ошибок попало в аннотацию."""
        return int(self.kind_counts.get("error", 0))

    @property
    def warning_count(self) -> int:
        """Сколько находок-предупреждений попало в аннотацию."""
        return int(self.kind_counts.get("warning", 0))

    @property
    def advice_count(self) -> int:
        """Сколько находок-советов попало в аннотацию."""
        return int(self.kind_counts.get("advice", 0))

    @property
    def unchecked_count(self) -> int:
        """Сколько правил не проверялось автоматически."""
        return len(self.unchecked)

    @property
    def losses(self) -> int:
        """Сколько находок не попало ни в комментарии, ни в сводку."""
        return self.findings_total - self.findings_anchored - self.findings_unplaced

    @property
    def is_complete(self) -> bool:
        """True, если ни одна находка не потерялась."""
        return self.losses == 0
