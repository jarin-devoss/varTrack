package main

import (
	"testing"

	"gateway-service/internal/middlewares"

	pbm "vartrack/libs/gen/vartrack/v1/models"
)

func u32(v uint32) *uint32 { return &v }

func TestTheGlobalRateLimitIsTheOneConfigCueNames(t *testing.T) {
	cfg := rateLimiterConfig(&pbm.Bundle{Gateway: &pbm.GatewayConfig{
		RateLimit: &pbm.RateLimit{PerSecond: u32(2000), Burst: u32(4000)},
	}})
	if cfg.Rate != 2000 || cfg.Burst != 4000 {
		t.Fatalf("rate %v burst %d, want 2000 and 4000", cfg.Rate, cfg.Burst)
	}
}

func TestAKeyConfigCueLeavesOutKeepsItsDefault(t *testing.T) {
	def := middlewares.DefaultRateLimiterConfig()
	cfg := rateLimiterConfig(&pbm.Bundle{Gateway: &pbm.GatewayConfig{RateLimit: &pbm.RateLimit{Burst: u32(50)}}})
	if cfg.Rate != def.Rate || cfg.Burst != 50 {
		t.Fatalf("rate %v burst %d, want the default rate %v and burst 50", cfg.Rate, cfg.Burst, def.Rate)
	}
	if cfg.PerIPRate != def.PerIPRate || cfg.PerIPBurst != def.PerIPBurst {
		t.Fatal("the per-address limit for failed deliveries must not be configurable")
	}
}

func TestWithoutAGatewayBlockTheDefaultsApply(t *testing.T) {
	if got, want := rateLimiterConfig(&pbm.Bundle{}), middlewares.DefaultRateLimiterConfig(); got != want {
		t.Fatalf("got %+v, want the defaults %+v", got, want)
	}
}
