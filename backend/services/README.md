# Реестр извлечённых рулсетов

Модуль `backend/services/guideline_registry.py` связывает извлечённую
методичку с проверкой. Он не меняет существующую ERD: используются уже
описанные таблицы `guidelines`, `rulesets`, `rules`.

## Что сохраняется и почему

| Сущность | Что заполняется |
| --- | --- |
| `Guideline` | `text_hash` (SHA-256 нормализованного текста), `title`, `source`, `file_path`, `raw_text`, `confirmed` (при создании `false`). |
| `RuleSet` | `guideline_id`, `name`, `version`, `status`, `generation_method`, `parent_ruleset_id`, `confirmed_at`. |
| `Rule` | `name`, `code`, `params`, `scope`, `strictness`, `quote`, `quote_location`, `status`, `origin`, `target_element`, `verification_method`. |

Новых колонок и Alembic-миграций в этом изменении нет. `message` извлекаемого
правила хранится в `rules.name` (до 255 символов, более длинный текст
усекается); `quote` хранится целиком. Контракт движка не ограничивает длину
`message`, а `rules.name` ограничивает, поэтому усечение не должно отбрасывать
всё извлечение. Реестр не запускает семантическую валидацию параметров движка:
её выполняет компиляция/проверка; реестр проверяет только структуру, каталог
кодов, область действия и типы.

Целевой фильтр правила (`RuleTarget.style_ids`, `exclude_roles` и т. п.)
в существующей ERD не имеет колонок. Сохраняется только `target.scope`;
остальные поля фильтра при компиляции получают значения по умолчанию движка.
Это ограничение существующей схемы, а не скрытый откат на base.

## Идемпотентность и версии

Идентичность извлечения — нормализованный текст методички и содержимое
правил. `guideline.text_hash` — SHA-256 текста после
нормализации пробелов. Идентификатор набора в БД — обычный PK строки, а
`ruleset_version`/`version` — возрастающий номер версии для той же методички.
Повторная регистрация того же результата возвращает существующую строку и не
создаёт дублей, не меняет подтверждение и не создаёт новую версию. Изменение
содержимого правил создаёт следующую версию с
`parent_ruleset_id` предыдущей. Регистрация идемпотентна в транзакции:
`with session.begin()` фиксирует Guideline/RuleSet/Rule атомарно, а ошибка
реестра откатывает извлечение и помечает задачу ошибкой `ruleset_error`.

## Контракт выбора и запрет молчаливого base

`backend/services/rulesets.py` больше не подставляет base по умолчанию:

- `resolve_ruleset("base" | "default")` — только явный выбор base;
- `resolve_ruleset(None | "" | "   ")` → `RulesetResolutionError("ruleset_not_selected")`;
- `resolve_ruleset_for_check(explicit=None, stored=None)` — явный base/`default`,
  профиль, id/путь сохранённого рулсета либо значение из `upload_check`.
  Без явного выбора — `ruleset_not_selected`, а не base;
- `resolve_ready_ruleset_by_guideline_hash(session, text_hash, *, statuses=READY_RULESET_STATUSES, rule_statuses=DEFAULT_COMPILED_STATUSES)`
  ищет только готовый набор и компилирует его для движка. Если методичка не
  найдена — `RulesetRegistryError("guideline_not_found")`, если набор не
  подтверждён/не активен или правила не готовы — `ruleset_not_ready`.

Правила готовности: `RuleSet.status` из `active`/`approved`/`confirmed`;
активная версия важнее подтверждённой, при
равенстве выбирается большая `version`. Само наличие строки в базе не означает,
что её можно использовать.

## Публичный контракт для T4

Импорт из `services.guideline_registry`:

```python
register_extracted_ruleset(
    session, result, *, guideline_text=None, text_hash=None,
    guideline_title=None, guideline_source="extraction",
    guideline_file_path=None, raw_text=None,
    status="review", origin="llm",
) -> RuleSet
save_extracted_ruleset  # псевдоним register_extracted_ruleset
guideline_text_hash(text: str) -> str
get_ruleset_by_id(session, ruleset_id: int | str) -> RuleSet | None
find_ready_ruleset_by_guideline_hash(session, text_hash, *, statuses=READY_RULESET_STATUSES) -> RuleSet | None
find_ready_ruleset_by_guideline_text(session, text, *, statuses=READY_RULESET_STATUSES) -> RuleSet | None
resolve_ready_ruleset_by_guideline_hash(session, text_hash, *, statuses=..., rule_statuses=...) -> engine RuleSet
compile_registered_ruleset(session, ruleset_id, *, statuses=DEFAULT_COMPILED_STATUSES) -> engine RuleSet
```

`result` — валидированный результат извлечения (`result.rules` и
`result.ruleset`; также принимается dict/объект с этими полями). Для
интеграции достаточно: при завершении извлечения вызвать
`register_extracted_ruleset`, а при запуске проверки — `resolve_ruleset...`
с явным base либо `resolve_ready_ruleset_by_guideline_hash`/`ruleset_id`.
Псевдонимы `save_extracted_ruleset` и `RulesetPersistenceError` оставлены
для совместимости имён.
Исключения машинно-читаемы: `RulesetResolutionError.code`
(`ruleset_not_selected`, `ruleset_not_found`, `ruleset_not_ready`),
`RulesetRegistryError.code` (`guideline_not_found`, `ruleset_not_found`,
`ruleset_not_ready`, `ruleset_invalid`, `ruleset_compilation_failed`,
`invalid_guideline_text`, `empty_guideline_text`, `invalid_text_hash`,
`invalid_ruleset_status`),
`RuleSetCompilationError`. Ни один из них не означает неявный base.

## Интеграция API и воркера

`backend/services/check_rulesets.py` — единая точка выбора для HTTP-загрузки и
воркера. `POST /api/v1/checks` принимает необязательные поля `ruleset_id` и
`ruleset_mode`:

- поля не переданы, пустое значение или `auto` — разобрать загруженную
  методичку, вычислить SHA-256 её нормализованного текста и выбрать только
  готовый (`active`/`approved`/`confirmed`) набор из реестра; при отсутствии
  такого набора вернуть `422` с `error_code=ruleset_not_ready`, не создавая
  проверку и не подставляя base;
- `base` (или `ruleset_mode=base`) — явный выбор базовых правил;
- имя профиля (`ruleset_mode=profile`) — явный встроенный профиль;
- `db-<id>` — конкретный набор из реестра; черновик/набор на проверке даёт
  `ruleset_not_ready`, отсутствующий id — `ruleset_not_found`;
- противоречивые или неизвестные комбинации — `ruleset_invalid_selection`.

Ответ `422` содержит `detail`, `error_code`, `error_next_step` и `retryable`.
Канонический селектор (`base`, имя профиля или `db-<id>`) сохраняется в
`upload_check.ruleset_id`; воркер повторно проверяет готовность набора по БД и
пишет в отчёт `ruleset_id`, `ruleset_version`, `ruleset_mode`,
`ruleset_selector`, `guideline_id`, `guideline_text_hash`. Если в старой строке
селектор пуст, воркер завершает проверку с `failed/ruleset_not_selected`, а не
запускает base. Повторный запуск очереди сохраняет выбранный `ruleset_id`.

## Доказательства

Тесты: `backend/tests/test_guideline_registry.py`,
`backend/tests/test_extraction_worker.py` (с `TEST_DATABASE_URL` PostgreSQL
127.0.0.1:5433/vkr_checker_test, без Docker и LLM).
