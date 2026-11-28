// Command dectl-tui is dectl's board: a row per resource of one pipeline, and a key per dectl verb
// on it. Bare dectl opens it on a terminal, and dectl tui opens it anywhere. It reads every row
// through dectl's --json verbs and acts through its other verbs, so every AWS call stays dectl's.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"runtime/debug"
	"strings"

	tea "charm.land/bubbletea/v2"
	"github.com/datapointchris/gotermboard"
	"github.com/datapointchris/gotermstyle"
	"golang.org/x/term"

	"github.com/datapointchris/dectl/tui/board"
)

// version is set at release by -ldflags "-X main.version=..."; go install reads it from the module.
var version = ""

func main() {
	os.Exit(run(os.Args[1:], os.Stdout, os.Stderr))
}

const usage = `dectl-tui: dectl's board. Bare dectl opens it on a terminal, and dectl tui opens it anywhere.

The pipelines tab lists each pipeline in dectl's config with its count of each kind, and enter
opens the resources tab on one. That tab groups the pipeline's resources by kind, each row with
its newest run. enter opens a resource's history and esc returns. Each key runs one of the
resource's dectl verbs: r run, e payload, d plan, P deploy, l logs, a a Jenkins action,
w monitor, E the environment, y copy. P and a ask first outside the config's default
environment. ? lists every key, and q quits once every run a key started has ended.

--once prints one frame at COLUMNS by LINES, and --json the snapshot it is drawn from.

`

func run(args []string, stdout, stderr io.Writer) int {
	flags := flag.NewFlagSet("dectl-tui", flag.ContinueOnError)
	flags.SetOutput(stderr)
	flags.Usage = func() {
		_, _ = fmt.Fprint(stderr, usage)
		flags.PrintDefaults()
	}
	dectlPath := flags.String("dectl", "", "Run this dectl program rather than the first dectl on PATH, as dectl itself passes")
	env := flags.String("env", os.Getenv("DECTL_ENV"), "Run every dectl command under this environment, as dectl --env does. It defaults to DECTL_ENV, as dectl's does")
	noInput := flags.Bool("no-input", false, "Pass --no-input to every dectl command")
	view := flags.String("view", "", "Open on this tab: "+strings.Join(board.TabNames, ", "))
	once := flags.Bool("once", false, "Print one frame of the tab at COLUMNS by LINES, then exit")
	asJSON := flags.Bool("json", false, "Print the tab's snapshot as JSON, then exit")
	showVersion := flags.Bool("version", false, "Print the version and exit")
	if err := flags.Parse(args); err != nil {
		if errors.Is(err, flag.ErrHelp) {
			return 0
		}
		return 2
	}
	if *showVersion {
		_, _ = fmt.Fprintln(stdout, "dectl-tui", buildVersion())
		return 0
	}
	if flags.NArg() > 0 {
		_, _ = fmt.Fprintf(stderr, "dectl-tui takes no arguments, and was given %q\n", flags.Args())
		return 2
	}
	if err := gotermboard.RefuseUnknownView(*view, board.TabNames); err != nil {
		_, _ = fmt.Fprintln(stderr, "dectl-tui:", err)
		return 2
	}
	dectl := *dectlPath
	if dectl == "" {
		found, err := exec.LookPath("dectl")
		if err != nil {
			_, _ = fmt.Fprintln(stderr, "dectl-tui reads every row through dectl, which is not on PATH")
			return 1
		}
		dectl = found
	}
	envFlagged := false
	flags.Visit(func(f *flag.Flag) { envFlagged = envFlagged || f.Name == "env" })
	options := board.Options{
		Dectl: dectl, Env: *env, EnvFromVariable: *env != "" && !envFlagged, NoInput: *noInput, Version: buildVersion(), StateDir: stateDir(),
	}
	ctx := context.Background()
	pal := gotermstyle.PaletteFor(os.Stdout)
	if *once || *asJSON {
		printed := *view
		if printed == "" {
			printed = board.TabResources
		}
		screen, err := board.New(ctx, options, pal, printed)
		if err != nil {
			_, _ = fmt.Fprintln(stderr, "dectl-tui:", err)
			return 1
		}
		readErr := screen.ReadAll(ctx, printed)
		if err := screen.Print(stdout, printed, *asJSON, pal); err != nil {
			_, _ = fmt.Fprintln(stderr, "dectl-tui:", err)
			return 1
		}
		if readErr != nil {
			_, _ = fmt.Fprintln(stderr, "dectl-tui:", readErr)
			return 4
		}
		return 0
	}
	if !term.IsTerminal(int(os.Stdin.Fd())) || !term.IsTerminal(int(os.Stdout.Fd())) {
		_, _ = fmt.Fprintln(stderr, "dectl-tui needs a terminal; --once prints one frame and --json the snapshot")
		return 2
	}
	screen, err := board.New(ctx, options, pal, *view)
	if err != nil {
		_, _ = fmt.Fprintln(stderr, "dectl-tui:", err)
		return 1
	}
	_, err = tea.NewProgram(screen).Run()
	failed := err != nil
	if err != nil {
		_, _ = fmt.Fprintln(stderr, "dectl-tui:", err)
	}
	announce := func(doing []string) {
		_, _ = fmt.Fprintf(stderr, "dectl-tui waits for %d run(s) to end: %s\n", len(doing), strings.Join(doing, "; "))
	}
	for _, ended := range screen.AwaitWrites(announce) {
		_, _ = fmt.Fprintln(stderr, ended.Said)
		failed = failed || ended.Failed
	}
	if failed {
		return 1
	}
	return 0
}

// buildVersion is the release's version, or the module's where go install built it.
func buildVersion() string {
	if version != "" {
		return version
	}
	if info, ok := debug.ReadBuildInfo(); ok && info.Main.Version != "" {
		return info.Main.Version
	}
	return "(devel)"
}

// stateDir is $XDG_STATE_HOME/dectl, or ~/.local/state/dectl, or empty where neither resolves.
func stateDir() string {
	if dir := os.Getenv("XDG_STATE_HOME"); dir != "" {
		return filepath.Join(dir, "dectl")
	}
	home, err := os.UserHomeDir()
	if err != nil {
		return ""
	}
	return filepath.Join(home, ".local", "state", "dectl")
}
