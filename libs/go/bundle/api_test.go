package bundle

import (
	"strings"
	"testing"
)

// apiBundle is a whole config with an api block: the gateway, the watcher and the orchestrator's
// vartrack-bundle all read it through the same strict loader.
func apiBundle(api string) string {
	return wholeBundle(`token: "t"`, mongoOK, ``) + "\n" + `bundle: api: ` + api + "\n"
}

func TestAnApiBlockLoadsAndKeepsItsValues(t *testing.T) {
	b, err := Load(writeCUE(t, apiBundle(`{processes: 4, max_in_flight: 128}`)), Options{Strict: true})
	if err != nil {
		t.Fatalf("a valid api block was refused: %v", err)
	}
	if got := b.GetApi().GetProcesses(); got != 4 {
		t.Errorf("processes = %d, want 4", got)
	}
	if got := b.GetApi().GetMaxInFlight(); got != 128 {
		t.Errorf("max_in_flight = %d, want 128", got)
	}
}

func TestAnApiBlockMayNameOnlyOneOfItsKeys(t *testing.T) {
	b, err := Load(writeCUE(t, apiBundle(`{processes: 2}`)), Options{Strict: true})
	if err != nil {
		t.Fatalf("an api block with one key was refused: %v", err)
	}
	if b.GetApi().MaxInFlight != nil {
		t.Errorf("max_in_flight was set to %d, want it unset (the default is the API's)", b.GetApi().GetMaxInFlight())
	}
}

func TestProcessesOutsideOneToSixtyFourAreRefusedWithTheirPath(t *testing.T) {
	for _, value := range []string{"0", "65"} {
		err := loadWhole(t, apiBundle(`{processes: `+value+`}`))
		if err == nil || !strings.Contains(err.Error(), "api.processes") {
			t.Errorf("processes %s was not refused with its path: %v", value, err)
		}
	}
}

func TestMaxInFlightOutsideItsRangeIsRefusedWithItsPath(t *testing.T) {
	for _, value := range []string{"0", "10001"} {
		err := loadWhole(t, apiBundle(`{max_in_flight: `+value+`}`))
		if err == nil || !strings.Contains(err.Error(), "api.max_in_flight") {
			t.Errorf("max_in_flight %s was not refused with its path: %v", value, err)
		}
	}
}

func TestAnUnknownApiKeyIsRefused(t *testing.T) {
	if err := loadWhole(t, apiBundle(`{process: 4}`)); err == nil {
		t.Fatal("a misspelt api key loaded")
	}
}
