.PHONY: check lock fmt lint types imports determinism test
check: lock fmt lint types imports determinism test

lock:        ; uv lock --check
fmt:         ; uv run ruff format --check .
lint:        ; uv run ruff check .
types:       ; uv run mypy
imports:     ; uv run lint-imports
determinism: ; uv run python tools/check_determinism.py packages
test:        ; uv run pytest
