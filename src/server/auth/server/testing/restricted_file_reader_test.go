package testing_test

import (
	"bytes"
	"context"
	"io"
	"net"
	"os"
	"regexp"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/pachyderm/pachyderm/v2/src/auth"
	"github.com/pachyderm/pachyderm/v2/src/internal/client"
	"github.com/pachyderm/pachyderm/v2/src/internal/pachconfig"
	"github.com/pachyderm/pachyderm/v2/src/internal/pctx"
	"github.com/pachyderm/pachyderm/v2/src/internal/testpachd/realenv"
	"github.com/pachyderm/pachyderm/v2/src/internal/uuid"
	"github.com/pachyderm/pachyderm/v2/src/pfs"
	"github.com/pachyderm/pachyderm/v2/src/pps"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

// restrictedAuthEnv requires a disposable network-isolated runner and fresh
// databases for each test process. Never use a developer's existing database.
func restrictedAuthEnv(t *testing.T) *realenv.RealEnv {
	t.Helper()
	if os.Getenv("PAM_ISOLATED_AUTH_TEST") != "1" {
		t.Skip("requires isolated disposable Postgres")
	}
	// Check isolation before starting realenv, which immediately migrates
	// the selected database. A fresh run ID avoids shared development DBs.
	id := os.Getenv("PAM_AUTH_RUN_ID")
	if !regexp.MustCompile("^[0-9a-f]{32}$").MatchString(id) {
		t.Fatal("expected a fresh 32-hex PAM_AUTH_RUN_ID")
	}
	interfaces, err := net.Interfaces()
	if err != nil {
		t.Fatal("cannot verify network isolation")
	}
	loopback := false
	for _, iface := range interfaces {
		if iface.Flags&net.FlagUp == 0 {
			continue
		}
		if iface.Flags&net.FlagLoopback == 0 {
			t.Fatal("isolated auth tests require loopback networking only")
		}
		loopback = true
	}
	if !loopback {
		t.Fatal("isolated auth tests require an active loopback interface")
	}
	// Keep realenv's diagnostic log in the private test directory.
	t.Setenv("TMPDIR", t.TempDir())
	env := realenv.NewRealEnv(pctx.TestContext(t), t, func(c *pachconfig.Configuration) {
		c.PostgresHost, c.PGBouncerHost = "127.0.0.1", "127.0.0.1"
		c.PostgresPort, c.PGBouncerPort = 5432, 5432
		c.PostgresUser, c.PostgresPassword = "postgres", ""
		c.PostgresDBName, c.IdentityServerDatabase = "pamtest_"+id, "pamidentity_"+id
		c.PFSRestrictMetadata = true
	})
	root := env.PachClient
	token := uuid.NewWithoutDashes()
	if _, err := env.AuthServer.Activate(root.Ctx(), &auth.ActivateRequest{RootToken: token}); err != nil {
		t.Fatal("activate auth")
	}
	root.SetAuthToken(token)
	if _, err := root.PfsAPIClient.ActivateAuth(root.Ctx(), &pfs.ActivateAuthRequest{}); err != nil {
		t.Fatal("activate PFS auth")
	}
	if _, err := root.PpsAPIClient.ActivateAuth(root.Ctx(), &pps.ActivateAuthRequest{}); err != nil {
		t.Fatal("activate PPS auth")
	}
	return env
}

func TestRestrictedFileReader(t *testing.T) {
	root := restrictedAuthEnv(t).PachClient
	const project, repo, path = "pam-identity", "evidence-a4", "/report.md"
	const body = "Inventory: the example project has 400m free.\n"
	pr := &auth.Resource{Type: auth.ResourceType_PROJECT, Name: project}
	rr := client.NewRepo(project, repo).AuthResource()
	check := func(op string, err error) {
		t.Helper()
		if err != nil {
			t.Fatalf("%s failed (%s)", op, status.Code(err))
		}
	}
	robot := func(name string) *client.APIClient {
		t.Helper()
		resp, err := root.GetRobotToken(root.Ctx(), &auth.GetRobotTokenRequest{Robot: name, Ttl: 300})
		check("issue short-lived robot session", err)
		c := root.WithCtx(context.Background())
		c.SetAuthToken(resp.Token)
		who, err := c.WhoAmI(c.Ctx(), &auth.WhoAmIRequest{})
		check("authenticate robot", err)
		if who.Username != auth.RobotPrefix+name || who.Expiration == nil {
			t.Fatal("unexpected robot identity or lifetime")
		}
		return c
	}
	grant := func(name string, resource *auth.Resource, roles ...string) {
		t.Helper()
		_, err := root.ModifyRoleBinding(root.Ctx(), &auth.ModifyRoleBindingRequest{
			Principal: auth.RobotPrefix + name, Resource: resource, Roles: roles,
		})
		check("change scoped role", err)
	}
	check("create project", root.CreateProject(project))
	check("create repo", root.CreateRepo(project, repo))
	commit, err := root.StartCommit(project, repo, "master")
	check("start commit", err)
	check("put report", root.PutFile(commit, path, strings.NewReader(body)))
	check("finish commit", root.FinishCommit(project, repo, "master", commit.Id))
	info, err := root.WaitCommit(project, repo, "master", commit.Id)
	check("wait commit", err)
	if info.Commit.Id != commit.Id || info.Finished == nil || info.Error != "" {
		t.Fatal("report commit not successfully finished")
	}

	peer, viewer, reader := robot("peer"), robot("viewer"), robot("reader")
	grant("viewer", pr, auth.ProjectViewerRole)
	grant("reader", rr, auth.RepoFileReaderRole)
	// Inspect via the generated stubs so a missing resource or transport
	// error cannot be mistaken for an authorization denial.
	metadata := func(c *client.APIClient, projectVisible, repoVisible bool) {
		t.Helper()
		inspect := func(kind string, visible bool, err error) {
			t.Helper()
			if visible {
				check("inspect "+kind, err)
				return
			}
			if status.Code(err) != codes.PermissionDenied || status.Convert(err).Message() != kind+" metadata access denied" {
				t.Fatalf("expected explicit %s metadata denial, got %s", kind, status.Code(err))
			}
		}
		_, err := c.PfsAPIClient.InspectProject(c.Ctx(), &pfs.InspectProjectRequest{Project: client.NewProject(project)})
		inspect("project", projectVisible, err)
		// pachctl uses V2. A hidden project and an unknown name must return
		// the same public error, without project defaults or a name hint.
		for _, name := range []string{project, "pam-missing"} {
			info, err := c.PfsAPIClient.InspectProjectV2(c.Ctx(), &pfs.InspectProjectV2Request{Project: client.NewProject(name)})
			visible := name == project && projectVisible
			inspect("project", visible, err)
			if visible && info.GetInfo().GetProject().GetName() != project || !visible && info != nil {
				t.Fatal("unexpected project v2 response")
			}
		}
		_, err = c.PfsAPIClient.InspectRepo(c.Ctx(), &pfs.InspectRepoRequest{Repo: client.NewRepo(project, repo)})
		inspect("repo", repoVisible, err)
		projects, err := c.ListProject()
		check("list projects", err)
		if slices.ContainsFunc(projects, func(i *pfs.ProjectInfo) bool { return i.Project.Name == project }) != projectVisible {
			t.Fatal("project inventory disagrees with inspection")
		}
		for _, filter := range [][]*pfs.Project{nil, {client.NewProject(project)}} {
			repos, err := c.ListProjectRepo(&pfs.ListRepoRequest{Type: pfs.UserRepoType, Projects: filter})
			check("list repos", err)
			if slices.ContainsFunc(repos, func(i *pfs.RepoInfo) bool { return i.Repo.Project.Name == project && i.Repo.Name == repo }) != repoVisible {
				t.Fatal("repo inventory disagrees with inspection")
			}
		}
	}
	metadata(peer, false, false)
	metadata(viewer, true, true)
	metadata(reader, false, true)
	want := []auth.Permission{
		auth.Permission_REPO_READ,
		auth.Permission_REPO_INSPECT_COMMIT,
		auth.Permission_REPO_LIST_COMMIT,
		auth.Permission_REPO_LIST_BRANCH,
		auth.Permission_REPO_LIST_FILE,
		auth.Permission_REPO_INSPECT_FILE,
	}
	slices.Sort(want)
	readerPermissions := func() {
		t.Helper()
		perms, err := reader.GetPermissions(reader.Ctx(), &auth.GetPermissionsRequest{Resource: rr})
		check("reader permissions", err)
		slices.Sort(perms.Permissions)
		if !slices.Equal(perms.Roles, []string{auth.RepoFileReaderRole}) || !slices.Equal(perms.Permissions, want) {
			t.Fatal("unexpected file-reader grant")
		}
	}
	readerPermissions()
	read := func(c *client.APIClient, allowed bool) {
		t.Helper()
		var got bytes.Buffer
		err := c.GetFile(commit, path, &got)
		if allowed {
			check("read pinned file", err)
			if got.String() != body {
				t.Fatal("wrong pinned bytes")
			}
		} else if !auth.IsErrNotAuthorized(err) || got.Len() != 0 {
			t.Fatal("expected explicit file denial without bytes")
		}
	}
	read(peer, false)
	read(viewer, false)
	read(reader, true)
	for _, c := range []*client.APIClient{peer, viewer, reader} {
		if _, err := c.StartCommit(project, repo, "master"); !auth.IsErrNotAuthorized(err) {
			t.Fatal("expected commit creation denial")
		}
	}
	if err := reader.ModifyRepoRoleBinding(reader.Ctx(), project, repo, auth.RobotPrefix+"peer", []string{auth.RepoFileReaderRole}); !auth.IsErrNotAuthorized(err) {
		t.Fatal("expected grant modification denial")
	}
	read(peer, false)
	// Withdrawing a role should leave the same live session usable after restoration.
	grant("viewer", pr)
	metadata(viewer, false, false)
	grant("viewer", pr, auth.ProjectViewerRole)
	metadata(viewer, true, true)
	read(viewer, false)
	grant("reader", rr)
	metadata(reader, false, false)
	read(reader, false)

	// Keep the group grant intact. Only membership changes on this same
	// authenticated reader session, after its direct grant has been removed.
	const group = auth.GroupPrefix + "report-readers"
	check("grant group file access", root.ModifyRepoRoleBinding(root.Ctx(), project, repo, group, []string{auth.RepoFileReaderRole}))
	setGroups := func(groups ...string) {
		t.Helper()
		_, err := root.SetGroupsForUser(root.Ctx(), &auth.SetGroupsForUserRequest{Username: auth.RobotPrefix + "reader", Groups: groups})
		check("change reader membership", err)
	}
	read(reader, false)
	setGroups(group)
	readerPermissions()
	metadata(reader, false, true)
	read(reader, true)
	setGroups()
	metadata(reader, false, false)
	read(reader, false)
	grant("reader", rr, auth.RepoFileReaderRole)
	read(reader, true)
	// Revoke the credential while its role is still valid.
	revoked, err := root.RevokeAuthToken(root.Ctx(), &auth.RevokeAuthTokenRequest{Token: reader.AuthToken()})
	check("revoke reader", err)
	if revoked.Number != 1 {
		t.Fatal("unexpected revoked token count")
	}
	if _, err := reader.WhoAmI(reader.Ctx(), &auth.WhoAmIRequest{}); !auth.IsErrBadToken(err) {
		t.Fatal("revoked identity accepted or unavailable")
	}
	var got bytes.Buffer
	if err := reader.GetFile(commit, path, &got); !auth.IsErrBadToken(err) || got.Len() != 0 {
		t.Fatal("revoked file access not denied")
	}
	read(root, true)

	checkRestrictedPPS(t, root, robot("pipeline-observer"), viewer, project)
}

// realenv links native PFS and PPS handlers but has no Kubernetes workers.
// Verify propagation to a job record, without waiting for transform execution.
func checkRestrictedPPS(t *testing.T, root, observer, viewer *client.APIClient, project string) {
	t.Helper()
	const input, output = "reports", "review-notes"
	const image = "docker.io/library/busybox@sha256:73aaf090f3d85aa34ee199857f03fa3a95c8ede2ffd4cc2cdb5b94e566b11662"
	check := func(step string, err error) {
		t.Helper()
		if err != nil {
			t.Fatalf("%s failed (%s)", step, status.Code(err))
		}
	}
	check("create pipeline input", root.CreateRepo(project, input))
	check("create pipeline", root.CreatePipeline(project, output, image,
		[]string{"cp", "/pfs/reports/report.md", "/pfs/out/report.md"}, nil,
		&pps.ParallelismSpec{Constant: 1}, client.NewPFSInput(project, input, "/*"), "master", false))
	pipeline, err := root.InspectPipeline(project, output, true)
	check("inspect control pipeline", err)
	spec := pipeline.GetSpecCommit()
	specRepo := client.NewSystemRepo(project, output, pfs.SpecRepoType)
	if pipeline.GetPipeline().String() != client.NewPipeline(project, output).String() ||
		spec.GetId() == "" || spec.GetRepo().String() != specRepo.String() ||
		pipeline.Version != 1 || pipeline.AuthToken != "" || pipeline.GetDetails().GetInput().GetPfs().GetRepo() != input {
		t.Fatal("unexpected control pipeline")
	}
	commit, err := root.StartCommit(project, input, "master")
	check("start input", err)
	check("write input", root.PutFile(commit, "/report.md", strings.NewReader("Synthetic report.\n")))
	check("finish input", root.FinishCommit(project, input, "master", commit.Id))
	finished, err := root.WaitCommit(project, input, "master", commit.Id)
	check("wait for input", err)
	if finished.GetCommit().GetId() != commit.Id || finished.Finished == nil || finished.Error != "" {
		t.Fatal("unexpected input state")
	}

	// Unknown and hidden names must have identical public failures, even
	// when the caller asks for details, ancestry, or named history.
	pipelineResult := func(info *pps.PipelineInfo, err error, allowed bool) {
		t.Helper()
		if !allowed {
			if info != nil || status.Code(err) != codes.PermissionDenied || status.Convert(err).Message() != "pipeline metadata access denied" {
				t.Fatal("expected uniform named pipeline denial")
			}
			return
		}
		check("read named pipeline", err)
		if info.GetPipeline().String() != pipeline.Pipeline.String() || info.GetAuthToken() != "" ||
			info.GetSpecCommit().GetId() != spec.Id || info.GetVersion() != 1 {
			t.Fatal("unexpected named pipeline")
		}
	}
	listHistory := func(c *client.APIClient, scope, name string, allowed bool, set *pfs.CommitSet) {
		t.Helper()
		history := int64(-1)
		if set != nil {
			history = 0
		}
		stream, err := c.PpsAPIClient.ListPipeline(c.Ctx(), &pps.ListPipelineRequest{
			Pipeline: client.NewPipeline(scope, name), History: history, CommitSet: set,
		})
		if err != nil {
			pipelineResult(nil, err, allowed)
			return
		}
		info, err := stream.Recv()
		pipelineResult(info, err, allowed)
		if allowed {
			if _, err := stream.Recv(); err != io.EOF {
				t.Fatal("unexpected named history length")
			}
		}
	}
	named := func(c *client.APIClient, scope, name string, allowed bool) {
		t.Helper()
		for _, target := range []string{name, name + "^0"} {
			for _, details := range []bool{false, true} {
				info, err := c.PpsAPIClient.InspectPipeline(c.Ctx(), &pps.InspectPipelineRequest{
					Pipeline: client.NewPipeline(scope, target), Details: details,
				})
				pipelineResult(info, err, allowed)
				if allowed && (info.Details != nil) != details {
					t.Fatal("unexpected pipeline detail projection")
				}
			}
		}
		listHistory(c, scope, name, allowed, nil)
		listHistory(c, scope, name, allowed, client.NewCommitSet(spec.Id))
	}
	named(observer, project, "unknown-pipeline", false)
	named(observer, "unknown-project", output, false)
	named(viewer, project, output, true)

	// This set spans two user repositories and an older spec dependency.
	// A readable spec or input alone must not yield even the first row.
	verifySet := func(rows []*pfs.CommitInfo) {
		t.Helper()
		want := map[string]bool{commit.String(): true, spec.String(): true,
			client.NewCommit(project, output, "master", commit.Id).String(): true}
		for _, row := range rows {
			delete(want, row.GetCommit().String())
		}
		if len(want) != 0 {
			t.Fatal("incomplete mixed commit set or missing upstream alias")
		}
	}
	commitSets := func(c *client.APIClient, allowed bool) {
		t.Helper()
		ctx, cancel := context.WithTimeout(c.Ctx(), 10*time.Second)
		defer cancel()
		inspect := func(id string, wait, visible bool) {
			t.Helper()
			stream, err := c.PfsAPIClient.InspectCommitSet(ctx, &pfs.InspectCommitSetRequest{
				CommitSet: client.NewCommitSet(id), Wait: wait,
			})
			check("start commit set inspection", err)
			if !visible {
				row, err := stream.Recv()
				if row != nil || status.Code(err) != codes.PermissionDenied || status.Convert(err).Message() != "commit set metadata access denied" {
					t.Fatalf("expected commit set denial before any row, got %s", status.Code(err))
				}
				return
			}
			var rows []*pfs.CommitInfo
			for {
				row, err := stream.Recv()
				if err == io.EOF {
					break
				}
				check("receive commit set member", err)
				rows = append(rows, row)
			}
			verifySet(rows)
		}
		inspect(commit.Id, false, allowed)
		if !allowed {
			// The synthetic output remains unfinished without a worker.
			// Authorization must precede both the first send and the wait.
			inspect(commit.Id, true, false)
		}
		inspect("", false, false)
		inspect(uuid.NewWithoutDashes(), false, false)
		for _, filter := range []*pfs.Project{nil, client.NewProject(project)} {
			list, err := c.PfsAPIClient.ListCommitSet(ctx, &pfs.ListCommitSetRequest{Project: filter})
			check("list commit sets", err)
			found := false
			for {
				set, err := list.Recv()
				if err == io.EOF {
					break
				}
				check("receive commit set", err)
				if set.GetCommitSet().GetId() == "" || len(set.GetCommits()) == 0 {
					t.Fatal("empty commit set in inventory")
				}
				if set.CommitSet.Id == commit.Id {
					if !allowed || found {
						t.Fatal("unexpected mixed commit set")
					}
					verifySet(set.Commits)
					found = true
				}
			}
			if allowed != found {
				t.Fatal("commit set inventory disagrees with inspection")
			}
		}
	}

	// The public spec metadata paths must agree with the pipeline output
	// policy. Check the first row itself, never just a final stream status.
	specResult := func(ci *pfs.CommitInfo, err error, allowed bool) {
		t.Helper()
		if !allowed {
			if ci != nil || status.Code(err) != codes.PermissionDenied || status.Convert(err).Message() != "repo metadata access denied" {
				t.Fatalf("expected explicit spec metadata denial, got %s", status.Code(err))
			}
			return
		}
		check("read spec metadata", err)
		if ci.GetCommit().GetId() != spec.Id || ci.GetCommit().GetRepo().String() != specRepo.String() {
			t.Fatal("unexpected spec commit identity")
		}
	}
	specAccess := func(c *client.APIClient, repo *pfs.Repo, allowed bool) {
		t.Helper()
		ctx, cancel := context.WithTimeout(c.Ctx(), 10*time.Second)
		defer cancel()
		for _, id := range []string{"", spec.Id} {
			ci, err := c.PfsAPIClient.InspectCommit(ctx, &pfs.InspectCommitRequest{Commit: repo.NewCommit("master", id)})
			specResult(ci, err, allowed)
		}
		list, err := c.PfsAPIClient.ListCommit(ctx, &pfs.ListCommitRequest{Repo: repo, Number: 1, All: true})
		check("start spec list", err)
		ci, err := list.Recv()
		specResult(ci, err, allowed)
		if allowed {
			if _, err := list.Recv(); err != io.EOF {
				t.Fatal("expected exactly one spec commit")
			}
		}
		sub, err := c.PfsAPIClient.SubscribeCommit(ctx, &pfs.SubscribeCommitRequest{Repo: repo, Branch: "master", All: true})
		check("start spec subscription", err)
		ci, err = sub.Recv()
		specResult(ci, err, allowed)
		commitSets(c, false)
		if c == viewer {
			commitSets(root, true)
			// Explicit read access to both repos suffices without a project role.
			for _, repo := range []string{input, output} {
				check("grant mixed read control", root.ModifyRepoRoleBinding(root.Ctx(), project, repo, auth.RobotPrefix+"pipeline-observer", []string{auth.RepoFileReaderRole}))
			}
			commitSets(observer, true)
			for _, repo := range []string{input, output} {
				check("withdraw mixed read control", root.ModifyRepoRoleBinding(root.Ctx(), project, repo, auth.RobotPrefix+"pipeline-observer", nil))
			}
		}
	}
	specAccess(viewer, specRepo, true)
	specAccess(observer, client.NewSystemRepo(project, "unknown-pipeline", pfs.SpecRepoType), false)

	access := func(repo, role string) {
		t.Helper()
		fileOnly := repo == output && role == auth.RepoFileReaderRole
		canListJobs := repo == output && role == auth.RepoReaderRole
		named(observer, project, output, fileOnly || canListJobs)
		specAccess(observer, specRepo, fileOnly || canListJobs)
		var got bytes.Buffer
		err := observer.GetFile(commit, "/report.md", &got)
		if repo == input {
			check("read input report", err)
			if got.String() != "Synthetic report.\n" {
				t.Fatal("unexpected input report")
			}
		} else if !auth.IsErrNotAuthorized(err) || got.Len() != 0 {
			t.Fatal("expected input file denial")
		}
		repos, err := observer.ListProjectRepo(&pfs.ListRepoRequest{Type: pfs.SpecRepoType, Projects: []*pfs.Project{client.NewProject(project)}})
		check("list spec repositories", err)
		ri, err := observer.PfsAPIClient.InspectRepo(observer.Ctx(), &pfs.InspectRepoRequest{Repo: specRepo})
		if len(repos) == 0 {
			if canListJobs || ri != nil || status.Code(err) != codes.PermissionDenied || status.Convert(err).Message() != "repo metadata access denied" {
				t.Fatal("unexpected spec metadata denial")
			}
		} else if !(fileOnly || canListJobs) || len(repos) != 1 || repos[0].Repo.String() != specRepo.String() ||
			err != nil || ri.GetRepo().String() != specRepo.String() {
			t.Fatal("unexpected spec metadata access")
		}
		pipelines, err := observer.ListPipeline()
		check("list pipelines", err)
		if len(pipelines) == 0 {
			if canListJobs {
				t.Fatal("reader missing control pipeline")
			}
		} else if !(fileOnly || canListJobs) || len(pipelines) != 1 || pipelines[0].AuthToken != "" ||
			pipelines[0].GetPipeline().String() != pipeline.Pipeline.String() ||
			pipelines[0].GetSpecCommit().GetId() != spec.Id || pipelines[0].Version != 1 {
			t.Fatal("unexpected pipeline inventory")
		}
		if fileOnly {
			t.Logf("B07 observation file_reader pipeline_list=%t spec_repo=%t", len(pipelines) != 0, len(repos) != 0)
		}
		// A named pipeline checks PIPELINE_LIST_JOB on its output repo.
		// Reject any row received before a permission failure.
		found := false
		err = observer.ListJobF(project, output, nil, 0, true, func(ji *pps.JobInfo) error {
			if !canListJobs || ji.AuthToken != "" || ji.PipelineVersion != 1 ||
				ji.GetJob().GetPipeline().String() != pipeline.Pipeline.String() {
				t.Fatal("unexpected scoped job")
			}
			if ji.Job.Id == commit.Id {
				if found || ji.GetOutputCommit().GetId() != commit.Id {
					t.Fatal("unexpected data job identity")
				}
				found = true
			}
			return nil
		})
		if canListJobs {
			check("list scoped jobs", err)
			if !found {
				t.Fatal("missing data job")
			}
		} else if !auth.IsErrNotAuthorized(err) || !strings.Contains(err.Error(), "PIPELINE_LIST_JOB") {
			t.Fatal("expected explicit scoped job denial")
		}
	}
	grant := func(repo string, roles ...string) {
		t.Helper()
		check("change observer role", root.ModifyRepoRoleBinding(root.Ctx(), project, repo, auth.RobotPrefix+"pipeline-observer", roles))
	}
	access("", "")
	grant(input, auth.RepoFileReaderRole)
	access(input, auth.RepoFileReaderRole)
	grant(input)
	grant(output, auth.RepoFileReaderRole)
	access(output, auth.RepoFileReaderRole)
	grant(output, auth.RepoReaderRole)
	access(output, auth.RepoReaderRole)
	// ListJobSet scans across projects before applying the project filter.
	// A newer hidden set must neither abort the stream nor consume its limit.
	const hidden = "hidden-jobs"
	check("create hidden project", root.CreateProject(hidden))
	check("create hidden input", root.CreateRepo(hidden, input))
	check("create hidden pipeline", root.CreatePipeline(hidden, output, image,
		[]string{"cp", "/pfs/reports/report.md", "/pfs/out/report.md"}, nil,
		&pps.ParallelismSpec{Constant: 1}, client.NewPFSInput(hidden, input, "/*"), "master", false))
	other, err := root.StartCommit(hidden, input, "master")
	check("start hidden input", err)
	check("write hidden input", root.PutFile(other, "/report.md", strings.NewReader("Synthetic report.\n")))
	check("finish hidden input", root.FinishCommit(hidden, input, "master", other.Id))
	jobs, err := root.InspectJobSet(other.Id, false)
	check("inspect hidden control job set", err)
	if !slices.ContainsFunc(jobs, func(ji *pps.JobInfo) bool {
		return ji.GetJob().GetId() == other.Id && ji.GetJob().GetPipeline().GetProject().GetName() == hidden
	}) {
		t.Fatal("missing hidden control job")
	}
	grant(input, auth.RepoReaderRole)
	inventoryCtx, cancelInventory := context.WithTimeout(observer.Ctx(), 15*time.Second)
	defer cancelInventory()
	denied, err := observer.PpsAPIClient.InspectJobSet(inventoryCtx, &pps.InspectJobSetRequest{JobSet: client.NewJobSet(other.Id)})
	check("start hidden job set inspection", err)
	if row, err := denied.Recv(); row != nil || status.Code(err) != codes.PermissionDenied || status.Convert(err).Message() != "commit set metadata access denied" {
		t.Fatal("expected explicit hidden job set denial")
	}
	for _, req := range []*pps.ListJobSetRequest{{}, {Projects: []*pfs.Project{client.NewProject(project)}, Number: 1}} {
		list, err := observer.PpsAPIClient.ListJobSet(inventoryCtx, req)
		check("start restricted job set inventory", err)
		found := false
		for {
			set, err := list.Recv()
			if err == io.EOF {
				break
			}
			check("read restricted job set inventory", err)
			if len(set.GetJobs()) == 0 || set.GetJobSet().GetId() == other.Id {
				t.Fatal("unexpected empty or hidden job set")
			}
			for _, ji := range set.Jobs {
				if ji.GetJob().GetPipeline().GetProject().GetName() != project || ji.GetJob().GetId() != set.GetJobSet().GetId() {
					t.Fatal("unexpected job set member")
				}
				if ji.GetJob().GetId() == commit.Id {
					found = true
				}
			}
		}
		if !found {
			t.Fatal("missing visible job set")
		}
	}
	grant(input)

	// Keep the same authenticated subscription open across withdrawal. A
	// successful update supplies a second spec commit and forces a new send.
	ctx, cancel := context.WithTimeout(observer.Ctx(), 20*time.Second)
	defer cancel()
	sub, err := observer.PfsAPIClient.SubscribeCommit(ctx, &pfs.SubscribeCommitRequest{Repo: specRepo, Branch: "master", All: true})
	check("subscribe before withdrawing output access", err)
	ci, err := sub.Recv()
	specResult(ci, err, true)
	grant(output)
	access("", "")
	check("update synthetic pipeline", root.CreatePipeline(project, output, image,
		[]string{"cp", "/pfs/reports/report.md", "/pfs/out/review.md"}, nil,
		&pps.ParallelismSpec{Constant: 1}, client.NewPFSInput(project, input, "/*"), "master", true))
	next, err := root.InspectPipeline(project, output, true)
	check("verify new spec version", err)
	if next.Version != 2 || next.GetSpecCommit().GetId() == "" || next.GetSpecCommit().GetId() == spec.Id {
		t.Fatal("expected a new spec revision")
	}
	ci, err = sub.Recv()
	specResult(ci, err, false)
	// The current revision is now v2. A request for the original commit set
	// must still return exactly the redacted v1 row to an authorized viewer.
	listHistory(viewer, project, output, true, client.NewCommitSet(spec.Id))
	listHistory(observer, project, output, false, client.NewCommitSet(spec.Id))
}
