.DEFAULT_GOAL := prepare

# Signing identity for the standalone binaries: the same stable identity the .app
# is signed with, so macOS TCC grants keyed to it survive rebuilds. CI exports
# APPLE_SIGNING_IDENTITY (Developer ID) and that wins; with no identity installed
# the value stays empty and PyInstaller signs ad-hoc.
#
# Resolved inside the recipes, once per target: as a make variable it would run
# `security find-identity` either on every `make` (immediate) or on every
# expansion (recursive).
RESOLVE_IDENT = IDENT="$${APPLE_SIGNING_IDENTITY:-$$(security find-identity -v -p codesigning 2>/dev/null | grep -qF '"OpenKimo Local Signing"' && echo 'OpenKimo Local Signing')}";

# Loud, because the failure is otherwise silent: an empty IDENT makes PyInstaller
# sign ad-hoc, whose designated requirement is a per-build cdhash — System
# Settings keeps showing the TCC grants as enabled while the app stops matching
# them. On Linux/Windows there is nothing to sign, so stay quiet there.
WARN_NO_IDENT = if [ -z "$$IDENT" ] && [ "$$(uname -s)" = Darwin ]; then echo "!! No code-signing identity resolved: signing ad-hoc, so macOS TCC grants will not survive the next rebuild (run packaging/make_local_signing_identity.sh)."; fi;

# `scripts/inject_build_sha.py` rewrites the tracked src/kimo_cli/_build_info.py in
# place. Build recipes back it up first and restore it on exit, so the checkout
# stays clean and later local runs keep BUILD_SHA = "".
BACKUP_BUILD_INFO = cp src/kimo_cli/_build_info.py src/kimo_cli/_build_info.py.bak && \
	trap 'mv -f src/kimo_cli/_build_info.py.bak src/kimo_cli/_build_info.py' EXIT &&

# build-bin and build-bin-onedir both inject the build SHA and both drove
# PyInstaller through the default `dist/` (where `kimo` names both the one-file
# binary and the one-dir COLLECT directory); running them together corrupted
# each other's output. They each get private dist/work directories, and this
# keeps them from running at the same time.
.NOTPARALLEL: build-bin build-bin-onedir

.PHONY: help
help: ## Show available make targets.
	@echo "Available make targets:"
	@awk 'BEGIN { FS = ":.*## " } /^[A-Za-z0-9_.-]+:.*## / { printf "  %-20s %s\n", $$1, $$2 }' $(MAKEFILE_LIST)

.PHONY: install-prek
install-prek: ## Install prek and repo git hooks.
	@echo "==> Installing prek"
	@uv tool install prek
	@echo "==> Installing git hooks with prek"
	@uv tool run prek install

.PHONY: prepare
prepare: download-deps ## Sync dependencies for all workspace packages and install git hooks.
	@echo "==> Syncing dependencies for all workspace packages"
	@uv sync --frozen --all-extras --all-packages
	@echo "==> Ensuring Python 3.12 is available (release/CI interpreter for make test-release)"
	@uv python install 3.12
	@if command -v npm >/dev/null 2>&1; then \
		echo "==> Installing web and vis dependencies (npm ci)"; \
		npm --prefix web ci && npm --prefix vis ci; \
	else \
		echo "==> npm not found, skipping web dependencies (install Node.js 24+ for web checks)"; \
	fi
	@echo "==> Enabling repo git hooks (.githooks, including pre-push checks)"
	@git config core.hooksPath .githooks

.PHONY: prepare-build
prepare-build: download-deps ## Sync dependencies for releases without workspace sources.
	@echo "==> Syncing dependencies for release builds (no sources)"
	@uv sync --frozen --all-extras --all-packages --no-sources

# for kimo web development
.PHONY: web-back web-front
web-back: ## Start web backend with uvicorn (reload enabled).
	@LOG_LEVEL=DEBUG uv run uvicorn kimo_cli.web.app:create_app --factory --reload --port 5494
web-front: ## Start web frontend (vite dev server).
	@npm --prefix web run dev

# for kimo vis development
.PHONY: vis-back vis-front
vis-back: ## Start vis backend with uvicorn (reload enabled).
	@LOG_LEVEL=DEBUG uv run uvicorn kimo_cli.vis.app:create_app --factory --reload --port 5495
vis-front: ## Start vis frontend (vite dev server).
	@npm --prefix vis run dev

.PHONY: format format-kimo-cli format-kosong format-pykaos format-web
format: format-kimo-cli format-kosong format-pykaos format-web ## Auto-format all workspace packages.
format-kimo-cli: ## Auto-format Kimo Code CLI sources with ruff.
	@echo "==> Formatting Kimo Code CLI sources"
	@uv run ruff check --fix src tests benchmarks
	@uv run ruff format src tests benchmarks
format-kosong: ## Auto-format kosong sources with ruff.
	@echo "==> Formatting kosong sources"
	@uv run --project packages/kosong --directory packages/kosong ruff check --fix
	@uv run --project packages/kosong --directory packages/kosong ruff format
format-pykaos: ## Auto-format pykaos sources with ruff.
	@echo "==> Formatting pykaos sources"
	@uv run --project packages/kaos --directory packages/kaos ruff check --fix
	@uv run --project packages/kaos --directory packages/kaos ruff format
format-web: ## Auto-format web sources with biome.
	@echo "==> Formatting web sources"
	@npm --prefix web run format

.PHONY: gen-changelog gen-docs
gen-changelog: ## Generate changelog with Kimo Code CLI.
	@echo "==> Generating changelog"
	@uv run kimo --yolo --prompt /skill:gen-changelog
gen-docs: ## Generate user docs with Kimo Code CLI.
	@echo "==> Generating user docs"
	@uv run kimo --yolo --prompt /skill:gen-docs

.PHONY: check check-kimo-cli check-kosong check-pykaos check-web
check: check-kimo-cli check-kosong check-pykaos check-web ## Run linting and type checks for all packages.

check-kimo-cli: ## Run linting and type checks for Kimo Code CLI.
	@echo "==> Checking Kimo Code CLI (ruff + web pyright blocking; full pyright + ty non-blocking)"
	@uv run ruff check src tests benchmarks
	@uv run ruff format --check src tests benchmarks
	@uv run ruff check --select E9,F63,F7,F82 app packaging scripts .github/scripts
	@uv run pyright src/kimo_cli/web/
	@uv run pyright || true
	@uv run ty check || true

.PHONY: check-windows check-linux test-release
check-windows: ## Type-check Windows-only code paths without a Windows host.
	@echo "==> Checking Windows platform branches (pyright --pythonplatform Windows)"
	@uv run pyright --pythonplatform Windows --pythonversion 3.12 src/kimo_cli/tools/shell src/kimo_cli/background src/kimo_cli/web/api/open_in.py src/kimo_cli/web/config_reload.py src/kimo_cli/utils/shell_quoting.py

check-linux: ## Type-check Linux-only code paths without a Linux host.
	@echo "==> Checking Linux platform branches (pyright --pythonplatform Linux)"
	@uv run pyright --pythonplatform Linux --pythonversion 3.12 src/kimo_cli/tools/shell src/kimo_cli/background src/kimo_cli/web/api/open_in.py src/kimo_cli/web/config_reload.py src/kimo_cli/utils/shell_quoting.py

test-release: ## Run kimo-cli tests + e2e on Python 3.12 (the release/CI interpreter).
	@echo "==> Running Kimo Code CLI tests on Python 3.12 (release interpreter)"
	@UV_PYTHON=3.12 uv run pytest tests -q --inline-snapshot=disable
	@UV_PYTHON=3.12 uv run pytest tests_e2e -q --inline-snapshot=disable

check-kosong: ## Run linting and type checks for kosong.
	@echo "==> Checking kosong (ruff blocking; pyright + ty non-blocking)"
	@uv run --project packages/kosong --directory packages/kosong ruff check
	@uv run --project packages/kosong --directory packages/kosong ruff format --check
	@uv run --project packages/kosong --directory packages/kosong pyright || true
	@uv run --project packages/kosong --directory packages/kosong ty check || true

check-pykaos: ## Run linting and type checks for pykaos.
	@echo "==> Checking pykaos (ruff blocking; pyright + ty non-blocking)"
	@uv run --project packages/kaos --directory packages/kaos ruff check
	@uv run --project packages/kaos --directory packages/kaos ruff format --check
	@uv run --project packages/kaos --directory packages/kaos pyright || true
	@uv run --project packages/kaos --directory packages/kaos ty check || true

check-web: ## Run linting and type checks for web.
	@echo "==> Checking web (biome + tsc)"
	@if command -v npm >/dev/null 2>&1; then \
		npm --prefix web run lint && npm --prefix web run typecheck; \
	else \
		echo "npm not found. Install Node.js (npm) to run web checks."; \
		exit 1; \
	fi

.PHONY: test test-kimo-cli test-kosong test-pykaos test-web
test: test-kimo-cli test-kosong test-pykaos test-web ## Run all test suites.

test-web: ## Run Web frontend tests.
	@echo "==> Running Web tests"
	@cd web && npm run typecheck && npm run test:unit && npm run test:components

test-kimo-cli: ## Run Kimo Code CLI tests.
	@echo "==> Running Kimo Code CLI tests"
	@uv run pytest tests -vv --inline-snapshot=disable
	@uv run pytest tests_e2e -vv --inline-snapshot=disable

test-kosong: ## Run kosong tests (including doctests).
	@echo "==> Running kosong tests"
	@uv run --project packages/kosong --directory packages/kosong pytest --doctest-modules -vv

test-pykaos: ## Run pykaos tests.
	@echo "==> Running pykaos tests"
	@uv run --project packages/kaos --directory packages/kaos pytest tests -vv

.PHONY: app verify-app
app: ## Build the macOS .app + .dmg (signed with [build] sign_identity).
	@echo "==> Building the macOS app bundle"
	@# `uv run python`, not the host `python3`: the build imports `tomllib`
	@# (python 3.11+), while a stock macOS `python3` is 3.9. venvstacks itself is
	@# reached through `uvx`, so it need not be installed in this environment.
	@cd packaging && uv run python build.py

verify-app: ## Check the installed .app signature (TCC grants depend on it).
	@packaging/sign_app.sh --verify-only /Applications/OpenKimo.app

.PHONY: bench-cua
bench-cua: ## Benchmark the computer-use layer (frames saved, per-call overhead).
	@uv run python scripts/bench_cua.py

.PHONY: build build-kimo-cli build-kosong build-pykaos build-web build-vis build-bin build-bin-onedir
build: build-web build-vis build-kimo-cli build-kosong build-pykaos ## Build Python packages and UIs for release.

build-kimo-cli: build-web build-vis ## Build the kimo-cli sdist and wheel.
	@$(BACKUP_BUILD_INFO) { \
		echo "==> Injecting build SHA"; \
		uv run scripts/inject_build_sha.py || exit 1; \
		echo "==> Building kimo-cli distributions"; \
		uv build --package kimo-cli --no-sources --out-dir dist || exit 1; \
	}

build-kosong: ## Build the kosong sdist and wheel.
	@echo "==> Building kosong distributions"
	@uv build --package kosong --no-sources --out-dir dist/kosong

build-pykaos: ## Build the pykaos sdist and wheel.
	@echo "==> Building pykaos distributions"
	@uv build --package pykaos --no-sources --out-dir dist/pykaos

build-web: ## Build web UI and sync into kimo-cli package.
	@echo "==> Building web UI"
	@uv run scripts/build_web.py

build-vis: ## Build vis UI and sync into kimo-cli package.
	@echo "==> Building vis UI"
	@uv run scripts/build_vis.py

build-bin: build-web build-vis ## Build the standalone executable with PyInstaller (one-file mode).
	@$(BACKUP_BUILD_INFO) { \
		echo "==> Injecting build SHA"; \
		KIMO_BUILD_SHA=$$(git rev-parse HEAD 2>/dev/null | cut -c1-12) uv run scripts/inject_build_sha.py || exit 1; \
		echo "==> Building PyInstaller binary (one-file)"; \
		rm -rf dist/onefile build/onefile; \
		$(RESOLVE_IDENT) $(WARN_NO_IDENT) KIMO_BUILD_SHA=$$(git rev-parse HEAD 2>/dev/null | cut -c1-12) \
			APPLE_SIGNING_IDENTITY="$$IDENT" uv run --frozen --all-extras --all-packages pyinstaller \
			--distpath dist/onefile --workpath build/onefile --noconfirm kimo.spec || exit 1; \
		if [ -f dist/onefile/kimo.exe ] || [ -f dist/onefile/kimo ]; then :; \
			else echo "!! PyInstaller produced no one-file executable in dist/onefile"; exit 1; fi; \
		if [ -n "$$IDENT" ]; then \
			packaging/sign_app.sh --verify-only "dist/onefile/kimo" || exit 1; fi; \
	}

build-bin-onedir: build-web build-vis ## Build the standalone executable with PyInstaller (one-dir mode).
	@$(BACKUP_BUILD_INFO) { \
		echo "==> Injecting build SHA"; \
		KIMO_BUILD_SHA=$$(git rev-parse HEAD 2>/dev/null | cut -c1-12) uv run scripts/inject_build_sha.py || exit 1; \
		echo "==> Building PyInstaller binary (one-dir)"; \
		rm -rf dist/onedir build/onedir; \
		$(RESOLVE_IDENT) $(WARN_NO_IDENT) KIMO_BUILD_SHA=$$(git rev-parse HEAD 2>/dev/null | cut -c1-12) \
			APPLE_SIGNING_IDENTITY="$$IDENT" PYINSTALLER_ONEDIR=1 uv run --frozen --all-extras --all-packages pyinstaller \
			--distpath dist/onedir --workpath build/onedir --noconfirm kimo.spec || exit 1; \
		if [ -f dist/onedir/kimo/kimo-exe.exe ]; then mv dist/onedir/kimo/kimo-exe.exe dist/onedir/kimo/kimo.exe; \
			elif [ -f dist/onedir/kimo/kimo-exe ]; then mv dist/onedir/kimo/kimo-exe dist/onedir/kimo/kimo; \
			else echo "!! PyInstaller produced no one-dir executable in dist/onedir/kimo"; exit 1; fi; \
		if [ -f dist/onedir/kimo/kimo.exe ] || [ -f dist/onedir/kimo/kimo ]; then :; \
			else echo "!! final one-dir executable missing under dist/onedir/kimo"; exit 1; fi; \
		if [ -n "$$IDENT" ]; then \
			packaging/sign_app.sh --verify-only "dist/onedir/kimo/kimo" || exit 1; fi; \
	}

.PHONY: ai-test
ai-test: ## Run the test suite with Kimo Code CLI.
	@echo "==> Running AI test suite"
	@uv run tests_ai/scripts/run.py tests_ai

include src/kimo_cli/deps/Makefile
