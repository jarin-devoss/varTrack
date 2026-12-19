// Suite 33's file: what a values table holds. The port is optional, so a sync can drop it and see the row go.
{
	app: {
		name:     string
		replicas: int & >=1 & <=100
		...
	}
	database: {
		host:  string
		port?: int
		...
	}
	...
}
