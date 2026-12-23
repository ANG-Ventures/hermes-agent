#!/bin/bash
# single-file runner on a pool host; run from the staged-merge clone (r/). Used when the local gate is memory-saturated.
TEST_GATE_NO_CACHE=1 exec /home/ace/.hermes/scripts/test-gate --remote .venv/bin/python -m pytest -q -p no:cacheprovider -o addopts= "$@"
