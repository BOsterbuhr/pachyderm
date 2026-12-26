package testing_test

import (
	"context"
	"crypto/sha256"
	"encoding/xml"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"regexp"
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
	write := func(project, repo, body string) string {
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
	first := write(project, allowed, "first report")
	second := write(project, allowed, "newer report")
	other := write(project, sibling, "sibling report")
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
		const limit = 16 * 1024
		body, err := io.ReadAll(io.LimitReader(resp.Body, limit+1))
		check("read response", err)
		if resp.StatusCode != want || len(body) > limit || (resp.ContentLength >= 0 && int64(len(body)) != resp.ContentLength) {
			t.Fatalf("unexpected S3 response (status %d, want %d, length %d)", resp.StatusCode, want, len(body))
		}
		if resp.StatusCode >= 400 {
			text := string(body)
			if strings.Contains(text, auth.RobotPrefix) || strings.Contains(text, "REPO_") ||
				(token != "" && strings.Contains(text, token)) || len(resp.Header.Values("X-Amz-Version-Id")) != 0 {
				t.Fatal("S3 error exposed private authorization or version details")
			}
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
	requestID := regexp.MustCompile("^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$")
	checkDenial := func(body []byte, uri, code, message string) {
		t.Helper()
		var failure struct {
			XMLName                 xml.Name `xml:"Error"`
			Code, Message, Resource string
			RequestID               string `xml:"RequestId"`
		}
		check("decode denial", xml.Unmarshal(body, &failure))
		if failure.Code != code || failure.Resource != uri || (message != "" && failure.Message != message) {
			t.Fatal("unexpected S3 denial")
		}
		if code == "AccessDenied" {
			// Match the pinned s2 envelope. Unmarshal alone ignores duplicate
			// fields, attributes and extra content rejected by the Python probe.
			want, err := xml.Marshal(failure)
			check("encode expected denial", err)
			if !requestID.MatchString(failure.RequestID) || string(body) != xml.Header+string(want) {
				t.Fatal("unexpected access denial envelope")
			}
		}
	}
	denied := func(token, uri string, status int, code, message string) {
		t.Helper()
		body, _ := request(http.MethodGet, token, uri, "", status)
		checkDenial(body, uri, code, message)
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
	denied(token, foreign, http.StatusForbidden, "AccessDenied", "Access Denied")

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
	// A generic 403 is also returned for anonymous callers. Bracket each
	// signed denial with a private, pinned read in a separate project, so
	// neither identity gains repo permissions in the target project.
	const receipts = "receipts"
	check("create receipt project", root.CreateProject(receipts))
	for _, name := range []string{"viewer", "peer"} {
		principal := "robot:s3-" + name
		if name == "viewer" {
			_, err := root.ModifyRoleBinding(root.Ctx(), &auth.ModifyRoleBindingRequest{
				Principal: principal, Resource: client.NewProject(project).AuthResource(),
				Roles: []string{auth.ProjectViewerRole},
			})
			check("grant project viewer", err)
		}
		check("create receipt repo", root.CreateRepo(receipts, name))
		content := name + " receipt"
		version := write(receipts, name, content)
		uri := "/" + version + ".master." + name + "." + receipts + path
		check("grant private receipt", root.ModifyRepoRoleBinding(root.Ctx(), receipts, name, principal, []string{auth.RepoFileReaderRole}))
		session := issue(principal)
		caller := base.WithCtx(context.Background())
		caller.SetAuthToken(session)
		proveSession := func() {
			t.Helper()
			who, err := caller.WhoAmI(caller.Ctx(), &auth.WhoAmIRequest{})
			check("authenticate observer", err)
			if who.Username != principal || who.Expiration == nil {
				t.Fatal("unexpected observer identity or lifetime")
			}
			denied("", uri, http.StatusForbidden, "AccessDenied", "Access Denied")
			read(session, uri, version, content)
		}
		proveSession()
		denied(session, pinned, http.StatusForbidden, "AccessDenied", "Access Denied")
		createErr := caller.CreateRepo(project, "canary")
		wantCreate := &auth.ErrNotAuthorized{
			Subject: principal, Resource: client.NewProject(project).AuthResource(),
			Required: []auth.Permission{auth.Permission_PROJECT_CREATE_REPO},
		}
		if !auth.IsErrNotAuthorized(createErr) || createErr.Error() != "failed to create repo: "+wantCreate.Error() {
			t.Fatal("expected native observer repo creation denial")
		}
		repos, err := root.ListRepo()
		check("check project inventory", err)
		var names []string
		for _, info := range repos {
			if info.Repo.Project.Name == project {
				names = append(names, info.Repo.Name)
			}
		}
		slices.Sort(names)
		if !slices.Equal(names, []string{allowed, sibling}) {
			t.Fatal("unexpected target repository inventory")
		}
		const canary, payload = "/canary.txt", "synthetic canary\n"
		branch := client.NewCommit(project, allowed, "master", "")
		err = caller.PutFile(branch, canary, strings.NewReader(payload))
		want := &auth.ErrNotAuthorized{
			Subject: principal, Resource: branch.Repo.AuthResource(), Required: []auth.Permission{auth.Permission_REPO_WRITE},
		}
		if !auth.IsErrNotAuthorized(err) || err.Error() != want.Error() {
			t.Fatal("expected native observer write denial")
		}
		checkHead(second, "newer report")
		object := "/" + bucket + canary
		body, _ := request(http.MethodPut, session, object, payload, http.StatusForbidden)
		checkDenial(body, object, "AccessDenied", "Access Denied")
		checkHead(second, "newer report")
		proveSession()
		revoke(session)
		check("remove receipt grant", root.ModifyRepoRoleBinding(root.Ctx(), receipts, name, principal, nil))
		if name == "viewer" {
			_, err := root.ModifyRoleBinding(root.Ctx(), &auth.ModifyRoleBindingRequest{
				Principal: principal, Resource: client.NewProject(project).AuthResource(),
			})
			check("remove project viewer", err)
		}
	}
	for _, op := range []struct{ method, payload string }{
		{http.MethodPut, replacement},
		{http.MethodDelete, ""},
	} {
		body, _ := request(op.method, token, target, op.payload, http.StatusForbidden)
		checkDenial(body, target, "AccessDenied", "Access Denied")
		checkHead(second, "newer report")
	}

	// Positive controls use a distinct, short-lived writer on the exact
	// same object, never the root identity over HTTP.
	const writerSubject = "robot:s3-writer"
	writer := issue(writerSubject)
	check("grant writer", root.ModifyRepoRoleBinding(root.Ctx(), project, allowed, writerSubject, []string{auth.RepoWriterRole}))
	reply, written := request(http.MethodPut, writer, target, replacement, http.StatusOK)
	if len(reply) != 0 || written == second {
		t.Fatal("unexpected writer response or unchanged branch")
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
	// An authorized lookup of the deleted key must remain distinguishable
	// from a permission failure. The earlier commit is still readable.
	denied(token, target, http.StatusNotFound, "NoSuchKey", "The specified key does not exist.")
	read(token, "/"+second+"."+bucket+path, second, "newer report")

	role()
	buckets(token)
	denied(token, pinned, http.StatusForbidden, "AccessDenied", "Access Denied")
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
