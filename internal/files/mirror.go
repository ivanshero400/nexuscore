package files

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io"
	"net/http"
	"net/netip"
	"net/url"
	"os"
	"regexp"
	"strings"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/aws/signer/v4"
)

var (
	ErrMirrorConfig    = errors.New("private object mirror is not configured")
	ErrMirrorIO        = errors.New("private object mirror is unavailable")
	ErrMirrorMissing   = errors.New("private mirror object not found")
	ErrMirrorIntegrity = errors.New("private mirror object failed its integrity check")
	regionName         = regexp.MustCompile(`^[a-z0-9-]{1,63}$`)
	bucketName         = regexp.MustCompile(`^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$`)
	projectName        = regexp.MustCompile(`^[a-f0-9]{24}$`)
)

type Mirror struct {
	origin string
	bucket string
	region string
	cred   aws.Credentials
	client *http.Client
}

func ConfiguredMirror() (*Mirror, error) {
	u, err := url.Parse(os.Getenv("NEXUS_S3_ENDPOINT"))
	if err != nil || u.Hostname() == "" || u.User != nil || u.RawQuery != "" || u.Fragment != "" || u.Path != "" && u.Path != "/" {
		return nil, ErrMirrorConfig
	}
	ip, _ := netip.ParseAddr(u.Hostname())
	if u.Scheme != "https" && !(u.Scheme == "http" && ip.IsLoopback() && os.Getenv("NEXUS_S3_LOCAL_TEST") == "true") {
		return nil, ErrMirrorConfig
	}
	bucket, region := os.Getenv("NEXUS_S3_BUCKET"), os.Getenv("NEXUS_S3_REGION")
	if !bucketName.MatchString(bucket) || strings.Contains(bucket, "..") || !regionName.MatchString(region) {
		return nil, ErrMirrorConfig
	}
	cred := aws.Credentials{AccessKeyID: os.Getenv("NEXUS_S3_ACCESS_KEY_ID"), SecretAccessKey: os.Getenv("NEXUS_S3_SECRET_ACCESS_KEY"), SessionToken: os.Getenv("NEXUS_S3_SESSION_TOKEN")}
	if cred.AccessKeyID == "" || cred.SecretAccessKey == "" {
		return nil, ErrMirrorConfig
	}
	return &Mirror{strings.TrimSuffix(u.String(), "/"), bucket, region, cred, &http.Client{Timeout: 8 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}}, nil
}

func (m *Mirror) do(ctx context.Context, method, project, id string, d Download) (*http.Response, error) {
	if !projectName.MatchString(project) || !idRE.MatchString(id) {
		return nil, ErrMirrorMissing
	}
	target := m.origin + "/" + m.bucket + "/nexuscore/" + project + "/files/" + id
	req, err := http.NewRequestWithContext(ctx, method, target, bytes.NewReader(d.Content))
	if err != nil {
		return nil, ErrMirrorConfig
	}
	sum := sha256.Sum256(d.Content)
	hash := hex.EncodeToString(sum[:])
	req.Header.Set("X-Amz-Content-Sha256", hash)
	if method == "PUT" {
		req.Header.Set("Content-Type", "application/octet-stream")
		req.Header.Set("X-Amz-Meta-Nexus-Name", d.Name)
		req.Header.Set("If-None-Match", "*")
	}
	if err = v4.NewSigner().SignHTTP(ctx, m.cred, req, hash, "s3", m.region, time.Now().UTC()); err != nil {
		return nil, ErrMirrorConfig
	}
	resp, err := m.client.Do(req)
	if err != nil {
		return nil, ErrMirrorIO
	}
	return resp, nil
}

func (m *Mirror) Store(ctx context.Context, project, id string, d Download) error {
	if fileID(d.Name, d.Content) != id {
		return ErrMirrorIntegrity
	}
	resp, err := m.do(ctx, "PUT", project, id, d)
	if err != nil {
		return err
	}
	resp.Body.Close()
	switch {
	case resp.StatusCode >= 200 && resp.StatusCode < 300:
		return nil
	case resp.StatusCode == 412:
		// Verify the remote bytes before acknowledging an already existing immutable key.
		_, err = m.Restore(ctx, project, id)
		return err
	default:
		return ErrMirrorIO
	}
}

func (m *Mirror) Restore(ctx context.Context, project, id string) (Download, error) {
	var d Download
	resp, err := m.do(ctx, "GET", project, id, d)
	if err != nil {
		return d, err
	}
	defer resp.Body.Close()
	if resp.StatusCode == 404 {
		return d, ErrMirrorMissing
	}
	if resp.StatusCode != 200 {
		return d, ErrMirrorIO
	}
	d.Name = resp.Header.Get("X-Amz-Meta-Nexus-Name")
	if !nameRE.MatchString(d.Name) || strings.Contains(d.Name, "..") || resp.ContentLength > MaxFileBytes {
		return Download{}, ErrMirrorIntegrity
	}
	d.Content, err = io.ReadAll(io.LimitReader(resp.Body, MaxFileBytes+1))
	if err != nil {
		return Download{}, ErrMirrorIO
	}
	if len(d.Content) < 1 || len(d.Content) > MaxFileBytes || fileID(d.Name, d.Content) != id {
		return Download{}, ErrMirrorIntegrity
	}
	return d, nil
}
