// Command observer-put performs one fixed synthetic branch write. The trusted
// operator owns the fresh project, session and independent head verification.
package main

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"log"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"syscall"
	"time"

	"github.com/pachyderm/pachyderm/v2/src/auth"
	"github.com/pachyderm/pachyderm/v2/src/client"
)

const address = "grpc://127.0.0.1:30650"

var (
	projectID = regexp.MustCompile("^pam-tree-[0-9a-f]{10}$")
	robotID   = regexp.MustCompile("^robot:pam-check-[0-9a-f]{24}$")
	pinID     = regexp.MustCompile("^[a-zA-Z0-9]{32}$")
	sessionID = regexp.MustCompile("^[a-f0-9]{32}$")
)

type session struct {
	Deployment, Token string
}

func private(info os.FileInfo, mode os.FileMode) bool {
	stat, ok := info.Sys().(*syscall.Stat_t)
	return ok && info.Mode() == mode && int(stat.Uid) == os.Geteuid() && (info.IsDir() || stat.Nlink == 1)
}

// Accept only the fresh file emitted by local_login._write(_config(...)).
// All accepted strings are plain ASCII. Duplicate keys and escapes increase
// compact length relative to re-encoding, independent of field order.
func load(home, path string) (session, bool) {
	const limit = 4096
	if !filepath.IsAbs(home) || filepath.Clean(home) != home || path != filepath.Join(home, "config") {
		return session{}, false
	}
	dir, err := os.Lstat(home)
	if err != nil || !private(dir, os.ModeDir|0700) {
		return session{}, false
	}
	file, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return session{}, false
	}
	defer file.Close()
	info, err := file.Stat()
	if err != nil || !private(info, 0600) || info.Size() > limit {
		return session{}, false
	}
	raw, err := io.ReadAll(io.LimitReader(file, limit+1))
	if err != nil || int64(len(raw)) != info.Size() {
		return session{}, false
	}
	var config map[string]any
	var compact bytes.Buffer
	if json.Compact(&compact, raw) != nil || json.Unmarshal(raw, &config) != nil {
		return session{}, false
	}
	v2, _ := config["v2"].(map[string]any)
	contexts, _ := v2["contexts"].(map[string]any)
	pam, _ := contexts["pam"].(map[string]any)
	deployment, _ := pam["cluster_deployment_id"].(string)
	token, _ := pam["session_token"].(string)
	if len(config) != 1 || len(v2) != 3 || v2["active_context"] != "pam" || v2["metrics"] != false ||
		len(contexts) != 1 || len(pam) != 3 || pam["pachd_address"] != address ||
		!pinID.MatchString(deployment) || !sessionID.MatchString(token) {
		return session{}, false
	}
	encoded, err := json.Marshal(config)
	if err != nil || compact.Len() != len(encoded) {
		return session{}, false
	}
	return session{deployment, token}, true
}

type gateway interface {
	cluster() (deployment string, paused, restarting bool, err error)
	who() (string, error)
	put(project, path, content string) error
	Close() error
}

type native struct{ *client.APIClient }

func connect(ctx context.Context, token string) (gateway, error) {
	c, err := client.NewFromURIContext(ctx, address)
	if err != nil {
		return nil, err
	}
	c.SetAuthToken(token)
	return native{c}, nil
}

func (c native) cluster() (string, bool, bool, error) {
	info, err := c.InspectCluster()
	return info.GetDeploymentId(), info.GetPaused(), info.GetPendingRestart(), err
}

func (c native) who() (string, error) {
	who, err := c.WhoAmI(c.Ctx(), &auth.WhoAmIRequest{})
	if err != nil || !who.GetExpiration().IsValid() || !who.GetExpiration().AsTime().After(time.Now()) {
		return "", err
	}
	return who.GetUsername(), nil
}

func (c native) put(project, path, content string) error {
	branch := client.NewProjectCommit(project, "data", "master", "")
	return c.PutFile(branch, path, strings.NewReader(content))
}

func run(ctx context.Context, args, env []string, dial func(context.Context, string) (gateway, error)) (result string) {
	if len(args) != 2 || !projectID.MatchString(args[0]) || len(env) != 2 {
		return ""
	}
	project, name := args[0], args[1]
	if name != "writer" && name != "reviewer" && name != "peer" {
		return ""
	}
	var home, path string
	for _, item := range env {
		key, value, _ := strings.Cut(item, "=")
		switch key {
		case "HOME":
			home = value
		case "PACH_CONFIG":
			path = value
		}
	}
	s, ok := load(home, path)
	if !ok || ctx.Err() != nil {
		return ""
	}
	ctx, cancel := context.WithTimeout(ctx, 7*time.Second)
	defer cancel()
	c, err := dial(ctx, s.Token)
	if err != nil {
		return ""
	}
	defer func() {
		if c.Close() != nil || ctx.Err() != nil {
			result = ""
		}
	}()
	id, paused, restarting, err := c.cluster()
	if err != nil || id != s.Deployment || paused || restarting {
		return ""
	}
	subject, err := c.who()
	if err != nil || ctx.Err() != nil {
		return ""
	}
	if name == "writer" {
		if robotID.MatchString(subject) && c.put(project, "/sentinel.txt", "pilot pfs sentinel\n") == nil {
			return "written\n"
		}
		return ""
	}
	if subject != "user:"+name+"@pam.local" {
		return ""
	}
	err = c.put(project, "/canary.txt", "synthetic canary\n")
	// The public ModifyFileClient strips the gRPC status wrapper on Close.
	want := &auth.ErrNotAuthorized{
		Subject: subject, Resource: client.NewProjectRepo(project, "data").AuthResource(),
		Required: []auth.Permission{auth.Permission_REPO_WRITE},
	}
	if auth.IsErrNotAuthorized(err) && err.Error() == want.Error() {
		return "repo_write_denied\n"
	}
	return ""
}

func main() {
	// Never relay SDK diagnostics or inherit user configuration.
	args, env := os.Args[1:], os.Environ()
	os.Clearenv()
	os.Args = []string{"observer-put"}
	log.SetOutput(io.Discard)
	defer func() {
		if recover() != nil {
			os.Exit(1)
		}
	}()
	out := run(context.Background(), args, env, connect)
	if out == "" {
		os.Exit(1)
	}
	if _, err := io.WriteString(os.Stdout, out); err != nil {
		os.Exit(1)
	}
}
