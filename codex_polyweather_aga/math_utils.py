from __future__ import annotations

from math import erf, exp, isfinite, pi, sqrt

try:  # pragma: no cover - exercised when scipy is installed.
    from scipy.stats import norm as _scipy_norm  # type: ignore[import-untyped]
except Exception:  # pragma: no cover - local lean env fallback.
    _scipy_norm = None


def standard_normal_cdf(x: float) -> float:
    if _scipy_norm is not None:
        return float(_scipy_norm.cdf(x))
    return 0.5 * (1.0 + erf(x / sqrt(2.0)))


def standard_normal_pdf(x: float) -> float:
    if _scipy_norm is not None:
        return float(_scipy_norm.pdf(x))
    return exp(-0.5 * x * x) / sqrt(2.0 * pi)


def gaussian_cdf(x: float, *, mu: float, sigma: float) -> float:
    if sigma <= 0 or not isfinite(sigma):
        raise ValueError("sigma must be positive and finite")
    if x == float("-inf"):
        return 0.0
    if x == float("inf"):
        return 1.0
    return standard_normal_cdf((x - mu) / sigma)


def gaussian_interval_probability(
    lower: float,
    upper: float,
    *,
    mu: float,
    sigma: float,
) -> float:
    if lower >= upper:
        raise ValueError("lower must be below upper")
    probability = gaussian_cdf(upper, mu=mu, sigma=sigma) - gaussian_cdf(
        lower,
        mu=mu,
        sigma=sigma,
    )
    return max(0.0, min(1.0, probability))


def gaussian_crps(*, observation: float, mu: float, sigma: float) -> float:
    if sigma <= 0:
        raise ValueError("sigma must be positive")
    z = (observation - mu) / sigma
    return sigma * (
        z * (2.0 * standard_normal_cdf(z) - 1.0)
        + 2.0 * standard_normal_pdf(z)
        - 1.0 / sqrt(pi)
    )
