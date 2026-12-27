package orchestratorconn

import (
	"context"
	"net"
	"sync/atomic"
	"testing"
	"time"

	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/health"
	healthpb "google.golang.org/grpc/health/grpc_health_v1"
	"google.golang.org/grpc/resolver"
	"google.golang.org/grpc/resolver/manual"
)

func TestTarget(t *testing.T) {
	for in, want := range map[string]string{
		"orchestrator-api:50051":      "dns:///orchestrator-api:50051",
		"localhost:50051":             "dns:///localhost:50051",
		"dns:///orchestrator:50051":   "dns:///orchestrator:50051",
		"passthrough:///bufnet":       "passthrough:///bufnet",
		"unix:/run/orchestrator.sock": "unix:/run/orchestrator.sock",
	} {
		if got := Target(in); got != want {
			t.Errorf("Target(%q) = %q, want %q", in, got, want)
		}
	}
}

// A server that counts the calls it answers.
type counted struct {
	*health.Server
	calls atomic.Int64
}

func (c *counted) Check(ctx context.Context, r *healthpb.HealthCheckRequest) (*healthpb.HealthCheckResponse, error) {
	c.calls.Add(1)
	return c.Server.Check(ctx, r)
}

func serve(t *testing.T) (*grpc.Server, *counted, string) {
	t.Helper()
	lis, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	svc := &counted{Server: health.NewServer()}
	srv := grpc.NewServer()
	healthpb.RegisterHealthServer(srv, svc)
	go func() { _ = srv.Serve(lis) }()
	t.Cleanup(srv.Stop)
	return srv, svc, lis.Addr().String()
}

// Two orchestrators behind one name: the calls go to both, and when one is stopped none of them fails.
func TestACallDoesNotFailBecauseOneOrchestratorIsDown(t *testing.T) {
	first, firstCalls, firstAddr := serve(t)
	_, secondCalls, secondAddr := serve(t)

	names := manual.NewBuilderWithScheme("vt")
	names.InitialState(resolver.State{Addresses: []resolver.Address{{Addr: firstAddr}, {Addr: secondAddr}}})
	conn, err := grpc.NewClient("vt:///orchestrator", grpc.WithResolvers(names),
		grpc.WithTransportCredentials(insecure.NewCredentials()), grpc.WithDefaultServiceConfig(ServiceConfig))
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	client := healthpb.NewHealthClient(conn)

	call := func() error {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		_, err := client.Check(ctx, &healthpb.HealthCheckRequest{})
		return err
	}

	// Both are up: the calls are spread over them.
	for i := 0; i < 20; i++ {
		if err := call(); err != nil {
			t.Fatalf("call %d with both up: %v", i, err)
		}
	}
	if firstCalls.calls.Load() == 0 || secondCalls.calls.Load() == 0 {
		t.Fatalf("calls went to one server only: %d and %d", firstCalls.calls.Load(), secondCalls.calls.Load())
	}

	// One dies. The calls that find it gone are made again on the other.
	first.Stop()
	failed := 0
	for i := 0; i < 100; i++ {
		if err := call(); err != nil {
			failed++
			t.Logf("call %d: %v", i, err)
		}
	}
	if failed != 0 {
		t.Fatalf("%d of 100 calls failed with one orchestrator down", failed)
	}
}

// Every orchestrator down is still an error: the retries end, and the caller (the circuit breaker) sees it.
func TestEveryOrchestratorDownStillFails(t *testing.T) {
	srv, _, addr := serve(t)
	srv.Stop()
	names := manual.NewBuilderWithScheme("vt")
	names.InitialState(resolver.State{Addresses: []resolver.Address{{Addr: addr}}})
	conn, err := grpc.NewClient("vt:///orchestrator", grpc.WithResolvers(names),
		grpc.WithTransportCredentials(insecure.NewCredentials()), grpc.WithDefaultServiceConfig(ServiceConfig))
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	if _, err := healthpb.NewHealthClient(conn).Check(ctx, &healthpb.HealthCheckRequest{}); err == nil {
		t.Fatal("a call with no orchestrator up succeeded")
	}
}
