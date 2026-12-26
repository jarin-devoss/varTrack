package middlewares_test

import (
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"gateway-service/internal/middlewares"
)

// noopHandler is a simple HTTP handler that responds 200 OK: a delivery that verified.
var noopHandler = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
	w.WriteHeader(http.StatusOK)
})

// failingHandler is a delivery that did not verify: it answers 401 and says so to the limiter.
var failingHandler = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
	middlewares.MarkUnverified(r.Context())
	w.WriteHeader(http.StatusUnauthorized)
})

// tightRateLimiterConfig returns a config that trips immediately under load.
func tightRateLimiterConfig() middlewares.RateLimiterConfig {
	return middlewares.RateLimiterConfig{
		Rate:                 1000, // High global rate so global doesn't interfere.
		Burst:                1000,
		PerIPRate:            1,         // Allows 1 failure/sec.
		PerIPBurst:           1,         // Burst = 1 (trip on the 2nd failure).
		MaxBackoffMultiplier: 2,         // 2-second max backoff.
		BackoffDecayInterval: time.Hour, // No decay during tests.
		IPCleanupInterval:    time.Hour, // No cleanup during tests.
	}
}

func serve(h http.Handler, ip string) *httptest.ResponseRecorder {
	rr := httptest.NewRecorder()
	req := httptest.NewRequest("POST", "/", nil)
	req.RemoteAddr = ip + ":1234"
	h.ServeHTTP(rr, req)
	return rr
}

func TestRateLimiter_AllowsUnderLimit(t *testing.T) {
	cfg := tightRateLimiterConfig()
	cfg.PerIPBurst = 10 // Higher burst to avoid tripping.
	handler := middlewares.NewRateLimiter(cfg).Middleware(failingHandler)

	if rr := serve(handler, "192.168.1.1"); rr.Code != http.StatusUnauthorized {
		t.Errorf("expected the handler's own answer under the limit, got %d", rr.Code)
	}
}

func TestRateLimiter_VerifiedDeliveriesAreNeverCountedAgainstTheirSender(t *testing.T) {
	// A per-IP limit of one failure: if verified deliveries were counted, the second would be refused.
	handler := middlewares.NewRateLimiter(tightRateLimiterConfig()).Middleware(noopHandler)

	for i := range 500 {
		if rr := serve(handler, "10.0.0.9"); rr.Code != http.StatusOK {
			t.Fatalf("verified delivery %d answered %d, want 200", i, rr.Code)
		}
	}
}

func TestRateLimiter_PerIP_FailuresExceedBurst_BlockTheSender(t *testing.T) {
	rl := middlewares.NewRateLimiter(tightRateLimiterConfig())
	handler := rl.Middleware(failingHandler)
	ok := rl.Middleware(noopHandler)

	serve(handler, "10.0.0.1") // the first failure is within the burst
	serve(handler, "10.0.0.1") // the second is over it: the sender is blocked from now on

	// Its next delivery is refused before anything is read, even one that would have verified.
	if rr := serve(ok, "10.0.0.1"); rr.Code != http.StatusTooManyRequests {
		t.Errorf("expected 429 for a blocked sender, got %d", rr.Code)
	}
}

func TestRateLimiter_RetryAfterHeader_SetOnBlock(t *testing.T) {
	rl := middlewares.NewRateLimiter(tightRateLimiterConfig())
	handler := rl.Middleware(failingHandler)

	for range 3 {
		if rr := serve(handler, "10.0.1.1"); rr.Code == http.StatusTooManyRequests {
			if rr.Header().Get("Retry-After") == "" {
				t.Error("expected Retry-After header on 429")
			}
			return
		}
	}
	t.Error("never got 429 response")
}

func TestRateLimiter_RateLimitHeaders_Present(t *testing.T) {
	cfg := tightRateLimiterConfig()
	cfg.PerIPBurst = 100
	rl := middlewares.NewRateLimiter(cfg)
	handler := rl.Middleware(noopHandler)

	rr := httptest.NewRecorder()
	req := httptest.NewRequest("GET", "/", nil)
	req.RemoteAddr = "172.16.0.1:9999"
	handler.ServeHTTP(rr, req)

	if rr.Header().Get("X-RateLimit-Limit") == "" {
		t.Error("expected X-RateLimit-Limit header")
	}
	if rr.Header().Get("X-RateLimit-Remaining") == "" {
		t.Error("expected X-RateLimit-Remaining header")
	}
	if rr.Header().Get("X-RateLimit-Scope") == "" {
		t.Error("expected X-RateLimit-Scope header")
	}
}

func TestRateLimiter_DifferentIPs_IndependentLimits(t *testing.T) {
	rl := middlewares.NewRateLimiter(tightRateLimiterConfig())
	handler := rl.Middleware(failingHandler)

	// Exhaust IP1's budget.
	for range 3 {
		rr := httptest.NewRecorder()
		req := httptest.NewRequest("GET", "/", nil)
		req.RemoteAddr = "10.10.10.1:1111"
		handler.ServeHTTP(rr, req)
	}

	// IP2 should be unaffected.
	rr := serve(rl.Middleware(noopHandler), "10.10.10.2")

	if rr.Code != http.StatusOK {
		t.Errorf("expected IP2 to be unaffected by IP1 violations, got %d", rr.Code)
	}
}

func TestRateLimiter_GlobalLimit_CountsVerifiedDeliveriesToo(t *testing.T) {
	cfg := middlewares.RateLimiterConfig{
		Rate:                 1,    // 1 token/sec global.
		Burst:                1,    // Trip on 2nd request.
		PerIPRate:            1000, // No per-IP limit.
		PerIPBurst:           1000,
		MaxBackoffMultiplier: 2,
		BackoffDecayInterval: time.Hour,
		IPCleanupInterval:    time.Hour,
	}
	rl := middlewares.NewRateLimiter(cfg)
	handler := rl.Middleware(noopHandler)

	// Different IPs, every delivery verified: only the global bucket can refuse them.
	for i := range 5 {
		rr := httptest.NewRecorder()
		req := httptest.NewRequest("GET", "/", nil)
		req.RemoteAddr = "1.2.3." + string(rune('1'+i)) + ":1234"
		handler.ServeHTTP(rr, req)
		if rr.Code == http.StatusTooManyRequests {
			return // Global limit worked.
		}
	}
	t.Error("expected global rate limit to trigger 429")
}

func TestRateLimiter_ViolationsCappedAt63(t *testing.T) {
	// This test verifies the integer overflow fix: violations are capped at 63
	// so math.Pow(2,63) stays within float64 range and the multiplier cap applies.
	rl := middlewares.NewRateLimiter(tightRateLimiterConfig())
	handler := rl.Middleware(failingHandler)

	ip := "192.168.99.1:4321"
	// Make 100 requests to accumulate violations well beyond 63.
	for range 100 {
		rr := httptest.NewRecorder()
		req := httptest.NewRequest("GET", "/", nil)
		req.RemoteAddr = ip
		handler.ServeHTTP(rr, req)
	}

	// The server should still be responding (not crashed due to overflow).
	rr := httptest.NewRecorder()
	req := httptest.NewRequest("GET", "/", nil)
	req.RemoteAddr = ip
	handler.ServeHTTP(rr, req)

	// Either the handler's 401 (if un-blocked) or 429 — the important thing is no panic/crash.
	if rr.Code != http.StatusUnauthorized && rr.Code != http.StatusTooManyRequests {
		t.Errorf("unexpected status %d after many violations", rr.Code)
	}
}

func TestDefaultRateLimiterConfig_Sane(t *testing.T) {
	cfg := middlewares.DefaultRateLimiterConfig()
	if cfg.Rate <= 0 {
		t.Error("Rate must be positive")
	}
	if cfg.Burst <= 0 {
		t.Error("Burst must be positive")
	}
	if cfg.MaxBackoffMultiplier <= 0 {
		t.Error("MaxBackoffMultiplier must be positive")
	}
}
