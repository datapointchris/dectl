package board

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
	"time"

	tea "charm.land/bubbletea/v2"
	"github.com/charmbracelet/x/ansi"
	"github.com/datapointchris/gotermstyle"
	"github.com/datapointchris/gotermstyle/tuitheme"
)

// The test binary is the fake dectl when it runs under that name, as a symlink on PATH, so every
// read the board makes goes through a real process, as it does against the real dectl.
func TestMain(m *testing.M) {
	if filepath.Base(os.Args[0]) == "dectl" {
		os.Exit(fakeDectl(os.Args[1:]))
	}
	os.Exit(m.Run())
}

const (
	scenarioEnv = "FAKE_DECTL_SCENARIO"
	callsEnv    = "FAKE_DECTL_CALLS"
)

// answer is what the fake prints for one verb: a recording's bytes, then Stdout, with Stderr and
// Exit, after Sleep.
type answer struct {
	File   string        `json:"file,omitempty"`
	Stdout string        `json:"stdout,omitempty"`
	Stderr string        `json:"stderr,omitempty"`
	Exit   int           `json:"exit,omitempty"`
	Sleep  time.Duration `json:"sleep,omitempty"`
}

// fakeDectl answers the verb its arguments name from the scenario. An answer keyed "ENV: verb"
// answers under --env ENV, or DECTL_ENV=ENV, alone. Every call is logged as its whole argument
// list, after DECTL_ENV=ENV where the variable is set.
func fakeDectl(args []string) int {
	variable := os.Getenv("DECTL_ENV")
	if calls, err := os.OpenFile(os.Getenv(callsEnv), os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o600); err == nil {
		logged := strings.Join(args, " ")
		if variable != "" {
			logged = "DECTL_ENV=" + variable + " " + logged
		}
		_, _ = fmt.Fprintln(calls, logged)
		_ = calls.Close()
	}
	if len(args) == 1 && args[0] == "--version" {
		fmt.Println("dectl 0.0.0-fake")
		return 0
	}
	env := variable
	var verb []string
	for i := 0; i < len(args); i++ {
		switch args[i] {
		case "--env":
			env = args[i+1]
			i++
		case "--no-input":
		default:
			verb = append(verb, args[i])
		}
	}
	answers := map[string]answer{}
	if data, err := os.ReadFile(os.Getenv(scenarioEnv)); err == nil {
		_ = json.Unmarshal(data, &answers)
	}
	said := strings.Join(verb, " ")
	a, ok := answers[env+": "+said]
	if !ok {
		a, ok = answers[said]
	}
	if !ok {
		fmt.Fprintln(os.Stderr, "the fake dectl holds no answer for: "+said)
		return 2
	}
	time.Sleep(a.Sleep)
	if a.File != "" {
		data, err := os.ReadFile(a.File)
		if err != nil {
			fmt.Fprintln(os.Stderr, err)
			return 2
		}
		_, _ = os.Stdout.Write(data)
	}
	_, _ = os.Stdout.WriteString(a.Stdout)
	_, _ = os.Stderr.WriteString(a.Stderr)
	return a.Exit
}

// fake is one test's dectl: its scenario, the calls it took, and its path on PATH.
type fake struct {
	t        *testing.T
	dir      string
	dectl    string
	answers  map[string]answer
	scenario string
}

func recording(t *testing.T, name string) string {
	t.Helper()
	path, err := filepath.Abs(filepath.Join("..", "testdata", "recorded", name))
	if err != nil {
		t.Fatal(err)
	}
	return path
}

// newFake puts the fake dectl on PATH, answering the sales pipeline of the layered config.
func newFake(t *testing.T) *fake {
	t.Helper()
	dir := t.TempDir()
	self, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	dectl := filepath.Join(dir, "dectl")
	if err := os.Symlink(self, dectl); err != nil {
		t.Fatal(err)
	}
	t.Setenv("PATH", dir+string(os.PathListSeparator)+os.Getenv("PATH"))
	t.Setenv(tuitheme.PathEnv, filepath.Join(dir, "no-theme.json"))
	f := &fake{t: t, dir: dir, dectl: dectl, answers: map[string]answer{}, scenario: filepath.Join(dir, "scenario.json")}
	t.Setenv(scenarioEnv, f.scenario)
	t.Setenv(callsEnv, filepath.Join(dir, "calls.log"))
	for verb, file := range map[string]string{
		"env --json":                                         "env/dev.json",
		"prod: env --json":                                   "env/prod.json",
		"list --json":                                        "list/every-pipeline.json",
		"sales list --json":                                  "list/sales.json",
		"prod: sales list --json":                            "list/sales-prod.json",
		"sales glue load runs --limit 10 --json":             "glue-runs/load.json",
		"sales sfn flow runs --limit 10 --json":              "sfn-runs/flow.json",
		"sales lambda workflow executions --limit 10 --json": "lambda-executions/workflow.json",
		"sales iceberg events snapshots --limit 1 --json":    "iceberg-snapshots/events.json",
		"sales iceberg events history --json":                "iceberg-history/events.json",
		"sales jenkins status --json":                        "jenkins-status/sales.json",
		"sales lambda process payloads list --json":          "payloads-list/process.json",
	} {
		f.answers[verb] = answer{File: recording(t, file)}
	}
	f.write()
	return f
}

func (f *fake) answer(verb string, a answer) {
	f.answers[verb] = a
	f.write()
}

func (f *fake) write() {
	data, err := json.Marshal(f.answers)
	if err != nil {
		f.t.Fatal(err)
	}
	if err := os.WriteFile(f.scenario, data, 0o600); err != nil {
		f.t.Fatal(err)
	}
}

// calls is every argument list the fake was run with, in order.
func (f *fake) calls() []string {
	data, _ := os.ReadFile(filepath.Join(f.dir, "calls.log"))
	return strings.Split(strings.TrimSpace(string(data)), "\n")
}

// open builds the board as the program does on the sales pipeline, sizes it, and delivers every
// read its Init would start.
func (f *fake) open(env, view string) *Screen {
	f.t.Helper()
	return f.openWith(Options{Env: env}, view)
}

func (f *fake) openWith(options Options, view string) *Screen {
	f.t.Helper()
	state := f.t.TempDir()
	if err := os.WriteFile(filepath.Join(state, lastUsedFile), []byte(`{"pipeline": "sales"}`), 0o600); err != nil {
		f.t.Fatal(err)
	}
	options.Dectl, options.Version, options.StateDir = f.dectl, "v0.0.0-test", state
	screen, err := New(context.Background(), options, gotermstyle.NewPalette(false), view)
	if err != nil {
		f.t.Fatal(err)
	}
	screen.Update(tea.WindowSizeMsg{Width: 160, Height: 40})
	screen.Init()
	_ = screen.ReadAll(context.Background(), view)
	return screen
}

// drawn is the screen's text with its colors taken off.
func drawn(s *Screen) string { return ansi.Strip(s.View().Content) }

// press hands each key to the screen and answers the last key's command.
func press(s *Screen, keys ...string) tea.Cmd {
	var cmd tea.Cmd
	for _, key := range keys {
		_, cmd = s.Update(keyPress(key))
	}
	return cmd
}

func keyPress(key string) tea.KeyPressMsg {
	switch key {
	case "enter":
		return tea.KeyPressMsg{Code: tea.KeyEnter}
	case "esc":
		return tea.KeyPressMsg{Code: tea.KeyEscape}
	case "tab":
		return tea.KeyPressMsg{Code: tea.KeyTab}
	}
	r := []rune(key)[0]
	return tea.KeyPressMsg{Code: r, Text: key}
}

// deliver runs cmd and hands what it ends in back to the screen, as the program's loop does,
// leaving out a hand-over, which needs a terminal.
func deliver(s *Screen, cmd tea.Cmd) {
	if cmd == nil {
		return
	}
	switch msg := cmd().(type) {
	case tea.BatchMsg:
		for _, inner := range msg {
			deliver(s, inner)
		}
	case nil:
	default:
		s.Update(msg)
	}
}

// moveTo moves the resources tab's cursor down from the top until it rests on key.
func moveTo(t *testing.T, s *Screen, key string) {
	t.Helper()
	press(s, "g")
	for range 40 {
		if s.resources.cursor == key {
			return
		}
		press(s, "j")
	}
	t.Fatalf("the cursor never reached %q:\n%s", key, drawn(s))
}

// contains checks that text shows each of wants, with every run of spaces read as one, because
// a column's width moves with what the rows beside it hold.
func contains(t *testing.T, text string, wants ...string) {
	t.Helper()
	single := spaces.ReplaceAllString(text, " ")
	for _, want := range wants {
		if !strings.Contains(single, spaces.ReplaceAllString(want, " ")) {
			t.Errorf("the screen does not show %q:\n%s", want, text)
		}
	}
}

var spaces = regexp.MustCompile(` +`)
