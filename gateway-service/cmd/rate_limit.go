package main

import (
	"golang.org/x/time/rate"

	"gateway-service/internal/middlewares"

	pbm "vartrack/libs/gen/vartrack/v1/models"
)

// rateLimiterConfig is the rate limiter's defaults with the values config.cue's gateway.rate_limit names laid
// over them: a key it leaves out keeps its default.
func rateLimiterConfig(bundle *pbm.Bundle) middlewares.RateLimiterConfig {
	cfg := middlewares.DefaultRateLimiterConfig()
	limit := bundle.GetGateway().GetRateLimit()
	if limit == nil {
		return cfg
	}
	if limit.PerSecond != nil {
		cfg.Rate = rate.Limit(limit.GetPerSecond())
	}
	if limit.Burst != nil {
		cfg.Burst = int(limit.GetBurst())
	}
	return cfg
}
