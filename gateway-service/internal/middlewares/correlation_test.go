package middlewares_test

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"gateway-service/internal/middlewares"
)

func TestCorrelationID_GeneratedWhenAbsent(t *testing.T) {
	handler := middlewares.CorrelationID(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {}))

	rr := httptest.NewRecorder()
	req := httptest.NewRequest("GET", "/", nil)
	handler.ServeHTTP(rr, req)

	id := rr.Header().Get(middlewares.HeaderCorrelationID)
	if id == "" {
		t.Error("expected X-Correlation-ID to be generated when not provided")
	}
}

func TestCorrelationID_PreservesExistingID(t *testing.T) {
	existing := "my-upstream-trace-id-12345"
	handler := middlewares.CorrelationID(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {}))

	rr := httptest.NewRecorder()
	req := httptest.NewRequest("GET", "/", nil)
	req.Header.Set(middlewares.HeaderCorrelationID, existing)
	handler.ServeHTTP(rr, req)

	got := rr.Header().Get(middlewares.HeaderCorrelationID)
	if got != existing {
		t.Errorf("expected correlation ID %q to be preserved, got %q", existing, got)
	}
}

func TestCorrelationID_ReplacesWhatIsNotAnID(t *testing.T) {
	// A cut can split a character, and a space, a control byte or invalid UTF-8 would reach a span and the logs.
	for name, sent := range map[string]string{
		"too long":       strings.Repeat("a", 129),
		"a space":        "my id",
		"invalid UTF-8":  "id-\xff\xfe",
		"a multibyte id": strings.Repeat("é", 64),
		"a newline":      "id\r\nx",
	} {
		t.Run(name, func(t *testing.T) {
			handler := middlewares.CorrelationID(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {}))
			rr := httptest.NewRecorder()
			req := httptest.NewRequest("GET", "/", nil)
			req.Header.Set(middlewares.HeaderCorrelationID, sent)
			handler.ServeHTTP(rr, req)

			got := rr.Header().Get(middlewares.HeaderCorrelationID)
			if got == sent || len(got) != 36 {
				t.Errorf("expected a new UUID instead of %q, got %q", sent, got)
			}
		})
	}
}

func TestCorrelationID_ExactlyMaxLength_IsKept(t *testing.T) {
	// Exactly 128 chars is still an id.
	id128 := strings.Repeat("b", 128)
	handler := middlewares.CorrelationID(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {}))

	rr := httptest.NewRecorder()
	req := httptest.NewRequest("GET", "/", nil)
	req.Header.Set(middlewares.HeaderCorrelationID, id128)
	handler.ServeHTTP(rr, req)

	got := rr.Header().Get(middlewares.HeaderCorrelationID)
	if got != id128 {
		t.Errorf("128-char ID should not be truncated, got len=%d", len(got))
	}
}

func TestCorrelationID_StoredInContext(t *testing.T) {
	expected := "trace-abc-123"
	var contextID string

	handler := middlewares.CorrelationID(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		contextID = middlewares.GetCorrelationID(r.Context())
	}))

	rr := httptest.NewRecorder()
	req := httptest.NewRequest("GET", "/", nil)
	req.Header.Set(middlewares.HeaderCorrelationID, expected)
	handler.ServeHTTP(rr, req)

	if contextID != expected {
		t.Errorf("expected context ID %q, got %q", expected, contextID)
	}
}

func TestGetCorrelationID_MissingContext(t *testing.T) {
	req := httptest.NewRequest("GET", "/", nil)
	id := middlewares.GetCorrelationID(req.Context())
	if id != "" {
		t.Errorf("expected empty string for missing correlation ID, got %q", id)
	}
}
