// Package smtpmail sends preformatted messages over authenticated TLS to a configured SMTP relay.
package smtpmail

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"io"
	"net"
	"net/smtp"
	"time"
)

type Relay struct {
	Address, User, Password string
	Roots                   *x509.CertPool
}

func (r Relay) Send(ctx context.Context, from, to, body string) error {
	host, _, err := net.SplitHostPort(r.Address)
	if err != nil || host == "" {
		return errors.New("invalid SMTP address")
	}
	d := tls.Dialer{NetDialer: &net.Dialer{Timeout: 5 * time.Second}, Config: &tls.Config{ServerName: host, MinVersion: tls.VersionTLS12, RootCAs: r.Roots}}
	conn, err := d.DialContext(ctx, "tcp", r.Address)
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
	if r.User != "" {
		if err = c.Auth(smtp.PlainAuth("", r.User, r.Password, host)); err != nil {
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
	if _, err = io.WriteString(dst, body); err != nil {
		return err
	}
	return dst.Close()
}
