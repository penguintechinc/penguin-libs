//! Proc macros for `rust-dataplane-tools-sdk`. Use them through that crate.

#[path = "../../rust-dataplane-tools-sdk/src/validation.rs"]
mod validation;

use std::collections::HashSet;

use proc_macro::TokenStream;
use quote::{format_ident, quote};
use syn::{
    parse_macro_input, Expr, ExprArray, ExprLit, FnArg, GenericArgument, ItemFn, Lit, LitStr,
    PathArguments, ReturnType, Type,
};

use validation::{
    valid_capability, valid_description, valid_name, valid_version, MAX_CAPABILITIES,
};

#[derive(Default)]
struct ToolArgs {
    name: Option<LitStr>,
    version: Option<LitStr>,
    description: Option<LitStr>,
    effect: Option<LitStr>,
    capabilities: Option<Vec<LitStr>>,
}

/// Declares a function as a `penguin:tools` tool.
///
/// The function must be a non-async, non-generic function taking exactly one
/// typed argument and returning `Result<Out, ToolFailure>`. Both `In` and `Out`
/// must implement `schemars::JsonSchema`. The macro leaves the function
/// untouched and adds `<fn_name>_descriptor()`, which builds the validated
/// `ToolDescriptor`.
///
/// Attributes: `name`, `version`, `description`, `effect`
/// (`"read" | "write" | "destructive"`) are required; `capabilities` is an
/// optional array of namespaced ids such as `"penguin:http"`.
#[proc_macro_attribute]
pub fn tool(attr: TokenStream, item: TokenStream) -> TokenStream {
    let mut args = ToolArgs::default();
    let parser = syn::meta::parser(|meta| {
        if meta.path.is_ident("name") {
            if args.name.is_some() {
                return Err(meta.error("duplicate `name` attribute in #[tool]"));
            }
            args.name = Some(meta.value()?.parse()?);
        } else if meta.path.is_ident("version") {
            if args.version.is_some() {
                return Err(meta.error("duplicate `version` attribute in #[tool]"));
            }
            args.version = Some(meta.value()?.parse()?);
        } else if meta.path.is_ident("description") {
            if args.description.is_some() {
                return Err(meta.error("duplicate `description` attribute in #[tool]"));
            }
            args.description = Some(meta.value()?.parse()?);
        } else if meta.path.is_ident("effect") {
            if args.effect.is_some() {
                return Err(meta.error("duplicate `effect` attribute in #[tool]"));
            }
            args.effect = Some(meta.value()?.parse()?);
        } else if meta.path.is_ident("capabilities") {
            if args.capabilities.is_some() {
                return Err(meta.error("duplicate `capabilities` attribute in #[tool]"));
            }
            let array: ExprArray = meta.value()?.parse()?;
            let mut caps = Vec::with_capacity(array.elems.len());
            for element in array.elems {
                match element {
                    Expr::Lit(ExprLit {
                        lit: Lit::Str(s), ..
                    }) => caps.push(s),
                    other => {
                        return Err(syn::Error::new_spanned(
                            other,
                            "each capability must be a string literal",
                        ))
                    }
                }
            }
            args.capabilities = Some(caps);
        } else {
            return Err(meta.error(
                "unsupported #[tool] attribute; expected name, version, description, effect, capabilities",
            ));
        }
        Ok(())
    });
    parse_macro_input!(attr with parser);
    let function = parse_macro_input!(item as ItemFn);

    match expand(args, function) {
        Ok(tokens) => tokens.into(),
        Err(err) => err.to_compile_error().into(),
    }
}

fn expand(args: ToolArgs, function: ItemFn) -> syn::Result<proc_macro2::TokenStream> {
    if let Some(asyncness) = function.sig.asyncness {
        return Err(syn::Error::new_spanned(
            asyncness,
            "#[tool] functions cannot be async",
        ));
    }
    if !function.sig.generics.params.is_empty() || function.sig.generics.where_clause.is_some() {
        return Err(syn::Error::new_spanned(
            &function.sig.generics,
            "#[tool] functions cannot be generic",
        ));
    }

    let span = function.sig.ident.span();
    let missing =
        |what: &str| syn::Error::new(span, format!("#[tool] requires `{what} = \"...\"`"));
    let name = args.name.ok_or_else(|| missing("name"))?;
    if !valid_name(&name.value()) {
        return Err(syn::Error::new_spanned(
            &name,
            "invalid tool name: must match [a-z][a-z0-9_.-]{0,63}",
        ));
    }
    let version = args.version.ok_or_else(|| missing("version"))?;
    if !valid_version(&version.value()) {
        return Err(syn::Error::new_spanned(
            &version,
            "invalid tool version: must be major.minor.patch",
        ));
    }
    let description = args.description.ok_or_else(|| missing("description"))?;
    if !valid_description(&description.value()) {
        return Err(syn::Error::new_spanned(
            &description,
            "description must be 1..=1024 bytes",
        ));
    }
    let effect_lit = args.effect.ok_or_else(|| missing("effect"))?;

    let capabilities = args.capabilities.unwrap_or_default();
    if capabilities.len() > MAX_CAPABILITIES {
        return Err(syn::Error::new(
            span,
            format!("too many capabilities; maximum is {MAX_CAPABILITIES}"),
        ));
    }
    let mut seen_caps = HashSet::with_capacity(capabilities.len());
    for cap in &capabilities {
        let val = cap.value();
        if !valid_capability(&val) {
            return Err(syn::Error::new_spanned(
                cap,
                "invalid capability id: must be a namespaced ns:name",
            ));
        }
        if !seen_caps.insert(val) {
            return Err(syn::Error::new_spanned(cap, "duplicate capability id"));
        }
    }

    let effect = match effect_lit.value().as_str() {
        "read" => quote!(::rust_dataplane_tools_sdk::Effect::Read),
        "write" => quote!(::rust_dataplane_tools_sdk::Effect::Write),
        "destructive" => quote!(::rust_dataplane_tools_sdk::Effect::Destructive),
        _ => {
            return Err(syn::Error::new_spanned(
                effect_lit,
                "effect must be \"read\", \"write\", or \"destructive\"",
            ))
        }
    };

    let input_ty = single_input_type(&function)?;
    let output_ty = result_ok_type(&function)?;

    let vis = &function.vis;
    let descriptor_fn = format_ident!("{}_descriptor", function.sig.ident);
    let doc = format!(
        "Builds the validated descriptor for `{}`.",
        function.sig.ident
    );
    let caps = &capabilities;

    Ok(quote! {
        #function

        #[doc = #doc]
        #[allow(dead_code)]
        #vis fn #descriptor_fn() -> ::core::result::Result<
            ::rust_dataplane_tools_sdk::ToolDescriptor,
            ::rust_dataplane_tools_sdk::DescriptorError,
        > {
            ::rust_dataplane_tools_sdk::ToolDescriptor::new(
                #name,
                #version,
                #description,
                ::rust_dataplane_tools_sdk::schema_json::<#input_ty>()?,
                ::rust_dataplane_tools_sdk::schema_json::<#output_ty>()?,
                #effect,
                &[#(#caps),*],
            )
        }
    })
}

fn single_input_type(function: &ItemFn) -> syn::Result<Type> {
    let mut inputs = function.sig.inputs.iter();
    match (inputs.next(), inputs.next()) {
        (Some(FnArg::Typed(arg)), None) => Ok((*arg.ty).clone()),
        _ => Err(syn::Error::new_spanned(
            &function.sig.inputs,
            "a #[tool] function must take exactly one typed argument",
        )),
    }
}

fn result_ok_type(function: &ItemFn) -> syn::Result<Type> {
    let bad = |tokens: &dyn quote::ToTokens| {
        syn::Error::new_spanned(
            tokens,
            "a #[tool] function must return Result<Out, ToolFailure>",
        )
    };
    let ReturnType::Type(_, ty) = &function.sig.output else {
        return Err(bad(&function.sig));
    };
    let Type::Path(path) = ty.as_ref() else {
        return Err(bad(ty));
    };
    let Some(last) = path.path.segments.last() else {
        return Err(bad(ty));
    };
    if last.ident != "Result" {
        return Err(bad(ty));
    }
    let PathArguments::AngleBracketed(generic) = &last.arguments else {
        return Err(bad(ty));
    };
    let mut iter = generic.args.iter();
    let (Some(GenericArgument::Type(ok)), Some(GenericArgument::Type(err_ty)), None) =
        (iter.next(), iter.next(), iter.next())
    else {
        return Err(bad(ty));
    };
    let Type::Path(err_path) = err_ty else {
        return Err(bad(err_ty));
    };
    let Some(err_last) = err_path.path.segments.last() else {
        return Err(bad(err_ty));
    };
    if err_last.ident != "ToolFailure" || !err_last.arguments.is_empty() {
        return Err(bad(err_ty));
    }
    Ok(ok.clone())
}
