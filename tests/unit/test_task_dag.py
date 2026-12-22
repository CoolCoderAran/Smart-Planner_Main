"""Prerequisite DAG validation (backend/task_dag.py): topological order, cycle detection and
reporting, and cycle breaking with an explanation for every dropped edge."""
import pytest

from task_dag import CycleError, break_cycles, find_cycle, validate_dag


def test_topological_order_puts_prerequisites_first():
    assert validate_dag(["a", "b", "c"], [("b", "a"), ("c", "b")]) == ["a", "b", "c"]


@pytest.mark.parametrize("edges, members", [
    ([("b", "a"), ("c", "b"), ("a", "c")], {"a", "b", "c"}),        # 3-cycle
    ([("a", "b"), ("b", "a")], {"a", "b"}),                          # 2-cycle
])
def test_cycles_are_detected_and_reported(edges, members):
    with pytest.raises(CycleError) as info:
        validate_dag(["a", "b", "c"], edges)
    assert set(info.value.cycle) == members
    cycle = find_cycle(["a", "b", "c"], edges)
    assert cycle[0] == cycle[-1] and set(cycle) == members          # closed walk, first node repeated


def test_independent_nodes_and_empty_graphs_are_fine():
    assert validate_dag([], []) == []
    assert sorted(validate_dag(["x", "y"], [])) == ["x", "y"]


def test_break_cycles_leaves_a_dag_and_explains_each_dropped_edge():
    kept, dropped = break_cycles(["a", "b", "c"], [("b", "a"), ("c", "b"), ("a", "c"), ("a", "zz"), ("b", "b")])
    assert validate_dag(["a", "b", "c"], kept) is not None
    assert sorted(d["reason"] for d in dropped) == ["cycle", "self_loop", "unknown_reference"]
    assert set(kept) <= {("b", "a"), ("c", "b"), ("a", "c")}


def test_break_cycles_keeps_an_acyclic_graph_untouched():
    edges = [("b", "a"), ("c", "a"), ("d", "b"), ("d", "c")]
    kept, dropped = break_cycles(["a", "b", "c", "d"], edges)
    assert sorted(kept) == sorted(edges) and dropped == []


def test_duplicate_edges_do_not_count_as_cycles():
    kept, dropped = break_cycles(["a", "b"], [("b", "a"), ("b", "a")])
    assert validate_dag(["a", "b"], kept) == ["a", "b"] and all(d["reason"] != "cycle" for d in dropped)
