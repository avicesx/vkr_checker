"""Имена файлов-артефактов проверки в каталоге результатов.

Пользовательские отчёты называются ``<stem>_report.md`` и
``<stem>_report.pdf``, где ``stem`` — безопасная основа имени загруженной
работы. Имя вычисляют и пайплайн (запись), и хранилище (скачивание), поэтому
файл всегда находится по одному и тому же имени, а техническое имя
``report.md`` остаётся за машиночитаемой версией.

Модуль намеренно не зависит от парсеров и БД: его импортируют и воркер, и
API-слой.
"""

from __future__ import annotations

from pathlib import Path, PurePosixPath

#: Символы, недопустимые в имени файла на Windows и в заголовке Content-Disposition.
_FORBIDDEN_NAME_CHARS = frozenset('/\\:*?"<>|')

#: Окончания имён пользовательских отчётов.
USER_REPORT_MARKDOWN_SUFFIX = "_report.md"
USER_REPORT_PDF_SUFFIX = "_report.pdf"
#: Прежнее публичное имя суффикса Markdown-отчёта.
USER_REPORT_SUFFIX = USER_REPORT_MARKDOWN_SUFFIX


def document_stem(thesis_filename: str | None) -> str:
    """Возвращает безопасную основу имени работы без каталогов и спецсимволов.

    Отбрасываются любые каталоги (в том числе после подмены ``\\`` на ``/``),
    расширение, непечатаемые и запрещённые в именах файлов символы; краевые
    пробелы и точки снимаются. Пустой результат заменяется на ``document``.
    """
    raw_name = PurePosixPath((thesis_filename or "").replace("\\", "/")).name
    stem = Path(raw_name).stem
    safe_stem = "".join(
        character
        for character in stem
        if character.isprintable() and character not in _FORBIDDEN_NAME_CHARS
    ).strip(" .")
    return safe_stem or "document"


def user_report_filename(thesis_filename: str | None) -> str:
    """Возвращает имя пользовательского Markdown-отчёта: ``<stem>_report.md``."""
    return f"{document_stem(thesis_filename)}{USER_REPORT_MARKDOWN_SUFFIX}"


def user_report_pdf_filename(thesis_filename: str | None) -> str:
    """Возвращает имя пользовательского PDF-отчёта: ``<stem>_report.pdf``."""
    return f"{document_stem(thesis_filename)}{USER_REPORT_PDF_SUFFIX}"
