// Command openshell is a one-shot synthetic VM check for the local pilot.
package main

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/signal"
	"path/filepath"
	"reflect"
	"regexp"
	"runtime/debug"
	"syscall"
	"time"

	v1 "github.com/ai-openshell/sdk-go/openshell/v1"
	"github.com/ai-openshell/sdk-go/openshell/v1/types"
)

const (
	version   = "0.1.10"
	endpoint  = "https://127.0.0.1:17671"
	workspace = "default"
	image     = "docker.io/library/python@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2"
	check     = `import os,sys
if (os.getuid(), os.getgid()) != (1500,1500): sys.exit(71)
if any(k.startswith(("PACH", "KUBE", "AWS_", "OPENAI_", "ANTHROPIC_")) for k in os.environ): sys.exit(72)
if any(os.path.lexists(p) for p in ("/pfs","/var/run/docker.sock","/var/run/secrets/kubernetes.io")): sys.exit(73)
print("pam-smoke-ok")`
)

var (
	idPattern  = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$`)
	errConfig  = errors.New("expected private local pam-vm mTLS registration")
	errGateway = errors.New("gateway health, version or VM driver mismatch")
	errCleanup = errors.New("cleanup unconfirmed, preserve marker and inspect before retrying")
)

// Do not use active gateway discovery or a system fallback. In 0.1.10 the
// gateway helper rejects mtls, while v1.NewClient supports explicit key pairs.
func config(home string) (v1.Config, error) {
	var empty v1.Config
	if !filepath.IsAbs(home) || filepath.Clean(home) != home || home == "/" {
		return empty, errConfig
	}
	dir := filepath.Join(home, ".config", "openshell", "gateways", "pam-vm")
	base := filepath.Join(dir, "mtls")
	meta := filepath.Join(dir, "metadata.json")
	tls := &v1.TLSConfig{CAFile: filepath.Join(base, "ca.crt"), CertFile: filepath.Join(base, "tls.crt"), KeyFile: filepath.Join(base, "tls.key")}
	for _, path := range []string{home, filepath.Join(home, ".config"), filepath.Join(home, ".config", "openshell"), filepath.Dir(dir), dir, base, meta, tls.CAFile, tls.CertFile, tls.KeyFile} {
		st, err := os.Lstat(path)
		file := path == meta || path == tls.CAFile || path == tls.CertFile || path == tls.KeyFile
		if err != nil || st.Sys().(*syscall.Stat_t).Uid != uint32(os.Geteuid()) ||
			(file && (!st.Mode().IsRegular() || st.Size() > 65536 || st.Sys().(*syscall.Stat_t).Nlink != 1)) ||
			(!file && !st.IsDir()) || st.Mode().Perm()&0022 != 0 ||
			((path == home || path == tls.KeyFile) && st.Mode().Perm()&0077 != 0) {
			return empty, errConfig
		}
	}
	var info struct {
		Name     string `json:"name"`
		Endpoint string `json:"gateway_endpoint"`
		Auth     string `json:"auth_mode"`
		Remote   bool   `json:"is_remote"`
	}
	raw, err := os.ReadFile(meta)
	if err != nil || json.Unmarshal(raw, &info) != nil || info.Name != "pam-vm" || info.Endpoint != endpoint || info.Remote || info.Auth != "mtls" {
		return empty, errConfig
	}
	return v1.Config{Address: endpoint, TLS: tls}, nil
}

func policy() *v1.SandboxPolicy {
	return &v1.SandboxPolicy{
		Version: 1,
		Filesystem: &v1.FilesystemPolicy{
			ReadOnly:  []string{"/bin", "/usr", "/lib", "/lib64", "/etc", "/dev/urandom"},
			ReadWrite: []string{"/tmp", "/dev/null"},
		},
		Process:  &v1.ProcessPolicy{RunAsUser: "1500", RunAsGroup: "1500"},
		Landlock: &v1.LandlockPolicy{Compatibility: "hard_requirement"},
	}
}

func spec() *v1.SandboxSpec {
	return &v1.SandboxSpec{
		Template:      &v1.SandboxTemplate{Image: image, Resources: map[string]any{"limits": map[string]any{"cpu": "1", "memory": "256Mi"}}},
		RestartPolicy: v1.SandboxRestartNever,
		Command:       []string{"/usr/bin/sleep", "180"},
		Policy:        policy(),
	}
}

type attempt struct{ Name, Nonce, ID string }

func randomHex(n int) string {
	b := make([]byte, n)
	rand.Read(b)
	return hex.EncodeToString(b)
}

func (a attempt) owns(s *v1.Sandbox) bool {
	return s != nil && s.Name == a.Name && s.Workspace == workspace && s.Labels["pam-attempt"] == a.Nonce &&
		idPattern.MatchString(s.ID) && (a.ID == "" || s.ID == a.ID)
}

func gateway(ctx context.Context, c v1.ClientInterface) error {
	info, err := c.Health().GetGatewayInfo(ctx)
	want := v1.ComputeDriverInfo{Name: "vm", DriverName: "openshell-driver-vm", DriverVersion: version}
	if err != nil || info == nil || info.Status != v1.ServiceStatusHealthy || info.Version != version ||
		len(info.ComputeDrivers) != 1 || info.ComputeDrivers[0] != want {
		return errGateway
	}
	return nil
}

func verify(ctx context.Context, c v1.ClientInterface, a attempt) (uint32, error) {
	s, err := c.Sandboxes().Get(ctx, workspace, a.Name)
	if err != nil || !a.owns(s) || s.DeletionTimestamp != nil || s.CreatedFromWorkloadTemplate != nil ||
		s.Status.Phase != v1.SandboxReady || s.Spec.RestartPolicy != v1.SandboxRestartNever ||
		s.Spec.Template == nil || s.Spec.Template.Image != image || len(s.Spec.Providers) != 0 ||
		s.Spec.TTY || len(s.Spec.Environment) != 0 || len(s.Spec.Template.Environment) != 0 ||
		!reflect.DeepEqual(s.Spec.Command, spec().Command) ||
		s.Status.RestartCount != 0 || s.Status.CurrentPolicyVersion == 0 {
		return 0, errors.New("unexpected sandbox identity, image or readiness")
	}
	if adm := s.Status.ConfigurationAdmission; adm != nil && adm.State != types.ConfigurationAdmissionAccepted {
		return 0, errors.New("configuration admission not accepted")
	}
	cfg, err := c.Config().GetSandbox(ctx, workspace, a.Name)
	if err != nil || cfg == nil || cfg.PolicySource != v1.PolicySourceSandbox ||
		cfg.PolicyVersion != s.Status.CurrentPolicyVersion || !reflect.DeepEqual(cfg.Policy, policy()) {
		return 0, errors.New("effective sandbox policy mismatch")
	}
	providers, err := c.Sandboxes().ListAllProviders(ctx, workspace, a.Name)
	if err != nil || len(providers) != 0 {
		return 0, errors.New("expected no attached providers")
	}
	return cfg.PolicyVersion, nil
}

// The 0.1.10 delete API addresses a name. This check requires the dedicated
// single-operator gateway. A different owner or a failed read never permits deletion.
func dispose(c v1.ClientInterface, a attempt) error {
	ctx, cancel := context.WithTimeout(context.Background(), 35*time.Second)
	defer cancel()
	if a.ID == "" || gateway(ctx, c) != nil {
		return errCleanup
	}
	s, err := c.Sandboxes().Get(ctx, workspace, a.Name)
	if err != nil || !a.owns(s) {
		return errCleanup
	}
	result, err := c.Sandboxes().Delete(ctx, workspace, a.Name)
	if err != nil || result == nil || result.SandboxID != a.ID ||
		(result.Outcome != v1.DeletionCompleted && result.Outcome != v1.DeletionAccepted) {
		return errCleanup
	}
	for {
		_, err = c.Sandboxes().Get(ctx, workspace, a.Name)
		if v1.IsNotFound(err) {
			rows, listErr := c.Sandboxes().ListAll(ctx, workspace)
			if listErr != nil {
				return errCleanup
			}
			for _, row := range rows {
				if row == nil || row.Name == "" || row.Name == a.Name || row.ID == a.ID || !idPattern.MatchString(row.ID) {
					return errCleanup
				}
			}
			return nil
		}
		if err != nil {
			return errCleanup
		}
		select {
		case <-ctx.Done():
			return errCleanup
		case <-time.After(300 * time.Millisecond):
		}
	}
}

// Persist the unique ownership label before any remote mutation. A lost
// Create reply is ambiguous. The marker is left for the operator to reconcile.
func saveMarker(home string, a attempt) (string, error) {
	// Match LiveOpenShell.reap so recovery can verify an interrupted attempt.
	path := filepath.Join(home, a.Name+".pending")
	var id *string
	if a.ID != "" {
		id = &a.ID
	}
	state := map[string]any{
		"name": a.Name, "nonce": a.Nonce, "id": id,
		"gateway": map[string]string{"gateway": "pam-vm", "endpoint": endpoint, "version": version, "driver": "vm", "workspace": workspace},
	}
	var f *os.File
	var err error
	if id == nil {
		f, err = os.OpenFile(path, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0600)
	} else {
		f, err = os.CreateTemp(home, ".sdk-pending-*")
	}
	if err != nil {
		return "", err
	}
	if id != nil {
		defer os.Remove(f.Name())
	}
	err = json.NewEncoder(f).Encode(state)
	if err == nil {
		err = f.Sync()
	}
	if e := f.Close(); err == nil {
		err = e
	}
	if err != nil {
		return "", err
	}
	if id != nil {
		if err = os.Rename(f.Name(), path); err != nil {
			return "", err
		}
	}
	dir, err := os.Open(home)
	if err != nil {
		return "", err
	}
	defer dir.Close()
	return path, dir.Sync()
}

func smoke(ctx context.Context, c v1.ClientInterface, home string) (err error) {
	a := attempt{Name: "pam-" + randomHex(8)[:15], Nonce: randomHex(16)}
	if err = gateway(ctx, c); err != nil {
		return err
	}
	marker, err := saveMarker(home, a)
	if err != nil {
		return errors.New("could not persist ownership marker")
	}
	fmt.Fprintln(os.Stderr, "Attempt", a.Name)
	created, err := c.Sandboxes().Create(ctx, workspace, a.Name, spec(), v1.WithLabels(map[string]string{"pam-attempt": a.Nonce}))
	if err != nil || !a.owns(created) {
		return errors.New("creation unconfirmed, preserve marker for reconciliation")
	}
	a.ID = created.ID
	defer func() {
		if dispose(c, a) != nil || os.Remove(marker) != nil {
			err = errors.Join(err, errCleanup)
		}
	}()
	if _, err = saveMarker(home, a); err != nil {
		return errors.New("could not persist sandbox ID")
	}
	ready, err := c.Sandboxes().WaitReady(ctx, workspace, a.Name)
	if err != nil || !a.owns(ready) {
		return errors.New("sandbox readiness unconfirmed")
	}
	revision, err := verify(ctx, c, a)
	if err != nil {
		return err
	}
	deadline, stop := context.WithTimeout(ctx, 20*time.Second)
	defer stop()
	out, err := c.Exec().Run(deadline, workspace, a.Name, []string{"/usr/bin/env", "python3", "-I", "-B", "-S", "-c", check}, v1.ExecOptions{NoLoginShell: true, WorkDir: "/tmp"})
	if err != nil || out == nil || out.ExitCode != 0 || len(out.Stderr) != 0 || string(out.Stdout) != "pam-smoke-ok\n" {
		return errors.New("fixed command unconfirmed")
	}
	after, err := verify(ctx, c, a)
	if err != nil || after != revision {
		return errors.New("post-execution policy verification failed")
	}
	return nil
}

func pinnedSDK() bool {
	info, ok := debug.ReadBuildInfo()
	if !ok {
		return false
	}
	for _, m := range info.Deps {
		if m.Path == "github.com/ai-openshell/sdk-go" {
			return m.Version == "v"+version && m.Replace == nil
		}
	}
	return false
}

func run() error {
	if len(os.Args) != 3 || (os.Args[1] != "--check-gateway" && os.Args[1] != "--synthetic-only") {
		return errors.New("choose --check-gateway or --synthetic-only and supply the private pilot home")
	}
	if !pinnedSDK() {
		return errors.New("expected SDK v0.1.10 without replacement")
	}
	home := os.Args[2]
	cfg, err := config(home)
	if err != nil {
		return err
	}
	client, err := v1.NewClient(cfg)
	if err != nil {
		return errConfig
	}
	defer client.Close()
	signals, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if os.Args[1] == "--check-gateway" {
		ctx, cancel := context.WithTimeout(signals, 10*time.Second)
		defer cancel()
		return gateway(ctx, client)
	}
	ctx, cancel := context.WithTimeout(signals, 170*time.Second)
	defer cancel()
	return smoke(ctx, client, home)
}

func main() {
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
	if os.Args[1] == "--check-gateway" {
		fmt.Println("OpenShell 0.1.10 gateway and VM driver verified")
		return
	}
	fmt.Println("OpenShell 0.1.10 VM command and inventory deletion verified")
}
