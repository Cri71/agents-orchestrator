"""Hidden check for scooter-zero-elevation-cache. Copied into the result tree only for grading.

A graph loaded from the cache keeps the all-zero elevations of an earlier failed lookup.
The fix must look the elevations up again so the edge grades are not all zero. The
lookup is stubbed: no network."""
import sys
from pathlib import Path

import networkx as nx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import route_optimization as ro  # noqa: E402


def cached_graph():
    g = nx.MultiDiGraph(crs="epsg:4326")
    for n, (x, y) in enumerate([(-0.10, 51.50), (-0.099, 51.50), (-0.098, 51.50)]):
        g.add_node(n, x=x, y=y, elevation=0.0)  # saved by a lookup that failed
    for u, v in [(0, 1), (1, 2), (1, 0), (2, 1)]:
        g.add_edge(u, v, length=70.0)
    return g


def test_cached_zero_elevations_are_looked_up_again(monkeypatch, tmp_path):
    calls = []

    def fake_lookup(graph, *args, **kwargs):
        calls.append(1)
        for n, h in zip(graph.nodes, [10.0, 14.0, 20.0]):
            graph.nodes[n]["elevation"] = h
        n = float(graph.number_of_nodes())
        return {"total_nodes": n, "successful_nodes": n, "failed_chunks": 0.0, "success_ratio": 1.0}

    monkeypatch.setattr(ro, "_fetch_node_elevations", fake_lookup)
    monkeypatch.setattr(ro, "get_data_dir", lambda: tmp_path)
    monkeypatch.setattr(ro.ox, "save_graphml", lambda *a, **k: None)
    g = cached_graph()
    ro._ensure_edge_grades(g)
    assert calls, "the elevations were not looked up again"
    grades = [abs(float(d.get("grade", 0.0))) for _, _, d in g.edges(data=True)]
    assert any(gr > 1e-6 for gr in grades)
    assert g.graph.get("nonzero_grade_edges", 0) > 0
