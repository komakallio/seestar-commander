"""Satellite position in the mount frame of an equatorial (wedge) mount.

SGP4 (Skyfield) -> topocentric RA/Dec of date (the mount's JNow) -> hour angle -> unwrapped hour
angle of the RA axis. Refraction is not applied: the mount model comes from plate-solve syncs.

An HA/Dec path does not depend on when it is flown: the RA axis turns with the Earth, so a pass can
be replayed with the mount at any time and the axes move exactly as they would on the night.
"""
from dataclasses import dataclass

import numpy as np


def wrap180(x):
    return (np.asarray(x, float) + 180.0) % 360.0 - 180.0


@dataclass
class Site:
    lat: float
    lon: float
    elevation_m: float = 0.0

    def topos(self):
        from skyfield.api import wgs84
        return wgs84.latlon(self.lat, self.lon, elevation_m=self.elevation_m)


_TS = None


def timescale():
    global _TS
    if _TS is None:
        from skyfield.api import load
        _TS = load.timescale()
    return _TS


def times(unix):
    """Skyfield Time for unix seconds (scalar or array).

    Unix time has no leap seconds, so it is split into whole calendar days plus seconds of the day.
    ts.utc(1970, 1, 1, 0, 0, unix) would count the 27 leap seconds since 1972 as elapsed time and land
    27 s early (every plan before 2026-11-23 was flown 27 s behind the satellite)."""
    u = np.asarray(unix, float)
    days = np.floor(u / 86400.0)
    return timescale().utc(1970, 1, 1 + days, 0, 0, u - days * 86400.0)


def track(sat, site, unix):
    """Arrays over unix times: ra, dec (deg, of date), ha (wrapped), alt, az, range_km."""
    t = times(unix)
    pos = (sat - site.topos()).at(t)
    ra, dec, dist = pos.radec(epoch="date")
    alt, az, _ = pos.altaz()
    last = t.gast * 15.0 + site.lon
    ra_deg = ra.hours * 15.0
    return {"ra": ra_deg, "dec": dec.degrees, "ha": wrap180(last - ra_deg),
            "alt": alt.degrees, "az": az.degrees, "range_km": dist.km}


def unwrap_ha(ha):
    """Continuous HA along a path (no 360 jumps), starting in [-180, 180)."""
    return np.unwrap(np.asarray(ha, float), period=360.0)


def rates(x, step):
    """First and second time derivatives of a uniformly sampled series (deg/s, deg/s^2)."""
    v = np.gradient(x, step)
    return v, np.gradient(v, step)


def sun_of_date(unix):
    """Geocentric Sun, equatorial of date: (unit vectors (3, n), distance km). Low-precision solar
    theory (Astronomical Almanac, ~0.01 deg), enough for Earth-shadow timing to about 1 s."""
    u = np.atleast_1d(np.asarray(unix, float))
    n = u / 86400.0 + 2440587.5 - 2451545.0
    L = np.radians(280.460 + 0.9856474 * n)
    g = np.radians(357.528 + 0.9856003 * n)
    lam = L + np.radians(1.915) * np.sin(g) + np.radians(0.020) * np.sin(2 * g)
    eps = np.radians(23.439 - 4e-7 * n)
    r_km = (1.00014 - 0.01671 * np.cos(g) - 0.00014 * np.cos(2 * g)) * 149597870.7
    v = np.array([np.cos(lam), np.cos(eps) * np.sin(lam), np.sin(eps) * np.sin(lam)])
    return v, r_km


def sun_fraction(sat, unix):
    """Fraction of the solar disk seen from the satellite: 1 sunlit, 0 in Earth's umbra, between in
    the penumbra. Earth as a sphere of 6378.137 km, no atmosphere."""
    u = np.atleast_1d(np.asarray(unix, float))
    ra, dec, dist = sat.at(times(u)).radec(epoch="date")
    ra_r, de_r = np.radians(ra.hours * 15.0), np.radians(dec.degrees)
    r = dist.km * np.array([np.cos(de_r) * np.cos(ra_r), np.cos(de_r) * np.sin(ra_r), np.sin(de_r)])
    sv, sr = sun_of_date(u)
    vs, ve = sv * sr - r, -r
    ds, de = np.linalg.norm(vs, axis=0), np.linalg.norm(ve, axis=0)
    a, b = np.arcsin(696000.0 / ds), np.arcsin(6378.137 / de)
    c = np.arccos(np.clip((vs * ve).sum(0) / (ds * de), -1.0, 1.0))
    out = np.ones_like(c)
    full = c <= b - a
    out[full] = 0.0
    part = (c < a + b) & ~full
    if part.any():
        A, B, C = a[part], b[part], c[part]
        x1 = np.clip((C ** 2 + A ** 2 - B ** 2) / (2 * C * A), -1, 1)
        x2 = np.clip((C ** 2 + B ** 2 - A ** 2) / (2 * C * B), -1, 1)
        k = np.sqrt(np.clip((-C + A + B) * (C + A - B) * (C - A + B) * (C + A + B), 0, None))
        out[part] = 1 - (A ** 2 * np.arccos(x1) + B ** 2 * np.arccos(x2) - 0.5 * k) / (np.pi * A ** 2)
    return out
