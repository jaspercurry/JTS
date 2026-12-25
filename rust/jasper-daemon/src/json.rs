// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! What the daemons' STATUS renderers share.

/// `value` as a complete JSON string, its surrounding quotes included.
pub fn json_string(value: &str) -> String {
    // PANIC-AUDITED: serializing a &str into an in-memory Vec has no failing branch
    serde_json::to_string(value).expect("serializing a string to JSON cannot fail")
}

/// Stamp of an event that has not happened yet, for the `*_age_ms` recency
/// fields beside cumulative counters: no millisecond count reaches it.
pub const NEVER_MS: u64 = u64::MAX;

/// Milliseconds since `event_ms`, `None` (STATUS `null`) while the event has
/// never fired.
pub fn event_age_ms(now_ms: u64, event_ms: u64) -> Option<u64> {
    if event_ms == NEVER_MS {
        None
    } else {
        Some(now_ms.saturating_sub(event_ms))
    }
}

/// `value` rounded to `decimals` places. A non-finite value stays non-finite,
/// which `json!` writes as `null`: a bare `NaN` or `inf` token makes a strict
/// reader refuse the whole STATUS document.
pub fn round_to(value: f64, decimals: usize) -> f64 {
    format!("{value:.decimals$}").parse().unwrap_or(f64::NAN)
}

#[derive(Default)]
struct Shape {
    object: bool,
    array: bool,
    scalars: std::collections::BTreeSet<&'static str>,
    fields: std::collections::BTreeMap<String, Shape>,
    items: Option<Box<Shape>>,
}

impl Shape {
    fn merge(&mut self, value: &serde_json::Value) {
        use serde_json::Value;
        match value {
            Value::Null => self.scalars.insert("null"),
            Value::Bool(_) => self.scalars.insert("bool"),
            Value::Number(_) => self.scalars.insert("number"),
            Value::String(_) => self.scalars.insert("string"),
            Value::Array(items) => {
                self.array = true;
                for item in items {
                    self.items.get_or_insert_with(Box::default).merge(item);
                }
                true
            }
            Value::Object(fields) => {
                self.object = true;
                for (key, child) in fields {
                    self.fields.entry(key.clone()).or_default().merge(child);
                }
                true
            }
        };
    }

    fn render(&self, path: &str) -> Result<serde_json::Value, String> {
        use serde_json::Value;
        let scalars: Vec<_> = self.scalars.iter().filter(|k| **k != "null").collect();
        if self.object && (self.array || !scalars.is_empty()) {
            return Err(format!("{path}: an object beside {:?}", self.scalars));
        }
        if self.object {
            let mut fields = serde_json::Map::new();
            for (key, child) in &self.fields {
                fields.insert(key.clone(), child.render(&format!("{path}.{key}"))?);
            }
            return Ok(Value::Object(fields));
        }
        if self.array {
            if !scalars.is_empty() {
                return Err(format!("{path}: an array beside {:?}", self.scalars));
            }
            let items = self
                .items
                .as_deref()
                .map(|s| s.render(&format!("{path}[]")));
            return Ok(Value::Array(items.transpose()?.into_iter().collect()));
        }
        let kinds: Vec<_> = self.scalars.iter().copied().collect();
        Ok(Value::String(kinds.join("|")))
    }
}

/// The STATUS contract a daemon's `snapshots` share, as the pretty JSON each
/// daemon commits at `rust/<crate>/status-contract.json` for the Python tests:
/// every key path, objects with sorted keys, an array as `[<its items' shape>]`,
/// and a scalar leaf as its observed kinds (`bool`, `null`, `number`, `string`)
/// joined by `|`. A `null` seen beside an object or array is dropped.
pub fn status_contract<'a>(snapshots: impl IntoIterator<Item = &'a str>) -> Result<String, String> {
    let mut shape = Shape::default();
    for snapshot in snapshots {
        let value: serde_json::Value =
            serde_json::from_str(snapshot).map_err(|error| format!("{error}: {snapshot}"))?;
        shape.merge(&value);
    }
    let rendered = serde_json::to_string_pretty(&shape.render("$")?).map_err(|e| e.to_string())?;
    Ok(rendered + "\n")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn exact_string_serialization_covers_specials_controls_and_unicode() {
        assert_eq!(json_string("plain"), r#""plain""#);
        assert_eq!(json_string("a\"b"), r#""a\"b""#);
        assert_eq!(json_string("a\\b"), r#""a\\b""#);
        assert_eq!(json_string("a\nb"), r#""a\nb""#);
        assert_eq!(json_string("a\u{0008}b"), r#""a\bb""#);
        assert_eq!(json_string("a\u{000c}b"), r#""a\fb""#);
        assert_eq!(json_string("a\u{0001}b"), r#""a\u0001b""#);
        assert_eq!(json_string("a\u{007f}\u{0085}b"), "\"a\u{007f}\u{0085}b\"",);
        assert_eq!(json_string("café"), r#""café""#);
    }

    #[test]
    fn hostile_and_control_strings_round_trip_exactly() {
        for value in [
            "plain",
            "quote\"backslash\\",
            "line\nreturn\rtab\tbackspace\u{0008}formfeed\u{000c}",
            "nul\0unit\u{001f}",
            "delete\u{007f}next-line\u{0085}",
            "ordinary café 日本語",
        ] {
            let encoded = json_string(value);
            let decoded: String = serde_json::from_str(&encoded).unwrap();
            assert_eq!(decoded, value, "encoded={encoded:?}");
        }
    }

    #[test]
    fn rounded_floats_keep_their_decimals_and_non_finite_ones_become_null() {
        assert_eq!(round_to(-1.2345, 2), -1.23);
        assert_eq!(round_to(1e300, 1), 1e300);
        for value in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
            let rendered = serde_json::json!([round_to(value, 2), Some(round_to(value, 2))]);
            assert_eq!(rendered, serde_json::json!([null, null]), "value={value}");
        }
    }

    #[test]
    fn status_contract_merges_every_snapshots_paths_and_kinds() {
        let contract = status_contract([
            r#"{"z":1,"a":{"x":null},"l":[{"k":"s"}],"e":[],"o":null}"#,
            r#"{"z":null,"a":{"x":true,"y":2.5},"l":[{"k":1}],"e":[],"o":{"p":0}}"#,
        ])
        .unwrap();
        let expected = serde_json::json!({
            "a": {"x": "bool|null", "y": "number"},
            "e": [],
            "l": [{"k": "number|string"}],
            "o": {"p": "number"},
            "z": "null|number",
        });
        assert_eq!(
            contract,
            serde_json::to_string_pretty(&expected).unwrap() + "\n"
        );
        assert!(status_contract([r#"{"a":{}}"#, r#"{"a":1}"#]).is_err());
        assert!(status_contract([r#"{"a":[1]}"#, r#"{"a":{}}"#]).is_err());
    }
}
