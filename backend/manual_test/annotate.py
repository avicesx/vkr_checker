"""CLI аннотатора: один документ за запуск, счётчики в stdout.

Запуск из каталога ``backend``::

    python manual_test/annotate.py "путь/к/работе.docx" --ruleset urgpu
    python manual_test/annotate.py "путь/к/работе.pdf" --parsed-json out/parse.json
    python manual_test/annotate.py "работа.docx" --granularity block -o out/annotated.docx

Путь к документу и выходной файл — единственное, что нужно помнить: набор правил
по умолчанию базовый, копия кладётся в ``out/annotation/``, режим аннотации —
``TABLE`` с комментарием-сводкой на первом абзаце. ``--parsed-json`` позволяет
аннотировать уже разобранный документ, не повторяя конвертер. Скрипт печатает
нарушения, размещённые и неразмещённые находки, число групп и комментариев и
явно показывает потери — CLI не должен скрывать, что что-то не легло на место.
"""
from __future__ import annotations

import argparse
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Optional, Sequence

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from annotation.models import AnnotationError, AnnotationOptions, AnnotationResult
from parser.core.schema import ParsedDocument
from services.annotation import annotate_document, options_from_mapping, resolve_ruleset
from services.document_parsing import DocumentParsingError

DEFAULT_OUT_DIR = BACKEND_ROOT / "out" / "annotation"


def build_parser() -> argparse.ArgumentParser:
    """Описывает аргументы командной строки."""
    parser = argparse.ArgumentParser(
        prog="annotate.py",
        description="Ставит комментарии Word (DOCX) или подсветку (PDF) в местах нарушений.",
    )
    parser.add_argument("document", type=Path, help="исходный .docx или .pdf")
    parser.add_argument(
        "-o",
        "--out",
        type=Path,
        help="куда сохранить размеченную копию (по умолчанию out/annotation/)",
    )
    parser.add_argument(
        "--parsed-json",
        type=Path,
        help="готовый JSON разбора (ParsedDocument) — разбор не повторяется",
    )
    parser.add_argument(
        "--ruleset",
        default="base",
        help="base, профиль вуза (urgpu, mpgu, urfu) или путь к JSON-набору правил",
    )
    parser.add_argument(
        "--parse-mode",
        choices=("auto", "docx_only", "pdf_only", "docx_pdf"),
        default=None,
        help="режим разбора; по умолчанию выводится из суффикса",
    )
    parser.add_argument(
        "--granularity",
        choices=("table", "block"),
        default="table",
        help="TABLE — комментарий на таблицу/абзац, BLOCK — на каждый блок",
    )
    parser.add_argument(
        "--summary-mode",
        choices=("comment_on_first", "insert_block"),
        default="comment_on_first",
        help="куда девать замечания без адреса",
    )
    parser.add_argument(
        "--existing-comments",
        choices=("skip", "replace"),
        default="skip",
        help="что делать с прежними комментариями автора",
    )
    parser.add_argument("--author", default=None, help="автор комментариев")
    parser.add_argument("--initials", default=None, help="инициалы автора")
    parser.add_argument(
        "--max-comment-chars",
        type=int,
        default=None,
        help="предел длины одного комментария (по умолчанию 1200)",
    )
    return parser


def load_parsed_json(path: Path) -> ParsedDocument:
    """Читает ``ParsedDocument`` из JSON, сохранённого ``parse_to_json_file``."""
    return ParsedDocument.model_validate_json(path.read_text(encoding="utf-8"))


def default_out_path(document: Path) -> Path:
    """Копия по умолчанию: ``out/annotation/<имя>.annotated.<суффикс>``."""
    return DEFAULT_OUT_DIR / f"{document.stem}.annotated{document.suffix}"


def format_report(
    result: AnnotationResult,
    *,
    source: Path,
    ruleset_label: str,
    elapsed: float,
) -> str:
    """Собирает человекочитаемый отчёт о прогоне."""
    lines = [
        f"Документ: {source.name}",
        f"Правила: {ruleset_label}",
        f"Нарушений: {result.findings_total}",
        f"Размещено: {result.findings_anchored}",
        f"Без точного места: {result.findings_unplaced}",
    ]
    if result.unplaced:
        reasons = Counter(item.reason or "unknown" for item in result.unplaced)
        detail = ", ".join(f"{reason} ({count})" for reason, count in reasons.most_common())
        lines.append(f"  причины: {detail}")
    lines.extend(
        [
            f"Групп: {len(result.groups)}",
            f"Комментариев/аннотаций: {result.comments_added}",
            f"Потерь: {result.losses}",
            f"Файл: {result.out_path}",
            f"Время: {elapsed:.2f} с",
        ]
    )
    for warning in result.warnings:
        lines.append(f"Предупреждение: {warning}")
    return "\n".join(lines)


def _options_from_args(args: argparse.Namespace) -> AnnotationOptions:
    """Переводит аргументы CLI в ``AnnotationOptions`` (None-поля не передаются)."""
    payload = {
        "granularity": args.granularity,
        "summary_mode": args.summary_mode,
        "existing_comments": args.existing_comments,
    }
    if args.author is not None:
        payload["author"] = args.author
    if args.initials is not None:
        payload["initials"] = args.initials
    if args.max_comment_chars is not None:
        payload["max_comment_chars"] = args.max_comment_chars
    return options_from_mapping(payload)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Точка входа CLI; возвращает код выхода (0 — успех)."""
    parser = build_parser()
    args = parser.parse_args(argv)

    source: Path = args.document
    if not source.is_file():
        print(f"файл не найден: {source}", file=sys.stderr)
        return 2
    if source.suffix.lower() not in (".docx", ".pdf"):
        print(f"формат {source.suffix or '<без суффикса>'} не поддерживается: нужен .docx или .pdf",
              file=sys.stderr)
        return 2

    parsed: Optional[ParsedDocument] = None
    if args.parsed_json is not None:
        if not args.parsed_json.is_file():
            print(f"файл разбора не найден: {args.parsed_json}", file=sys.stderr)
            return 2
        try:
            parsed = load_parsed_json(args.parsed_json)
        except Exception as exc:  # noqa: BLE001 — CLI показывает причину, а не traceback
            print(f"не удалось прочитать JSON разбора {args.parsed_json}: {exc}", file=sys.stderr)
            return 2

    try:
        ruleset = resolve_ruleset(args.ruleset)
        options = _options_from_args(args)
    except (AnnotationError, ValueError) as exc:
        print(f"неверные параметры: {exc}", file=sys.stderr)
        return 2

    out_path = args.out or default_out_path(source)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    started = time.perf_counter()
    try:
        result = annotate_document(
            str(source),
            str(out_path),
            parsed=parsed,
            ruleset=ruleset,
            parse_mode=args.parse_mode,
            options=options,
        )
    except (AnnotationError, DocumentParsingError, FileNotFoundError, ValueError, RuntimeError) as exc:
        print(f"ошибка аннотации: {exc}", file=sys.stderr)
        return 1
    elapsed = time.perf_counter() - started

    label = f"{ruleset.ruleset_id} {ruleset.ruleset_version}"
    print(format_report(result, source=source, ruleset_label=label, elapsed=elapsed))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
