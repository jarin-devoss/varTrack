package bundle

import (
	"fmt"

	pb_models "vartrack/libs/gen/vartrack/v1/models"
)

// RuleName is the name a rule goes by: its own name, else its datasource. A webhook URL, a page of the web UI, an
// event and the ledger all carry it.
func RuleName(r *pb_models.Rule) string {
	if n := r.GetName(); n != "" {
		return n
	}
	return r.GetDatasource()
}

// checkUniqueRules refuses a bundle in which two rules share a platform and a name, and a rule whose name is another
// datasource's. A rule is identified by that pair: webhooks, the CLI and the web UI all look a rule up by it and
// take the first match, so a second rule would never run, and nothing would say so.
func checkUniqueRules(bundle *pb_models.Bundle) error {
	first := map[[2]string]int{}
	for i, r := range bundle.GetRules() {
		key := [2]string{r.GetPlatform(), RuleName(r)}
		if j, seen := first[key]; seen {
			return fmt.Errorf("rules[%d] and rules[%d] are both %s/%s: a rule is identified by its platform and its name; "+
				"give one of them a name (name: %q)", j, i, key[0], key[1], key[1]+"-orders")
		}
		first[key] = i
	}
	// A name that is another datasource's would mislead a reader of an event or a URL, and a webhook meant for one
	// would reach the other.
	for i, r := range bundle.GetRules() {
		if r.GetName() == "" || r.GetName() == r.GetDatasource() {
			continue
		}
		for j, other := range bundle.GetRules() {
			if j != i && other.GetPlatform() == r.GetPlatform() && other.GetDatasource() == r.GetName() {
				return fmt.Errorf("rules[%d] (%s/%s) is named %q, which is the datasource of rules[%d]: "+
					"choose a name that is not a datasource's", i, r.GetPlatform(), r.GetDatasource(), r.GetName(), j)
			}
		}
	}
	return nil
}
