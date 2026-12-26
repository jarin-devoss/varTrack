package authz_test

import (
	"bytes"
	"context"
	"log/slog"
	"net"
	"strings"
	"testing"
	"time"

	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/status"
	"google.golang.org/grpc/test/bufconn"

	"gateway-service/internal/authz"
	pb "vartrack/libs/gen/vartrack/v1/services"
	"vartrack/libs/grants"
)

const authzSecret = "an-authz-secret-of-at-least-32-chars"

// serve runs the Authz service of w over an in-memory connection, behind the
// grant check, and returns a client for it.
func serve(t *testing.T, w *world, secret string) pb.AuthzClient {
	t.Helper()
	lis := bufconn.Listen(1 << 20)
	srv := authz.NewServer(w.engine, secret)
	gs := grpc.NewServer(srv.ServerOption())
	srv.Register(gs)
	go func() { _ = gs.Serve(lis) }()
	t.Cleanup(gs.Stop)
	conn, err := grpc.NewClient("passthrough:///bufnet",
		grpc.WithContextDialer(func(context.Context, string) (net.Conn, error) { return lis.Dial() }),
		grpc.WithTransportCredentials(insecure.NewCredentials()))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { conn.Close() })
	return pb.NewAuthzClient(conn)
}

func signed(t *testing.T, audience, secret string) context.Context {
	t.Helper()
	m, err := grants.NewMinter(secret, 0)
	if err != nil {
		t.Fatal(err)
	}
	token, err := m.Mint(grants.Claims{Audience: audience, Subject: "orchestrator"})
	if err != nil {
		t.Fatal(err)
	}
	return grants.WithBearer(context.Background(), token)
}

func TestTheServiceAnswersOnlyToASignedGrant(t *testing.T) {
	client := serve(t, newWorld(t, ""), authzSecret)
	req := &pb.IdentifyRequest{Identity: &pb.Identity{Platform: "gitea", Token: "wes"}}

	if _, err := client.Identify(context.Background(), req); status.Code(err) != codes.Unauthenticated {
		t.Errorf("no grant: %v", err)
	}
	if _, err := client.Identify(signed(t, grants.AudienceSync, authzSecret), req); status.Code(err) != codes.Unauthenticated {
		t.Errorf("a grant for another audience: %v", err)
	}
	if _, err := client.Identify(signed(t, grants.AudienceAuthz, "another-secret-another-secret-0000"), req); status.Code(err) != codes.Unauthenticated {
		t.Errorf("a grant signed with another key: %v", err)
	}
	who, err := client.Identify(signed(t, grants.AudienceAuthz, authzSecret), req)
	if err != nil || who.GetLogin() != "wes" || who.GetPlatform() != "gitea" || who.GetAdmin() {
		t.Errorf("a good grant: %+v, %v", who, err)
	}
}

func TestTheServiceAnswersLikeTheEngine(t *testing.T) {
	client := serve(t, newWorld(t, ""), authzSecret)
	ctx := signed(t, grants.AudienceAuthz, authzSecret)
	facts := &pb.RuleFacts{
		Platform: "gitea", Name: "tenant-redis", Repositories: []string{"acme/configs"},
		BranchMap: map[string]string{"main": "production", "develop": "staging"},
	}
	id := func(token string) []*pb.Identity { return []*pb.Identity{{Platform: "gitea", Token: token}} }

	d, err := client.Decide(ctx, &pb.DecideRequest{Identities: id("wes"), Action: "sync", Rule: facts, Env: "production", Via: "ui"})
	if err != nil || d.GetAllowed() || d.GetDeniedBy() != "git" || d.GetBranch() != "main" ||
		!strings.Contains(d.GetReason(), "may not push to main") {
		t.Errorf("a writer syncs the protected branch: %+v, %v", d, err)
	}
	d, err = client.Decide(ctx, &pb.DecideRequest{Identities: id("wes"), Action: "sync", Rule: facts, Env: "staging", Via: "ui"})
	if err != nil || !d.GetAllowed() || d.GetBranch() != "develop" || d.GetLogin() != "wes" {
		t.Errorf("a writer syncs an unprotected branch: %+v, %v", d, err)
	}

	list, err := client.ReadableRules(ctx, &pb.ReadableRulesRequest{Identities: id("rae"), Rules: []*pb.RuleFacts{facts,
		{Platform: "gitea", Name: "hidden", Repositories: []string{"acme/secret-configs"}}}})
	if err != nil || len(list.GetRules()) != 1 || list.GetRules()[0].GetIndex() != 0 ||
		list.GetRules()[0].GetPermission() != "read" || list.GetRules()[0].GetCanSync() {
		t.Errorf("ReadableRules: %+v, %v", list, err)
	}

	// Errors keep their meaning across the wire.
	if _, err := client.Identify(ctx, &pb.IdentifyRequest{Identity: &pb.Identity{Platform: "gitea", Token: "mallory"}}); status.Code(err) != codes.Unauthenticated {
		t.Errorf("a rejected token: %v", err)
	}
	if _, err := client.Decide(ctx, &pb.DecideRequest{Identities: id("wes"), Action: "read", RuleName: "nowhere"}); status.Code(err) != codes.NotFound {
		t.Errorf("no such rule: %v", err)
	}
	if _, err := client.Identify(ctx, &pb.IdentifyRequest{Identity: &pb.Identity{Token: "wes"}}); status.Code(err) != codes.InvalidArgument {
		t.Errorf("no platform named, two in the bundle: %v", err)
	}
	if _, err := client.Decide(ctx, &pb.DecideRequest{Identities: id("wes"), Action: "read", RuleName: "mongo-primary"}); status.Code(err) != codes.InvalidArgument {
		t.Errorf("a datasource on two platforms, none named: %v", err)
	}
}

func TestDecideManyAnswersEachQuestionLikeDecide(t *testing.T) {
	w := newWorld(t, "")
	client := serve(t, w, authzSecret)
	ctx := signed(t, grants.AudienceAuthz, authzSecret)
	facts := &pb.RuleFacts{
		Platform: "gitea", Name: "tenant-redis", Repositories: []string{"acme/configs"},
		BranchMap: map[string]string{"main": "production", "develop": "staging"},
	}
	ids := []*pb.Identity{{Platform: "gitea", Token: "wes"}}

	got, err := client.DecideMany(ctx, &pb.DecideManyRequest{Identities: ids, Rule: facts, Via: "ui", Questions: []*pb.Question{
		{Action: "sync", Env: "production"}, {Action: "sync", Env: "staging"}, {Action: "dry_run", Env: "nowhere"}}})
	if err != nil || len(got.GetDecisions()) != 3 {
		t.Fatalf("DecideMany: %+v, %v", got, err)
	}
	for i, q := range []*pb.DecideRequest{
		{Action: "sync", Env: "production"}, {Action: "sync", Env: "staging"}, {Action: "dry_run", Env: "nowhere"}} {
		q.Identities, q.Rule, q.Via = ids, facts, "ui"
		one, err := client.Decide(ctx, q)
		if err != nil {
			t.Fatal(err)
		}
		if g := got.GetDecisions()[i]; g.GetAllowed() != one.GetAllowed() || g.GetBranch() != one.GetBranch() ||
			g.GetDeniedBy() != one.GetDeniedBy() || g.GetReason() != one.GetReason() {
			t.Errorf("question %d: many %+v, one %+v", i, g, one)
		}
	}
	if d := got.GetDecisions()[0]; d.GetAllowed() || d.GetDeniedBy() != "git" {
		t.Errorf("a writer syncs the protected branch: %+v", d)
	}
	if d := got.GetDecisions()[1]; !d.GetAllowed() || d.GetBranch() != "develop" {
		t.Errorf("a writer syncs an unprotected branch: %+v", d)
	}
	if d := got.GetDecisions()[2]; d.GetAllowed() || d.GetDeniedBy() != "rule" {
		t.Errorf("an environment nothing feeds: %+v", d)
	}
}

func TestDecideManyAsksThePlatformOnceForWhatQuestionsShare(t *testing.T) {
	w := newWorld(t, "")
	client := serve(t, w, "")
	facts := &pb.RuleFacts{Platform: "gitea", Name: "tenant-redis", Repositories: []string{"acme/configs"},
		BranchMap: map[string]string{"main": "production"}}
	one := func() int64 {
		before := w.gitea.calls.Load()
		qs := make([]*pb.Question, 0, 40)
		for i := 0; i < 40; i++ {
			qs = append(qs, &pb.Question{Action: "dry_run", Env: "production"})
		}
		if _, err := client.DecideMany(context.Background(), &pb.DecideManyRequest{
			Identities: []*pb.Identity{{Platform: "gitea", Token: "rae"}}, Rule: facts, Questions: qs}); err != nil {
			t.Fatal(err)
		}
		return w.gitea.calls.Load() - before
	}
	if first := one(); first > 6 {
		t.Errorf("40 questions took %d calls to the platform", first)
	}
	if again := one(); again != 0 {
		t.Errorf("the same 40 questions again took %d calls: the answers are remembered", again)
	}
}

func TestDecideManyRefusesTooManyQuestionsAndKeepsErrorsMeaning(t *testing.T) {
	client := serve(t, newWorld(t, ""), "")
	ctx := context.Background()
	ids := []*pb.Identity{{Platform: "gitea", Token: "wes"}}
	facts := &pb.RuleFacts{Platform: "gitea", Name: "tenant-redis", Repositories: []string{"acme/configs"}}
	if _, err := client.DecideMany(ctx, &pb.DecideManyRequest{Identities: ids, Rule: facts,
		Questions: make([]*pb.Question, 257)}); status.Code(err) != codes.InvalidArgument {
		t.Errorf("257 questions: %v", err)
	}
	if _, err := client.DecideMany(ctx, &pb.DecideManyRequest{Identities: []*pb.Identity{{Platform: "gitea", Token: "mallory"}},
		Rule: facts, Questions: []*pb.Question{{Action: "read"}}}); status.Code(err) != codes.Unauthenticated {
		t.Errorf("a rejected token: %v", err)
	}
	empty, err := client.DecideMany(ctx, &pb.DecideManyRequest{Identities: ids, Rule: facts})
	if err != nil || len(empty.GetDecisions()) != 0 {
		t.Errorf("no questions: %+v, %v", empty, err)
	}
}

func TestForgetOverTheWire(t *testing.T) {
	w := newWorld(t, "")
	client := serve(t, w, "")
	ctx := context.Background()
	ident := &pb.IdentifyRequest{Identity: &pb.Identity{Platform: "gitea", Token: "wes"}}
	for i := 0; i < 2; i++ {
		if _, err := client.Identify(ctx, ident); err != nil {
			t.Fatal(err)
		}
	}
	before := w.gitea.calls.Load()
	if before != 1 {
		t.Fatalf("calls = %d, want the second Identify answered from the cache", before)
	}
	if _, err := client.Forget(ctx, &pb.ForgetRequest{Identities: []*pb.Identity{ident.GetIdentity()}}); err != nil {
		t.Fatal(err)
	}
	if _, err := client.Identify(ctx, ident); err != nil {
		t.Fatal(err)
	}
	if w.gitea.calls.Load() != before+1 {
		t.Error("Forget did not drop the cached answer")
	}
}

func TestNoTokenIsLogged(t *testing.T) {
	var logs bytes.Buffer
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
	t.Cleanup(func() { slog.SetDefault(prev) })

	client := serve(t, newWorld(t, ""), authzSecret)
	secretToken := "ghp_super_secret_token_value"
	// Refused for want of a grant, and refused by the platform: both paths log.
	_, _ = client.Identify(context.Background(), &pb.IdentifyRequest{Identity: &pb.Identity{Platform: "gitea", Token: secretToken}})
	_, _ = client.Identify(signed(t, grants.AudienceAuthz, authzSecret), &pb.IdentifyRequest{Identity: &pb.Identity{Platform: "gitea", Token: secretToken}})
	time.Sleep(50 * time.Millisecond)
	if strings.Contains(logs.String(), secretToken) {
		t.Errorf("a platform token reached the log:\n%s", logs.String())
	}
}
