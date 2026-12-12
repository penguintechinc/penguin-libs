//! Compile-fail UI tests for the `#[tool]` macro.

#[test]
fn tool_macro_compile_fail() {
    let t = trybuild::TestCases::new();
    t.compile_fail("tests/ui/*.rs");
}
