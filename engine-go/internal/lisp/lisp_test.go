package lisp

import (
	"fmt"
	"log"
	"os"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"
)

// Values, costs and messages below were printed by the Python engine, which is the reference.

func TestPrograms(t *testing.T) {
	var m Machine // one for all, to see that nothing is left of the program before
	for _, c := range []struct {
		source, value string
		steps, cells  int
	}{
		{`(+ 1 2)`, `3`, 1, 0},
		{`(+ 0.1 0.2 0.3 -0.6)`, `1.1102230246251565e-16`, 1, 0},
		{`(/ 1 3)`, `1/3`, 1, 0},
		{`(/ 6 3)`, `2`, 1, 0},
		{`(/ 1.0 4)`, `0.25`, 1, 0},
		{`(* 4294967296 4294967296)`, `18446744073709551616`, 1, 0},
		{`(- 5)`, `-5`, 1, 0},
		{`(floor -7 2)`, `-4`, 1, 0},
		{`(round 5/2)`, `2`, 1, 0},
		{`(round 0.5)`, `0`, 1, 0},
		{`(truncate -7 2)`, `-3`, 1, 0},
		{`(mod -7 2)`, `1`, 1, 0},
		{`(rem -7 2)`, `-1`, 1, 0},
		{`(mod 5.5 -2)`, `-0.5`, 1, 0},
		{`(expt 2 64)`, `18446744073709551616`, 1, 0},
		{`(expt 2 0.5)`, `1.4142135623730951`, 1, 0},
		{`(expt 1/2 3)`, `1/8`, 1, 0},
		{`(sqrt 16)`, `4.0`, 1, 0},
		{`(= 1 1.0)`, `t`, 1, 0},
		{`(eql 1 1.0)`, `nil`, 1, 0},
		{`(max 1 1.0)`, `1`, 1, 0},
		{`(< 1 2 3)`, `t`, 1, 0},
		{`(/= 1 2 1)`, `nil`, 1, 0},
		{`(signum -3)`, `-1`, 1, 0},
		{`-0.0`, `-0.0`, 0, 0},
		{`1.5e3`, `1500.0`, 0, 0},
		{`100.`, `100`, 0, 0},
		{`(* 1e308 10)`, `inf`, 1, 0},
		{`(+ 9007199254740993 0.0)`, `9007199254740992.0`, 1, 0},
		{`'Foo`, `foo`, 0, 0},
		{`'(quote a)`, `'a`, 0, 0},
		{`'(1 "two" :three 4.0 1/2 nil t)`, `(1 "two" :three 4.0 1/2 nil t)`, 0, 0},
		{`(list 1 (list 2))`, `(1 (2))`, 2, 3},
		{`"say \"hi\""`, `"say \"hi\""`, 0, 0},
		{`(string-equal "Straße" "STRASSE")`, `nil`, 1, 0},
		{`(string-equal "ΣΑΣ" "σας")`, `t`, 1, 0},
		{`(string-upcase "straße")`, `"STRASSE"`, 1, 0},
		{`(search "ü" "Prüfung")`, `2`, 1, 0},
		{`(subseq "日本語" 1 2)`, `"本"`, 1, 0},
		{`(string-trim " x" "  x y x ")`, `"y"`, 1, 0},
		{`(concatenate 'string "a" "b")`, `"ab"`, 1, 2},
		{`(length "🧪é")`, `2`, 1, 0},
		{`(sort '(3 1 2) #'<)`, `(1 2 3)`, 4, 3},
		{`(sort '((2 a) (1 b) (2 c)) #'< :key #'first)`, `((1 b) (2 a) (2 c))`, 6, 3},
		{`(reduce #'- '(1 2 3) :initial-value 10)`, `4`, 4, 0},
		{`(member "a" '("b" "a" "c"))`, `("a" "c")`, 3, 0},
		{`(assoc 'b '((a 1) (b 2)))`, `(b 2)`, 3, 0},
		{`(remove-duplicates '(1 2 1 3))`, `(2 1 3)`, 6, 3},
		{`(nth 5 '(1))`, `nil`, 1, 0},
		{`(append '(1) nil '(2))`, `(1 2)`, 1, 2},
		{`(apply #'+ 1 2 '(3 4))`, `10`, 2, 0},
		{`((lambda (x &rest more) (list x more)) 1 2 3)`, `(1 (2 3))`, 2, 5},
		{`(funcall (let ((n 0)) (lambda () (setq n (+ n 1)) n)))`, `1`, 3, 1},
		{`(let* ((a 1) (b (+ a 1))) (setq a 5) (list a b))`, `(5 2)`, 2, 2},
		{`(cond ((= 1 2) 'no) ((= 1 1) 'yes) (t 'never))`, `yes`, 2, 0},
		{`(case 2 ((1 2) 'low) (t 'high))`, `low`, 0, 0},
		{`(case "a" ("a" 1))`, `1`, 0, 0},
		{`(when nil 1)`, `nil`, 0, 0},
		{`(unless nil 1 2)`, `2`, 0, 0},
		{`(and 1 nil 2)`, `nil`, 0, 0},
		{`(or nil 3)`, `3`, 0, 0},
		{`(progn 1 2)`, `2`, 0, 0},
		{`(every #'evenp '())`, `t`, 1, 0},
		{`(some #'evenp '(1 3))`, `nil`, 3, 0},
		{`(find-if #'plusp '(-1 2))`, `2`, 3, 0},
		{`(position 9 '(1 2))`, `nil`, 3, 0},
		{`(eq nil '())`, `t`, 1, 0},
		{`#'car`, `#<function car>`, 0, 0},
		{`(lambda (x) x)`, `#<function lambda>`, 0, 1},
		{`(defun fib (n) (if (< n 2) n (+ (fib (- n 1)) (fib (- n 2))))) (fib 12)`, `144`, 1626, 0},
		{`(defun f (n) (if (<= n 0) 0 (+ 1 (f (- n 1))))) (f 99)`, `99`, 398, 0},
		{` ; nothing`, `nil`, 0, 0},
	} {
		value, err := m.Evaluate(c.source)
		if got := Print(value, 4000); err != nil || got != c.value || m.Steps != c.steps || m.Cells != c.cells {
			t.Errorf("%s = %s (%d steps, %d cells, %v), want %s (%d steps, %d cells)", c.source, got, m.Steps, m.Cells, err, c.value, c.steps, c.cells)
		}
	}
}

func TestMistakesAndEscapesAreRefused(t *testing.T) {
	var m Machine
	for _, c := range []struct{ source, code, message string }{
		{`(`, SyntaxError, `unexpected end of program (missing ')')`},
		{`)`, SyntaxError, `unexpected ')' at offset 0`},
		{`(+ 1 2`, SyntaxError, `unexpected end of program (missing ')')`},
		{`(+ 1 2))`, SyntaxError, `unexpected ')' at offset 7`},
		{`"open`, SyntaxError, `unterminated string`},
		{`'`, SyntaxError, `unexpected end of program (missing ')')`},
		{`(quote)`, CompileError, `quote takes exactly one argument in (quote)`},
		{`(1 2 3)`, CompileError, `illegal function call (head is 1) in (1 2 3)`},
		{`(if)`, CompileError, `if takes a test, a then-form and an optional else-form in (if)`},
		{`(let x x)`, CompileError, `binding list must be a list in x`},
		{`(lambda)`, CompileError, `lambda needs a parameter list in (lambda)`},
		{`(defun f)`, CompileError, `defun needs a name, a parameter list and a body`},
		{`(defun car (x) x)`, CompileError, `defun car: redefining a built-in is not allowed`},
		{`(setq y 1)`, CompileError, `setq: y is not a local variable (global variables are not allowed) in (setq y 1)`},
		{`(let ((t 1)) t)`, CompileError, `variable must be a symbol, got t`},
		{`(unknown 1)`, CompileError, `undefined function unknown in (unknown 1)`},
		{`undefined-variable`, CompileError, `unbound variable undefined-variable`},
		{`(car)`, CompileError, `car expects 1 arguments, got 0 in (car)`},
		{`(car 1 2)`, CompileError, `car expects 1 arguments, got 2 in (car 1 2)`},
		{`(car 5)`, RuntimeError, `car: 5 is not a list`},
		{`(+ 1 nil)`, RuntimeError, `+: nil is not a number`},
		{`(+ 1 "2")`, RuntimeError, `+: "2" is not a number`},
		{`#(1 2)`, ForbiddenSymbol, `reader macro '#(' is not allowed (only #' is supported; #. read-time eval is forbidden)`},
		{"`(1 ,2)", SyntaxError, `backquote and comma are not supported`},
		{`1.2.3`, CompileError, `unbound variable 1.2.3`},
		{`(/ 1 0)`, RuntimeError, `/: division by zero`},
		{`(expt 2 65)`, RuntimeError, `expt: integer result is too large`},
		{`(expt 2 1000000)`, RuntimeError, `expt: exponent is too large`},
		{`(sqrt -1)`, RuntimeError, `sqrt: negative argument (complex numbers are not supported)`},
		{`(floor 1e999)`, RuntimeError, `floor: the result is not a finite number`},
		{`(subseq "abc" 2 1)`, RuntimeError, `subseq: index out of range`},
		{`(sort '(3 "a") #'<)`, RuntimeError, `<: "a" is not a number`},
		{`(funcall 'no-such-function 1)`, RuntimeError, `undefined function no-such-function`},
		{`(apply #'+ 1)`, RuntimeError, `apply: 1 is not a list`},
		{`((lambda (x) x))`, RuntimeError, `lambda: expected 1 arguments, got 0`},
		{`(string-downcase 5)`, RuntimeError, `string-downcase: 5 is not a string`},
		{`(eval '(+ 1 2))`, ForbiddenSymbol, `eval is not allowed`},
		{`(load "/etc/passwd")`, ForbiddenSymbol, `load is not allowed`},
		{`(funcall 'eval '(+ 1 2))`, RuntimeError, `undefined function eval`},
		{`(apply #'eval '((+ 1 2)))`, ForbiddenSymbol, `eval is not allowed`},
		{`#.(+ 1 2)`, ForbiddenSymbol, `reader macro '#.' is not allowed (only #' is supported; #. read-time eval is forbidden)`},
		{`(sb-ext:run-program "ls")`, ForbiddenSymbol, `package-qualified symbol sb-ext:run-program is not allowed`},
		{`(let ((eval 1)) eval)`, ForbiddenSymbol, `eval is not allowed`},
		{`(format t "x")`, ForbiddenSymbol, `format is not allowed`},
		{`(loop)`, ForbiddenSymbol, `loop is not allowed`},
		{`(defmacro f (x) x)`, ForbiddenSymbol, `defmacro is not allowed`},
		{`(car.__class__ 1)`, CompileError, `undefined function car.__class__ in (car.__class__ 1)`},
		{`(funcall "car" '(1))`, RuntimeError, `"car" is not a function`},
		{`(defun f (n) (if (<= n 0) 0 (+ 1 (f (- n 1))))) (f 100)`, DepthLimit, `recursion deeper than 100 calls`},
		{`(defun f (n) (if (= n 0) 0 (f n))) (f 1)`, DepthLimit, `recursion deeper than 100 calls`},
		{`(defun f (n) (+ (f n) (f n))) (f 1)`, DepthLimit, `recursion deeper than 100 calls`},
		{`(defun f (n) (if (< n 2) n (+ (f (- n 1)) (f (- n 2))))) (f 25)`, StepLimit, `rule exceeded the budget of 10000 evaluation steps`},
		{`(defun g (l n) (if (= n 0) (length l) (g (append l l) (- n 1)))) (g '(1 2 3 4) 20)`, MemoryLimit, `rule allocated more than 50000 cells`},
	} {
		_, err := m.Evaluate(c.source)
		wantError(t, c.source, err, c.code, c.message)
		if value, err := m.Evaluate("(+ 1 2)"); err != nil || value != Value(int64(3)) {
			t.Fatalf("after %s: (+ 1 2) = %v, %v", c.source, value, err)
		}
	}
}

func wantError(t *testing.T, what string, err error, code, message string) {
	t.Helper()
	e, ok := err.(*Error)
	if !ok || e.Code != code || !strings.Contains(e.Msg, message) {
		t.Errorf("%s: got error %#v, want %s %q", what, err, code, message)
	}
}

// Everything a program can call, and no more. A new function has to be added to both engines.
const allFunctions = `
	* + - / /= 1+ 1- < <= = > >= abs all-day-busy? append apply assoc atom butlast calendar-visible? calibrated-duration car cdr ceiling concatenate cons
	consp context-switch? count count-if day-events eq eql equal equalp evenp event-end-hour event-start-hour event-title every expt find find-if first
	float floatp floor fourth funcall functionp identity integerp is-peak-window? keywordp last length list listp mapcar max member min minusp
	minutes-since-event-end mod not notany nth nthcdr null numberp oddp plusp position prefs-block-minutes prefs-max-daily-minutes prefs-peak-end
	prefs-peak-start prefs-work-end prefs-work-start rationalp reduce rem remove remove-duplicates remove-if remove-if-not rest reverse round search
	second signum slot-date slot-day-of-week slot-days-from-today slot-end-hour slot-hour slot-load-today slot-minutes some sort sqrt string
	string-downcase string-equal string-trim string-upcase string= stringp subseq symbolp task-course task-depends-on task-difficulty task-due-in-hours
	task-duration task-id task-priority task-priority-level task-title third truncate user-energy-at-hour user-velocity zerop`

// Names that get an answer of their own instead of "undefined function".
const forbiddenNames = `
	block catch close coerce compile compile-file defclass defconstant defgeneric define-symbol-macro defmacro defmethod defpackage defparameter defstruct
	defvar do do* dolist dotimes eval eval-when exit fdefinition find-symbol flet fmakunbound format get-universal-time gethash go handler-case
	ignore-errors in-package intern labels load load-time-value locally loop macrolet make-array make-hash-table make-instance make-list make-string
	makunbound open prin1 princ print provide quit random read read-char read-from-string read-line require return-from run-program set setf shell sleep
	slot-value symbol-function symbol-macrolet symbol-value system tagbody the throw unwind-protect with-open-file write`

func TestTheSandboxHasNoOtherDoors(t *testing.T) {
	var names []string
	for name := range builtins {
		names = append(names, string(name))
	}
	slices.Sort(names)
	if want := strings.Fields(allFunctions); !slices.Equal(names, want) {
		t.Errorf("callable functions: %v, want %v", names, want)
	}
	var m Machine
	for _, name := range strings.Fields(forbiddenNames) {
		for _, form := range []string{"(%s 1)", "%s", "#'%s", "(funcall #'%s 1)", "(let ((%s 1)) 1)", "(lambda (%s) 1)", "(defun %s (x) x)", "(defrule %[1]s :hard (task) (%[1]s task))"} {
			source := fmt.Sprintf(form, name)
			_, err := m.Evaluate(source)
			if strings.HasPrefix(form, "(defrule") {
				_, err = Compile(source)
			}
			if err == nil {
				t.Errorf("%s was accepted", source)
			}
		}
		_, err := m.Evaluate("(" + name + " 1)")
		wantError(t, name, err, ForbiddenSymbol, name+" is not allowed")
		_, err = m.Evaluate("(funcall '" + name + " 1)") // built at run time
		wantError(t, name, err, RuntimeError, "undefined function "+name)
	}
}

func TestReaderLimits(t *testing.T) {
	repeat := strings.Repeat
	for _, c := range []struct{ what, within, beyond, message string }{
		{"nesting", repeat("(list ", MaxDepth-1) + "1" + repeat(")", MaxDepth-1), repeat("(list ", MaxDepth+1) + repeat(")", MaxDepth+1), "nested too deeply"},
		{"tokens", "(+ " + repeat("1 ", MaxTokens-3) + ")", "(+ " + repeat("1 ", MaxTokens-2) + ")", "too many tokens"},
		{"forms", repeat("1 ", MaxForms), repeat("1 ", MaxForms+1), "top-level forms"},
		{"characters", `"` + repeat("é", MaxSourceChars-2) + `"`, `"` + repeat("é", MaxSourceChars-1) + `"`, "too long"},
		{"digits", repeat("9", MaxNumberChars), repeat("9", MaxNumberChars+1), "number"},
	} {
		var m Machine
		if _, err := m.Evaluate(c.within); err != nil {
			t.Errorf("%s within the limit: %v", c.what, err)
		}
		_, err := m.Evaluate(c.beyond)
		if err == nil || !strings.Contains(err.Error(), c.message) {
			t.Errorf("%s beyond the limit: got %v, want %q", c.what, err, c.message)
		}
	}
}

func TestRunawayProgramsAreStopped(t *testing.T) {
	const slow = "(defun f (n) (if (< n 2) n (+ (f (- n 1)) (f (- n 2))))) (f 60)"
	m := Machine{Limit: 1 << 60, Time: time.Millisecond}
	_, err := m.Evaluate(slow)
	wantError(t, "time limit", err, Timeout, "rule exceeded its time budget")

	gone := make(chan struct{})
	m = Machine{Limit: 1 << 60, Time: time.Hour, Done: gone}
	time.AfterFunc(5*time.Millisecond, func() { close(gone) })
	_, err = m.Evaluate(slow)
	wantError(t, "cancelled", err, Timeout, "rule exceeded its time budget")

	for _, limit := range []int{1, 100, 255, 256, 257, 1000} { // the step limit is exact
		m = Machine{Limit: limit}
		ones := func(n int) string { return "(progn " + strings.Repeat("(+ 1 1) ", n) + ")" }
		if _, err := m.Evaluate(ones(min(limit, 660))); err != nil {
			t.Errorf("%d steps with a limit of %d: %v", min(limit, 660), limit, err)
		}
		if limit < 660 {
			_, err = m.Evaluate(ones(limit + 1))
			wantError(t, fmt.Sprintf("one step more than %d", limit), err, StepLimit, "evaluation steps")
		}
	}
}

const noLateMath = `(defrule no-late-math :hard "No math after 7 PM." (task slot)
  (not (and (string-equal (task-course task) "Math") (>= (slot-hour slot) 19.0))))`

func inputs(course string, hour float64) *Inputs {
	start := int(hour * 60)
	return NewInputs((&Task{ID: 1, Title: "Problem set", Course: course, Priority: 1}).Prepare(), &Slot{Start: start, End: start + 50, Date: "2027-01-04"},
		NewState(nil, 7), nil, &Prefs{540, 1260, 540, 720, 240, 50}, &Now{480}, DefaultProfile())
}

func TestRulesJudgeAndExplain(t *testing.T) {
	var m Machine
	rule, err := m.Validate(noLateMath)
	if err != nil || rule.Name != "no-late-math" || rule.Kind != "hard" || rule.Doc != "No math after 7 PM." || rule.UsesState || rule.UsesPrev {
		t.Fatalf("%+v, %v", rule, err)
	}
	for _, c := range []struct {
		course  string
		hour    float64
		allowed bool
		message string
	}{
		{"math", 19.5, false, "Blocked by rule `no-late-math`: task-course \"math\" = \"Math\"; slot-hour 19.5 >= 19.0"},
		{"Math", 18.75, true, "Allowed by rule `no-late-math`: task-course \"Math\" = \"Math\"; not slot-hour 18.75 >= 19.0"},
		{"History", 21, true, "Allowed by rule `no-late-math`: not task-course \"History\" = \"Math\""},
	} {
		in := inputs(c.course, c.hour)
		allowed, err := m.Allows(rule, in)
		explained, err2 := m.Explain(rule, in)
		if err != nil || err2 != nil || allowed != c.allowed || explained.Allowed != c.allowed || explained.Message != c.message {
			t.Errorf("%s at %v: %v, %q (%v, %v), want %v, %q", c.course, c.hour, allowed, explained.Message, err, err2, c.allowed, c.message)
		}
	}
	soft, err := m.Validate("(defrule evening :soft (slot) (if (> (slot-hour slot) 18) -5000 5/2))")
	if err != nil {
		t.Fatal(err)
	}
	for hour, want := range map[float64]float64{12: 2.5, 19: -1000} { // capped
		if got, err := m.Score(soft, inputs("Math", hour)); err != nil || got != want {
			t.Errorf("score at %v: %v, %v, want %v", hour, got, err, want)
		}
	}
}

func TestBrokenRulesAreRefusedWhenSaved(t *testing.T) {
	var m Machine
	for _, c := range []struct{ source, code, message string }{
		{"", CompileError, "the program is empty"},
		{"(+ 1 2)", CompileError, "top-level forms must be (defun ...) or (defrule ...)"},
		{noLateMath + noLateMath, CompileError, "exactly one defrule (found 2)"},
		{"(defrule Bad_Name :hard (task) t)", CompileError, "kebab-case"},
		{"(defrule x :medium (task) t)", CompileError, "must be :hard or :soft"},
		{"(defrule x :hard (nothing) t)", CompileError, "unknown rule parameter nothing"},
		{"(defrule x :hard (task task) t)", CompileError, "duplicate rule parameter task"},
		{"(defrule x :hard (task) (slot-hour task))", TypeError, "slot-hour"},
		{"(defrule x :soft (task) t)", TypeError, "must return a number, not t"},
		{"(defrule x :soft (task) (task-title task))", RuntimeError, "must return a number or nil"},
		{"(defrule x :soft (task) (/ 1 0))", RuntimeError, "/: division by zero (while testing on a sample Math task at 9.00h)"},
		{"(defrule x :hard (prev-task) (task-id prev-task))", RuntimeError, "task-id: expected a task, got nil (while testing on a sample Math task"},
		{"(eval 1)", ForbiddenSymbol, "eval is not allowed"},
		{noLateMath[:len(noLateMath)-3], SyntaxError, "missing ')'"},
	} {
		_, err := m.Validate(c.source)
		wantError(t, c.source, err, c.code, c.message)
	}
}

func TestRulesAreSafeForConcurrentUse(t *testing.T) {
	const source = "(defun twice (x) (* 2 x)) (defrule counted :soft (task slot) (let ((n 0)) (mapcar (lambda (x) (setq n (+ n x))) '(1 2 3)) (+ n (twice (slot-hour slot)))))"
	var wg sync.WaitGroup
	for worker := range 8 {
		wg.Go(func() {
			var m Machine
			for i := range 200 {
				rule, err := CompileCached(source)
				if err != nil {
					t.Error(err)
					return
				}
				hour := float64((worker + i) % 24)
				if got, err := m.Score(rule, inputs("Math", hour)); err != nil || got != 6+2*hour {
					t.Errorf("score at %v: %v, %v", hour, got, err)
					return
				}
				if _, err := CompileCached(fmt.Sprintf("(defrule r%d-%d :hard (task) t)", worker, i)); err != nil { // more than the cache holds
					t.Error(err)
				}
			}
		})
	}
	wg.Wait()
	cache.Lock()
	defer cache.Unlock()
	if len(cache.rules) > cacheSize {
		t.Errorf("%d rules are cached", len(cache.rules))
	}
}

func TestCompiledRulesAreRememberedAndMistakesAreNot(t *testing.T) {
	const source = "(defrule remembered :hard (task) t)"
	first, err := CompileCached(source)
	if err != nil {
		t.Fatal(err)
	}
	if again, err := CompileCached(source); err != nil || again != first {
		t.Errorf("compiled twice: %p and %p, %v", first, again, err)
	}
	for range 2 {
		rule, err := CompileCached("(defrule remembered :hard (task) (car")
		if wantError(t, "a mistake", err, SyntaxError, "unexpected end of program (missing ')')"); rule != nil {
			t.Errorf("%+v", rule)
		}
	}
}

func TestABugCostsOneRuleNotTheServer(t *testing.T) {
	var written strings.Builder
	log.SetOutput(&written)
	defer log.SetOutput(os.Stderr)
	def("bug", 0, variadic, func(_ *Machine, args []Value) Value { return args[len(args)] })
	defer delete(builtins, "bug")
	var m Machine
	_, err := m.Evaluate("(bug 1)")
	wantError(t, "a bug", err, RuntimeError, "internal error")
	if text := written.String(); !strings.Contains(text, "index out of range") || !strings.Contains(text, "lisp_test.go") {
		t.Errorf("the log doesn't say where it is: %s", text)
	}
	if value, err := m.Evaluate("(+ 1 2)"); err != nil || Print(value, 10) != "3" {
		t.Errorf("the next program: %v %v", value, err)
	}
}

// Whatever a program looks like, it ends within its budget with a value or an *Error.
// Look for new cases with: go test -fuzz FuzzEvaluate ./internal/lisp
func FuzzEvaluate(f *testing.F) {
	for _, source := range []string{
		noLateMath, "(sort '(3 1 2) (lambda (a b) t))", "(defun f (x) (f x)) (f 1)", "(expt 7/3 -61)", `(concatenate 'string "a" 'b)`, "'(a . b)", "((((",
		"(let ((x 1)) (setq x (list x x)) x)", "(reduce (lambda (a b) (list a b)) '(1 2 3))", "\x00\xff(", "(string-upcase \"ŉ\")", "#'#'#'", "(apply #'max '(1 2.5 1/3))",
	} {
		f.Add(source)
	}
	f.Fuzz(func(t *testing.T, source string) {
		m := Machine{Time: time.Second}
		value, err := m.Evaluate(source)
		if err == nil {
			_ = Print(value, 4000)
		} else if err.Error() == "internal error" {
			t.Fatalf("%q crashed", source)
		}
		if m.Steps > MaxSteps+MaxTokens+1 || m.Cells > 2*MaxCells {
			t.Fatalf("%q took %d steps and %d cells", source, m.Steps, m.Cells)
		}
		if _, err := m.Validate(source); err != nil && err.Error() == "internal error" {
			t.Fatalf("%q crashed as a rule", source)
		}
	})
}
