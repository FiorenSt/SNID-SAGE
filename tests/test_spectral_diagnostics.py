"""Tests for SNID-SAGE post-fit spectroscopic diagnostics."""

from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from snid_sage.snid.spectral_diagnostics import (
    BALMER_INTRINSIC_RATIO,
    C_KM_S,
    CCM89_DELTA_K_HB_HA,
    FWHM_FACTOR,
    HC_OVER_KB_ANG_K,
    classify_sn_family,
    compute_spectral_diagnostics,
    relativistic_velocity,
    save_post_fit_diagnostics,
    velocity_to_wavelength,
)


def _planck(lam_a: np.ndarray, temp_k: float) -> np.ndarray:
    x = np.clip(HC_OVER_KB_ANG_K / (lam_a * temp_k), 1e-6, 700.0)
    x_p = HC_OVER_KB_ANG_K / (5500.0 * temp_k)
    return np.exp(-5.0 * np.log(lam_a / 5500.0) - np.log(np.expm1(x)) + math.log(math.expm1(x_p)))


def _add_abs_gauss(lam_rest: np.ndarray, rest_a: float, v_km_s: float, fwhm_km_s: float, depth: float) -> np.ndarray:
    mu = velocity_to_wavelength(rest_a, v_km_s)
    sig = rest_a * (fwhm_km_s / C_KM_S) / FWHM_FACTOR
    return 1.0 - depth * np.exp(-0.5 * ((lam_rest - mu) / sig) ** 2)


def _add_em_gauss(lam_obs: np.ndarray, rest_a: float, z: float, fwhm_km_s: float, flux_int: float) -> np.ndarray:
    mu = rest_a * (1.0 + z)
    sig = mu * (fwhm_km_s / C_KM_S) / FWHM_FACTOR
    return (flux_int / (math.sqrt(2.0 * math.pi) * sig)) * np.exp(-0.5 * ((lam_obs - mu) / sig) ** 2)


def test_classify_sn_family():
    assert classify_sn_family("Ic", "Ic-broad") == "Ic-BL"
    assert classify_sn_family("Ic-BL") == "Ic-BL"
    assert classify_sn_family("LFBOT", "18cow") == "Ic-BL"
    assert classify_sn_family("Ia", "Ia-norm") == "Ia"
    assert classify_sn_family("Ib", "Ib-norm") == "Ib"
    assert classify_sn_family("Ic", "Ic-norm") == "Ic"
    assert classify_sn_family("SLSN", "SLSN-I") == "Ic"
    assert classify_sn_family("II", "IIP") == "II"
    assert classify_sn_family("NotSN", "Afterglow") == "default"
    assert classify_sn_family(None, None) == "default"


def test_relativistic_velocity_roundtrip():
    lam_blue = velocity_to_wavelength(6355.0, 15000.0)
    vel, err = relativistic_velocity(lam_blue, 6355.0, 2.0)
    assert vel == pytest.approx(15000.0, rel=1e-4)
    assert err > 0


def test_blackbody_and_powerlaw_continuum():
    rng = np.random.default_rng(7)
    lam = np.linspace(3300.0, 9000.0, 1200)
    bb_flux = 1e-15 * _planck(lam, 9500.0) * (1.0 + rng.normal(0.0, 0.015, size=len(lam)))
    diag_bb = compute_spectral_diagnostics(lam, bb_flux, redshift=0.0)
    assert diag_bb["continuum"]["model"] == "blackbody"
    assert diag_bb["continuum"]["temperature_k"] == pytest.approx(9500.0, rel=0.05)

    z = 0.153
    lam_obs = np.linspace(3200.0, 10000.0, 2000)
    pl_flux = 2e-16 * (lam_obs / (1.0 + z) / 5500.0) ** (-1.25) * (1.0 + rng.normal(0.0, 0.01, size=len(lam_obs)))
    diag_pl = compute_spectral_diagnostics(lam_obs, pl_flux, redshift=z, sn_type="NotSN", sn_subtype="Afterglow")
    assert diag_pl["continuum"]["model"] == "powerlaw"
    assert diag_pl["continuum"]["powerlaw_beta_lambda"] == pytest.approx(-1.25, abs=0.08)
    assert diag_pl["absorption_lines"] == []
    assert diag_pl["summary"]["v_phot_km_s"] is None


def test_type_ia_pcygni_si_ii():
    rng = np.random.default_rng(19)
    z = 0.03
    lam_obs = np.linspace(3500.0, 9000.0, 1600)
    lam_rest = lam_obs / (1.0 + z)
    profile = _add_abs_gauss(lam_rest, 6355.0, 11500.0, 6500.0, 0.45)
    mu_em = 6355.0 * (1.0 + 500.0 / C_KM_S)
    sig_em = 6355.0 * (5000.0 / C_KM_S) / FWHM_FACTOR
    profile = profile + 0.25 * np.exp(-0.5 * ((lam_rest - mu_em) / sig_em) ** 2)
    flux_obs = (1e-15 * _planck(lam_rest, 11000.0) * profile) / (1.0 + z) * (1.0 + rng.normal(0.0, 0.01, size=len(lam_obs)))

    diag = compute_spectral_diagnostics(lam_obs, flux_obs, redshift=z, sn_type="Ia", sn_subtype="Ia-norm")
    assert diag["sn_family"] == "Ia"
    assert diag["summary"]["v_phot_line"] == "Si II 6355"
    assert diag["summary"]["v_phot_km_s"] == pytest.approx(11500.0, abs=700.0)
    si = diag["absorption_lines"][0]
    assert si["pcygni_emission_v_km_s"] is not None
    assert si["pcygni_em_to_abs_ratio"] is not None and si["pcygni_em_to_abs_ratio"] > 0.1
    assert si["pew_a"] > 40.0


def test_ic_broad_joint_continuum_and_balmer_host():
    rng = np.random.default_rng(42)
    z = 0.153
    lam_obs = np.linspace(3400.0, 10800.0, 2600)
    lam_rest = lam_obs / (1.0 + z)

    cont_rest = 1e-16 * (0.9 * (lam_rest / 5500.0) ** 0.9 + 1.4 * _planck(lam_rest, 6700.0))
    trough = _add_abs_gauss(lam_rest, 7774.0, 14600.0, 12000.0, 0.35) * _add_abs_gauss(lam_rest, 8579.0, 13800.0, 11000.0, 0.38)
    flux_obs = (cont_rest * trough) / (1.0 + z)

    ebv_true = 0.30
    ha_hb_ratio = BALMER_INTRINSIC_RATIO * (10.0 ** (0.4 * CCM89_DELTA_K_HB_HA * ebv_true))
    f_hb = 3.0e-15
    flux_obs = (
        flux_obs
        + _add_em_gauss(lam_obs, 4861.3, z, 220.0, f_hb)
        + _add_em_gauss(lam_obs, 6562.8, z, 220.0, f_hb * ha_hb_ratio)
        + _add_em_gauss(lam_obs, 5006.8, z, 220.0, 2.5 * f_hb)
    ) * (1.0 + rng.normal(0.0, 0.012, size=len(lam_obs)))

    diag = compute_spectral_diagnostics(lam_obs, flux_obs, redshift=z, sn_type="Ic", sn_subtype="Ic-broad")
    assert diag["sn_family"] == "Ic-BL"
    assert diag["continuum"]["model"] == "powerlaw+blackbody"
    assert diag["continuum"]["temperature_k"] == pytest.approx(6700.0, rel=0.15)

    by_abs = {line["line"]: line for line in diag["absorption_lines"]}
    assert by_abs["O I 7774"]["velocity_km_s"] == pytest.approx(14600.0, abs=1500.0)
    assert by_abs["Ca II NIR"]["velocity_km_s"] == pytest.approx(13800.0, abs=1500.0)

    by_host = {line["line"]: line for line in diag["host_emission_lines"]}
    assert {"Hbeta", "[O III] 5007", "Halpha"} <= set(by_host)
    assert by_host["Halpha"]["z_measured"] == pytest.approx(z, abs=5e-4)
    assert diag["balmer_ebv_host"] == pytest.approx(ebv_true, abs=0.08)


def test_telluric_o2_b_band_ignored():
    rng = np.random.default_rng(99)
    z = 0.153
    lam_obs = np.linspace(3500.0, 9500.0, 2000)
    flux_obs = 1e-16 * (lam_obs / (1.0 + z) / 5500.0) ** (-1.1)
    flux_obs *= 1.0 - 0.55 * np.exp(-0.5 * ((lam_obs - 6885.0) / 14.0) ** 2)
    flux_obs *= 1.0 + rng.normal(0.0, 0.01, size=len(lam_obs))

    diag = compute_spectral_diagnostics(lam_obs, flux_obs, redshift=z, sn_type="Ic", sn_subtype="Ic-broad")
    assert diag["absorption_lines"] == []


def test_save_post_fit_diagnostics(tmp_path: Path):
    lam = np.linspace(3500.0, 9000.0, 1000)
    flux = 1e-15 * _planck(lam, 8000.0)
    result = SimpleNamespace(
        success=True,
        consensus_redshift=0.05,
        consensus_type="Ia",
        best_subtype="Ia-norm",
        output_files={},
        spectral_diagnostics=None,
    )
    diag = save_post_fit_diagnostics(
        tmp_path / "obj.dat", tmp_path, result=result, wavelength=lam, flux=flux
    )
    out = tmp_path / "obj_diagnostics.json"
    assert diag is not None and out.exists()
    assert json.loads(out.read_text(encoding="utf-8"))["redshift_used"] == pytest.approx(0.05)
    assert result.spectral_diagnostics == diag
    assert result.output_files["spectral_diagnostics"] == str(out)
