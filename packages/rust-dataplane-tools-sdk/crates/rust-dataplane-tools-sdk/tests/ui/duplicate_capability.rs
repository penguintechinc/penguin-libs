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
    description = "Duplicate capability",
    effect = "read",
    capabilities = ["penguin:http", "penguin:http"]
)]
fn duplicate_capability(input: In) -> Result<Out, ToolFailure> {
    Ok(Out { y: input.x })
}

fn main() {}
