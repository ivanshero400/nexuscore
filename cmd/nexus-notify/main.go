// Command nexus-notify delivers authenticated project notification_email jobs through SMTP over TLS.
package main

import (
	"bytes"
	"context"
	"crypto/x509"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"mime"
	"mime/quotedprintable"
	"net"
	"net/mail"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"nexuscore/internal/jobclient"
	"nexuscore/internal/notifications"
	"nexuscore/internal/smtpmail"
)

type mailJob struct {
	ID    string `json:"notice_id"`
	To    string `json:"to"`
	Title string `json:"title"`
	Body  string `json:"body"`
}
type smtpWorker struct {
	relay smtpmail.Relay
	from  string
}

func mailbox(s string) bool {
	if len(s) > 254 || strings.ContainsAny(s, "\r\n") || strings.Count(s, "@") != 1 {
		return false
	}
	for _, c := range s {
		if c < 33 || c > 126 {
			return false
		}
	}
	a, err := mail.ParseAddress(s)
	return err == nil && a.Address == s && a.Name == ""
}
func load() (*smtpWorker, error) {
	invalid := errors.New("invalid notification SMTP settings")
	from := os.Getenv("NEXUS_NOTIFY_SMTP_FROM")
	address := os.Getenv("NEXUS_NOTIFY_SMTP_ADDR")
	host, port, err := net.SplitHostPort(address)
	if err != nil || host == "" || port == "" || !mailbox(from) {
		return nil, invalid
	}
	relay := smtpmail.Relay{Address: address, User: os.Getenv("NEXUS_NOTIFY_SMTP_USER"), Password: os.Getenv("NEXUS_NOTIFY_SMTP_PASSWORD")}
	if (relay.User == "") != (relay.Password == "") {
		return nil, invalid
	}
	if path := os.Getenv("NEXUS_NOTIFY_SMTP_CA_FILE"); path != "" {
		pem, err := os.ReadFile(path)
		if err != nil {
			return nil, invalid
		}
		roots, err := x509.SystemCertPool()
		if err != nil || roots == nil {
			roots = x509.NewCertPool()
		}
		if !roots.AppendCertsFromPEM(pem) {
			return nil, invalid
		}
		relay.Roots = roots
	}
	return &smtpWorker{relay, from}, nil
}
func (w *smtpWorker) deliver(ctx context.Context, job jobclient.Delivery) bool {
	var m mailJob
	d := json.NewDecoder(bytes.NewReader(job.Payload))
	d.DisallowUnknownFields()
	if d.Decode(&m) != nil || !notifications.ValidID(m.ID) || !mailbox(m.To) || !notifications.ValidText(m.Title, m.Body) {
		return false
	}
	_, domain, _ := strings.Cut(w.from, "@")
	var msg bytes.Buffer
	fmt.Fprintf(&msg, "From: %s\r\nTo: %s\r\nSubject: %s\r\nMessage-ID: <%s@%s>\r\nDate: %s\r\nMIME-Version: 1.0\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Transfer-Encoding: quoted-printable\r\n\r\n", w.from, m.To, mime.QEncoding.Encode("utf-8", m.Title), m.ID, domain, time.Now().UTC().Format(time.RFC1123Z))
	body := quotedprintable.NewWriter(&msg)
	if _, err := body.Write([]byte(m.Body)); err != nil {
		return false
	}
	if body.Close() != nil {
		return false
	}
	return w.relay.Send(ctx, w.from, m.To, msg.String()) == nil
}

func main() {
	c, err := jobclient.FromEnvironment()
	if err != nil {
		log.Fatal("invalid project queue configuration")
	}
	w, err := load()
	if err != nil {
		log.Fatal("invalid notification SMTP settings; see docs/notifications.md")
	}
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	c.Run(ctx, "notification_email", w.deliver, func() { log.Print("notification worker could not complete a queue operation") })
}
