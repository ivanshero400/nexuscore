package formula

import (
	"errors"
	"fmt"
	"math"
	"math/big"
	"strings"
	"testing"
)

func TestFormulaEvaluation(t *testing.T) {
	for _, c := range []struct {
		source string
		args   []int64
		want   int64
	}{
		{"1 + 2 * 5 - 7", nil, 4}, {"(1+2)*5", nil, 15}, {"9-3-1", nil, 5}, {"64/4/4", nil, 4},
		{"-7/2", nil, -3}, {"-7 % 2", nil, -1}, {"-9223372036854775808 % -1", nil, 0},
		{"-9223372036854775808", nil, math.MinInt64}, {"9223372036854775807", nil, math.MaxInt64},
		{"--3", nil, 3}, {"\tmin(max(arg0, 10),arg1)\n", []int64{12, 11}, 11},
		{"arg7", []int64{0, 1, 2, 3, 4, 5, 6, 7}, 7}, {"arg0 + -arg1", []int64{-1, -1}, 0},
		{"choose(arg0 != 0, 100 / arg0, 0)", []int64{0}, 0},
		{"choose(-5, max(20,30), 9223372036854775807+1)", nil, 30},
		{"choose(arg0, 1/0, choose(arg1, 3, -4))", []int64{0, 0}, -4},
		{"1+5 == 2*3", nil, 1}, {"2 != 2", nil, 0}, {"2<3", nil, 1}, {"2<=2", nil, 1}, {"3>2", nil, 1}, {"3>=4", nil, 0},
		{"(1<2)==1", nil, 1},
	} {
		t.Run(c.source, func(t *testing.T) {
			p, err := Compile(c.source, len(c.args))
			if err != nil {
				t.Fatal(err)
			}
			n, err := p.Eval(c.args)
			if err != nil || n != c.want {
				t.Fatalf("got %d (%v), want %d", n, err, c.want)
			}
		})
	}
}

func TestCompileErrors(t *testing.T) {
	groups := []struct {
		code   string
		inputs []string
	}{
		{"function_capability_denied", []string{"arg2", "arg8", "ARG0", "arg00", "arg0(1)", "os.getenv(1)", "http(1)", "choose(0, unknown(1), 1)", "arg0 = 3", "1;2", "a[0]", "1 || 2", "2 ^ 3", "'text'"}},
		{"function_invalid_expression", []string{"", " ", "()", "(1", "1)", "1 2", "2+", "min(1)", "max(1,2,3)", "choose(1,2)", "min", "min(,)", "1<2<3", "1==", "3 / / 1", "9223372036854775808", "-9223372036854775809", "\x00", "١"}},
	}
	for _, group := range groups {
		for _, source := range group.inputs {
			t.Run(source, func(t *testing.T) {
				p, err := Compile(source, 2)
				if p != nil || Code(err) != group.code {
					t.Fatalf("got program %v and code %q, want %q", p != nil, Code(err), group.code)
				}
			})
		}
	}
}
func TestFormulaLimits(t *testing.T) {
	assert := func(source string, arity int, code string) {
		t.Helper()
		_, err := Compile(source, arity)
		if Code(err) != code {
			t.Fatalf("arity=%d byte_length=%d: got %q, want %q", arity, len(source), Code(err), code)
		}
	}
	assert("1"+strings.Repeat(" ", MaxSourceBytes-1), 0, "")
	assert("1"+strings.Repeat(" ", MaxSourceBytes), 0, "function_limit")
	assert("1", -1, "function_limit")
	assert("1", MaxArity+1, "function_limit")
	group := func(n int) string { return strings.Repeat("(", n) + "1" + strings.Repeat(")", n) }
	assert(group(MaxDepth-1), 0, "")
	assert(group(MaxDepth), 0, "function_limit")
	assert("1"+strings.Repeat("+1", MaxDepth-1), 0, "")
	assert("1"+strings.Repeat("+1", MaxDepth), 0, "function_limit")
	assert(strings.Repeat("-", MaxDepth)+"arg0", 1, "function_limit")
	tree := "1"
	for i := 0; i < 6; i++ {
		tree = "min(" + tree + "," + tree + ")"
	}
	// 64 leaves plus 63 min nodes and one optional grouping node.
	assert("("+tree+")", 0, "")
	assert("(("+tree+"))", 0, "function_limit")
}
func TestFormulaArithmetic(t *testing.T) {
	for _, src := range []string{
		"9223372036854775807+1", "-9223372036854775808+-1", "-9223372036854775808-1", "9223372036854775807- -1",
		"9223372036854775807*2", "-9223372036854775808 * -1", "-1 * -9223372036854775808",
		"--9223372036854775808", "-9223372036854775808 / -1", "1/0", "1%0", "choose(1,1/0,0)",
	} {
		p, err := Compile(src, 0)
		if err != nil {
			t.Fatal(src, err)
		}
		if _, err = p.Eval(nil); Code(err) != "function_arithmetic" {
			t.Fatalf("%s: got %v", src, err)
		}
	}
	// Compare all sign combinations near the 64-bit boundaries with independent
	// exact arithmetic, including products whose wrap value has the same sign.
	values := []int64{math.MinInt64, math.MinInt64 + 1, -3037000500, -7, -1, 0, 1, 7, 3037000500, math.MaxInt64 - 1, math.MaxInt64}
	for _, op := range []string{"+", "-", "*"} {
		p, err := Compile("arg0"+op+"arg1", 2)
		if err != nil {
			t.Fatal(err)
		}
		for _, a := range values {
			for _, b := range values {
				want := big.NewInt(a)
				switch op {
				case "+":
					want.Add(want, big.NewInt(b))
				case "-":
					want.Sub(want, big.NewInt(b))
				case "*":
					want.Mul(want, big.NewInt(b))
				}
				got, err := p.Eval([]int64{a, b})
				if want.IsInt64() {
					if err != nil || got != want.Int64() {
						t.Fatal(a, op, b, got, err)
					}
				} else if Code(err) != "function_arithmetic" {
					t.Fatal("undetected overflow", a, op, b)
				}
			}
		}
	}
}
func TestEvalContract(t *testing.T) {
	p, err := Compile("arg0", 1)
	if err != nil {
		t.Fatal(err)
	}
	for _, args := range [][]int64{nil, {1, 2}} {
		if _, err = p.Eval(args); Code(err) != "function_invalid_expression" {
			t.Fatal("wrong arity accepted")
		}
	}
	_, err = (*Program)(nil).Eval(nil)
	if Code(err) != "function_invalid_expression" {
		t.Fatal(err)
	}
	_, err = Compile("missing", 1)
	if Code(fmt.Errorf("wrapped: %w", err)) != "function_capability_denied" {
		t.Fatal("wrapped error lost its code")
	}
	if Code(nil) != "" || Code(errors.New("unrelated")) != "" {
		t.Fatal("unrelated error mislabeled")
	}
}

func TestRequire(t *testing.T) {
	p, err := Compile("require(arg0 > 0, arg0 * arg1)", 2)
	if err != nil {
		t.Fatal(err)
	}
	value, err := p.Eval([]int64{3, 125})
	if err != nil || value != 375 {
		t.Fatal(value, err)
	}
	for _, qty := range []int64{0, -2, math.MinInt64} {
		if _, err := p.Eval([]int64{qty, 125}); Code(err) != "function_precondition" {
			t.Fatalf("quantity %d: got %v", qty, err)
		}
	}
	for _, test := range []struct {
		source string
		want   int64
		code   string
	}{
		{"require(0, 1 / 0)", 0, "function_precondition"},
		{"require(-3, 0)", 0, ""},
		{"require(1, 1/0)", 0, "function_arithmetic"},
		{"require(1/0, 2)", 0, "function_arithmetic"},
		{"choose(0, require(0, 2), 3)", 3, ""},
	} {
		p, err := Compile(test.source, 0)
		if err != nil {
			t.Fatal(test.source, err)
		}
		value, err := p.Eval(nil)
		if value != test.want || Code(err) != test.code {
			t.Fatal(test.source, value, err)
		}
	}
	for _, test := range []struct{ source, code string }{
		{"require(0, unknown(1))", "function_capability_denied"},
		{"require(unknown(1), 0)", "function_capability_denied"},
		{"require(0, 2+)", "function_invalid_expression"},
		{"require(0)", "function_invalid_expression"},
		{"require(0, 1, 2)", "function_invalid_expression"},
	} {
		if _, err := Compile(test.source, 0); Code(err) != test.code {
			t.Fatal(test.source, err)
		}
	}
}
