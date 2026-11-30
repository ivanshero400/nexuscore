// Command nexus-webhook drains one project's webhook channel and signs outbound deliveries.
package main

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"os"
	"os/signal"
	"regexp"
	"strconv"
	"strings"
	"syscall"
	"time"
)

var errDelivery = errors.New("webhook or queue request failed")
var deliveryID = regexp.MustCompile(`^[0-9a-f]{32}$`)
var projectID = regexp.MustCompile(`^[0-9a-f]{24}$`)

type worker struct {
	core, webhook, token string
	key                  []byte
	api, destination     *http.Client
}
type delivery struct {
	ID      string          `json:"id"`
	Lease   string          `json:"lease"`
	Payload json.RawMessage `json:"payload"`
}

func signature(secret []byte, ts, id string, body []byte) string {
	m := hmac.New(sha256.New, secret)
	m.Write([]byte(ts + "." + id + "."))
	m.Write(body)
	return "v1=" + hex.EncodeToString(m.Sum(nil))
}

func endpoint(raw string, local bool) (*url.URL, error) {
	u, err := url.Parse(raw)
	if err != nil || u.Hostname() == "" || u.User != nil || u.Fragment != "" || len(raw) > 2048 {
		return nil, errDelivery
	}
	ip, err := netip.ParseAddr(u.Hostname())
	if u.Scheme != "https" && !(local && u.Scheme == "http" && err == nil && ip.IsLoopback()) {
		return nil, errDelivery
	}
	return u, nil
}

var reserved = []netip.Prefix{
	netip.MustParsePrefix("0.0.0.0/8"), netip.MustParsePrefix("100.64.0.0/10"), netip.MustParsePrefix("192.0.0.0/24"),
	netip.MustParsePrefix("192.0.2.0/24"), netip.MustParsePrefix("198.18.0.0/15"), netip.MustParsePrefix("198.51.100.0/24"),
	netip.MustParsePrefix("203.0.113.0/24"), netip.MustParsePrefix("240.0.0.0/4"), netip.MustParsePrefix("::/96"),
	netip.MustParsePrefix("64:ff9b::/96"), netip.MustParsePrefix("64:ff9b:1::/48"), netip.MustParsePrefix("100::/64"),
	netip.MustParsePrefix("2001::/32"), netip.MustParsePrefix("2001:db8::/32"), netip.MustParsePrefix("2002::/16"),
}

func public(addr netip.Addr) bool {
	addr = addr.Unmap()
	if !addr.IsGlobalUnicast() || addr.IsPrivate() {
		return false
	}
	for _, p := range reserved {
		if p.Contains(addr) {
			return false
		}
	}
	return true
}

func deliveryClient(target *url.URL, local bool) *http.Client {
	dialer := &net.Dialer{Timeout: 4 * time.Second}
	transport := &http.Transport{TLSHandshakeTimeout: 4 * time.Second, IdleConnTimeout: 30 * time.Second}
	transport.DialContext = func(ctx context.Context, network, address string) (net.Conn, error) {
		host, port, err := net.SplitHostPort(address)
		if err != nil || !strings.EqualFold(host, target.Hostname()) {
			return nil, errDelivery
		}
		ips, err := net.DefaultResolver.LookupNetIP(ctx, "ip", host)
		if err != nil || len(ips) == 0 {
			return nil, errDelivery
		}
		literal, parseErr := netip.ParseAddr(host)
		for _, ip := range ips {
			if !public(ip) && !(local && parseErr == nil && literal.IsLoopback() && ip.Unmap() == literal.Unmap()) {
				return nil, errDelivery
			}
		}
		// Dial the address just checked. The standard HTTPS transport still verifies TLS for the configured host.
		for _, ip := range ips {
			conn, err := dialer.DialContext(ctx, network, net.JoinHostPort(ip.String(), port))
			if err == nil {
				return conn, nil
			}
		}
		return nil, errDelivery
	}
	return &http.Client{Transport: transport, Timeout: 8 * time.Second, CheckRedirect: noRedirect}
}
func noRedirect(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }

func load() (*worker, error) {
	project, token := os.Getenv("NEXUS_PROJECT_ID"), os.Getenv("NEXUS_QUEUE_KEY")
	base, err := endpoint(os.Getenv("NEXUS_URL"), true)
	if err != nil || base.Path != "" && base.Path != "/" || base.RawQuery != "" || !projectID.MatchString(project) || len(token) != 43 {
		return nil, errDelivery
	}
	local := os.Getenv("NEXUS_WEBHOOK_LOCAL_TEST") == "true"
	target, err := endpoint(os.Getenv("NEXUS_WEBHOOK_URL"), local)
	if err != nil {
		return nil, err
	}
	key, err := base64.StdEncoding.DecodeString(os.Getenv("NEXUS_WEBHOOK_SECRET"))
	if err != nil || len(key) < 32 || len(key) > 128 {
		return nil, errDelivery
	}
	return &worker{
		core: strings.TrimSuffix(base.String(), "/") + "/v1/projects/" + project + "/jobs", webhook: target.String(), token: token, key: key,
		api: &http.Client{Timeout: 8 * time.Second, CheckRedirect: noRedirect}, destination: deliveryClient(target, local),
	}, nil
}

func (w *worker) queue(ctx context.Context, path string, body any, out any) error {
	b, err := json.Marshal(body)
	if err != nil {
		return errDelivery
	}
	req, err := http.NewRequestWithContext(ctx, "POST", w.core+path, bytes.NewReader(b))
	if err != nil {
		return errDelivery
	}
	req.Header.Set("Authorization", "Bearer "+w.token)
	req.Header.Set("Content-Type", "application/json")
	resp, err := w.api.Do(req)
	if err != nil {
		return errDelivery
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return errDelivery
	}
	const max = 64 << 10
	data, err := io.ReadAll(io.LimitReader(resp.Body, max+1))
	if err != nil || len(data) > max {
		return errDelivery
	}
	if out != nil && json.Unmarshal(data, out) != nil {
		return errDelivery
	}
	return nil
}

func (w *worker) deliver(ctx context.Context, job delivery) bool {
	req, err := http.NewRequestWithContext(ctx, "POST", w.webhook, bytes.NewReader(job.Payload))
	if err != nil {
		return false
	}
	ts := strconv.FormatInt(time.Now().Unix(), 10)
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Nexus-Delivery-ID", job.ID)
	req.Header.Set("Nexus-Timestamp", ts)
	req.Header.Set("Nexus-Signature", signature(w.key, ts, job.ID, job.Payload))
	res, err := w.destination.Do(req)
	if err != nil {
		return false
	}
	defer res.Body.Close()
	io.Copy(io.Discard, io.LimitReader(res.Body, 4096))
	return res.StatusCode >= 200 && res.StatusCode < 300
}

func (w *worker) once(ctx context.Context) (bool, error) {
	var envelope struct {
		Job *delivery `json:"job"`
	}
	if err := w.queue(ctx, "/claim", map[string]string{"channel": "webhook"}, &envelope); err != nil {
		return false, err
	}
	if envelope.Job == nil {
		return false, nil
	}
	job := *envelope.Job
	if !deliveryID.MatchString(job.ID) || len(job.Lease) != 64 || !json.Valid(job.Payload) {
		return false, errDelivery
	}
	action := "fail"
	if w.deliver(ctx, job) {
		action = "ack"
	}
	return true, w.queue(ctx, "/"+job.ID+"/"+action, map[string]string{"channel": "webhook", "lease": job.Lease}, nil)
}

func main() {
	w, err := load()
	if err != nil {
		log.Fatal("invalid webhook worker configuration; see docs/jobs.md")
	}
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	for ctx.Err() == nil {
		active, err := w.once(ctx)
		if err != nil && ctx.Err() == nil {
			fmt.Fprintln(os.Stderr, "webhook worker could not complete a queue operation")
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
