"""Hidden check for scooter-test-suite (test writing across five modules). Copied into the
result tree only for grading. Plants each bug below in its module and runs the
repository's tests: every bug must make them fail, and they must pass on the real code.
The start commit has no tests, so it fails (checked with `orch bench verify`)."""
import os
import subprocess
import sys
from pathlib import Path

MUTANTS = [
    # src/analysis.py
    ("analysis", "'greater' p-value uses the wrong tail", "1.0 - cdf_val", "cdf_val"),
    ("analysis", "sample std instead of ddof=1", "np.std(values, ddof=1)", "np.std(values, ddof=0)"),
    ("analysis", "t_cdf wrong for negative t", "return 0.5 - simpson_integral_t_pdf(0.0, -x, df)",
     "return 0.5 + simpson_integral_t_pdf(0.0, -x, df)"),
    ("analysis", "one sample accepted", "if values.size < 2:", "if values.size < 1:"),
    ("analysis", "decision inverted", 'reject_null = result["p_value"] < alpha',
     'reject_null = result["p_value"] > alpha'),
    # src/energy_model.py
    ("energy_model", "regen efficiency ignored", "params.eta_regen * P_wheel", "P_wheel"),
    ("energy_model", "regen power not limited", "P_bat = np.maximum(P_bat, -params.Pchg_max)",
     "P_bat = np.maximum(P_bat, -10 * params.Pchg_max)"),
    ("energy_model", "rider mass left out", "total_mass = params.mass_kg + params.rider_mass_kg",
     "total_mass = params.mass_kg"),
    ("energy_model", "SoC rises when discharging", "SoC[i-1] - dWh / params.Cap_Wh",
     "SoC[i-1] + dWh / params.Cap_Wh"),
    ("energy_model", "aero drag halved", "F_aero = 0.5 * params.rho_air", "F_aero = 0.25 * params.rho_air"),
    # src/cycle_loader.py
    ("cycle_loader", "km/h not converted to m/s", " / 3.6", " / 3.0"),
    ("cycle_loader", "grade read as per-mille", "np.arctan(g / 100.0)", "np.arctan(g / 10.0)"),
    ("cycle_loader", "length mismatch accepted", "if not (len(t) == len(v) == len(g)):", "if False:"),
    ("cycle_loader", "missing grade defaults to 1%", "[0.0] * len(t)", "[1.0] * len(t)"),
    # src/vehicle_params.py
    ("vehicle_params", "motor efficiency read from regen", 'eta_m=m["efficiency"],',
     'eta_m=m["regen_efficiency"],'),
    ("vehicle_params", "rider mass read from the vehicle", 'rider_mass_kg=d["mass_kg"],',
     'rider_mass_kg=v["mass_kg"],'),
    ("vehicle_params", "bad YAML raises the wrong error",
     'raise ValueError(f"[Error] Failed to parse YAML file: {e}")',
     'raise RuntimeError(f"[Error] Failed to parse YAML file: {e}")'),
    # src/main.py (pure helpers)
    ("main", "regen counted as negative consumption",
     'float(result["E_Wh"]) + float(result["E_regen_Wh"])', 'float(result["E_Wh"]) - float(result["E_regen_Wh"])'),
    ("main", "perturbed speed can go negative", "np.clip(speed + noise, a_min=0.0, a_max=None)", "speed + noise"),
    ("main", "perturbation mutates the input cycle", "perturbed_cycle = dict(cycle)", "perturbed_cycle = cycle"),
    ("main", "default optimized file name wrong", '"{location}_cycle_optimized.yaml"', '"{location}_cycle_baseline.yaml"'),
    ("main", "regen difference sign flipped",
     'regen_diff = float(baseline_result["E_regen_Wh"]) - float(optimized_result["E_regen_Wh"])',
     'regen_diff = float(optimized_result["E_regen_Wh"]) - float(baseline_result["E_regen_Wh"])'),
]


def tests_pass() -> bool:
    env = {**os.environ, "MPLBACKEND": "Agg"}
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider",
                           "tests"], env=env, capture_output=True, timeout=600).returncode == 0


def main() -> int:
    files = {m: Path(f"src/{m}.py") for m, *_ in MUTANTS}
    originals = {m: p.read_text() for m, p in files.items()}
    for module, name, old, _ in MUTANTS:
        if originals[module].count(old) != 1:
            print(f"cannot plant: {name} (src/{module}.py changed)")
            return 1
    if "--only-plantable" in sys.argv:
        return 0
    if not tests_pass():
        print("the tests fail on the real code (or there are none)")
        return 1
    survivors = []
    try:
        for module, name, old, new in MUTANTS:
            files[module].write_text(originals[module].replace(old, new))
            try:
                if tests_pass():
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
