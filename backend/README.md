# Backend

## Форматы документов

API принимает на проверку `.docx`, `.doc` и `.odt`, а также `.pdf`. Формат
`.rtf` отклоняется с ответом 415: сохраните документ в `.docx` и загрузите
снова.

Legacy-форматы `.doc` и `.odt` конвертируются в `.docx` встроенным в образ
LibreOffice Writer (`libreoffice-writer-nogui`), поэтому API и воркеру не нужен
Docker-демон и `docker.sock`. Конвертация идёт локальным `soffice` с
изолированным профилем в `/tmp`; в образе выставлены
`DOCX_CONVERT_BACKEND=local` и `DOCX_CONVERT_TIMEOUT=120`. Если конвертация не
удалась, проверка завершается с кодом `conversion_error` и просьбой
пересохранить документ в `.docx`. Повреждённый `.docx`, PDF и документ под
паролем получают отдельные коды `corrupted_docx`, `corrupted_pdf` и
`encrypted_docx` с понятным текстом (см. «Ошибки проверки»).

Для `.docx`, `.doc` и `.odt` можно дополнительно загрузить `thesis_pdf` —
PDF-версию того же документа. Тогда разбор идёт в режиме `docx_pdf`: номера
страниц берутся из PDF и совпадают с печатной версией, а без второго файла
используется `docx_only`. Для одиночного `.pdf` второй файл игнорируется.

## Воркер очереди

Проверки выполняются в отдельном процессе-воркере RQ. Redis хранит очередь
`checks`, а состояние проверки по-прежнему лежит в таблице `upload_check`:
API создаёт строку со статусом `queued` и ставит задачу в Redis, воркер
переводит её в `processing`, а затем в `completed` или `failed`.

### Статусы и подписи

У проверки ровно четыре состояния, пятое (`uploaded`) выведено из оборота:
API сразу создаёт строку в `queued`. Русские подписи отдаются полем
`status_label` рядом с машиночитаемым `status`:

| `status` | `status_label` |
| --- | --- |
| `queued` | в очереди |
| `processing` | в работе |
| `completed` | готово |
| `failed` | ошибка |

Старые строки `uploaded` переводятся в `queued` миграцией `b7e2d4c9f1a3`
(заполняет `queued_at` временем создания). Дополнительно чтение нормализует
это значение через `app.statuses.normalize_status`, поэтому обновлённый API
не покажет пользователю неизвестный статус даже на базе до миграции.

### Ошибки проверки

У `failed`-проверки есть `error_code` и понятный пользователю
`error_message`; для известного кода API также отдаёт `error_next_step` —
что делать дальше. Тексты живут в каталоге `app/errors.py`, технические
подробности исключения и пути остаются только в логах. Те же поля и русские
подписи статусов использует извлечение правил из методички.

Поле `retryable` показывает, имеет ли смысл повторять операцию: `true` —
временная ошибка (таймаут, недоступность Redis или сервиса извлечения, сбой
хранилища), `false` — исправлять нужно сам документ. Для незавершённых строк
оно равно `false`.

| Код | Когда возникает |
| --- | --- |
| `corrupted_docx` | `.docx` повреждён или это не OOXML-пакет |
| `encrypted_docx` | документ защищён паролем |
| `corrupted_pdf` | PDF повреждён или не читается |
| `parse_error` | документ не удалось разобрать по другой причине |
| `conversion_error` | `.doc`/`.odt` не сконвертировался в `.docx` |
| `timeout` | проверка не уложилась в `PROCESSING_TIMEOUT` |
| `storage_error` | не удалось прочитать или записать файлы |
| `queue_unavailable` | Redis недоступен, задача не поставлена в очередь (HTTP 503) |
| `guideline_not_recognized` | в методичке не найден ни один раздел с правилами |
| `extraction_unavailable` | сервис извлечения правил временно недоступен |

### Локально

Схему базы создаёт API при старте (или `alembic upgrade head`). Запустите
PostgreSQL, Redis и API, затем в отдельном терминале:

```bash
cd backend
export DATABASE_URL='postgresql+psycopg://vkr_checker:local-dev-password@localhost:5432/vkr_checker_db'
export REDIS_URL='redis://localhost:6379/0'
export UPLOAD_STORAGE_DIR='./data/uploads'
export PROCESSING_TIMEOUT=600
export CHECK_TIMEOUT=300
export ARTIFACT_DIR='./data/uploads/results'
python -m app.rq_worker
```

`UPLOAD_STORAGE_DIR` должен указывать на тот же каталог, что и у API, иначе
воркер не найдёт загруженные документы. Воркер не применяет миграции: перед
первым запуском поднимите API или выполните `alembic upgrade head`.
Для отладки есть `python -m app.rq_worker --burst` — воркер обработает
доступные задачи и завершится, а `--help` покажет остальные флаги.

Переменные окружения:

| Переменная | По умолчанию | Назначение |
| --- | --- | --- |
| `DATABASE_URL` | — (обязательна) | Подключение к PostgreSQL |
| `REDIS_URL` | `redis://localhost:6379/0` | Подключение к Redis с очередью |
| `RQ_QUEUE_NAME` | `checks` | Имя очереди RQ |
| `RQ_EXTRACTION_QUEUE_NAME` | `extractions` | Имя очереди RQ для извлечения правил |
| `EXTRACTION_TIMEOUT` | `10800` | Таймаут задачи извлечения правил, секунды (3 часа) |
| `UPLOAD_STORAGE_DIR` | `data/checks` | Корень хранилища документов и результатов |
| `PROCESSING_TIMEOUT` | `600` | Жёсткий таймаут задачи RQ и порог зависания, секунды |
| `REAPER_INTERVAL` | `60` | Как часто реапер закрывает зависшие `processing`-строки, секунды |
| `CHECK_TIMEOUT` | `300` | Ориентир для предупреждения о долгой проверке, секунды |
| `ARTIFACT_DIR` | `<UPLOAD_STORAGE_DIR>/results` | Каталог отчёта и размеченного документа |
| `DOCX_CONVERT_BACKEND` | `auto` (`local` в образе) | Чем конвертировать `.doc`/`.odt`: `auto`, `docker` или `local` |
| `DOCX_CONVERT_TIMEOUT` | `300` (`120` в образе) | Таймаут конвертации LibreOffice, секунды |
| `LOG_JSON` | выключен | `1` — писать логи воркера и API одной JSON-строкой |
| `LOG_LEVEL` | `INFO` | Уровень логирования при `LOG_JSON=1` |
| `OLLAMA_BASE_URL` | `http://localhost:11434` | Адрес Ollama для воркера извлечения |
| `EXTRACTION_MODEL` | `qwen3.5:4b` | Модель Ollama, которая извлекает правила |
| `EXTRACTION_REQUEST_TIMEOUT` | `300` | Таймаут одного запроса к Ollama, секунды |
| `EXTRACTION_CONNECT_TIMEOUT` | `5` | Проверка доступности Ollama перед извлечением, секунды |
| `EXTRACTION_FAKE` | выключен | `1` — детерминированный FakeExtractor вместо Ollama (тесты и отладка) |
| `EXTRACTION_ML_PATH` | `../ML` от `backend` | Каталог ML-конвейера, если он лежит не рядом с backend |

Время в API всегда отдаётся в UTC. `create_database_engine` в `app/database.py`
открывает соединение psycopg с `options='-c timezone=UTC'`, поэтому
`timestamptz` читается в UTC независимо от зоны сервера PostgreSQL и хоста.
Поля `created_at`, `queued_at`, `started_at`, `finished_at` для одной записи
совпадают в ответах POST и GET и оканчиваются на `Z`.

Задача ставится с `job_id = check_id`, поэтому повторная постановка той же
проверки не создаёт дубль. Воркер вызывает `app.jobs.run_check_job`: тот
переводит строку в `processing`, увеличивает `attempts` и запускает
`services.check_pipeline.run_check`. Если пайплайн вернул ошибку документа,
задача становится `failed` с кодом из результата; если пайплайн бросил
исключение, воркер пишет `failed` с `error_code`/`error_message` из
`app.errors`. Для retryable-кодов (таймаут, недоступность Redis, сбой
хранилища) он перебрасывает исключение, чтобы RQ запланировал повтор; для
постоянных ошибок (повреждённый документ и т.п.) задача сразу терминальна и
не повторяется — `attempts` остаётся 1.

Извлечение правил из методички (`POST /api/v1/extractions`) ставится в
очередь `extractions` с `job_id = extraction_id` и таймаутом
`EXTRACTION_TIMEOUT`; повторов у этой задачи нет, а терминальная ошибка
фиксируется колбэком `app.extraction_jobs.mark_extraction_failure`. Файлы
извлечения лежат в `<UPLOAD_STORAGE_DIR>/extractions/<id>/`:
`guidelines.<ext>` — методичка, `result.json` — готовый набор правил.

`CHECK_TIMEOUT` не прерывает уже начатую проверку, а только отмечает в логе
превышение ориентира. `PROCESSING_TIMEOUT` — это и `job_timeout` задачи RQ,
и порог, после которого зависшая строка в `processing` считается брошенной
и может быть перехвачена. Fencing по номеру попытки не даст старому
исполнителю записать терминальный статус, удалить находки или подменить
артефакты нового владельца. `ARTIFACT_DIR` должен указывать на
`<UPLOAD_STORAGE_DIR>/results`, потому что API отдаёт артефакты относительно
корня хранилища.

Воркер пишет в лог `check_id`, стадию и длительность обработки, а на
завершении — итоговую строку `completed`/`failed`. Если задан `LOG_JSON=1`,
эти поля попадают в JSON (`ts`, `level`, `logger`, `message`, `check_id`,
`stage`, `duration`, `status`, `error_code`) без внешних зависимостей —
формат включается и в API. По `SIGTERM` и `SIGINT` RQ перестаёт брать новые
задачи, дожидается текущей и завершается с кодом 0; собственных обработчиков
сигналов воркер не ставит, потому что `work()` их перетирает. По умолчанию
воркер поднимает планировщик RQ (`with_scheduler=True`) — без него отложенные
повторы и реапер не попадали бы в очередь. Отключить планировщик можно флагом
`--no-scheduler`; так запускается `extractor`, у которого нет отложенных
заданий.

### В Docker Compose

Сервис `worker` собирается из того же образа, что и API, и использует общий
том `uploads_data` и сервис `redis`. Он стартует после готовности `db` и
`redis`; схему БД обновляет API при запуске:

```bash
docker compose up --build
docker compose logs -f worker
```

Параметры очереди можно переопределить в окружении или в `.env`:

```bash
REDIS_URL=redis://redis:6379/1 PROCESSING_TIMEOUT=900 docker compose up --build
```

Остановка `docker compose stop worker` отправляет `SIGTERM`; на завершение
текущей задачи Compose даёт `stop_grace_period` 620 секунд — чуть больше
`PROCESSING_TIMEOUT`.

Воркер извлечения правил — отдельный сервис `extractor`: он собирается из
`backend/Dockerfile.extractor` с контекстом — корнем репозитория, потому что в
образ нужны и `backend/`, и `ML/`. Образ не содержит LibreOffice: методички
`.docx`/`.pdf` читаются напрямую. Рядом работают `ollama` и одноразовый
`ollama-init`, который скачивает `EXTRACTION_MODEL`; `extractor` стартует
только после успешного `pull`.

```bash
docker compose up -d db redis ollama ollama-init api extractor
docker compose logs -f extractor ollama ollama-init
```

### Повторы, таймауты и реапер

Если ошибка retryable, RQ планирует две повторные попытки с паузой 60 и 180
секунд. Повторы исполняет планировщик RQ, который воркер поднимает по
умолчанию (`with_scheduler=True`); в burst-режиме RQ переносит наступившие
отложенные задания в очередь перед обработкой. Каждая попытка заново
переводит строку в `processing` и увеличивает `attempts`. После трёх падений
строка терминально переходит в `failed` с кодом `internal_error` (или
`timeout` — см. ниже) и понятным текстом; попыток больше не будет.
Неретраибельные ошибки (например, `corrupted_docx`) закрываются сразу, без
повторов, и `attempts` остаётся 1.

Таймаут задачи RQ (`job_timeout = PROCESSING_TIMEOUT`) закрывает проверку
терминально: `failed` с кодом `timeout`. В RQ 2.12 колбэк `on_failure` при
повторе не гарантирован, поэтому закрытие делает сам колбэк
`app.jobs.mark_job_failure` (он срабатывает и при таймауте) и дополнительно —
реапер. Строка, уже закрытая по таймауту, терминальна: даже если отложенный
повтор RQ придёт позже, `start_attempt` её не оживит (повторная отправка
пользователем сбрасывает `error_code` и снова делает строку `queued`).

Реапер `app.jobs.reap_stale_checks_job` закрывает строки, которые остались в
`processing` дольше `PROCESSING_TIMEOUT` (например, воркер убит или контейнер
перезапущен и RQ не вызвал `on_failure`). Он запускается при старте воркера
(`reap_on_start`) и далее по цепочке отложенных заданий раз в
`REAPER_INTERVAL` секунд; каждое исполнение перепланирует следующее.
Реапер видит зависшие строки по `status = processing` и
`started_at < now() - PROCESSING_TIMEOUT`, обновляет их fenced-запросом (по
`status`/`started_at`) и пишет `failed`/`timeout` с текстом
«Проверка зависла в работе…» в лог и в строку. Реапер работает только с
PostgreSQL и не конкурирует с воркером за Redis-задания.

На Windows `python -m app.rq_worker` не работает: RQ использует
`os.fork`/`SIGALRM` для таймаутов, которых там нет. Рабочий путь — Docker
(`docker compose up worker`) или WSL; тесты используют `SimpleWorker` в
burst-режиме и потому идут и на Windows.

Номер попытки из `app.jobs.start_attempt` служит fencing-токеном. Если
проверку уже закрыл реапер (терминальный timeout) или параллельно завершил
другой воркер, прежний исполнитель при попытке обновить стадию или
терминальный статус получает отказ по владению: он
удаляет только свой временный каталог `results/.tmp-<uuid>`, а итоговый
каталог, находки и счётчики победителя остаются нетронутыми.

## Извлечение правил из методички

`POST /api/v1/extractions` сохраняет методичку в
`<UPLOAD_STORAGE_DIR>/extractions/<id>/guidelines.<ext>` и ставит в очередь
`extractions` задачу `app.extraction_jobs.run_extraction_job`
(`job_id = extraction_id`, таймаут `EXTRACTION_TIMEOUT`, без повторов).
Воркер проходит этапы `parse_guidelines` → `extract` → `validate` → `save`:
читает текст DOCX/PDF, отправляет его в Ollama через
`ML/contract_extractor.py`, проверяет JSON по контракту
`ML/contract_models.py` и атомарно пишет `result.json`. Готовый файл отдаёт
`GET /api/v1/extractions/{id}/result` как вложение.

Статусы и русские подписи те же, что у проверок (`queued`/«в очереди»,
`processing`/«в работе», `completed`/«готово», `failed`/«ошибка»); в
`processing` поле `stage` показывает текущий этап. Ошибки извлечения:
`guideline_not_recognized` (правил не нашлось или ответ не по схеме),
`parse_error` (файл не читается), `encrypted_docx` (методичка под паролем),
`extraction_unavailable` (Ollama недоступна или модель не скачана), `timeout`
(не уложились в `EXTRACTION_TIMEOUT`). Тексты и `error_next_step` — в
`app/errors.py`, а поле `retryable` подсказывает, можно ли повторить
извлечение без изменения методички.

ML изолирован в `backend/extraction/ml_adapter.py`: единственная точка входа —
`extract(text, model, base_url) -> dict`, остальное (валидация, сохранение,
статусы, логи) живёт в `backend/extraction/runner.py` и
`backend/app/extraction_jobs.py`. Благодаря этому тесты подменяют ML через
`EXTRACTION_FAKE=1` и не требуют живой Ollama. ML-модули импортируются с
`PYTHONPATH=/app/ML`; локально достаточно `export PYTHONPATH="$PWD/../ML"`.

Локальный запуск воркера извлечения:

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

Без Ollama: `EXTRACTION_FAKE=1 python -m app.rq_worker --queue extractions
--burst` обработает очередь детерминированным FakeExtractor. Полное описание
этапов, таймаутов и логов — в [PIPELINE.md](PIPELINE.md).

## Тесты

Тесты лежат в `backend/tests` и запускаются из каталога `backend`:

```bash
cd backend
TEST_DATABASE_URL='postgresql+psycopg://postgres:postgres@localhost:5432/vkr_checker_test' \
REDIS_TEST_URL='redis://localhost:6379/15' \
python -m pytest tests/ -q
```

`TEST_DATABASE_URL` — PostgreSQL для тестов, которым нужна настоящая база.
Имя базы должно содержать `test`: сквозные тесты создают и удаляют временные
базы рядом с ней, поэтому без этого признака сценарий пропускается.

`REDIS_TEST_URL` — отдельный номер базы Redis для тестов RQ. Формат —
`redis://<host>:<port>/<db>`, например `redis://localhost:6379/15`;
база должна быть пустой и не совпадать с `REDIS_URL` рабочего окружения.
Без этой переменной тесты очереди (`tests/test_queue.py`) и сквозной
RQ-цикл (`tests/test_check_loop_e2e.py`) пропускаются: в обычном отчёте это
видно только как `skipped`, причина печатается при запуске с `-rs`.
Поэтому зелёный прогон без `REDIS_TEST_URL` не проверяет работу воркера.

Отдельные наборы:

```bash
python -m pytest tests/test_upload_api.py tests/test_extractions_api.py \
    tests/test_check_result_api.py -q   # контракт API
python -m pytest tests/test_errors.py -q  # каталог ошибок и подписи статусов
```
