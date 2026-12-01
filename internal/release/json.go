package release

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"strconv"
	"strings"
	"unicode/utf8"
)

func canonical(value any, normalizeNumbers bool) ([]byte, error) {
	data, err := json.Marshal(value)
	if err != nil {
		return nil, err
	}
	parsed, err := parse(data, normalizeNumbers)
	if err != nil {
		return nil, err
	}
	return json.Marshal(parsed)
}

// ValidateObjectFields requires an object with the exact listed non-null fields
// and rejects ambiguous JSON such as duplicate names.
func ValidateObjectFields(data []byte, fields ...string) error {
	return validateObjectFields(data, "", fields...)
}

func validateObjectFields(data []byte, optional string, fields ...string) error {
	value, err := parse(data, false)
	if err != nil {
		return err
	}
	obj, ok := value.(map[string]any)
	if !ok {
		return errors.New("expected an object")
	}
	if optional != "" {
		if v, present := obj[optional]; present {
			if v == nil {
				return fmt.Errorf("null field %q", optional)
			}
			delete(obj, optional)
		}
	}
	if len(obj) != len(fields) {
		return errors.New("unexpected object fields")
	}
	for _, name := range fields {
		if obj[name] == nil {
			return fmt.Errorf("missing or null field %q", name)
		}
	}
	return nil
}

// encoding/json normally accepts duplicate names and replaces malformed Unicode
// with U+FFFD. Avoid two parsers assigning different meanings to signed bytes.
func parse(data []byte, normalizeNumbers bool) (any, error) {
	if !utf8.Valid(data) || !validEscapes(data) {
		return nil, errors.New("invalid Unicode in JSON")
	}
	dec := json.NewDecoder(bytes.NewReader(data))
	dec.UseNumber()
	value, err := parseValue(dec, 0, normalizeNumbers)
	if err != nil {
		return nil, err
	}
	if _, err := dec.Token(); err != io.EOF {
		return nil, errors.New("trailing JSON data")
	}
	return value, nil
}

func parseValue(dec *json.Decoder, depth int, normalizeNumbers bool) (any, error) {
	if depth > 128 {
		return nil, errors.New("JSON nesting exceeds limit")
	}
	token, err := dec.Token()
	if err != nil {
		return nil, err
	}
	switch token {
	case json.Delim('{'):
		object := make(map[string]any)
		for dec.More() {
			name, err := dec.Token()
			if err != nil {
				return nil, err
			}
			key, ok := name.(string)
			if !ok {
				return nil, errors.New("expected JSON property name")
			}
			if _, exists := object[key]; exists {
				return nil, errors.New("duplicate JSON property")
			}
			object[key], err = parseValue(dec, depth+1, normalizeNumbers)
			if err != nil {
				return nil, err
			}
		}
		_, err = dec.Token()
		return object, err
	case json.Delim('['):
		items := make([]any, 0)
		for dec.More() {
			item, err := parseValue(dec, depth+1, normalizeNumbers)
			if err != nil {
				return nil, err
			}
			items = append(items, item)
		}
		_, err = dec.Token()
		return items, err
	default:
		if n, ok := token.(json.Number); ok && normalizeNumbers {
			return decimal(n)
		}
		return token, nil
	}
}

// decimal emits a unique coefficient and base-ten exponent for each exact value.
// It never expands an exponent into unbounded leading or trailing zeroes.
func decimal(number json.Number) (json.Number, error) {
	value := number.String()
	negative := strings.HasPrefix(value, "-")
	value = strings.TrimPrefix(value, "-")
	var exponent int64
	if i := strings.IndexAny(value, "eE"); i >= 0 {
		var err error
		exponent, err = strconv.ParseInt(value[i+1:], 10, 32)
		if err != nil {
			return "", errors.New("decimal exponent out of range")
		}
		value = value[:i]
	}
	if i := strings.IndexByte(value, '.'); i >= 0 {
		exponent -= int64(len(value) - i - 1)
		value = value[:i] + value[i+1:]
	}
	digits := strings.TrimLeft(value, "0")
	if digits == "" {
		return json.Number("0"), nil
	}
	coefficient := strings.TrimRight(digits, "0")
	exponent += int64(len(digits) - len(coefficient))
	if negative {
		coefficient = "-" + coefficient
	}
	if exponent != 0 {
		coefficient += "e" + strconv.FormatInt(exponent, 10)
	}
	return json.Number(coefficient), nil
}

func validEscapes(data []byte) bool {
	inString := false
	for i := 0; i < len(data); i++ {
		switch data[i] {
		case '"':
			inString = !inString
		case '\\':
			if !inString {
				continue
			}
			i++
			if i >= len(data) {
				return false
			}
			if data[i] != 'u' {
				continue
			}
			unit, ok := hexUnit(data[i+1:])
			if !ok || (unit >= 0xdc00 && unit <= 0xdfff) {
				return false
			}
			i += 4
			if unit >= 0xd800 && unit <= 0xdbff {
				if len(data)-i <= 6 || data[i+1] != '\\' || data[i+2] != 'u' {
					return false
				}
				next, ok := hexUnit(data[i+3:])
				if !ok || next < 0xdc00 || next > 0xdfff {
					return false
				}
				i += 6
			}
		}
	}
	return true
}

func hexUnit(b []byte) (uint64, bool) {
	if len(b) < 4 {
		return 0, false
	}
	v, err := strconv.ParseUint(string(b[:4]), 16, 16)
	return v, err == nil
}
