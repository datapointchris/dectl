package board

import (
	"bytes"
	"context"
	"encoding/json"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"testing"
	"time"

	tea "charm.land/bubbletea/v2"
	"github.com/datapointchris/gotermboard/floortest"
	"github.com/datapointchris/gotermstyle"
	"github.com/santhosh-tekuri/jsonschema/v6"
)

// validate holds document to the schema under the repo's schemas/ that dectl's own tests hold
// its --json reads to.
func validate(t *testing.T, name string, document []byte) {
	t.Helper()
	path, err := filepath.Abs(filepath.Join("..", "..", "schemas", name+".schema.json"))
	if err != nil {
		t.Fatal(err)
	}
	schema, err := jsonschema.NewCompiler().Compile(path)
	if err != nil {
		t.Fatal(err)
	}
	decoded, err := jsonschema.UnmarshalJSON(bytes.NewReader(document))
	if err != nil {
		t.Fatal(err)
	}
	if err := schema.Validate(decoded); err != nil {
		t.Errorf("%s does not match %s: %v", document, name, err)
	}
}

func TestTheBoardDrawsAPipelinesResourcesFromRecordedJSON(t *testing.T) {
	f := newFake(t)
	s := f.open("", TabResources)

	contains(t, drawn(s),
		"sales · dev (from config) · us-east-2",
		"load", "jr_7f3a91c0d2", "RUNNING",
		"flow", "nightly-2026-11-28", "FAILED",
		"process", "no run history",
		"workflow", "order-1842", "SUCCEEDED",
		"events", "4410381126658127109", "append",
		"jenkins", "#8", "SUCCESS",
		"raw", "s3://acme-dev-sales-raw", "s3://acme-dev-sales-curated",
	)

	var printed bytes.Buffer
	if err := s.Print(&printed, TabResources, true, gotermstyle.NewPalette(false)); err != nil {
		t.Fatal(err)
	}
	validate(t, "tui-snapshot", printed.Bytes())
	var snapshot Snapshot
	if err := json.Unmarshal(printed.Bytes(), &snapshot); err != nil {
		t.Fatal(err)
	}
	var kinds []string
	for _, r := range snapshot.Resources {
		if !slices.Contains(kinds, r.Kind) {
			kinds = append(kinds, r.Kind)
		}
	}
	if want := []string{"glue", "lambda", "sfn", "s3", "iceberg", "jenkins"}; !slices.Equal(kinds, want) {
		t.Errorf("the snapshot holds the kinds %v, not dectl's order %v", kinds, want)
	}

	press(s, "tab")
	if err := s.ReadAll(context.Background(), TabPipelines); err != nil {
		t.Fatal(err)
	}
	contains(t, drawn(s), "dectl · pipelines", "GLUE LAMBDA SFN S3 ICEBERG JENKINS", "finance 1 2 1 2 1 1", "sales 1 2 1 2 1 1")
}

func TestRunPicksANamedPayloadRefusesASecondAndQuitWaits(t *testing.T) {
	f := newFake(t)
	f.answer("sales lambda process run --payload-name nightly-backfill", answer{Stdout: "{\n  \"ok\": true\n}\n", Sleep: 300 * time.Millisecond})
	s := f.open("", TabResources)
	moveTo(t, s, "lambda/process")

	deliver(s, press(s, "r"))
	contains(t, drawn(s), "Run lambda process in dev with", "0 {}", "1 nightly-backfill", "2 one-customer")
	drain := press(s, "1")
	if drain == nil {
		t.Fatalf("picking a payload queued no run:\n%s", drawn(s))
	}
	if press(s, "r") != nil {
		t.Errorf("a second r while the run is under way asked for payloads again:\n%s", drawn(s))
	}
	if _, quits := press(s, "q")().(tea.QuitMsg); !quits {
		t.Error("q did not quit")
	}

	go runOnly(drain)
	ended := s.AwaitWrites(nil)
	if len(ended) != 1 || ended[0].Failed || !strings.Contains(ended[0].Said, `{ "ok": true }`) {
		t.Errorf("quitting waited for %+v, not the one run that landed", ended)
	}
	if !slices.Contains(f.calls(), "sales lambda process run --payload-name nightly-backfill") {
		t.Errorf("the run never reached dectl: %q", f.calls())
	}
}

// runOnly runs cmd and every command a batch of it holds, as the program's loop runs them,
// handing their messages to nothing.
func runOnly(cmd tea.Cmd) {
	if cmd == nil {
		return
	}
	if batch, ok := cmd().(tea.BatchMsg); ok {
		for _, inner := range batch {
			runOnly(inner)
		}
	}
}

func TestDeployAndAnActionAskOnlyOutsideTheDefaultEnvironment(t *testing.T) {
	f := newFake(t)
	dev := f.open("", TabResources)
	moveTo(t, dev, "glue/load")
	if press(dev, "P") == nil || strings.Contains(drawn(dev), "Deploy glue load") {
		t.Errorf("P in the config's default environment asked rather than handing the terminal to deploy:\n%s", drawn(dev))
	}
	moveTo(t, dev, "jenkins")
	press(dev, "a")
	contains(t, drawn(dev), "Run which action of data-engineering/sales-deploy?", "1 apply", "2 plan")
	if press(dev, "1") == nil || strings.Contains(drawn(dev), "Run jenkins apply in") {
		t.Errorf("an action in the default environment asked:\n%s", drawn(dev))
	}

	prod := f.open("prod", TabResources)
	moveTo(t, prod, "glue/load")
	if press(prod, "P") != nil {
		t.Error("P in prod handed the terminal over before asking")
	}
	contains(t, drawn(prod), "Deploy glue load to prod?", "y deploy", "n keep")
	if press(prod, "n") != nil || slices.ContainsFunc(f.calls(), func(call string) bool { return strings.Contains(call, "glue load deploy") }) {
		t.Errorf("declining the deploy still ran one: %q", f.calls())
	}
	moveTo(t, prod, "jenkins")
	press(prod, "a", "1")
	contains(t, drawn(prod), "Run jenkins apply in prod?")
}

func TestADirectRunUnderDECTL_ENVReadsThatEnvironmentAsTheVariable(t *testing.T) {
	// dectl reports which layer chose the environment, so the board hands DECTL_ENV on as itself.
	f := newFake(t)
	s := f.openWith(Options{Env: "prod", EnvFromVariable: true}, TabResources)

	for _, call := range f.calls() {
		if !strings.HasPrefix(call, "DECTL_ENV=prod ") || strings.Contains(call, "--env") {
			t.Errorf("under DECTL_ENV=prod the board ran %q", call)
		}
	}
	contains(t, drawn(s), "sales · prod")

	press(s, "E", "1")
	before := len(f.calls())
	if err := s.ReadAll(context.Background(), TabResources); err != nil {
		t.Fatal(err)
	}
	for _, call := range f.calls()[before:] {
		if strings.Contains(call, "DECTL_ENV") || strings.Contains(call, "--env") {
			t.Errorf("switched to the config's default, the board still ran %q", call)
		}
	}
}

func TestABoardChoosingAPipelineKeepsThePayloadAnotherBoardChose(t *testing.T) {
	dir := t.TempDir()
	first, second := readLastUsed(dir), readLastUsed(dir)

	first.keep(func(u *lastUsed) { u.Payloads["prod/sales/lambda/process"] = "nightly-backfill" })
	second.keep(func(u *lastUsed) { u.Pipeline = "finance" })

	kept := readLastUsed(dir)
	if kept.Pipeline != "finance" || kept.Payloads["prod/sales/lambda/process"] != "nightly-backfill" {
		t.Errorf("the file kept %+v after two boards each chose one thing", kept)
	}
}

func TestSwitchingTheEnvironmentRereadsEveryRowUnderIt(t *testing.T) {
	f := newFake(t)
	s := f.open("", TabResources)

	press(s, "E")
	contains(t, drawn(s), "Switch the environment to", "1 dev · now", "2 prod")
	press(s, "2")
	before := len(f.calls())
	if err := s.ReadAll(context.Background(), TabResources); err != nil {
		t.Fatal(err)
	}
	reads := f.calls()[before:]
	for _, verb := range []string{
		"env --json", "sales list --json", "sales glue load runs --limit 10 --json", "sales sfn flow runs --limit 10 --json",
		"sales lambda workflow executions --limit 10 --json", "sales iceberg events snapshots --limit 1 --json", "sales jenkins status --json",
	} {
		if !slices.Contains(reads, "--env prod "+verb) {
			t.Errorf("no read of %q under --env prod among %q", verb, reads)
		}
	}
	contains(t, drawn(s), "sales · prod (switched) · us-east-2")

	press(s, "E", "1")
	before = len(f.calls())
	if err := s.ReadAll(context.Background(), TabResources); err != nil {
		t.Fatal(err)
	}
	for _, call := range f.calls()[before:] {
		if strings.Contains(call, "--env") {
			t.Errorf("back on the config's default, %q still passed --env", call)
		}
	}
}

// rowAge is how the board says a kept row's age, around whatever unit gotermboard counts it in.
var rowAge = regexp.MustCompile(`read \S+ ago`)

func TestAFailedReadKeepsTheLastRowsWithTheirAgeAndStderr(t *testing.T) {
	f := newFake(t)
	s := f.open("", TabResources)
	f.answer("sales glue load runs --limit 10 --json", answer{Stderr: "Traceback hidden\nthe AWS login for profile data-eng expired\n", Exit: 1})

	if err := s.ReadAll(context.Background(), TabResources); err == nil {
		t.Error("a failed read answered no error")
	}
	kept := drawn(s)
	contains(t, kept, "jr_7f3a91c0d2", "RUNNING", "the newest read failed: the AWS login for profile data-eng expired")
	if !rowAge.MatchString(kept) {
		t.Errorf("the kept row does not say how old its read is:\n%s", kept)
	}

	first := f.open("", TabResources)
	text := drawn(first)
	contains(t, text, "the AWS login for profile data-eng expired")
	if strings.Contains(text, "jr_7f3a91c0d2") {
		t.Errorf("a first read that failed drew a run:\n%s", text)
	}
}

func TestAShapeTheBoardCannotDecodeNamesBothVersions(t *testing.T) {
	f := newFake(t)
	f.answer("sales glue load runs --limit 10 --json", answer{Stdout: `{"schema_version": 2, "runs": []}`})
	f.answer("sales sfn flow runs --limit 10 --json", answer{Stdout: `[]`})
	s := f.open("", TabResources)

	contains(t, drawn(s),
		"dectl sales glue load runs --limit 10 --json printed a shape unknown to this board: it is schema_version 2, and this board reads 1, so update dectl-tui",
		"dectl sales sfn flow runs --limit 10 --json printed a shape unknown to this board: it carries no schema_version, and this board reads 1, so update dectl",
		"dectl --version: dectl 0.0.0-fake",
		"dectl-tui --version: dectl-tui v0.0.0-test",
	)
}

func TestTheBoardMeetsTheFloor(t *testing.T) {
	f := newFake(t)
	s := f.open("", TabResources)

	floortest.Check(t, s, floortest.Has{Views: true, List: true})
}
