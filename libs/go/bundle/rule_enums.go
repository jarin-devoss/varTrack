package bundle

import (
	"encoding/json"
	"errors"
	"fmt"
	"strconv"
	"strings"

	enums "vartrack/libs/gen/vartrack/v1/enums"
)

// ruleEnum is a rule option that is a proto enum, which a bundle may write by its short name.
type ruleEnum struct {
	field  string           // the option, as a bundle names it
	prefix string           // what the proto puts before each name (SYNC_MODE_)
	names  map[int32]string // the proto's names by number
	values map[string]int32 // and numbers by name
	short  []string         // the values a rule can name, in the order every message lists them
	noun   string           // what a message calls one ("a mode")
}

var ruleEnums = []ruleEnum{
	{
		field: "sync_mode", prefix: "SYNC_MODE_", names: enums.SyncMode_name, values: enums.SyncMode_value,
		short: []string{"AUTO", "GIT_UPSERT_ALL", "GIT_SMART_REPAIR"}, noun: "a mode",
	},
	{
		field: "apply_commit", prefix: "APPLY_COMMIT_", names: enums.ApplyCommit_name, values: enums.ApplyCommit_value,
		short: []string{"NEWEST", "PUSHED"}, noun: "a value",
	},
}

// expandRuleEnums accepts the short names the docs use for a rule's enum options — sync_mode's "AUTO",
// "GIT_UPSERT_ALL", "GIT_SMART_REPAIR", apply_commit's "NEWEST", "PUSHED" — as well as the proto's own
// (SYNC_MODE_AUTO, …), in any case, or a value's number, so a bundle written either way loads. Anything else is an
// error that names the rule and lists the values: it is not read as the default, and not dropped by a non-strict
// parse, which would do the same. (A mode varTrack once had, LIVE_STATE or FULL, is not a mode.)
func expandRuleEnums(bundle map[string]interface{}) error {
	var problems []error
	rules, _ := bundle["rules"].([]interface{})
	for _, r := range rules {
		rule, ok := r.(map[string]interface{})
		if !ok {
			continue
		}
		for _, option := range ruleEnums {
			value, set := rule[option.field]
			if !set || value == nil {
				continue
			}
			name, ok := option.name(value)
			if !ok {
				problems = append(problems, fmt.Errorf("rule %v/%v: %s", rule["platform"], rule["datasource"], option.problem(value)))
				continue
			}
			rule[option.field] = name
		}
	}
	return errors.Join(problems...)
}

// name is the proto name (SYNC_MODE_AUTO) of the value *value* spells, and whether it spells one: a string,
// short or with the prefix, in any case, or a number; an empty string is the value numbered 0.
func (e ruleEnum) name(value interface{}) (string, bool) {
	var text string
	switch v := value.(type) {
	case string:
		text = strings.ToUpper(strings.TrimSpace(v))
	case json.Number:
		text = v.String()
	default:
		return "", false
	}
	if text == "" {
		return e.names[0], true
	}
	if n, err := strconv.ParseInt(text, 10, 32); err == nil {
		name, ok := e.names[int32(n)]
		return name, ok
	}
	name := e.prefix + strings.TrimPrefix(text, e.prefix)
	_, ok := e.values[name]
	return name, ok
}

// problem is the sentence for a value that is not one of the option's; the orchestrator says the same one.
func (e ruleEnum) problem(value interface{}) string {
	shown, _ := json.Marshal(value)
	return fmt.Sprintf("%s %s is not %s: use %s or %s",
		e.field, shown, e.noun, strings.Join(e.short[:len(e.short)-1], ", "), e.short[len(e.short)-1])
}
