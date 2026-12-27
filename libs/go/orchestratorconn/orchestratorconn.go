// Package orchestratorconn is how varTrack's Go services dial the orchestrator: every address the name resolves to
// gets a connection and each call goes to the next one, and a call that did not reach a server is made again.
//
// gRPC keeps one connection to one address by default. A Kubernetes Service balances connections, not calls, so a
// gateway holding one connection sends everything to one API pod, and when that pod dies every call fails until the
// connection is made again. With a headless Service the name resolves to every API pod, and round robin spreads the
// calls over all of them; a pod that dies costs the calls that were in flight, which are made again on another.
package orchestratorconn

import "strings"

// ServiceConfig is the gRPC service config of a connection to the orchestrator.
//
// UNAVAILABLE is what a call gets when it did not reach a server (the connection was refused or lost before the
// request was handled), so making it again cannot queue a task twice. A deadline is not retried: the server may
// have the call.
const ServiceConfig = `{
  "loadBalancingConfig": [{"round_robin": {}}],
  "methodConfig": [{
    "name": [{}],
    "retryPolicy": {
      "maxAttempts": 3,
      "initialBackoff": "0.2s",
      "maxBackoff": "1s",
      "backoffMultiplier": 2,
      "retryableStatusCodes": ["UNAVAILABLE"]
    }
  }]
}`

// Target is the address to dial for ORCHESTRATOR_ADDR: "host:port" is resolved through DNS, so a name with several
// addresses gets a connection to each; an address that names a resolver already ("dns:///", "unix:", "passthrough:///")
// is left alone.
func Target(addr string) string {
	if strings.Contains(addr, "://") || strings.HasPrefix(addr, "unix:") {
		return addr
	}
	return "dns:///" + addr
}
