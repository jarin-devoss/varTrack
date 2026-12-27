package authz

import (
	"context"
	"errors"
	"net"
	"net/url"
	"testing"
	"time"

	"gateway-service/internal/models"
)

// An answer that has expired is used when, and only when, the platform cannot be reached.

type clock struct{ t time.Time }

func (c *clock) now() time.Time { return c.t }

func staleCache(c *clock) *cache {
	cc := newCache(60 * time.Second)
	cc.now = c.now
	return cc
}

func ask(c *cache, answer func() (string, error)) (string, error) {
	return cached(c, "gitea", "token", "repo:acme/configs", answer)
}

func TestAnExpiredAnswerIsUsedWhileThePlatformCannotBeReached(t *testing.T) {
	clk := &clock{t: time.Unix(1_000_000, 0)}
	c := staleCache(clk)
	hooked := 0
	c.onStale = func(string) { hooked++ }

	if v, err := ask(c, func() (string, error) { return "write", nil }); err != nil || v != "write" {
		t.Fatalf("first answer: %q, %v", v, err)
	}
	down := func() (string, error) {
		return "", &url.Error{Op: "Get", URL: "http://gitea", Err: &net.OpError{Op: "dial", Err: errors.New("connection refused")}}
	}

	clk.t = clk.t.Add(30 * time.Second) // still fresh: the platform is not asked
	if v, err := ask(c, func() (string, error) { t.Fatal("asked while fresh"); return "", nil }); err != nil || v != "write" {
		t.Fatalf("fresh: %q, %v", v, err)
	}

	clk.t = clk.t.Add(31 * time.Second) // 61 s: expired, and the platform is down
	if v, err := ask(c, down); err != nil || v != "write" {
		t.Fatalf("at 61 s a failing platform should get the old answer: %q, %v", v, err)
	}
	if hooked != 1 {
		t.Fatalf("the stale answer was counted %d times, want 1", hooked)
	}

	clk.t = clk.t.Add(298 * time.Second) // 359 s: the last second
	if v, err := ask(c, down); err != nil || v != "write" {
		t.Fatalf("at 359 s: %q, %v", v, err)
	}

	clk.t = clk.t.Add(2 * time.Second) // 361 s: past the 5 minutes
	if _, err := ask(c, down); err == nil {
		t.Fatal("at 361 s the error should be returned, not an answer older than 5 minutes past its expiry")
	}
}

func TestTheOldAnswerIsReplacedAsSoonAsThePlatformAnswers(t *testing.T) {
	clk := &clock{t: time.Unix(1_000_000, 0)}
	c := staleCache(clk)
	_, _ = ask(c, func() (string, error) { return "write", nil })
	clk.t = clk.t.Add(90 * time.Second)
	// the platform is back, and says the permission is gone
	if v, err := ask(c, func() (string, error) { return "read", nil }); err != nil || v != "read" {
		t.Fatalf("got %q, %v; the platform's answer is the one to use", v, err)
	}
}

func TestATokenThePlatformRejectsIsNeverAnsweredFromAnOldEntry(t *testing.T) {
	clk := &clock{t: time.Unix(1_000_000, 0)}
	c := staleCache(clk)
	_, _ = ask(c, func() (string, error) { return "write", nil })
	clk.t = clk.t.Add(90 * time.Second)
	if _, err := ask(c, func() (string, error) { return "", models.ErrTokenRejected }); !errors.Is(err, models.ErrTokenRejected) {
		t.Fatalf("got %v, want the rejection at once", err)
	}
	// ... and it is not turned into an old answer afterwards either: the rejection is what is held now
	if _, err := ask(c, func() (string, error) { return "", models.ErrTokenRejected }); !errors.Is(err, models.ErrTokenRejected) {
		t.Fatalf("got %v, want the rejection", err)
	}
}

func TestAnAnswerThatIsNotAboutReachingThePlatformIsNotHidden(t *testing.T) {
	for name, err := range map[string]error{
		"a 4xx":                      &models.PlatformStatusError{Status: 403, Detail: "forbidden"},
		"a body that does not parse": errors.New("invalid character"),
	} {
		clk := &clock{t: time.Unix(1_000_000, 0)}
		c := staleCache(clk)
		_, _ = ask(c, func() (string, error) { return "write", nil })
		clk.t = clk.t.Add(90 * time.Second)
		if _, got := ask(c, func() (string, error) { return "", err }); got == nil {
			t.Errorf("%s was answered from an old entry", name)
		}
	}
}

func TestAServerErrorAndATimeoutAreThePlatformNotBeingReached(t *testing.T) {
	for name, err := range map[string]error{
		"a 503":    &models.PlatformStatusError{Status: 503, Detail: "unavailable"},
		"a 500":    &models.PlatformStatusError{Status: 500, Detail: "boom"},
		"deadline": context.DeadlineExceeded,
	} {
		clk := &clock{t: time.Unix(1_000_000, 0)}
		c := staleCache(clk)
		_, _ = ask(c, func() (string, error) { return "write", nil })
		clk.t = clk.t.Add(90 * time.Second)
		if v, got := ask(c, func() (string, error) { return "", err }); got != nil || v != "write" {
			t.Errorf("%s: %q, %v; want the old answer", name, v, got)
		}
	}
}

func TestStaleAnswersCanBeTurnedOff(t *testing.T) {
	clk := &clock{t: time.Unix(1_000_000, 0)}
	c := staleCache(clk)
	c.staleFor = 0
	_, _ = ask(c, func() (string, error) { return "write", nil })
	clk.t = clk.t.Add(90 * time.Second)
	if _, err := ask(c, func() (string, error) { return "", &models.PlatformStatusError{Status: 503} }); err == nil {
		t.Fatal("with AUTHZ_STALE_IF_UNREACHABLE=0 the old answer must not be used")
	}
}

func TestAStaleAnswerIsLoggedOncePerPlatformPerMinute(t *testing.T) {
	clk := &clock{t: time.Unix(1_000_000, 0)}
	c := staleCache(clk)
	counted := 0
	c.onStale = func(string) { counted++ }
	_, _ = ask(c, func() (string, error) { return "write", nil })
	clk.t = clk.t.Add(90 * time.Second)
	down := func() (string, error) { return "", &models.PlatformStatusError{Status: 503} }
	for i := 0; i < 5; i++ {
		_, _ = ask(c, down)
	}
	if counted != 5 {
		t.Fatalf("counted %d, want every answer counted", counted)
	}
	first := c.loggedAt["gitea"]
	clk.t = clk.t.Add(10 * time.Second)
	_, _ = ask(c, down)
	if !c.loggedAt["gitea"].Equal(first) {
		t.Fatal("logged again within a minute")
	}
	clk.t = clk.t.Add(61 * time.Second)
	_, _ = ask(c, down)
	if c.loggedAt["gitea"].Equal(first) {
		t.Fatal("not logged again after a minute")
	}
}
