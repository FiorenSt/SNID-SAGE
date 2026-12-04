"""Post-fit spectroscopic diagnostics for SNID-SAGE.

Measures continuum shape (blackbody / power-law / joint), broad SN absorption
and P-Cygni line velocities and pseudo-EWs, and narrow host-galaxy emission
lines (plus Balmer-decrement reddening) on the unclipped observed spectrum.
"""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import Any

import numpy as np
from scipy.ndimage import gaussian_filter1d, median_filter
from scipy.optimize import least_squares
from scipy.signal import savgol_filter

C_KM_S = 299792.458
HC_OVER_KB_ANG_K = 1.438776877e8  # h*c / k_B in Angstrom * Kelvin
FWHM_FACTOR = 2.0 * math.sqrt(2.0 * math.log(2.0))

# Observed-frame telluric absorption bands (including O2 A/B red wings).
TELLURIC_BANDS: tuple[tuple[float, float], ...] = (
    (6860.0, 6930.0),  # O2 B
    (7160.0, 7350.0),  # H2O
    (7590.0, 7700.0),  # O2 A
    (8100.0, 8400.0),  # H2O
    (8900.0, 9200.0),  # H2O
)

# Case B intrinsic Balmer ratio and CCM89 (R_V=3.1) k(Hbeta) - k(Halpha).
BALMER_INTRINSIC_RATIO = 2.86
CCM89_DELTA_K_HB_HA = 1.074

# Canonical broad SN absorption lines: rest wavelength (air, A) and blueshift range (km/s).
ABSORPTION_LINES: dict[str, tuple[float, tuple[float, float]]] = {
    "Ca II H&K": (3945.2, (5000.0, 26000.0)),
    "Hbeta": (4861.3, (2000.0, 18000.0)),
    "Fe II 5169": (5169.0, (2000.0, 22000.0)),
    "He I 5876": (5875.6, (2000.0, 18000.0)),
    "Si II 5972": (5972.0, (4000.0, 20000.0)),
    "Si II 6355": (6355.0, (4000.0, 22000.0)),
    "Halpha": (6562.8, (2000.0, 20000.0)),
    "He I 6678": (6678.2, (2000.0, 18000.0)),
    "He I 7065": (7065.2, (2000.0, 18000.0)),
    "O I 7774": (7774.0, (3000.0, 22000.0)),
    "Ca II NIR": (8579.0, (5000.0, 26000.0)),
}

HIGH_VELOCITY_WINDOWS: dict[str, tuple[float, float]] = {
    "Fe II 5169": (5000.0, 35000.0),
    "Si II 6355": (5000.0, 32000.0),
    "O I 7774": (5000.0, 35000.0),
    "Ca II NIR": (6000.0, 35000.0),
}

# Ordered by photospheric-velocity priority for each SN family.
FAMILY_LINES: dict[str, tuple[str, ...]] = {
    "Ia": ("Si II 6355", "Si II 5972", "Ca II H&K", "Ca II NIR", "Fe II 5169"),
    "Ic-BL": ("Fe II 5169", "O I 7774", "Ca II NIR", "Si II 6355"),
    "Ic": ("Fe II 5169", "O I 7774", "Ca II NIR", "Si II 6355"),
    "Ib": ("He I 5876", "He I 6678", "He I 7065", "Fe II 5169", "Ca II NIR"),
    "II": ("Fe II 5169", "Halpha", "Hbeta", "He I 5876", "Ca II NIR"),
    "default": ("Fe II 5169", "Si II 6355", "Halpha", "Hbeta", "He I 5876", "O I 7774", "Ca II NIR"),
}

# Narrow host-galaxy emission lines: (name, rest_a, doublet/neighbor rest wavelengths to mask).
HOST_EMISSION_LINES: tuple[tuple[str, float, tuple[float, ...]], ...] = (
    ("[O II] 3727", 3727.4, ()),
    ("Hbeta", 4861.3, ()),
    ("[O III] 4959", 4958.9, (5006.8,)),
    ("[O III] 5007", 5006.8, (4958.9,)),
    ("Halpha", 6562.8, (6548.0, 6583.5)),
    ("[N II] 6584", 6583.5, (6548.0, 6562.8)),
    ("[S II] 6717", 6716.4, (6730.8,)),
    ("[S II] 6731", 6730.8, (6716.4,)),
    ("Pabeta", 12818.1, ()),
    ("Paalpha", 18751.0, ()),
    ("Brgamma", 21655.3, ()),
    ("Bralpha", 40511.6, ()),
)


def _r(val: float | None, ndigits: int = 4) -> float | None:
    return round(float(val), ndigits) if val is not None and math.isfinite(val) else None


def classify_sn_family(sn_type: str | None, sn_subtype: str | None = None) -> str:
    """Map SNID-SAGE type/subtype strings to a diagnostic line family."""
    parts = [
        str(x).strip()
        for x in (sn_subtype, sn_type)
        if x and str(x).strip().lower() not in ("unknown", "none", "")
    ]
    if not parts:
        return "default"
    combined = " ".join(parts).upper()
    if any(tok in combined for tok in ("IC-BL", "IC-BROAD", "FBOT", "LFBOT", "18COW", "20XND")):
        return "Ic-BL"
    for raw in parts:
        s = raw.split("/", 1)[0].strip().upper()
        if s.startswith("IA") or "CA-IA" in s or "SUPER_CHANDRA" in s:
            return "Ia"
        if s.startswith("II") or "SLSN-II" in s:
            return "II"
        if s.startswith("IB") or "CA-IB" in s or "SLSN-IB" in s:
            return "Ib"
        if s.startswith("IC") or ("SLSN-I" in s and "SLSN-II" not in s):
            return "Ic"
    return "default"


def relativistic_velocity(lam_rest_a: float, rest_a: float, lam_err_a: float = 0.0) -> tuple[float, float]:
    """Relativistic blueshift velocity (km/s, positive for blueshift) and 1-sigma error."""
    r = lam_rest_a / rest_a
    denom = 1.0 + r * r
    vel = C_KM_S * (1.0 - r * r) / denom
    err = abs(C_KM_S * 4.0 * r / (denom * denom)) * abs(lam_err_a) / rest_a
    return float(vel), float(err)


def velocity_to_wavelength(rest_a: float, v_km_s: float) -> float:
    """Rest-frame wavelength corresponding to a relativistic blueshift ``v_km_s``."""
    beta = v_km_s / C_KM_S
    return float(rest_a * math.sqrt((1.0 - beta) / (1.0 + beta)))


def telluric_mask(lam_obs: np.ndarray) -> np.ndarray:
    """True for observed wavelengths falling inside telluric absorption bands."""
    lam = np.asarray(lam_obs, dtype=float)
    mask = np.zeros(lam.shape, dtype=bool)
    for lo, hi in TELLURIC_BANDS:
        mask |= (lam >= lo) & (lam <= hi)
    return mask


def estimate_flux_error(lam: np.ndarray, flux: np.ndarray) -> np.ndarray:
    """Per-pixel 1-sigma flux noise via Savitzky-Golay high-pass residuals and rolling MAD."""
    lam = np.asarray(lam, dtype=float)
    flux = np.asarray(flux, dtype=float)
    err = np.full_like(flux, np.nan, dtype=float)
    finite = np.isfinite(lam) & np.isfinite(flux)
    n = int(np.sum(finite))
    if n < 5:
        return err

    y = flux[finite]
    scale = float(np.nanmedian(np.abs(y))) or float(np.nanmax(np.abs(y))) or 1.0
    win = min(21, n if n % 2 == 1 else n - 1)
    poly = 3 if win >= 7 else 1
    if win >= 5:
        resid = y - savgol_filter(y, win, poly, mode="interp")
        dof_corr = math.sqrt(max(1.0 - (poly + 1.0) / win, 0.25))
    else:
        resid = np.diff(y, prepend=y[0]) / math.sqrt(2.0)
        dof_corr = 1.0

    mad_win = min(51, max(9, (n // 5) | 1))
    sigma = 1.4826 * median_filter(np.abs(resid), size=mad_win, mode="nearest") / dof_corr
    global_sigma = 1.4826 * float(np.median(np.abs(resid))) / dof_corr
    floor = 1e-4 * scale
    err[finite] = np.where(sigma > floor, sigma, max(global_sigma, floor))
    return err


def _planck_norm(lam_a: np.ndarray, temp_k: float, lam_piv: float) -> np.ndarray:
    x = np.clip(HC_OVER_KB_ANG_K / (lam_a * temp_k), 1e-6, 700.0)
    x_piv = float(np.clip(HC_OVER_KB_ANG_K / (lam_piv * temp_k), 1e-6, 700.0))
    log_b = -5.0 * np.log(lam_a / lam_piv) - np.log(np.expm1(x)) + math.log(math.expm1(x_piv))
    return np.exp(np.clip(log_b, -500.0, 500.0))


def _cov(jac: np.ndarray, chi2: float, dof: int) -> np.ndarray:
    jtj = jac.T @ jac
    try:
        inv = np.linalg.inv(jtj)
    except np.linalg.LinAlgError:
        inv = np.linalg.pinv(jtj)
    return inv * max(chi2 / max(dof, 1), 1.0)


def _bic(chi2: float, n: int, k: int) -> float:
    return n * math.log(max(chi2 / max(n, 1), 1e-30)) + k * math.log(max(n, 1))


def _fit_continuum(
    lam_rest: np.ndarray, flux_rest: np.ndarray, err_rest: np.ndarray
) -> tuple[dict[str, Any] | None, np.ndarray | None]:
    """Fit blackbody, power-law, and joint power-law+blackbody continuum models."""
    mask = np.isfinite(lam_rest) & np.isfinite(flux_rest) & np.isfinite(err_rest) & (lam_rest > 0) & (err_rest > 0)
    if int(np.sum(mask)) < 20:
        return None, None
    x, y_raw, e_raw = lam_rest[mask], flux_rest[mask], err_rest[mask]
    pos = y_raw > 0
    if float(np.max(x) - np.min(x)) < 800.0 or int(np.sum(pos)) < 15:
        return None, None
    scale = float(np.median(y_raw[pos]))
    if not math.isfinite(scale) or scale <= 0.0:
        return None, None

    y = y_raw / scale
    e = np.maximum(e_raw / scale, 1e-4)
    lam_piv = float(np.median(x))

    # One-pass asymmetric sigma-clipping so broad SN troughs do not bias the continuum.
    log_x = np.log(x / lam_piv)
    resid = y - np.polyval(np.polyfit(log_x, y, deg=3), log_x)
    med_r = float(np.median(resid))
    mad_r = 1.4826 * float(np.median(np.abs(resid - med_r)))
    if mad_r > 0:
        keep = (resid >= med_r - 2.2 * mad_r) & (resid <= med_r + 3.0 * mad_r)
        if int(np.sum(keep)) >= max(20, int(0.55 * len(x))):
            x, y, e, pos = x[keep], y[keep], e[keep], (y[keep] > 0)
    n = len(x)

    # 1. Blackbody (k=2)
    best_bb = min(
        (
            least_squares(
                lambda p: (p[0] * _planck_norm(x, p[1], lam_piv) - y) / e,
                x0=[1.0, t0],
                bounds=([1e-3, 1500.0], [1e3, 100000.0]),
                max_nfev=400,
            )
            for t0 in (3500.0, 6500.0, 11000.0, 22000.0)
        ),
        key=lambda r: r.cost,
    )
    chi2_bb = float(np.sum(best_bb.fun**2))
    a_bb, t_bb = float(best_bb.x[0]), float(best_bb.x[1])
    t_bb_err = math.sqrt(max(_cov(best_bb.jac, chi2_bb, n - 2)[1, 1], 0.0))
    bic_bb = _bic(chi2_bb, n, 2)

    # 2. Power-law F_lambda ~ (lam / lam_piv)^beta_lambda (k=2)
    try:
        slope0 = float(np.clip(np.polyfit(np.log(x[pos] / lam_piv), np.log(y[pos]), 1)[0], -6.0, 6.0))
    except Exception:
        slope0 = -1.5
    res_pl = least_squares(
        lambda p: (p[0] * (x / lam_piv) ** p[1] - y) / e,
        x0=[1.0, slope0],
        bounds=([1e-3, -8.0], [1e3, 8.0]),
        max_nfev=400,
    )
    chi2_pl = float(np.sum(res_pl.fun**2))
    a_pl, beta_pl = float(res_pl.x[0]), float(res_pl.x[1])
    beta_pl_err = math.sqrt(max(_cov(res_pl.jac, chi2_pl, n - 2)[1, 1], 0.0))
    bic_pl = _bic(chi2_pl, n, 2)

    # 3. Joint power-law + blackbody (k=4)
    starts = (
        (0.5, slope0, 0.5, float(np.clip(t_bb, 2500.0, 40000.0))),
        (0.5, 0.5, 0.5, 6500.0),
        (0.5, -1.5, 0.5, 7000.0),
        (0.7, -1.0, 0.3, 12000.0),
    )
    best_j = min(
        (
            least_squares(
                lambda p: (p[0] * (x / lam_piv) ** p[1] + p[2] * _planck_norm(x, p[3], lam_piv) - y) / e,
                x0=[a0, float(np.clip(b0, -7.0, 7.0)), c0, t0],
                bounds=([0.0, -8.0, 0.0, 1500.0], [1e3, 8.0, 1e3, 100000.0]),
                max_nfev=600,
            )
            for a0, b0, c0, t0 in starts
        ),
        key=lambda r: r.cost,
    )
    chi2_j = float(np.sum(best_j.fun**2))
    a_pl_j, beta_j, a_bb_j, t_j = [float(v) for v in best_j.x]
    cov_j = _cov(best_j.jac, chi2_j, n - 4)
    beta_j_err = math.sqrt(max(cov_j[1, 1], 0.0))
    t_j_err = math.sqrt(max(cov_j[3, 3], 0.0))
    bic_j = _bic(chi2_j, n, 4)

    comp_pl = a_pl_j * (x / lam_piv) ** beta_j
    comp_bb = a_bb_j * _planck_norm(x, t_j, lam_piv)
    tot_med = float(np.median(comp_pl + comp_bb))
    frac_pl = float(np.median(comp_pl) / tot_med) if tot_med > 0 else 0.0
    frac_bb = float(np.median(comp_bb) / tot_med) if tot_med > 0 else 0.0

    delta_bic = min(bic_bb, bic_pl) - bic_j
    lam_pos = np.where(np.isfinite(lam_rest) & (lam_rest > 0), lam_rest, lam_piv)

    if delta_bic > 6.0 and min(frac_pl, frac_bb) >= 0.10 and 1600.0 < t_j < 90000.0 and -7.5 < beta_j < 7.5:
        curve = scale * (a_pl_j * (lam_pos / lam_piv) ** beta_j + a_bb_j * _planck_norm(lam_pos, t_j, lam_piv))
        headline = {
            "model": "powerlaw+blackbody",
            "temperature_k": _r(t_j, 1),
            "temperature_err_k": _r(t_j_err, 1),
            "powerlaw_beta_lambda": _r(beta_j, 3),
            "powerlaw_beta_lambda_err": _r(beta_j_err, 3),
            "reduced_chi2": _r(chi2_j / max(n - 4, 1), 3),
        }
    elif bic_bb <= bic_pl:
        curve = scale * a_bb * _planck_norm(lam_pos, t_bb, lam_piv)
        headline = {
            "model": "blackbody",
            "temperature_k": _r(t_bb, 1),
            "temperature_err_k": _r(t_bb_err, 1),
            "powerlaw_beta_lambda": None,
            "powerlaw_beta_lambda_err": None,
            "reduced_chi2": _r(chi2_bb / max(n - 2, 1), 3),
        }
    else:
        curve = scale * a_pl * (lam_pos / lam_piv) ** beta_pl
        headline = {
            "model": "powerlaw",
            "temperature_k": None,
            "temperature_err_k": None,
            "powerlaw_beta_lambda": _r(beta_pl, 3),
            "powerlaw_beta_lambda_err": _r(beta_pl_err, 3),
            "reduced_chi2": _r(chi2_pl / max(n - 2, 1), 3),
        }

    return headline, np.where(np.isfinite(lam_rest) & (lam_rest > 0), curve, np.nan)


def _measure_absorption_line(
    lam_rest: np.ndarray,
    flux_rest: np.ndarray,
    err_rest: np.ndarray,
    redshift: float,
    line_name: str,
    rest_a: float,
    v_range: tuple[float, float],
    high_velocity: bool,
    cont_rest: np.ndarray | None,
) -> dict[str, Any] | None:
    lam_blue = velocity_to_wavelength(rest_a, v_range[1])
    lam_red = velocity_to_wavelength(rest_a, v_range[0])
    blue_sh_lo = lam_blue - (0.035 if cont_rest is not None else 0.045) * rest_a
    red_sh_hi = rest_a * (1.045 if cont_rest is not None else 1.095)

    valid = np.isfinite(lam_rest) & np.isfinite(flux_rest) & np.isfinite(err_rest) & (err_rest > 0)
    in_search = valid & (lam_rest >= lam_blue) & (lam_rest <= lam_red)
    if int(np.sum(in_search)) < 8:
        return None
    lam_s = lam_rest[in_search]
    dlam = float(np.median(np.diff(lam_s)))
    if not math.isfinite(dlam) or dlam <= 0:
        return None
    if len(lam_s) < 0.50 * (lam_red - lam_blue) / max(dlam, 1.0) or float(np.max(np.diff(lam_s))) > 0.45 * (lam_red - lam_blue):
        return None

    blue_sh = valid & (lam_rest >= blue_sh_lo) & (lam_rest <= lam_blue + 0.005 * rest_a)
    red_sh = valid & (lam_rest >= rest_a * 1.025) & (lam_rest <= red_sh_hi)
    if int(np.sum(blue_sh)) < 3 or int(np.sum(red_sh)) < 3:
        return None

    in_fit = valid & (lam_rest >= blue_sh_lo) & (lam_rest <= red_sh_hi)
    xf = lam_rest[in_fit]
    use_global = cont_rest is not None and np.all(np.isfinite(cont_rest[in_fit])) and np.all(cont_rest[in_fit] > 0)
    if use_global:
        cont = cont_rest[in_fit]
    else:
        xb, yb = float(np.median(lam_rest[blue_sh])), float(np.percentile(flux_rest[blue_sh], 75))
        xr, yr = float(np.median(lam_rest[red_sh])), float(np.percentile(flux_rest[red_sh], 75))
        if yb <= 0 or yr <= 0 or xr <= xb:
            return None
        cont = yb + ((yr - yb) / (xr - xb)) * (xf - xb)
        if np.any(cont <= 0):
            return None

    yf = flux_rest[in_fit] / cont
    ef = np.maximum(err_rest[in_fit] / cont, 1e-4)
    if len(xf) < 15:
        return None

    y_sm = gaussian_filter1d(yf, sigma=max(1.0, 15.0 / max(dlam, 1.0)), mode="nearest")
    if use_global:
        neighbor_abs = (xf > rest_a * 1.01) & (y_sm < 0.90)
        if np.any(neighbor_abs) and int(np.sum(~neighbor_abs)) >= 15:
            xf, yf, ef, y_sm = xf[~neighbor_abs], yf[~neighbor_abs], ef[~neighbor_abs], y_sm[~neighbor_abs]

    s_idx = np.where((xf >= lam_blue) & (xf <= lam_red))[0]
    if len(s_idx) < 5:
        return None
    min_i = int(s_idx[int(np.argmin(y_sm[s_idx]))])
    lam0, depth0 = float(xf[min_i]), float(np.clip(1.0 - y_sm[min_i], 0.05, 0.95))

    sig_min = max(dlam, rest_a * ((3000.0 if high_velocity else 1500.0) / C_KM_S) / FWHM_FACTOR)
    sig_max = rest_a * ((32000.0 if high_velocity else 25000.0) / C_KM_S) / FWHM_FACTOR
    sig0 = float(np.clip(rest_a * (8000.0 / C_KM_S) / FWHM_FACTOR, sig_min * 1.2, sig_max * 0.8))
    dx = (xf - rest_a) / rest_a
    a0_bnds = (0.90, 1.10) if use_global else (0.6, 1.4)
    a1_lim = 0.35 if use_global else 2.0

    res_a = least_squares(
        lambda p: ((p[0] + p[1] * dx) - p[2] * np.exp(-0.5 * ((xf - p[3]) / p[4]) ** 2) - yf) / ef,
        x0=[1.0, 0.0, depth0, lam0, sig0],
        bounds=([a0_bnds[0], -a1_lim, 0.0, lam_blue, sig_min], [a0_bnds[1], a1_lim, 1.5, lam_red, sig_max]),
        max_nfev=600,
    )
    bic_a = _bic(float(np.sum(res_a.fun**2)), len(xf), 5)

    # Optional redward P-Cygni emission Gaussian if strongly preferred by BIC.
    active, k_act, use_pcygni = res_a, 5, False
    a0_a, a1_a, amp_a, mu_a, sig_a = [float(v) for v in res_a.x]
    em_lo, em_hi = max(mu_a + 0.8 * sig_a, rest_a * (1.0 - 6000.0 / C_KM_S)), rest_a * (1.0 + 6000.0 / C_KM_S)
    em_sig_min = max(dlam, rest_a * (1500.0 / C_KM_S) / FWHM_FACTOR)
    em_sig_max = rest_a * (22000.0 / C_KM_S) / FWHM_FACTOR
    em_idx = np.where((xf >= em_lo) & (xf <= em_hi))[0]
    if em_hi > em_lo + em_sig_min and len(em_idx) >= 5 and float(np.max(y_sm[em_idx])) > max(a0_a, 1.0) + 0.05:
        pk = int(em_idx[int(np.argmax(y_sm[em_idx]))])
        res_b = least_squares(
            lambda p: (
                (p[0] + p[1] * dx)
                - p[2] * np.exp(-0.5 * ((xf - p[3]) / p[4]) ** 2)
                + p[5] * np.exp(-0.5 * ((xf - p[6]) / p[7]) ** 2)
                - yf
            )
            / ef,
            x0=[a0_a, a1_a, amp_a, mu_a, sig_a, float(np.clip(y_sm[pk] - 1.0, 0.05, 2.0)), float(np.clip(xf[pk], em_lo + 1e-3, em_hi - 1e-3)), float(np.clip(rest_a * (5000.0 / C_KM_S) / FWHM_FACTOR, em_sig_min * 1.2, em_sig_max * 0.8))],
            bounds=([a0_bnds[0], -a1_lim, 0.0, lam_blue, sig_min, 0.0, em_lo, em_sig_min], [a0_bnds[1], a1_lim, 1.5, lam_red, sig_max, 5.0, em_hi, em_sig_max]),
            max_nfev=800,
        )
        bic_b = _bic(float(np.sum(res_b.fun**2)), len(xf), 8)
        amp_e, mu_e, sig_e = [float(v) for v in res_b.x[5:8]]
        em_core = np.abs(xf - mu_e) <= 2.0 * sig_e
        if bic_a - bic_b > 6.0 and amp_e / max(float(res_b.x[0]), 1e-6) >= 0.05 and int(np.sum(em_core)) >= 4 and mu_e < em_hi - 0.015 * (em_hi - em_lo):
            dl_e = np.gradient(xf[em_core])
            em_base = res_b.x[0] + res_b.x[1] * dx[em_core]
            em_area = float(np.sum((yf[em_core] - em_base) * dl_e))
            em_err = math.sqrt(float(np.sum((ef[em_core] * dl_e) ** 2)))
            if em_err > 0 and em_area / em_err >= 3.0:
                active, k_act, use_pcygni = res_b, 8, True

    a0, a1, amp, mu, sig = [float(v) for v in active.x[:5]]
    margin = 0.015 * (lam_red - lam_blue)
    rel_depth = amp / max(a0, 1e-6)
    if mu <= lam_blue + margin or mu >= lam_red - margin or rel_depth < 0.05:
        return None

    core = np.abs(xf - mu) <= 2.0 * sig
    if int(np.sum(core)) < 4:
        return None
    base_c = a0 + a1 * dx[core]
    dl_c = np.gradient(xf[core])
    deficit = float(np.sum((1.0 - yf[core] / base_c) * dl_c))
    deficit_err = math.sqrt(float(np.sum(((ef[core] / base_c) * dl_c) ** 2)))
    snr = deficit / deficit_err if deficit_err > 0 else 0.0
    pew_a = math.sqrt(2.0 * math.pi) * rel_depth * sig
    if not math.isfinite(snr) or snr < 3.0 or pew_a < (15.0 if high_velocity else 8.0):
        return None

    cov = _cov(active.jac, float(np.sum(active.fun**2)), len(xf) - k_act)
    mu_err = max(math.sqrt(max(cov[3, 3], 0.0)), dlam / math.sqrt(12.0))
    amp_err, sig_err = math.sqrt(max(cov[2, 2], 0.0)), math.sqrt(max(cov[4, 4], 0.0))
    vel, vel_err = relativistic_velocity(mu, rest_a, mu_err)
    pew_err = max(pew_a * math.hypot(amp_err / max(amp, 1e-9), sig_err / max(sig, 1e-9)), deficit_err)

    em_v, em_ratio = None, None
    if use_pcygni:
        amp_e, mu_e, sig_e = [float(v) for v in active.x[5:8]]
        r_e = mu_e / rest_a
        em_v = C_KM_S * (r_e * r_e - 1.0) / (r_e * r_e + 1.0)
        em_ratio = (amp_e * sig_e) / max(amp * sig, 1e-12)

    return {
        "line": line_name,
        "rest_wavelength_a": round(rest_a, 2),
        "rest_min_wavelength_a": _r(mu, 2),
        "obs_min_wavelength_a": _r(mu * (1.0 + redshift), 2),
        "velocity_km_s": _r(vel, 1),
        "velocity_err_km_s": _r(vel_err, 1),
        "fwhm_km_s": _r(FWHM_FACTOR * (sig / rest_a) * C_KM_S, 1),
        "pew_a": _r(pew_a, 2),
        "pew_err_a": _r(pew_err, 2),
        "depth": _r(rel_depth, 3),
        "pcygni_emission_v_km_s": _r(em_v, 1),
        "pcygni_em_to_abs_ratio": _r(em_ratio, 3),
        "snr": _r(snr, 2),
    }


def _measure_host_lines(
    lam_obs: np.ndarray, flux_obs: np.ndarray, err_obs: np.ndarray, redshift: float
) -> tuple[list[dict[str, Any]], float | None]:
    valid = np.isfinite(lam_obs) & np.isfinite(flux_obs) & np.isfinite(err_obs) & (err_obs > 0)
    if int(np.sum(valid)) < 20:
        return [], None
    lam_v, flux_v, err_v = lam_obs[valid], flux_obs[valid], err_obs[valid]
    tell_v = telluric_mask(lam_v)
    lam_min, lam_max, zp1 = float(np.min(lam_v)), float(np.max(lam_v)), 1.0 + redshift

    detected: list[dict[str, Any]] = []
    flux_by_line: dict[str, float] = {}
    for name, rest_a, neighbors in HOST_EMISSION_LINES:
        obs_exp = rest_a * zp1
        if obs_exp < lam_min + 25.0 * zp1 or obs_exp > lam_max - 25.0 * zp1:
            continue
        if bool(np.any(telluric_mask(np.array([obs_exp - 5.0, obs_exp, obs_exp + 5.0])))):
            continue
        in_win = (np.abs(lam_v - obs_exp) <= 80.0 * zp1) & (~tell_v)
        if int(np.sum(in_win)) < 12:
            continue
        xw, yw, ew = lam_v[in_win], flux_v[in_win], err_v[in_win]
        dlam = float(np.median(np.diff(xw)))
        if not math.isfinite(dlam) or dlam <= 0 or dlam > 35.0 * zp1:
            continue

        excl = max(18.0 * zp1, 2.5 * dlam)
        sb = (np.abs(xw - obs_exp) >= excl) & (np.abs(xw - obs_exp) <= 75.0 * zp1)
        for nb in neighbors:
            sb &= np.abs(xw - nb * zp1) >= excl
        if int(np.sum(sb)) < 6:
            continue

        xb, yb = xw[sb], yw[sb]
        if int(np.sum(xb < obs_exp)) >= 3 and int(np.sum(xb > obs_exp)) >= 3:
            deg = 2 if (int(np.sum(xb < obs_exp)) >= 5 and int(np.sum(xb > obs_exp)) >= 5) else 1
            coeffs = np.polyfit(xb - obs_exp, yb, deg)
            cont = np.polyval(coeffs, xw - obs_exp)
            cont0 = float(coeffs[-1])
        else:
            cont0 = float(np.median(yb))
            cont = np.full_like(xw, cont0)
        y_sub = yw - cont

        dv = obs_exp * (500.0 / C_KM_S)
        if neighbors:
            dv = min(dv, 0.45 * min(abs(rest_a - nb) * zp1 for nb in neighbors))
        dv = max(dv, 1.6 * dlam)
        core_lo, core_hi = obs_exp - dv, obs_exp + dv
        if int(np.sum((xw >= core_lo) & (xw <= core_hi))) < 3:
            continue

        fmask = np.abs(xw - obs_exp) <= max(30.0 * zp1, 4.0 * dlam)
        for nb in neighbors:
            fmask &= np.abs(xw - nb * zp1) >= max(5.0 * zp1, dlam)
        xf, yf, ef = xw[fmask], y_sub[fmask], ew[fmask]
        c_idx = np.where((xf >= core_lo) & (xf <= core_hi))[0]
        if len(xf) < 4 or len(c_idx) == 0:
            continue

        pk = int(c_idx[int(np.argmax(yf[c_idx]))])
        amp0 = float(yf[pk])
        if not math.isfinite(amp0) or amp0 <= 0:
            continue
        sig_min = max(0.4 * dlam, 0.5)
        sig_max = max(obs_exp * (450.0 / C_KM_S), 2.2 * dlam, sig_min * 2.0)
        sig0 = float(np.clip(max(dlam, obs_exp * (150.0 / C_KM_S)), sig_min * 1.1, sig_max * 0.8))
        sc = max(amp0, float(np.median(ef)), 1e-30)

        res = least_squares(
            lambda p, _x=xf, _y=yf / sc, _e=np.maximum(ef / sc, 1e-4): (p[0] * np.exp(-0.5 * ((_x - p[1]) / p[2]) ** 2) - _y) / _e,
            x0=[amp0 / sc, float(xf[pk]), sig0],
            bounds=([0.0, core_lo, sig_min], [10.0, core_hi, sig_max]),
            max_nfev=400,
        )
        amp_f, mu_f, sig_f = float(res.x[0]) * sc, float(res.x[1]), float(res.x[2])
        if mu_f <= core_lo + 0.02 * (core_hi - core_lo) or mu_f >= core_hi - 0.02 * (core_hi - core_lo):
            continue
        if amp_f < 2.5 * float(np.median(ef)) or (sig_f >= 0.98 * sig_max and sig_max > 3.0 * dlam):
            continue

        line_flux = math.sqrt(2.0 * math.pi) * amp_f * sig_f
        cov_l = _cov(res.jac, float(np.sum(res.fun**2)), len(xf) - 3)
        f_err = line_flux * math.hypot(math.sqrt(max(cov_l[0, 0], 0.0)) * sc / max(amp_f, 1e-30), math.sqrt(max(cov_l[2, 2], 0.0)) / max(sig_f, 1e-30))
        imask = np.abs(xf - mu_f) <= 2.5 * sig_f
        if int(np.sum(imask)) >= 2:
            dl_i = np.gradient(xf[imask])
            d_flux = float(np.sum(yf[imask] * dl_i))
            d_err = math.sqrt(float(np.sum((ef[imask] * dl_i) ** 2)))
            if d_flux <= 0:
                continue
            snr_data = d_flux / d_err if d_err > 0 else 0.0
            f_err = max(f_err, d_err)
        else:
            snr_data = line_flux / f_err if f_err > 0 else 0.0

        snr = min(line_flux / f_err if f_err > 0 else 0.0, snr_data)
        if not math.isfinite(snr) or snr < 3.0:
            continue

        detected.append(
            {
                "line": name,
                "rest_wavelength_a": round(rest_a, 2),
                "obs_wavelength_a": _r(mu_f, 2),
                "z_measured": _r((mu_f / rest_a) - 1.0, 5),
                "flux": float(f"{line_flux:.4e}"),
                "flux_err": float(f"{f_err:.4e}"),
                "ew_a": _r((line_flux / zp1) / cont0 if cont0 > 0 else None, 2),
                "fwhm_km_s": _r(FWHM_FACTOR * (sig_f / mu_f) * C_KM_S, 1),
                "snr": _r(snr, 2),
            }
        )
        flux_by_line[name] = line_flux

    balmer_ebv = None
    if "Halpha" in flux_by_line and "Hbeta" in flux_by_line and flux_by_line["Hbeta"] > 0:
        ebv = (2.5 / CCM89_DELTA_K_HB_HA) * math.log10((flux_by_line["Halpha"] / flux_by_line["Hbeta"]) / BALMER_INTRINSIC_RATIO)
        balmer_ebv = _r(max(0.0, ebv), 3)
    return detected, balmer_ebv


def compute_spectral_diagnostics(
    lam_obs: np.ndarray,
    flux_obs: np.ndarray,
    redshift: float,
    sn_type: str | None = None,
    sn_subtype: str | None = None,
    flux_err_obs: np.ndarray | None = None,
    mask_telluric: bool = True,
) -> dict[str, Any]:
    """Compute continuum, broad absorption/P-Cygni kinematics, and narrow host lines."""
    lam = np.asarray(lam_obs, dtype=float)
    flux = np.asarray(flux_obs, dtype=float)
    order = np.argsort(lam)
    lam, flux = lam[order], flux[order]
    err = estimate_flux_error(lam, flux) if flux_err_obs is None else np.asarray(flux_err_obs, dtype=float)[order]
    z, zp1 = float(redshift), 1.0 + float(redshift)

    host_lines, balmer_ebv = _measure_host_lines(lam, flux, err, z)

    clean = flux.copy()
    if mask_telluric:
        clean[telluric_mask(lam)] = np.nan
    for hl in host_lines:
        if hl.get("obs_wavelength_a") is not None:
            hw = max(1.5 * hl["obs_wavelength_a"] * ((hl.get("fwhm_km_s") or 300.0) / C_KM_S), 10.0 * zp1)
            clean[np.abs(lam - hl["obs_wavelength_a"]) <= hw] = np.nan

    lam_rest, flux_rest, err_rest = lam / zp1, clean * zp1, err * zp1
    continuum, cont_curve = _fit_continuum(lam_rest, flux_rest, err_rest)

    family = classify_sn_family(sn_type, sn_subtype)
    high_vel = family == "Ic-BL"
    abs_lines = []
    for line_name in FAMILY_LINES.get(family, FAMILY_LINES["default"]):
        rest_a, default_vr = ABSORPTION_LINES[line_name]
        vr = HIGH_VELOCITY_WINDOWS.get(line_name, default_vr) if high_vel else default_vr
        meas = _measure_absorption_line(
            lam_rest, flux_rest, err_rest, z, line_name, rest_a, vr, high_vel, cont_curve
        )
        if meas is not None:
            abs_lines.append(meas)

    lead = abs_lines[0] if abs_lines else None
    type_label = " ".join(
        str(x).strip()
        for x in (sn_type, sn_subtype)
        if x and str(x).strip().lower() not in ("unknown", "none", "")
    ) or None

    return {
        "redshift_used": _r(z, 6),
        "sn_type_used": type_label,
        "sn_family": family,
        "continuum": continuum,
        "absorption_lines": abs_lines,
        "host_emission_lines": host_lines,
        "balmer_ebv_host": balmer_ebv,
        "summary": {
            "v_phot_km_s": lead["velocity_km_s"] if lead else None,
            "v_phot_err_km_s": lead["velocity_err_km_s"] if lead else None,
            "v_phot_line": lead["line"] if lead else None,
            "continuum_model": continuum["model"] if continuum else None,
            "continuum_temp_k": continuum["temperature_k"] if continuum else None,
            "powerlaw_beta_lambda": continuum["powerlaw_beta_lambda"] if continuum else None,
            "balmer_ebv_host": balmer_ebv,
        },
    }


def save_post_fit_diagnostics(
    spectrum_path: str | Path,
    output_dir: str | Path,
    *,
    result: Any = None,
    forced_redshift: float | None = None,
    wavelength: np.ndarray | None = None,
    flux: np.ndarray | None = None,
) -> dict[str, Any] | None:
    """Resolve redshift/type from ``result`` or ``forced_redshift``, compute diagnostics,
    and write ``<stem>_diagnostics.json`` (non-fatal on edge cases)."""
    candidates = []
    if result is not None:
        cl = getattr(result, "clustering_results", None) or {}
        win = cl.get("user_selected_cluster") or cl.get("best_cluster")
        if isinstance(win, dict):
            candidates.append(win.get("redshift"))
        candidates.extend([getattr(result, "consensus_redshift", None), getattr(result, "redshift", None)])
    if forced_redshift is not None:
        candidates.append(forced_redshift)

    diag_z = next(
        (float(v) for v in candidates if v is not None and isinstance(v, (int, float, np.floating)) and np.isfinite(float(v)) and float(v) > -0.05),
        None,
    )
    if diag_z is None:
        return None

    spectrum_name = Path(spectrum_path).stem
    try:
        if wavelength is None or flux is None:
            from snid_sage.snid.io import read_spectrum

            wavelength, flux = read_spectrum(str(spectrum_path))
        sn_type = (getattr(result, "consensus_type", None) or getattr(result, "template_type", None)) if result and getattr(result, "success", False) else None
        sn_subtype = (getattr(result, "best_subtype", None) or getattr(result, "template_subtype", None)) if result and getattr(result, "success", False) else None
        diag = compute_spectral_diagnostics(wavelength, flux, redshift=diag_z, sn_type=sn_type, sn_subtype=sn_subtype)
        out_path = Path(output_dir) / f"{spectrum_name}_diagnostics.json"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(diag, indent=2) + "\n", encoding="utf-8")
        if result is not None:
            result.spectral_diagnostics = diag
            if isinstance(getattr(result, "output_files", None), dict):
                result.output_files["spectral_diagnostics"] = str(out_path)
        return diag
    except Exception as exc:
        logging.getLogger("snid_sage.snid.spectral_diagnostics").warning(
            f"Spectral diagnostics failed for {spectrum_name}: {exc}"
        )
        return None
