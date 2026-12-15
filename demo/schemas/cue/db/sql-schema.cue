// The database files of the tour's step 9: numbered migrations, and nothing that drops or empties without saying so.
migrations: [string]: #Migration
migrations: [!~"^[0-9]{4}_[a-z0-9_]+$"]: _|_
[!~"^migrations$"]: _|_

#Migration: {
	sql:         string & !=""
	destructive: *false | bool // says "this drops or empties something, and review agreed"
	transaction: *true | bool  // false only for statements Postgres refuses in one
	if !destructive {
		sql: !~"(?i)\\b(drop|truncate)\\b|\\bdelete\\s+from\\b"
	}
}
