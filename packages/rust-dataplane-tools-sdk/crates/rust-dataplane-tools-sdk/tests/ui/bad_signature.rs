use rust_dataplane_tools_sdk::{tool, ToolFailure};
use schemars::JsonSchema;
use serde::{Deserialize, Serialize};

#[derive(Deserialize, JsonSchema)]
struct In {
    x: String,
}

#[derive(Serialize, JsonSchema)]
struct Out {
    y: String,
}

#[tool(
    name = "good_name",
    version = "0.1.0",
    description = "Missing input argument",
    effect = "read"
)]
fn bad_signature() -> Result<Out, ToolFailure> {
    Ok(Out {
        y: "hi".to_string(),
    })
}

fn main() {}
