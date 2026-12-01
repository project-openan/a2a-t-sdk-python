"""The 11 intent keys of the OSP evaluation set.

The OSP evaluation set judges a request on a structured intent that is wider than the sample's
runtime parameter schema (``shared.task_schema.TASK_PARAM_SCHEMA``): it carries the cell RAT, the
energy-saving mode, the region, the experience requirement, carrier frequencies, the gain target,
area-level throughput targets and site-level scenario targets. The keys below are the corpus
contract; the expected values live in the case YAML and the observed values come from the
downstream's own structured reading.
"""

from __future__ import annotations

from typing import Final

#: The 11 keys, in the order used by the case files.
OSP_INTENT_KEYS: Final[tuple[str, ...]] = (
    "Operation type",
    "Energy saving cell RAT",
    "Energy saving aggressiveness",
    "Energy saving region",
    "Whether Experience-Preserving Energy Saving is Required",
    "Special Requirements for Carrier Shutdown Frequencies",
    "Energy saving time",
    "Frequencies of carriers that can be shut down",
    "Gain target",
    "Guaranteed throughput target by zone",
    "Scenario-based energy saving",
)
