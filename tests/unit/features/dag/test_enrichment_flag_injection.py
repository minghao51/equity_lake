"""A flag and its enrichment node cannot drift apart, in either direction.

Stage A0 of the text-insight plan removed two opt-in features that existed as
both a node and a flag yet could never fire: ``enable_news_sentiment`` and
``enable_social_sentiment`` read silver tables whose contract lacked the
identity and clock columns the merges required, so every call returned the
empty-column frame and the ``*_available`` flag stayed pinned at ``0``. Silent
no-ops are invisible to value assertions, so this guard checks the wiring
itself:

* every ``enable_*`` parameter of an ``enrichments_04`` node is forwarded by
  ``FeaturePipeline.compute_enriched`` (no node without a flag), and
* every ``enable_*`` parameter or forwarded flag of ``compute_enriched``
  belongs to a real node (no flag without a node).

The scan is over the *source* of ``compute_enriched`` rather than one call
shape: the forwarded flags are the ``enable_*`` string keys of every dict
literal in the function, so a refactor from ``inputs={...}`` to a positional
argument (``dr.execute(nodes, flags_dict)``) is still checked, as is a dict
built earlier and passed by name.
"""

from __future__ import annotations

import ast
import inspect
import textwrap
from typing import Any

from equity_lake.features.dag import enrichments_04
from equity_lake.features.pipeline import FeaturePipeline

_FLAG_PREFIX = "enable_"


def _node_flags() -> dict[str, str]:
    """Map each opt-in flag to the enrichment node that declares it."""
    flags: dict[str, str] = {}
    for name, function in vars(enrichments_04).items():
        if name.startswith("_") or not inspect.isfunction(function) or function.__module__ != enrichments_04.__name__:
            continue
        for parameter in inspect.signature(function).parameters:
            if parameter.startswith(_FLAG_PREFIX):
                flags[parameter] = name
    return flags


def _forwarded_flags(source: str) -> dict[str, str]:
    """Map each flattened ``enable_*`` key in *source* to where it is forwarded.

    Every dict literal in the function body is scanned, so the flag set does not
    depend on the ``execute`` call shape (keyword ``inputs=``, positional dict,
    or a dict assigned to a local and passed by name).
    """
    forwarded: dict[str, str] = {}
    for node in ast.walk(ast.parse(textwrap.dedent(source))):
        if not isinstance(node, ast.Dict):
            continue
        for key in node.keys:
            if isinstance(key, ast.Constant) and isinstance(key.value, str) and key.value.startswith(_FLAG_PREFIX):
                forwarded[key.value] = f"dict at line {node.lineno}"
    return forwarded


def _forwarded_flags_of_compute_enriched() -> dict[str, str]:
    return _forwarded_flags(inspect.getsource(FeaturePipeline.compute_enriched))


def _compute_enriched_parameters() -> set[str]:
    return set(inspect.signature(FeaturePipeline.compute_enriched).parameters)


def missing_injections(node_flags: dict[str, str], forwarded: dict[str, str], parameters: set[str]) -> list[str]:
    """Nodes whose flag never reaches them: the dead-node direction."""
    problems = []
    for flag, node in sorted(node_flags.items()):
        if flag not in parameters:
            problems.append(f"node {node} declares {flag!r} but FeaturePipeline.compute_enriched has no such parameter")
        elif flag not in forwarded:
            problems.append(f"node {node} declares {flag!r} but FeaturePipeline.compute_enriched never forwards it")
    return problems


def orphan_flags(node_flags: dict[str, str], forwarded: dict[str, str], parameters: set[str]) -> list[str]:
    """Flags that reach no node: the dead-flag direction."""
    problems = []
    for flag, where in sorted(forwarded.items()):
        if flag not in parameters:
            problems.append(f"compute_enriched forwards {flag!r} without declaring the parameter")
        elif flag not in node_flags:
            problems.append(
                f"FeaturePipeline.compute_enriched forwards {flag!r} ({where}) but no enrichment node in "
                "enrichments_04 declares it; the flag is an orphan that can never change the output"
            )
    problems.extend(
        f"compute_enriched exposes opt-in flag {flag!r} that no node reads"
        for flag in sorted(name for name in parameters if name.startswith(_FLAG_PREFIX) and name not in node_flags)
    )
    return problems


def test_every_node_flag_is_forwarded() -> None:
    """A node that declares ``enable_*`` must receive it from compute_enriched."""
    flags = _node_flags()
    assert flags, "no opt-in enrichment node found; the guard would pass vacuously"
    assert missing_injections(flags, _forwarded_flags_of_compute_enriched(), _compute_enriched_parameters()) == []


def test_every_forwarded_flag_belongs_to_a_node() -> None:
    """A forwarded flag must be a real node parameter: no orphan flags."""
    forwarded = _forwarded_flags_of_compute_enriched()
    assert forwarded, "compute_enriched forwards no opt-in flag; the guard would pass vacuously"
    assert orphan_flags(_node_flags(), forwarded, _compute_enriched_parameters()) == []


def test_known_flags_are_the_wired_ones() -> None:
    """Pin the surviving opt-in set so a removal or addition is deliberate."""
    assert sorted(_node_flags()) == [
        "enable_analyst_ratings",
        "enable_enriched_sentiment",
        "enable_macro",
        "enable_sec_features",
        "enable_text_features",
    ]


def test_removed_vendor_sentiment_flags_return_to_no_node() -> None:
    """A0-1 regression: the deleted sentiment flags must not reappear unwired."""
    flags: dict[str, Any] = _node_flags()
    for removed in ("enable_news_sentiment", "enable_social_sentiment"):
        assert removed not in flags
        assert removed not in _compute_enriched_parameters()


# --- call-shape independence (review B2) -----------------------------------

_POSITIONAL_SOURCE = '''
def compute_enriched(self, *, features_df, duckdb_conn, enable_sec_features=False):
    """Positional form: the flag dict is the second argument, not ``inputs=``."""
    return self._driver.execute(
        ["enriched_features"],
        {
            "features_df": features_df,
            "duckdb_conn": duckdb_conn,
            "enable_sec_features": enable_sec_features,
            "enable_ghost_feature": False,
        },
    )
'''

_LOCAL_VARIABLE_SOURCE = '''
def compute_enriched(self, *, enable_macro=True):
    """Local-variable form: the dict is built, then passed by name."""
    inputs = {"enable_macro": enable_macro}
    return self._driver.execute(["enriched_features"], inputs)
'''


def test_positional_flag_dict_is_scanned() -> None:
    """A positional ``execute(nodes, flags)`` refactor is still read."""
    forwarded = _forwarded_flags(_POSITIONAL_SOURCE)
    assert "enable_sec_features" in forwarded
    assert "enable_ghost_feature" in forwarded


def test_local_variable_flag_dict_is_scanned() -> None:
    """A dict assigned to a local and passed by name is still read."""
    assert set(_forwarded_flags(_LOCAL_VARIABLE_SOURCE)) == {"enable_macro"}


def test_positional_form_still_catches_an_orphan_flag() -> None:
    """Drift direction 1 (flag with no node) is caught through a positional call."""
    problems = orphan_flags(_node_flags(), _forwarded_flags(_POSITIONAL_SOURCE), _compute_enriched_parameters())
    assert any("enable_ghost_feature" in problem for problem in problems), problems


def test_positional_form_still_catches_a_node_without_forwarding() -> None:
    """Drift direction 2 (node with no flag) is caught through a positional call."""
    orphan_node_flags = {**_node_flags(), "enable_orphan_feature": "sec_extractions_enriched"}
    problems = missing_injections(orphan_node_flags, _forwarded_flags(_POSITIONAL_SOURCE), _compute_enriched_parameters())
    assert any("enable_orphan_feature" in problem for problem in problems), problems
