package bundle

import (
	"strings"
	"testing"
)

// A bundle small enough to read, and whole: one platform, one datasource, one rule with its repositories.
func wholeBundle(platformExtra, datasources, ruleExtra string) string {
	return `bundle: {
	platforms: [{gitea: {endpoint: "http://gitea:3000", ` + platformExtra + `}}]
	datasources: [` + datasources + `]
	rules: [{platform: "gitea", datasource: "mongo", repositories: ["acme/configs"], ` + ruleExtra + `}]
}
`
}

// wholeBundleFor is wholeBundle with a rule that writes to another datasource.
func wholeBundleFor(datasources, ruleDatasource, ruleExtra string) string {
	return `bundle: {
	platforms: [{gitea: {endpoint: "http://gitea:3000", token: "t"}}]
	datasources: [` + datasources + `]
	rules: [{platform: "gitea", datasource: "` + ruleDatasource + `", repositories: ["acme/configs"], ` + ruleExtra + `}]
}
`
}

const mongoOK = `{mongo: {endpoint: "mongodb://m:27017", database: "v", collection: "c"}}`

func loadWhole(t *testing.T, text string) error {
	t.Helper()
	_, err := Load(writeCUE(t, text), Options{Strict: true})
	return err
}

func TestAWholeConfigThatKeepsTheRulesLoads(t *testing.T) {
	if err := loadWhole(t, wholeBundle(`token: "t"`, mongoOK, ``)); err != nil {
		t.Fatalf("a valid config was refused: %v", err)
	}
}

// What plan 07 found: the protos' rules were run by nothing, so these two loaded.
func TestARedisDatabaseOutsideItsRangeIsRefusedWithItsPath(t *testing.T) {
	text := wholeBundle(`token: "t"`, mongoOK+`, {redis: {hosts: ["r:6379"], database: -5}}`, ``)
	err := loadWhole(t, text)
	if err == nil || !strings.Contains(err.Error(), "datasources[1].redis.database") {
		t.Fatalf("redis database -5 was not refused with its path: %v", err)
	}
}

func TestAMongoUsernameWithoutItsPasswordIsRefused(t *testing.T) {
	text := wholeBundle(`token: "t"`, `{mongo: {endpoint: "mongodb://m:27017", database: "v", collection: "c", username: "u"}}`, ``)
	err := loadWhole(t, text)
	if err == nil || !strings.Contains(err.Error(), "Password is required when username is provided") {
		t.Fatalf("a username without a password was not refused: %v", err)
	}
}

func TestEveryViolationIsReportedInOneError(t *testing.T) {
	text := wholeBundle(`token: "t"`,
		`{redis: {hosts: ["r:6379"], database: 99}}, {mongo: {endpoint: "mongodb://m:27017", database: "v", collection: "c", username: "u"}}`, ``)
	err := loadWhole(t, text)
	if err == nil {
		t.Fatal("a config with several broken rules loaded")
	}
	for _, want := range []string{"breaks 2 rules", "datasources[0].redis.database", "datasources[1].mongo"} {
		if !strings.Contains(err.Error(), want) {
			t.Errorf("the error does not say %q:\n%v", want, err)
		}
	}
}

// A field the config leaves out is read as its default by the services, and several protos state that default as
// a rule (git_scm_signature must equal X-Gitea-Signature). The rules are for what the config sets.
func TestAFieldTheConfigLeavesOutIsNotHeldToItsRule(t *testing.T) {
	// no protocol, page_size, signature header, api_path, pool size, base_path, endpoint of an S3 …
	text := wholeBundle(`token: "t"`,
		mongoOK+`, {redis: {hosts: ["r:6379"]}}, {zookeeper: {hosts: ["z:2181"]}}, {s3: {bucket: "b"}}`, ``)
	if err := loadWhole(t, text); err != nil {
		t.Fatalf("unset fields were held to their rules: %v", err)
	}
}

func TestWhatTheProtoRequiresIsRequiredEvenWhenLeftOut(t *testing.T) {
	// a datasource with no hosts, a rule with no repositories, a bundle with nothing in it
	for name, c := range map[string]struct{ text, want string }{
		"redis hosts":  {wholeBundle(`token: "t"`, `{redis: {database: 1}}`, ``), "datasources[0].redis.hosts"},
		"repositories": {`bundle: {platforms: [{gitea: {endpoint: "http://g"}}], datasources: [` + mongoOK + `], rules: [{platform: "gitea", datasource: "mongo"}]}`, "rules[0].repositories"},
		"no platforms": {`bundle: {datasources: [` + mongoOK + `], rules: [{platform: "gitea", datasource: "mongo", repositories: ["a/b"]}]}`, "platforms"},
		"no rules":     {`bundle: {platforms: [{gitea: {endpoint: "http://g"}}], datasources: [` + mongoOK + `]}`, "rules"},
	} {
		err := loadWhole(t, c.text)
		if err == nil || !strings.Contains(err.Error(), c.want) {
			t.Errorf("%s: want a refusal naming %q, got %v", name, c.want, err)
		}
	}
}

// A fragment (a snippet in the docs) is a piece of a bundle: nothing is demanded of what it leaves out.
func TestAFragmentIsNotAskedToBeAWholeBundleButItsContentIsChecked(t *testing.T) {
	file := writeCUE(t, `bundle: datasources: [{redis: {hosts: ["r:6379"]}}]`+"\n")
	if _, err := Load(file, Options{Strict: true}); err == nil {
		t.Fatal("a piece of a bundle loaded as a whole one")
	}
	if _, err := Load(file, Options{Strict: true, Fragment: true}); err != nil {
		t.Fatalf("a fragment was refused for what it leaves out: %v", err)
	}
	bad := writeCUE(t, `bundle: datasources: [{redis: {hosts: ["r:6379"], database: -1}}]`+"\n")
	if _, err := Load(bad, Options{Strict: true, Fragment: true}); err == nil {
		t.Fatal("a fragment's own value was not checked")
	}
}

// config.cue holds the first layer of a rule: file_name comes from the tenant's bundle.json, so a rule that
// names neither file_name nor file_path_map is a layer, not a mistake.
func TestARuleLayerWithoutAFileNameLoads(t *testing.T) {
	if err := loadWhole(t, wholeBundle(`token: "t"`, mongoOK, ``)); err != nil {
		t.Fatalf("the rules of a layer were held to the merged rule's rules: %v", err)
	}
}

func TestOptionsTheProtosRelaxedAreOptional(t *testing.T) {
	// a bundle without schema_registry (tenants declare theirs), a Gitea with no protocol, an S3 with no
	// endpoint (AWS), a ZooKeeper with no base_path (the rule's destination_template is the path)
	text := wholeBundle(`token: "t"`, mongoOK+`, {s3: {bucket: "b"}}, {zookeeper: {hosts: ["z:1"]}}`, ``)
	if err := loadWhole(t, text); err != nil {
		t.Fatal(err)
	}
}

// What the sinks used to refuse only at their first push, a config refuses when it loads.
func TestARuleThatNeededASinkToFailIsRefusedWhenTheConfigLoads(t *testing.T) {
	for name, c := range map[string]struct{ datasource, want string }{
		"an S3 with no bucket":              {`{s3: {endpoint: "http://minio:9000"}}`, "datasources[1].s3.bucket"},
		"accept-new with nowhere to record": {`{linux_server: {host: "h", username: "u", password: "p", file_paths: ["/etc/a"], host_key_verification: "accept-new"}}`, "accept-new needs known_hosts_file"},
	} {
		err := loadWhole(t, wholeBundle(`token: "t"`, mongoOK+`, `+c.datasource, ``))
		if err == nil || !strings.Contains(err.Error(), c.want) {
			t.Errorf("%s: want a refusal naming %q, got %v", name, c.want, err)
		}
	}
}

func TestTheSameSettingsThatAreRightLoad(t *testing.T) {
	right := `{s3: {bucket: "b", endpoint: "http://minio:9000"}},
		{linux_server: {host: "h", username: "u", password: "p", file_paths: ["/etc/a"], host_key_verification: "accept-new", known_hosts_file: "/etc/kh"}},
		{zookeeper: {hosts: ["z:2181"]}},
		{zookeeper: {tag: "unset", hosts: ["z:2181"]}}`
	if err := loadWhole(t, wholeBundle(`token: "t"`, mongoOK+`, `+right, ``)); err != nil {
		t.Fatalf("valid settings were refused: %v", err)
	}
}

// A shape that is not one must not be read as "flat": a nested schema would then check flat keys.
func TestARuleWithAnUnknownSchemaShapeIsRefused(t *testing.T) {
	for _, shape := range []string{"flat", "nested"} {
		if err := loadWhole(t, wholeBundle(`token: "t"`, mongoOK, `schema_shape: "`+shape+`"`)); err != nil {
			t.Errorf("schema_shape %q was refused: %v", shape, err)
		}
	}
	err := loadWhole(t, wholeBundle(`token: "t"`, mongoOK, `schema_shape: "deep"`))
	if err == nil || !strings.Contains(err.Error(), "rules[0].schema_shape") {
		t.Fatalf("schema_shape deep was not refused with its path: %v", err)
	}
}

// A database's structure can only be given to MongoDB (and to sql): anywhere else it means nothing. The rule says
// it, so the refusal names the rule.
func TestStrategySchemaIsRefusedOnASinkThatHasNoStructure(t *testing.T) {
	for kind, block := range map[string]string{
		"redis":        `{redis: {hosts: ["r:6379"]}}`,
		"s3":           `{s3: {bucket: "b"}}`,
		"linux_server": `{linux_server: {host: "h", username: "u", password: "p", file_paths: ["/a"]}}`,
		"zookeeper":    `{zookeeper: {hosts: ["z:2181"]}}`,
	} {
		err := loadWhole(t, wholeBundleFor(block, kind, `update_strategy: "STRATEGY_SCHEMA"`))
		if err == nil || !strings.Contains(err.Error(), "rules[0] (gitea/"+kind+")") {
			t.Errorf("%s took STRATEGY_SCHEMA: %v", kind, err)
		}
	}
	// Its file names the collections, so the datasource needs none.
	mongo := `{mongo: {endpoint: "mongodb://m:27017"}}`
	if err := loadWhole(t, wholeBundleFor(mongo, "mongo", `update_strategy: "STRATEGY_SCHEMA"`)); err != nil {
		t.Errorf("mongo refused STRATEGY_SCHEMA: %v", err)
	}
}

// How a rule stores is the rule's to say: a datasource that still says it is refused, naming the field.
func TestAStrategyOnADatasourceIsRefusedAsAnUnknownField(t *testing.T) {
	for _, block := range []string{
		`{mongo: {endpoint: "mongodb://m:27017", collection: "c", update_strategy: "STRATEGY_FILE"}}`,
		`{redis: {hosts: ["r:6379"], data_structure: "JSON"}}`,
		`{s3: {bucket: "b", one_file_per_key: true}}`,
	} {
		err := loadWhole(t, wholeBundleFor(block, "mongo", ``))
		if err == nil || !strings.Contains(err.Error(), "unknown field") {
			t.Errorf("%s was accepted: %v", block, err)
		}
	}
}

// A ZooKeeper rule that asks for a document is refused with what the datasource stores.
func TestAZooKeeperRuleThatStoresADocumentIsRefused(t *testing.T) {
	err := loadWhole(t, wholeBundleFor(`{zookeeper: {hosts: ["z:2181"]}}`, "zookeeper", `update_strategy: "STRATEGY_DOCUMENT"`))
	if err == nil || !strings.Contains(err.Error(), "a znode per key") {
		t.Fatalf("got %v", err)
	}
}
