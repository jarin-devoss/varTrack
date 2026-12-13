package commands

import "testing"

func TestDetectFormatReadsTheExtension(t *testing.T) {
	for path, want := range map[string]string{
		"config/app.yml":                 "yaml",
		"infra/main.tf":                  "hcl",
		"infra/settings.hcl":             "hcl",
		"infra/terraform.TFVARS":         "tfvars",
		"infra/prod.auto.tfvars":         "tfvars",
		"config/application.properties":  "properties",
		"config/no-extension-reads-yaml": "yaml",
	} {
		if got := detectFormat(path); got != want {
			t.Errorf("detectFormat(%q) = %q, want %q", path, got, want)
		}
	}
}
