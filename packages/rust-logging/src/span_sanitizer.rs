//! A [`SpanProcessor`] wrapper that sanitizes span and span-event
//! attributes with the same rules as [`crate::sanitize`] *before* the
//! wrapped (exporting) processor ever sees them.
//!
//! `tracing-opentelemetry` copies every `tracing` span/event field into OTel
//! attributes with no sanitization hook, so without this wrapper secrets and
//! PII recorded on spans would reach the OTLP trace exporter even though
//! logs are redacted. Sanitization happens in `on_end`, where the final
//! attribute set (including late `Span::record` values) is complete.

use std::time::Duration;

use opentelemetry::{Array, Context, KeyValue, StringValue, Value};
use opentelemetry_sdk::error::OTelSdkResult;
use opentelemetry_sdk::trace::{Span, SpanData, SpanProcessor};
use opentelemetry_sdk::Resource;

use crate::sanitize::{is_sensitive, scrub_str, REDACTED};

/// Sanitizes one OTel attribute: sensitive keys are redacted outright,
/// string values (and string arrays) are scrubbed for emails/tokens/DSNs.
pub(crate) fn sanitize_key_value(kv: KeyValue) -> KeyValue {
    if is_sensitive(kv.key.as_str()) {
        return KeyValue::new(kv.key, REDACTED);
    }
    let value = match kv.value {
        Value::String(s) => Value::String(scrub_str(s.as_str()).into()),
        Value::Array(Array::String(items)) => {
            let scrubbed: Vec<StringValue> = items
                .into_iter()
                .map(|s| StringValue::from(scrub_str(s.as_str())))
                .collect();
            Value::Array(Array::String(scrubbed))
        }
        other => other,
    };
    KeyValue::new(kv.key, value)
}

fn sanitize_all(attrs: Vec<KeyValue>) -> Vec<KeyValue> {
    attrs.into_iter().map(sanitize_key_value).collect()
}

/// Wraps any [`SpanProcessor`] (typically the OTLP batch processor) and
/// sanitizes every span/event attribute before delegating.
#[derive(Debug)]
pub struct SanitizingSpanProcessor<P: SpanProcessor> {
    inner: P,
}

impl<P: SpanProcessor> SanitizingSpanProcessor<P> {
    /// Wraps `inner`.
    pub fn new(inner: P) -> Self {
        Self { inner }
    }
}

impl<P: SpanProcessor> SpanProcessor for SanitizingSpanProcessor<P> {
    fn on_start(&self, span: &mut Span, cx: &Context) {
        // Attributes set at start are re-checked in on_end, where the full
        // set is visible; nothing to rewrite here.
        self.inner.on_start(span, cx);
    }

    fn on_end(&self, mut span: SpanData) {
        span.attributes = sanitize_all(std::mem::take(&mut span.attributes));
        for event in &mut span.events.events {
            event.attributes = sanitize_all(std::mem::take(&mut event.attributes));
        }
        self.inner.on_end(span);
    }

    fn force_flush(&self) -> OTelSdkResult {
        self.inner.force_flush()
    }

    fn shutdown_with_timeout(&self, timeout: Duration) -> OTelSdkResult {
        self.inner.shutdown_with_timeout(timeout)
    }

    fn set_resource(&mut self, resource: &Resource) {
        self.inner.set_resource(resource);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use opentelemetry::trace::{Span as _, Tracer as _, TracerProvider as _};
    use opentelemetry_sdk::trace::{InMemorySpanExporter, SdkTracerProvider, SimpleSpanProcessor};

    #[test]
    fn sanitize_key_value_redacts_keys_and_scrubs_strings() {
        let k = sanitize_key_value(KeyValue::new("api_key", "abc"));
        assert_eq!(k.value.as_str(), REDACTED);
        let k = sanitize_key_value(KeyValue::new("note", "mail a@b.co"));
        assert_eq!(k.value.as_str(), "mail [email]@b.co");
        let k = sanitize_key_value(KeyValue::new("count", 3_i64));
        assert_eq!(k.value, Value::I64(3));
    }

    #[test]
    fn sanitize_key_value_scrubs_string_arrays() {
        let kv = KeyValue::new(
            "emails",
            Value::Array(Array::String(vec!["a@b.co".into(), "plain".into()])),
        );
        let out = sanitize_key_value(kv);
        assert_eq!(
            out.value,
            Value::Array(Array::String(vec!["[email]@b.co".into(), "plain".into()]))
        );
    }

    #[test]
    fn exported_span_and_event_attributes_never_carry_secrets() {
        let exporter = InMemorySpanExporter::default();
        let inner = SimpleSpanProcessor::new(exporter.clone());
        let provider = SdkTracerProvider::builder()
            .with_span_processor(SanitizingSpanProcessor::new(inner))
            .build();
        let tracer = provider.tracer("span-sanitizer-test");
        let mut span = tracer.start("op");
        span.set_attribute(KeyValue::new("password", "hunter2"));
        span.set_attribute(KeyValue::new("user", "bob@example.com"));
        span.add_event(
            "evt",
            vec![
                KeyValue::new("token", "sekrit"),
                KeyValue::new("dsn", "postgres://u:pw@h/db"),
                KeyValue::new("msg", "Bearer abc.def"),
            ],
        );
        span.end();

        let spans = exporter
            .get_finished_spans()
            .expect("in-memory exporter never fails");
        assert_eq!(spans.len(), 1);
        let rendered = format!("{:?}", spans[0]);
        for leaked in ["hunter2", "bob@", "sekrit", "u:pw@", "abc.def"] {
            assert!(!rendered.contains(leaked), "{leaked} leaked: {rendered}");
        }
        assert!(rendered.contains("[email]@example.com"));
    }
}
