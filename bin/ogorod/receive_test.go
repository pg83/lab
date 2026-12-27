package main

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/service/s3"
)

func TestReceiveConfig(t *testing.T) {
	r := httptest.NewRequest("POST", "/mirror.git/git-receive-pack", nil)
	env := backendEnv(r, "/cache/mirror.git", "mirror", "/git-receive-pack", Env{})

	for _, v := range []string{"GIT_CONFIG_COUNT=1", "GIT_CONFIG_KEY_0=receive.autogc", "GIT_CONFIG_VALUE_0=false"} {
		if !slices.Contains(env, v) {
			t.Errorf("missing %s", v)
		}
	}
}

type packTransport func(*http.Request) (*http.Response, error)

func (f packTransport) Do(r *http.Request) (*http.Response, error) {
	return f(r)
}

func TestInterruptedRepack(t *testing.T) {
	dir := t.TempDir()
	main := filepath.Join(dir, "objects", "pack")
	incoming := filepath.Join(dir, "incoming", "pack")
	t.Setenv("GIT_OBJECT_DIRECTORY", filepath.Dir(incoming))
	t.Setenv("GIT_ALTERNATE_OBJECT_DIRECTORIES", filepath.Dir(main))

	pack := "pack-" + strings.Repeat("a", 40)
	old := "pack-" + strings.Repeat("b", 40)
	tmp := ".tmp-58809-" + pack

	for path, names := range map[string][]string{
		main:     {tmp + ".pack", ".tmp-42-" + old + ".pack", ".tmp-42-" + old + ".idx", "tmp_pack_leftover"},
		incoming: {pack + ".pack", pack + ".idx"},
	} {
		Throw(os.MkdirAll(path, 0755))

		for _, name := range names {
			Throw(os.WriteFile(filepath.Join(path, name), []byte(name), 0644))
		}
	}

	// One complete remote pair, one interrupted upload and an old temporary pair.
	var puts []string
	transport := packTransport(func(r *http.Request) (*http.Response, error) {
		var body strings.Builder

		switch r.Method {
		case http.MethodGet:
			body.WriteString("<ListBucketResult>")

			for _, name := range []string{old + ".pack", old + ".idx", pack + ".pack", tmp + ".pack", tmp + ".idx"} {
				fmt.Fprintf(&body, "<Contents><Key>mirror/packs/%s</Key></Contents>", name)
			}

			body.WriteString("</ListBucketResult>")
		case http.MethodPut:
			puts = append(puts, filepath.Base(r.URL.Path))
		default:
			t.Fatalf("unexpected method %s", r.Method)
		}

		return &http.Response{StatusCode: 200, Header: http.Header{}, Body: io.NopCloser(strings.NewReader(body.String()))}, nil
	})
	client := &S3Client{
		cli: s3.New(s3.Options{
			Region: "us-east-1", Credentials: aws.AnonymousCredentials{}, HTTPClient: transport,
		}),
		bucket: "test-bucket", packPrefix: "mirror/packs/",
	}
	ctx := context.Background()

	if got := client.ListPacks(ctx); !slices.Equal(got, []string{old}) {
		t.Fatalf("cache refill got %v", got)
	}

	uploadNewPacks(ctx, client, dir)

	if !slices.Equal(puts, []string{pack + ".pack", pack + ".idx"}) {
		t.Fatalf("hook uploaded %v", puts)
	}
}
