package handlers_test

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"gateway-service/internal/middlewares"
	"gateway-service/internal/routes"
	pb "vartrack/libs/gen/vartrack/v1/services"
)

// A repository's hook is one of many on the same platform, and a busy organization's pushes all arrive from the
// same address: the limit that protects the gateway from a sender that cannot sign must not slow one that can.

func limitedPushes(t *testing.T) func(ip, secret string, n int) int {
	t.Helper()
	orch := &pusher{queued: []*pb.QueuedSync{{Rule: "mongo", TaskId: "t-1"}}}
	routed := routes.WebhookRoutes(twoGitHubs("public-secret", ""), orch,
		middlewares.NewCircuitBreaker(middlewares.DefaultCircuitBreakerConfig()), nil, true)
	h := middlewares.NewRateLimiter(middlewares.DefaultRateLimiterConfig()).Middleware(
		http.StripPrefix("/webhooks", routed))

	var delivery int
	// the status of the last of n deliveries from ip, signed with secret
	return func(ip, secret string, n int) int {
		var last int
		for range n {
			delivery++
			req := httptest.NewRequest(http.MethodPost, "/webhooks/platform/github-public", strings.NewReader(push))
			req.RemoteAddr = ip + ":4000"
			req.Header.Set("Content-Type", "application/json")
			req.Header.Set("X-GitHub-Event", "push")
			req.Header.Set("X-GitHub-Delivery", fmt.Sprintf("d-%d", delivery))
			req.Header.Set("X-Hub-Signature-256", sign(secret, push))
			rec := httptest.NewRecorder()
			h.ServeHTTP(rec, req)
			last = rec.Code
		}
		return last
	}
}

func TestTwoHundredVerifiedDeliveriesASecondFromOneAddressAreAllAccepted(t *testing.T) {
	send := limitedPushes(t)
	for i := range 200 {
		if status := send("203.0.113.7", "public-secret", 1); status != http.StatusAccepted {
			t.Fatalf("verified delivery %d answered %d, want 202", i, status)
		}
	}
}

func TestFiftyBadSignaturesASecondFromOneAddressAreBlocked(t *testing.T) {
	send := limitedPushes(t)
	for range 50 {
		send("198.51.100.9", "not-the-secret", 1)
	}
	// Past the burst the sender is blocked: even a delivery that would verify is refused.
	if status := send("198.51.100.9", "public-secret", 1); status != http.StatusTooManyRequests {
		t.Fatalf("a blocked sender's delivery answered %d, want 429", status)
	}
}

func TestADeliveryThatVerifiesFromAnotherAddressIsNotBlockedByThem(t *testing.T) {
	send := limitedPushes(t)
	for range 50 {
		send("198.51.100.9", "not-the-secret", 1)
	}
	if status := send("203.0.113.7", "public-secret", 1); status != http.StatusAccepted {
		t.Fatalf("a verified delivery from another address answered %d, want 202", status)
	}
}

func TestAReplayCountsAsAFailure(t *testing.T) {
	// the same delivery id, sent again and again, is refused as a replay each time and counted against its sender
	orch := &pusher{queued: []*pb.QueuedSync{{Rule: "mongo", TaskId: "t-1"}}}
	routed := routes.WebhookRoutes(twoGitHubs("public-secret", ""), orch,
		middlewares.NewCircuitBreaker(middlewares.DefaultCircuitBreakerConfig()), nil, true)
	h := middlewares.NewRateLimiter(middlewares.DefaultRateLimiterConfig()).Middleware(
		http.StripPrefix("/webhooks", routed))

	post := func() int {
		req := httptest.NewRequest(http.MethodPost, "/webhooks/platform/github-public", strings.NewReader(push))
		req.RemoteAddr = "192.0.2.5:4000"
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("X-GitHub-Event", "push")
		req.Header.Set("X-GitHub-Delivery", "same-delivery")
		req.Header.Set("X-Hub-Signature-256", sign("public-secret", push))
		rec := httptest.NewRecorder()
		h.ServeHTTP(rec, req)
		return rec.Code
	}
	if first := post(); first != http.StatusAccepted {
		t.Fatalf("first delivery answered %d, want 202", first)
	}
	var last int
	for range 60 {
		last = post()
	}
	if last != http.StatusTooManyRequests {
		t.Fatalf("after 60 replays the sender answers %d, want 429", last)
	}
}
