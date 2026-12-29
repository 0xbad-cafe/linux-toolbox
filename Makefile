# linuxperf — public toolbox
#
#   make / make test   run unittest suite under tests/
#   make help

PYTHON ?= python3

.PHONY: all test help

all: test

help:
	@echo "Targets:"
	@echo "  make / make test   run tests/ (unittest discover)"
	@echo ""
	@echo "Tools are single-file scripts; scp any one into ~/bin."

test:
	$(PYTHON) -m unittest discover -s tests -v
