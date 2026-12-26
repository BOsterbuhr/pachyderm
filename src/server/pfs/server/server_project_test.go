package server

import (
	"context"
	"errors"
	"fmt"
	"slices"
	"strings"
	"testing"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	"github.com/pachyderm/pachyderm/v2/src/auth"
	"github.com/pachyderm/pachyderm/v2/src/internal/grpcutil"
	"github.com/pachyderm/pachyderm/v2/src/internal/transactionenv"
	"github.com/pachyderm/pachyderm/v2/src/internal/transactionenv/txncontext"
	"github.com/pachyderm/pachyderm/v2/src/pfs"
)

// Model a viewer on one project and a single directly granted repo on another.
// As in evaluateRoleBindingInTransaction, spec reads are implicitly authorized.
type metadataAuth struct {
	PFSAuth
	viewer  string
	reader  string
	failure error
}

func (m *metadataAuth) GetPermissionsInTransaction(_ context.Context, _ *txncontext.TransactionContext, req *auth.GetPermissionsRequest) (*auth.GetPermissionsResponse, error) {
	if m.failure != nil {
		return nil, m.failure
	}
	if req.Resource.Type != auth.ResourceType_PROJECT {
		return nil, errors.New("expected project lookup")
	}
	switch req.Resource.Name {
	case "missing":
		return nil, &auth.ErrNoRoleBinding{Resource: req.Resource}
	case m.viewer:
		return &auth.GetPermissionsResponse{
			Roles:       []string{auth.ProjectViewerRole},
			Permissions: []auth.Permission{auth.Permission_PROJECT_LIST_REPO},
		}, nil
	}
	return &auth.GetPermissionsResponse{}, nil
}

func (m *metadataAuth) checkProject(name string) error {
	if name == m.viewer {
		return nil
	}
	r := (&pfs.Project{Name: name}).AuthResource()
	if name == "missing" {
		return &auth.ErrNoRoleBinding{Resource: r}
	}
	return &auth.ErrNotAuthorized{Resource: r}
}

func (m *metadataAuth) CheckRepoIsAuthorizedInTransaction(_ context.Context, _ *txncontext.TransactionContext, repo *pfs.Repo, permissions ...auth.Permission) error {
	if m.failure != nil {
		return m.failure
	}
	if !slices.Equal(permissions, []auth.Permission{auth.Permission_REPO_READ}) {
		return errors.New("wrong permission")
	}
	r := repo.AuthResource()
	if r.Type == auth.ResourceType_SPEC_REPO || m.reader == r.Name {
		return nil
	}
	if repo.Name == "missing" {
		return &auth.ErrNoRoleBinding{Resource: r}
	}
	return &auth.ErrNotAuthorized{Resource: r}
}

func TestPFSMetadataVisibility(t *testing.T) {
	ctx := context.Background()
	access := &metadataAuth{viewer: "approved", reader: "files/report"}
	s := &apiServer{env: Env{Auth: access, RestrictMetadata: true}}
	for _, tc := range []struct {
		project, repo         string
		viewProject, viewRepo bool
	}{
		{"approved", "report", true, true},
		{"files", "report", false, true},
		{"files", "sibling", false, false},
		{"foreign", "report", false, false},
		{"missing", "report", false, false},
		{"files", "missing", false, false},
	} {
		t.Run(tc.project+"/"+tc.repo, func(t *testing.T) {
			project := &pfs.Project{Name: tc.project}
			info, err := s.projectMetadataAuth(ctx, nil, project)
			if err != nil || (info != nil) != tc.viewProject {
				t.Fatalf("project visible %v, err %v", info != nil, err)
			}
			if info != nil && !slices.Equal(info.Permissions, []auth.Permission{auth.Permission_PROJECT_LIST_REPO}) {
				t.Fatal("viewer gained data access")
			}
			for _, kind := range []string{pfs.UserRepoType, pfs.SpecRepoType, pfs.MetaRepoType} {
				repo := &pfs.Repo{Project: project, Name: tc.repo, Type: kind}
				ok, err := s.hasProjectAccess(ctx, nil, repo, access.checkProject)
				if err != nil || ok != tc.viewRepo || repo.Type != kind {
					t.Errorf("%s repo visible %v, err %v, type after check %s", kind, ok, err, repo.Type)
				}
			}
		})
	}
}

func TestPFSMetadataRevocationAndFailure(t *testing.T) {
	ctx := context.Background()
	access := &metadataAuth{viewer: "approved"}
	s := &apiServer{env: Env{Auth: access, RestrictMetadata: true}}
	project := &pfs.Project{Name: "approved"}
	repo := &pfs.Repo{Project: project, Name: "report", Type: pfs.SpecRepoType}
	access.viewer = ""
	if visible, err := s.hasProjectAccess(ctx, nil, repo, access.checkProject); err != nil || visible {
		t.Fatalf("revoked spec visibility %v, err %v", visible, err)
	}
	for _, failure := range []error{auth.ErrNotActivated, context.Canceled} {
		access.failure = failure
		if info, err := s.projectMetadataAuth(ctx, nil, project); info != nil || !errors.Is(err, failure) {
			t.Fatalf("project lookup accepted a failed permission check: %v", err)
		}
		if visible, err := s.hasProjectAccess(ctx, nil, repo, access.checkProject); visible || !errors.Is(err, failure) {
			t.Fatalf("repo lookup accepted a failed permission check: %v", err)
		}
	}
	access.failure = nil
	s.env.RestrictMetadata = false
	if visible, err := s.hasProjectAccess(ctx, nil, repo, access.checkProject); !visible || err != nil {
		t.Fatalf("default spec behavior changed: %v", err)
	}
}

func TestPFSMetadataInspectProjectV2Denial(t *testing.T) {
	// Inject an error at the transaction readiness barrier without opening a database.
	s := &apiServer{env: Env{RestrictMetadata: true}, txnEnv: transactionenv.New()}
	inspect := func(cause error) error {
		t.Helper()
		ctx, cancel := context.WithCancelCause(context.Background())
		cancel(cause)
		response, err := s.InspectProjectV2(ctx, &pfs.InspectProjectV2Request{Project: &pfs.Project{Name: "foreign"}})
		if response != nil || err == nil {
			t.Fatalf("expected only an error, got %v, %v", response, err)
		}
		return err
	}
	const want = "project metadata access denied"
	err := inspect(fmt.Errorf("transaction: %w", errProjectMetadataDenied))
	if status.Code(err) != codes.PermissionDenied || grpcutil.ScrubGRPC(err).Error() != want {
		t.Fatalf("unexpected public project denial: %v", err)
	}
	other := status.Error(codes.PermissionDenied, "different denial")
	if err := inspect(other); !errors.Is(err, other) || !strings.Contains(err.Error(), "could not inspect project") {
		t.Fatalf("lost context on unrelated denial: %v", err)
	}
}
