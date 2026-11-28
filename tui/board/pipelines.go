package board

import (
	"context"
	"slices"
	"strconv"
	"strings"
	"time"

	tea "charm.land/bubbletea/v2"
	"github.com/datapointchris/gotermboard"

	"github.com/datapointchris/dectl/tui/dectlcli"
)

// Pipelines is the pipelines tab: each pipeline in the config with its count of each kind.
// enter opens the resources tab on one.
type Pipelines struct {
	s         *session
	resources *Resources
}

// showResources asks the screen to show the resources tab, once enter has opened a pipeline there.
type showResources struct{}

func (b *Pipelines) Sources() []gotermboard.Refresher {
	return []gotermboard.Refresher{b.s.environment, b.s.pipelines}
}

func (b *Pipelines) Groupings() []string { return nil }

// kindsOf lists each kind among the pipelines' resources, in the order dectl first lists it.
func kindsOf(pipelines []dectlcli.Pipeline) []string {
	var kinds []string
	for _, p := range pipelines {
		for _, r := range p.Resources {
			if !slices.Contains(kinds, r.Kind) {
				kinds = append(kinds, r.Kind)
			}
		}
	}
	return kinds
}

// counts is how many resources of each kind p configures.
func counts(p dectlcli.Pipeline) map[string]int {
	held := map[string]int{}
	for _, r := range p.Resources {
		held[r.Kind]++
	}
	return held
}

func (b *Pipelines) Frame(now time.Time, _ string) gotermboard.Frame {
	pipelines, status := b.s.pipelines.Value(), b.s.pipelines.Status()
	kinds := kindsOf(pipelines)
	columns := []gotermboard.Column{{Title: "PIPELINE"}}
	for _, kind := range kinds {
		columns = append(columns, gotermboard.Column{Title: strings.ToUpper(kind), Right: true})
	}
	statuses := []gotermboard.Status{b.s.environment.Status(), status}
	frame := gotermboard.Frame{
		Strip:   []gotermboard.Line{b.s.header("pipelines", "", statuses, now)},
		Columns: columns,
	}
	if faults := b.s.shapeFaults(); len(faults) > 0 {
		return shapeFrame(frame.Strip, faults, b.s.options.Version)
	}
	group := gotermboard.Group{Key: "pipelines", Title: gotermboard.Line{gotermboard.C("pipelines", gotermboard.Bold)}, Count: len(pipelines), Counted: true}
	for _, p := range pipelines {
		held := counts(p)
		cells := []gotermboard.Cell{gotermboard.C(p.Pipeline, "")}
		for _, kind := range kinds {
			cells = append(cells, gotermboard.C(strconv.Itoa(held[kind]), ""))
		}
		group.Rows = append(group.Rows, gotermboard.Row{Key: p.Pipeline, Cells: cells})
	}
	switch {
	case status.ReadAt.IsZero() && status.Fault != "":
		group.Below = []gotermboard.Line{{gotermboard.C("dectl list --json failed: "+status.Fault, gotermboard.Red)}}
	case status.ReadAt.IsZero():
		group.Below = []gotermboard.Line{{gotermboard.C("reading the pipelines", "")}}
	case len(pipelines) == 0:
		group.Below = []gotermboard.Line{{gotermboard.C("the config holds no pipeline: dectl config edit NAME writes one", "")}}
	}
	frame.Groups = []gotermboard.Group{group}
	frame.StartAt = b.resources.pipeline
	return frame
}

// Actions is gotermboard.Keyed's.
func (b *Pipelines) Actions() []gotermboard.Action {
	return []gotermboard.Action{
		{Keys: []string{"enter"}, Label: "open the pipeline's resources", Footer: "enter resources", Run: b.enter},
		{Keys: []string{"E"}, Label: "switch the environment, reading every row again under it", Footer: "E env", Run: b.resources.chooseEnvironment},
	}
}

func (b *Pipelines) enter(m *gotermboard.Model) tea.Cmd {
	name := m.Cursor()
	for _, p := range b.s.pipelines.Value() {
		if p.Pipeline == name {
			if name != b.resources.pipeline {
				b.resources.open(name)
			}
			return func() tea.Msg { return showResources{} }
		}
	}
	return m.Toggle()
}

// Receive is gotermboard.ReceivingBoard's.
func (b *Pipelines) Receive(m *gotermboard.Model, msg tea.Msg) tea.Cmd {
	if _, ok := msg.(readsLanded); ok {
		m.Rebuild()
	}
	return nil
}

// ReadAll reads the environment and the pipelines once, for a printed frame.
func (b *Pipelines) ReadAll(ctx context.Context) error {
	gotermboard.RefreshAll(ctx, b.Sources()...)
	return readFaults(b.Sources())
}

func (b *Pipelines) Snapshot(time.Time) Snapshot {
	snapshot := b.s.snapshot("pipelines")
	snapshot.Pipeline = b.resources.pipeline
	for _, p := range b.s.pipelines.Value() {
		snapshot.Pipelines = append(snapshot.Pipelines, PipelineCounts{Pipeline: p.Pipeline, Counts: counts(p)})
	}
	snapshot.Fault = b.s.pipelines.Status().Fault
	return snapshot
}
