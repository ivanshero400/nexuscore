// nexus-sign generates offline release keys and signs bounded JSON manifests.
package main

import (
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"strings"
	"time"

	"nexuscore/internal/release"
)

const usage = `nexus-sign keygen -private <private.key> -public <public.key>
nexus-sign sign -private <private.key> -manifest <manifest.json> -out <release.json>
nexus-sign trust -private <root.key> -generation <n> [-public <release.pub> ... | -revoke-all] -out <trust.json>`

func main() {
	if err := run(os.Args[1:]); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

func run(args []string) error {
	if len(args) == 0 {
		return errors.New(usage)
	}
	flags := flag.NewFlagSet(args[0], flag.ContinueOnError)
	privatePath := flags.String("private", "", "path to the offline private key")
	switch args[0] {
	case "keygen":
		publicPath := flags.String("public", "", "destination public key path")
		if err := flags.Parse(args[1:]); err != nil {
			return err
		}
		if flags.NArg() != 0 || *privatePath == "" || *publicPath == "" || *privatePath == *publicPath {
			return errors.New(usage)
		}
		pub, priv, err := ed25519.GenerateKey(rand.Reader)
		if err != nil {
			return err
		}
		if err := createFile(*privatePath, []byte(base64.StdEncoding.EncodeToString(priv)+"\n"), 0600); err != nil {
			return err
		}
		if err := createFile(*publicPath, []byte(base64.StdEncoding.EncodeToString(pub)+"\n"), 0644); err != nil {
			return fmt.Errorf("private key created, public key creation failed: %w", err)
		}
		return nil
	case "trust":
		generation := flags.Int64("generation", 0, "strictly increasing positive generation")
		out := flags.String("out", "", "destination signed trust bundle")
		revoke := flags.Bool("revoke-all", false, "remove every release signer")
		keys := make([]string, 0)
		flags.Func("public", "release public key path (repeatable)", func(path string) error {
			raw, err := readFile(path, 256)
			if err != nil {
				return err
			}
			keys = append(keys, strings.TrimSpace(string(raw)))
			return nil
		})
		if err := flags.Parse(args[1:]); err != nil {
			return err
		}
		if flags.NArg() != 0 || *privatePath == "" || *out == "" || (len(keys) == 0) != *revoke {
			return errors.New(usage)
		}
		private, err := readPrivate(*privatePath)
		if err != nil {
			return err
		}
		bundle, err := release.SignTrust(*generation, keys, private)
		if err != nil {
			return err
		}
		return writeSigned(*out, bundle)
	case "sign":
		manifestPath := flags.String("manifest", "", "input manifest JSON")
		out := flags.String("out", "", "destination signed envelope JSON")
		if err := flags.Parse(args[1:]); err != nil {
			return err
		}
		if flags.NArg() != 0 || *privatePath == "" || *manifestPath == "" || *out == "" {
			return errors.New(usage)
		}
		key, err := readPrivate(*privatePath)
		if err != nil {
			return err
		}
		data, err := readFile(*manifestPath, release.MaxManifestBytes)
		if err != nil {
			return err
		}
		var manifest release.Manifest
		if err := json.Unmarshal(data, &manifest); err != nil {
			return err
		}
		if !time.Now().Before(manifest.ExpiresAt) {
			return errors.New("manifest has expired")
		}
		envelope, err := release.Sign(manifest, ed25519.PrivateKey(key))
		if err != nil {
			return err
		}
		return writeSigned(*out, envelope)
	default:
		return errors.New(usage)
	}
}

func readPrivate(path string) (ed25519.PrivateKey, error) {
	raw, err := readFile(path, 256)
	if err != nil {
		return nil, err
	}
	keyText := strings.TrimSpace(string(raw))
	key, err := base64.StdEncoding.Strict().DecodeString(keyText)
	if err != nil || len(key) != ed25519.PrivateKeySize || base64.StdEncoding.EncodeToString(key) != keyText {
		return nil, errors.New("invalid base64 private key")
	}
	return ed25519.PrivateKey(key), nil
}

func writeSigned(path string, v any) error {
	signed, err := json.Marshal(v)
	if err != nil {
		return err
	}
	return createFile(path, append(signed, '\n'), 0600)
}

func readFile(path string, limit int64) ([]byte, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	data, err := io.ReadAll(io.LimitReader(f, limit+1))
	if err == nil && int64(len(data)) > limit {
		return nil, errors.New("input file exceeds size limit")
	}
	return data, err
}

func createFile(path string, data []byte, mode os.FileMode) error {
	f, err := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, mode)
	if err != nil {
		return err
	}
	if _, err := f.Write(data); err != nil {
		f.Close()
		os.Remove(path)
		return err
	}
	return f.Close()
}
