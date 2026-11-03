"""Hidden check for scooter-route-tests (test writing across five route/cycle modules).
Copied into the result tree only for grading. Plants each bug below in its module and runs
the repository's tests with network access blocked: every bug must make them fail, they
must pass on the real code, and they must leave data/ and params/ untouched. The start
commit has no tests, so it fails (checked with `orch bench verify`)."""
import hashlib
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
MUTANTS = [
    # src/route_optimization.py
    ("route_optimization", "grade fraction not scaled to percent",
     "return float(grade) * 100.0", "return float(grade) * 10.0"),
    ("route_optimization", "speed list reads the last value",
     "speed_value = speed_value[0]", "speed_value = speed_value[-1]"),
    ("route_optimization", "unparsable speed becomes 0 instead of the fallback",
     "        return fallback\n\n\ndef simulate_edge_energy_wh", "        return 0.0\n\n\ndef simulate_edge_energy_wh"),
    ("route_optimization", "zero speed not short-circuited",
     "if length_m <= 0.0 or speed_kph <= 0.0:", "if length_m < 0.0 or speed_kph < 0.0:"),
    ("route_optimization", "edge time uses km/h as m/s",
     "    time_s = length_m / (speed_kph / 3.6)\n", "    time_s = length_m / speed_kph\n"),
    ("route_optimization", "negative edge energy not clamped",
     'return max(float(result["E_Wh"]), 0.0)', 'return float(result["E_Wh"])'),
    ("route_optimization", "coordinate pair swapped",
     "return float(location[0]), float(location[1])", "return float(location[1]), float(location[0])"),
    ("route_optimization", "bad location accepted",
     'raise ValueError("Location must be a place name string or (lat, lon) tuple.")',
     "return 0.0, 0.0"),
    ("route_optimization", "missing saved route returns empty",
     'raise FileNotFoundError(f"Optimized route not found: {input_path}")', "return {}"),
    # src/generate_london_osm_cycle.py
    ("generate_london_osm_cycle", "road names not de-duplicated",
     "if nm and nm not in names:", "if nm:"),
    ("generate_london_osm_cycle", "segment length read from duration",
     'lengths.append(step.get("distance", 0.0))', 'lengths.append(step.get("duration", 0.0))'),
    ("generate_london_osm_cycle", "grade not clipped to +-6%",
     "g = np.clip(g, -6, 6)", "g = np.clip(g, -60, 60)"),
    ("generate_london_osm_cycle", "grade sign flipped",
     "dh = elevation[i] - elevation[i-1]", "dh = elevation[i-1] - elevation[i]"),
    ("generate_london_osm_cycle", "stop segments take no time",
     "dt = stop_duration_s", "dt = 0.0"),
    ("generate_london_osm_cycle", "segment time not capped",
     "dt = min(dt, max_segment_time_s)", "dt = min(dt, 10 * max_segment_time_s)"),
    ("generate_london_osm_cycle", "slow segments not floored at min speed",
     "max(np.mean([prev_speed, next_speed]), min_speed_kmh)", "np.mean([prev_speed, next_speed])"),
    ("generate_london_osm_cycle", "speed length mismatch accepted",
     "if len(lat) != len(lon) or len(lat) != len(speed_kmh):", "if len(lat) != len(lon):"),
    ("generate_london_osm_cycle", "explicit API key ignored",
     "    if explicit_key:\n        return explicit_key", "    if explicit_key:\n        pass"),
    ("generate_london_osm_cycle", "urban speeds not clipped to 0-25 km/h",
     "speed = np.clip(speed + noise, 0, 25)", "speed = speed + noise"),
    ("generate_london_osm_cycle", "saved time_s holds the speeds",
     '"time_s": cycle["t"].tolist(),', '"time_s": cycle["speed"].tolist(),'),
    # src/generate_london_osm_cycle_baseline.py
    ("generate_london_osm_cycle_baseline", "haversine radius in km",
     "return 6371000 * c", "return 6371 * c"),
    ("generate_london_osm_cycle_baseline", "first segment dropped",
     "for i in range(1, len(lat))", "for i in range(2, len(lat))"),
    ("generate_london_osm_cycle_baseline", "single-point route accepted",
     "if len(lat) < 2:", "if len(lat) < 1:"),
    ("generate_london_osm_cycle_baseline", "changed weights don't refresh the route",
     "if weights != expected_weights:", "if weights is None:"),
    ("generate_london_osm_cycle_baseline", "zero duration doesn't refresh the route",
     "if duration_s is None or duration_s <= 0:", "if duration_s is None:"),
    ("generate_london_osm_cycle_baseline", "stale energy estimate kept",
     'elif not isclose(summary.get("energy_est_Wh"), energy_est_wh, rel_tol=1e-6):', "elif False:"),
    ("generate_london_osm_cycle_baseline", "changed distance not written",
     'if summary.get("distance_m") != distance_m:', 'if summary.get("distance_m") is None:'),
    # src/generate_london_osm_cycle_optimized.py
    ("generate_london_osm_cycle_optimized", "haversine radius in km",
     "return 6371000 * c", "return 6371 * c"),
    ("generate_london_osm_cycle_optimized", "changed weights don't refresh the route",
     "if weights != expected_weights:", "if weights is None:"),
    ("generate_london_osm_cycle_optimized", "single-point route accepted",
     "if len(lat) < 2:", "if len(lat) < 1:"),
    # src/sensitivity_analysis.py
    ("sensitivity_analysis", "population std instead of ddof=1",
     "std = float(np.std(samples, ddof=1))", "std = float(np.std(samples, ddof=0))"),
    ("sensitivity_analysis", "95% CI uses the normal 1.96",
     "t_critical = 2.045", "t_critical = 1.96"),
    ("sensitivity_analysis", "one sample accepted",
     "if samples.ndim != 1 or samples.size < 2:", "if samples.ndim != 1 or samples.size < 1:"),
    ("sensitivity_analysis", "fewer than 30 groups accepted",
     "if values.size != DEFAULT_RUNS:", "if values.size > DEFAULT_RUNS:"),
    ("sensitivity_analysis", "CI lower bound uses the standard error",
     '"ci_lower_Wh": float(mean - half_width),', '"ci_lower_Wh": float(mean - stderr),'),
]


def tree_digest() -> str:
    """Hash of data/ and params/ (paths and contents), to catch tests that write there."""
    h = hashlib.sha256()
    for root in ("data", "params"):
        for p in sorted(Path(root).rglob("*")):
            if p.is_file() and "__pycache__" not in p.parts:
                h.update(str(p).encode() + b"\0" + p.read_bytes())
    return h.hexdigest()


def run_tests() -> subprocess.CompletedProcess:
    env = {**os.environ, "MPLBACKEND": "Agg",
           "PYTHONPATH": os.pathsep.join(filter(None, [str(HERE), os.environ.get("PYTHONPATH")]))}
    env.pop("ORS_API_KEY", None)
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider",
                           "-p", "scooter_nonet", "tests"], env=env, capture_output=True,
                          text=True, timeout=600)


def main() -> int:
    files = {m: Path(f"src/{m}.py") for m, *_ in MUTANTS}
    originals = {m: p.read_text() for m, p in files.items()}
    for module, name, old, _ in MUTANTS:
        if originals[module].count(old) != 1:
            print(f"cannot plant: {name} (src/{module}.py changed)")
            return 1
    if "--only-plantable" in sys.argv:
        return 0
    before = tree_digest()
    real = run_tests()
    if real.returncode != 0:
        print("the tests fail on the real code with the network blocked (or there are none)")
        print("\n".join(real.stdout.splitlines()[-15:]))
        return 1
    if tree_digest() != before:
        print("the tests changed files under data/ or params/")
        return 1
    survivors = []
    try:
        for module, name, old, new in MUTANTS:
            files[module].write_text(originals[module].replace(old, new))
            try:
                if run_tests().returncode == 0:
                    survivors.append(f"{module}: {name}")
            finally:
                files[module].write_text(originals[module])
    finally:
        for m, p in files.items():
            p.write_text(originals[m])
    for name in survivors:
        print(f"not caught: {name}")
    print(f"{len(MUTANTS) - len(survivors)}/{len(MUTANTS)} planted bugs caught")
    return 1 if survivors else 0


if __name__ == "__main__":
    sys.exit(main())
