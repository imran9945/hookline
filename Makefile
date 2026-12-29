.PHONY: key up tenant check
key: ## Write a new encryption key to .env, unless there is one
	@test -f .env || echo "HOOKLINE_ENCRYPTION_KEY=$$(python3 -c 'import base64,os;print(base64.urlsafe_b64encode(os.urandom(32)).decode())')" > .env
up: key ## Start everything
	docker compose up --build -d --wait db api worker
tenant: ## Add a customer and print their API key
	@docker compose run --rm -T api add-tenant local
check: ## What CI runs
	uv run ruff check .
	uv run ruff format --check .
	uv run mypy
	uv run pytest
