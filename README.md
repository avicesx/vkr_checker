# Автоматический AI-нормоконтролер ВКР для проверки оформления и структуры

## Локальный запуск

Для запуска API и PostgreSQL нужны Docker и Docker Compose:

```bash
docker compose up --build
```

После запуска API доступно по адресу `http://localhost:8000`, документация —
`http://localhost:8000/docs`, проверка готовности — `http://localhost:8000/health`.
Остановить сервисы можно командой `docker compose down`. Данные PostgreSQL и
загруженные файлы сохраняются в Docker volumes.

Для локальной разработки пароль PostgreSQL по умолчанию — `local-dev-password`.
Чтобы переопределить его, задайте `POSTGRES_PASSWORD` в окружении перед запуском.
Значение по умолчанию предназначено только для разработки.

## Проверки и отчёты

API принимает ВКР в форматах DOCX, DOC, ODT или PDF (до 100 МиБ) вместе с
методичкой DOCX/PDF. После завершения проверки доступны машиночитаемый
`GET /api/v1/checks/<id>/report`, пользовательские
`GET /api/v1/checks/<id>/report.md` и `GET /api/v1/checks/<id>/report.pdf`, а
также размеченный документ `GET /api/v1/checks/<id>/annotated`. PDF-отчёт
содержит кириллицу, сводку, сгруппированные нарушения, замечания без указания
места и непроверенные пункты. Форматы загрузки и коды ответов описаны в
[backend/api/README.md](backend/api/README.md).

Проверка по умолчанию привязывается к подтверждённому набору правил,
извлечённому из загруженной методички (поиск по SHA-256 текста). Если такого
набора нет или он ещё не подтверждён, API возвращает `422` с
`error_code=ruleset_not_ready`; молчаливого запуска по базовым правилам нет.
Базовые правила запускаются только по явному `ruleset_id=base` или
`ruleset_mode=base`. Канонический селектор и метаданные выбранного набора
сохраняются в проверке и `report.json`.

Compose публикует PostgreSQL на `localhost:5432`. Если этот порт уже занят
хостовым PostgreSQL, `docker compose up` всё равно поднимется, но обращения к
`localhost:5432` могут попасть в чужую базу. Для проверок используйте явные
порты `5433` или `55432` и отдельную тестовую базу, а не сервер, слушающий
`5432` по умолчанию.

Фронтенда в репозитории пока нет, поэтому Compose запускает API, PostgreSQL,
Redis, воркер проверок, воркер извлечения правил и Ollama. Как запустить
воркеры локально и какие переменные окружения они читают, описано в
[backend/README.md](backend/README.md).

## Фоновая обработка

Проверки ВКР и извлечение правил из методичек выполняются фоновыми воркерами
RQ, состояние задач хранится в PostgreSQL. Compose поднимает семь сервисов:

| Сервис | Назначение |
| --- | --- |
| `api` | HTTP API, создаёт записи и ставит задачи в Redis |
| `db` | PostgreSQL: состояние проверок и извлечений |
| `redis` | очередь RQ `checks` и `extractions` |
| `worker` | воркер проверок ВКР |
| `extractor` | воркер извлечения правил (backend + ML, контекст сборки — корень репозитория) |
| `ollama` + `ollama-init` | локальная LLM и одноразовый `pull` модели `EXTRACTION_MODEL` |

У обеих задач одинаковый набор состояний и русских подписей: `queued` — «в
очереди», `processing` — «в работе», `completed` — «готово», `failed` —
«ошибка». Поле `status_label` приходит рядом с машиночитаемым `status`.

Таймауты: проверка — `PROCESSING_TIMEOUT` (600 с, две повторные попытки через
60 и 180 с исполняет планировщик RQ, после них — терминальный `failed`
(а при превышении таймаута — `failed/timeout`);
извлечение — `EXTRACTION_TIMEOUT` (10800 с, без повторов). Зависшие в
`processing` строки закрывают реаперы: проверки — `app.jobs.reap_stale_checks_job`,
извлечения — `app.extraction_jobs.reap_stale_extractions_job` (порог строго
`EXTRACTION_TIMEOUT`, поэтому легитимное трёхчасовое извлечение не трогается).
Оба запускаются при старте своего воркера и далее раз в `REAPER_INTERVAL`
секунд; закрытая строка получает `failed/timeout` и повторно в очередь не
ставится. Ошибки
отдаются кодом и человеческим текстом: `queue_unavailable` (Redis недоступен,
HTTP 503), `corrupted_docx`, `encrypted_docx`, `corrupted_pdf`, `parse_error`,
`conversion_error`, `timeout`, `storage_error`; для извлечения —
`guideline_not_recognized`, `parse_error`, `encrypted_docx`,
`extraction_unavailable`, `timeout`. Полные таблицы и подсказки
`error_next_step` — в [backend/PIPELINE.md](backend/PIPELINE.md).

Логи структурированные: с `LOG_JSON=1` пишутся JSON-строки с `check_id` или
`extraction_id`, стадией, длительностью и итоговым статусом.

```bash
docker compose up --build
docker compose logs -f worker extractor      # обработка задач
docker compose logs -f ollama ollama-init    # загрузка модели

# Извлечение правил из методички
curl -f -X POST http://localhost:8000/api/v1/extractions -F 'guidelines=@methodichka.docx'
curl -f http://localhost:8000/api/v1/extractions/<id>
curl -f -OJ http://localhost:8000/api/v1/extractions/<id>/result
```

Подробное описание этапов, файлов и локального запуска без Docker —
в [backend/PIPELINE.md](backend/PIPELINE.md).

## Тесты

Тесты используют PostgreSQL. Запустите базу из Compose:

```bash
docker compose up -d db
docker compose exec db createdb -U vkr_checker vkr_checker_test
```

Установите зависимости, задайте адрес PostgreSQL и запустите backend-тесты:

```bash
python -m pip install -r backend/requirements-dev.txt
cd backend
export DATABASE_URL='postgresql+psycopg://vkr_checker:local-dev-password@localhost:5432/vkr_checker_db'
export TEST_DATABASE_URL='postgresql+psycopg://vkr_checker:local-dev-password@localhost:5432/vkr_checker_test'
python -m pytest -q
```

GitHub Actions автоматически выполняет компиляцию backend-модулей и тесты при
каждом push и pull request. В CI запускается PostgreSQL, чтобы проверить работу
API с основной базой данных.
