package handlers

import (
	"maps"
	"net/http"
	"testing"
)

func TestASenderCannotSetVarTracksOwnHeaders(t *testing.T) {
	h := http.Header{}
	h.Set("X-Gitea-Event", "push")
	h.Set("X-VarTrack-Trigger", "ui")
	h.Set("x-vartrack-preview", "1")
	h["X-VARTRACK-TRIGGER"] = []string{"cli"} // a key that was never put in its canonical form

	got := flattenHeaders(h)
	if want := map[string]string{"X-Gitea-Event": "push"}; !maps.Equal(got, want) {
		t.Fatalf("forwarded %v, want %v", got, want)
	}
}
