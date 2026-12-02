"""Root conftest for the certifier test suite.

Ensures the certifier package root is importable regardless of the working
directory pytest is invoked from, so module imports like ``from utils...``
and ``from aggregator...`` resolve consistently.
"""

import sys
from pathlib import Path

_CERTIFIER_ROOT = Path(__file__).resolve().parent
if str(_CERTIFIER_ROOT) not in sys.path:
    sys.path.insert(0, str(_CERTIFIER_ROOT))


# ── Domain-metrics registry for tests ────────────────────────────────────────
# The shipped configs/domain_metrics.yml has no tag that lacks Detection/Mitigation
# (`sre` selects everything, `default` selects no quantitative metric). Several tests need
# a tag that selects only some metrics to exercise the gate's filtering, so every test
# runs against the shipped registry plus ONE test-only tag, "flash". It exists only in
# this temp copy; tests that check the shipped file itself read SHIPPED_REGISTRY_PATH.
import pytest
import yaml

SHIPPED_REGISTRY_PATH = _CERTIFIER_ROOT / "configs" / "domain_metrics.yml"


@pytest.fixture(autouse=True)
def _domain_registry_with_test_tag(tmp_path, monkeypatch):
    from utils import domain_metrics as dm

    reg = yaml.safe_load(SHIPPED_REGISTRY_PATH.read_text(encoding="utf-8"))
    reg["domains"]["flash"] = ["Action_Correctness", "Quality", "RAI", "Privacy"]  # test-only
    path = tmp_path / "domain_metrics.test.yml"
    path.write_text(yaml.safe_dump(reg, sort_keys=False), encoding="utf-8")
    monkeypatch.setattr(dm, "DEFAULT_REGISTRY_PATH", path)
    dm.clear_registry_cache()
    yield
    dm.clear_registry_cache()
