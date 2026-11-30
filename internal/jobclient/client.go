// Package jobclient claims and acknowledges project queue work using channel-scoped credentials.
package jobclient

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/netip"
	"net/url"
	"os"
	"regexp"
	"strings"
	"time"
)

var (
	errRequest = errors.New("queue request failed")
	projectID  = regexp.MustCompile(`^[0-9a-f]{24}$`)
	deliveryID = regexp.MustCompile(`^[0-9a-f]{32}$`)
)

type Delivery struct {
	ID      string          `json:"id"`
	Lease   string          `json:"lease"`
	Payload json.RawMessage `json:"payload"`
}
type Client struct {
	base, token string
	http        *http.Client
}

func FromEnvironment() (*Client, error) {
	base, err := url.Parse(os.Getenv("NEXUS_URL"))
	project, token := os.Getenv("NEXUS_PROJECT_ID"), os.Getenv("NEXUS_QUEUE_KEY")
	if err != nil || base.Hostname() == "" || base.User != nil || base.RawQuery != "" || base.Fragment != "" || (base.Path != "" && base.Path != "/") || !projectID.MatchString(project) || len(token) != 43 {
		return nil, errRequest
	}
	literal, _ := netip.ParseAddr(base.Hostname())
	if base.Scheme != "https" && !(base.Scheme == "http" && literal.IsLoopback()) {
		return nil, errRequest
	}
	return &Client{strings.TrimSuffix(base.String(), "/") + "/v1/projects/" + project + "/jobs", token, &http.Client{Timeout: 8 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}}, nil
}

func (c *Client) request(ctx context.Context, path string, body any, out any) error {
	b, err := json.Marshal(body)
	if err != nil {
		return errRequest
	}
	req, err := http.NewRequestWithContext(ctx, "POST", c.base+path, bytes.NewReader(b))
	if err != nil {
		return errRequest
	}
	req.Header.Set("Authorization", "Bearer "+c.token)
	req.Header.Set("Content-Type", "application/json")
	resp, err := c.http.Do(req)
	if err != nil {
		return errRequest
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return errRequest
	}
	const max = 64 << 10
	data, err := io.ReadAll(io.LimitReader(resp.Body, max+1))
	if err != nil || len(data) > max || out != nil && json.Unmarshal(data, out) != nil {
		return errRequest
	}
	return nil
}

func (c *Client) Once(ctx context.Context, channel string, deliver func(context.Context, Delivery) bool) (bool, error) {
	var envelope struct {
		Job *Delivery `json:"job"`
	}
	if err := c.request(ctx, "/claim", map[string]string{"channel": channel}, &envelope); err != nil {
		return false, err
	}
	if envelope.Job == nil {
		return false, nil
	}
	job := *envelope.Job
	if !deliveryID.MatchString(job.ID) || len(job.Lease) != 64 || !json.Valid(job.Payload) {
		return false, errRequest
	}
	action := "fail"
	if deliver(ctx, job) {
		action = "ack"
	}
	return true, c.request(ctx, "/"+job.ID+"/"+action, map[string]string{"channel": channel, "lease": job.Lease}, nil)
}

func (c *Client) Run(ctx context.Context, channel string, deliver func(context.Context, Delivery) bool, onError func()) {
	for ctx.Err() == nil {
		active, err := c.Once(ctx, channel, deliver)
		if err != nil && ctx.Err() == nil {
			onError()
		}
		if active && err == nil {
			continue
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(2 * time.Second):
		}
	}
}
