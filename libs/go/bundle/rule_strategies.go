package bundle

import (
	"fmt"
	"sort"
	"strings"

	enums "vartrack/libs/gen/vartrack/v1/enums"
	pb_models "vartrack/libs/gen/vartrack/v1/models"
)

// strategiesOf is what a rule's update_strategy may be, by the kind of datasource it writes to. A datasource is a
// server; the rule says what is stored there and in what shape, so which shapes the server's sink can hold is
// checked here, once the rule and the datasource are both known. Unset is always allowed: the sink's default.
var strategiesOf = map[string][]enums.Strategy{
	"mongo":        {enums.Strategy_STRATEGY_KEY_VALUE, enums.Strategy_STRATEGY_DOCUMENT, enums.Strategy_STRATEGY_FILE, enums.Strategy_STRATEGY_SCHEMA},
	"zookeeper":    {enums.Strategy_STRATEGY_KEY_VALUE},
	"s3":           {enums.Strategy_STRATEGY_KEY_VALUE, enums.Strategy_STRATEGY_DOCUMENT, enums.Strategy_STRATEGY_FILE},
	"linux_server": {enums.Strategy_STRATEGY_FILE},
	"sql":          {enums.Strategy_STRATEGY_KEY_VALUE, enums.Strategy_STRATEGY_FILE, enums.Strategy_STRATEGY_SCHEMA},
}

// whatItStores says, for the refusal, what a kind of datasource holds.
var whatItStores = map[string]string{
	"mongo":        "a document per key, a document per file, or the database's structure",
	"zookeeper":    "a znode per key",
	"s3":           "an object per key, or a file",
	"linux_server": "a file",
	"sql":          "a row per key, a row per file, or the database's structure",
	"redis":        "keys",
	"configmap":    "a ConfigMap",
	"helm":         "a values file",
	"git":          "files",
	"oci":          "an artifact",
}

// placeKinds are the datasources whose rules write a place a destination_template names: two rules that write the
// same place would overwrite each other's every sync.
var placeKinds = map[string]bool{"configmap": true, "helm": true, "linux_server": true, "git": true}

type datasourceFacts struct {
	kind  string
	mongo struct{ collection, envAsCollection bool }
}

// datasourceFactsOf is, by the full name a rule gives a datasource ("mongo", "mongo-primary"), its kind and what
// the checks below need to know of it.
func datasourceFactsOf(bundle *pb_models.Bundle) map[string]datasourceFacts {
	out := map[string]datasourceFacts{}
	for _, ds := range bundle.GetDatasources() {
		msg := ds.ProtoReflect()
		oneof := msg.Descriptor().Oneofs().ByName("config")
		if oneof == nil {
			continue
		}
		set := msg.WhichOneof(oneof)
		if set == nil {
			continue
		}
		name := string(set.Name())
		if tag := tagOf(msg.Get(set).Message()); tag != "" {
			name += "-" + tag
		}
		facts := datasourceFacts{kind: string(set.Name())}
		if m := ds.GetMongo(); m != nil {
			facts.mongo.collection = m.GetCollection() != ""
			facts.mongo.envAsCollection = m.GetEnvAsCollection()
		}
		out[name] = facts
	}
	return out
}

// checkRuleStrategies refuses a rule whose update_strategy the datasource it writes to cannot hold, a data_structure
// on a rule that does not write Redis, a Mongo value rule that names no collection, and two rules that would write
// one place. It reads only the datasources the bundle declares: a rule whose datasource is not here (a fragment)
// is left to the bundle that has it.
func checkRuleStrategies(bundle *pb_models.Bundle) error {
	datasources := datasourceFactsOf(bundle)
	byPlace := map[string]int{}
	for i, r := range bundle.GetRules() {
		facts, ok := datasources[r.GetDatasource()]
		if !ok {
			continue
		}
		where := fmt.Sprintf("rules[%d] (%s/%s)", i, r.GetPlatform(), RuleName(r))
		strategy := r.GetUpdateStrategy()

		if strategy != enums.Strategy_STRATEGY_UNSPECIFIED && !strategyAllowed(facts.kind, strategy) {
			return fmt.Errorf("%s: %s", where, refusal(facts.kind, strategy))
		}
		if r.GetDataStructure() != enums.DataStructure_DATA_STRUCTURE_UNSPECIFIED && facts.kind != "redis" {
			return fmt.Errorf("%s: data_structure is for a rule that writes to a redis datasource, not a %s one", where, facts.kind)
		}
		if facts.kind == "mongo" && strategy != enums.Strategy_STRATEGY_SCHEMA &&
			!facts.mongo.envAsCollection && !facts.mongo.collection && r.GetDestinationTemplate() == "" {
			return fmt.Errorf("%s: a mongo rule that stores values needs a collection: set collection or env_as_collection on the "+
				"datasource %s, or a destination_template on the rule", where, r.GetDatasource())
		}
		if placeKinds[facts.kind] {
			key := r.GetDatasource() + "\x00" + r.GetDestinationTemplate()
			if j, seen := byPlace[key]; seen {
				return fmt.Errorf("rules[%d] and rules[%d] write the same place on %s: give one a destination_template",
					j, i, r.GetDatasource())
			}
			byPlace[key] = i
		}
	}
	return nil
}

func strategyAllowed(kind string, strategy enums.Strategy) bool {
	for _, s := range strategiesOf[kind] {
		if s == strategy {
			return true
		}
	}
	return false
}

// refusal is the message for a strategy a kind of datasource cannot hold, naming what it can.
func refusal(kind string, got enums.Strategy) string {
	allowed := strategiesOf[kind]
	if len(allowed) == 0 {
		return fmt.Sprintf("a %s datasource stores %s: update_strategy is unset, not %s", kind, whatItStores[kind], got)
	}
	names := make([]string, 0, len(allowed))
	for _, s := range allowed {
		names = append(names, s.String())
	}
	sort.Strings(names)
	return fmt.Sprintf("a %s datasource stores %s: update_strategy is %s or unset, not %s",
		kind, whatItStores[kind], strings.Join(names, ", "), got)
}
