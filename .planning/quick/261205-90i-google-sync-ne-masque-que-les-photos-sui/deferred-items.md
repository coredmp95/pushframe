# Deferred items — quick task 261205-90i

Pre-existing, seen during execution, not fixed (out of scope).

1. `tests/test_gsync_execute.py::_jpeg(n)` returns identical bytes for some
   neighbouring `n` (4/5, 6/7, 9/10/11), so `_assets_for(n)` holds duplicate
   md5s for n >= 5. The new tests use `_photo(n)` instead; the older helper is
   unchanged.
2. `README.md` and `docs/CLI.md` say mirror state is "per pair". That holds for
   interactive `--pair`/`--all` runs only: `schedule add --pair` jobs are
   rendered as `google-sync "<album>" --frame "<frame>"` and use the shared
   default manifest. This now matters more, because the manifest scopes
   removals. `docs/INTERNALS.md` states it correctly.
3. A `photos.app.goo.gl/...` short link is refused in single-album mode
   (`album share token is not a safe directory name`), because the whole URL
   becomes the album token.
4. `docs/CLI.md` says an "account-level mass-hide guard applies across the
   whole run" for `--all`; the code applies the threshold per pair.
