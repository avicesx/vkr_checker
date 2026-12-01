## Установка

```bash
pip install -r requirements.txt
```


## Старт

```bash
# 1. Извлечь правила из методички (PDF или DOCX)
python contract_extractor.py методичка.pdf --model qwen3.5:4b --num-predict 8000 --output ext.json
# Тихий режим: только прогресс чанков и имя результата
python contract_extractor.py методичка.pdf --model qwen3.5:4b --quiet -o ext.json

# 3. Проверить ВКР: детерминированные правила (движок) + смысловые (LLM)
python run_engine_check.py ВКР_parsed.json --rules ext.json --fix-bibliography -o report.json
python semantic_check.py ВКР_parsed.json --rules ext.json --model qwen3.5:4b -o semantic.json

# 4. Разобрать ВКР (DOCX или PDF) в JSON для проверки
python docx_parser.py ВКР.docx
```

## Устройство

 `contract_extractor.py` - Экстрактор: чанкинг по заголовкам, промт с реестром кодов, валидация Pydantic, проверка цитат, дедупликация, оценка уверенности `--confidence-runs` - адаптивные retry, дельта-извлечение редакций, кэш, реестр версий методичек. 
 `contract_models.py` - Pydantic-модели контракта 2.2.0 (49 кодов, 215 params; `extra="forbid"`). 
 `guideline_registry.py` - Реестр методичек: content_hash, exact-match, редакция/выжимка/новый документ, diff абзацев, хранение наборов правил (SQLite).  
 `semantic_check.py` - Смысловые LLM-проверки ВКР по требованиям без кода
 `run_engine_check.py` - Проверка ВКР движком backend'а (профили вузов / файл правил; `--fix-bibliography` для PDF-разбора). 
 `fix_pdf_bibliography.py`  Временная доразметка списка литературы pdf_only-разбора. 
 `docx_parser.py`  Обёртка над парсером backend'а (DOCX/PDF → `*_parsed.json`). 
 `hybrid_pipeline.py`, `contract_to_legacy.py`, `methodic_parser.py`, `models.py`, `rule_types.py`  старый контур ранней итерации (проверка ВКР локальными чекерами)

## Тесты

```bash
cd ML && python -m pytest tests -q     # 186 тестов
```

Тесты запускаются из каталога `ML` и входят в CI отдельным заданием
`.github/workflows/tests.yml` (job `ml-tests`): для них достаточно
`backend/requirements-dev.txt` — Ollama и pdfplumber нужны только при живом
извлечении и разборе PDF, тесты их не вызывают.

## Контракт формата

Единый источник — `RULES_CONTRACT.md` в корне репозитория. Из него
генерируется `contract_registry.py`:

```bash
python build_contract_registry.py
```

Расхождение реестра с контрактом ловит `tests/test_contract_models.py`.

## Что не хранится в репозитории

Результаты прогонов — `*_parsed.json` (разбор ВКР), `ext_*.json` (извлечённые
наборы правил), `report_*_union.json` (отчёты проверки) и
`schemas/*.schema.json` — в `.gitignore`: их получают запуском скриптов.

## Заметки

- Кэш извлечения — `.methodic_cache/` (переиспользование по content_hash +
  отпечатку промта/модели; `--no-cache` для полного перепрогона).
- Модель по умолчанию — `qwen3.5:4b` в Ollama; при смене модели кэш
  не мешает (ключ кэша учитывает модель).
- При нехватке VRAM: `--num-ctx 8192` (промт с реестром ~8.5k токенов).
