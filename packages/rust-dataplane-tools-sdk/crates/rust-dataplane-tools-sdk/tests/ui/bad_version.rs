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
    version = "01.0.0",
    description = "Invalid leading zero in version",
    effect = "read"
)]
fn bad_version(input: In) -> Result<Out, ToolFailure> {
    Ok(Out { y: input.x })
}

fn main() {}
