package bundle

import (
	"fmt"
	"strings"
	"testing"

	enums "vartrack/libs/gen/vartrack/v1/enums"
)

func applyCommitCUE(value string) string {
	return fmt.Sprintf(`bundle: rules: [{platform: "github", datasource: "a", apply_commit: %s}]`, value)
}

func TestApplyCommitTakesShortNamesAndTheProtoNames(t *testing.T) {
	tests := []struct {
		value string
		want  enums.ApplyCommit
	}{
		{`"NEWEST"`, enums.ApplyCommit_APPLY_COMMIT_NEWEST},
		{`""`, enums.ApplyCommit_APPLY_COMMIT_NEWEST},
		{`"pushed"`, enums.ApplyCommit_APPLY_COMMIT_PUSHED},
		{`"APPLY_COMMIT_PUSHED"`, enums.ApplyCommit_APPLY_COMMIT_PUSHED},
		{`1`, enums.ApplyCommit_APPLY_COMMIT_PUSHED},
	}
	for _, strict := range []bool{true, false} {
		for _, tc := range tests {
			b, err := Load(writeCUE(t, applyCommitCUE(tc.value)), Options{Strict: strict, Fragment: true})
			if err != nil {
				t.Errorf("apply_commit %s (strict=%v): %v", tc.value, strict, err)
				continue
			}
			if got := b.GetRules()[0].GetApplyCommit(); got != tc.want {
				t.Errorf("apply_commit %s (strict=%v) = %v, want %v", tc.value, strict, got, tc.want)
			}
		}
	}
}

func TestAnApplyCommitThatIsNotAValueIsRefused(t *testing.T) {
	for _, value := range []string{`"LATEST"`, `true`, `7`} {
		for _, strict := range []bool{true, false} {
			_, err := Load(writeCUE(t, applyCommitCUE(value)), Options{Strict: strict, Fragment: true})
			want := fmt.Sprintf("rule github/a: apply_commit %s is not a value: use NEWEST or PUSHED", value)
			if err == nil || !strings.Contains(err.Error(), want) {
				t.Errorf("apply_commit %s (strict=%v): error = %v, want it to say %q", value, strict, err, want)
			}
		}
	}
}
