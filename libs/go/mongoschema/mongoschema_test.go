package mongoschema

import (
	"encoding/json"
	"reflect"
	"strings"
	"testing"
)

func convert(t *testing.T, source string) map[string]any {
	t.Helper()
	out, err := Convert([]byte(source), "db/users.cue")
	if err != nil {
		t.Fatalf("Convert: %v", err)
	}
	var got map[string]any
	if err := json.Unmarshal(out, &got); err != nil {
		t.Fatal(err)
	}
	return got
}

func property(t *testing.T, schema map[string]any, name string) map[string]any {
	t.Helper()
	properties, _ := schema["properties"].(map[string]any)
	field, ok := properties[name].(map[string]any)
	if !ok {
		t.Fatalf("no property %q in %v", name, schema)
	}
	return field
}

const users = `
// One document of the users collection.

email!:      string & =~"^[^@]+@[^@]+$"
name?:       string
age?:        int & >=0 & <=150
role?:       "admin" | "member"
tags?:       [...string]
nickname?:   string | null
created_at?: string @bson(date)
address?: {
	city!: string
	zip?:  string
}
`

func TestTheExampleSchema(t *testing.T) {
	got := convert(t, users)
	if got["bsonType"] != "object" {
		t.Errorf("bsonType = %v", got["bsonType"])
	}
	if !reflect.DeepEqual(got["required"], []any{"email"}) {
		t.Errorf("required = %v", got["required"])
	}
	if got["description"] != "One document of the users collection." {
		t.Errorf("description = %v", got["description"])
	}
	if _, closed := got["additionalProperties"]; closed {
		t.Error("a document is open unless the schema closes it")
	}
	cases := map[string]map[string]any{
		"email":      {"bsonType": "string", "pattern": "^[^@]+@[^@]+$"},
		"name":       {"bsonType": "string"},
		"age":        {"bsonType": []any{"int", "long"}, "minimum": 0.0, "maximum": 150.0},
		"role":       {"enum": []any{"admin", "member"}},
		"nickname":   {"bsonType": []any{"string", "null"}},
		"created_at": {"bsonType": "date"},
	}
	for name, want := range cases {
		field := property(t, got, name)
		if !reflect.DeepEqual(map[string]any(field), want) {
			t.Errorf("%s = %v, want %v", name, field, want)
		}
	}
	tags := property(t, got, "tags")
	if tags["bsonType"] != "array" || !reflect.DeepEqual(tags["items"], map[string]any{"bsonType": "string"}) {
		t.Errorf("tags = %v", tags)
	}
	address := property(t, got, "address")
	if address["bsonType"] != "object" || !reflect.DeepEqual(address["required"], []any{"city"}) {
		t.Errorf("address = %v", address)
	}
	if !reflect.DeepEqual(property(t, address, "zip"), map[string]any{"bsonType": "string"}) {
		t.Errorf("zip = %v", property(t, address, "zip"))
	}
}

func TestEachRowOfTheMapping(t *testing.T) {
	cases := []struct {
		name, field string
		want        map[string]any
	}{
		{"bool", "a!: bool", map[string]any{"bsonType": "bool"}},
		{"bytes", "a!: bytes", map[string]any{"bsonType": "binData"}},
		{"float", "a!: float", map[string]any{"bsonType": "double"}},
		{"number", "a!: number", map[string]any{"bsonType": []any{"int", "long", "double", "decimal"}}},
		{"exclusive bounds", "a!: int & >0 & <10", map[string]any{"bsonType": []any{"int", "long"}, "minimum": 0.0, "exclusiveMinimum": true, "maximum": 10.0, "exclusiveMaximum": true}},
		{"not a pattern", `a!: string & !~"^x"`, map[string]any{"bsonType": "string", "not": map[string]any{"pattern": "^x"}}},
		{"string length", `a!: string & strings.MinRunes(2) & strings.MaxRunes(8)`, map[string]any{"bsonType": "string", "minLength": 2.0, "maxLength": 8.0}},
		{"list length", `a!: [...int] & list.MinItems(1) & list.MaxItems(3)`, map[string]any{"bsonType": "array", "items": map[string]any{"bsonType": []any{"int", "long"}}, "minItems": 1.0, "maxItems": 3.0}},
		{"objectId", "a!: string @bson(objectId)", map[string]any{"bsonType": "objectId"}},
		{"decimal", "a!: number @bson(decimal)", map[string]any{"bsonType": "decimal"}},
		{"long", "a!: int @bson(long)", map[string]any{"bsonType": "long"}},
		{"timestamp", "a!: int @bson(timestamp)", map[string]any{"bsonType": "timestamp"}},
		{"comment", "// the name\na!: string", map[string]any{"bsonType": "string", "description": "the name"}},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			source := c.field
			if strings.Contains(source, "strings.") {
				source = "import \"strings\"\n" + source
			}
			if strings.Contains(source, "list.") {
				source = "import \"list\"\n" + source
			}
			got := property(t, convert(t, source), "a")
			if !reflect.DeepEqual(map[string]any(got), c.want) {
				t.Errorf("got %v, want %v", got, c.want)
			}
		})
	}
}

func TestWhatHasNoEquivalentNamesTheField(t *testing.T) {
	cases := map[string]string{
		"a reference to another field": "price: int\nqty: int\ntotal!: price * qty",
		"an interpolation":             "n!: string\nm!: \"x-\\(n)\"",
		"an unlisted function":         "import \"strings\"\nn!: string & strings.HasPrefix(\"a\")",
		"a bad bson type":              "a!: string @bson(uuid)",
	}
	for name, source := range cases {
		t.Run(name, func(t *testing.T) {
			_, err := Convert([]byte(source), "db/users.cue")
			if err == nil {
				t.Fatal("converted")
			}
			t.Log(err)
		})
	}
}

func TestAnObjectIsClosedWhenTheSchemaSaysSo(t *testing.T) {
	got := convert(t, "email!: string\nname?:  string\n[!~\"^(_id|email|name)$\"]: _|_\n")
	if got["additionalProperties"] != false {
		t.Fatalf("not closed: %v", got)
	}
	if !reflect.DeepEqual(property(t, got, "_id"), map[string]any{}) {
		t.Errorf("_id = %v", property(t, got, "_id"))
	}
}

func TestAFileThatIsNotCUEIsRefused(t *testing.T) {
	if _, err := Convert([]byte("email!: {"), "db/users.cue"); err == nil {
		t.Fatal("converted")
	}
}
