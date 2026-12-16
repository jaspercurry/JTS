// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! Shared, policy-light environment parsing for JTS Rust daemons.
//!
//! This crate owns the parsing shapes both daemons share: string reads default
//! only when unset and otherwise preserve the configured value; scalar parsers
//! default when unset or blank, numeric parse failures name the key and raw
//! value, and floating-point values must be finite.
//!
//! A configured `0` on a value a daemon later divides by is a config fault in
//! both of them: [`env_u32_positive_or_bail`] fails the parse, and the caller
//! classes that as EX_CONFIG. Both daemons read on/off keys through
//! [`env_switch`]; what an unknown word does stays with the caller. The list
//! and optional-string shapes stay with the daemon that owns them.

use std::str::FromStr;

use anyhow::{Context, Result};

/// Read a string verbatim, using `default` only when the variable is unset.
pub fn env_str(name: &str, default: &str) -> String {
    std::env::var(name).unwrap_or_else(|_| default.to_string())
}

/// Parse a scalar value, treating an unset or blank variable as `default`.
///
/// `expected` is the user-facing type phrase included in parse diagnostics,
/// such as `"a non-negative integer"` or `"a number"`.
pub fn env_parse<T>(name: &str, default: T, expected: &str) -> Result<T>
where
    T: FromStr,
    T::Err: std::error::Error + Send + Sync + 'static,
{
    match std::env::var(name) {
        Ok(raw) if !raw.trim().is_empty() => raw
            .trim()
            .parse::<T>()
            .with_context(|| format!("{name} must be {expected}; got {raw:?}")),
        _ => Ok(default),
    }
}

/// Parse a `u32`, treating an unset or blank variable as `default`.
///
/// A configured `0` parses. Callers that divide by the value take
/// [`env_u32_positive_or_bail`] instead.
pub fn env_u32(name: &str, default: u32) -> Result<u32> {
    env_parse(name, default, "a non-negative integer")
}

/// A strictly-positive dimension whose configured `0` fails the parse — both
/// daemons' rates and frame counts, which each caller classes as EX_CONFIG.
///
/// A parsed `0` is a legal `u32` yet a nonsensical dimension: the per-period
/// math divides by it, unguarded, and release builds compile out the
/// `debug_assert!`s. Failing the parse parks the unit on the config fault
/// instead of dividing by zero.
pub fn env_u32_positive_or_bail(name: &str, default: u32) -> Result<u32> {
    let parsed = env_parse(name, default, "a positive integer")?;
    if parsed == 0 {
        anyhow::bail!("{} must be > 0", name);
    }
    Ok(parsed)
}

/// Read an on/off key: `1`, `true`, `yes`, `on`, `enabled` arm it; `0`,
/// `false`, `no`, `off`, `disabled` and blank disarm it; unset is `default`.
/// Trimmed, case-insensitive. Any other word is an error naming the key and
/// the value, and the CALLER decides what it means.
pub fn env_switch(name: &str, default: bool) -> Result<bool> {
    match std::env::var(name) {
        Ok(raw) => parse_switch(name, &raw),
        Err(_) => Ok(default),
    }
}

fn parse_switch(name: &str, raw: &str) -> Result<bool> {
    match raw.trim().to_ascii_lowercase().as_str() {
        "1" | "true" | "yes" | "on" | "enabled" => Ok(true),
        "0" | "false" | "no" | "off" | "disabled" | "" => Ok(false),
        _ => anyhow::bail!(
            "{name} must be one of 1, true, yes, on, enabled, 0, false, no, off, \
             disabled (or empty); got {raw:?}"
        ),
    }
}

/// Parse a finite `f32`, treating an unset or blank variable as `default`.
pub fn env_f32(name: &str, default: f32) -> Result<f32> {
    match std::env::var(name) {
        Ok(raw) if !raw.trim().is_empty() => parse_f32(name, &raw),
        _ => Ok(default),
    }
}

/// Parse and validate one finite `f32` value already obtained from an env var.
pub fn parse_f32(name: &str, raw: &str) -> Result<f32> {
    let parsed = raw
        .trim()
        .parse::<f32>()
        .with_context(|| format!("{name} must be a number; got {raw:?}"))?;
    if !parsed.is_finite() {
        anyhow::bail!("{name} must be finite");
    }
    Ok(parsed)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Mutex;

    static ENV_LOCK: Mutex<()> = Mutex::new(());

    /// Set several variables for one closure. `ENV_LOCK` is a plain (non-
    /// reentrant) mutex, so this is the only place that takes it: nesting two
    /// fixtures on one thread would deadlock.
    fn with_envs<T>(vars: &[(&str, Option<&str>)], f: impl FnOnce() -> T) -> T {
        let _guard = ENV_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        let restore: Vec<_> = vars
            .iter()
            .map(|(name, value)| {
                let previous = std::env::var_os(name);
                match value {
                    Some(value) => std::env::set_var(name, value),
                    None => std::env::remove_var(name),
                }
                (*name, previous)
            })
            .collect();
        let result = f();
        for (name, previous) in restore {
            match previous {
                Some(value) => std::env::set_var(name, value),
                None => std::env::remove_var(name),
            }
        }
        result
    }

    fn with_env<T>(name: &str, value: Option<&str>, f: impl FnOnce() -> T) -> T {
        with_envs(&[(name, value)], f)
    }

    #[test]
    fn string_values_default_only_when_unset() {
        with_env("JTS_ENVCRATE_TEST_STRING", None, || {
            assert_eq!(env_str("JTS_ENVCRATE_TEST_STRING", "fallback"), "fallback");
        });
        with_env("JTS_ENVCRATE_TEST_STRING", Some("  "), || {
            assert_eq!(env_str("JTS_ENVCRATE_TEST_STRING", "fallback"), "  ");
        });
    }

    #[test]
    fn scalar_unset_and_blank_values_use_defaults() {
        with_env("JTS_ENVCRATE_TEST_U32", None, || {
            assert_eq!(
                env_parse("JTS_ENVCRATE_TEST_U32", 17_u32, "an integer").unwrap(),
                17
            );
        });
        with_env("JTS_ENVCRATE_TEST_U32", Some("  "), || {
            assert_eq!(
                env_parse("JTS_ENVCRATE_TEST_U32", 17_u32, "an integer").unwrap(),
                17
            );
        });
    }

    #[test]
    fn parse_errors_name_the_key_and_raw_value() {
        with_env("JTS_ENVCRATE_TEST_U32", Some("oops"), || {
            let error = env_parse("JTS_ENVCRATE_TEST_U32", 17_u32, "an integer")
                .unwrap_err()
                .to_string();
            assert!(error.contains("JTS_ENVCRATE_TEST_U32"), "{error}");
            assert!(error.contains("oops"), "{error}");
        });
    }

    #[test]
    fn a_zero_dimension_fails_the_parse() {
        for raw in ["0", " 0 ", "00"] {
            with_env("JTS_ENVCRATE_TEST_DIM", Some(raw), || {
                assert!(
                    env_u32_positive_or_bail("JTS_ENVCRATE_TEST_DIM", 256).is_err(),
                    "raw={raw:?}"
                );
            });
        }
        for (raw, expected) in [(None, 256_u32), (Some("48000"), 48_000)] {
            with_env("JTS_ENVCRATE_TEST_DIM", raw, || {
                assert_eq!(
                    env_u32_positive_or_bail("JTS_ENVCRATE_TEST_DIM", 256).unwrap(),
                    expected,
                    "raw={raw:?}"
                );
            });
        }
        with_env("JTS_ENVCRATE_TEST_DIM", Some("-1"), || {
            assert!(env_u32_positive_or_bail("JTS_ENVCRATE_TEST_DIM", 256).is_err());
        });
    }

    #[test]
    fn one_switch_vocabulary_arms_disarms_and_names_an_unknown_word() {
        for (raw, want) in [
            (Some("1"), true),
            (Some(" TRUE "), true),
            (Some("yes"), true),
            (Some("On"), true),
            (Some("ENABLED"), true),
            (Some("0"), false),
            (Some("false"), false),
            (Some("no"), false),
            (Some("OFF"), false),
            (Some(" Disabled "), false),
            (Some(""), false),
            (Some("   "), false),
            (None, true),
        ] {
            with_env("JTS_ENVCRATE_TEST_SWITCH", raw, || {
                assert_eq!(
                    env_switch("JTS_ENVCRATE_TEST_SWITCH", true).unwrap(),
                    want,
                    "{raw:?}"
                );
            });
        }
        with_env("JTS_ENVCRATE_TEST_SWITCH", Some("2"), || {
            let error = env_switch("JTS_ENVCRATE_TEST_SWITCH", false)
                .unwrap_err()
                .to_string();
            assert!(
                error.contains("JTS_ENVCRATE_TEST_SWITCH") && error.contains("\"2\""),
                "{error}"
            );
        });
    }

    #[test]
    fn f32_values_must_be_finite() {
        with_env("JTS_ENVCRATE_TEST_F32", Some("NaN"), || {
            assert_eq!(
                env_f32("JTS_ENVCRATE_TEST_F32", 1.0)
                    .unwrap_err()
                    .to_string(),
                "JTS_ENVCRATE_TEST_F32 must be finite"
            );
        });
    }
}
