package handlers_test

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"

	"gateway-service/internal/models"
	_ "gateway-service/internal/models/platforms" // the github and gitea drivers
	pbm "vartrack/libs/gen/vartrack/v1/models"
	pbp "vartrack/libs/gen/vartrack/v1/models/platforms"
	pbu "vartrack/libs/gen/vartrack/v1/utils"
)

func str(s string) *string { return &s }

// bundleWith has a GitHub platform ("github") and a second, Gitea, one ("gitea-internal"), and the rules given.
func bundleWith(rules ...*pbm.Rule) *models.Bundle {
	return models.NewBundle(&pbm.Bundle{
		Platforms: []*pbm.Platform{
			{Config: &pbm.Platform_Github{Github: &pbp.GitHub{
				EventTypeHeader: "X-GitHub-Event", GitScmSignature: "X-Hub-Signature-256", PushEventName: "push", PrEventName: "pull_request"}}},
			{Config: &pbm.Platform_Gitea{Gitea: &pbp.Gitea{Tag: str("internal")}}},
		},
		Rules: rules,
	})
}

func rule(platform, datasource string) *pbm.Rule {
	return &pbm.Rule{Platform: platform, Datasource: datasource, Repositories: []string{"acme/configs"}}
}

const push = `{"ref":"refs/heads/main","repository":{"full_name":"acme/configs"}}`

// twoGitHubs is two GitHub hosts, each with its own webhook secret: their deliveries carry the same
// headers, and the platform in the URL says whose secret signed one.
func twoGitHubs(publicSecret, enterpriseSecret string) *models.Bundle {
	github := func(tag, secret string) *pbm.Platform {
		g := &pbp.GitHub{Tag: str(tag), EventTypeHeader: "X-GitHub-Event", GitScmSignature: "X-Hub-Signature-256", PushEventName: "push"}
		if secret != "" {
			g.Secret = &pbu.SecretRef{Source: &pbu.SecretRef_Value{Value: secret}}
		}
		return &pbm.Platform{Config: &pbm.Platform_Github{Github: g}}
	}
	return models.NewBundle(&pbm.Bundle{
		Platforms: []*pbm.Platform{github("public", publicSecret), github("enterprise", enterpriseSecret)},
		Rules:     []*pbm.Rule{rule("github-public", "mongo"), rule("github-enterprise", "mongo")},
	})
}

func sign(secret, body string) string {
	mac := hmac.New(sha256.New, []byte(secret))
	mac.Write([]byte(body))
	return "sha256=" + hex.EncodeToString(mac.Sum(nil))
}
