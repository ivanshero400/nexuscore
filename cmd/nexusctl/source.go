package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"

	"gopkg.in/yaml.v3"
	"nexuscore/internal/server"
)

const maxSource = 1 << 20

func source(path string, stdin io.Reader) (json.RawMessage, error) {
	in := stdin
	if path != "-" {
		f, err := os.Open(path)
		if err != nil {
			return nil, err
		}
		defer f.Close()
		in = f
	}
	raw, err := readBounded(in, maxSource)
	if err != nil {
		return nil, err
	}
	isJSON := json.Valid(raw)
	if strings.EqualFold(filepath.Ext(path), ".json") && !isJSON {
		return nil, errors.New("invalid JSON definition")
	}
	d := yaml.NewDecoder(bytes.NewReader(raw))
	var doc yaml.Node
	if err := d.Decode(&doc); err != nil {
		return nil, fmt.Errorf("unable to parse definition: %w", err)
	}
	if d.Decode(new(yaml.Node)) != io.EOF || len(doc.Content) != 1 || doc.Content[0].Kind != yaml.MappingNode {
		return nil, errors.New("provide a single mapping document")
	}
	count := 0
	value, err := jsonValue(doc.Content[0], 0, &count)
	if err != nil {
		return nil, err
	}
	compiled, err := json.Marshal(value)
	if err != nil || len(compiled) > maxSource {
		return nil, errors.New("compiled definition exceeds the size limit or contains a non-JSON value")
	}
	if isJSON {
		// YAML scalar inference can differ from JSON for extreme numeric values.
		// Preserve original JSON tokens after checking the bounded, unique-key tree.
		compiled = bytes.TrimSpace(raw)
	}
	if err := server.ValidateDefinition(compiled); err != nil {
		return nil, err
	}
	return compiled, nil
}

func readBounded(in io.Reader, limit int64) ([]byte, error) {
	raw, err := io.ReadAll(io.LimitReader(in, limit+1))
	if err == nil && int64(len(raw)) > limit {
		err = errors.New("input exceeds the byte limit")
	}
	return raw, err
}

func jsonValue(n *yaml.Node, depth int, count *int) (any, error) {
	*count++
	if depth > 64 || *count > 65536 {
		return nil, errors.New("definition exceeds nesting or node limits")
	}
	if n.Anchor != "" || n.Kind == yaml.AliasNode || n.Style&yaml.TaggedStyle != 0 {
		return nil, fmt.Errorf("anchors, aliases and explicit tags are unsupported at line %d", n.Line)
	}
	switch n.Kind {
	case yaml.MappingNode:
		if n.Tag != "!!map" {
			return nil, errors.New("expected a plain mapping")
		}
		value := make(map[string]any)
		for i := 0; i < len(n.Content); i += 2 {
			k := n.Content[i]
			if k.Kind != yaml.ScalarNode || k.Tag != "!!str" || k.Anchor != "" || k.Style&yaml.TaggedStyle != 0 {
				return nil, fmt.Errorf("expected a plain string key at line %d", k.Line)
			}
			if _, ok := value[k.Value]; ok {
				return nil, fmt.Errorf("duplicate key at line %d", k.Line)
			}
			v, err := jsonValue(n.Content[i+1], depth+1, count)
			if err != nil {
				return nil, err
			}
			value[k.Value] = v
		}
		return value, nil
	case yaml.SequenceNode:
		value := make([]any, len(n.Content))
		for i, child := range n.Content {
			v, err := jsonValue(child, depth+1, count)
			if err != nil {
				return nil, err
			}
			value[i] = v
		}
		return value, nil
	case yaml.ScalarNode:
		switch n.Tag {
		case "!!str", "!!timestamp":
			return n.Value, nil
		case "!!null":
			return nil, nil
		case "!!bool":
			return strings.EqualFold(n.Value, "true"), nil
		case "!!int", "!!float":
			// Keep the exact numeric spelling. json.Marshal rejects non-JSON
			// numbers, including hexadecimal, NaN and infinities.
			return json.Number(n.Value), nil
		}
	}
	return nil, fmt.Errorf("unsupported YAML value at line %d", n.Line)
}
