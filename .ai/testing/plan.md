# План миграции тестов

Статус актуален на 2026-10-20. Этот документ является живым: после завершения
этапа меняется его отметка, фиксируются проверки и commit. Полный baseline и
рабочий журнал этапов находятся в `../plans`.

## Условные обозначения

- `[x]` — выполнено.
- `[ ]` — запланировано.
- `[~]` — выполняется.

## Выполненные шаги

- [x] **T0. Исследовать текущие тесты и сформулировать целевую стратегию.**
  Подтверждён приоритет API-функциональных тестов, классов, типизированных
  entity fixtures, заглушек внешних границ и DI.
- [x] **T1. Зафиксировать постоянные правила тестирования.**
  Правила находятся в `knowledge-base.md` и не зависят от
  устройства других кодовых баз.
- [x] **T2. Сгруппировать тесты по границе продукта.** HTTP API-проверки,
  включая PostgreSQL functional suite, находятся в `src/tests/api/`; проверки
  HTML views, сервисов и фоновых задач — в `src/tests/views/`,
  `src/tests/services/` и `src/tests/tasks/`. Functional DB-fixture включается
  явно, поэтому unit API-тесты не требуют `TEST_DB_NAME`.

## Текущий этап

- [x] **D0. Зафиксировать исследование и исполнимый план.**
  - Создать snapshot исходного состояния и живой журнал в `../plans`.
  - Обновить этот план для самостоятельных этапов API, views, admin и CI.
  - Проверка: `uv run pytest --collect-only -q` — 385 сценариев, один
    зафиксированный collection error в legacy `test_root_utils.py`.

## Выполненные этапы

- [x] **P0. Восстановить зелёный исходный набор.** Исправлены устаревшие
  imports, auth/app fixtures, сигнатуры views, ожидания repository/UoW и
  task job IDs. Проверки: 399 collected, 399 passed, total coverage 79%.

## Текущий этап

- [x] **P1. Подготовить изолированную PostgreSQL-инфраструктуру.** Обязательный
  `TEST_DB_NAME`, отдельная DB на worker, Alembic, `TRUNCATE … CASCADE`,
  typed `user`/`podcast` fixtures. Проверки: 401 passed, coverage 80%,
  PostgreSQL smoke и `pytest -n 2` зелёные.

## Дальнейшие этапы

- [x] **P2. Ввести тестируемые providers и class-based fakes (superseded).**
  Исторический этап дал stateful fakes, но app-level `AppProviders` и
  composition root оказались избыточными и заменяются этапом P2R.
- [x] **P3. Мигрировать Podcasts API на реальную БД.** CRUD, ownership,
  pagination, image/RSS и fake side effects через class-based fakes. Проверки:
  два domain-прогона по 6 passed; полный набор 388 passed, coverage 81%.
- [x] **P4. Мигрировать Episodes, media и cookies API на реальную БД.** URL и
  uploaded creation, ownership, update/delete/download/cancel, cookies и media
  uploads проверяются через PostgreSQL и class-based queue/Redis/storage/media fakes.
  Проверки: два доменных прогона по 8 passed; полный набор 350 passed, coverage 81%.
- [x] **P5. Мигрировать Auth, profile и system API на реальную БД.** Signup,
  signin/refresh rotation, profile/IP/access-token lifecycle, admin invites,
  reset mailer и health проверяются через PostgreSQL и fakes. Проверки: два
  доменных прогона по 5 passed; полный набор 334 passed, coverage 82%.
- [x] **P2R. Убрать app-level providers.** Production-код снова напрямую
  собирает реальные зависимости; PostgreSQL остаётся реальной, а RQ/S3/Redis/
  SMTP/media подменяются function-scoped BaseMock/monkeypatch fixtures.
  Проверки: 343 passed, coverage 82%; повторный изолированный и xdist-прогоны —
  по 322 passed; `ruff`, `mypy`, `git diff --check` зелёные.
- [~] **P6. Полностью покрыть HTML views.** Template/context, auth, ownership,
  errors и episodes views без HTML snapshots.
  - [x] **P6a — AJAX backend, 2026-10-14.** Контекст списка и деталей эпизода,
    ошибки фильтров, преобразование MB в байты, выбор fragment templates для
    пяти страниц и компиляция Jinja без рендера HTML. Cookie-auth и ownership
    браузерных JSON-операций проверены функционально через PostgreSQL.
    Расширенный набор API/views/services/tasks/utils: 393 passed; views без
    PostgreSQL: 50 passed. `ruff`, `mypy` приложения и новых тестовых модулей,
    `git diff --check` зелёные. Отчёт: `../plans/ajax-mechanics-stage1-report.md`.
  - [~] **AJAX frontend — контрольная точка этапа 2, 2026-10-14.** Фронт
    подключён к `/web-api/*`; добавлены ожидание, ошибки, polling и обновление
    фрагментов. Целевые API/services/views: 113 passed; HTTP-клиент и JS
    event handlers: 16 passed. `ruff`, `mypy` приложения и явных новых
    тестовых модулей, JS syntax и diff check зелёные. Реальный browser
    walkthrough остаётся открытым: встроенный инструмент не запускает Node,
    Chrome через Playwright завершается с SIGABRT. Эти результаты не закрывают
    P6b. Отчёт: `../plans/ajax-mechanics-stage2-report.md`.
  - [~] **AJAX validation — этап 3, 2026-10-16.** Исправлен HTTP 500 главной
    страницы при scoped SQL-агрегации; статистика включает эпизоды без аудио
    и реальное число загрузок. Добавлены PostgreSQL-проверки статистики и JS
    проверки polling/устаревших fragment-ответов. Полный набор: 471 passed;
    JS: 28 passed; live HTTP: 8 групп сценариев на отдельном стенде, включая
    media/RSS и удаление. Повторный полный `pytest`: 471 passed; `ruff` и
    `mypy src` зелёные. Chrome/Playwright прошёл изолированный UI-сценарий:
    login, создание/редактирование подкаста и эпизода, terminal download,
    RSS и удаление. Встроенный браузер открывает login, но его полный
    walkthrough ещё не пройден; также остаются отдельные UI-сценарии ошибок,
    длительной отмены, focus и reduced motion. P6b и этот browser-критерий
    остаются открытыми. Отчёт:
    `../plans/ajax-mechanics-stage3-report.md`.
  - [ ] **P6b — оставшиеся HTML views.** Полное покрытие auth/ownership/errors
    всех HTML-контроллеров, включая episode cover. Завершение P6 не заявляется
    на основании готовности JSON API и fragment context.
- [ ] **P7. Расширить SQLAdmin coverage.** Dashboard, роли и custom workflows.
- [ ] **P8. Закрыть services, tasks, repositories и lifecycle.**
- [~] **P9. Включить типизацию, coverage >= 90% и CI gates.**
  - [x] **P9a — подготовить CI gates и multi-platform сборку, issue #16.**
    Workflow для PR выполняет Black/Ruff/mypy, backend и frontend tests;
    `main` и release tags собирают service/test images и запускают backend
    suite на AMD64 и ARM64. Добавлены startup/media smoke, изолированный
    `TEST_DB_NAME`, проверка платформ опубликованного
    manifest. Локально собраны обе архитектуры, полные контейнерные прогоны
    проходят; hosted Actions и реальная публикация требуют последующего
    PR/tag run. Подробные результаты — в
    `../plans/server-ready-release-report.md`.
    - **Уточнение ARM CI, 2026-11-08.** Проверки `main` и release tags
      переведены на нативные `ubuntu-24.04` / `ubuntu-24.04-arm` runners.
      Release builds публикуют каждую платформу по digest, затем отдельный job
      собирает общие version/latest manifests и запускает прежнюю проверку
      платформ. PR по-прежнему проверяет только AMD64. Локально: actionlint,
      YAML/shell syntax и 19 deployment/release checks прошли; hosted ARM run
      остаётся проверкой после push.
    - **Упрощение deployment-проверок, 2026-11-08.** По решению пользователя
      удалён набор `tests/deployment.test.cjs` и его запуск в CI. Проверки
      синтаксиса shell, production configuration и release manifests сохранены.
    - **Единый test workflow, 2026-11-26.** `tests.yaml` запускает backend suite
      на нативных AMD64 и ARM64 runners для PR и push в `main`. Release
      использует те же reusable checks. Hosted-проверка обеих платформ
      ожидает запуска GitHub Actions на PR.
    - **Проверки на AMD64, 2026-11-28, issue #25.** `tests.yaml` выполняет
      проверки для PR, push в `main` и релизов на AMD64. Релиз собирает и
      публикует образы для AMD64 и ARM64 и проверяет обе платформы в manifest.
    - **Проверки контейнеров, issue #35.** CI проверяет команду HEALTHCHECK
      в сервисном образе и после `compose up --wait` использует общую с
      деплоем проверку статусов web и всех реплик background. Проверки БД
      и Redis остаются в процессе запуска приложения.
    - **Мониторинг зависимостей.** Публичный `/api/system/live/` проверяет ответ
      приложения. Защищённый отдельным секретом `/api/system/health/` сообщает
      результаты PostgreSQL и Redis и регистрирует ошибки компонентов.
  - [ ] **P9b — завершить типизацию тестов и coverage >= 90%.** Текущие gates
    не вводят недостигнутый coverage threshold и не закрывают оставшиеся
    этапы P6–P8.

## Порядок выполнения

D0 → P0 → P1 → P2 дали первый эталонный functional test; после P3–P5 выполняется
P2R, заменяющий app-level DI на тестовые monkeypatch-границы. Затем P6–P8
закрывают HTML/admin и изолированный слой, P9 включает финальные CI gates.
