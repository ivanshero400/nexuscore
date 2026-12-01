// nexusctl compiles project definitions and calls the versioned NexusCore API.
package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"strings"
	"time"

	"nexuscore/internal/release"
)

const usage = `nexusctl compile FILE
nexusctl guide [TOPIC]
nexusctl schema [RESOURCE]
nexusctl plan [-base REVISION] FILE
nexusctl apply -base REVISION FILE
nexusctl manifest -out FILE [-ttl 24h] [-fence-generation N -fence-id ID] SPEC

Use - as the input filename to read JSON or YAML from stdin. Set NEXUS_URL,
NEXUS_PROJECT_ID and NEXUS_PROJECT_KEY for project commands.`

var segment = regexp.MustCompile(`^[A-Za-z0-9_-]{1,160}$`)

type client struct {
	origin  string
	project string
	key     string
	http    *http.Client
}

func connect(getenv func(string) string, scoped bool) (*client, error) {
	raw := getenv("NEXUS_URL")
	if raw == "" {
		raw = "http://127.0.0.1:8080"
	}
	u, err := url.Parse(raw)
	if err != nil || u.Hostname() == "" || u.User != nil || (u.Path != "" && u.Path != "/") || u.RawQuery != "" || u.ForceQuery || u.Fragment != "" || u.RawFragment != "" || u.Opaque != "" {
		return nil, errors.New("NEXUS_URL must contain only an HTTP(S) origin")
	}
	ip := net.ParseIP(u.Hostname())
	loopback := strings.EqualFold(u.Hostname(), "localhost") || (ip != nil && ip.IsLoopback())
	if u.Scheme != "https" && !(u.Scheme == "http" && loopback) {
		return nil, errors.New("remote connections require HTTPS")
	}
	c := &client{origin: u.Scheme + "://" + u.Host}
	if scoped {
		c.key, c.project = getenv("NEXUS_PROJECT_KEY"), getenv("NEXUS_PROJECT_ID")
		if !segment.MatchString(c.project) || c.key == "" || len(c.key) > 256 || strings.IndexFunc(c.key, func(r rune) bool { return r < 33 || r > 126 }) >= 0 {
			return nil, errors.New("set a valid NEXUS_PROJECT_ID and NEXUS_PROJECT_KEY")
		}
	}
	t := http.DefaultTransport.(*http.Transport).Clone()
	t.Proxy = nil
	c.http = &http.Client{Transport: t, Timeout: 20 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	return c, nil
}

func (c *client) call(method, path string, input any) (json.RawMessage, error) {
	var body io.Reader
	if input != nil {
		raw, err := json.Marshal(input)
		if err != nil {
			return nil, err
		}
		body = bytes.NewReader(raw)
	}
	req, err := http.NewRequest(method, c.origin+path, body)
	if err != nil {
		return nil, err
	}
	req.Header.Set("Accept", "application/json")
	if input != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if c.key != "" {
		req.Header.Set("Authorization", "Bearer "+c.key)
	}
	resp, err := c.http.Do(req)
	if err != nil {
		return nil, fmt.Errorf("core connection failed: %w", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		var details struct {
			Error struct{ Code, Message, Field string }
		}
		raw, _ := readBounded(resp.Body, 16384)
		_ = json.Unmarshal(raw, &details)
		// Only include expected machine-readable code/field values. A remote
		// error message can contain data unsuitable for terminal logs.
		code := "upstream_error"
		if segment.MatchString(details.Error.Code) && details.Error.Code != c.key {
			code = details.Error.Code
		}
		return nil, fmt.Errorf("core returned HTTP %d (%s)", resp.StatusCode, code)
	}
	result, err := readBounded(resp.Body, 4<<20)
	if err != nil || !json.Valid(result) {
		return nil, errors.New("invalid or oversized core response")
	}
	return result, nil
}

func (c *client) path(endpoint string) string {
	return "/v1/projects/" + c.project + endpoint
}

type metadata struct {
	Version *int   `json:"version"`
	Digest  string `json:"digest"`
	Mode    string `json:"mode"`
	Target  string `json:"release_target"`
}

func (c *client) metadata() (metadata, error) {
	var meta metadata
	raw, err := c.call("GET", c.path("/schema"), nil)
	if err != nil {
		return meta, err
	}
	if err := json.Unmarshal(raw, &meta); err != nil || meta.Version == nil || *meta.Version < 0 {
		return meta, errors.New("core returned invalid revision metadata")
	}
	return meta, nil
}

func writeNew(path string, raw []byte) error {
	f, err := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		return err
	}
	_, err = f.Write(append(raw, '\n'))
	if err == nil {
		err = f.Sync()
	}
	closeErr := f.Close()
	if err == nil {
		err = closeErr
	}
	if err != nil {
		_ = os.Remove(path)
	}
	return err
}

func execute(args []string, stdin io.Reader, stdout io.Writer, getenv func(string) string, now time.Time) error {
	if len(args) == 0 || args[0] == "help" || args[0] == "--help" {
		_, err := fmt.Fprintln(stdout, usage)
		return err
	}
	name := args[0]
	var result json.RawMessage
	printJSON := func(value json.RawMessage, err error) error {
		if err != nil {
			return err
		}
		return json.NewEncoder(stdout).Encode(value)
	}
	if name == "compile" {
		if len(args) != 2 {
			return errors.New(usage)
		}
		return printJSON(source(args[1], stdin))
	}
	switch name {
	case "guide", "schema", "plan", "apply", "manifest":
	default:
		return errors.New(usage)
	}
	c, err := connect(getenv, name != "guide")
	if err != nil {
		return err
	}
	defer c.http.CloseIdleConnections()
	if name == "guide" || name == "schema" {
		if len(args) > 2 || (len(args) == 2 && !segment.MatchString(args[1])) {
			return errors.New(usage)
		}
		path := c.path("/schema")
		if name == "guide" {
			topic := "index"
			if len(args) == 2 {
				topic = args[1]
			}
			path = "/v1/guides/" + topic
		} else if len(args) == 2 {
			path += "?resource=" + url.QueryEscape(args[1])
		}
		return printJSON(c.call("GET", path, nil))
	}
	flags := flag.NewFlagSet(name, flag.ContinueOnError)
	flags.SetOutput(io.Discard)
	var base int
	var out string
	var binding release.FenceBinding
	ttl := 24 * time.Hour
	if name == "manifest" {
		flags.StringVar(&out, "out", "", "new output manifest path")
		flags.DurationVar(&ttl, "ttl", ttl, "manifest validity period")
		flags.Int64Var(&binding.Generation, "fence-generation", 0, "generation from the current handoff receipt")
		flags.StringVar(&binding.FenceID, "fence-id", "", "acquisition ID from the same receipt")
	} else {
		flags.IntVar(&base, "base", -1, "expected schema revision")
	}
	if err := flags.Parse(args[1:]); err != nil || flags.NArg() != 1 {
		return errors.New(usage)
	}
	if (name == "manifest" && (out == "" || ttl <= 0)) || (name == "apply" && base < 0) || base < -1 {
		return errors.New(usage)
	}
	spec, err := source(flags.Arg(0), stdin)
	if err != nil {
		return err
	}
	if name == "manifest" {
		meta, err := c.metadata()
		if err != nil {
			return err
		}
		if meta.Mode != "production" || meta.Target == "" {
			return errors.New("select the frozen production target before exporting its release manifest")
		}
		m := release.Manifest{Project: c.project, Environment: meta.Target, BaseVersion: *meta.Version, BaseDigest: meta.Digest, Spec: spec, ExpiresAt: now.UTC().Add(ttl).Truncate(time.Second)}
		flags.Visit(func(f *flag.Flag) {
			if f.Name == "fence-generation" || f.Name == "fence-id" {
				m.WriteFence = &binding
			}
		})
		result, err = json.Marshal(m)
		if err != nil {
			return err
		}
		// Use the offline signer's format validation before creating an artifact.
		if err := json.Unmarshal(result, new(release.Manifest)); err != nil {
			return err
		}
		return writeNew(out, result)
	}
	if base < 0 {
		meta, err := c.metadata()
		if err != nil {
			return err
		}
		base = *meta.Version
	}
	endpoint := "/schema"
	if name == "plan" {
		endpoint += "/plan"
	}
	return printJSON(c.call("POST", c.path(endpoint), map[string]any{"base_version": base, "spec": spec}))
}

func main() {
	if err := execute(os.Args[1:], os.Stdin, os.Stdout, os.Getenv, time.Now()); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
