"""Prerequisite DAG validation (backend/task_dag.py): topological order, cycle detection and
reporting, and cycle breaking with an explanation for every dropped edge. And the way from a
subtask to the outermost task it belongs to."""
import pytest

from scheduling_data import top_level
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


def test_a_task_that_waits_for_itself_or_for_nothing_we_know_is_refused():
    with pytest.raises(CycleError) as info:
        validate_dag(["a", "b"], [("b", "a"), ("a", "a")])
    assert info.value.cycle == ["a", "a"]
    with pytest.raises(ValueError, match="unknown node: 'b' -> 'zz'"):
        validate_dag(["a", "b"], [("b", "zz")])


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


def test_the_outermost_task_is_found_at_any_depth_and_a_loop_ends():
    parents = {1: None, 2: 1, 3: 2, 8: 9, 9: 8}
    assert [top_level(parents, task) for task in (1, 2, 3, 7)] == [1, 1, 1, 7]
    assert top_level(parents, 8) in (8, 9)


def test_duplicate_edges_do_not_count_as_cycles():
    kept, dropped = break_cycles(["a", "b"], [("b", "a"), ("b", "a")])
    assert validate_dag(["a", "b"], kept) == ["a", "b"] and all(d["reason"] != "cycle" for d in dropped)
