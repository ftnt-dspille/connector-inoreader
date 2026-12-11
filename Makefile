RUFF := uvx ruff@0.17.6

.PHONY: ci hooks

# Same commands as .github/workflows/tests.yml (needs uv and pytest).
ci:
	$(RUFF) check
	$(RUFF) format --check
	python3 tools/check_manifest.py
	pytest -q

# Point git at the tracked .githooks/ directory (pre-push runs make ci).
hooks:
	git config core.hooksPath .githooks
