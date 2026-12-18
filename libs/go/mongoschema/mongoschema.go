// Package mongoschema turns a CUE schema of one MongoDB document into the $jsonSchema MongoDB installs as a
// collection's validator.
//
// MongoDB's validator is its own dialect of JSON Schema: bsonType instead of type, and no $ref, format or
// default. CUE's own OpenAPI export needs definitions and drops attributes, so this walks the CUE value itself.
//
// The top level of the file is one document: `email!: string`, `age?: int & >=0`. A field is required unless it
// is optional (`name?:`). The mapping is the table in docs/sinks/mongodb.md; anything it has no row for fails,
// naming the field, so a validator is never installed that says less than the file.
package mongoschema

import (
	"encoding/json"
	"fmt"
	"math/big"
	"sort"
	"strings"

	"cuelang.org/go/cue"
	"cuelang.org/go/cue/ast"
	"cuelang.org/go/cue/cuecontext"
	"cuelang.org/go/cue/parser"
)

// Convert reads the CUE file at path and returns its $jsonSchema as JSON.
func Convert(source []byte, name string) ([]byte, error) {
	ctx := cuecontext.New()
	file, err := parser.ParseFile(name, source, parser.ParseComments)
	if err != nil {
		return nil, fmt.Errorf("%s: %w", name, err)
	}
	value := ctx.BuildFile(file)
	if err := value.Err(); err != nil {
		return nil, fmt.Errorf("%s: %w", name, err)
	}
	root, err := walk(value, "", file)
	if err != nil {
		return nil, fmt.Errorf("%s: %w", name, err)
	}
	if _, ok := root["bsonType"]; !ok {
		root["bsonType"] = "object"
	}
	if desc := fileComment(file); desc != "" && root["description"] == nil {
		root["description"] = desc
	}
	return json.Marshal(root)
}

type schema = map[string]any

func fileComment(file *ast.File) string {
	for _, group := range ast.Comments(file) {
		if group.Doc && group.Position == 0 {
			return strings.TrimSpace(group.Text())
		}
	}
	return ""
}

// walk converts one value; path names it in an error ("address.city").
func walk(v cue.Value, path string, file *ast.File) (schema, error) {
	out, err := of(v, path)
	if err != nil {
		return nil, err
	}
	if kind := v.IncompleteKind(); kind&cue.StructKind != 0 && kind == cue.StructKind {
		fields, err := object(v, path, file)
		if err != nil {
			return nil, err
		}
		for key, value := range fields {
			out[key] = value
		}
	}
	return out, nil
}

// object: bsonType, properties and required of a struct.
func object(v cue.Value, path string, file *ast.File) (schema, error) {
	out := schema{"bsonType": "object"}
	properties := schema{}
	var required []string
	iter, err := v.Fields(cue.Optional(true))
	if err != nil {
		return nil, fmt.Errorf("%s: %w", label(path), err)
	}
	for iter.Next() {
		sel := iter.Selector()
		name := sel.Unquoted()
		child := join(path, name)
		if sel.IsDefinition() {
			continue
		}
		field, err := walk(iter.Value(), child, file)
		if err != nil {
			return nil, err
		}
		if sel.ConstraintType() != cue.OptionalConstraint {
			required = append(required, name)
		}
		properties[name] = field
	}
	if len(properties) > 0 {
		out["properties"] = properties
	}
	if len(required) > 0 {
		sort.Strings(required)
		out["required"] = required
	}
	if closedBy(v, path == "", file) {
		out["additionalProperties"] = false
		// MongoDB adds _id to every document.
		if _, ok := properties["_id"]; !ok {
			properties["_id"] = schema{}
			out["properties"] = properties
		}
	}
	return out, nil
}

func label(path string) string {
	if path == "" {
		return "the document"
	}
	return "field " + path
}

func join(path, name string) string {
	if path == "" {
		return name
	}
	return path + "." + name
}

// closedBy reports whether the struct refuses every field but the ones it names: `[!~"^(a|b)$"]: _|_`, the
// pattern docs/configuration/schema-registry.md shows for closing a schema.
func closedBy(v cue.Value, root bool, file *ast.File) bool {
	var decls []ast.Decl
	if root && file != nil {
		decls = file.Decls
	} else if src := v.Source(); src != nil {
		switch n := src.(type) {
		case *ast.StructLit:
			decls = n.Elts
		case *ast.Field:
			if lit, ok := n.Value.(*ast.StructLit); ok {
				decls = lit.Elts
			}
		}
	}
	for _, decl := range decls {
		field, ok := decl.(*ast.Field)
		if !ok {
			continue
		}
		list, ok := field.Label.(*ast.ListLit)
		if !ok || len(list.Elts) != 1 {
			continue
		}
		unary, ok := list.Elts[0].(*ast.UnaryExpr)
		if !ok || unary.Op.String() != "!~" {
			continue
		}
		if _, bottom := field.Value.(*ast.BottomLit); bottom {
			return true
		}
	}
	return false
}

// of converts what constrains one value: its type, its enum, its bounds, its pattern.
func of(v cue.Value, path string) (schema, error) {
	out := schema{}
	if doc := docOf(v); doc != "" {
		out["description"] = doc
	}
	op, args := v.Expr()
	switch op {
	case cue.NoOp, cue.SelectorOp:
		if err := leaf(v, path, out); err != nil {
			return nil, err
		}
	case cue.AndOp:
		for _, arg := range args {
			part, err := of(arg, path)
			if err != nil {
				return nil, err
			}
			merge(out, part)
		}
	case cue.OrOp:
		if err := union(v, args, path, out); err != nil {
			return nil, err
		}
	case cue.RegexMatchOp:
		pattern, err := text(args[0], path)
		if err != nil {
			return nil, err
		}
		out["pattern"] = pattern
	case cue.NotRegexMatchOp:
		pattern, err := text(args[0], path)
		if err != nil {
			return nil, err
		}
		out["not"] = schema{"pattern": pattern}
	case cue.GreaterThanOp, cue.GreaterThanEqualOp, cue.LessThanOp, cue.LessThanEqualOp:
		number, err := numeric(args[0], path)
		if err != nil {
			return nil, err
		}
		switch op {
		case cue.GreaterThanOp:
			out["minimum"], out["exclusiveMinimum"] = number, true
		case cue.GreaterThanEqualOp:
			out["minimum"] = number
		case cue.LessThanOp:
			out["maximum"], out["exclusiveMaximum"] = number, true
		case cue.LessThanEqualOp:
			out["maximum"] = number
		}
	case cue.CallOp:
		if err := call(v, args, path, out); err != nil {
			return nil, err
		}
	default:
		return nil, refuse(path, v, "it is computed, or refers to another field")
	}
	if attr := v.Attribute("bson"); attr.Err() == nil {
		kind, err := attr.String(0)
		if err != nil {
			return nil, fmt.Errorf("%s: @bson() takes one name: %w", label(path), err)
		}
		switch kind {
		case "date", "objectId", "decimal", "long", "timestamp":
			out["bsonType"] = kind
		default:
			return nil, fmt.Errorf("%s: @bson(%s) is not one of date, objectId, decimal, long, timestamp", label(path), kind)
		}
	}
	return out, nil
}

// refuse: the field, what it says when that can be told, and why it cannot be a validator.
func refuse(path string, v cue.Value, why string) error {
	said := describe(v)
	if said == "" {
		return fmt.Errorf("%s cannot be a MongoDB validator: %s", label(path), why)
	}
	return fmt.Errorf("%s (%s) cannot be a MongoDB validator: %s", label(path), said, why)
}

func describe(v cue.Value) string {
	if src := v.Source(); src != nil {
		if expr, ok := src.(ast.Expr); ok {
			return exprText(expr)
		}
	}
	return ""
}

func exprText(expr ast.Expr) string {
	switch e := expr.(type) {
	case *ast.BinaryExpr:
		return exprText(e.X) + " " + e.Op.String() + " " + exprText(e.Y)
	case *ast.Ident:
		return e.Name
	case *ast.BasicLit:
		return e.Value
	case *ast.SelectorExpr:
		return exprText(e.X) + "." + e.Sel.(*ast.Ident).Name
	case *ast.CallExpr:
		parts := make([]string, 0, len(e.Args))
		for _, a := range e.Args {
			parts = append(parts, exprText(a))
		}
		return exprText(e.Fun) + "(" + strings.Join(parts, ", ") + ")"
	}
	return ""
}

func docOf(v cue.Value) string {
	var parts []string
	for _, group := range v.Doc() {
		if t := strings.TrimSpace(group.Text()); t != "" {
			parts = append(parts, t)
		}
	}
	return strings.Join(parts, " ")
}

// leaf: a type, or a literal.
func leaf(v cue.Value, path string, out schema) error {
	if isLiteral(v) {
		literal, err := concrete(v, path)
		if err != nil {
			return err
		}
		out["enum"] = []any{literal}
		return nil
	}
	kind := v.IncompleteKind()
	switch kind {
	case cue.StringKind:
		out["bsonType"] = "string"
	case cue.BoolKind:
		out["bsonType"] = "bool"
	case cue.BytesKind:
		out["bsonType"] = "binData"
	case cue.NullKind:
		out["bsonType"] = "null"
	case cue.IntKind:
		out["bsonType"] = []string{"int", "long"}
	case cue.FloatKind:
		out["bsonType"] = "double"
	case cue.NumberKind:
		out["bsonType"] = []string{"int", "long", "double", "decimal"}
	case cue.ListKind:
		out["bsonType"] = "array"
		item := v.LookupPath(cue.MakePath(cue.AnyIndex))
		if item.Exists() {
			items, err := walk(item, path+"[]", nil)
			if err != nil {
				return err
			}
			if len(items) > 0 {
				out["items"] = items
			}
		}
	case cue.StructKind:
		// object() fills in the rest
	case cue.TopKind:
		// no constraint
	default:
		return refuse(path, v, "it has no single type")
	}
	return nil
}

// isLiteral: a concrete string, number, bool or null, as opposed to a struct or list (which count as concrete too).
func isLiteral(v cue.Value) bool {
	if !v.IsConcrete() {
		return false
	}
	switch v.Kind() {
	case cue.StringKind, cue.BoolKind, cue.NullKind, cue.IntKind, cue.FloatKind:
		return true
	}
	return false
}

func concrete(v cue.Value, path string) (any, error) {
	switch v.Kind() {
	case cue.StringKind:
		return v.String()
	case cue.BoolKind:
		return v.Bool()
	case cue.NullKind:
		return nil, nil
	case cue.IntKind:
		n, err := v.Int64()
		return n, err
	case cue.FloatKind:
		return v.Float64()
	}
	return nil, fmt.Errorf("%s: a value of this kind cannot be in a MongoDB validator", label(path))
}

func text(v cue.Value, path string) (string, error) {
	s, err := v.String()
	if err != nil {
		return "", fmt.Errorf("%s: a pattern must be a string: %w", label(path), err)
	}
	return s, nil
}

func numeric(v cue.Value, path string) (any, error) {
	if v.Kind() == cue.IntKind {
		n, err := v.Int(nil)
		if err != nil {
			return nil, fmt.Errorf("%s: %w", label(path), err)
		}
		if n.IsInt64() {
			return n.Int64(), nil
		}
		return new(big.Float).SetInt(n), nil
	}
	f, err := v.Float64()
	if err != nil {
		return nil, fmt.Errorf("%s: a bound must be a number: %w", label(path), err)
	}
	return f, nil
}

// union: a disjunction of literals is an enum, of types is a list of bsonTypes, of anything else is anyOf.
func union(v cue.Value, args []cue.Value, path string, out schema) error {
	var literals, types []any
	nullLiteral, other := false, false
	parts := make([]schema, 0, len(args))
	for _, arg := range args {
		part, err := of(arg, path)
		if err != nil {
			return err
		}
		parts = append(parts, part)
		if isLiteral(arg) {
			literal, err := concrete(arg, path)
			if err != nil {
				return err
			}
			if literal == nil {
				nullLiteral = true
			} else {
				literals = append(literals, literal)
			}
			continue
		}
		bson, ok := part["bsonType"]
		if !ok || len(part) != 1 {
			other = true
			continue
		}
		switch t := bson.(type) {
		case string:
			types = append(types, t)
		case []string:
			for _, one := range t {
				types = append(types, one)
			}
		}
	}
	switch {
	case other || (len(literals) > 0 && len(types) > 0):
		out["anyOf"] = parts
	case len(types) > 0:
		if nullLiteral {
			types = append(types, "null")
		}
		out["bsonType"] = types
	default:
		if nullLiteral {
			literals = append(literals, nil)
		}
		out["enum"] = literals
	}
	return nil
}

// call: the builtins the table lists.
func call(v cue.Value, args []cue.Value, path string, out schema) error {
	name := ""
	if src := v.Source(); src != nil {
		if c, ok := src.(*ast.CallExpr); ok {
			name = exprText(c.Fun)
		}
	}
	key := map[string]string{"strings.MinRunes": "minLength", "strings.MaxRunes": "maxLength",
		"list.MinItems": "minItems", "list.MaxItems": "maxItems"}[name]
	if key == "" || len(args) != 2 {
		return refuse(path, v, "the function has no MongoDB equivalent (the ones that do: strings.MinRunes, strings.MaxRunes, list.MinItems, list.MaxItems)")
	}
	n, err := args[1].Int64()
	if err != nil {
		return fmt.Errorf("%s: %s takes a whole number: %w", label(path), name, err)
	}
	out[key] = n
	return nil
}

// merge adds part's constraints to out. Two types meet as the narrower one.
func merge(out, part schema) {
	for key, value := range part {
		if existing, ok := out[key]; ok && key == "bsonType" {
			out[key] = narrower(existing, value)
			continue
		}
		out[key] = value
	}
}

func narrower(a, b any) any {
	if _, listA := a.([]string); listA {
		return b
	}
	return a
}
