package main

import (
	"context"
	"fmt"
	"log"
	"log/slog"
	"os"
	"os/signal"
	"runtime/debug"
	"syscall"
	"time"

	"gateway-service/internal"
	"gateway-service/internal/auth"
	"gateway-service/internal/authz"
	"gateway-service/internal/config"
	"gateway-service/internal/grantclient"
	"gateway-service/internal/secrets"

	pb "vartrack/libs/gen/vartrack/v1/services"
	"vartrack/libs/grants"
	"vartrack/libs/orchestratorconn"

	mon "gateway-service/internal/monitoring"

	"go.opentelemetry.io/contrib/instrumentation/google.golang.org/grpc/otelgrpc"
	"google.golang.org/grpc"
	"google.golang.org/grpc/connectivity"
	"google.golang.org/grpc/keepalive"
)

// Injected via -ldflags at build time.
var (
	version = "dev"
	commit  = "unknown"
)

func main() {
	defer func() {
		if r := recover(); r != nil {
			slog.Error("fatal panic in main",
				"panic", fmt.Sprint(r),
				"stack", string(debug.Stack()),
			)
			panic(r)
		}
	}()

	if err := run(); err != nil {
		log.Fatal(err)
	}
}

// run contains all application logic so that defers run correctly and
// there is a single exit point (log.Fatal) in main().
func run() error {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	slog.SetDefault(slog.New(secrets.NewMaskingHandler(slog.Default().Handler())))

	// 1. Load and validate environment variables.
	env, err := config.LoadEnv()
	if err != nil {
		return fmt.Errorf("load environment config: %w", err)
	}

	// env.LogValue() masks secrets automatically via slog.LogValuer.
	slog.Info("starting gateway-service", "env", env)

	// 1b. OTel tracing — send spans to otel-collector → Jaeger.
	if mon.OtelEnabledFromEnv() {
		otelShutdown, otelErr := mon.InitOTel(ctx,
			config.EnvOr("OTEL_ENDPOINT", "otel-collector:4317"),
			config.EnvOr("OTEL_SERVICE_NAME", "vartrack-gateway"),
			config.EnvOr("OTEL_SERVICE_VERSION", version),
			config.EnvOr("OTEL_ENVIRONMENT", "demo"),
		)
		if otelErr != nil {
			slog.Warn("otel: init failed — tracing disabled", "error", otelErr)
		} else {
			defer otelShutdown()
		}
	}

	// 1c. ELK logging — ship slog records to Elasticsearch.
	if mon.ElkEnabledFromEnv() {
		elkShutdown := mon.InitELK(
			[]string{config.EnvOr("ES_ENDPOINTS", "http://elasticsearch:9200")},
			config.EnvOr("ES_INDEX", "vartrack-logs"),
			config.EnvOr("ELK_SERVICE_NAME", "vartrack-gateway"),
			version,
			config.EnvOr("ELK_ENVIRONMENT", "demo"),
		)
		defer elkShutdown()
	}

	// 2. Load bundle from CUE file.
	bundleService, err := config.NewBundle(env.ConfigPath)
	if err != nil {
		return fmt.Errorf("load config from %s: %w", env.ConfigPath, err)
	}

	// 2b. A `github` platform whose API is not GitHub's rejects every caller token the CLI API
	// shows it. Say so now, not at the first `vt` call.
	go checkPlatformAPIs(ctx, bundleService)

	// 3. Connect to orchestrator with resilience.
	transportCreds, err := buildTransportCredentials(env)
	if err != nil {
		return fmt.Errorf("build transport credentials: %w", err)
	}

	dialOpts := []grpc.DialOption{
		grpc.WithTransportCredentials(transportCreds),
		grpc.WithKeepaliveParams(keepalive.ClientParameters{
			Time:                20 * time.Second,
			Timeout:             5 * time.Second,
			PermitWithoutStream: true,
		}),
		grpc.WithUserAgent("gateway-service"),
		// Round robin over every address the name resolves to, and a call that did not reach a server made again.
		grpc.WithDefaultServiceConfig(orchestratorconn.ServiceConfig),
		// Propagate W3C TraceContext + Baggage from gateway spans into gRPC metadata
		// so orchestrator spans become children of gateway spans in Jaeger.
		grpc.WithStatsHandler(otelgrpc.NewClientHandler()),
	}
	// Every call to the orchestrator carries a short-lived signed grant that says
	// who is asking and what the call is for; the orchestrator trusts that, not the
	// network the call came from.
	if env.InternalAuthEnabled() {
		minter, mintErr := grants.NewMinter(env.InternalAuthSecret, 0)
		if mintErr != nil {
			return fmt.Errorf("internal auth: %w", mintErr)
		}
		dialOpts = append(dialOpts, grpc.WithChainUnaryInterceptor(grantclient.UnaryInterceptor(minter)))
		slog.Info("gateway: calls to the orchestrator are signed")
	} else {
		slog.Warn("gateway: INTERNAL_AUTH_SECRET is not set — calls to the orchestrator are not signed, " +
			"which only works against an orchestrator running open (development)")
	}

	conn, err := grpc.NewClient(orchestratorconn.Target(env.GetOrchestratorAddr()), dialOpts...)
	if err != nil {
		return fmt.Errorf("connect to orchestrator: %w", err)
	}

	grpcClient := pb.NewOrchestratorClient(conn)

	// Block until the orchestrator connection proves it's alive, or timeout
	// fail-fast to prevent misconfigured instances from passing probes.
	slog.Info("dialing orchestrator...", "addr", env.GetOrchestratorAddr())
	conn.Connect()
	connectCtx, connectCancel := context.WithTimeout(ctx, 10*time.Second)
	defer connectCancel()

	for {
		state := conn.GetState()
		if state == connectivity.Ready {
			break
		}
		if !conn.WaitForStateChange(connectCtx, state) {
			return fmt.Errorf("timeout waiting for orchestrator connection: %v", connectCtx.Err())
		}
	}
	slog.Info("orchestrator connection ready")

	// 4. Wire router.
	routerOpts := []internal.RouterOption{
		internal.WithProduction(env.IsProduction()),
		internal.WithRateLimiterConfig(rateLimiterConfig(bundleService.GetBundle())),
	}
	nonceStore, err := nonceStoreFor(ctx, bundleService, env.IsProduction())
	if err != nil {
		return err
	}
	if nonceStore != nil {
		routerOpts = append(routerOpts, internal.WithNonceStore(nonceStore))
	}
	// The CLI API (/v1/cli/*): callers show their own Git token, and the
	// rule's Git platform says what they may do; config.cue's
	// ui.auth.admins may do anything. auth.opa, when set, decides further.
	var engine *authz.Engine
	{
		bundle := bundleService.GetBundle()
		authCfg := bundle.GetAuth()
		// Refuse rather than ignore: a policy that silently stopped counting
		// would leave its deny lines unenforced.
		if authCfg.GetOidc() != nil || authCfg.GetRbac() != nil {
			return fmt.Errorf("auth.oidc and auth.rbac are no longer supported — remove them: the CLI API " +
				"authorizes with the caller's Git token and the Git platform's permissions (see docs/configuration/auth.md)")
		}
		opa, opaErr := auth.NewOPAFromConfig(authCfg.GetOpa())
		if opaErr != nil {
			return fmt.Errorf("load auth config: %w", opaErr)
		}
		// The one permission engine: the CLI API asks it in-process, the
		// orchestrator's web UI asks it through the Authz service below.
		admins, adminErr := authz.NormalizeAdmins(bundle.GetUi().GetAuth().GetAdmins(), bundleService.PlatformNames())
		if adminErr != nil {
			return fmt.Errorf("load auth config: %w", adminErr)
		}
		engine = authz.New(bundleService, admins, authz.WithPolicy(opa), authz.WithCacheTTL(env.AuthzCacheTTL),
			authz.WithStaleIfUnreachable(env.AuthzStaleIfUnreachable),
			authz.WithStaleAnswerHook(mon.DefaultMetrics().IncAuthzStaleAnswer))
		routerOpts = append(routerOpts, internal.WithCLIAuth(pb.NewCLIServiceClient(conn), engine, opa))
		slog.Info("gateway: CLI API enabled — Git permissions", "opa", opa != nil,
			"admins", len(admins), "cache_ttl", env.AuthzCacheTTL)
	}
	r := internal.NewRouter(bundleService, grpcClient, conn, routerOpts...)

	// 4a. Serve the permission engine to the orchestrator's web UI.
	authzSrv, err := startAuthzServer(env, engine)
	if err != nil {
		return err
	}
	if authzSrv != nil {
		defer authzSrv.GracefulStop()
	}

	// 4b. Start OPA policy reloader when the policy comes from a file.
	// Interval is controlled by OPA_RELOAD_INTERVAL (e.g. "5m", "30m").
	// Defaults to 30 minutes when unset or unparseable.
	opaReloadInterval := 30 * time.Minute
	if raw := config.EnvOr("OPA_RELOAD_INTERVAL", ""); raw != "" {
		if d, parseErr := time.ParseDuration(raw); parseErr == nil && d > 0 {
			opaReloadInterval = d
		} else if parseErr != nil {
			slog.Warn("invalid OPA_RELOAD_INTERVAL — using default 30m", "value", raw, "error", parseErr)
		}
	}
	r.StartOPAReloader(ctx, opaReloadInterval)

	// 5. Start admin server on a separate port.
	adminAddr := config.EnvOr("ADMIN_ADDR", ":9090")
	adminSrv := internal.NewAdminServer(internal.AdminConfig{
		Addr:           adminAddr,
		EnablePprof:    !env.IsProduction(),
		MetricsHandler: mon.DefaultMetrics().Handler(),
		OPAReload:      r.OPAReloader(),
	}, r.HealthHandler())

	go func() {
		if err := adminSrv.Serve(); err != nil {
			slog.Error("admin server error", "error", err)
		}
	}()

	// 6. Graceful shutdown.
	//
	// Sequence:
	//   a) Mark the service unavailable (LB stops routing new requests).
	//   b) Shut down the admin server.
	//   c) Cancel the main context → triggers HTTP server graceful shutdown.
	//   d) Wait for the HTTP server to finish draining.
	//   e) Close the bundle (Vault connections, platform clients).
	//   f) Drain and close the gRPC connection.
	stopCh := make(chan os.Signal, 1)
	signal.Notify(stopCh, os.Interrupt, syscall.SIGTERM)

	serverDone := make(chan struct{})
	cleanupDone := make(chan struct{})

	go func() {
		sig := <-stopCh
		slog.Info("received shutdown signal", "signal", sig.String())

		r.SetUnavailable()

		adminCtx, adminCancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer adminCancel()
		if err := adminSrv.Shutdown(adminCtx); err != nil {
			slog.Error("admin server shutdown error", "error", err)
		}

		cancel()
		select {
		case <-serverDone:
			slog.Info("HTTP server drained and stopped")
		case <-time.After(25 * time.Second):
			slog.Warn("timeout waiting for HTTP server to drain")
		}

		closeCtx, closeCancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer closeCancel()
		if err := bundleService.Close(closeCtx); err != nil {
			slog.Error("bundle close error", "error", err)
		}

		drainCtx, drainCancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer drainCancel()
		if err := shutdownGRPCConnection(drainCtx, conn); err != nil {
			slog.Warn("gRPC drain did not complete cleanly", "error", err)
			conn.Close()
		}
		close(cleanupDone)
	}()

	// 7. Resolve inbound TLS config.
	tlsCfg := resolveInboundTLS(env)

	internal.Run(ctx, env.GetGatewayAddr(), r, tlsCfg)
	close(serverDone)
	<-cleanupDone
	return nil
}

// resolveInboundTLS builds the inbound TLS config from the loaded env object.
func resolveInboundTLS(env *config.Env) *internal.TLSConfig {
	cert, key := env.GetTLSCert(), env.GetTLSKey()

	if cert != "" && key != "" {
		slog.Info("inbound TLS: loading certificate from files",
			"cert", cert, "key", key)
		return &internal.TLSConfig{CertFile: cert, KeyFile: key}
	}

	if !env.IsProduction() {
		slog.Info("inbound TLS: disabled (non-production)")
		return nil
	}

	slog.Info("inbound TLS: disabled (expects TLS termination upstream)")
	return nil
}
