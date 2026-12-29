.PHONY: help sync test lint check clean login status offers clip clip-dry rewards plan survey stores price

UV ?= uv
KROGER := $(UV) run kroger
ARGS ?=

help: ## Show available targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}'

sync: ## Install project and dev dependencies via uv
	$(UV) sync --dev

test: ## Run the pytest suite
	$(UV) run pytest $(ARGS)

lint: ## Run ruff linter
	$(UV) run ruff check .

check: lint test ## Run linter and tests

login: ## Sign in interactively in a browser window and save the session
	$(KROGER) login $(ARGS)

status: ## Show saved session status (offline)
	$(KROGER) login --status $(ARGS)

offers: ## List ranked coupons with diet verdicts (read-only)
	$(KROGER) offers $(ARGS)

clip-dry: ## Preview which coupons would be clipped without clipping
	$(KROGER) clip-coupons --dry-run $(ARGS)

clip: ## Clip top diet-compatible coupons
	$(KROGER) clip-coupons $(ARGS)

rewards: ## Show expiring fuel points and grocery-vs-fuel recommendation
	$(KROGER) rewards $(ARGS)

plan: ## Plan a shopping list (pass ARGS="milk chips" or ARGS="--list groceries.txt")
	$(KROGER) plan $(ARGS)

stores: ## Find nearby stores via the Public API (ARGS="--zip 12345" or ARGS="--set-default ID")
	$(KROGER) stores $(ARGS)

price: ## Local prices, aisles and diet status via the Public API (ARGS="milk")
	$(KROGER) price $(ARGS)

survey: ## Fetch pre-filled survey link for your latest receipt
	$(KROGER) survey $(ARGS)

clean: ## Remove local build and test caches
	rm -rf .pytest_cache .ruff_cache build dist *.egg-info
