package s3

import (
	"net/http"

	"github.com/pachyderm/pachyderm/v2/src/auth"
	"github.com/pachyderm/pachyderm/v2/src/internal/grpcutil"
	"github.com/pachyderm/pachyderm/v2/src/server/pfs"
	"github.com/pachyderm/s2"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

func invalidDelimiterError(r *http.Request) *s2.Error {
	return s2.NewError(r, http.StatusBadRequest, "InvalidDelimiter", "The delimiter you specified is invalid. It must be '' or '/'.")
}

func invalidFilePathError(r *http.Request) *s2.Error {
	return s2.NewError(r, http.StatusBadRequest, "InvalidFilePath", "Invalid file path")
}

func invalidFileParentError(r *http.Request) *s2.Error {
	return s2.NewError(r, http.StatusBadRequest, "InvalidFilePath", "Cannot put to a path that includes an existing, non-directory parent file path")
}

func writeToOutputBranchError(r *http.Request) *s2.Error {
	return s2.NewError(r, http.StatusBadRequest, "WriteToOutputBranch", "You cannot write to an output branch")
}

// Restricted branch inspection can deny an object request before the
// file operation. Preserve the RPC status until the S3 error is selected.
func branchLookupError(r *http.Request, err error) *s2.Error {
	if status.Code(err) == codes.PermissionDenied {
		return s2.AccessDeniedError(r)
	}
	return maybeNotFoundError(r, grpcutil.ScrubGRPC(err))
}

func maybeNotFoundError(r *http.Request, err error) *s2.Error {
	if pfs.IsRepoNotFoundErr(err) || pfs.IsBranchNotFoundErr(err) {
		return s2.NoSuchBucketError(r)
	} else if pfs.IsFileNotFoundErr(err) {
		return s2.NoSuchKeyError(r)
	}
	return s2.InternalError(r, err)
}

// redactObjectDenial runs at the object boundary. Native authorization errors
// include the principal and required permissions, and can arrive as either
// a client error or an InternalError from the branch or file lookup.
func redactObjectDenial(r *http.Request, retErr *error) {
	if e, ok := (*retErr).(*s2.Error); ok && e.HTTPStatus != http.StatusInternalServerError {
		return
	}
	if auth.IsErrNotAuthorized(*retErr) {
		*retErr = s2.AccessDeniedError(r)
	}
}
