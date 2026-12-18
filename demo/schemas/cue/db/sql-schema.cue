// The database files of the tour's step 9: numbered migrations, and nothing that drops or empties without saying so.
migrations: [string]: #Migration
migrations: [!~"^[0-9]{4}_[a-z0-9_]+$"]: _|_
definitions: [string]: #Definition
definitions: [!~"^[a-z][a-z0-9_]*$"]: _|_
[!~"^(migrations|definitions)$"]: _|_

#Migration: {
	sql:         string & !=""
	destructive: *false | bool // says "this drops or empties something, and review agreed"
	transaction: *true | bool  // false only for statements Postgres refuses in one
	leaves?:     #Objects      // what the step leaves behind: found if already there, checked after it runs
	removes?:    #Objects      // what a destructive step takes away
	if !destructive {
		sql: !~"(?i)\\b(drop|truncate)\\b|\\bdelete\\s+from\\b"
	}
	// A step that drops an object says which, and it is checked before and after.
	if destructive && sql =~ "(?i)\\bdrop\\b" {
		removes: #Objects
		_named:  len(removes.tables) + len(removes.columns) + len(removes.indexes) + len(removes.constraints) + len(removes.views)
		_named:  >0
	}
}

#Objects: {
	tables:      *[] | [...#Table]
	columns:     *[] | [...#Column] // table.column
	indexes:     *[] | [...#Table]
	constraints: *[] | [...#Column] // table.constraint
	views:       *[] | [...#Table]
}

#Table:  =~"^([a-z_][a-z0-9_]*\\.)?[a-z_][a-z0-9_]*$"     // users, or billing.invoices
#Column: =~"^([a-z_][a-z0-9_]*\\.){1,2}[a-z_][a-z0-9_]*$" // users.phone, or billing.invoices.total

// A view or a function, kept as state: made again whenever the text changes. uses names what must be made first.
#Definition: #View | #Function

#View: {
	view:  string & !="" & !~"(?i)^\\s*create\\b" // the query: varTrack writes the CREATE OR REPLACE VIEW
	uses?: [...#Name]
}

#Function: {
	function: =~"(?i)^\\s*create\\s+or\\s+replace\\s+function\\s" // Postgres only
	uses?:    [...#Name]
}

#Name: =~"^[a-z][a-z0-9_]*$"
