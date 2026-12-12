use schemars::JsonSchema;
use serde_json::Value;

use crate::DescriptorError;

/// Maximum JSON nesting depth accepted by [`canonical_json`].
const MAX_SCHEMA_DEPTH: usize = 64;

/// Generates the JSON Schema for `T` as canonical JSON.
pub fn schema_json<T: JsonSchema>() -> Result<String, DescriptorError> {
    let schema = schemars::SchemaGenerator::default().into_root_schema_for::<T>();
    let value =
        serde_json::to_value(&schema).map_err(|e| DescriptorError::Serialization(e.to_string()))?;
    canonical_json(&value)
}

/// Serializes `value` with object keys sorted at every depth and no
/// insignificant whitespace, so identical schemas hash identically.
///
/// Rejects values nested deeper than 64 levels.
pub fn canonical_json(value: &Value) -> Result<String, DescriptorError> {
    let mut out = String::new();
    write_canonical(value, 0, &mut out)?;
    Ok(out)
}

fn write_canonical(value: &Value, depth: usize, out: &mut String) -> Result<(), DescriptorError> {
    if depth > MAX_SCHEMA_DEPTH {
        return Err(DescriptorError::SchemaTooDeep(MAX_SCHEMA_DEPTH));
    }
    match value {
        Value::Object(map) => {
            let mut keys: Vec<&String> = map.keys().collect();
            keys.sort();
            out.push('{');
            for (i, key) in keys.into_iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                push_json_string(key, out)?;
                out.push(':');
                if let Some(v) = map.get(key) {
                    write_canonical(v, depth + 1, out)?;
                }
            }
            out.push('}');
        }
        Value::Array(items) => {
            out.push('[');
            for (i, item) in items.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                write_canonical(item, depth + 1, out)?;
            }
            out.push(']');
        }
        Value::String(s) => push_json_string(s, out)?,
        scalar => out.push_str(&scalar.to_string()),
    }
    Ok(())
}

fn push_json_string(s: &str, out: &mut String) -> Result<(), DescriptorError> {
    let encoded =
        serde_json::to_string(s).map_err(|e| DescriptorError::Serialization(e.to_string()))?;
    out.push_str(&encoded);
    Ok(())
}
