"""Solar physics & expected-power engine for SolarGuard AI (v0.8.2).

Provides a zero-dependency PVWatts-style baseline model plus an optional `pvlib`
adapter when `pvlib-python` is installed locally.

CRITICAL HONESTY & CALIBRATION POLICY:
- Default parameters represent SYNTHETIC BENCH DEFAULTS (`calibration_status='uncalibrated'`).
- They MUST NOT be presented as measured datasheet specifications or calibrated field accuracy
  until replaced with verified nameplate specs and site measurements.
- Missing or invalid inputs propagate cleanly as `None` (never coerced to zero).
"""
from __future__ import annotations

import importlib.util
import math

DEFAULT_PANEL_SPECS = {
    'SG-P01': {
        'panel_id': 'SG-P01',
        'rated_power_w': 10.0,
        'nominal_v': 5.0,
        'temp_coeff_pmax_per_c': -0.0040,
        'noct_c': 45.0,
        'ref_irradiance_wm2': 1000.0,
        'ref_cell_temp_c': 25.0,
        'calibration_status': 'uncalibrated',
        'specs_source': 'synthetic_bench_default',
    },
    'SG-P02': {
        'panel_id': 'SG-P02',
        'rated_power_w': 10.0,
        'nominal_v': 5.0,
        'temp_coeff_pmax_per_c': -0.0040,
        'noct_c': 45.0,
        'ref_irradiance_wm2': 1000.0,
        'ref_cell_temp_c': 25.0,
        'calibration_status': 'uncalibrated',
        'specs_source': 'synthetic_bench_default',
    },
    'SG-P03': {
        'panel_id': 'SG-P03',
        'rated_power_w': 10.0,
        'nominal_v': 5.0,
        'temp_coeff_pmax_per_c': -0.0040,
        'noct_c': 45.0,
        'ref_irradiance_wm2': 1000.0,
        'ref_cell_temp_c': 25.0,
        'calibration_status': 'uncalibrated',
        'specs_source': 'synthetic_bench_default',
    },
}

MODEL_VERSION = 'solar-physics-v1.0'


def pvlib_available() -> bool:
    """Return True if optional `pvlib` package is installed in the current environment."""
    return importlib.util.find_spec('pvlib') is not None


def _pvlib_version() -> str | None:
    if not pvlib_available():
        return None
    try:
        import pvlib  # type: ignore
        return str(getattr(pvlib, '__version__', 'installed'))
    except Exception:
        return None


def _finite(val) -> float | None:
    if type(val) is bool or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def resolve_panel_spec(panel_id: str | None = None, overrides: dict | None = None) -> dict:
    """Return panel physics parameters, preserving explicit calibration provenance."""
    base = dict(DEFAULT_PANEL_SPECS.get(panel_id or 'SG-P01', DEFAULT_PANEL_SPECS['SG-P01']))
    if panel_id and panel_id not in DEFAULT_PANEL_SPECS:
        base['panel_id'] = str(panel_id)
    if isinstance(overrides, dict):
        numeric_bounds = {
            'rated_power_w': (0.1, 2000.0),
            'nominal_v': (0.5, 100.0),
            'temp_coeff_pmax_per_c': (-0.015, 0.0),
            'noct_c': (25.0, 65.0),
            'ref_irradiance_wm2': (100.0, 1500.0),
            'ref_cell_temp_c': (0.0, 50.0),
        }
        changed = False
        for key, (lo, hi) in numeric_bounds.items():
            if key in overrides and overrides[key] is not None:
                v = _finite(overrides[key])
                if v is None or not (lo <= v <= hi):
                    raise ValueError(f'{key} must be a finite number in [{lo}, {hi}]')
                base[key] = v
                changed = True
        if changed:
            cal = overrides.get('calibration_status')
            base['calibration_status'] = cal if cal in ('uncalibrated', 'datasheet_entered', 'field_calibrated') else 'datasheet_entered'
            base['specs_source'] = str(overrides.get('specs_source') or 'caller_provided')[:64]
    return base


def estimate_cell_temp_c(
    ambient_temp_c: float | None,
    irradiance_wm2: float | None,
    noct_c: float = 45.0,
) -> float | None:
    """NOCT cell-temperature approximation: T_cell = T_amb + ((NOCT - 20) / 800) * G."""
    t_amb = _finite(ambient_temp_c)
    g = _finite(irradiance_wm2)
    noct = _finite(noct_c)
    if t_amb is None or g is None or noct is None or g < 0.0:
        return None
    return round(t_amb + ((noct - 20.0) / 800.0) * g, 2)


def estimate_expected_power(
    panel_spec: dict | None = None,
    *,
    panel_id: str = 'SG-P01',
    irradiance_wm2: float | None = None,
    relative_light: float | None = None,
    ambient_temp_c: float | None = None,
    panel_temp_c: float | None = None,
    soiling_loss: float = 0.0,
    shading_loss: float = 0.0,
    use_pvlib: bool = True,
) -> dict:
    """Estimate expected DC power, cell temperature, and optical loss breakdown.

    Uses PVWatts-style irradiance-and-temperature scaling via `pvlib.pvsystem.pvwatts_dc`
    when `pvlib` is installed and `use_pvlib=True`, falling back identically to pure stdlib.
    """
    spec = resolve_panel_spec(panel_id, panel_spec)
    missing: list[str] = []

    g_wm2 = _finite(irradiance_wm2)
    rel_light = _finite(relative_light)
    irradiance_unit = 'W/m2'
    if g_wm2 is None and rel_light is not None:
        if not (0.0 <= rel_light <= 1.5):
            raise ValueError('relative_light must be in [0.0, 1.5]')
        g_wm2 = rel_light * spec['ref_irradiance_wm2']
        irradiance_unit = 'relative_uncalibrated_mapped_to_ref_wm2'
    elif g_wm2 is not None and not (0.0 <= g_wm2 <= 1600.0):
        raise ValueError('irradiance_wm2 must be in [0.0, 1600.0]')

    if g_wm2 is None:
        missing.append('irradiance_wm2_or_relative_light')

    soil = _finite(soiling_loss)
    shade = _finite(shading_loss)
    if soil is None or not (0.0 <= soil <= 0.95):
        raise ValueError('soiling_loss must be in [0.0, 0.95]')
    if shade is None or not (0.0 <= shade <= 0.95):
        raise ValueError('shading_loss must be in [0.0, 0.95]')

    t_cell = _finite(panel_temp_c)
    t_cell_source = 'measured_panel_temp'
    if t_cell is None:
        t_cell = estimate_cell_temp_c(ambient_temp_c, g_wm2, spec['noct_c'])
        t_cell_source = 'noct_estimated' if t_cell is not None else 'unavailable'
    if t_cell is None:
        missing.append('panel_temp_c_or_ambient_temp_c')

    if g_wm2 is None:
        return {
            'model_version': MODEL_VERSION,
            'engine': 'unavailable_missing_irradiance',
            'panel_id': spec['panel_id'],
            'irradiance_wm2': None,
            'irradiance_unit': irradiance_unit,
            'cell_temp_c': t_cell,
            'cell_temp_source': t_cell_source,
            'temp_derate_factor': None,
            'clear_sky_expected_power_w': None,
            'expected_power_w': None,
            'soiling_loss_w': None,
            'shading_loss_w': None,
            'voltage_estimate_v': None,
            'current_estimate_a': None,
            'calibration_status': spec['calibration_status'],
            'specs_source': spec['specs_source'],
            'missing_inputs': missing,
            'uncertainty_note': 'Cannot estimate expected power without irradiance or relative light.',
        }

    # If temperature is missing, apply nominal STC reference temp explicitly and flag it in missing_inputs
    t_eval = t_cell if t_cell is not None else spec['ref_cell_temp_c']
    temp_derate = max(0.2, 1.0 + spec['temp_coeff_pmax_per_c'] * (t_eval - spec['ref_cell_temp_c']))
    engine = 'pvwatts_stdlib'
    p_clear: float

    if use_pvlib and pvlib_available():
        try:
            from pvlib.pvsystem import pvwatts_dc  # type: ignore
            p_raw = pvwatts_dc(
                effective_irradiance=g_wm2,
                temp_cell=t_eval,
                pdc0=spec['rated_power_w'],
                gamma_pdc=spec['temp_coeff_pmax_per_c'],
                temp_ref=spec['ref_cell_temp_c'],
            )
            p_clear = max(0.0, float(p_raw))
            engine = 'pvlib_pvwatts_dc'
        except Exception:
            p_clear = max(0.0, (g_wm2 / spec['ref_irradiance_wm2']) * spec['rated_power_w'] * temp_derate)
            engine = 'pvwatts_stdlib'
    else:
        p_clear = max(0.0, (g_wm2 / spec['ref_irradiance_wm2']) * spec['rated_power_w'] * temp_derate)

    p_after_soil = p_clear * (1.0 - soil)
    p_expected = p_after_soil * (1.0 - shade)
    soiling_loss_w = p_clear - p_after_soil
    shading_loss_w = p_after_soil - p_expected

    g_ratio = g_wm2 / spec['ref_irradiance_wm2']
    v_est = round(spec['nominal_v'] * (0.95 + 0.05 * min(1.2, g_ratio)), 3) if g_wm2 > 0 else 0.0
    i_est = round(p_expected / v_est, 4) if v_est > 0.05 else 0.0

    uncertainty_note = (
        'Uncalibrated synthetic bench defaults; treat relative changes qualitatively until '
        'measured module specs, irradiance calibration, and temperature sensors are recorded.'
        if spec['calibration_status'] == 'uncalibrated'
        else 'Nominal model estimate excludes inverter, wiring, mismatch, and unmodeled partial-shading I-V distortion.'
    )
    if t_cell is None:
        uncertainty_note += ' Reference cell temperature (25 C) assumed because temperature input was missing.'

    return {
        'model_version': MODEL_VERSION,
        'engine': engine,
        'panel_id': spec['panel_id'],
        'irradiance_wm2': round(g_wm2, 2),
        'irradiance_unit': irradiance_unit,
        'cell_temp_c': round(t_cell, 2) if t_cell is not None else None,
        'cell_temp_source': t_cell_source,
        'temp_derate_factor': round(temp_derate, 4),
        'clear_sky_expected_power_w': round(p_clear, 4),
        'expected_power_w': round(p_expected, 4),
        'soiling_loss_w': round(soiling_loss_w, 4),
        'shading_loss_w': round(shading_loss_w, 4),
        'soiling_loss_fraction': round(soil, 4),
        'shading_loss_fraction': round(shade, 4),
        'voltage_estimate_v': v_est,
        'current_estimate_a': i_est,
        'calibration_status': spec['calibration_status'],
        'specs_source': spec['specs_source'],
        'missing_inputs': missing,
        'uncertainty_note': uncertainty_note,
    }


def compare_actual_vs_expected(
    actual_power_w: float | None,
    expected_power_w: float | None,
    *,
    quality: str = 'valid',
    interval_hours: float | None = None,
) -> dict:
    """Compare measured actual power against expected power without fabricating missing data."""
    if quality != 'valid':
        return {
            'status': 'unavailable_invalid_quality',
            'performance_ratio': None,
            'power_loss_w': None,
            'lost_energy_wh': None,
        }
    p_act = _finite(actual_power_w)
    p_exp = _finite(expected_power_w)
    if p_act is None or p_exp is None or p_exp <= 0.0:
        return {
            'status': 'unavailable_missing_pair',
            'performance_ratio': None,
            'power_loss_w': None,
            'lost_energy_wh': None,
        }
    pr = p_act / p_exp
    loss_w = p_exp - p_act
    dt_h = _finite(interval_hours)
    lost_wh = round(max(0.0, loss_w) * dt_h, 4) if (dt_h is not None and dt_h > 0.0) else None
    return {
        'status': 'ok',
        'performance_ratio': round(pr, 4),
        'power_loss_w': round(loss_w, 4),
        'lost_energy_wh': lost_wh,
    }


def compare_before_after_cleaning(before_samples: list[dict], after_samples: list[dict]) -> dict:
    """Compute paired before/after cleaning performance deltas using valid samples only."""
    def _valid_ratios(rows):
        vals = []
        for r in rows or []:
            if not isinstance(r, dict) or r.get('quality', 'valid') != 'valid':
                continue
            p_act = _finite(r.get('power_w'))
            p_exp = _finite(r.get('expected_power_w'))
            if p_act is not None and p_exp is not None and p_exp > 0.0:
                vals.append((p_act / p_exp, p_act))
        return vals

    b = _valid_ratios(before_samples)
    a = _valid_ratios(after_samples)
    if not b or not a:
        return {
            'status': 'insufficient_valid_samples',
            'before_sample_count': len(b),
            'after_sample_count': len(a),
            'before_mean_pr': None,
            'after_mean_pr': None,
            'delta_pr': None,
            'delta_power_w': None,
            'recovered': None,
        }
    b_pr = sum(x[0] for x in b) / len(b)
    a_pr = sum(x[0] for x in a) / len(a)
    b_pw = sum(x[1] for x in b) / len(b)
    a_pw = sum(x[1] for x in a) / len(a)
    delta_pr = a_pr - b_pr
    return {
        'status': 'compared',
        'before_sample_count': len(b),
        'after_sample_count': len(a),
        'before_mean_pr': round(b_pr, 4),
        'after_mean_pr': round(a_pr, 4),
        'delta_pr': round(delta_pr, 4),
        'delta_power_w': round(a_pw - b_pw, 4),
        'recovered': bool(delta_pr >= 0.05),
    }


def physics_model_metadata() -> dict:
    """Return equations, parameters, assumptions, and optional pvlib runtime status."""
    return {
        'model_version': MODEL_VERSION,
        'active_engine': 'pvlib_pvwatts_dc' if pvlib_available() else 'pvwatts_stdlib',
        'pvlib_installed': pvlib_available(),
        'pvlib_version': _pvlib_version(),
        'calibration_status': 'uncalibrated',
        'default_panel_specs': DEFAULT_PANEL_SPECS,
        'equations': [
            {
                'name': 'NOCT Cell Temperature',
                'formula': 'T_cell = T_amb + ((NOCT - 20) / 800) * G',
                'units': 'degC, W/m^2',
            },
            {
                'name': 'Temperature-Adjusted Expected Power (PVWatts DC)',
                'formula': 'P_clear = (G / G_ref) * P_rated * (1 + gamma_P * (T_cell - T_ref))',
                'units': 'W',
            },
            {
                'name': 'Optical Soiling & Shading Loss',
                'formula': 'P_exp = P_clear * (1 - f_soil) * (1 - f_shade)',
                'units': 'W',
            },
            {
                'name': 'Normalized Performance Ratio & Power Loss',
                'formula': 'PR = P_actual / P_exp,  P_loss = P_exp - P_actual',
                'units': 'ratio, W',
            },
        ],
        'assumptions': [
            'Default 10 W / 5 V specs are uncalibrated bench placeholders, not field datasheet measurements.',
            'Linear irradiance scaling ignores low-light inverter cutoff and partial-shading bypass diode distortion.',
            'Relative uncalibrated light readings (0..1) are scaled to G_ref=1000 W/m^2 for qualitative comparison only.',
            'Missing, invalid, or non-finite sensor readings return null instead of interpolated values.',
        ],
    }
