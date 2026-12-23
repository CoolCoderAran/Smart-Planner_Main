// Package lisp is the sandboxed Common Lisp subset of backend/lisp_engine, with the same results,
// limits, error codes and messages. The Python implementation is the reference: change that first,
// then this one, and let tests/integration/test_go_engine_parity.py compare them.
//
// There is no path from Lisp to the host: no eval, no I/O, no global variables. The only callables
// are the registered builtins and closures, every application costs a step, and steps, memory,
// call depth and time are bounded.
package lisp

import (
	"fmt"
	"log"
	"runtime/debug"
)

// Error codes, as in backend/lisp_engine/errors.py.
const (
	SyntaxError     = "SYNTAX_ERROR"
	CompileError    = "COMPILE_ERROR"
	ForbiddenSymbol = "FORBIDDEN_SYMBOL"
	TypeError       = "TYPE_ERROR"
	RuntimeError    = "RUNTIME_ERROR"
	StepLimit       = "STEP_LIMIT"
	Timeout         = "TIMEOUT"
	DepthLimit      = "DEPTH_LIMIT"
	MemoryLimit     = "MEMORY_LIMIT"
)

var classes = map[string]string{
	SyntaxError: "LispSyntaxError", CompileError: "LispCompileError", ForbiddenSymbol: "ForbiddenSymbolError",
	TypeError: "LispTypeError", RuntimeError: "LispRuntimeError", StepLimit: "StepLimitExceeded",
	Timeout: "EvalTimeout", DepthLimit: "DepthLimitExceeded", MemoryLimit: "MemoryLimitExceeded",
}

// Error is everything a program can do wrong.
type Error struct {
	Code string
	Msg  string
}

func (e *Error) Error() string { return e.Msg }

// Class is the name of the Python exception; the scheduler's warnings quote it.
func (e *Error) Class() string { return classes[e.Code] }

// fail abandons the program; catch turns it into an error at the package boundary.
func fail(code, format string, args ...any) {
	panic(&Error{code, fmt.Sprintf(format, args...)})
}

func catch(err *error) {
	switch x := recover().(type) {
	case nil:
	case *Error:
		*err = x
	default: // a bug in this package must cost one rule, not the server
		log.Printf("lisp: internal error: %v\n%s", x, debug.Stack())
		*err = &Error{RuntimeError, "internal error"}
	}
}
