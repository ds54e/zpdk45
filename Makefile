# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
TOOLS_PREFIX ?= build/tools
PYTHON ?= $(if $(wildcard $(TOOLS_PREFIX)/bin/python),$(TOOLS_PREFIX)/bin/python,python3)
TOOLS_CACHE ?= $(CURDIR)/build/cache
TOOLS_LOCK ?= $(CURDIR)/env/tools.lock.json
CHECK_PYTHON = TOOLS_PREFIX="$(TOOLS_PREFIX)" TOOLS_CACHE="$(TOOLS_CACHE)" "$(PYTHON)"
JOBS ?= 2
export TOOLS_DIGITAL ?= required
export PYTHONDONTWRITEBYTECODE := 1

.PHONY: fetch tools image tools-check check-fast check-in-container

fetch:
	./env/fetch.sh "$(TOOLS_CACHE)" --lock "$(TOOLS_LOCK)"

tools:
	./env/install-tools.sh --prefix "$(TOOLS_PREFIX)" --cache "$(TOOLS_CACHE)" --lock "$(TOOLS_LOCK)" --jobs "$(JOBS)"

image:
	python3 env/image.py --cache "$(TOOLS_CACHE)" --prefix "$(TOOLS_PREFIX)" --lock "$(TOOLS_LOCK)"

tools-check:
	python3 env/check_tools.py --prefix "$(TOOLS_PREFIX)" --lock "$(TOOLS_LOCK)"

check-fast: python-check
	TOOLS_PREFIX="$(TOOLS_PREFIX)" "$(PYTHON)" tests/run_tests.py --mode fast

check-in-container:
	python3 env/check_in_container.py

.PHONY: python-check
python-check:
	@"$(PYTHON)" env/python_requirement.py

.PHONY: pdk check check-dev check-release check-full-tests
check-full-tests: python-check
	TOOLS_PREFIX="$(TOOLS_PREFIX)" "$(PYTHON)" tests/run_tests.py --mode full
pdk: python-check
	"$(PYTHON)" -m generators.klayout.pdk --out build/pdk

check: python-check
	$(CHECK_PYTHON) -m generators.klayout.set_version --check-and-publish

check-release: check

check-dev: python-check
	$(CHECK_PYTHON) checks/run_all.py --reuse-clean build/checks/results.json

.PHONY: liberty
liberty: python-check
	TOOLS_PREFIX="$(TOOLS_PREFIX)" "$(PYTHON)" -m generators.digital.liberty.characterize --publish-shipped

.PHONY: kit-version
kit-version: python-check
	"$(PYTHON)" -m generators.klayout.set_version -- "$(VERSION)"
