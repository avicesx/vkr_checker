# Backend

## Воркер очереди

Воркер — отдельный процесс, который забирает проверки из таблицы `upload_check`
и доводит их до `completed` или `failed`. API только ставит задачи в очередь,
поэтому воркер можно запускать и останавливать независимо от API.

### Локально

Схему базы создаёт API при старте (или `alembic upgrade head`). Запустите
PostgreSQL и API, затем в отдельном терминале:

```bash
cd backend
export DATABASE_URL='postgresql+psycopg://vkr_checker:local-dev-password@localhost:5432/vkr_checker_db'
export UPLOAD_STORAGE_DIR='./data/uploads'
export POLL_INTERVAL=2
export WORKER_CONCURRENCY=1
export PROCESSING_TIMEOUT=600
export CHECK_TIMEOUT=300
export ARTIFACT_DIR='./data/uploads/results'
python -m app.worker
```

`UPLOAD_STORAGE_DIR` должен указывать на тот же каталог, что и у API, иначе
воркер не найдёт загруженные документы. Воркер не применяет миграции: перед
первым запуском поднимите API или выполните `alembic upgrade head`.

Переменные окружения:

| Переменная | По умолчанию | Назначение |
| --- | --- | --- |
| `DATABASE_URL` | — (обязательна) | Подключение к PostgreSQL |
| `UPLOAD_STORAGE_DIR` | `data/checks` | Корень хранилища документов и результатов |
| `POLL_INTERVAL` | `2` | Пауза между опросами очереди, секунды |
| `WORKER_CONCURRENCY` | `1` | Число потоков-обработчиков в процессе |
| `PROCESSING_TIMEOUT` | `600` | Через сколько секунд зависшая задача возвращается в очередь |
| `CHECK_TIMEOUT` | `300` | Ориентир для предупреждения о долгой проверке, секунды |
| `ARTIFACT_DIR` | `<UPLOAD_STORAGE_DIR>/results` | Каталог отчёта и размеченного документа |

Воркер вызывает `services.check_pipeline.run_check`: пайплайн сам обновляет
стадию, пишет находки и терминальный статус. Если пайплайн сообщает об ошибке
документа, задача становится `failed` с кодом из результата; если пайплайн
бросает исключение, воркер пишет `failed` с `error_code` из исключения.
`CHECK_TIMEOUT` не прерывает уже начатую проверку, а отмечает в логе
превышение ориентира. `ARTIFACT_DIR` должен указывать на
`<UPLOAD_STORAGE_DIR>/results`, потому что API отдаёт артефакты относительно
корня хранилища.

Воркер пишет в лог `check_id`, стадию и длительность обработки. По `SIGTERM`
и `SIGINT` он перестаёт брать новые задачи, дожидается текущих и завершается с
кодом 0.

### В Docker Compose

Сервис `worker` собирается из того же образа, что и API, и использует общий том
`uploads_data`. Он стартует после готовности API, потому что схема БД
обновляется миграциями при запуске API:

```bash
docker compose up --build
docker compose logs -f worker
```

Параметры очереди можно переопределить в окружении или в `.env`:

```bash
POLL_INTERVAL=1 WORKER_CONCURRENCY=2 docker compose up --build
```

Остановка `docker compose stop worker` отправляет `SIGTERM`; на завершение
текущей задачи Compose даёт 30 секунд.

### Повторы

Задача считается зависшей, если находится в `processing` дольше
`PROCESSING_TIMEOUT`. Она возвращается в `queued` с экспоненциальной паузой
(30 секунд, затем до 10 минут). После трёх попыток задача терминально
переходит в `failed` с кодом `timeout`, чтобы не зацикливать обработку.
