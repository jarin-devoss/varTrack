package handlers

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"time"

	"gateway-service/internal/middlewares"
	"gateway-service/internal/models"
	mon "gateway-service/internal/monitoring"
	pb "vartrack/libs/gen/vartrack/v1/services"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/types/known/timestamppb"
)

// pushResponse is what a push answers: the syncs it queued, one per rule that reads the repository.
type pushResponse struct {
	// TaskID is the first queued sync's, for a client that expects one.
	TaskID  string       `json:"task_id,omitempty"`
	Message string       `json:"message"`
	Queued  []queuedSync `json:"queued"`
}

type queuedSync struct {
	Rule     string `json:"rule"`
	TenantID string `json:"tenant_id,omitempty"`
	TaskID   string `json:"task_id"`
}

// HandlePush processes a push event (POST /webhooks/platform/{platform}). One hook per repository: the URL names
// the platform whose secret signed the body, and no rule. The orchestrator finds the rules that read the
// repository the push names, and queues one sync for each.
func (h *WebhookHandler) HandlePush(w http.ResponseWriter, r *http.Request) {
	if !isJSONContentType(r) {
		writeErrorJSON(w, http.StatusUnsupportedMediaType,
			ErrCodeInvalidContentType, "Content-Type must be application/json")
		return
	}

	platformName := r.PathValue("platform")
	cid := middlewares.GetCorrelationID(r.Context())
	rid := middlewares.GetRequestID(r.Context())
	receivedAt := timestamppb.New(time.Now().UTC())

	slog.Info("push webhook received", "platform", platformName, "correlation_id", cid, "request_id", rid)

	ctx, cancel := context.WithTimeout(r.Context(), 10*time.Second)
	defer cancel()
	ctx = injectCorrelationID(ctx, cid)

	ctx, span := mon.Start(ctx, "webhook.push")
	span.SetAttr("webhook.platform", platformName)
	span.SetAttr("correlation_id", cid)
	span.SetAttr("request_id", rid)
	var spanErr error
	defer func() { span.End(spanErr) }()

	// The rate limiter counts a delivery against its sender when it did not pass verification. Where signatures
	// are not checked (outside production) none passes it, so every delivery counts.
	verified := false
	defer func() {
		if !verified || h.skipValidation {
			middlewares.MarkUnverified(r.Context())
		}
	}()

	platform, err := h.bundleService.PlatformByName(ctx, platformName)
	if err != nil {
		spanErr = err
		if errors.Is(err, models.ErrUnknownPlatform) {
			slog.Warn("push webhook for a platform the bundle does not have",
				"error", err, "correlation_id", cid, "request_id", rid)
			writeErrorJSON(w, http.StatusNotFound, ErrCodePlatformNotFound,
				fmt.Sprintf("no platform named %q", platformName))
			return
		}
		slog.Error("failed to resolve the platform of a push webhook",
			"platform", platformName, "error", err, "correlation_id", cid, "request_id", rid)
		writeErrorJSON(w, http.StatusInternalServerError, ErrCodePlatformResolutionFailed,
			fmt.Sprintf("failed to resolve platform %q", platformName))
		return
	}

	body, eventType, ok := h.verifyWebhook(w, r, platform, platformName, cid, rid)
	if !ok {
		spanErr = fmt.Errorf("webhook verification failed")
		return
	}
	verified = true
	span.SetAttr("webhook.event_type", eventType)

	if !platform.IsPushEvent(eventType) && !platform.IsPREvent(eventType) {
		slog.Info("ignoring unhandled event type",
			"event_type", knownEventType(platform, eventType), "platform", platformName,
			"correlation_id", cid, "request_id", rid)
		writeJSON(w, http.StatusOK, jsonResponse{Message: "event ignored"})
		return
	}

	if !h.breaker.Allow() {
		slog.Warn("circuit breaker open: failing fast", "platform", platformName,
			"correlation_id", cid, "request_id", rid)
		writeErrorJSON(w, http.StatusServiceUnavailable, ErrCodeOrchestratorUnavailable,
			"orchestrator temporarily unavailable, please retry later")
		spanErr = fmt.Errorf("circuit breaker open")
		return
	}

	ctx, grpcSpan := mon.StartOrchestratorSpan(ctx, "ProcessPush")
	grpcSpan.SetAttr("webhook.platform", platformName)
	var grpcErr error
	defer func() { grpcSpan.End(grpcErr) }()

	resp, err := h.client.ProcessPush(ctx, &pb.ProcessPushRequest{
		Platform:   platformName,
		RawPayload: body,
		Headers:    flattenHeaders(r.Header),
		ReceivedAt: receivedAt,
	})
	if err != nil {
		h.breaker.RecordFailure()
		grpcErr, spanErr = err, err
		slog.Error("failed to forward to orchestrator",
			"error", err, "correlation_id", cid, "request_id", rid)
		if status.Code(err) == codes.Unavailable {
			// No orchestrator was reached (the retries are spent), or the one reached could not queue the sync (its
			// Redis is down): the platform delivers it again, after the pause.
			w.Header().Set("Retry-After", "5")
			writeErrorJSON(w, http.StatusServiceUnavailable, ErrCodeOrchestratorUnavailable,
				"orchestrator temporarily unavailable, please retry later")
			return
		}
		writeErrorJSON(w, http.StatusBadGateway, ErrCodeOrchestratorError, "failed to forward to orchestrator")
		return
	}
	h.breaker.RecordSuccess()

	out := pushResponse{Message: resp.GetMessage(), Queued: make([]queuedSync, 0, len(resp.GetQueued()))}
	for _, q := range resp.GetQueued() {
		out.Queued = append(out.Queued, queuedSync{Rule: q.GetRule(), TenantID: q.GetTenantId(), TaskID: q.GetTaskId()})
	}
	if len(out.Queued) == 0 {
		// Delivered and understood, but no rule reads this repository: nothing to retry.
		writeJSON(w, http.StatusOK, out)
		return
	}
	out.TaskID = out.Queued[0].TaskID
	grpcSpan.SetAttr("task_id", out.TaskID)
	span.SetAttr("task_id", out.TaskID)
	writeJSON(w, http.StatusAccepted, out)
}
