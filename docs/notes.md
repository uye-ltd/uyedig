# Notes

## Build Backend

`uv_build` loads the `uyedig` package from `src/`:

```toml
[tool.uv.build-backend]
module-name = "uyedig"
module-root = "src"
```

The wheel includes `py.typed`, so type checkers use the package's inline annotations.

## structlog Integration

`uyedig.logs.setup_logging()` (the `logs` extra) connects [structlog](https://www.structlog.org/) to stdlib logging through `ProcessorFormatter`:

- Library modules use stdlib loggers; their records and structlog events share the same handlers.
- Console logs use colourised `ConsoleRenderer` output or JSON with `LogSettings(format="json")` (`UYEDIG_LOG__FORMAT=json` for the command).
- File logs use JSON and are written only when `LogSettings.dir` (`UYEDIG_LOG__DIR`) is set.
- Timestamps are ISO 8601 in UTC.
- `structlog.contextvars.bind_contextvars()` adds fields to subsequent logs in the current context.

The library never calls `setup_logging()` itself. An application that already configures logging or structlog should skip it.

## Documentation Toolchain

The site is built with [ProperDocs](https://properdocs.org/), a maintained continuation of MkDocs 1.x that reads the same configuration (`properdocs.yml`) and runs MkDocs themes and plugins unchanged. MkDocs 2.0 drops the plugin and theme system, and Material for MkDocs requires `mkdocs<2`, so the `mkdocs` package stays on 1.x as a library dependency of the plugins. Running `properdocs` instead of `mkdocs` also avoids the MkDocs 2.0 warnings printed by Material and the plugins.

[Zensical](https://zensical.org/), the successor to Material for MkDocs, does not support `mkdocs-gen-files` yet; the API reference and configuration pages depend on it.

## Commitizen & Versioning

[Commitizen](https://commitizen-tools.github.io/commitizen/) reads Conventional Commit messages to select the next version and update `CHANGELOG.md`. Its settings are in `pyproject.toml`:

```toml
version_provider = "uv"
update_changelog_on_bump = true
major_version_zero = true
```

The `commit-msg` hook checks Conventional Commit format.

## CI Workflows

`.github/workflows/ci.yml` triggers on push and pull request to `main` and `dev` and is reusable via `workflow_call`. Its permissions are `contents: read`, and actions are pinned to commit SHAs. The `build` job smoke-tests the wheel with a base install without extras, then with the `cli` extra, builds the docs strictly, and runs `poe audit` (pip-audit over project dependencies with all extras, no dependency groups), so an advisory in a development dependency cannot block a release.

`.github/workflows/release.yml` runs on version tags (`v*`) and `workflow_dispatch`. It runs CI first; on tags it checks that the tag matches `uv version --short`, builds `dist/` and uploads it as the `dist` artifact; nothing is published to PyPI, and the package is installed from GitHub. The `docs` job deploys the site to GitHub Pages through the `github-pages` environment: Pages Source must be **GitHub Actions** (Settings → Pages), and the environment must allow `v*` tags. Site: https://uye-ltd.github.io/uyedig/

The `image` job runs after CI and the wheel build. It builds the verified Dockerfile from the same release revision for `linux/amd64` and `linux/arm64`, asserts that the CLI inside each platform's image reports the project version, and runs `uyedig sources` in both images. On tags it logs in to GHCR with `GITHUB_TOKEN`, publishes `ghcr.io/uye-ltd/uyedig:vX.Y.Z` for both platforms, and records the published index digest, version, and revision in the job summary. The `packages: write` permission exists only in this job, and the workflow keeps `contents: read`. A manual run builds and verifies the image and publishes nothing. A `GITHUB_TOKEN` push from this public repository creates the package public and links it to the repository through the image's source label; a push from a private repository would create it private. After the first release, verify both properties without signing in: `docker pull` with an empty Docker configuration and the package page under the repository.

`.github/workflows/audit.yml` runs weekly (Mondays) and on `workflow_dispatch` with `contents: read`: `poe audit-all` (pip-audit over all dependency groups and extras) and a trivy scan of the repository for CRITICAL and HIGH findings. Trivy runs here rather than in CI because its scan of `uv.lock` may include development dependencies.

`.github/workflows/macos.yml` runs `poe test` on `macos-latest` on pushes to `main`, weekly (Mondays), and on `workflow_dispatch` with `contents: read`. It is separate from CI because hosted macOS runners can stay unavailable for hours, while a release publishes only Linux images and the docs.

Dependabot opens weekly grouped pull requests for uv dependencies, GitHub Actions, and pre-commit hooks (`.github/dependabot.yml`).
