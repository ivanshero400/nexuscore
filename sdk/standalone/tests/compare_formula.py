"""Compare the standalone interpreter with internal/formula using a deterministic corpus."""

import importlib.util
import json
import os
from pathlib import Path
import random
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parents[3]
MODULE = ROOT / "sdk/standalone/flask/formula.py"
SEED = 20261201
BOUNDARIES = [-(2**63), -(2**63) + 1, -3037000500, -1, 0, 1, 3037000500, 2**63 - 2, 2**63 - 1]
OPERATORS = ("+", "-", "*", "/", "%", "<=", "!=", ">", "==", "<", ">=")
REJECTED = (
    "", " ", "()", "(1", "1)", "1 2", "2+", "min(1)", "max(1,2,3)",
    "choose(1,2)", "min", "min(,)", "1<2<3", "1==", "3 / / 1", "9223372036854775808",
    "-9223372036854775809", "arg2", "arg8", "ARG0", "arg00", "arg0(1)",
    "choose(0, unknown(1), 1)", "arg0 = 3", "1;2", "2 ^ 3", "'text'",
)


def expression(rng, depth):
    if depth == 0 or rng.randrange(4) == 0:
        return rng.choice(["3", "0", "-1", "arg0", "arg1", "9223372036854775807"])
    op = rng.choice(["choose", "require", "min", "max", "+", "-", "*", "/", "%", "==", "neg", "group"])
    left = expression(rng, depth - 1)
    if op == "neg":
        return f"-{left}"
    if op == "group":
        return f"({left})"
    right = expression(rng, depth - 1)
    if op == "choose":
        return f"choose({left},{right},{expression(rng, depth - 1)})"
    if op in ("require", "min", "max"):
        return f"{op}({left},{right})"
    return f"({left}{op}{right})"


def cases():
    for left in BOUNDARIES:
        for right in BOUNDARIES:
            for op in OPERATORS:
                yield f"arg0{op}arg1", [left, right]
    rng = random.Random(SEED)
    for _ in range(1024):
        yield expression(rng, 4), rng.choices(BOUNDARIES, k=2)
    for source in REJECTED:
        yield source, [0, 0]


# The overlay injects this test into the Go package only for this invocation.
# This lets the test call the actual compiler without installing a service.
GO_TEST = """
package formula

import (
    "encoding/json"
    "os"
    "testing"
)

func TestStandaloneParity(t *testing.T) {
    var rows []struct {
        Source string
        Args []int64
        Want int64
        Code string
    }
    payload, err := os.ReadFile(os.Getenv("NEXUS_FORMULA_CORPUS"))
    if err != nil {
        t.Fatal(err)
    }
    if err = json.Unmarshal(payload, &rows); err != nil {
        t.Fatal(err)
    }
    for i, row := range rows {
        program, err := Compile(row.Source, len(row.Args))
        var got int64
        if err == nil {
            got, err = program.Eval(row.Args)
        }
        if got != row.Want || Code(err) != row.Code {
            t.Fatalf("case %d formula %q args %v: Go (%d, %q), Python (%d, %q)",
                i, row.Source, row.Args, got, Code(err), row.Want, row.Code)
        }
    }
    t.Logf("%d Go/Python parity cases", len(rows))
}
"""


def main():
    spec = importlib.util.spec_from_file_location("standalone_formula", MODULE)
    formula = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(formula)
    rows = []
    for source, args in cases():
        try:
            value = formula.compile_formula(source, len(args))(args)
            code = ""
        except formula.FormulaError as exc:
            value, code = 0, exc.code
        rows.append({"source": source, "args": args, "want": value, "code": code})

    with tempfile.TemporaryDirectory(prefix="nexus-formula-") as name:
        tmp = Path(name)
        corpus = tmp / "cases.json"
        corpus.write_text(json.dumps(rows), encoding="utf-8")
        fixture = tmp / "parity_test.go"
        fixture.write_text(GO_TEST, encoding="utf-8")
        overlay = tmp / "overlay.json"
        target = ROOT / "internal/formula/standalone_parity_test.go"
        overlay.write_text(json.dumps({"Replace": {str(target): str(fixture)}}), encoding="utf-8")
        subprocess.run(
            ["go", "test", "-overlay", str(overlay), "-count=1", "./internal/formula",
             "-run", "^TestStandaloneParity$", "-v"],
            env={**os.environ, "NEXUS_FORMULA_CORPUS": str(corpus)},
            cwd=ROOT,
            check=True,
        )


if __name__ == "__main__":
    main()
