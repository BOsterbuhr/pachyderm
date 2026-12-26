package main

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/pachyderm/pachyderm/v2/src/auth"
)

const (
	project  = "pam-tree-0123456789"
	pin      = "0123456789abcdef0123456789ABCDEF"
	token    = "abcdef0123456789abcdef0123456789"
	reviewer = "user:reviewer@pam.local"
	peer     = "user:peer@pam.local"
	writer   = "robot:pam-check-0123456789abcdef01234567"
	config   = `{"v2": {"active_context": "pam", "metrics": false, "contexts": {"pam": {"pachd_address": "grpc://127.0.0.1:30650", "cluster_deployment_id": "` + pin + `", "session_token": "` + token + `"}}}}`
)

func fixture(t *testing.T, data string) []string {
	t.Helper()
	home := t.TempDir()
	path := filepath.Join(home, "config")
	if os.Chmod(home, 0700) != nil || os.WriteFile(path, []byte(data), 0600) != nil {
		t.Fatal("could not create private synthetic fixture")
	}
	return []string{"PACH_CONFIG=" + path, "HOME=" + home}
}

type fake struct {
	id, user, calls                      string
	paused, restarting                   bool
	inspectErr, whoErr, putErr, closeErr error
	beforePut                            func()
	write                                [3]string
}

func (f *fake) dial(ctx context.Context, credential string) (gateway, error) {
	f.calls += "dial "
	deadline, bounded := ctx.Deadline()
	if !bounded || time.Until(deadline) > 7*time.Second || credential != token {
		return nil, errors.New("unexpected client settings")
	}
	return f, nil
}
func (f *fake) cluster() (string, bool, bool, error) {
	f.calls += "inspect "
	return f.id, f.paused, f.restarting, f.inspectErr
}
func (f *fake) who() (string, error) {
	f.calls += "who "
	if f.beforePut != nil {
		f.beforePut()
	}
	return f.user, f.whoErr
}
func (f *fake) put(p, path, body string) error {
	f.calls += "put "
	f.write = [3]string{p, path, body}
	return f.putErr
}
func (f *fake) Close() error {
	f.calls += "close"
	return f.closeErr
}

func denial(user string) error {
	return &auth.ErrNotAuthorized{
		Subject: user, Resource: &auth.Resource{Type: auth.ResourceType_REPO, Name: project + "/data"},
		Required: []auth.Permission{auth.Permission_REPO_WRITE},
	}
}

func TestOneBoundedWrite(t *testing.T) {
	env := fixture(t, config)
	for _, tc := range []struct {
		name, user, path, body, out string
		err                         error
	}{
		{"writer", writer, "/sentinel.txt", "pilot pfs sentinel\n", "written\n", nil},
		{"reviewer", reviewer, "/canary.txt", "synthetic canary\n", "repo_write_denied\n", errors.New(denial(reviewer).Error())},
		{"peer", peer, "/canary.txt", "synthetic canary\n", "repo_write_denied\n", denial(peer)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := fake{id: pin, user: tc.user, putErr: tc.err}
			out := run(context.Background(), []string{project, tc.name}, env, f.dial)
			if out != tc.out || f.calls != "dial inspect who put close" || f.write != [3]string{project, tc.path, tc.body} {
				t.Fatalf("unexpected result or write sequence %q", f.calls)
			}
		})
	}
}

func TestRefuseBeforeWrite(t *testing.T) {
	env := fixture(t, config)
	fail := errors.New("synthetic transport error")
	for _, f := range []fake{
		{id: "other", user: reviewer}, {id: pin, user: reviewer, paused: true}, {id: pin, user: reviewer, restarting: true},
		{id: pin, user: reviewer, inspectErr: fail}, {id: pin, user: reviewer, whoErr: fail},
		{id: pin, user: peer}, {id: pin, user: writer}, {id: pin, user: "pach:root"},
	} {
		if run(context.Background(), []string{project, "reviewer"}, env, f.dial) != "" || strings.Contains(f.calls, "put") || !strings.HasSuffix(f.calls, "close") {
			t.Fatal("unsafe attempt or session left open")
		}
	}
	for _, user := range []string{reviewer, "pach:root", writer + "a", "robot:pam-check-OTHER"} {
		f := fake{id: pin, user: user}
		if run(context.Background(), []string{project, "writer"}, env, f.dial) != "" || strings.Contains(f.calls, "put") {
			t.Fatal("unexpected writer accepted")
		}
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	f := fake{id: pin, user: writer, beforePut: cancel}
	if run(ctx, []string{project, "writer"}, env, f.dial) != "" || strings.Contains(f.calls, "put") {
		t.Fatal("write after cancellation")
	}
}

func TestNoAmbiguousReceiptOrRetry(t *testing.T) {
	env := fixture(t, config)
	msg := denial(reviewer).Error()
	for _, err := range []error{
		nil, context.DeadlineExceeded, errors.New("repo metadata access denied"), denial(peer),
		errors.New(strings.Replace(msg, "REPO_WRITE", "REPO_READ", 1)),
		errors.New(strings.Replace(msg, "/data", "/other", 1)),
		errors.New("unrelated: " + msg), errors.New(msg + " extra"),
	} {
		f := fake{id: pin, user: reviewer, putErr: err}
		if run(context.Background(), []string{project, "reviewer"}, env, f.dial) != "" || f.calls != "dial inspect who put close" {
			t.Fatal("unexpected observer receipt or retry")
		}
	}
	for _, f := range []fake{{id: pin, user: writer, putErr: denial(writer)}, {id: pin, user: writer, closeErr: context.Canceled}} {
		if run(context.Background(), []string{project, "writer"}, env, f.dial) != "" || f.calls != "dial inspect who put close" {
			t.Fatal("unexpected writer receipt or retry")
		}
	}
}

func TestInvalidInputNeverDials(t *testing.T) {
	assertBlocked := func(args, env []string) {
		t.Helper()
		f := fake{}
		if run(context.Background(), args, env, f.dial) != "" || f.calls != "" {
			t.Fatal("invalid input reached client")
		}
	}
	env := fixture(t, config)
	args := []string{project, "peer"}
	for _, invalid := range [][]string{nil, {"default", "peer"}, {project + "0", "writer"}, {project, "admin"}, {project, "peer", "extra"}} {
		assertBlocked(invalid, env)
	}
	assertBlocked(args, append(env, "PACH_TOKEN=unexpected"))
	assertBlocked(args, env[:1])
	assertBlocked(args, []string{env[0] + "-other", env[1]})
	for _, raw := range []string{
		strings.Replace(config, address, "grpc://localhost:30650", 1), strings.Replace(config, "pam", "other", 1),
		strings.Replace(config, pin, "short", 1), strings.Replace(config, token, "invalid", 1),
		strings.Replace(config, "false", "true", 1), strings.Replace(config, "false", `false, "metrics": false`, 1),
		strings.Replace(config, "false", `false, "extra": true`, 1), config + "{}", config + strings.Repeat(" ", 4096),
	} {
		assertBlocked(args, fixture(t, raw))
	}
	path := strings.TrimPrefix(env[0], "PACH_CONFIG=")
	if os.Chmod(path, 0644) != nil {
		t.Fatal("chmod fixture")
	}
	assertBlocked(args, env)
	if os.Chmod(path, 0600) != nil || os.Chmod(filepath.Dir(path), 0755) != nil {
		t.Fatal("chmod fixture")
	}
	assertBlocked(args, env)
	if os.Chmod(filepath.Dir(path), 0700) != nil || os.Rename(path, path+".real") != nil || os.Symlink(path+".real", path) != nil {
		t.Fatal("symlink fixture")
	}
	assertBlocked(args, env)
}
