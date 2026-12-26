package server

import (
	"context"
	"slices"
	"strings"
	"testing"

	"github.com/pachyderm/pachyderm/v2/src/auth"
)

func TestRepoFileReaderPermissions(t *testing.T) {
	const subject = "robot:file-reader"
	want := []auth.Permission{
		auth.Permission_REPO_READ,
		auth.Permission_REPO_INSPECT_COMMIT,
		auth.Permission_REPO_LIST_COMMIT,
		auth.Permission_REPO_LIST_BRANCH,
		auth.Permission_REPO_LIST_FILE,
		auth.Permission_REPO_INSPECT_FILE,
	}
	grant, err := rolesFromRoleSlice([]string{"repoFileReader"}, auth.ResourceType_REPO)
	if err != nil {
		t.Fatal(err)
	}
	binding := &auth.RoleBinding{Entries: map[string]*auth.Roles{subject: grant}}
	requested := make(map[auth.Permission]bool)
	for number := range auth.Permission_name {
		requested[auth.Permission(number)] = true
	}
	req := newAuthorizeRequest(subject, requested, nil)
	if err := req.evaluateRoleBindingForSubject(subject, binding); err != nil {
		t.Fatal(err)
	}
	if got := req.satisfiedForResourceType(auth.ResourceType_REPO); !slices.Equal(got, want) {
		t.Fatalf("reported permissions %v, want %v", got, want)
	}
	// Check both authorization and discovery, including every pipeline and grant permission.
	for number := range auth.Permission_name {
		p := auth.Permission(number)
		allowed := slices.Contains(want, p)
		if granted := !req.permissions[p]; granted != allowed {
			t.Errorf("authorization for %v: want allowed=%t", p, allowed)
		}
		discovered := slices.ContainsFunc(rolesForPermission(p), func(r *auth.Role) bool {
			return r.Name == auth.RepoFileReaderRole
		})
		if discovered != allowed {
			t.Errorf("role discovery for %v: want listed=%t", p, allowed)
		}
	}

	reader, err := getRole(auth.RepoReaderRole)
	if err != nil {
		t.Fatal(err)
	}
	legacy := append(want, auth.Permission_REPO_ADD_PIPELINE_READER,
		auth.Permission_REPO_REMOVE_PIPELINE_READER, auth.Permission_PIPELINE_LIST_JOB)
	if !slices.Equal(reader.role.Permissions, legacy) {
		t.Errorf("repoReader permissions changed: %v", reader.role.Permissions)
	}
}

func TestRepoFileReaderBindingScope(t *testing.T) {
	role, err := getRole(auth.RepoFileReaderRole)
	if err != nil {
		t.Fatal(err)
	}
	repoOnly := []auth.ResourceType{auth.ResourceType_REPO}
	if !slices.Equal(role.role.CanBeBoundTo, repoOnly) || !slices.Equal(role.role.ReturnedFor, repoOnly) {
		t.Fatalf("unexpected resource scope: %v", role.role)
	}
	const principal = "robot:file-reader"
	// A mixed list must be rejected in full before either path touches storage.
	names := []string{auth.RepoReaderRole, auth.RepoFileReaderRole}
	s := &apiServer{}
	for number, name := range auth.ResourceType_name {
		if auth.ResourceType(number) == auth.ResourceType_REPO {
			continue
		}
		t.Run(name, func(t *testing.T) {
			resource := &auth.Resource{Type: auth.ResourceType(number)}
			err := s.CreateRoleBindingInTransaction(context.Background(), nil, principal, names, resource)
			if err == nil || !strings.Contains(err.Error(), "cannot be bound") {
				t.Errorf("create binding: got %v, want scope error", err)
			}
			err = s.setUserRoleBindingInTransaction(context.Background(), nil, resource, principal, names)
			if err == nil || !strings.Contains(err.Error(), "cannot be bound") {
				t.Errorf("update binding: got %v, want scope error", err)
			}
		})
	}

	for _, rt := range []auth.ResourceType{auth.ResourceType_CLUSTER, auth.ResourceType_PROJECT, auth.ResourceType_REPO} {
		if _, err := rolesFromRoleSlice([]string{auth.RepoReaderRole}, rt); err != nil {
			t.Errorf("repoReader binding on %v: %v", rt, err)
		}
		if grant, err := rolesFromRoleSlice(nil, rt); err != nil || grant != nil {
			t.Errorf("remove binding on %v: got %v, %v", rt, grant, err)
		}
	}
}
