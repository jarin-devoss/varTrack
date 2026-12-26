package routes

import (
	"net/http"

	"gateway-service/internal/handlers"
	"gateway-service/internal/middlewares"
	"gateway-service/internal/models"

	pb "vartrack/libs/gen/vartrack/v1/services"
)

// WebhookRoutes mounts all webhook endpoints under the /webhooks/ prefix.
// Fixed paths (like schema-registry and platform/{platform}) are registered before the wildcard
// so Go's ServeMux matches them first.
//
// The circuit breaker is threaded from the router through to the handler
// so that orchestrator failures trigger fast-fail behavior.
//
// nonceStore may be nil (in-process memory store) or a *middlewares.
// RedisNonceStore for multi-replica deployments.
func WebhookRoutes(
	bundleService *models.Bundle,
	client pb.OrchestratorClient,
	breaker *middlewares.CircuitBreaker,
	nonceStore middlewares.NonceStore,
	isProduction bool,
) http.Handler {
	h := handlers.NewWebhookHandler(bundleService, client, breaker, nonceStore, isProduction)

	mux := http.NewServeMux()

	// Fixed path — matched before the wildcard
	mux.HandleFunc("POST /schema-registry", h.HandleSchemaRegistry)

	// One hook per repository: the platform signs it, and the orchestrator finds the rules that read it
	mux.HandleFunc("POST /platform/{platform}", h.HandlePush)

	// Wildcard — regular datasource webhooks
	mux.HandleFunc("POST /{rule}", h.Handle)

	return mux
}
