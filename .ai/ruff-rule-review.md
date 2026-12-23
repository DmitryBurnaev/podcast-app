# Ruff rule review

The lint selection in `pyproject.toml` is explicit. The baseline Pyflakes and
pycodestyle groups are retained; individual additional rules catch local imports,
parameter shadowing, self-assignment, unused suppressions, empty type-checking
blocks, and eager f-string logging.

The following candidates were reviewed but are not enabled project-wide:

- `I001` would reorder imports in application startup, framework registration,
  tests, and historical migrations. Import order can have side effects and needs
  a separate review before a bulk change.
- `TC001`–`TC003`, `UP037`, and `RUF012` can alter or misinterpret annotations
  and class attributes inspected at runtime by Litestar, SQLAlchemy, and
  Pydantic. Move an import or annotate a class attribute only after checking
  its framework contract.
- `BLE001` overlooks some broad handlers that already log tracebacks, while
  other handlers mark process, cleanup, and retry boundaries. Narrowing or
  changing these handlers requires reviewing the specific failure contract.
- `ASYNC230` and `ASYNC240` identify real synchronous filesystem operations in
  async paths, as well as small test fakes. Moving these operations to threads
  changes cancellation and resource-lifetime behavior and merits separate work.
- `TRY400` would add tracebacks to expected errors and duplicate logs at some
  translation boundaries. `TRY401` removes context that may be useful to log
  consumers. Choose logging behavior at each boundary rather than apply either
  rule indiscriminately.

The excluded rules are not a declaration that all current findings are safe;
they remain candidates for targeted follow-up. Generated and historical
migrations are checked by the selected rules without rewriting their imports.
