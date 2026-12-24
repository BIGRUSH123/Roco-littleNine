PYTHON ?= python

.PHONY: install dev-install test lint lint-fix build-cy clean-cy clean

install:
	pip install -e .

dev-install:
	pip install -e ".[dev]"

test:
	pytest

lint:
	ruff check .

lint-fix:
	ruff check --fix .

build-cy:
	$(PYTHON) -c "from Cython.Build import cythonize; from setuptools import Extension, setup; setup(name='snapshot_cy', ext_modules=cythonize([Extension('backend.engine.snapshot_cy', ['backend/engine/snapshot_cy.pyx'])], compiler_directives={'language_level': '3'}, annotate=False), script_args=['build_ext', '--inplace'])"

clean-cy:
	rm -f backend/engine/snapshot_cy.c backend/engine/snapshot_cy.html backend/engine/snapshot_cy.*.pyd backend/engine/snapshot_cy.*.so
	rm -rf build/

clean: clean-cy
	rm -rf __pycache__ .pytest_cache .ruff_cache
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name .pytest_cache -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name *.egg-info -exec rm -rf {} + 2>/dev/null || true
