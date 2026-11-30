package identity

import (
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/smtp"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// deliverMail accepts only operator configuration. Links never derive their
// authority from Host, forwarded headers, or an application request.
func deliverMail(ctx context.Context, project, to, purpose, token string) error {
	link := ""
	if raw := os.Getenv("NEXUS_AUTH_LINK_URL"); raw != "" {
		u, err := url.Parse(raw)
		if err != nil || u.Scheme != "https" || u.Hostname() == "" || u.User != nil || u.Fragment != "" || strings.ContainsAny(raw, "\r\n") {
			return errors.New("invalid application link")
		}
		u.Fragment = url.Values{"project": {project}, "purpose": {purpose}, "token": {token}}.Encode()
		link = u.String()
	}
	if dir := os.Getenv("NEXUS_AUTH_DEV_MAILBOX"); dir != "" {
		if !filepath.IsAbs(dir) {
			return errors.New("private mailbox path must be absolute")
		}
		if err := os.MkdirAll(dir, 0700); err != nil {
			return err
		}
		st, err := os.Lstat(dir)
		if err != nil || !st.IsDir() || st.Mode().Perm()&0077 != 0 {
			return errors.New("mailbox must be a private directory")
		}
		f, err := os.CreateTemp(dir, "identity-*.json")
		if err != nil {
			return err
		}
		err = json.NewEncoder(f).Encode(map[string]string{"to": to, "project": project, "purpose": purpose, "token": token, "link": link})
		cerr := f.Close()
		if err != nil || cerr != nil {
			_ = os.Remove(f.Name())
			return errors.New("mailbox write failed")
		}
		return nil
	}
	address := os.Getenv("NEXUS_SMTP_ADDR")
	if address == "" || link == "" {
		return errors.New("configure mail service and application link")
	}
	host, _, err := net.SplitHostPort(address)
	if err != nil {
		return err
	}
	from, ok := canonicalEmail(os.Getenv("NEXUS_SMTP_FROM"))
	if !ok {
		return errors.New("invalid SMTP sender")
	}
	d := tls.Dialer{NetDialer: &net.Dialer{Timeout: 5 * time.Second}, Config: &tls.Config{ServerName: host, MinVersion: tls.VersionTLS12}}
	conn, err := d.DialContext(ctx, "tcp", address)
	if err != nil {
		return err
	}
	defer conn.Close()
	deadline := time.Now().Add(10 * time.Second)
	if until, ok := ctx.Deadline(); ok && until.Before(deadline) {
		deadline = until
	}
	if err = conn.SetDeadline(deadline); err != nil {
		return err
	}
	c, err := smtp.NewClient(conn, host)
	if err != nil {
		return err
	}
	defer c.Close()
	if user := os.Getenv("NEXUS_SMTP_USER"); user != "" {
		if err = c.Auth(smtp.PlainAuth("", user, os.Getenv("NEXUS_SMTP_PASSWORD"), host)); err != nil {
			return err
		}
	}
	if err = c.Mail(from); err != nil {
		return err
	}
	if err = c.Rcpt(to); err != nil {
		return err
	}
	dst, err := c.Data()
	if err != nil {
		return err
	}
	_, err = fmt.Fprintf(dst, "From: %s\r\nTo: %s\r\nSubject: Confirm your NexusCore %s request\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nOpen this link only if you requested this %s operation. It expires in 10 minutes.\r\n\r\n%s\r\n", from, to, purpose, purpose, link)
	if err != nil {
		return err
	}
	return dst.Close()
}
