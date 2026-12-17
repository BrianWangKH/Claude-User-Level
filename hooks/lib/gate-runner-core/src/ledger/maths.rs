//! The grant arithmetic of the suite ledger (`suite_ledger.py` grantFor, cpuFree, cpuGrant). Pure: no file, no clock.
//! Memory and CPUs are counted in whole workers; a share factor is a fraction in (0, 1].

/// The workers that fit in memory next to `extra_kb`, capped at `wanted`; 0 when not even one does (grantFor).
/// Room = min(total x share - reserved, available x share) - extra; workers = floor(room / `worker_kb`), at least 0.
#[must_use]
pub fn grant_for(
    wanted: u64,
    total_kb: u64,
    available_kb: u64,
    reserved_kb: u64,
    share: f64,
    worker_kb: u64,
    extra_kb: u64,
) -> u64 {
    let room = (u64_to_f64(total_kb) * share - u64_to_f64(reserved_kb)).min(u64_to_f64(available_kb) * share)
        - u64_to_f64(extra_kb);
    let fit = py_floordiv(room, u64_to_f64(worker_kb));
    if fit <= 0.0 {
        0
    } else {
        wanted.min(f64_to_u64(fit))
    }
}

/// The CPUs no live reservation's worker holds; 0 when the held workers are as many as the CPUs or more (cpuFree).
#[must_use]
pub fn cpu_free(cpus: u64, held: u64) -> u64 {
    cpus.saturating_sub(held)
}

/// The most workers one newly granted suite may take of `free` CPUs: floor(free x share), at least 1 while a CPU is
/// free, 0 with none (cpuGrant).
#[must_use]
pub fn cpu_grant(free: u64, share: f64) -> u64 {
    if free >= 1 {
        f64_to_u64(u64_to_f64(free) * share).max(1)
    } else {
        0
    }
}

/// Python's float `x // y` for y > 0 (`CPython` `float_floor_div`: fmod, then its rounding fix-up), so a grant comes out
/// the same as Python's bit for bit. Plain floor(x / y) can differ from it near a whole number.
#[must_use]
pub fn py_floordiv(x: f64, y: f64) -> f64 {
    let modulo = x % y;
    let mut div = (x - modulo) / y;
    if modulo != 0.0 && modulo < 0.0 {
        div -= 1.0;
    }
    if div == 0.0 {
        return 0.0_f64.copysign(x / y);
    }
    let mut floor = div.floor();
    if div - floor > 0.5 {
        floor += 1.0;
    }
    floor
}

/// `n as f64` without the cast: the high and low 32-bit halves are exact as f64, so the one addition rounds the
/// whole value the way `as` does (to nearest, ties to even).
fn u64_to_f64(n: u64) -> f64 {
    // Both halves fit in 32 bits by construction, so the unwrap_or fallbacks never run.
    let high = u32::try_from(n >> 32).unwrap_or(u32::MAX);
    let low = u32::try_from(n & 0xFFFF_FFFF).unwrap_or(u32::MAX);
    f64::from(high) * 4_294_967_296.0 + f64::from(low)
}

/// `x as u64` without the cast, with the same results: the fraction is dropped (truncated), NaN and negatives give 0,
/// and values from 2^64 up give `u64::MAX`.
fn f64_to_u64(x: f64) -> u64 {
    if x.is_nan() || x < 1.0 {
        return 0;
    }
    if x >= 18_446_744_073_709_551_616.0 {
        return u64::MAX;
    }
    // x is in 1..2^64 here, so its whole part's decimal digits are exactly the u64 value.
    format!("{:.0}", x.trunc()).parse().unwrap_or(u64::MAX)
}
