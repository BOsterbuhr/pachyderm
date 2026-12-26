package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"fmt"
	"io"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/pachyderm/pachyderm/v2/src/admin"
	"github.com/pachyderm/pachyderm/v2/src/auth"
	"github.com/pachyderm/pachyderm/v2/src/pfs"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/types/known/emptypb"
)

const (
	cliHash     = "3db9569977885538ff3180c8ad52d74584f0e59f5ab2da6c73a0fec2a8d9b31a"
	cliRevision = "23ebd2e584d49fcefac989a76971d35ec025db9b"
	cliProject  = "pam-tree-0123456789"
	cliReceipt  = "pam-d-9876543210"
	cliToken    = "00000000000000000000000000000000"
	cliCommit   = "aaaaaaaabbbb4ccc8dddeeeeeeeeeeee"
	cliPeer     = "user:peer@pam.local"
	cliWarning  = `WARNING: Could not inspect project "default": rpc error: code = PermissionDenied desc = project metadata access denied`
)

type cliAdmin struct{ admin.UnimplementedAPIServer }

// Model the project's contribution to InspectCluster warnings only. The
// server ignores anonymous authentication errors but warns a signed-in peer
// whose current project is hidden, even with an explicit --project target.
func (cliAdmin) InspectCluster(ctx context.Context, req *admin.InspectClusterRequest) (*admin.ClusterInfo, error) {
	v := req.GetClientVersion()
	if v.Canonical() != "v2.12.2-pam.23ebd2e584d4" || v.GetGitCommit() != cliRevision || v.GetGitTreeModified() != "false" {
		return nil, status.Error(codes.InvalidArgument, "unexpected client version")
	}
	info := &admin.ClusterInfo{DeploymentId: "aabbccddaabbccddaabbccddaabbccdd", WarningsOk: true}
	current := req.GetCurrentProject().GetName()
	credential, _ := auth.GetAuthToken(ctx)
	switch {
	case credential == "" && current == "default", credential == cliToken && current == cliReceipt:
	case credential == cliToken && current == "default":
		info.Warnings = []string{cliWarning}
	default:
		return nil, status.Error(codes.InvalidArgument, "unexpected current project")
	}
	return info, nil
}

type cliAuth struct{ auth.UnimplementedAPIServer }

func (cliAuth) WhoAmI(ctx context.Context, _ *auth.WhoAmIRequest) (*auth.WhoAmIResponse, error) {
	if credential, _ := auth.GetAuthToken(ctx); credential != "" {
		return nil, status.Error(codes.InvalidArgument, "expected anonymous call")
	}
	return nil, auth.ErrNotSignedIn
}

type cliPFS struct{ pfs.UnimplementedAPIServer }

func cliScope(ctx context.Context, project string) bool {
	credential, _ := auth.GetAuthToken(ctx)
	return credential == cliToken && project == cliProject
}

func (cliPFS) InspectProjectV2(ctx context.Context, req *pfs.InspectProjectV2Request) (*pfs.InspectProjectV2Response, error) {
	if !cliScope(ctx, req.GetProject().GetName()) {
		return nil, status.Error(codes.InvalidArgument, "unexpected project")
	}
	return nil, status.Error(codes.PermissionDenied, "project metadata access denied")
}

func (cliPFS) InspectRepo(ctx context.Context, req *pfs.InspectRepoRequest) (*pfs.RepoInfo, error) {
	if !cliScope(ctx, req.GetRepo().GetProject().GetName()) || req.GetRepo().GetName() != "data" {
		return nil, status.Error(codes.InvalidArgument, "unexpected repo")
	}
	return nil, status.Error(codes.PermissionDenied, "repo metadata access denied")
}

func (cliPFS) GetFile(req *pfs.GetFileRequest, stream pfs.API_GetFileServer) error {
	file := req.GetFile()
	repo := file.GetCommit().GetRepo()
	if !cliScope(stream.Context(), repo.GetProject().GetName()) || repo.GetName() != "data" ||
		file.GetPath() != "/report.md" || file.GetCommit().GetId() != cliCommit {
		return status.Error(codes.InvalidArgument, "unexpected file")
	}
	denied := &auth.ErrNotAuthorized{Subject: cliPeer, Resource: repo.AuthResource(), Required: []auth.Permission{auth.Permission_REPO_READ}}
	return status.Error(codes.PermissionDenied, "get file: "+denied.Error())
}

func (cliPFS) CreateRepo(ctx context.Context, req *pfs.CreateRepoRequest) (*emptypb.Empty, error) {
	project := req.GetRepo().GetProject()
	if !cliScope(ctx, project.GetName()) || req.GetRepo().GetName() != "canary" || req.Update {
		return nil, status.Error(codes.InvalidArgument, "unexpected create")
	}
	denied := &auth.ErrNotAuthorized{Subject: cliPeer, Resource: project.AuthResource(), Required: []auth.Permission{auth.Permission_PROJECT_CREATE_REPO}}
	return nil, status.Error(codes.PermissionDenied, "failed to create repo: "+denied.Error())
}

// TestObserverCLI exercises the actual pinned Darwin ARM64 CLI against
// synthetic gRPC errors. It never reads a user profile or contacts pachd.
func TestObserverCLI(t *testing.T) {
	path := os.Getenv("PAM_OBSERVER_PACHCTL")
	if path == "" {
		t.Skip("set PAM_OBSERVER_PACHCTL to the pinned local CLI to test stderr compatibility")
	}
	info, err := os.Lstat(path)
	if err != nil || !filepath.IsAbs(path) || !info.Mode().IsRegular() || info.Size() > 256<<20 {
		t.Fatal("expected absolute path to a regular CLI binary")
	}
	f, err := os.Open(path)
	if err != nil {
		t.Fatal("cannot read CLI")
	}
	defer f.Close()
	// Execute only the bytes we hashed, even if the original path changes.
	path = filepath.Join(t.TempDir(), "pachctl")
	staged, err := os.OpenFile(path, os.O_CREATE|os.O_WRONLY|os.O_EXCL, 0700)
	if err != nil {
		t.Fatal("cannot stage CLI")
	}
	h := sha256.New()
	_, err = io.Copy(io.MultiWriter(staged, h), io.LimitReader(f, 256<<20))
	if staged.Close() != nil || err != nil || fmt.Sprintf("%x", h.Sum(nil)) != cliHash {
		t.Fatal("CLI digest mismatch")
	}
	ln, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal("cannot bind ephemeral loopback listener")
	}
	defer ln.Close()
	if ln.Addr().(*net.TCPAddr).Port <= 32767 {
		t.Fatal("unexpected low port")
	}
	svc := grpc.NewServer()
	defer svc.Stop()
	admin.RegisterAPIServer(svc, cliAdmin{})
	auth.RegisterAPIServer(svc, cliAuth{})
	pfs.RegisterAPIServer(svc, cliPFS{})
	go func() { _ = svc.Serve(ln) }()

	const (
		signed        = `,"session_token":"` + cliToken + `"`
		visible       = signed + `,"project":"` + cliReceipt + `"`
		rpc           = "rpc error: code = PermissionDenied desc = "
		projectDenied = "project metadata access denied\n"
		denial        = cliPeer + " is not authorized to perform this operation - needs permissions "
		hint          = ". Run `pachctl auth roles-for-permission` to find roles that grant a given permission.\n"
	)
	for _, tc := range []struct {
		name, settings, want string
		args                 []string
	}{
		{"anonymous", "", "error: no authentication token (try logging in)\n", []string{"auth", "whoami"}},
		{"project", visible, projectDenied, []string{"inspect", "project", cliProject, "--raw"}},
		{"repo", visible, rpc + "repo metadata access denied\n", []string{"inspect", "repo", "data", "--project", cliProject, "--raw"}},
		{"read", visible, "couldn't download /report.md from " + cliProject + "/data@" + cliCommit +
			": get file: " + denial + "[REPO_READ] on REPO " + cliProject + "/data" + hint,
			[]string{"get", "file", "data@" + cliCommit + ":/report.md", "--project", cliProject}},
		{"create", visible, rpc + "failed to create repo: " + denial + "[PROJECT_CREATE_REPO] on PROJECT " + cliProject + hint,
			[]string{"create", "repo", "canary", "--project", cliProject}},
		{"hidden-default", signed, projectDenied, []string{"inspect", "project", cliProject, "--raw"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			home := t.TempDir()
			cfg := filepath.Join(home, "config")
			raw := fmt.Sprintf(`{"v2":{"active_context":"pam","metrics":false,"contexts":{"pam":{"pachd_address":"grpc://%s"%s}}}}`, ln.Addr(), tc.settings)
			if os.WriteFile(cfg, []byte(raw), 0600) != nil {
				t.Fatal("cannot write synthetic config")
			}
			ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
			defer cancel()
			cmd := exec.CommandContext(ctx, path, append([]string{"--no-color"}, tc.args...)...)
			cmd.Env = []string{"HOME=" + home, "PACH_CONFIG=" + cfg}
			cmd.Dir = home
			var out, stderr bytes.Buffer
			cmd.Stdout, cmd.Stderr = &out, &stderr
			if err := cmd.Run(); err == nil || ctx.Err() != nil || cmd.ProcessState == nil || cmd.ProcessState.ExitCode() != 1 || out.Len() != 0 {
				t.Fatal("unexpected command outcome")
			}
			if tc.settings == signed {
				if !strings.HasSuffix(stderr.String(), cliWarning+"\n"+tc.want) {
					t.Fatal("expected default project warning before denial")
				}
			} else if stderr.String() != tc.want {
				t.Fatal("denial wrapper changed")
			}
		})
	}
}
