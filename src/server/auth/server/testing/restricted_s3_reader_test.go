package testing_test

import (
	"context"
	"crypto/sha256"
	"encoding/xml"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/minio/minio-go/v7/pkg/signer"
	"github.com/pachyderm/pachyderm/v2/src/auth"
	"github.com/pachyderm/pachyderm/v2/src/internal/client"
	"github.com/pachyderm/pachyderm/v2/src/server/pfs/s3"
)

func TestRestrictedS3FileReader(t *testing.T) {
	root := restrictedAuthEnv(t).PachClient
	const (
		project = "s3test"
		allowed = "reports"
		sibling = "sibling"
		subject = "robot:s3-reader"
		path    = "/report.md"
	)
	check := func(step string, err error) {
		t.Helper()
		if err != nil {
			// Transport errors can include request details. Keep diagnostics bounded.
			t.Fatalf("%s failed (%T)", step, err)
		}
	}
	check("create project", root.CreateProject(project))
	for _, repo := range []string{allowed, sibling} {
		check("create repo", root.CreateRepo(project, repo))
	}
	write := func(repo, body string) string {
		t.Helper()
		commit, err := root.StartCommit(project, repo, "master")
		check("start", err)
		check("write", root.PutFile(commit, path, strings.NewReader(body)))
		check("finish", root.FinishCommit(project, repo, "master", commit.Id))
		info, err := root.WaitCommit(project, repo, "master", commit.Id)
		check("wait", err)
		if info.Error != "" || info.Finished == nil || info.Commit.Id != commit.Id {
			t.Fatal("unexpected commit state")
		}
		return commit.Id
	}
	first := write(allowed, "first report")
	second := write(allowed, "newer report")
	other := write(sibling, "sibling report")
	if first == second {
		t.Fatal("expected a new branch head")
	}

	// Never lend the gateway a default root identity. SecretKey and requestClient
	// each receive their own copy and must select the caller from the signed request.
	base := root.WithCtx(context.Background())
	base.SetAuthToken("")
	server := httptest.NewServer(s3.Router(context.Background(), s3.NewMasterDriver(), base.WithCtx))
	t.Cleanup(server.Close)
	httpClient := server.Client()
	httpClient.Timeout = 15 * time.Second
	httpClient.CheckRedirect = func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }
	request := func(method, token, uri, payload string, want int) ([]byte, string) {
		t.Helper()
		req, err := http.NewRequest(method, server.URL+uri, strings.NewReader(payload))
		check("prepare request", err)
		if token != "" {
			req.Header.Set("X-Amz-Content-Sha256", fmt.Sprintf("%x", sha256.Sum256([]byte(payload))))
			req = signer.SignV4(*req, token, token, "", "us-east-1")
		}
		resp, err := httpClient.Do(req)
		check("request", err)
		defer resp.Body.Close()
		body, err := io.ReadAll(io.LimitReader(resp.Body, 65537))
		check("read response", err)
		if resp.StatusCode != want || len(body) > 65536 {
			t.Fatalf("unexpected S3 response (status %d, want %d, length %d)", resp.StatusCode, want, len(body))
		}
		return body, resp.Header.Get("X-Amz-Version-Id")
	}
	buckets := func(token string, want ...string) {
		t.Helper()
		body, _ := request(http.MethodGet, token, "/", "", http.StatusOK)
		var listing struct {
			XMLName xml.Name `xml:"ListAllMyBucketsResult"`
			Names   []string `xml:"Buckets>Bucket>Name"`
		}
		check("decode bucket list", xml.Unmarshal(body, &listing))
		slices.Sort(listing.Names)
		if !slices.Equal(listing.Names, want) {
			t.Fatal("unexpected visible buckets")
		}
	}
	// Pin the bucket itself. The versionId query alone does not select the PFS commit.
	bucket := "master." + allowed + "." + project
	peer := "master." + sibling + "." + project
	pinned := "/" + first + "." + bucket + path
	foreign := "/" + other + "." + peer + path
	read := func(token, uri, version, want string) {
		t.Helper()
		body, got := request(http.MethodGet, token, uri, "", http.StatusOK)
		if string(body) != want || got != version {
			t.Fatal("unexpected report content or version")
		}
	}
	checkDenial := func(body []byte, uri, code, message string) {
		t.Helper()
		var failure struct {
			XMLName                 xml.Name `xml:"Error"`
			Code, Resource, Message string
		}
		check("decode denial", xml.Unmarshal(body, &failure))
		if failure.Code != code || failure.Resource != uri || (message != "" && failure.Message != message) {
			t.Fatal("unexpected S3 denial")
		}
	}
	denied := func(token, uri string, status int, code, message string) {
		t.Helper()
		body, _ := request(http.MethodGet, token, uri, "", status)
		checkDenial(body, uri, code, message)
	}
	// The gateway maps a PFS ListFile denial to an S3 InternalError. Require
	// the exact subject, resource and permission to rule out generic failures.
	noGrant := func(token, uri, repo string) {
		t.Helper()
		want := &auth.ErrNotAuthorized{
			Subject: subject, Resource: client.NewRepo(project, repo).AuthResource(),
			Required: []auth.Permission{auth.Permission_REPO_LIST_FILE},
		}
		denied(token, uri, http.StatusInternalServerError, "InternalError", want.Error())
	}

	issue := func(principal string) string {
		t.Helper()
		reply, err := root.GetRobotToken(root.Ctx(), &auth.GetRobotTokenRequest{Robot: principal, Ttl: 300})
		check("issue robot session", err)
		return reply.Token
	}
	role := func(roles ...string) {
		t.Helper()
		check("set reader role", root.ModifyRepoRoleBinding(root.Ctx(), project, allowed, subject, roles))
	}
	revoke := func(token string) {
		t.Helper()
		_, err := root.RevokeAuthToken(root.Ctx(), &auth.RevokeAuthTokenRequest{Token: token})
		check("revoke robot session", err)
	}

	denied("", pinned, http.StatusForbidden, "AccessDenied", "Access Denied")
	token := issue(subject)
	role(auth.RepoFileReaderRole)
	buckets(token, bucket)
	read(token, pinned, first, "first report")
	read(token, "/"+second+"."+bucket+path, second, "newer report")
	noGrant(token, foreign, sibling)

	// Use the mutable branch for both identities. A pinned commit can reject
	// writes for reasons unrelated to the caller's role.
	target := "/" + bucket + path
	const replacement = "writer control"
	checkHead := func(version, content string) {
		t.Helper()
		info, err := root.WaitCommit(project, allowed, "master", "")
		check("wait for branch head", err)
		if version == "" || info.Commit.Id != version || info.Error != "" || info.Finished == nil {
			t.Fatal("unexpected branch version or state")
		}
		var got strings.Builder
		check("read head by commit", root.GetFile(info.Commit, path, &got))
		if got.String() != content {
			t.Fatal("unexpected branch content")
		}
	}
	wantWriteDenial := &auth.ErrNotAuthorized{
		Subject: subject, Resource: client.NewRepo(project, allowed).AuthResource(),
		Required: []auth.Permission{auth.Permission_REPO_WRITE},
	}
	for _, op := range []struct{ method, payload string }{
		{http.MethodPut, replacement},
		{http.MethodDelete, ""},
	} {
		body, _ := request(op.method, token, target, op.payload, http.StatusInternalServerError)
		checkDenial(body, target, "InternalError", wantWriteDenial.Error())
		checkHead(second, "newer report")
	}

	// Positive controls use a distinct, short-lived writer on the exact
	// same object, never the root identity over HTTP.
	const writerSubject = "robot:s3-writer"
	writer := issue(writerSubject)
	check("grant writer", root.ModifyRepoRoleBinding(root.Ctx(), project, allowed, writerSubject, []string{auth.RepoWriterRole}))
	_, written := request(http.MethodPut, writer, target, replacement, http.StatusOK)
	if written == second {
		t.Fatal("writer did not advance branch")
	}
	checkHead(written, replacement)
	request(http.MethodDelete, writer, target, "", http.StatusNoContent)
	deleted, err := root.WaitCommit(project, allowed, "master", "")
	check("wait for writer deletion", err)
	if deleted.Commit.Id == written || deleted.Finished == nil || deleted.Error != "" {
		t.Fatal("unexpected deletion commit")
	}
	files, err := root.ListFileAll(deleted.Commit, "/")
	check("list deletion commit", err)
	if len(files) != 0 {
		t.Fatal("writer deletion left a file")
	}
	check("remove writer grant", root.ModifyRepoRoleBinding(root.Ctx(), project, allowed, writerSubject, nil))
	revoke(writer)
	read(token, "/"+second+"."+bucket+path, second, "newer report")

	role()
	buckets(token)
	noGrant(token, pinned, allowed)
	role(auth.RepoFileReaderRole)
	read(token, pinned, first, "first report")

	// Leave the grant in place to isolate session revocation from role removal.
	revoke(token)
	denied(token, pinned, http.StatusForbidden, "InvalidAccessKeyId", "")
	denied(token, "/", http.StatusForbidden, "InvalidAccessKeyId", "")
	fresh := issue(subject)
	read(fresh, pinned, first, "first report")
	role()
	revoke(fresh)
}
