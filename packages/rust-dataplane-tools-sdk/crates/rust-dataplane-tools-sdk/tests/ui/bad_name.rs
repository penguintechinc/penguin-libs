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
    name = "BadName",
    version = "0.1.0",
    description = "Invalid uppercase name",
    effect = "read"
)]
fn bad_name(input: In) -> Result<Out, ToolFailure> {
    Ok(Out { y: input.x })
}

fn main() {}
