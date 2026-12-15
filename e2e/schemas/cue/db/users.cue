// db/users.cue: one document of the users collection.
email!:      string & =~"^[^@]+@[^@]+$"
name?:       string
age?:        int & >=0 & <=150
role?:       "admin" | "member"
tags?:       [...string]
created_at?: string @bson(date)
address?: {
	city!: string
	zip?:  string
}
