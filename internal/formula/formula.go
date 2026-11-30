// Package formula compiles bounded, pure expressions over signed 64-bit integers.
// Arguments are positional (arg0 through arg7). In increasing precedence order,
// expressions support one comparison per group, addition and subtraction,
// multiplication, division and remainder, and unary negation. Parentheses group
// expressions. min and max take two arguments; choose evaluates only the branch
// selected by its first argument (zero is false). require(condition, value)
// evaluates the value only if the condition is nonzero.
package formula

import (
	"errors"
	"math"
)

const (
	MaxSourceBytes = 1024
	MaxDepth       = 16
	MaxNodes       = 128
	MaxArity       = 8
)

type failure struct{ code, message string }

func (e *failure) Error() string { return e.message }

var (
	denied       = &failure{"function_capability_denied", "The expression uses an unavailable name, operation or capability."}
	limit        = &failure{"function_limit", "The expression exceeds an execution or compilation limit."}
	invalid      = &failure{"function_invalid_expression", "The expression or argument count is invalid."}
	precondition = &failure{"function_precondition", "The function precondition was not satisfied."}
	arithmetic   = &failure{"function_arithmetic", "The calculation overflows int64 or divides by zero."}
)

// Code returns the machine-readable code for a formula error, or the empty
// string for nil or an unrelated error. Wrapped errors retain their code.
func Code(err error) string {
	var f *failure
	if errors.As(err, &f) {
		return f.code
	}
	return ""
}

// A Program is immutable and can be evaluated concurrently.
type Program struct {
	root  *node
	arity int
}

type node struct {
	op       string
	value    int64
	children [3]*node
	depth    int
}

func (p *Program) Eval(args []int64) (int64, error) {
	if p == nil || p.root == nil || len(args) != p.arity {
		return 0, invalid
	}
	return p.root.eval(args)
}

func (n *node) eval(args []int64) (int64, error) {
	switch n.op {
	case "literal":
		return n.value, nil
	case "arg":
		return args[n.value], nil
	}
	left, err := n.children[0].eval(args)
	if err != nil {
		return 0, err
	}
	switch n.op {
	case "group":
		return left, nil
	case "neg":
		if left == math.MinInt64 {
			return 0, arithmetic
		}
		return -left, nil
	case "require":
		if left == 0 {
			return 0, precondition
		}
		return n.children[1].eval(args)
	case "choose":
		if left != 0 {
			return n.children[1].eval(args)
		}
		return n.children[2].eval(args)
	}
	right, err := n.children[1].eval(args)
	if err != nil {
		return 0, err
	}
	switch n.op {
	case "+":
		if right > 0 && left > math.MaxInt64-right || right < 0 && left < math.MinInt64-right {
			return 0, arithmetic
		}
		return left + right, nil
	case "-":
		if right > 0 && left < math.MinInt64+right || right < 0 && left > math.MaxInt64+right {
			return 0, arithmetic
		}
		return left - right, nil
	case "*":
		if left == 0 || right == 0 {
			return 0, nil
		}
		if left == math.MinInt64 && right == -1 || right == math.MinInt64 && left == -1 {
			return 0, arithmetic
		}
		product := left * right
		// Go specifies wrapping signed multiplication. Dividing the candidate
		// by the nonzero operand detects any bits lost to overflow.
		if product/right != left {
			return 0, arithmetic
		}
		return product, nil
	case "/":
		if right == 0 || left == math.MinInt64 && right == -1 {
			return 0, arithmetic
		}
		return left / right, nil
	case "%":
		if right == 0 {
			return 0, arithmetic
		}
		return left % right, nil
	case "min":
		return min(left, right), nil
	case "max":
		return max(left, right), nil
	case "==":
		return boolean(left == right), nil
	case "!=":
		return boolean(left != right), nil
	case "<":
		return boolean(left < right), nil
	case "<=":
		return boolean(left <= right), nil
	case ">":
		return boolean(left > right), nil
	case ">=":
		return boolean(left >= right), nil
	default:
		return 0, invalid
	}
}
func boolean(v bool) int64 {
	if v {
		return 1
	}
	return 0
}
