# -*- coding: utf-8 -*-
"""Deterministic Circuit IR -> ADS ``build_schematic`` plan generator.

Converts a validated linear Circuit IR (``ads-agent-circuit-linear`` v0.1) or a
topology entry from ``topology_lib`` into a ready-to-execute ADS
``build_schematic`` plan dict compatible with:

* ``addon/ads_agent/ads_ops.py`` (``build_schematic``, ``auto_layout_positions``,
  ``plan_wire_routes``)
* ``backend/circuit_ir.py`` (``from_build_plan`` round-trip when
  ``parameterize_vars=False``)
* ``backend/tools.py`` (``build_schematic`` tool schema & ``run_optimization``
  VAR parameterization)

Pure Python standard library only (no ``numpy``, no ``keysight``).
"""

from __future__ import annotations

import math

try:
    import circuit_ir
except ImportError:
    from . import circuit_ir  # type: ignore[no-redef]


__all__ = [
    "format_eng",
    "ir_to_build_plan",
    "topology_to_build_plan",
]

# ---------------------------------------------------------------------------
# Engineering unit formatting (ADS & circuit_ir.parse_quantity compatible)
# ---------------------------------------------------------------------------
# Note: in ADS and circuit_ir, "M"/"m" is milli (1e-3); mega is "meg" (1e6),
# except frequency where "MHz" is 1e6 Hz.
_ENG_SCALES: dict[str, tuple[tuple[float, str], ...]] = {
    "resistance": (
        (1e6, "megOhm"),
        (1e3, "kOhm"),
        (1.0, "Ohm"),
        (1e-3, "mOhm"),
        (1e-6, "uOhm"),
    ),
    "inductance": (
        (1.0, "H"),
        (1e-3, "mH"),
        (1e-6, "uH"),
        (1e-9, "nH"),
        (1e-12, "pH"),
    ),
    "capacitance": (
        (1e-3, "mF"),
        (1e-6, "uF"),
        (1e-9, "nF"),
        (1e-12, "pF"),
        (1e-15, "fF"),
    ),
    "frequency": (
        (1e9, "GHz"),
        (1e6, "MHz"),
        (1e3, "kHz"),
        (1.0, "Hz"),
    ),
    "conductance": (
        (1.0, "S"),
        (1e-3, "mS"),
        (1e-6, "uS"),
        (1e-9, "nS"),
    ),
    "time": (
        (1.0, "s"),
        (1e-3, "ms"),
        (1e-6, "us"),
        (1e-9, "ns"),
        (1e-12, "ps"),
    ),
}

_ZERO_UNIT: dict[str, str] = {
    "resistance": "0 Ohm",
    "inductance": "0 H",
    "capacitance": "0 F",
    "frequency": "0 Hz",
    "conductance": "0 S",
    "time": "0 s",
    "angle": "0",
}

_FREQ_UNIT_TO_HZ: dict[str, float] = {
    "hz": 1.0,
    "khz": 1e3,
    "mhz": 1e6,
    "ghz": 1e9,
    "thz": 1e12,
}


def format_eng(value: float, quantity: str, *, sig_figs: int = 6) -> str:
    """Format an SI numeric value into a clean ADS engineering-unit string.

    Examples::
        format_eng(50.0, "resistance")     -> "50 Ohm"
        format_eng(1200.0, "resistance")   -> "1.2 kOhm"
        format_eng(1e6, "resistance")      -> "1 megOhm"
        format_eng(10e-9, "inductance")    -> "10 nH"
        format_eng(2.2e-12, "capacitance") -> "2.2 pF"
        format_eng(2.4e9, "frequency")     -> "2.4 GHz"
        format_eng(90.0, "angle")          -> "90"
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Expected numeric value for {quantity}, got {value!r}")
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"Expected finite value for {quantity}, got {value!r}")
    if quantity == "angle":
        if num == 0.0:
            return "0"
        return f"{num:.{sig_figs}g}"
    if quantity not in _ENG_SCALES:
        raise ValueError(f"Unknown quantity {quantity!r}")
    if num == 0.0:
        return _ZERO_UNIT[quantity]

    mag = abs(num)
    scales = _ENG_SCALES[quantity]
    chosen_factor, chosen_unit = scales[-1]
    for factor, unit in scales:
        if mag >= factor * (1.0 - 1e-12):
            chosen_factor, chosen_unit = factor, unit
            break
    scaled = num / chosen_factor
    return f"{scaled:.{sig_figs}g} {chosen_unit}"


def _unique_name(base: str, used: set[str]) -> str:
    """Return ``base`` if unused, otherwise ``base_2``, ``base_3``, ..."""
    if base not in used:
        return base
    idx = 2
    while f"{base}_{idx}" in used:
        idx += 1
    return f"{base}_{idx}"


def _parse_sim_band(sim_band: dict, n_points: int) -> dict:
    """Normalize ``sim_band`` into ``{start_hz, stop_hz, step_hz, n_points, start, stop, step}``."""
    if not isinstance(sim_band, dict):
        raise ValueError(f"sim_band must be a dict, got {type(sim_band).__name__}")
    if isinstance(n_points, bool) or not isinstance(n_points, int) or n_points < 2:
        raise ValueError(f"n_points must be an integer >= 2, got {n_points!r}")

    if "start_hz" in sim_band and "stop_hz" in sim_band:
        start_hz = float(sim_band["start_hz"])
        stop_hz = float(sim_band["stop_hz"])
    elif "start" in sim_band and "stop" in sim_band:
        unit = str(sim_band.get("unit", "Hz")).strip().lower()
        factor = _FREQ_UNIT_TO_HZ.get(unit)
        if factor is None:
            raise ValueError(f"Unknown sim_band frequency unit {sim_band.get('unit')!r}")
        start_hz = float(sim_band["start"]) * factor
        stop_hz = float(sim_band["stop"]) * factor
    else:
        raise ValueError("sim_band must provide ('start_hz', 'stop_hz') or ('start', 'stop')")

    if not (math.isfinite(start_hz) and math.isfinite(stop_hz) and start_hz > 0 and stop_hz > start_hz):
        raise ValueError(f"Invalid sim_band range: start_hz={start_hz}, stop_hz={stop_hz}")

    step_hz = (stop_hz - start_hz) / (n_points - 1)
    return {
        "start_hz": start_hz,
        "stop_hz": stop_hz,
        "step_hz": step_hz,
        "n_points": n_points,
        "start": format_eng(start_hz, "frequency", sig_figs=8),
        "stop": format_eng(stop_hz, "frequency", sig_figs=8),
        "step": format_eng(step_hz, "frequency", sig_figs=8),
    }


def _ads_build_index(ads_build: dict | None) -> dict[str, dict]:
    if not isinstance(ads_build, dict):
        return {}
    out: dict[str, dict] = {}
    for item in ads_build.get("instances") or []:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            out[item["name"]] = item
    return out


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def ir_to_build_plan(
    ir: dict,
    *,
    parameterize_vars: bool = True,
    var_values: dict | None = None,
    sim_band: dict | None = None,
    n_points: int = 201,
    ads_build: dict | None = None,
) -> dict:
    """Convert a linear Circuit IR into an ADS ``build_schematic`` plan dict.

    Parameters
    ----------
    ir:
        Linear circuit IR (validated and normalized via ``circuit_ir.normalize_ir``).
    parameterize_vars:
        When ``True``, create ADS VAR entries for tunable R/L/C/TLIN parameters
        and reference those variable names in instance params so ``run_optimization``
        can immediately optimize the built schematic.
    var_values:
        Optional ``{var_name: value_or_str}`` overrides applied to formatted
        parameter / VAR values.
    sim_band:
        Optional ``{"start_hz": ..., "stop_hz": ...}`` (or ``{"start", "stop", "unit"}``).
        When provided, adds an ``ads_simulation:S_Param`` controller instance.
    n_points:
        Number of linear sweep points for ``S_Param`` (default 201).
    ads_build:
        Optional topology ``ads_build`` metadata used for active-device master
        overrides (``FET3`` / ``BJT3``).

    Returns
    -------
    dict
        ``{"layout": "auto", "instances": [...], "connections": [...],
        "variables": {...}, "warnings": [...], "summary": {...}}``
        plus ``"var": {"name": "VAR1", "values": {...}}`` when ``variables`` is
        non-empty, and ``"simulation_setup": {...}`` when ``sim_band`` is given.
    """
    norm_ir = circuit_ir.normalize_ir(ir)
    if var_values is not None and not isinstance(var_values, dict):
        raise ValueError("var_values must be a dict or None")

    override_map = _ads_build_index(ads_build)
    used_names: set[str] = {el["id"] for el in norm_ir["elements"]}

    instances: list[dict] = []
    connections: list[dict] = []
    variables: dict[str, str] = {}
    warnings: list[str] = []

    net_pins: dict[str, list[tuple[str, str]]] = {}
    grounded_pins: list[tuple[str, str]] = []

    def attach(inst_name: str, pin: str, node: str) -> None:
        if node == circuit_ir.GROUND:
            grounded_pins.append((inst_name, pin))
        else:
            net_pins.setdefault(node, []).append((inst_name, pin))

    def resolve_param(var_name: str, si_val: float, quantity: str, *, tunable: bool) -> str:
        formatted = format_eng(si_val, quantity)
        if var_values and var_name in var_values:
            raw_ov = var_values[var_name]
            if isinstance(raw_ov, (int, float)) and not isinstance(raw_ov, bool):
                formatted = format_eng(float(raw_ov), quantity)
            else:
                formatted = str(raw_ov).strip()
        if parameterize_vars and tunable:
            variables[var_name] = formatted
            return var_name
        return formatted

    # 1. Ports -> ads_simulation:TermG (1-pin grounded termination in ADS)
    for port in norm_ir["ports"]:
        pnum = port["num"]
        pname = _unique_name(f"PORT{pnum}", used_names)
        used_names.add(pname)
        instances.append({
            "master": "ads_simulation:TermG",
            "name": pname,
            "params": {
                "Num": str(pnum),
                "Z": format_eng(port["z0"], "resistance"),
            },
        })
        attach(pname, "1", port["node"])

    # 2. Elements
    has_active = False
    for el in norm_ir["elements"]:
        eid = el["id"]
        kind = el["kind"]
        nodes = el["nodes"]
        params = el["params"]
        is_through = (el.get("role") == "through")

        if kind == "R":
            r_expr = resolve_param(eid, params["R"], "resistance", tunable=not is_through)
            instances.append({
                "master": "ads_rflib:R",
                "name": eid,
                "params": {"R": r_expr},
            })
            attach(eid, "1", nodes[0])
            attach(eid, "2", nodes[1])

        elif kind == "L":
            l_expr = resolve_param(eid, params["L"], "inductance", tunable=not is_through)
            inst_params = {"L": l_expr}
            if params.get("R", 0.0) > 0.0:
                inst_params["R"] = format_eng(params["R"], "resistance")
            instances.append({
                "master": "ads_rflib:L",
                "name": eid,
                "params": inst_params,
            })
            attach(eid, "1", nodes[0])
            attach(eid, "2", nodes[1])

        elif kind == "C":
            c_expr = resolve_param(eid, params["C"], "capacitance", tunable=not is_through)
            inst_params = {"C": c_expr}
            if params.get("R", 0.0) > 0.0:
                inst_params["R"] = format_eng(params["R"], "resistance")
            instances.append({
                "master": "ads_rflib:C",
                "name": eid,
                "params": inst_params,
            })
            attach(eid, "1", nodes[0])
            attach(eid, "2", nodes[1])

        elif kind == "TLIN":
            z_expr = resolve_param(f"{eid}_Z", params["Z0"], "resistance", tunable=not is_through)
            e_expr = resolve_param(f"{eid}_E", params["E"], "angle", tunable=not is_through)
            f_expr = format_eng(params["F"], "frequency")
            instances.append({
                "master": "ads_tlines:TLIN",
                "name": eid,
                "params": {"Z": z_expr, "E": e_expr, "F": f_expr},
            })
            if params.get("A", 0.0) > 0.0:
                warnings.append(
                    f"Element {eid} (TLIN) has attenuation A={params['A']:g} dB, "
                    "which is not supported by lossless ads_tlines:TLIN and was omitted."
                )
            attach(eid, "1", nodes[0])
            attach(eid, "2", nodes[1])

        elif kind == "S1P":
            inst_params = {"File": params["file"], "Type": "Touchstone"}
            if params.get("interp") == "ri":
                inst_params["InterpDom"] = "ri"
            if params.get("z0") is not None:
                warnings.append(
                    f"Element {eid} (S1P) specifies z0={params['z0']:g} Ohm; "
                    "ADS ads_datacmps:S1P uses the Touchstone file reference impedance."
                )
            instances.append({
                "master": "ads_datacmps:S1P",
                "name": eid,
                "params": inst_params,
            })
            attach(eid, "1", nodes[0])
            ref_node = nodes[1] if len(nodes) == 2 else circuit_ir.GROUND
            attach(eid, "2", ref_node)

        elif kind == "S2P":
            inst_params = {"File": params["file"], "Type": "Touchstone"}
            if params.get("interp") == "ri":
                inst_params["InterpDom"] = "ri"
            if params.get("z0") is not None:
                warnings.append(
                    f"Element {eid} (S2P) specifies z0={params['z0']:g} Ohm; "
                    "ADS ads_datacmps:S2P uses the Touchstone file reference impedance."
                )
            instances.append({
                "master": "ads_datacmps:S2P",
                "name": eid,
                "params": inst_params,
            })
            attach(eid, "1", nodes[0])
            attach(eid, "2", nodes[1])
            attach(eid, "3", circuit_ir.GROUND)

        elif kind == "FET3":
            has_active = True
            ov = override_map.get(eid)
            master = ov["master"] if (ov and ov.get("master")) else "ads_rflib:FET"
            if master == "ads_rflib:FET":
                gds = params.get("gds", 0.0)
                rds = (1.0 / gds) if gds > 0.0 else 1e9
                inst_params = {
                    "G": format_eng(params["gm"], "conductance"),
                    "T": format_eng(params.get("tau", 0.0), "time"),
                    "Cgs": format_eng(params.get("cgs", 0.0), "capacitance"),
                    "Cdg": format_eng(params.get("cgd", 0.0), "capacitance"),
                    "Cds": format_eng(params.get("cds", 0.0), "capacitance"),
                    "Rds": format_eng(rds, "resistance"),
                    "Ggs": "0 S",
                    "Ri": "0 Ohm",
                    "Cdc": "0 F",
                    "F": "0 Hz",
                }
            else:
                inst_params = dict(ov.get("params") or {}) if ov else {}
            instances.append({
                "master": master,
                "name": eid,
                "params": inst_params,
            })
            # g=1, d=2, s=3 (matches ads_rflib:FET and circuit_ir.from_build_plan)
            attach(eid, "1", nodes[0])
            attach(eid, "2", nodes[1])
            attach(eid, "3", nodes[2])
            warnings.append(
                f"Active device {eid} (FET3) mapped to {master} (linearized small-signal "
                "placeholder): an imported vendor device model (PDK/SPICE/S2P) and DC bias "
                "verification are required before ADS signoff."
            )

        elif kind == "BJT3":
            has_active = True
            ov = override_map.get(eid)
            master = ov["master"] if (ov and ov.get("master")) else "device_lib:UserBJT"
            inst_params = dict(ov.get("params") or {}) if ov else {}
            instances.append({
                "master": master,
                "name": eid,
                "params": inst_params,
            })
            # b=1, c=2, e=3 (matches circuit_ir.KINDS["BJT3"]["nodes"])
            attach(eid, "1", nodes[0])
            attach(eid, "2", nodes[1])
            attach(eid, "3", nodes[2])
            warnings.append(
                f"Active device {eid} (BJT3) mapped to placeholder {master}: "
                "an imported vendor device model (PDK/SPICE/S2P) and DC bias "
                "verification are required before ADS signoff."
            )

        elif kind == "VCCS":
            instances.append({
                "master": "ads_sources:VCCS",
                "name": eid,
                "params": {"G": format_eng(params["gm"], "conductance")},
            })
            attach(eid, "1", nodes[0])
            attach(eid, "2", nodes[1])
            attach(eid, "3", nodes[2])
            attach(eid, "4", nodes[3])
            warnings.append(
                f"Element {eid} (VCCS) mapped to ideal behavioral ads_sources:VCCS; "
                "verify physical implementation before ADS signoff."
            )

        else:  # pragma: no cover — guarded by normalize_ir
            raise ValueError(f"Unsupported IR element kind: {kind!r}")

    # 3. Non-ground net connections (deterministic spanning chain per net)
    for _net, pins in net_pins.items():
        for i in range(len(pins) - 1):
            connections.append({
                "a": [pins[i][0], pins[i][1]],
                "b": [pins[i + 1][0], pins[i + 1][1]],
            })

    # 4. Per-pin GROUND instances for clean auto-layout
    for idx, (inst_name, pin) in enumerate(grounded_pins, start=1):
        gname = _unique_name(f"GND{idx}", used_names)
        used_names.add(gname)
        instances.append({
            "master": "ads_rflib:GROUND",
            "name": gname,
        })
        connections.append({
            "a": [inst_name, pin],
            "b": [gname, "1"],
        })

    # 5. Optional S-parameter simulation controller
    simulation_setup = None
    if sim_band is not None:
        sim_info = _parse_sim_band(sim_band, n_points)
        sp_name = _unique_name("SP1", used_names)
        used_names.add(sp_name)
        instances.append({
            "master": "ads_simulation:S_Param",
            "name": sp_name,
            "params": {
                "CalcS": "yes",
                "Start": sim_info["start"],
                "Stop": sim_info["stop"],
                "Step": sim_info["step"],
            },
        })
        simulation_setup = {"controller": sp_name, **sim_info}

    plan: dict = {
        "layout": "auto",
        "instances": instances,
        "connections": connections,
        "variables": variables,
        "warnings": warnings,
        "summary": {
            "name": norm_ir.get("name", ""),
            "n_ports": len(norm_ir["ports"]),
            "n_elements": len(norm_ir["elements"]),
            "n_instances": len(instances),
            "n_grounds": len(grounded_pins),
            "n_connections": len(connections),
            "n_variables": len(variables),
            "has_simulation": simulation_setup is not None,
            "has_active_devices": has_active,
        },
    }
    if variables:
        plan["var"] = {
            "name": _unique_name("VAR1", used_names),
            "values": dict(variables),
        }
    if simulation_setup is not None:
        plan["simulation_setup"] = simulation_setup
    return plan


def topology_to_build_plan(
    entry_or_id,
    values: dict | None = None,
    *,
    parameterize_vars: bool = True,
    sim_band: dict | None = None,
    n_points: int = 201,
) -> dict:
    """Instantiate a topology from ``topology_lib`` and convert it to an ADS build plan."""
    try:
        import topology_lib
    except ImportError:
        from . import topology_lib  # type: ignore[no-redef]

    entry = topology_lib.get(entry_or_id) if isinstance(entry_or_id, str) else entry_or_id
    ir = topology_lib.instantiate(entry, values)

    # Preserve "through" role metadata stripped by topology_lib.instantiate so
    # 1 mOhm through-wire jumpers are not turned into optimization variables.
    through_ids = {
        el["id"]
        for el in (entry.get("circuit") or {}).get("elements") or []
        if el.get("role") == topology_lib.THROUGH_ROLE
    }
    if through_ids:
        for el in ir["elements"]:
            if el["id"] in through_ids:
                el["role"] = topology_lib.THROUGH_ROLE

    plan = ir_to_build_plan(
        ir,
        parameterize_vars=parameterize_vars,
        sim_band=sim_band,
        n_points=n_points,
        ads_build=entry.get("ads_build"),
    )
    plan["summary"]["topology_id"] = entry["id"]
    return plan
