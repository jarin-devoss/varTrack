package bundle

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	pb_models "vartrack/libs/gen/vartrack/v1/models"
)

func TestCheckUniqueRules(t *testing.T) {
	rule := func(platform, datasource string) *pb_models.Rule {
		return &pb_models.Rule{Platform: platform, Datasource: datasource}
	}
	named := func(platform, datasource, name string) *pb_models.Rule {
		return &pb_models.Rule{Platform: platform, Datasource: datasource, Name: name}
	}
	tests := []struct {
		name  string
		rules []*pb_models.Rule
		want  string // empty: accepted
	}{
		{"none", nil, ""},
		{"one", []*pb_models.Rule{rule("github", "mongo")}, ""},
		{"same datasource on two platforms", []*pb_models.Rule{rule("github", "mongo-primary"), rule("gitea-internal", "mongo-primary")}, ""},
		{"same platform, two datasources", []*pb_models.Rule{rule("github", "mongo-app"), rule("github", "mongo-db")}, ""},
		{"the same pair twice", []*pb_models.Rule{rule("github", "mongo"), rule("github", "redis"), rule("github", "mongo")},
			"rules[0] and rules[2] are both github/mongo: a rule is identified by its platform and its name; give one of them a name"},
		{"two rules on one datasource, named", []*pb_models.Rule{rule("github", "mongo"), named("github", "mongo", "mongo-kv")}, ""},
		{"two names the same", []*pb_models.Rule{named("github", "mongo", "kv"), named("github", "mongo", "kv")},
			"rules[0] and rules[1] are both github/kv"},
		{"a name that is the name of an unnamed rule", []*pb_models.Rule{rule("github", "mongo"), named("github", "redis", "mongo")},
			"rules[0] and rules[1] are both github/mongo"},
		{"a name that is another datasource's", []*pb_models.Rule{named("github", "redis", "cache"), named("github", "mongo", "redis")},
			`rules[1] (github/mongo) is named "redis", which is the datasource of rules[0]`},
		{"a name that is another platform's datasource", []*pb_models.Rule{rule("gitea", "redis"), named("github", "mongo", "redis")}, ""},
		{"a rule named like its own datasource", []*pb_models.Rule{named("github", "mongo", "mongo")}, ""},
	}
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			err := checkUniqueRules(&pb_models.Bundle{Rules: tc.rules})
			switch {
			case tc.want == "" && err != nil:
				t.Fatalf("unexpected error: %v", err)
			case tc.want != "" && (err == nil || !strings.Contains(err.Error(), tc.want)):
				t.Fatalf("error = %v, want it to mention %q", err, tc.want)
			}
		})
	}
}

func TestADuplicateRuleStopsTheBundleLoading(t *testing.T) {
	dir := t.TempDir()
	file := filepath.Join(dir, "config.cue")
	cue := `bundle: {
	rules: [
		{platform: "github", datasource: "mongo", file_name: "configs/app.yaml"},
		{platform: "github", datasource: "mongo", file_name: "configs/database.yaml"},
	]
}
`
	if err := os.WriteFile(file, []byte(cue), 0o600); err != nil {
		t.Fatal(err)
	}
	for _, strict := range []bool{true, false} { // the watcher refuses it too
		_, err := Load(file, Options{Strict: strict, Fragment: true})
		if err == nil || !strings.Contains(err.Error(), "are both github/mongo") || !strings.Contains(err.Error(), "give one of them a name") {
			t.Fatalf("Load(strict=%v) error = %v, want the duplicate rule named with a way out", strict, err)
		}
	}
}
