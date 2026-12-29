package board

import (
	"bytes"
	"cmp"
	"context"
	"errors"
	"os/exec"
	"strconv"
	"strings"
	"time"

	tea "charm.land/bubbletea/v2"
	"github.com/datapointchris/gotermboard"
	"github.com/datapointchris/gotermboard/keywrites"

	"github.com/datapointchris/dectl/tui/dectlcli"
)

// planDeadline is how long d waits for a plan or a diff, each of which reads AWS.
const planDeadline = 2 * time.Minute

// payloadKeys picks each named payload in a picker, in order. n is left out, because e gives it
// to a new payload.
const payloadKeys = "123456789abcdefghijklmopqrstuvwxyz"

// A key's command ends in one of these messages.
type (
	payloadsListed struct {
		key, pipeline string
		edit          bool
		payloads      []dectlcli.Payload
		err           error
	}
	planShown struct {
		title, text string
		err         error
	}
)

// Actions is gotermboard.Keyed's: a key per verb of the row's resource.
func (b *Resources) Actions() []gotermboard.Action {
	on := func(test func(resource) bool) func(*gotermboard.Model) bool {
		return func(m *gotermboard.Model) bool {
			r, ok := b.cursorResource(m)
			return ok && test(r)
		}
	}
	return []gotermboard.Action{
		{Keys: []string{"enter"}, Label: "open the resource's history, or its names in place", Footer: "enter history", Run: b.enter},
		{
			Keys: []string{"esc"}, Label: "back to the pipeline's resources",
			Applies: func(*gotermboard.Model) bool { return b.drilled != "" }, Run: b.back,
		},
		{
			Keys: []string{"r"}, Label: "run it, picking a named payload where it has any", Footer: "r run",
			Applies: on(func(r resource) bool { return r.has("run") }), Run: b.onResource(b.run),
		},
		{
			Keys: []string{"e"}, Label: "edit a named payload, or write a new one", Footer: "e payload",
			Applies: on(func(r resource) bool { return r.has("payloads") }), Run: b.onResource(b.editPayload),
		},
		{
			Keys: []string{"d"}, Label: "show what deploy would change, or the diff where it has no plan", Footer: "d plan",
			Applies: on(func(r resource) bool { return r.has("plan") || r.has("diff") }), Run: b.onResource(b.plan),
		},
		{
			Keys: []string{"P"}, Label: "deploy it, asking first outside the config's default environment", Footer: "P deploy",
			Applies: on(func(r resource) bool { return r.has("deploy") }), Run: b.onResource(b.deploy),
		},
		{
			Keys: []string{"l"}, Label: "follow its logs, or the logs of the run under the cursor", Footer: "l logs",
			Applies: on(func(r resource) bool { return r.has("logs") }), Run: b.onResource(b.logs),
		},
		{
			Keys: []string{"a"}, Label: "run one of the actions its config names, such as a Jenkins job's, and follow it", Footer: "a action",
			Applies: on(func(r resource) bool { return len(r.Actions) > 0 }), Run: b.onResource(b.action),
		},
		{
			Keys: []string{"w"}, Label: "follow the pipeline's monitor: its Lambdas and state machines as one stream", Footer: "w monitor",
			Applies: func(*gotermboard.Model) bool { return b.monitors() }, Run: b.monitor,
		},
		{Keys: []string{"E"}, Label: "switch the environment, reading every row again under it", Footer: "E env", Run: b.chooseEnvironment},
		{
			Keys: []string{"y"}, Label: "copy its ARN, s3:// URI or name, or the run's", Footer: "y copy",
			Applies: on(func(resource) bool { return true }), Run: b.copy,
		},
	}
}

// cursorResource is the resource that a key acts on: the one whose history shows, or the row
// under the cursor.
func (b *Resources) cursorResource(m *gotermboard.Model) (resource, bool) {
	if b.drilled != "" {
		return b.resource(b.drilled)
	}
	return b.resource(m.Cursor())
}

func (b *Resources) onResource(act func(*gotermboard.Model, resource) tea.Cmd) func(*gotermboard.Model) tea.Cmd {
	return func(m *gotermboard.Model) tea.Cmd {
		r, ok := b.cursorResource(m)
		if !ok {
			return nil
		}
		return act(m, r)
	}
}

// enter opens the history of a resource that has one, and opens or folds anything else in place.
func (b *Resources) enter(m *gotermboard.Model) tea.Cmd {
	r, ok := b.resource(m.Cursor())
	read, reads := r.history()
	if b.drilled != "" || !ok || !reads {
		return m.Toggle()
	}
	b.drilled = r.key()
	if read.drilled != nil {
		b.history = b.historySource(r, read)
	}
	m.Rebuild()
	if _, runs := b.historyRuns(r); len(runs) > 0 {
		m.MoveCursorTo("run/" + runs[0].id)
	}
	return nil
}

func (b *Resources) back(m *gotermboard.Model) tea.Cmd {
	key := b.drilled
	b.drilled, b.history = "", nil
	m.Rebuild()
	m.MoveCursorTo(key)
	return nil
}

func (b *Resources) run(m *gotermboard.Model, r resource) tea.Cmd {
	if pending, held := b.writes.Pending(r.key()); held && pending.Refusal() != "" {
		m.Say(pending.Refusal())
		return nil
	}
	if !r.has("payloads") {
		return b.startRun(m, r, "")
	}
	return b.listPayloads(m, r, false)
}

func (b *Resources) listPayloads(m *gotermboard.Model, r resource, edit bool) tea.Cmd {
	runner, pipeline, ctx := b.s.runner(), b.pipeline, b.s.ctx
	m.Say("reading " + r.name() + "'s named payloads")
	return func() tea.Msg {
		payloads, err := runner.Payloads(ctx, pipeline, r.Kind, r.Alias)
		return payloadsListed{key: r.key(), pipeline: pipeline, edit: edit, payloads: payloads, err: err}
	}
}

// pickPayload asks which payload r runs with: the one last used on enter, {} on 0, and each named
// one on its own key. With none named it runs {} at once.
func (b *Resources) pickPayload(m *gotermboard.Model, r resource, payloads []dectlcli.Payload) tea.Cmd {
	if len(payloads) == 0 {
		return b.startRun(m, r, "")
	}
	env, _, _ := b.s.activeEnvironment()
	used := payloadKey(env, b.pipeline, r)
	var choices []gotermboard.Choice
	last, ranBefore := b.s.used.Payloads[used]
	if ranBefore {
		choices = append(choices, gotermboard.Choice{Key: "enter", Label: cmp.Or(last, "{}") + ", as last time"})
	}
	choices = append(choices, gotermboard.Choice{Key: "0", Label: "{}"})
	byKey := map[string]string{"0": "", "enter": last}
	for i, payload := range payloads[:min(len(payloads), len(payloadKeys))] {
		key := string(payloadKeys[i])
		byKey[key] = payload.Name
		choices = append(choices, gotermboard.Choice{Key: key, Label: payload.Name})
	}
	m.Ask(gotermboard.Question{
		Text:    "Run " + r.name() + " in " + env + " with",
		Choices: choices,
		Answer: func(key string) tea.Cmd {
			name := byKey[key]
			b.s.used.keep(func(u *lastUsed) { u.Payloads[used] = name })
			return b.startRun(m, r, name)
		},
		Cancel: func() tea.Cmd { m.Say("nothing was run"); return nil },
	})
	return nil
}

// startRun queues r's run with payload, {} where it is empty. A run whose history says so starts
// with --async, as a durable Lambda's does. The row refuses another run until a read after this
// one lands.
func (b *Resources) startRun(m *gotermboard.Model, r resource, payload string) tea.Cmd {
	words := []string{"run"}
	if read, _ := r.history(); read.async {
		words = append(words, "--async")
	}
	if payload != "" {
		words = append(words, "--payload-name", payload)
	}
	runner, verb, row := b.s.runner(), r.verb(b.pipeline, words...), b.rows[r.key()]
	doing := "running " + r.name()
	if payload != "" {
		doing += " with " + payload
	}
	cmd := b.writes.Start(m, keywrites.Write{Doing: doing, Row: r.key(), Run: func() (string, error) {
		return runWrite(runner, verb)
	}}, func() {
		if row != nil {
			row.Force()
		}
	})
	m.Rebuild()
	return cmd
}

// runWrite runs verb to its end, answering what it printed as one line. It has no deadline of the
// board's, because dectl bounds its own wait.
func runWrite(runner dectlcli.Runner, verb []string) (string, error) {
	cmd := runner.Command(context.Background(), verb...)
	var stdout, stderr bytes.Buffer
	cmd.Stdout, cmd.Stderr = &stdout, &stderr
	line := runner.Line(verb...)
	if err := cmd.Run(); err != nil {
		return "", errors.New(line + ": " + gotermboard.LastLine(stderr.Bytes(), err))
	}
	said := strings.Join(strings.Fields(stdout.String()), " ")
	if len(said) > 200 {
		said = said[:199] + "…"
	}
	return line + ": " + cmp.Or(said, "done"), nil
}

// editPayload asks which payload to edit, or a name for a new one, then hands the terminal to
// dectl's payloads edit.
func (b *Resources) editPayload(m *gotermboard.Model, r resource) tea.Cmd {
	return b.listPayloads(m, r, true)
}

func (b *Resources) pickPayloadToEdit(m *gotermboard.Model, r resource, payloads []dectlcli.Payload) tea.Cmd {
	edit := func(name string) tea.Cmd {
		verb := r.verb(b.pipeline, "payloads", "edit", name)
		return m.HandOver(b.s.runner().HandOverCommand(context.Background(), verb...), func(m *gotermboard.Model, err error, stderr []byte) tea.Cmd {
			if err != nil {
				m.Say("payloads edit " + name + " failed: " + gotermboard.LastLine(stderr, err))
			}
			return nil
		})
	}
	askName := func() tea.Cmd {
		m.Ask(gotermboard.Question{Text: "Name the new payload of " + r.name() + ":", Typed: true, Answer: func(name string) tea.Cmd {
			if name == "" {
				m.Say("no payload was written")
				return nil
			}
			return edit(name)
		}})
		return nil
	}
	if len(payloads) == 0 {
		return askName()
	}
	choices := []gotermboard.Choice{{Key: "n", Label: "new payload…"}}
	byKey := map[string]string{}
	for i, payload := range payloads[:min(len(payloads), len(payloadKeys))] {
		key := string(payloadKeys[i])
		byKey[key] = payload.Name
		choices = append(choices, gotermboard.Choice{Key: key, Label: payload.Name})
	}
	m.Ask(gotermboard.Question{Text: "Edit which payload of " + r.name() + "?", Choices: choices, Answer: func(key string) tea.Cmd {
		if key == "n" {
			return askName()
		}
		return edit(byKey[key])
	}})
	return nil
}

func (b *Resources) plan(m *gotermboard.Model, r resource) tea.Cmd {
	word := "plan"
	if !r.has(word) {
		word = "diff"
	}
	runner, verb, ctx := b.s.runner(), r.verb(b.pipeline, word), b.s.ctx
	b.underWay = "reading " + runner.Line(verb...)
	return func() tea.Msg {
		ctx, cancel := context.WithTimeout(ctx, planDeadline)
		defer cancel()
		out, err := runner.Command(ctx, verb...).CombinedOutput()
		// A plan cut off at the deadline would read as a whole one, so it is said and not shown.
		if errors.Is(ctx.Err(), context.DeadlineExceeded) {
			return planShown{title: runner.Line(verb...), err: errors.New("gave no answer in " + planDeadline.String())}
		}
		return planShown{title: runner.Line(verb...), text: string(out), err: err}
	}
}

// askAway runs act at once in the config's default environment, and elsewhere asks first.
func (b *Resources) askAway(m *gotermboard.Model, question, does string, act func() tea.Cmd) tea.Cmd {
	if _, _, away := b.s.activeEnvironment(); !away {
		return act()
	}
	m.Ask(gotermboard.Question{
		Text:    question,
		Choices: []gotermboard.Choice{{Key: "y", Label: does}, {Key: "n", Label: "keep"}},
		Answer: func(key string) tea.Cmd {
			if key != "y" {
				m.Say("nothing was done")
				return nil
			}
			return act()
		},
		Cancel: func() tea.Cmd { m.Say("nothing was done"); return nil },
	})
	return nil
}

func (b *Resources) deploy(m *gotermboard.Model, r resource) tea.Cmd {
	env, _, _ := b.s.activeEnvironment()
	return b.askAway(m, "Deploy "+r.name()+" to "+cmp.Or(env, "an environment not read yet")+"?", "deploy", func() tea.Cmd {
		return b.handOver(m, r.verb(b.pipeline, "deploy"), r.key())
	})
}

func (b *Resources) action(m *gotermboard.Model, r resource) tea.Cmd {
	var choices []gotermboard.Choice
	byKey := map[string]string{}
	for i, action := range r.Actions[:min(len(r.Actions), len(payloadKeys))] {
		key := string(payloadKeys[i])
		byKey[key] = action
		choices = append(choices, gotermboard.Choice{Key: key, Label: action})
	}
	env, _, _ := b.s.activeEnvironment()
	m.Ask(gotermboard.Question{Text: "Run which action of " + r.AWSName + "?", Choices: choices, Answer: func(key string) tea.Cmd {
		action := byKey[key]
		return b.askAway(m, "Run "+r.name()+" "+action+" in "+cmp.Or(env, "an environment not read yet")+"?", action, func() tea.Cmd {
			return b.handOver(m, r.verb(b.pipeline, action, "--follow"), r.key())
		})
	}})
	return nil
}

// logs follows the resource's logs, or reads the logs of the history row under the cursor, and
// follows them while that run is under way.
func (b *Resources) logs(m *gotermboard.Model, r resource) tea.Cmd {
	words := []string{"logs", "--follow"}
	if b.drilled != "" {
		x, ok := b.shownRuns[m.Cursor()]
		if !ok {
			m.Say("put the cursor on a run to read its logs")
			return nil
		}
		words = []string{"logs", x.handle}
		if !x.finished {
			words = append(words, "--follow")
		}
	}
	return b.handOver(m, r.verb(b.pipeline, words...), r.key())
}

func (b *Resources) monitors() bool {
	if b.config == nil {
		return false
	}
	monitor := b.config.Value().Monitor
	return len(monitor.Lambdas)+len(monitor.StepFunctions) > 0
}

func (b *Resources) monitor(m *gotermboard.Model) tea.Cmd {
	return b.handOver(m, []string{b.pipeline, "monitor"}, "")
}

// handOver gives the terminal to dectl running verb, held open until enter so what it printed
// stays readable, then reads the row again.
func (b *Resources) handOver(m *gotermboard.Model, verb []string, rowKey string) tea.Cmd {
	runner, row := b.s.runner(), b.rows[rowKey]
	return m.HandOver(heldOpen(context.Background(), runner.HandOverCommand(context.Background(), verb...)), func(m *gotermboard.Model, err error, stderr []byte) tea.Cmd {
		if row != nil {
			row.Force()
		}
		if err != nil {
			m.Say(runner.Line(verb...) + " ended: " + gotermboard.LastLine(stderr, err))
		}
		return nil
	})
}

// heldOpen runs cmd under a shell that waits for enter once it ends, so its last lines stay on
// the screen. ctrl+c stops cmd and leaves the shell to wait, as it does after a follow.
func heldOpen(ctx context.Context, cmd *exec.Cmd) *exec.Cmd {
	script := `trap : INT; "$@"; status=$?; printf '\n%s' 'enter returns to the board '; read -r _; exit "$status"`
	held := exec.CommandContext(ctx, "sh", append([]string{"-c", script, "sh", cmd.Path}, cmd.Args[1:]...)...)
	held.Env = cmd.Env
	return held
}

func (b *Resources) chooseEnvironment(m *gotermboard.Model) tea.Cmd {
	current, _, _ := b.s.activeEnvironment()
	listed := b.s.environment.Value().Environments
	if len(listed) == 0 {
		m.Ask(gotermboard.Question{Text: "Switch the environment to:", Typed: true, Answer: func(name string) tea.Cmd {
			if name == "" || name == current {
				m.Say("kept " + current)
				return nil
			}
			return b.switchTo(m, name)
		}})
		return nil
	}
	choices := make([]gotermboard.Choice, 0, len(listed))
	for i, name := range listed[:min(len(listed), 9)] {
		label := name
		if name == current {
			label += " · now"
		}
		choices = append(choices, gotermboard.Choice{Key: strconv.Itoa(i + 1), Label: label})
	}
	m.Ask(gotermboard.Question{Text: "Switch the environment to", Choices: choices, Answer: func(key string) tea.Cmd {
		at, _ := strconv.Atoi(key)
		name := listed[at-1]
		if name == current {
			m.Say("kept " + current)
			return nil
		}
		return b.switchTo(m, name)
	}})
	return nil
}

func (b *Resources) switchTo(m *gotermboard.Model, env string) tea.Cmd {
	b.s.switchTo(env)
	b.sync()
	m.Say("reading every row again in " + env)
	m.Rebuild()
	return nil
}

func (b *Resources) copy(m *gotermboard.Model) tea.Cmd {
	r, ok := b.cursorResource(m)
	if !ok {
		return nil
	}
	text := r.Identifier
	if x, onRun := b.shownRuns[m.Cursor()]; b.drilled != "" && onRun {
		text = x.handle
	}
	m.Say("copied " + text)
	return tea.SetClipboard(text)
}

// Receive is gotermboard.ReceivingBoard's: it carries on from what a key's command ended in.
func (b *Resources) Receive(m *gotermboard.Model, msg tea.Msg) tea.Cmd {
	switch msg := msg.(type) {
	case readsLanded:
		m.Rebuild()
	case payloadsListed:
		r, ok := b.resource(msg.key)
		if !ok || msg.pipeline != b.pipeline {
			return nil
		}
		if msg.err != nil {
			m.Say("listing " + r.name() + "'s payloads failed: " + msg.err.Error())
			return nil
		}
		if msg.edit {
			return b.pickPayloadToEdit(m, r, msg.payloads)
		}
		return b.pickPayload(m, r, msg.payloads)
	case planShown:
		b.underWay = ""
		if msg.err != nil && strings.TrimSpace(msg.text) == "" {
			m.Say(msg.title + " failed: " + msg.err.Error())
			return nil
		}
		lines := strings.Split(strings.TrimRight(msg.text, "\n"), "\n")
		m.Read(msg.title, func(int) []gotermboard.Line {
			drawn := make([]gotermboard.Line, len(lines))
			for i, line := range lines {
				drawn[i] = gotermboard.Line{gotermboard.C(line, "")}
			}
			return drawn
		})
	}
	return nil
}

// AwaitWrites waits for every run that a key started, answering how each ended.
func (b *Resources) AwaitWrites(announce func(doing []string)) []keywrites.Ended {
	return b.writes.Await(announce)
}
