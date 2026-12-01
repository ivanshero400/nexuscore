import importlib.util
import unittest
from pathlib import Path


formula_path = Path(__file__).resolve().parents[1] / "flask" / "formula.py"
spec = importlib.util.spec_from_file_location("standalone_formula", formula_path)
formula = importlib.util.module_from_spec(spec)
spec.loader.exec_module(formula)
compile_formula = formula.compile_formula
FormulaError = formula.FormulaError


class FormulaTests(unittest.TestCase):
    def assert_code(self, code, operation, *args):
        with self.assertRaises(FormulaError) as caught:
            operation(*args)
        self.assertEqual(caught.exception.code, code)

    def test_operator_contract(self):
        cases = [
            ("1 + 2 * 5 - 7", [], 4), ("(1+2)*5", [], 15),
            ("9-3-1", [], 5), ("64/4/4", [], 4), ("--3", [], 3),
            ("min(max(arg0, 10),arg1)", [12, 11], 11),
            ("arg7", list(range(8)), 7), ("arg0 + -arg1", [-1, -1], 0),
            ("require(arg0 > 0, arg0 * arg1)", [3, 125], 375),
            ("choose(arg0 != 0, 100 / arg0, 0)", [0], 0),
            ("choose(-5, max(20,30), 9223372036854775807+1)", [], 30),
            ("choose(0, require(0, 1), require(1, 5))", [], 5),
            ("1+5 == 2*3", [], 1), ("2 != 2", [], 0), ("2<3", [], 1),
            ("2<=2", [], 1), ("3>2", [], 1), ("3>=4", [], 0), ("(1<2)==1", [], 1),
            ("-9223372036854775808", [], -(1 << 63)),
            ("9223372036854775807", [], (1 << 63) - 1),
            ("\t- " + "0" * 800 + "9223372036854775808\r\n", [], -(1 << 63)),
        ]
        for source, args, want in cases:
            with self.subTest(source=source):
                value = compile_formula(source, len(args))(args)
                self.assertIs(type(value), int)
                self.assertEqual(value, want)

    def test_signed_division_and_remainder(self):
        div = compile_formula("arg0 / arg1", 2)
        rem = compile_formula("arg0 % arg1", 2)
        for a, b, q, r in [(7, 3, 2, 1), (-7, 3, -2, -1), (7, -3, -2, 1),
                            (-7, -3, 2, -1), (2**63-1, 3, 3074457345618258602, 1)]:
            with self.subTest(a=a, b=b):
                self.assertEqual(div([a, b]), q)
                self.assertEqual(rem([a, b]), r)
        self.assertEqual(rem([-(1 << 63), -1]), 0)

    def test_evaluation_errors(self):
        for source in ("9223372036854775807 + 1", "-9223372036854775808 - 1",
                       "--9223372036854775808", "-9223372036854775808/-1",
                       "3037000500*3037000500", "1/0", "1%0", "require(1,1/0)"):
            with self.subTest(source=source):
                self.assert_code("function_arithmetic", compile_formula(source, 0), [])
        self.assert_code("function_precondition", compile_formula("require(0,1/0)", 0), [])
        run = compile_formula("arg0", 1)
        for args in ([], [1, 2], [True], [1.0], ["1"], [1 << 63], [-(1 << 63) - 1]):
            with self.subTest(args=args):
                self.assert_code("function_invalid_expression", run, args)

    def test_rejected_sources(self):
        by_code = {
            "function_capability_denied": [
                "arg2", "ARG0", "arg00", "arg0(1)", "choose(0,unknown(1),1)",
                "require(0,unknown(1))", "arg0 = 3", "1||2", "1;2", "get(0)",
            ],
            "function_invalid_expression": [
                "", "(", "1 2", "2+", "min(1)", "max(1,2,3)", "require(1,2,3)",
                "choose(1,2)", "1<2<3", "1==", "٣", "\x00", "3//1",
                "require(0,1+)", "9223372036854775808", "-9223372036854775809",
            ],
        }
        for code, sources in by_code.items():
            for source in sources:
                with self.subTest(source=source):
                    self.assert_code(code, compile_formula, source, 2)

    def test_limit_boundaries(self):
        tree = "1"
        for _ in range(6):
            tree = f"min({tree},{tree})"
        for source in (" " * 1023 + "1", "(" * 15 + "1" + ")" * 15,
                       "1" + "+1" * 15, "(" + tree + ")"):
            with self.subTest(source=source):
                compile_formula(source, 0)([])
        for source, arity in ((" " * 1024 + "1", 0), ("é" * 513, 0),
                              ("(" * 16 + "1" + ")" * 16, 0), ("-" * 16 + "arg0", 1),
                              ("1" + "+1" * 16, 0), ("((" + tree + "))", 0), ("1", -1), ("1", 9)):
            with self.subTest(source=source, arity=arity):
                self.assert_code("function_limit", compile_formula, source, arity)


if __name__ == "__main__":
    unittest.main()
