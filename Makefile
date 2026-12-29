# linux-toolbox — public host toolbox (scp/rsync/symlink into ~/bin)
#
#   make / make status   per-tool test status (succinct)
#   make test            full verbose unittest suite
#   make help

ROOT   := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
PYTHON ?= python3

.PHONY: all status test help

all: status

help:
	@echo "Targets:"
	@echo "  make / make status   per-tool tests (pass/FAIL/missing)"
	@echo "  make test            verbose unittest discover"
	@echo ""
	@echo "Tools are single-file scripts; scp any one into ~/bin."

status:
	@$(PYTHON) $(ROOT)/scripts/status.py

test:
	$(PYTHON) -m unittest discover -s tests -v
