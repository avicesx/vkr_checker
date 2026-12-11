"""Ошибки извлечения правил: код каталога ``app.errors`` + технические детали.

Пользователь видит русское сообщение из :mod:`app.errors` и подсказку
``error_next_step``, которую API добавляет по коду. Технические подробности
(трейсбек, адрес Ollama, ответ модели) остаются в логе воркера и в атрибуте
:attr:`ExtractionError.technical`.

Классы наследуются от :class:`Exception`, а не от ``RuntimeError``,
``TimeoutError`` или ``ValueError``: ML-клиент перехватывает эти три типа и
превращает их в строку ошибки чанка. Наши ошибки должны пролетать сквозь него
до воркера, иначе «Ollama недоступна» превратится в «методичка не распознана».
"""

from __future__ import annotations

from app.errors import DEFAULT_ERROR_CODE, error_message


class ExtractionError(Exception):
    """Базовая ошибка конвейера извлечения с кодом из ``app.errors``."""

    code: str = DEFAULT_ERROR_CODE

    def __init__(self, technical: str = "", *, message: str | None = None) -> None:
        self.error_code = self.code
        self.error_message = message or error_message(self.code)
        self.technical = technical or self.error_message
        super().__init__(self.technical)


class GuidelineNotRecognizedError(ExtractionError):
    """Методичка прочитана, но правил в ней не нашлось (или ответ не по схеме)."""

    code = "guideline_not_recognized"


class GuidelineParseError(ExtractionError):
    """Файл методички не удалось прочитать: повреждён или формат не поддержан."""

    code = "parse_error"


class EncryptedGuidelineError(ExtractionError):
    """Методичка защищена паролем — разобрать её без пароля нельзя."""

    code = "encrypted_docx"


class ExtractionUnavailableError(ExtractionError):
    """Ollama недоступна или нужная модель не установлена."""

    code = "extraction_unavailable"


#: Текст таймаута извлечения: каталог ``app.errors`` говорит о проверке ВКР,
#: поэтому у извлечения своя формулировка (код ошибки остаётся общий — ``timeout``).
EXTRACTION_TIMEOUT_MESSAGE = (
    "Извлечение правил заняло слишком много времени и было остановлено. "
    "Попробуйте ещё раз; если методичка очень большая, разделите её на части."
)


class ExtractionTimeoutError(ExtractionError):
    """Извлечение не уложилось в отведённое время."""

    code = "timeout"

    def __init__(self, technical: str = "", *, message: str | None = None) -> None:
        super().__init__(
            technical,
            message=message or EXTRACTION_TIMEOUT_MESSAGE,
        )
