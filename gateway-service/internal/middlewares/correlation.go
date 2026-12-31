package middlewares

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"log/slog"
	"net/http"
	"regexp"

	"github.com/google/uuid"
)

const (
	// HeaderCorrelationID is used for distributed tracing across services.
	HeaderCorrelationID = "X-Correlation-ID"

	// correlationIDKey is the context key for the correlation ID.
	correlationIDKey contextKey = "correlationID"
)

// validCorrelationID is what an id may look like: the characters of a UUID, a trace id or a request id from a proxy.
// Anything else (a space, a control byte, text that is not UTF-8) is not an id, and it ends up in a span and in logs.
var validCorrelationID = regexp.MustCompile(`^[A-Za-z0-9._:-]{1,128}$`)

// CorrelationID ensures every request has a correlation ID for distributed
// tracing. An existing ID from an upstream caller is preserved when it is 1 to 128 characters of letters, digits and
// . _ : -; any other value is replaced by a new ID, not cut (a cut can split a character). The log keeps only the
// length and a short hash of what was sent.
func CorrelationID(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		id := r.Header.Get(HeaderCorrelationID)
		if id != "" && !validCorrelationID.MatchString(id) {
			sum := sha256.Sum256([]byte(id))
			slog.Warn("correlation id replaced: not 1 to 128 characters of letters, digits and . _ : -",
				"length", len(id), "sha256", hex.EncodeToString(sum[:4]))
			id = ""
		}
		if id == "" {
			id = uuid.NewString()
		}

		ctx := context.WithValue(r.Context(), correlationIDKey, id)
		w.Header().Set(HeaderCorrelationID, id)
		next.ServeHTTP(w, r.WithContext(ctx))
	})
}

// GetCorrelationID retrieves the correlation ID from the context.
func GetCorrelationID(ctx context.Context) string {
	if id, ok := ctx.Value(correlationIDKey).(string); ok {
		return id
	}
	return ""
}
