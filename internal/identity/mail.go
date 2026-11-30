package identity

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"nexuscore/internal/smtpmail"
	"os"
	"path/filepath"
	"strings"
)

func applicationLink(project string) string {
	if raw := os.Getenv("NEXUS_AUTH_" + strings.ToUpper(project) + "_LINK_URL"); raw != "" {
		return raw
	}
	return os.Getenv("NEXUS_AUTH_LINK_URL")
}

func mailMode(project string) string {
	if os.Getenv("NEXUS_AUTH_DEV_MAILBOX") != "" {
		return "local_mailbox"
	}
	if os.Getenv("NEXUS_SMTP_ADDR") != "" && os.Getenv("NEXUS_SMTP_FROM") != "" && applicationLink(project) != "" {
		return "smtp"
	}
	return "unconfigured"
}

// deliverMail accepts only operator configuration. Links never derive their
// authority from Host, forwarded headers, or an application request.
func deliverMail(ctx context.Context, project, to, purpose, token string) error {
	link := ""
	if raw := applicationLink(project); raw != "" {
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
	from, ok := canonicalEmail(os.Getenv("NEXUS_SMTP_FROM"))
	if !ok {
		return errors.New("invalid SMTP sender")
	}
	formatted := fmt.Sprintf("From: %s\r\nTo: %s\r\nSubject: Confirm your NexusCore %s request\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nOpen this link only if you requested this %s operation. It expires in 10 minutes.\r\n\r\n%s\r\n", from, to, purpose, purpose, link)
	relay := smtpmail.Relay{Address: address, User: os.Getenv("NEXUS_SMTP_USER"), Password: os.Getenv("NEXUS_SMTP_PASSWORD")}
	return relay.Send(ctx, from, to, formatted)
}
