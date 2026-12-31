# Guidance for contributors and coding agents

## Local artifacts

Before generating local artifacts in the repository, put them in an ignored
directory such as `.local/` or `output/`. When a tool needs a new output path,
add it to `.gitignore` before running the tool and confirm it with
`git check-ignore`. This applies to screenshots, traces, logs, generated
reports, temporary files, caches, and local editor state.

## Generated lockfile

Treat `uv.lock` as generated. Do not edit it by hand or add annotations to it;
change dependency inputs and let `uv` update the lockfile when needed. Keep
scanner exceptions and other persistent configuration outside the lockfile.

## Project structure

- `src/main.py` wires the Litestar application. `make_app()` configures
  controllers, dependencies, templates, static assets, and lifecycle hooks.
- In `src/modules/`, `views/` owns HTML controllers and `api/` owns REST
  handlers. Both call `services/` for business logic and `db/` for
  persistence. Reuse `auth/` for authentication, `schemas/` and `dto/` for
  shared types, and `common/` for shared helpers and constants.
- Domain models live in `src/modules/db/models/`, configuration in
  `src/settings/`, and frontend code in `src/static/` and `src/templates/`.

## Dynamic pages

- Prefer HTMX for dynamic page behavior. Render HTML fragments in Jinja
  and use HTMX triggers, targets and swaps for forms, lists, counters and
  updates prompted by server events.
- Keep JavaScript focused on browser-only interactions, local state and
  integrations that HTMX cannot handle directly. Avoid rebuilding server
  markup from JSON or sending the same request through two handlers.

## Imports and dependency direction

Imports must be declared at module level. Do not place imports inside functions,
methods, or other executable blocks to defer or hide a cyclic dependency.

For imports needed only for annotations, use `from typing import TYPE_CHECKING`
and an `if TYPE_CHECKING:` block, together with forward references where
needed. A runtime import cycle is an architectural issue: resolve it by
extracting a dependency-neutral contract/module or by reversing the dependency
direction. Do not work around it with a local import.

## Python conventions

- Document public classes, methods, and functions with concise docstrings that
  describe their contract, and annotate their parameters and return types.
  Apply this to new or changed public interfaces.
- Catch specific exceptions where possible. If an unexpected exception is
  handled or translated into a safe response, log its traceback and useful
  operation context at the handling boundary. Preserve the cause with
  `raise ... from exc` when translating it, avoid duplicate logs when
  propagating an exception, and do not expose sensitive details in logs or
  responses.
- Leave a blank line after `raise` and `return` before the next logical
  statement or block, including after multiline statements.
- When enum modes differ only by the function they run, use a typed,
  module-level mapping from all enum members to callables. Resolve the
  callable once and handle shared errors around the invocation.
  See `DbStartMode` and `_DB_STARTUP_CHECKS` in `src/main.py`.

## Persistence

- Keep SQL and queries in concrete repositories in
  `src/modules/db/repositories.py`. Each new repository inherits
  `BaseRepository`, sets its `model`, and takes an `AsyncSession`. Add new
  domain models under `src/modules/db/models/`.
- For simple operations, use a repository with the session from
  `get_db_session()` in `src/modules/db/dependencies.py`. The dependency
  manages the session lifetime. Follow the repository's transaction
  contract for writes.
- Use `SASessionUOW` from `src/modules/db/services.py` for atomic
  multi-step or multi-repository operations. Create it standalone or
  with an injected session, pass `uow.session` to the repositories, and
  call `uow.mark_for_commit()` when the operation should commit.

## Settings

- Access validated configuration through the cached public getters in
  `src/settings/`, such as `get_app_settings()`. Keep environment reads in
  the settings layer.
- Define domain settings with pydantic-settings `BaseSettings` and
  `SettingsConfigDict`. Use a domain prefix such as `DB_`, `REDIS_`, or
  `S3_` and `Field` for defaults and descriptions. Route new getters through
  `prepare_settings()` and cache them with `@lru_cache`.
- Add application-wide settings groups to `AppSettings` with
  `Field(default_factory=...)`. See `src/settings/app.py`, `db.py`, and
  `log.py` for existing groups.

## Template icons

- Define inline SVG icons as Jinja macros in
  `src/templates/snippets/icons.html`. Use a semantic snake_case name
  prefixed with `icon_` and put the defaulted `class` parameter on the root
  SVG. Add parameters such as `id` only when a caller needs them.
- Register the macro in `src/templates/base.html` for pages that extend the
  base. Import macros directly in snippets rendered in their own scope.
  Use the macro in page and snippet templates.
- Use a `0 0 24 24` view box and `currentColor` for outline strokes or solid
  fills. Follow existing stroke width, cap, and join conventions.

## Testing

The testing strategy and durable conventions for this project are defined in
[`.ai/testing/knowledge-base.md`](.ai/testing/knowledge-base.md). Read and
follow them before adding or changing tests.

The execution status and acceptance criteria for the test-suite migration live
in [`.ai/testing/plan.md`](.ai/testing/plan.md). Update that plan whenever a
listed step is completed, split, or materially re-scoped.
