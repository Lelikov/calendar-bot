# CLAUDE.md

Сервис бронирования консультаций: FastAPI + Aiogram + Dishka. Принимает вебхуки Cal.com, Unisender Go и Zoom,
создаёт встречи Zoom с персональными ссылками, рассылает email- и Telegram-уведомления.
Подробное описание маршрутов, контроллеров и адаптеров — в `PROJECT_CONTEXT.md`. При изменении архитектуры обновляй его.

## Команды

```bash
uv sync                          # зависимости (Python 3.13)
uv run pytest                    # тесты (asyncio_mode = auto)
uv run ruff check app tests      # линтер (select = ALL, line-length = 120)
uv run ruff format app tests     # форматирование
uv run uvicorn app.main:app --port 8888 --log-config uvicorn_config.json  # локальный запуск, нужен .env
```

Перед коммитом прогоняются хуки из `.pre-commit-config.yaml` (ruff, pyupgrade, add-trailing-comma).

## Структура

```
app/
  main.py          FastAPI-приложение, lifespan, Dishka-контейнер
  routes.py        HTTP-эндпоинты: проверка подписи → вызов контроллера через FromDishka[I...]
  handlers/        хендлеры Aiogram (telegram_router из ioc.py)
  ioc.py           AppProvider: биндинг интерфейсов на реализации и выбор scope
  interfaces/      Protocol-интерфейсы по доменам (booking, mail, meeting, zoom, ...)
  controllers/     бизнес-логика и оркестрация
  adapters/        внешний I/O: БД (SQL через ISqlExecutor), Zoom, shortener, email
  clients/         низкоуровневые HTTP-клиенты (BaseClient, Unisender Go, Zoom)
  schemas.py       pydantic-модели входящих запросов, у каждой метод .to_dto()
  dtos.py          внутренние DTO: @dataclass(frozen=True, slots=True), StrEnum
  settings.py      pydantic-settings, читает .env
  config/logger.py настройка structlog
migrations/        SQL-миграции, применяются вручную (БД принадлежит Cal.com, своих таблиц мало)
tests/             зеркалит app/: tests/controllers, tests/adapters
```

## Как добавлять новую фичу

Делай в той же структуре, что уже есть, — новых слоёв и паттернов не вводи.

1. **Интерфейс.** Добавь `Protocol` в `app/interfaces/<домен>.py` (или новый файл домена) и реэкспортируй
   его в `app/interfaces/__init__.py`. Имена начинаются с `I`: `IFooController`, `IFooClient`,
   `IFooDatabaseAdapter`.
2. **Реализация.**
   - Внешний I/O (БД, сторонние API) — в `app/adapters/`. Адаптер только ходит наружу и маппит данные в DTO,
     бизнес-логики в нём нет.
   - Логика и оркестрация — в `app/controllers/`. Контроллер зависит только от интерфейсов и `Settings`.
   - Класс наследует свой интерфейс: `class FooController(IFooController)`.
   - Зависимости передаются в `__init__` и сохраняются в `self.<имя>`.
3. **DI.** Зарегистрируй реализацию в `AppProvider` (`app/ioc.py`) методом `provide_<имя>` с возвращаемым типом-интерфейсом.
   - `Scope.REQUEST` — если реализация зависит от сессии БД (`ISqlExecutor`, любой `*DatabaseAdapter`) или от другого
     REQUEST-объекта.
   - `Scope.APP` — для всего остального (клиенты, кэш, Settings, Bot).
4. **Вход.**
   - Новый эндпоинт — в `app/routes.py` на `root_router`. Зависимости берутся через `FromDishka[IFoo]`. Подпись или токен
     проверяй до вызова контроллера.
   - Тело запроса описывай pydantic-моделью в `schemas.py` с методом `.to_dto()`. Дальше роутера ходят только DTO.
   - Долгую обработку запускай в фоне через `create_task` + `background_tasks`, внутри — новый
     `Scope.REQUEST`-контейнер (см. `_process_booking_event_in_new_scope`).
5. **Настройки.** Новые параметры — полем в `Settings`. В коде никаких `os.environ`.
6. **SQL.**
   - Запросы — сырым текстом с именованными параметрами (`:name`) через `ISqlExecutor`.
   - Своя таблица — новый файл `migrations/NNN_<name>.sql` с `IF NOT EXISTS` и комментарием, зачем таблица нужна.
7. **Тесты.**
   - Лежат в `tests/<слой>/test_<модуль>.py`.
   - Зависимости — простые фейки (`FakeSqlExecutor`) или `AsyncMock`, без поднятия контейнера.
   - Объекты собираются через фабрики `make_settings(**overrides)` и `make_booking(**overrides)`.

## Стиль кода

### Логирование: structlog + f-string

- Логгер в каждом модуле: `logger = structlog.get_logger(__name__)`. Модуль `logging` напрямую и `print` не используй.
- Сообщение — f-string, значения подставляются прямо в текст:
  ```python
  logger.info(f"Chat {channel_id} created for organizer {organizer_id}")
  logger.exception(f"Error sending email to {role}")
  ```
  `%`-форматирование и `.format()` не используй.
- Kwargs structlog (`logger.info(f"Chat {channel_id} created", channel_id=channel_id)`) добавляй, когда значение нужно
  отдельным полем для фильтрации в OpenSearch. Существующие логи в kwargs-стиле переписывать не нужно.
- Сквозной контекст (uid брони, email) привязывай через `structlog.contextvars.bind_contextvars` /
  `unbind_contextvars`, как в `BookingController`, а не дублируй в каждом сообщении.
- В блоке `except` используй `logger.exception(...)`, чтобы попал traceback.
- Секреты, токены и ключи в лог не пиши.

### Ветвления: без elif, else только в исключительных случаях

- `elif` не используй совсем.
- Вместо `else` — ранний `return` / `continue` / `raise` (guard clauses).
- Если веток много — словарь-диспетчер (`{TriggerEvent.X: self._handle_x}`) или `match`.
  ```python
  # плохо
  if event == TriggerEvent.BOOKING_CREATED:
      await self._handle_created(booking)
  elif event == TriggerEvent.BOOKING_CANCELLED:
      await self._handle_cancelled(booking)
  else:
      logger.warning(...)

  # хорошо
  handler = self._handlers.get(event)
  if not handler:
      logger.warning(f"Unsupported trigger event {event}")
      return
  await handler(booking)
  ```
- `else` допустим, только когда без него код становится заметно хуже: например, симметричное присваивание двух
  значений в одну переменную. Тернарный оператор `a if cond else b` разрешён.

### Прочее

- Ruff с `select = ["ALL"]`: `uv run ruff check app tests` должен проходить без ошибок. Не называй модули как модули
  стандартной библиотеки (`email`, `logging`, `types` и т.п.) — это ловит A005. `# noqa` — только с кодом правила и по делу.
- Типизация обязательна для всех сигнатур. В новых методах с несколькими параметрами делай их keyword-only (`*`).
- Комментарии и docstring пиши, только когда нужно объяснить «почему», а не «что». Стиль — как в
  `adapters/email_event.py` и `controllers/mail_webhook.py`.
- Тексты для пользователей (письма, Telegram) — на русском. Код, идентификаторы и логи — на английском.
