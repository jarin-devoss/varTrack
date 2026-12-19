package bundle

import (
	"strings"
	"testing"

	enums "vartrack/libs/gen/vartrack/v1/enums"
	pb_models "vartrack/libs/gen/vartrack/v1/models"
	pb_ds "vartrack/libs/gen/vartrack/v1/models/datasources"
)

// datasourceOf builds the one datasource each kind needs for a rule to point at.
func datasourceOf(kind string) *pb_models.DataSource {
	switch kind {
	case "mongo":
		vars := "vars"
		return &pb_models.DataSource{Config: &pb_models.DataSource_Mongo{Mongo: &pb_ds.MongoConfig{Collection: &vars}}}
	case "zookeeper":
		return &pb_models.DataSource{Config: &pb_models.DataSource_Zookeeper{Zookeeper: &pb_ds.ZooKeeperConfig{}}}
	case "s3":
		return &pb_models.DataSource{Config: &pb_models.DataSource_S3{S3: &pb_ds.S3Config{}}}
	case "linux_server":
		return &pb_models.DataSource{Config: &pb_models.DataSource_LinuxServer{LinuxServer: &pb_ds.LinuxServerConfig{}}}
	case "sql":
		return &pb_models.DataSource{Config: &pb_models.DataSource_Sql{Sql: &pb_ds.SqlConfig{}}}
	case "redis":
		return &pb_models.DataSource{Config: &pb_models.DataSource_Redis{Redis: &pb_ds.RedisConfig{}}}
	case "configmap":
		return &pb_models.DataSource{Config: &pb_models.DataSource_Configmap{Configmap: &pb_ds.ConfigMapConfig{}}}
	case "helm":
		return &pb_models.DataSource{Config: &pb_models.DataSource_Helm{Helm: &pb_ds.HelmValuesConfig{}}}
	}
	panic("no datasource of kind " + kind)
}

func TestARulesStrategyMustFitItsDatasource(t *testing.T) {
	const (
		kv   = enums.Strategy_STRATEGY_KEY_VALUE
		doc  = enums.Strategy_STRATEGY_DOCUMENT
		file = enums.Strategy_STRATEGY_FILE
		sch  = enums.Strategy_STRATEGY_SCHEMA
		none = enums.Strategy_STRATEGY_UNSPECIFIED
	)
	allowed := map[string][]enums.Strategy{
		"mongo":        {none, kv, doc, file, sch},
		"zookeeper":    {none, kv},
		"s3":           {none, kv, doc, file},
		"linux_server": {none, file},
		"sql":          {none, kv, file, sch},
		"redis":        {none},
		"configmap":    {none},
		"helm":         {none},
	}
	every := []enums.Strategy{none, kv, doc, file, sch}
	for kind, ok := range allowed {
		for _, strategy := range every {
			want := false
			for _, a := range ok {
				want = want || a == strategy
			}
			bundle := &pb_models.Bundle{
				Datasources: []*pb_models.DataSource{datasourceOf(kind)},
				Rules:       []*pb_models.Rule{{Platform: "gitea", Datasource: kind, UpdateStrategy: strategy}},
			}
			err := checkRuleStrategies(bundle)
			if want && err != nil {
				t.Errorf("%s with %s was refused: %v", kind, strategy, err)
			}
			if !want {
				if err == nil {
					t.Errorf("%s with %s was accepted", kind, strategy)
				} else if !strings.Contains(err.Error(), "rules[0] (gitea/"+kind+"): a "+kind+" datasource stores ") ||
					!strings.Contains(err.Error(), "not "+strategy.String()) {
					t.Errorf("%s with %s: unhelpful refusal: %v", kind, strategy, err)
				}
			}
		}
	}
}

func TestTheRefusalNamesTheRuleAndWhatTheDatasourceStores(t *testing.T) {
	bundle := &pb_models.Bundle{
		Datasources: []*pb_models.DataSource{datasourceOf("zookeeper")},
		Rules: []*pb_models.Rule{{Platform: "gitea", Datasource: "zookeeper", Name: "zk-app",
			UpdateStrategy: enums.Strategy_STRATEGY_DOCUMENT}},
	}
	err := checkRuleStrategies(bundle)
	want := "rules[0] (gitea/zk-app): a zookeeper datasource stores a znode per key: update_strategy is STRATEGY_KEY_VALUE or unset, not STRATEGY_DOCUMENT"
	if err == nil || err.Error() != want {
		t.Fatalf("got %v, want %q", err, want)
	}
}

func TestADataStructureIsForARedisRule(t *testing.T) {
	redis := &pb_models.Bundle{Datasources: []*pb_models.DataSource{datasourceOf("redis")},
		Rules: []*pb_models.Rule{{Platform: "gitea", Datasource: "redis", DataStructure: enums.DataStructure_JSON}}}
	if err := checkRuleStrategies(redis); err != nil {
		t.Errorf("a redis rule with a data_structure: %v", err)
	}
	mongo := &pb_models.Bundle{Datasources: []*pb_models.DataSource{datasourceOf("mongo")},
		Rules: []*pb_models.Rule{{Platform: "gitea", Datasource: "mongo", DataStructure: enums.DataStructure_JSON}}}
	if err := checkRuleStrategies(mongo); err == nil || !strings.Contains(err.Error(), "data_structure is for a rule that writes to a redis") {
		t.Errorf("a mongo rule with a data_structure: %v", err)
	}
}

func TestAMongoValueRuleNeedsACollection(t *testing.T) {
	bare := &pb_models.DataSource{Config: &pb_models.DataSource_Mongo{Mongo: &pb_ds.MongoConfig{}}}
	rule := func(r *pb_models.Rule) *pb_models.Bundle {
		r.Platform, r.Datasource = "gitea", "mongo"
		return &pb_models.Bundle{Datasources: []*pb_models.DataSource{bare}, Rules: []*pb_models.Rule{r}}
	}
	if err := checkRuleStrategies(rule(&pb_models.Rule{})); err == nil || !strings.Contains(err.Error(), "needs a collection") {
		t.Errorf("no collection anywhere: %v", err)
	}
	if err := checkRuleStrategies(rule(&pb_models.Rule{DestinationTemplate: "{env}-vars"})); err != nil {
		t.Errorf("its own destination_template: %v", err)
	}
	if err := checkRuleStrategies(rule(&pb_models.Rule{UpdateStrategy: enums.Strategy_STRATEGY_SCHEMA})); err != nil {
		t.Errorf("a schema rule names its databases in the file: %v", err)
	}
	withEnv := &pb_models.DataSource{Config: &pb_models.DataSource_Mongo{Mongo: &pb_ds.MongoConfig{EnvAsCollection: true}}}
	b := rule(&pb_models.Rule{})
	b.Datasources = []*pb_models.DataSource{withEnv}
	if err := checkRuleStrategies(b); err != nil {
		t.Errorf("env_as_collection: %v", err)
	}
}

func TestTwoRulesMayNotWriteOnePlaceOnAConfigMap(t *testing.T) {
	bundle := &pb_models.Bundle{
		Datasources: []*pb_models.DataSource{datasourceOf("configmap")},
		Rules: []*pb_models.Rule{
			{Platform: "gitea", Datasource: "configmap", Name: "a"},
			{Platform: "gitea", Datasource: "configmap", Name: "b"},
		},
	}
	err := checkRuleStrategies(bundle)
	if err == nil || err.Error() != "rules[0] and rules[1] write the same place on configmap: give one a destination_template" {
		t.Fatalf("got %v", err)
	}
	bundle.Rules[1].DestinationTemplate = "app-b"
	if err := checkRuleStrategies(bundle); err != nil {
		t.Errorf("each with its own place: %v", err)
	}
}

func TestARuleWhoseDatasourceThisBundleLacksIsLeftToTheBundleThatHasIt(t *testing.T) {
	bundle := &pb_models.Bundle{Rules: []*pb_models.Rule{{Platform: "gitea", Datasource: "zookeeper",
		UpdateStrategy: enums.Strategy_STRATEGY_DOCUMENT}}}
	if err := checkRuleStrategies(bundle); err != nil {
		t.Errorf("a fragment: %v", err)
	}
}
