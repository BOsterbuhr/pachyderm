//go:build pamrestore

// The drill builds this file under src/ in a private archive of the deployed
// Pachyderm tag. It never starts pachd or connects to a cluster.
package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"regexp"
	"strings"
	"time"

	_ "github.com/jackc/pgx/v4/stdlib"
	"github.com/jmoiron/sqlx"
	"github.com/pachyderm/pachyderm/v2/src/internal/pacherr"
	"github.com/pachyderm/pachyderm/v2/src/internal/storage"
	"github.com/pachyderm/pachyderm/v2/src/internal/storage/fileset"
	"gocloud.dev/blob/fileblob"
)

type Pin struct {
	Project, Repo, Commit, Path, Digest string
	Size                                int64
}

const lookup = `SELECT replace(c.total_fileset_id::text, '-', ''), c.size
FROM pfs.commits c JOIN pfs.repos r ON r.id=c.repo_id
JOIN core.projects p ON p.id=r.project_id
WHERE p.name=$1 AND r.name=$2 AND r.type='user' AND c.commit_id=$3
AND c.finished_time IS NOT NULL AND c.error = ''`

func check(ctx context.Context, db *sqlx.DB, store *storage.Server, p Pin) error {
	if p.Project != "pam-tree-59958b9891" || (p.Path != "/report.md" && p.Path != "/task.json") ||
		!regexp.MustCompile("^(tasks|review-notes|evidence-a[146])$").MatchString(p.Repo) ||
		!regexp.MustCompile("^[a-f0-9]{32}$").MatchString(p.Commit) ||
		!regexp.MustCompile("^[a-f0-9]{64}$").MatchString(p.Digest) || p.Size < 1 || p.Size > 32768 {
		return errors.New("invalid file pin")
	}
	var id string
	var size int64
	ref := p.Project + "/" + p.Repo + ".user@" + p.Commit
	if err := db.QueryRowxContext(ctx, lookup, p.Project, p.Repo, ref).Scan(&id, &size); err != nil || size != p.Size {
		return errors.New("metadata mismatch")
	}
	handle, err := fileset.ParseHandle(id)
	if err != nil {
		return errors.New("invalid fileset")
	}
	fs, err := store.Filesets.Open(ctx, []*fileset.Handle{handle})
	if err != nil {
		return errors.New("fileset unavailable")
	}
	count := 0
	err = fs.Iterate(ctx, func(f fileset.File) error {
		idx := f.Index()
		if idx.Path == "/" {
			return nil
		}
		count++
		if count != 1 || idx.Path != p.Path || idx.File == nil {
			return errors.New("manifest mismatch")
		}
		hash := sha256.New()
		if err := f.Content(ctx, hash); err != nil {
			return err
		}
		if hex.EncodeToString(hash.Sum(nil)) != p.Digest {
			return errors.New("digest mismatch")
		}
		return nil
	})
	var missing pacherr.ErrNotExist
	if ctx.Err() == nil && errors.As(err, &missing) && missing.Collection == "kv.BucketStore" &&
		regexp.MustCompile("^chunk/[a-f0-9]{64}[.][a-f0-9]{16}$").MatchString(missing.ID) {
		return errors.New("missing chunk")
	}
	if err != nil || count != 1 {
		return errors.New("file verification failed")
	}
	return nil
}

func checkInventory(ctx context.Context, db *sqlx.DB) error {
	// Require every live object. Extra objects may be awaiting garbage collection.
	rows, err := db.QueryContext(ctx, "SELECT encode(chunk_id,'hex') || '.' || lpad(to_hex(gen),16,'0') FROM storage.chunk_objects WHERE uploaded AND NOT tombstone")
	if err != nil {
		return errors.New("inventory query failed")
	}
	defer rows.Close()
	count := 0
	for rows.Next() {
		var key string
		if err := rows.Scan(&key); err != nil || !regexp.MustCompile("^[a-f0-9]{64}[.][a-f0-9]{16}$").MatchString(key) {
			return errors.New("invalid chunk metadata")
		}
		for _, suffix := range []string{"", ".attrs"} {
			info, err := os.Lstat("/tmp/drill/objects/chunk/" + key + suffix)
			if err != nil || !info.Mode().IsRegular() || info.Size() == 0 {
				return errors.New("object inventory incomplete")
			}
		}
		count++
	}
	if rows.Err() != nil || count == 0 {
		return errors.New("inventory verification failed")
	}
	return nil
}

func run() error {
	ctx, cancel := context.WithTimeout(context.Background(), 40*time.Second)
	defer cancel()
	input, err := os.Open("/tmp/drill/pins.json")
	if err != nil {
		return errors.New("pins missing")
	}
	defer input.Close()
	var pins []Pin
	dec := json.NewDecoder(io.LimitReader(input, 32768))
	dec.DisallowUnknownFields()
	if dec.Decode(&pins) != nil || len(pins) != 9 || dec.Decode(new(any)) != io.EOF {
		return errors.New("invalid pins")
	}
	db, err := sqlx.ConnectContext(ctx, "pgx", "host=/tmp/drill port=5432 dbname=drill user=observer sslmode=disable default_transaction_read_only=on")
	if err != nil {
		return errors.New("local database unavailable")
	}
	defer db.Close()
	var safe bool
	err = db.QueryRowContext(ctx, `SELECT current_setting('transaction_read_only')='on' AND inet_server_addr() IS NULL
    AND NOT EXISTS (SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE (n.nspname, c.relname) IN (('auth','auth_tokens'),('collections','auth_config')))
    AND (SELECT count(*) FROM storage.keys WHERE name='default')=1`).Scan(&safe)
	if err != nil || !safe {
		return errors.New("unexpected database")
	}
	bucket, err := fileblob.OpenBucket("/tmp/drill/objects", nil)
	if err != nil {
		return errors.New("local objects unavailable")
	}
	defer bucket.Close()
	store, err := storage.New(ctx, storage.Env{DB: db, Bucket: bucket})
	if err != nil {
		return errors.New("storage unavailable")
	}
	seen := make(map[string]bool)
	reports, inputs, outputs := 0, 0, 0
	for _, p := range pins {
		key := p.Repo + "@" + p.Commit
		if seen[key] {
			return errors.New("duplicate pin")
		}
		seen[key] = true
		switch {
		case strings.HasPrefix(p.Repo, "evidence-") && p.Path == "/report.md":
			reports++
		case p.Repo == "tasks" && p.Path == "/task.json":
			inputs++
		case p.Repo == "review-notes" && p.Path == "/task.json":
			outputs++
		default:
			return errors.New("unexpected path")
		}
		if err := check(ctx, db, store, p); err != nil {
			return err
		}
	}
	if reports != 3 || inputs != 3 || outputs != 3 {
		return errors.New("incomplete coverage")
	}
	if err := checkInventory(ctx, db); err != nil {
		return err
	}
	fmt.Println("verified 3 reports, 3 inputs, 3 outputs")
	return nil
}

func main() {
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
