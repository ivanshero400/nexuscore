package engine

import (
	"crypto/rand"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"math"
	"regexp"
	"strconv"
	"strings"
	"time"
)

var uuidPattern = regexp.MustCompile(`^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$`)
var decimalPattern = regexp.MustCompile(`^[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$`)

func newID() (string, error) {
	var b [16]byte
	if _, err := rand.Read(b[:]); err != nil {
		return "", err
	}
	b[6] = (b[6] & 15) | 64
	b[8] = (b[8] & 63) | 128
	s := hex.EncodeToString(b[:])
	return s[:8] + "-" + s[8:12] + "-" + s[12:16] + "-" + s[16:20] + "-" + s[20:], nil
}

func numberText(v any) (string, bool) {
	switch n := v.(type) {
	case json.Number:
		return string(n), true
	case float64:
		return strconv.FormatFloat(n, 'g', -1, 64), true
	case int:
		return strconv.Itoa(n), true
	case int64:
		return strconv.FormatInt(n, 10), true
	}
	return "", false
}

// Values are bound separately from identifiers. Query strings have transport
// text types, so their conversion rules differ from JSON record bodies.
func value(f Field, v any, query bool) (any, error) {
	if v == nil {
		if f.Required {
			return nil, invalid(f.Name, "This field requires a value.")
		}
		return nil, nil
	}
	s, isString := v.(string)
	n, isNumber := numberText(v)
	kind := fieldTypes[f.Type].kind
	switch kind {
	case "text":
		if isString && !strings.ContainsRune(s, 0) {
			return s, nil
		}
	case "integer":
		if query && isString {
			n, isNumber = s, true
		}
		if isNumber {
			if _, ok := v.(float64); ok && math.Abs(v.(float64)) > 9007199254740991 {
				break
			}
			if i, err := strconv.ParseInt(n, 10, 64); err == nil {
				return strconv.FormatInt(i, 10), nil
			}
		}
	case "number":
		if query && isString {
			n, isNumber = s, true
		}
		if isNumber {
			if x, err := strconv.ParseFloat(n, 64); err == nil && !math.IsNaN(x) && !math.IsInf(x, 0) {
				return n, nil
			}
		}
	case "decimal":
		if isString {
			n, isNumber = s, true
		}
		if isNumber && decimalPattern.MatchString(n) {
			return n, nil
		}
	case "boolean":
		if b, ok := v.(bool); ok {
			return strconv.FormatBool(b), nil
		}
		if query && isString && (s == "true" || s == "false") {
			return s, nil
		}
	case "uuid":
		if isString && uuidPattern.MatchString(s) {
			return s, nil
		}
	case "date":
		if isString {
			if _, err := time.Parse("2006-01-02", s); err == nil {
				return s, nil
			}
		}
	case "timestamp":
		if isString {
			if _, err := time.Parse(time.RFC3339Nano, s); err == nil {
				return s, nil
			}
		}
	case "json":
		if query && isString {
			if json.Valid([]byte(s)) {
				return s, nil
			}
			break
		}
		if b, err := json.Marshal(v); err == nil {
			return string(b), nil
		}
	case "bytes":
		if isString {
			if b, err := base64.StdEncoding.DecodeString(s); err == nil {
				return b, nil
			}
		}
	}
	return nil, invalid(f.Name, "Expected a valid "+kind+" value.")
}

type bindings struct{ args []any }

func (b *bindings) add(f Field, v any, query bool) (string, error) {
	normalized, err := value(f, v, query)
	if err != nil {
		return "", err
	}
	b.args = append(b.args, normalized)
	p := fmt.Sprintf("$%d", len(b.args))
	if fieldTypes[f.Type].kind == "bytes" {
		return p + "::bytea", nil
	}
	return p + "::text::" + fieldTypes[f.Type].sql, nil
}
