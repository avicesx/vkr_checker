# Конвейер извлечения правил из методички

Этот документ описывает фоновую обработку `POST /api/v1/extractions`: как
методичка превращается в набор правил, какие статусы и ошибки видит
пользователь, сколько это может длиться и где смотреть логи.

## Схема обработки

1. API принимает файл методички (`.docx` или `.pdf`, до 100 МиБ), кладёт его в
   `<UPLOAD_STORAGE_DIR>/extractions/<id>/guidelines.<ext>` и создаёт строку в
   таблице `extraction_job` со статусом `queued`.
2. API ставит задачу `app.extraction_jobs.run_extraction_job` в очередь RQ
   `extractions` с `job_id = extraction_id` и таймаутом `EXTRACTION_TIMEOUT`.
   Повторов у задачи нет: повторное извлечение — это новый `POST`, а не ретрай
   старого.
3. Воркер `extractor` берёт задачу, переводит строку в `processing`,
   увеличивает `attempts` и проходит четыре этапа:

| Этап (`stage`) | Что происходит |
| --- | --- |
| `parse_guidelines` | Читает текст методички: DOCX — через `ML/methodic_parser.py`, PDF — через `pdfplumber` (запасной вариант — `pymupdf`). Зашифрованный или повреждённый файл сразу даёт понятную ошибку. |
| `extract` | Отправляет текст в Ollama (`OLLAMA_BASE_URL`, модель `EXTRACTION_MODEL`) через `ML/contract_extractor.py` и получает JSON по контракту `RULES_CONTRACT.md`. |
| `validate` | Проверяет ответ по схеме `ML/contract_models.py` и нормализует правила. |
| `save` | Атомарно пишет `result.json` в каталог извлечения, регистрирует `Guideline`, `RuleSet` и `Rule` в PostgreSQL (идемпотентно по хешу текста и содержимому правил) и заполняет `ruleset_id`, `rules_count`, `result_path`. Извлечённый набор получает статус `review`; проверка по нему возможна только после подтверждения правил и набора (см. `services/README.md`). |

4. Успех — статус `completed`; `GET /api/v1/extractions/{id}/result` отдаёт
   `result.json` как вложение. Любая ошибка — `failed` с `error_code`,
   `error_message` и подсказкой `error_next_step`.

Код конвейера разложен так:

| Файл | Ответственность |
| --- | --- |
| `extraction/runner.py` | Этапы `parse_guidelines`, `extract_rules`, `validate_ruleset`, `save_result`; не знает про БД и статусы. |
| `extraction/ml_adapter.py` | Единственная точка контакта с ML: `extract(text, model, base_url) -> dict`, `validate_ruleset(ruleset)`, `import_ml(module)`. Тесты подменяют его `FakeExtractor`. |
| `extraction/errors.py` | Ошибки конвейера с кодами из `app.errors` и техническими деталями для лога. |
| `app/extraction_jobs.py` | RQ-job: статусы, стадии, `attempts`, `failed`/`completed`, колбэк таймаута `mark_extraction_failure`. |
| `api/extraction_store.py` | Файлы методички и результата, границы хранилища. |

ML-адаптер намеренно тонкий: он не меняет статусы, не пишет в БД и не решает,
что считать успехом. Всё это — в `runner.py` и `app/extraction_jobs.py`.

## Статусы

| `status` | `status_label` | Что значит |
| --- | --- | --- |
| `queued` | в очереди | файл сохранён, задача ждёт воркер |
| `processing` | в работе | воркер разбирает методичку; `stage` показывает этап |
| `completed` | готово | `result.json` готов, `rules_count` заполнен |
| `failed` | ошибка | смотрите `error_code`, `error_message`, `error_next_step` |

## Таймауты

| Переменная | По умолчанию | Что ограничивает |
| --- | --- | --- |
| `EXTRACTION_TIMEOUT` | `10800` с (3 ч) | `job_timeout` задачи RQ; по истечении RQ прерывает воркер, а `mark_extraction_failure` ставит терминальный `failed` с кодом `timeout`. |
| `EXTRACTION_REQUEST_TIMEOUT` | `300` с | один запрос к Ollama (один чанк текста). |
| `EXTRACTION_CONNECT_TIMEOUT` | `5` с | проверка доступности Ollama перед извлечением. |

`stop_grace_period` сервиса `extractor` — 10860 секунд: чуть больше
`EXTRACTION_TIMEOUT`, чтобы при `docker compose stop` RQ успел корректно
завершить текущую задачу и не оставить строку в `processing`. Поэтому
остановка воркера во время долгого извлечения может занять до трёх часов;
если это неприемлемо, уменьшите `EXTRACTION_TIMEOUT` — тогда уменьшится и
время ожидания (но не наоборот: grace-период должен быть больше таймаута).
Таймаут задачи не ретраится: после трёх часов ожидания пользователь получает
`failed`/`timeout` и запускает извлечение заново через новый `POST`.

Если воркер погиб жёстко (OOM, `SIGKILL`, `AbandonedJobError`), RQ не вызывает
`mark_extraction_failure`, и строка могла бы навсегда остаться в `processing`.
Поэтому воркер `extractions` при старте и далее раз в `REAPER_INTERVAL`
(по умолчанию 60 с) запускает `app.extraction_jobs.reap_stale_extractions_job`:
он закрывает `processing`-строки старше `EXTRACTION_TIMEOUT` как `failed` с
кодом `timeout` (fenced UPDATE по `id + status + started_at`, лог
`stage=reaper`) и не возвращает их в очередь. Порог берётся из
`extraction_timeout()`, поэтому долгое легитимное извлечение реапер не
прерывает; повторный запуск идемпотентен. Колбэк `on_failure` дополнительно
закрывает строку при `AbandonedJobError` и любом другом исключении, если её
ещё не закрыл реапер.

## Ошибки

Тексты живут в каталоге `app/errors.py`; технические подробности (трейсбек,
адрес Ollama, ответ модели) остаются в логах воркера. Для извлечения
используются коды:

| Код | Когда возникает | Что делать пользователю |
| --- | --- | --- |
| `guideline_not_recognized` | модель вернула пустой набор правил, невалидный JSON или в тексте нет требований | проверить методичку и загрузить её снова |
| `parse_error` | файл не читается: повреждён, формат не поддержан | пересохранить в Word/LibreOffice и загрузить заново |
| `encrypted_docx` | методичка защищена паролем | снять пароль и загрузить копию |
| `extraction_unavailable` | Ollama недоступна или модель `EXTRACTION_MODEL` не скачана | подождать и повторить; администратору — проверить `extractor` и `ollama` |
| `timeout` | извлечение не уложилось в `EXTRACTION_TIMEOUT` | повторить позже или разбить методичку на части |
| `internal_error` | непредвиденная ошибка воркера (в логе — трейсбек) | повторить; при повторе — к администратору |

Те же русские подписи статусов и поля ошибок используют проверки ВКР, поэтому
клиенту не нужно знать, какая именно очередь обрабатывала запись.

## Логи

Воркер пишет структурные поля `extraction_id`, `stage`, `duration`,
`status`, `error_code`, `rules_count`. При `LOG_JSON=1` они попадают в
JSON-строку (`ts`, `level`, `logger`, `message`, `extraction_id`, `stage`,
`duration`, `status`, `error_code`, `rules_count`).

```bash
docker compose logs -f extractor          # извлечение правил
docker compose logs -f worker             # проверки ВКР
docker compose logs -f ollama ollama-init # модель и её загрузка
```

## Как прогнать извлечение

```bash
# 1. Поднять инфраструктуру и скачать модель (ollama-init делает pull один раз).
docker compose up -d db redis ollama ollama-init

# 2. Запустить API и воркер извлечения.
docker compose up -d api extractor

# 3. Загрузить методичку.
curl -f -X POST http://localhost:8000/api/v1/extractions \
  -F 'guidelines=@methodichka.docx'

# 4. Следить за статусом и забрать результат.
curl -f http://localhost:8000/api/v1/extractions/<id>
curl -f -OJ http://localhost:8000/api/v1/extractions/<id>/result
```

Модель по умолчанию — `qwen3.5:4b`; переопределить можно переменной
`EXTRACTION_MODEL` (например, `EXTRACTION_MODEL=qwen3.5:8b docker compose up -d`).
`ollama-init` скачивает ровно эту модель, а `extractor` ждёт завершения pull,
поэтому первая задача не упадёт с `extraction_unavailable` из-за отсутствия
модели.

## Локальный запуск без Docker

```bash
cd backend
export DATABASE_URL='postgresql+psycopg://vkr_checker:local-dev-password@localhost:5432/vkr_checker_db'
export REDIS_URL='redis://localhost:6379/0'
export UPLOAD_STORAGE_DIR='./data/uploads'
export OLLAMA_BASE_URL='http://localhost:11434'
export EXTRACTION_MODEL='qwen3.5:4b'
export PYTHONPATH="$PWD/../ML"
python -m app.rq_worker --queue extractions
```

Для тестов и отладки без Ollama включите `EXTRACTION_FAKE=1` — адаптер вернёт
детерминированный набор правил по строкам-требованиям методички.

## Тесты

```bash
cd backend
TEST_DATABASE_URL='postgresql+psycopg://vkr_checker:local-dev-password@localhost:5432/vkr_checker_test' \
  python -m pytest tests/test_extraction_worker.py -q
```

Тесты не требуют живой Ollama: сценарии «успех», «методичка не распознана» и
«ML недоступен» проверяются через `EXTRACTION_FAKE=1` и подмену
`extraction.ml_adapter.extract`.
