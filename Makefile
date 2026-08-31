.PHONY: test install-local

test:
	uv run pytest

install-local:
	uv tool install --force --editable .
