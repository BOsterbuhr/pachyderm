package main

import (
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	v1 "github.com/ai-openshell/sdk-go/openshell/v1"
	"github.com/ai-openshell/sdk-go/openshell/v1/types"
)

func TestPrivateRegistration(t *testing.T) {
	const registration = `{"name":"pam-vm","gateway_endpoint":"https://127.0.0.1:17671","auth_mode":"mtls","is_remote":false}`
	for _, tc := range []struct{ from, to string }{
		{"", ""}, {"pam-vm", "other"}, {"https:", "http:"}, {"127.0.0.1", "localhost"}, {"17671", "17670"}, {"mtls", "none"}, {"false", "true"}, {"symlink", ""}, {"public", ""},
	} {
		t.Run("change-"+tc.from, func(t *testing.T) {
			home := t.TempDir()
			if err := os.Chmod(home, 0700); err != nil {
				t.Fatal(err)
			}
			dir := filepath.Join(home, ".config", "openshell", "gateways", "pam-vm")
			tls := filepath.Join(dir, "mtls")
			if err := os.MkdirAll(tls, 0700); err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(filepath.Join(dir, "metadata.json"), []byte(strings.Replace(registration, tc.from, tc.to, 1)), 0600); err != nil {
				t.Fatal(err)
			}
			for _, name := range []string{"ca.crt", "tls.crt", "tls.key"} {
				if err := os.WriteFile(filepath.Join(tls, name), []byte("fixture"), 0600); err != nil {
					t.Fatal(err)
				}
			}
			key := filepath.Join(tls, "tls.key")
			switch tc.from {
			case "symlink":
				if err := os.Remove(key); err != nil {
					t.Fatal(err)
				}
				if err := os.Symlink("tls.crt", key); err != nil {
					t.Fatal(err)
				}
			case "public":
				if err := os.Chmod(key, 0644); err != nil {
					t.Fatal(err)
				}
			}
			cfg, err := config(home)
			if tc.from != "" {
				if !errors.Is(err, errConfig) {
					t.Fatal("accepted invalid registration")
				}
			} else if err != nil || cfg.Address != endpoint || cfg.TLS == nil || cfg.TLS.KeyFile != key || cfg.TLS.CAFile != filepath.Join(tls, "ca.crt") || cfg.TLS.CertFile != filepath.Join(tls, "tls.crt") {
				t.Fatal("invalid config", err)
			}
		})
	}
}

// Embedding unimplemented SDK methods makes any unexpected RPC fail the test.
type fixture struct {
	v1.ClientInterface
	t     *testing.T
	fault string
	guest *v1.Sandbox
	calls []string
}
type health struct {
	v1.HealthInterface
	*fixture
}
type inventory struct {
	v1.SandboxInterface
	*fixture
}
type configuration struct {
	v1.ConfigInterface
	*fixture
}
type executor struct {
	v1.ExecInterface
	*fixture
}

func (f *fixture) Health() v1.HealthInterface     { return health{nil, f} }
func (f *fixture) Sandboxes() v1.SandboxInterface { return inventory{nil, f} }
func (f *fixture) Config() v1.ConfigInterface     { return configuration{nil, f} }
func (f *fixture) Exec() v1.ExecInterface         { return executor{nil, f} }
func (f *fixture) log(call string)                { f.calls = append(f.calls, call) }
func (h health) GetGatewayInfo(context.Context) (*v1.GatewayInfo, error) {
	h.log("health")
	info := &v1.GatewayInfo{Status: v1.ServiceStatusHealthy, Version: "0.1.10", ComputeDrivers: []v1.ComputeDriverInfo{{Name: "vm", DriverName: "openshell-driver-vm", DriverVersion: "0.1.10"}}}
	switch h.fault {
	case "wrong-version":
		info.Version = "0.1.11"
	case "wrong-driver":
		info.ComputeDrivers[0].Name = "docker"
	case "extra-driver":
		info.ComputeDrivers = append(info.ComputeDrivers, v1.ComputeDriverInfo{})
	}
	return info, nil
}
func (s inventory) Create(_ context.Context, ws, name string, request *v1.SandboxSpec, opts ...v1.CreateOption) (*v1.Sandbox, error) {
	s.log("create")
	labels := types.ApplyCreateOptions(opts)
	if ws != "default" || !strings.HasPrefix(name, "pam-") || len(labels.Labels()["pam-attempt"]) != 32 || len(labels.ServiceExposures()) != 0 || !reflect.DeepEqual(request, spec()) {
		s.t.Fatal("unsafe request")
	}
	s.guest = &v1.Sandbox{ID: "vm-1", Name: name, Workspace: ws, Spec: *request, Labels: labels.Labels(), Status: v1.SandboxStatus{Phase: v1.SandboxReady, CurrentPolicyVersion: 1}}
	if s.fault == "lost-create" {
		return nil, context.DeadlineExceeded
	}
	return s.guest, nil
}
func (s inventory) WaitReady(context.Context, string, string, ...v1.WaitOptions) (*v1.Sandbox, error) {
	s.log("wait")
	switch s.fault {
	case "cancel":
		return nil, context.Canceled
	case "replaced":
		s.guest.ID = "vm-2"
	case "owner":
		s.guest.Labels["pam-attempt"] = "someone-else"
	case "image":
		s.guest.Spec.Template.Image = "unknown"
	}
	return s.guest, nil
}
func (s inventory) Get(context.Context, string, string) (*v1.Sandbox, error) {
	s.log("get")
	if s.guest == nil {
		return nil, &v1.StatusError{Code: v1.ErrorNotFound}
	}
	return s.guest, nil
}
func (s inventory) ListAllProviders(context.Context, string, string, ...v1.ListOptions) ([]*v1.Provider, error) {
	s.log("providers")
	if s.fault == "provider" {
		return []*v1.Provider{{}}, nil
	}
	return nil, nil
}
func (s inventory) ListAll(context.Context, string, ...v1.ListOptions) ([]*v1.Sandbox, error) {
	s.log("list")
	if s.fault == "still-listed" {
		return []*v1.Sandbox{{ID: "vm-1", Name: "renamed"}}, nil
	}
	return nil, nil
}
func (s inventory) Delete(ctx context.Context, ws, name string, _ ...v1.DeleteOptions) (*v1.DeletionResult, error) {
	s.log("delete")
	if ctx.Err() != nil || s.guest == nil || name != s.guest.Name || ws != s.guest.Workspace {
		s.t.Fatal("unsafe delete")
	}
	result := &v1.DeletionResult{Outcome: v1.DeletionAccepted, SandboxID: s.guest.ID}
	s.guest = nil
	if s.fault == "receipt" {
		result.SandboxID = "different"
	}
	return result, nil
}
func (c configuration) GetSandbox(context.Context, string, string) (*v1.SandboxConfig, error) {
	c.log("policy")
	p := policy()
	if c.fault == "policy" {
		p.Filesystem.ReadWrite = append(p.Filesystem.ReadWrite, "/")
	}
	return &v1.SandboxConfig{Policy: p, PolicySource: v1.PolicySourceSandbox, PolicyVersion: c.guest.Status.CurrentPolicyVersion}, nil
}
func (e executor) Run(_ context.Context, ws, name string, command []string, opts ...v1.ExecOptions) (*v1.ExecResult, error) {
	e.log("exec")
	if ws != workspace || name != e.guest.Name || !reflect.DeepEqual(command, []string{"/usr/bin/env", "python3", "-I", "-B", "-S", "-c", check}) || !reflect.DeepEqual(opts, []v1.ExecOptions{{NoLoginShell: true, WorkDir: "/tmp"}}) {
		e.t.Fatal("unexpected execution")
	}
	result := &v1.ExecResult{Stdout: []byte("pam-smoke-ok\n")}
	switch e.fault {
	case "exit":
		result.ExitCode = 71
	case "unexpected-output":
		result.Stderr = []byte("private")
	case "drift":
		e.guest.Status.CurrentPolicyVersion++
	}
	return result, nil
}

func TestLifecycle(t *testing.T) {
	for _, tc := range []struct {
		fault                    string
		execute, delete, pending bool
	}{
		{"", true, true, false},
		{"wrong-version", false, false, false}, {"wrong-driver", false, false, false}, {"extra-driver", false, false, false},
		{"lost-create", false, false, true}, {"replaced", false, false, true}, {"owner", false, false, true},
		{"cancel", false, true, false}, {"image", false, true, false}, {"policy", false, true, false}, {"provider", false, true, false},
		{"exit", true, true, false}, {"unexpected-output", true, true, false}, {"drift", true, true, false},
		{"receipt", true, true, true}, {"still-listed", true, true, true},
	} {
		t.Run("fault-"+tc.fault, func(t *testing.T) {
			home := t.TempDir()
			f := &fixture{t: t, fault: tc.fault}
			err := smoke(t.Context(), f, home)
			calls := strings.Join(f.calls, " ")
			if (err == nil) != (tc.fault == "") || (err != nil && strings.Contains(err.Error(), "private")) {
				t.Fatalf("error %v, calls %s", err, calls)
			}
			if tc.fault == "" && calls != "health create wait get policy providers exec get policy providers health get delete get list" {
				t.Fatal(calls)
			}
			if strings.Contains(calls, "exec") != tc.execute || strings.Contains(calls, "delete") != tc.delete {
				t.Fatal(calls)
			}
			files, err := os.ReadDir(home)
			if err != nil || (len(files) == 1) != tc.pending || len(files) > 1 {
				t.Fatalf("marker %v %v", files, err)
			}
			if tc.pending {
				if info, err := files[0].Info(); err != nil || info.Mode().Perm() != 0600 {
					t.Fatal("marker must remain private")
				}
				raw, err := os.ReadFile(filepath.Join(home, files[0].Name()))
				var state map[string]any
				if err != nil || json.Unmarshal(raw, &state) != nil {
					t.Fatal("missing recovery record")
				}
				var id any = "vm-1"
				if tc.fault == "lost-create" {
					id = nil
				}
				target := map[string]any{"gateway": "pam-vm", "endpoint": endpoint, "version": version, "workspace": "default", "driver": "vm"}
				if state["id"] != id || state["name"] != strings.TrimSuffix(files[0].Name(), ".pending") || len(state["nonce"].(string)) != 32 || !reflect.DeepEqual(state["gateway"], target) {
					t.Fatal("incompatible recovery record")
				}
			}
		})
	}
}
