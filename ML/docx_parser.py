import sys
import argparse
from pathlib import Path

# Добавляем корень проекта в путь, чтобы импортировать backend
sys.path.insert(0, str(Path(__file__).parent))

# Пакет parser использует абсолютные импорты от корня backend/ (см. его README),
# поэтому backend добавляется в sys.path — как при запуске их тестов.
_BACKEND_DIR = str(Path(__file__).parent.parent / "backend")
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

try:
    from parser.docx import parse_docx_to_json_file, parse_any_to_json_file
    ADVANCED_PARSER_AVAILABLE = True
except ImportError as e:
    ADVANCED_PARSER_AVAILABLE = False
    print(f"[ERROR] Не удалось импортировать парсер из backend/parser/: {e}")
    print("Убедитесь, что папка backend/ обновлена (см. backend_backup_*.zip для отката).")
    sys.exit(1)


def main():
    parser = argparse.ArgumentParser(description="Парсер ВКР (профессиональный конвейер)")
    parser.add_argument("input", help="Путь к файлу (.docx, .doc, .rtf, .odt, .pdf)")
    parser.add_argument("--output", "-o", help="Выходной JSON (по умолчанию <имя>_parsed.json)")
    parser.add_argument("--pdf", help="Путь к эталонному PDF для точной пагинации DOCX")
    parser.add_argument("--backend", default="auto", choices=["auto", "docker", "local"],
                        help="Backend конвертации legacy")

    args = parser.parse_args()
    input_path = Path(args.input)

    if not input_path.exists():
        print(f"[ERROR] Файл не найден: {input_path}")
        sys.exit(1)

    output_path = Path(args.output) if args.output else input_path.with_name(f"{input_path.stem}_parsed.json")
    output_path.parent.mkdir(parents=True, exist_ok=True)

    # PDF разбирается автономным PDF-парсером (backend/parser/pdf): точные
    # страницы и вёрстка, без конвертации и LibreOffice.
    if input_path.suffix.lower() == ".pdf":
        from parser.pdf import parse_pdf
        print("=" * 70)
        print(" ПАРСИНГ ВКР ИЗ PDF (режим pdf_only)")
        print("=" * 70)
        doc = parse_pdf(input_path)
        output_path.write_text(doc.model_dump_json(indent=2), encoding="utf-8")
        print(f"\n   ✓ Парсинг завершён: {output_path}")
        sys.exit(0)

    print("=" * 70)
    print(" ЗАПУСК ПРОФЕССИОНАЛЬНОГО ПАРСЕРА ВКР")
    print("=" * 70)
    print(f"   Вход: {input_path}")
    print(f"   Выход: {output_path}")
    print(f"   PDF: {args.pdf or 'не указан (будет геометрическая оценка)'}")

    try:
        if input_path.suffix.lower() == ".docx":
            doc = parse_docx_to_json_file(
                docx_path=input_path,
                output_json_path=output_path,
                pdf_path=args.pdf,
            )
        else:
            doc = parse_any_to_json_file(
                input_path=input_path,
                output_json_path=output_path,
                pdf_path=args.pdf,
                backend=args.backend,
            )

        print(f"\n   Парсинг завершён!")
        print(f"   • Блоков (абзацы+таблицы): {len(doc.blocks)}")
        print(f"   • Секций: {len(doc.sections)}")
        print(f"   • Рисунков: {len(doc.cross_ref_index.figures)}")
        print(f"   • Таблиц: {len(doc.cross_ref_index.tables)}")
        print(f"   • Источников в библиографии: {len(doc.cross_ref_index.bibliography)}")
        print(f"   • Аномалий (правки/комменты): {len(doc.anomalies.unaccepted_track_changes) + len(doc.anomalies.leftover_comments)}")

    except Exception as e:
        print(f"\n   Ошибка парсинга: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)

    print(f"\n   Результат сохранён: {output_path}")
    print("=" * 70)


if __name__ == "__main__":
    main()