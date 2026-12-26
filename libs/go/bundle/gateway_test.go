package bundle

import (
	"strings"
	"testing"
)

func gatewayBundle(gateway string) string {
	return wholeBundle(`token: "t"`, mongoOK, ``) + "\n" + `bundle: gateway: ` + gateway + "\n"
}

func TestAGatewayRateLimitLoadsAndKeepsItsValues(t *testing.T) {
	b, err := Load(writeCUE(t, gatewayBundle(`{rate_limit: {per_second: 500, burst: 1000}}`)), Options{Strict: true})
	if err != nil {
		t.Fatalf("a valid gateway block was refused: %v", err)
	}
	if got := b.GetGateway().GetRateLimit().GetPerSecond(); got != 500 {
		t.Errorf("per_second = %d, want 500", got)
	}
	if got := b.GetGateway().GetRateLimit().GetBurst(); got != 1000 {
		t.Errorf("burst = %d, want 1000", got)
	}
}

func TestAGatewayRateLimitMayNameOnlyOneOfItsKeys(t *testing.T) {
	b, err := Load(writeCUE(t, gatewayBundle(`{rate_limit: {burst: 50}}`)), Options{Strict: true})
	if err != nil {
		t.Fatalf("a rate_limit with one key was refused: %v", err)
	}
	if b.GetGateway().GetRateLimit().PerSecond != nil {
		t.Error("per_second was set, want it unset (the default is the gateway's)")
	}
}

func TestAGatewayRateLimitOutsideItsRangeIsRefusedWithItsPath(t *testing.T) {
	for key, value := range map[string]string{"per_second": "0", "burst": "0"} {
		err := loadWhole(t, gatewayBundle(`{rate_limit: {`+key+`: `+value+`}}`))
		if err == nil || !strings.Contains(err.Error(), "gateway.rate_limit."+key) {
			t.Errorf("%s %s was not refused with its path: %v", key, value, err)
		}
	}
}

func TestAnUnknownGatewayKeyIsRefused(t *testing.T) {
	if err := loadWhole(t, gatewayBundle(`{rate_limits: {burst: 5}}`)); err == nil {
		t.Fatal("a misspelt gateway key loaded")
	}
}
