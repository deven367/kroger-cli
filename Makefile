.PHONY: help sync test lint check stores price plan clean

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

stores: ## Find nearby stores via the Public API (ARGS="--zip 12345" or ARGS="--set-default ID")
	$(KROGER) stores $(ARGS)

price: ## Local prices, aisles and diet status via the Public API (ARGS="milk")
	$(KROGER) price $(ARGS)

plan: ## Plan a shopping list (pass ARGS="milk chips" or ARGS="--list groceries.txt")
	$(KROGER) plan $(ARGS)

clean: ## Remove local build and test caches
	rm -rf .pytest_cache .ruff_cache build dist *.egg-info
