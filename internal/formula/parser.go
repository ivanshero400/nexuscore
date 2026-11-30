package formula

import (
	"math"
	"strconv"
)

type token struct {
	kind string
	text string
}

func digit(b byte) bool  { return b >= '0' && b <= '9' }
func letter(b byte) bool { return b >= 'a' && b <= 'z' || b >= 'A' && b <= 'Z' || b == '_' }
func tokenize(src string, arity int) ([]token, error) {
	var tokens []token
	for pos := 0; pos < len(src); {
		start := pos
		b := src[pos]
		pos++
		switch {
		case b == ' ' || b == '\t' || b == '\r' || b == '\n':
			continue
		case digit(b):
			for pos < len(src) && digit(src[pos]) {
				pos++
			}
			tokens = append(tokens, token{"number", src[start:pos]})
		case letter(b):
			for pos < len(src) && (letter(src[pos]) || digit(src[pos])) {
				pos++
			}
			name := src[start:pos]
			switch name {
			case "min", "max", "choose", "require":
				tokens = append(tokens, token{kind: name})
			default:
				if len(name) != 4 || name[:3] != "arg" || !digit(name[3]) || int(name[3]-'0') >= arity {
					return nil, denied
				}
				tokens = append(tokens, token{"arg", name})
			}
		case b == '+' || b == '-' || b == '*' || b == '/' || b == '%' || b == '(' || b == ')' || b == ',':
			tokens = append(tokens, token{kind: src[start:pos]})
		case b == '<' || b == '>' || b == '=' || b == '!':
			if pos < len(src) && src[pos] == '=' {
				pos++
			} else if b == '=' || b == '!' {
				return nil, denied
			}
			tokens = append(tokens, token{kind: src[start:pos]})
		case b < 0x20 || b >= 0x7f:
			return nil, invalid
		default:
			return nil, denied
		}
	}
	return append(tokens, token{kind: "end"}), nil
}

type parser struct {
	tokens []token
	pos    int
	nodes  int
	err    error
}

// Compile validates every branch, including those skipped by choose or require at run
// time. Literal decimals outside the int64 range are invalid expressions.
func Compile(source string, arity int) (*Program, error) {
	if len(source) > MaxSourceBytes || arity < 0 || arity > MaxArity {
		return nil, limit
	}
	tokens, err := tokenize(source, arity)
	if err != nil {
		return nil, err
	}
	p := parser{tokens: tokens}
	root := p.expr(1)
	p.expect("end")
	if p.err != nil {
		return nil, p.err
	}
	return &Program{root: root, arity: arity}, nil
}

func (p *parser) reject(err error) *node {
	if p.err == nil {
		p.err = err
	}
	return nil
}
func (p *parser) peek() string { return p.tokens[p.pos].kind }
func (p *parser) take() token {
	t := p.tokens[p.pos]
	if t.kind != "end" {
		p.pos++
	}
	return t
}
func (p *parser) expect(kind string) {
	if p.err != nil {
		return
	}
	if p.peek() != kind {
		p.reject(invalid)
		return
	}
	p.take()
}
func (p *parser) make(op string, value int64, children ...*node) *node {
	if p.err != nil {
		return nil
	}
	n := node{op: op, value: value, depth: 1}
	for i, child := range children {
		n.children[i] = child
		n.depth = max(n.depth, 1+child.depth)
	}
	p.nodes++
	if n.depth > MaxDepth || p.nodes > MaxNodes {
		return p.reject(limit)
	}
	return &n
}
func (p *parser) expr(nesting int) *node {
	if p.err != nil {
		return nil
	}
	if nesting > MaxDepth {
		return p.reject(limit)
	}
	left := p.sum(nesting)
	switch p.peek() {
	case "==", "!=", "<", "<=", ">", ">=":
		op := p.take().kind
		return p.make(op, 0, left, p.sum(nesting))
	default:
		return left
	}
}
func (p *parser) sum(nesting int) *node {
	n := p.product(nesting)
	for p.err == nil && (p.peek() == "+" || p.peek() == "-") {
		op := p.take().kind
		n = p.make(op, 0, n, p.product(nesting))
	}
	return n
}
func (p *parser) product(nesting int) *node {
	n := p.unary(nesting)
	for p.err == nil && (p.peek() == "*" || p.peek() == "/" || p.peek() == "%") {
		op := p.take().kind
		n = p.make(op, 0, n, p.unary(nesting))
	}
	return n
}
func (p *parser) unary(nesting int) *node {
	if p.err != nil {
		return nil
	}
	if nesting > MaxDepth {
		return p.reject(limit)
	}
	t := p.take()
	switch t.kind {
	case "-":
		if p.peek() == "number" {
			// The magnitude of MinInt64 is representable only under this sign.
			mag, e := strconv.ParseUint(p.tokens[p.pos].text, 10, 64)
			if e == nil && mag == uint64(1)<<63 {
				p.take()
				return p.make("literal", math.MinInt64)
			}
		}
		return p.make("neg", 0, p.unary(nesting+1))
	case "number":
		n, e := strconv.ParseInt(t.text, 10, 64)
		if e != nil {
			return p.reject(invalid)
		}
		return p.make("literal", n)
	case "arg":
		if p.peek() == "(" {
			return p.reject(denied)
		}
		return p.make("arg", int64(t.text[3]-'0'))
	case "(":
		n := p.expr(nesting + 1)
		p.expect(")")
		return p.make("group", 0, n)
	case "min", "max", "choose", "require":
		p.expect("(")
		a := p.expr(nesting + 1)
		p.expect(",")
		b := p.expr(nesting + 1)
		if t.kind == "choose" {
			p.expect(",")
			c := p.expr(nesting + 1)
			p.expect(")")
			return p.make(t.kind, 0, a, b, c)
		}
		p.expect(")")
		return p.make(t.kind, 0, a, b)
	default:
		return p.reject(invalid)
	}
}
