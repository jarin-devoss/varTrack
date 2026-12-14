// The MongoDB file of the tour's step 9: collections with their indexes and validators, and data migrations.
collections?: [string]: #Collection
collections?: [!~"^[a-z][a-z0-9_]*$"]: _|_
migrations?: [string]: #Migration
migrations?: [!~"^[0-9]{4}_[a-z0-9_]+$"]: _|_
[!~"^(collections|migrations)$"]: _|_

#Collection: {
	indexes?: [string]: #Index
	indexes?: [!~"^[a-z][a-z0-9_]*$"]: _|_
	validator?: {
		required?: [...string]
		properties?: [string]: bsonType: #BsonType | [...#BsonType]
	}
}

#Index: {
	keys: [_, ...] & [...{field: string & =~"^[A-Za-z_][A-Za-z0-9_.]*$", order: 1 | -1}]
	unique?:               bool
	sparse?:               bool
	expire_after_seconds?: int & >=60
	force?:                bool // says "rebuild it, though that can block writes"
}

#Migration: {
	collection: string
	filter: {...}
	update: close({$set?: {...}, $unset?: {...}, $inc?: {...}, $rename?: {...}})
}

#BsonType: "string" | "int" | "long" | "double" | "bool" | "date" | "objectId" | "array" | "object" | "null"
