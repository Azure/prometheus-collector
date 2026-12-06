package livenessprobe

import (
	"errors"
	"go/ast"
	"io/fs"
	"os"
	"go/parser"
	"go/token"
	"path/filepath"
	"runtime"
	"strconv"
	"strings"
	"testing"
)

func TestTerminationMessagesMatchHealthHandler(t *testing.T) {
	_, file, _, _ := runtime.Caller(0)
	mainGo := filepath.Join(filepath.Dir(file), "..", "..", "..", "main", "main.go")
	// TestKube checks out only otelcollector/test/ginkgo-e2e, so the collector source is absent there.
	if _, err := os.Stat(mainGo); errors.Is(err, fs.ErrNotExist) {
		t.Skip("collector source not checked out")
	}
	source, err := parser.ParseFile(token.NewFileSet(), mainGo, nil, 0)
	if err != nil {
		t.Fatal(err)
	}
	var messages []string
	for _, decl := range source.Decls {
		fn, ok := decl.(*ast.FuncDecl)
		if !ok || fn.Name.Name != "healthHandler" {
			continue
		}
		ast.Inspect(fn.Body, func(node ast.Node) bool {
			assign, ok := node.(*ast.AssignStmt)
			if !ok || len(assign.Lhs) != 1 || len(assign.Rhs) != 1 {
				return true
			}
			name, ok := assign.Lhs[0].(*ast.Ident)
			literal, literalOK := assign.Rhs[0].(*ast.BasicLit)
			if ok && name.Name == "message" && literalOK && literal.Kind == token.STRING {
				value, err := strconv.Unquote(literal.Value)
				if err != nil {
					t.Fatal(err)
				}
				messages = append(messages, value)
			}
			return true
		})
	}
	for _, marker := range []string{otelTerminationMessage, metricsTerminationMessage, mdsdTerminationMessage, windowsConfigMessage} {
		found := false
		for _, message := range messages {
			found = found || strings.Contains(message, marker)
		}
		if marker == "" || !found {
			t.Errorf("healthHandler does not emit marker %q", marker)
		}
	}
}

func TestLivenessCallersUseSpecificMarkers(t *testing.T) {
	if windowsRestartTimeout <= 300+3*60 {
		t.Error("Windows restart timeout must exceed the probe's 480-second detection budget")
	}
	_, file, _, _ := runtime.Caller(0)
	source, err := parser.ParseFile(token.NewFileSet(), filepath.Join(filepath.Dir(file), "liveness_test.go"), nil, 0)
	if err != nil {
		t.Fatal(err)
	}
	processMarkers := map[string]string{
		"otelcollector":           "otelTerminationMessage",
		"MetricsExtension.Native": "metricsTerminationMessage",
		"MonAgentLauncher":        "mdsdTerminationMessage",
		"mdsd -a -A -e":           "mdsdTerminationMessage",
	}
	counts := make(map[string]int)
	ast.Inspect(source, func(node ast.Node) bool {
		call, ok := node.(*ast.CallExpr)
		if !ok || len(call.Args) < 7 {
			return true
		}
		if name, ok := call.Fun.(*ast.Ident); ok && name.Name == "Entry" {
			literal, ok := call.Args[6].(*ast.BasicLit)
			if !ok || literal.Kind != token.STRING {
				return true
			}
			process, err := strconv.Unquote(literal.Value)
			if err != nil {
				t.Fatal(err)
			}
			want, check := processMarkers[process]
			if !check {
				return true
			}
			label, _ := call.Args[3].(*ast.BasicLit)
			if process == "otelcollector" && (label == nil || label.Value != `"ama-metrics-win-node"`) {
				return true
			}
			if label != nil && label.Value == `"ama-metrics-win-node"` {
				if len(call.Args) < 8 {
					t.Errorf("Windows process %s is missing its timeout", process)
				} else if timeout, ok := call.Args[7].(*ast.Ident); !ok || timeout.Name != "windowsRestartTimeout" {
					t.Errorf("Windows process %s must use windowsRestartTimeout", process)
				}
			}
			marker, ok := call.Args[5].(*ast.Ident)
			if !ok || marker.Name != want {
				t.Errorf("process %s must use %s", process, want)
			}
			counts[process]++
		}
		if selector, ok := call.Fun.(*ast.SelectorExpr); ok && selector.Sel.Name == "WatchForPodRestart" && len(call.Args) >= 8 {
			label, ok := call.Args[3].(*ast.BasicLit)
			if ok && label.Value == `"ama-metrics-win-node"` {
				timeout, ok := call.Args[4].(*ast.Ident)
				if !ok || timeout.Name != "windowsRestartTimeout" {
					t.Error("Windows config watch must use windowsRestartTimeout")
				}
				marker, ok := call.Args[6].(*ast.Ident)
				if !ok || marker.Name != "windowsConfigMessage" {
					t.Error("Windows config watch must use windowsConfigMessage")
				}
				counts["windows config"]++
			}
		}
		return true
	})
	for name, want := range map[string]int{"otelcollector": 1, "MetricsExtension.Native": 1, "MonAgentLauncher": 1, "mdsd -a -A -e": 2, "windows config": 2} {
		if counts[name] != want {
			t.Errorf("found %d callers for %s, want %d", counts[name], name, want)
		}
	}
}

func TestReplicaSetRestartSpecsWaitUntilSettled(t *testing.T) {
	_, file, _, _ := runtime.Caller(0)
	source, err := parser.ParseFile(token.NewFileSet(), filepath.Join(filepath.Dir(file), "liveness_test.go"), nil, 0)
	if err != nil {
		t.Fatal(err)
	}
	ast.Inspect(source, func(node ast.Node) bool {
		body, ok := node.(*ast.FuncLit)
		if !ok {
			return true
		}
		watches, watchesWin, settles, settlesWin := false, false, false, false
		for _, stmt := range body.Body.List {
			ast.Inspect(stmt, func(n ast.Node) bool {
				call, ok := n.(*ast.CallExpr)
				if !ok {
					return true
				}
				if selector, ok := call.Fun.(*ast.SelectorExpr); ok {
					if selector.Sel.Name == "WatchForPodRestart" && len(call.Args) > 3 {
						key, ok := call.Args[2].(*ast.BasicLit)
						watches = watches || ok && key.Value == `"rsName"`
						label, ok := call.Args[3].(*ast.BasicLit)
						watchesWin = watchesWin || ok && label.Value == `"ama-metrics-win-node"`
					}
					settles = settles || selector.Sel.Name == "WaitForReplicaSetSettled"
					settlesWin = settlesWin || selector.Sel.Name == "WaitForWindowsSettled"
				}
				return true
			})
		}
		if watches && !settles {
			t.Errorf("replicaset restart spec at offset %d must wait for WaitForReplicaSetSettled; the next suite queries replicas immediately", body.Pos())
		}
		if watchesWin && !settlesWin {
			t.Errorf("windows restart spec at offset %d must wait for WaitForWindowsSettled; the next suite queries Windows pods immediately", body.Pos())
		}
		return true
	})
}