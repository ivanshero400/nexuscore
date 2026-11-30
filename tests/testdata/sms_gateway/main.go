// Command sms_gateway implements the two Twilio Verify calls used by the offline restore drills.
package main

import (
	"crypto/hmac"
	"crypto/tls"
	"encoding/json"
	"fmt"
	"log"
	"net"
	"net/http"
	"os"
	"regexp"
	"strings"
	"sync"
	"time"
)

type account struct {
	SID   string
	Token string
}

func main() {
	if len(os.Args) != 4 {
		log.Fatal("expected listen address, certificate and key paths")
	}
	var services map[string]account
	if err := json.Unmarshal([]byte(os.Getenv("SMS_FIXTURE_SERVICES")), &services); err != nil || len(services) == 0 {
		log.Fatal("invalid gateway service inventory")
	}
	code := os.Getenv("SMS_FIXTURE_CODE")
	if !regexp.MustCompile(`^[0-9]{6}$`).MatchString(code) {
		log.Fatal("invalid gateway test code")
	}
	pair, err := tls.LoadX509KeyPair(os.Args[2], os.Args[3])
	if err != nil {
		log.Fatal("could not load fixture TLS key pair")
	}
	validPhone := regexp.MustCompile(`^\+[1-9][0-9]{6,14}$`)
	var mu sync.Mutex
	pending := make(map[[2]string]bool)
	handler := func(w http.ResponseWriter, r *http.Request) {
		service, action, ok := strings.Cut(strings.TrimPrefix(r.URL.Path, "/v2/Services/"), "/")
		account, exists := services[service]
		user, token, auth := r.BasicAuth()
		if !ok || !exists || r.URL.Path != "/v2/Services/"+service+"/"+action ||
			r.Method != http.MethodPost || r.Host != "verify.twilio.com" || r.URL.RawQuery != "" {
			http.NotFound(w, r)
			return
		}
		if !auth || user != account.SID || !hmac.Equal([]byte(token), []byte(account.Token)) {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		r.Body = http.MaxBytesReader(w, r.Body, 1024)
		if r.ParseForm() != nil || len(r.PostForm) != 2 || len(r.PostForm["To"]) != 1 {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		phone := r.PostForm.Get("To")
		if !validPhone.MatchString(phone) {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		key := [2]string{service, phone}
		status, valid := "pending", false
		mu.Lock()
		defer mu.Unlock()
		switch action {
		case "Verifications":
			if len(r.PostForm["Channel"]) != 1 || r.PostForm.Get("Channel") != "sms" {
				w.WriteHeader(http.StatusBadRequest)
				return
			}
			pending[key] = true
			fmt.Println(service, "sends")
		case "VerificationCheck":
			if len(r.PostForm["Code"]) != 1 {
				w.WriteHeader(http.StatusBadRequest)
				return
			}
			fmt.Println(service, "checks")
			if pending[key] && hmac.Equal([]byte(r.PostForm.Get("Code")), []byte(code)) {
				delete(pending, key)
				status, valid = "approved", true
			}
		default:
			http.NotFound(w, r)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(map[string]any{"service_sid": service, "to": phone, "status": status, "valid": valid})
	}
	listener, err := net.Listen("tcp4", os.Args[1])
	if err != nil {
		log.Fatal("could not bind fixture TLS listener")
	}
	config := &tls.Config{MinVersion: tls.VersionTLS12, Certificates: []tls.Certificate{pair}}
	server := &http.Server{Handler: http.HandlerFunc(handler), ReadTimeout: 5 * time.Second, WriteTimeout: 5 * time.Second}
	fmt.Println("ready")
	log.Fatal(server.Serve(tls.NewListener(listener, config)))
}
