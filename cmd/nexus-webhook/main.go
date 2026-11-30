// Command nexus-webhook drains one project's webhook channel and signs outbound deliveries.
package main

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/netip"
	"net/url"
	"nexuscore/internal/jobclient"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"syscall"
	"time"
)

var errDelivery = errors.New("webhook or queue request failed")

type worker struct {
	webhook     string
	key         []byte
	destination *http.Client
	queue       *jobclient.Client
}
type delivery = jobclient.Delivery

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
	client, err := jobclient.FromEnvironment()
	if err != nil {
		return nil, err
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
	return &worker{webhook: target.String(), key: key, destination: deliveryClient(target, local), queue: client}, nil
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

func main() {
	w, err := load()
	if err != nil {
		log.Fatal("invalid webhook worker configuration; see docs/jobs.md")
	}
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	w.queue.Run(ctx, "webhook", w.deliver, func() { fmt.Fprintln(os.Stderr, "webhook worker could not complete a queue operation") })
}
