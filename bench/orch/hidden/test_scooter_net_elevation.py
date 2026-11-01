"""Hidden check for scooter-net-elevation-summary. Copied into the result tree only for
grading. Runs each generator end to end with routing, elevation and energy stubbed (no
network) and checks the route summary it saves."""
import importlib
import sys
import types
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
# src/config.py was a local, untracked file at this commit ("stop tracking config.py");
# these are its last tracked values
_config = types.ModuleType("config")
_config.DEFAULT_LOCATION = "London"
_config.DEFAULT_ROUTE_ORIGIN = (51.4993, -0.1273)
_config.DEFAULT_ROUTE_DESTINATION = (51.5138, -0.0984)
sys.modules.setdefault("config", _config)

ELEVATION = [10.0, 12.0, 7.0, 15.0]  # net: last - first = +5 m
COORDS = [{"lat": 51.500 + 0.001 * i, "lon": -0.100} for i in range(len(ELEVATION))]


@pytest.mark.parametrize("module, fn", [
    ("generate_london_osm_cycle_baseline", "generate_london_osm_cycle_baseline"),
    ("generate_london_osm_cycle_optimized", "generate_london_osm_cycle_optimized"),
])
def test_summary_has_net_elevation(module, fn, monkeypatch, tmp_path):
    m = importlib.import_module(module)
    route = {"coords": [dict(c) for c in COORDS], "summary": {"network_type": "bike"}}
    saved = []
    n = len(ELEVATION)
    stubs = {
        "get_data_dir": lambda: tmp_path,
        "optimize_route": lambda **kw: route,
        "load_optimized_route": lambda *a, **kw: route,
        "save_optimized_route": lambda data, *a, **kw: saved.append(dict(data["summary"])),
        "get_elevation_profile": lambda lat, lon: np.array(ELEVATION),
        "compute_grade": lambda elevation, lat, lon: np.zeros(n),
        "generate_speed_profile": lambda lat, lon: np.full(n, 5.0),
        "apply_urban_events": lambda speed: speed,
        "compute_time_from_geometry": lambda lat, lon, speed: np.arange(n, dtype=float),
        "_simulate_cycle_energy_wh": lambda *a, **kw: 12.0,
        "save_cycle_yaml": lambda *a, **kw: None,
    }
    for name, stub in stubs.items():
        monkeypatch.setattr(m, name, stub, raising=False)
    getattr(m, fn)()
    assert saved, "the route summary was not saved"
    assert saved[-1].get("net_elevation_m") == pytest.approx(5.0)
