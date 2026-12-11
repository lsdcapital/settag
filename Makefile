.PHONY: help build update check check-site deploy fix format lint typecheck test release clean

BUMP ?= patch

help:
	@echo "Available targets:"
	@echo "  make build        - Set up development environment (Python and site)"
	@echo "  make update       - Bump Python packages, site packages, and pinned actions"
	@echo "  make check        - Run all quality checks (lint, format, typecheck, test, site)"
	@echo "  make check-site   - Lint, format-check, typecheck, build, and verify the site"
	@echo "  make deploy       - Check the marketing site, then deploy it to Cloudflare"
	@echo "  make fix          - Auto-fix Python and site lint/format issues"
	@echo "  make format       - Format Python and site code"
	@echo "  make lint         - Lint Python and site code"
	@echo "  make typecheck    - Type check Python and site code"
	@echo "  make test         - Run pytest"
	@echo "  make release      - Check, bump, commit, tag, and publish the next patch release"
	@echo "                      Use BUMP=minor|major for larger releases, YES=1 to skip prompt"
	@echo "  make clean        - Clean up cache files"
	@echo "  make help         - Show this help message"

build:
	uv sync --group dev
	cd site && pnpm install --frozen-lockfile

# Three dependency sets live in this repository and no single tool sees all of
# them: uv owns uv.lock (within the ranges in pyproject.toml), pnpm owns
# site/pnpm-lock.yaml, and the commit-pinned actions in .github/workflows are
# plain YAML. `pnpm up -i` is interactive; pinact rewrites each pin to the
# latest release and keeps the version comment beside it.
update:
	uv sync --group dev --upgrade
	cd site && pnpm run update
	@command -v pinact >/dev/null || { echo "pinact is not installed: brew install pinact"; exit 1; }
	pinact run --update

check:
	@echo "\n========================================================"
	@echo "Checking lockfile..."
	@echo "========================================================"
	uv lock --check
	@echo "\n========================================================"
	@echo "Running lint..."
	@echo "========================================================"
	uv run ruff check .
	@echo "\n========================================================"
	@echo "Running format check..."
	@echo "========================================================"
	uv run ruff format --check .
	@echo "\n========================================================"
	@echo "Running typecheck..."
	@echo "========================================================"
	uv run ty check
	@echo "\n========================================================"
	@echo "Running tests..."
	@echo "========================================================"
	uv run pytest
	@$(MAKE) --no-print-directory check-site
	@echo "\n========================================================"
	@echo "✅ All checks passed!"
	@echo "========================================================"

# The same steps site.yml runs: oxlint and oxfmt are the site's lint and
# format tools, tsc its type check. The grep guards against prerendering silently emitting an empty
# shell, which a successful build would not otherwise reveal.
check-site:
	@echo "\n========================================================"
	@echo "Running site lint, format check, typecheck, and build..."
	@echo "========================================================"
	cd site && pnpm lint
	cd site && pnpm format:check
	cd site && pnpm typecheck
	cd site && pnpm build
	cd site && pnpm run verify:prerender

# The site's deploy script reads the Cloudflare account and token from Doppler
# settag/prod; see site/README.md for why it must not fall back to wrangler's
# logged-in account. check-site builds and verifies the prerendered output once.
deploy: check-site
	cd site && pnpm run deploy:built

format:
	uv run ruff format .
	cd site && pnpm format

fix:
	uv run ruff check . --fix
	uv run ruff format .
	cd site && pnpm lint --fix
	cd site && pnpm format

lint:
	uv run ruff check .
	cd site && pnpm lint

typecheck:
	uv run ty check
	cd site && pnpm typecheck

test:
	uv run pytest

# The release script refuses dirty, non-main, or unsynchronized trees before it
# changes anything. The final atomic push makes the version commit and its tag
# visible together; pushing the tag starts .github/workflows/release.yml.
release:
	python3 scripts/release.py --bump "$(BUMP)" $(if $(filter 1,$(YES)),--yes,)

clean:
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name .pytest_cache -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name .ruff_cache -exec rm -rf {} + 2>/dev/null || true
	find . -type f -name "*.pyc" -delete
	rm -rf site/dist
