# SPDX-FileCopyrightText: 2026 The ZPDK45 contributors
# SPDX-License-Identifier: Apache-2.0
TOOLS_PREFIX ?= build/tools
ifeq ($(strip $(TOOLS_PREFIX)),)
$(error TOOLS_PREFIX must not be empty)
endif
# The marker keeps firstword from skipping leading spaces. Only inspect the
# first character and keep the original prefix intact, even across spaces.
prefix_at = $(if $(filter x/%,$(firstword x$(TOOLS_PREFIX))),,$(1)/)$(TOOLS_PREFIX)
TOOLS_PREFIX_ABS := $(call prefix_at,$(CURDIR))
# Use single quotes for paths containing shell metacharacters that are
# still active inside double quotes, including a literal $ in the checkout.
sq := '
needs_literal = $(or $(findstring $$,$(1)),$(findstring `,$(1)),$(findstring ",$(1)),$(findstring \,$(1)))
quote = $(if $(needs_literal),'$(subst $(sq),$(sq)\$(sq)$(sq),$(1))',"$(1)")
PINNED_PYTHON_OK := $(shell test -x $(call quote,$(TOOLS_PREFIX_ABS)/bin/python) && echo yes)
PYTHON ?= $(if $(PINNED_PYTHON_OK),$(TOOLS_PREFIX_ABS)/bin/python,python3)
RUN_PYTHON = $(call quote,$(PYTHON))
TOOLS_CACHE ?= $(CURDIR)/build/cache
TOOLS_LOCK ?= $(CURDIR)/env/tools.lock.json
CHECK_PYTHON = TOOLS_PREFIX=$(call quote,$(TOOLS_PREFIX_ABS)) TOOLS_CACHE=$(call quote,$(TOOLS_CACHE)) $(RUN_PYTHON)
JOBS ?= 2
export TOOLS_DIGITAL ?= required
export PYTHONDONTWRITEBYTECODE := 1

.PHONY: fetch tools image tools-check check-fast check-in-container

fetch:
	./env/fetch.sh $(call quote,$(TOOLS_CACHE)) --lock $(call quote,$(TOOLS_LOCK))

tools tools-check: override export TOOLS_PREFIX := $(TOOLS_PREFIX_ABS)
image: override export TOOLS_PREFIX := $(call prefix_at,/opt/zpdk45)
tools:
	./env/install-tools.sh --prefix $(call quote,$(TOOLS_PREFIX)) --cache $(call quote,$(TOOLS_CACHE)) --lock $(call quote,$(TOOLS_LOCK)) --jobs "$(JOBS)"

image:
	python3 env/image.py --cache $(call quote,$(TOOLS_CACHE)) --prefix $(call quote,$(TOOLS_PREFIX)) --lock $(call quote,$(TOOLS_LOCK))

tools-check:
	python3 env/check_tools.py --prefix $(call quote,$(TOOLS_PREFIX)) --lock $(call quote,$(TOOLS_LOCK))

check-fast: python-check
	$(CHECK_PYTHON) tests/run_tests.py --mode fast

check-in-container:
	python3 env/check_in_container.py

.PHONY: python-check
python-check:
	@$(RUN_PYTHON) env/python_requirement.py

.PHONY: pdk check check-dev check-release check-full-tests
check-full-tests: python-check
	TOOLS_PREFIX=$(call quote,$(TOOLS_PREFIX_ABS)) $(RUN_PYTHON) tests/run_tests.py --mode full
pdk: python-check
	$(RUN_PYTHON) -m generators.klayout.pdk --out build/pdk

check: python-check
	$(CHECK_PYTHON) -m generators.klayout.set_version --check-and-publish

check-release: check

check-dev: python-check
	$(CHECK_PYTHON) checks/run_all.py --reuse-clean build/checks/results.json

.PHONY: liberty
liberty: python-check
	TOOLS_PREFIX=$(call quote,$(TOOLS_PREFIX_ABS)) $(RUN_PYTHON) -m generators.digital.liberty.characterize --publish-shipped

.PHONY: kit-version
kit-version: python-check
	$(RUN_PYTHON) -m generators.klayout.set_version -- "$(VERSION)"
