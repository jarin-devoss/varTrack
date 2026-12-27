package handlers_test

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"gateway-service/internal/middlewares"
	"gateway-service/internal/models"
	"gateway-service/internal/routes"
	pbm "vartrack/libs/gen/vartrack/v1/models"
	pb "vartrack/libs/gen/vartrack/v1/services"
)

// pusher is the orchestrator: it keeps the pushes it was sent and answers with the syncs it is told to.
type pusher struct {
	pb.OrchestratorClient
	got    []*pb.ProcessPushRequest
	queued []*pb.QueuedSync
	err    error // what the call fails with
}

func (p *pusher) ProcessPush(_ context.Context, in *pb.ProcessPushRequest, _ ...grpc.CallOption) (*pb.ProcessPushResponse, error) {
	p.got = append(p.got, in)
	if p.err != nil {
		return nil, p.err
	}
	msg := "accepted"
	if len(p.queued) == 0 {
		msg = "no rule reads acme/configs"
	}
	return &pb.ProcessPushResponse{Queued: p.queued, Message: msg}, nil
}

func postPush(t *testing.T, bundle *models.Bundle, orch pb.OrchestratorClient, production bool, platform string, headers map[string]string) (int, map[string]interface{}) {
	t.Helper()
	h := routes.WebhookRoutes(bundle, orch, middlewares.NewCircuitBreaker(middlewares.DefaultCircuitBreakerConfig()), nil, production)
	srv := httptest.NewServer(http.StripPrefix("/webhooks", h))
	defer srv.Close()

	req, _ := http.NewRequest(http.MethodPost, srv.URL+"/webhooks/platform/"+platform, strings.NewReader(push))
	req.Header.Set("Content-Type", "application/json")
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var body map[string]interface{}
	_ = json.NewDecoder(resp.Body).Decode(&body)
	return resp.StatusCode, body
}

func TestAPushNamesThePlatformAndNoRule(t *testing.T) {
	orch := &pusher{queued: []*pb.QueuedSync{
		{Rule: "mongo", TenantId: "acme", TaskId: "t-1"},
		{Rule: "redis", TenantId: "acme", TaskId: "t-2"},
	}}
	bundle := bundleWith(rule("github", "mongo"), rule("github", "redis"))

	status, body := postPush(t, bundle, orch, false, "github", map[string]string{"X-GitHub-Event": "push"})

	if status != http.StatusAccepted {
		t.Fatalf("status = %d, want 202 (%v)", status, body)
	}
	if len(orch.got) != 1 || orch.got[0].GetPlatform() != "github" || orch.got[0].GetRawPayload() != push {
		t.Fatalf("forwarded %v, want one push for github with the body as it came", orch.got)
	}
	queued, _ := body["queued"].([]interface{})
	if len(queued) != 2 || body["task_id"] != "t-1" {
		t.Fatalf("response %v should list both syncs and the first task id", body)
	}
}

func TestAPushNoRuleReadsIsAnsweredNotRetried(t *testing.T) {
	orch := &pusher{}
	status, body := postPush(t, bundleWith(rule("github", "mongo")), orch, false, "github", map[string]string{"X-GitHub-Event": "push"})

	if status != http.StatusOK {
		t.Fatalf("status = %d, want 200: a delivery nobody reads is not a failure (%v)", status, body)
	}
	if msg, _ := body["message"].(string); !strings.Contains(msg, "no rule reads") {
		t.Errorf("message = %q, want it to say no rule reads the repository", msg)
	}
	if q, _ := body["queued"].([]interface{}); len(q) != 0 {
		t.Errorf("queued = %v, want none", q)
	}
}

func TestAPushForAPlatformTheBundleDoesNotHaveIsNotFound(t *testing.T) {
	orch := &pusher{}
	status, body := postPush(t, bundleWith(rule("github", "mongo")), orch, false, "gitlab", map[string]string{"X-GitHub-Event": "push"})

	if status != http.StatusNotFound {
		t.Fatalf("status = %d, want 404 (%v)", status, body)
	}
	if len(orch.got) != 0 {
		t.Fatal("a push for an unknown platform reached the orchestrator")
	}
}

func TestAPushIsVerifiedWithThePlatformsSecret(t *testing.T) {
	bundle := twoGitHubs("public-secret", "enterprise-secret")
	headers := func(sig string) map[string]string {
		return map[string]string{
			"X-GitHub-Event": "push", "X-GitHub-Delivery": "d-" + sig[len(sig)-6:],
			"X-Hub-Signature-256": sig,
		}
	}

	orch := &pusher{queued: []*pb.QueuedSync{{Rule: "mongo", TaskId: "t-1"}}}
	if status, body := postPush(t, bundle, orch, true, "github-public", headers(sign("public-secret", push))); status != http.StatusAccepted {
		t.Fatalf("a push signed with the platform's secret: status = %d (%v)", status, body)
	}

	orch = &pusher{}
	if status, _ := postPush(t, bundle, orch, true, "github-public", headers(sign("enterprise-secret", push))); status != http.StatusUnauthorized {
		t.Fatalf("a push signed with another platform's secret: status = %d, want 401", status)
	}
	if len(orch.got) != 0 {
		t.Fatal("a push with the wrong signature reached the orchestrator")
	}
}

func TestPlatformsWhoseRulesNameDifferentSecretManagersAreRefused(t *testing.T) {
	r1, r2 := rule("github", "mongo"), rule("github", "redis")
	r1.SecretManager, r2.SecretManager = str("vault-a"), str("vault-b")
	bundle := models.NewBundle(&pbm.Bundle{Platforms: bundleWith().GetBundle().Platforms, Rules: []*pbm.Rule{r1, r2}})

	orch := &pusher{}
	status, _ := postPush(t, bundle, orch, false, "github", map[string]string{"X-GitHub-Event": "push"})

	if status != http.StatusInternalServerError || len(orch.got) != 0 {
		t.Fatalf("status = %d, orchestrator calls = %d: want a refusal, not a guess", status, len(orch.got))
	}
}

func TestAGiteaPushIsReadAsGiteaEvenWhenItAlsoCarriesGitHubsHeader(t *testing.T) {
	orch := &pusher{queued: []*pb.QueuedSync{{Rule: "mongo", TaskId: "t-1"}}}
	bundle := bundleWith(rule("gitea-internal", "mongo"))

	// Gitea sends GitHub's header for compatibility; the URL names the platform, so there is nothing to choose.
	status, body := postPush(t, bundle, orch, false, "gitea-internal",
		map[string]string{"X-Gitea-Event": "push", "X-GitHub-Event": "push"})

	if status != http.StatusAccepted {
		t.Fatalf("status = %d, want 202 (%v)", status, body)
	}
	if len(orch.got) != 1 || orch.got[0].GetPlatform() != "gitea-internal" {
		t.Fatalf("forwarded %v, want one push for gitea-internal", orch.got)
	}
}

func TestAPushWithoutThePlatformsEventHeaderIsRefusedAndNamesIt(t *testing.T) {
	orch := &pusher{}
	status, body := postPush(t, bundleWith(rule("github", "mongo")), orch, false, "github",
		map[string]string{"X-Gitea-Event": "push"})

	if status != http.StatusBadRequest {
		t.Fatalf("status = %d, want 400 (%v)", status, body)
	}
	if detail, _ := json.Marshal(body); !strings.Contains(string(detail), "X-GitHub-Event") {
		t.Errorf("response %s should name the header the platform sends", detail)
	}
	if len(orch.got) != 0 {
		t.Error("a push from no known sender reached the orchestrator")
	}
}

func TestAPushThatIsNotAPushOrPullRequestEventIsIgnored(t *testing.T) {
	orch := &pusher{}
	status, body := postPush(t, bundleWith(rule("github", "mongo")), orch, false, "github",
		map[string]string{"X-GitHub-Event": "ping"})

	if status != http.StatusOK || body["message"] != "event ignored" || len(orch.got) != 0 {
		t.Fatalf("status = %d, body %v, orchestrator calls %d: want 200 and the event ignored", status, body, len(orch.got))
	}
}

func TestAPlatformWithNoSecretTakesAnUnsignedDeliveryInProduction(t *testing.T) {
	orch := &pusher{queued: []*pb.QueuedSync{{Rule: "mongo", TaskId: "t-1"}}}
	status, _ := postPush(t, twoGitHubs("public-secret", ""), orch, true, "github-enterprise",
		map[string]string{"X-GitHub-Event": "push", "X-GitHub-Delivery": "d-unsigned"})
	if status != http.StatusAccepted {
		t.Fatalf("status = %d, want 202: a platform with no secret signs nothing", status)
	}
}

// An orchestrator that cannot be reached, or that cannot queue the sync (its Redis is down), is a delivery to send
// again, after a pause: 503 with Retry-After, not a 502 the sender may take for a refusal.
func TestAPushThatCannotBeQueuedIsAskedToBeSentAgain(t *testing.T) {
	orch := &pusher{err: status.Error(codes.Unavailable, "the sync queue cannot be reached")}
	h := routes.WebhookRoutes(bundleWith(rule("github", "mongo")), orch,
		middlewares.NewCircuitBreaker(middlewares.DefaultCircuitBreakerConfig()), nil, false)
	srv := httptest.NewServer(http.StripPrefix("/webhooks", h))
	defer srv.Close()

	req, _ := http.NewRequest(http.MethodPost, srv.URL+"/webhooks/platform/github", strings.NewReader(push))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-GitHub-Event", "push")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusServiceUnavailable || resp.Header.Get("Retry-After") == "" {
		t.Fatalf("status %d, Retry-After %q; want 503 with a Retry-After", resp.StatusCode, resp.Header.Get("Retry-After"))
	}
}
