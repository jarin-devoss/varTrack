package monitoring

import (
	"context"
	"errors"
	"strings"
	"testing"
	"unicode/utf8"

	sdktrace "go.opentelemetry.io/otel/sdk/trace"
	"go.opentelemetry.io/otel/sdk/trace/tracetest"
)

// recording makes spans go to an in-memory exporter, and puts the tracer back when the test ends.
func recording(t *testing.T) *tracetest.SpanRecorder {
	t.Helper()
	recorder := tracetest.NewSpanRecorder()
	provider := sdktrace.NewTracerProvider(sdktrace.WithSpanProcessor(recorder))
	before := globalTracer
	globalTracer = provider.Tracer("test")
	t.Cleanup(func() { globalTracer = before })
	return recorder
}

func TestCleanText(t *testing.T) {
	if got := cleanText("webhook.push"); got != "webhook.push" {
		t.Errorf("a clean text must not change, got %q", got)
	}
	if got := cleanText("a\xffb\xc3"); !utf8.ValidString(got) || !strings.HasPrefix(got, "a") {
		t.Errorf("invalid UTF-8 must be replaced, got %q", got)
	}
	long := strings.Repeat("é", 400) // two bytes each
	got := cleanText(long)
	if len(got) > maxAttrBytes || !utf8.ValidString(got) {
		t.Errorf("a long text must be cut on a character boundary, got %d bytes, valid=%v", len(got), utf8.ValidString(got))
	}
}

func TestASpanAttributeAndStatusAreValidUTF8(t *testing.T) {
	recorder := recording(t)
	_, span := Start(context.Background(), "test.invalid")
	span.SetAttr("header", "bad\xff\xfevalue")
	span.SetAttr("long", strings.Repeat("x", 1000))
	span.End(errors.New("failed: \xc3"))

	ended := recorder.Ended()
	if len(ended) != 1 {
		t.Fatalf("want one span, got %d", len(ended))
	}
	for _, kv := range ended[0].Attributes() {
		if v := kv.Value.AsString(); !utf8.ValidString(v) || len(v) > maxAttrBytes {
			t.Errorf("attribute %s = %q is not valid, short text", kv.Key, v)
		}
	}
	if d := ended[0].Status().Description; !utf8.ValidString(d) {
		t.Errorf("status %q is not valid UTF-8", d)
	}
	for _, event := range ended[0].Events() {
		for _, kv := range event.Attributes {
			if v := kv.Value.Emit(); !utf8.ValidString(v) {
				t.Errorf("event attribute %s = %q is not valid UTF-8", kv.Key, v)
			}
		}
	}
}
