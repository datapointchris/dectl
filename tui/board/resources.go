package board

import (
	"context"
	"errors"
	"fmt"
	"maps"
	"slices"
	"strconv"
	"time"

	"github.com/datapointchris/gotermboard"
	"github.com/datapointchris/gotermboard/keywrites"

	"github.com/datapointchris/dectl/tui/dectlcli"
)

// historyLimit is how many runs a row reads, which is also what its history shows.
const historyLimit = 10

// resource is one row of the resources tab: a resource that the pipeline configures, with the
// verbs dectl has for it.
type resource struct {
	kind, alias string
	durable     bool
	awsName     string
	// where is the script, source or definition that the config names for it.
	where string
	// copied is what y copies: its ARN, its s3:// URI, or its name where AWS gives it neither.
	copied string
	// The verbs dectl has for it. plans is d, deploys is P, runs is r, and payloads says r and e
	// pick a named payload. history says enter opens its runs.
	plans, deploys, runs, payloads, logs, history bool
	actions                                       []string
}

func (r resource) key() string {
	if r.alias == "" {
		return r.kind
	}
	return r.kind + "/" + r.alias
}

// name is the row's handle in a sentence and the name of its read.
func (r resource) name() string {
	if r.alias == "" {
		return r.kind
	}
	return r.kind + " " + r.alias
}

// label is the kind as the snapshot names it, where a durable Lambda is a kind of its own.
func (r resource) label() string {
	if r.durable {
		return "durable lambda"
	}
	return r.kind
}

// verb is dectl's words for words on this resource: PIPELINE RESOURCE ALIAS VERB.
func (r resource) verb(pipeline string, words ...string) []string {
	verb := []string{pipeline, r.kind}
	if r.alias != "" {
		verb = append(verb, r.alias)
	}
	return append(verb, words...)
}

// readsRuns says the row reads its runs from dectl. An ordinary Lambda has no runs verb, and a
// bucket shows only its URI.
func (r resource) readsRuns() bool {
	return r.kind != dectlcli.KindS3 && (r.kind != dectlcli.KindLambda || r.durable)
}

// kindOrder is the order the tab groups the kinds in.
var kindOrder = []string{
	dectlcli.KindGlue, dectlcli.KindSfn, dectlcli.KindLambda, dectlcli.KindIceberg, dectlcli.KindJenkins, dectlcli.KindS3,
}

// resourcesOf is every resource of p, grouped by kind in kindOrder, each kind's by alias.
func resourcesOf(p dectlcli.Pipeline, env dectlcli.Environment) []resource {
	arn := func(service, kind, name string) string {
		if env.Region == "" || env.AccountID == "" {
			return name
		}
		return "arn:aws:" + service + ":" + env.Region + ":" + env.AccountID + ":" + kind + ":" + name
	}
	var out []resource
	for _, alias := range slices.Sorted(maps.Keys(p.Glue)) {
		job := p.Glue[alias]
		where := ""
		if len(job.ScriptURIs) > 0 {
			where = job.ScriptURIs[0]
		}
		out = append(out, resource{
			kind: dectlcli.KindGlue, alias: alias, awsName: job.Name, where: where, copied: job.Name,
			plans: true, deploys: true, runs: true, logs: true, history: true,
		})
	}
	for _, alias := range slices.Sorted(maps.Keys(p.Sfn)) {
		machine := p.Sfn[alias]
		defined := machine.DefinitionFile != ""
		out = append(out, resource{
			kind: dectlcli.KindSfn, alias: alias, awsName: machine.Name, where: machine.DefinitionFile,
			copied: arn("states", "stateMachine", machine.Name),
			plans:  defined, deploys: defined, runs: true, payloads: true, logs: true, history: true,
		})
	}
	for _, alias := range slices.Sorted(maps.Keys(p.Lambda)) {
		fn := p.Lambda[alias]
		out = append(out, resource{
			kind: dectlcli.KindLambda, alias: alias, durable: fn.Durable, awsName: fn.Name, where: fn.SourceDir,
			copied:  arn("lambda", "function", fn.Name),
			deploys: true, runs: true, payloads: true, logs: true, history: fn.Durable,
		})
	}
	for _, alias := range slices.Sorted(maps.Keys(p.Iceberg)) {
		table := p.Iceberg[alias]
		name := table.Database + "." + table.Table
		out = append(out, resource{kind: dectlcli.KindIceberg, alias: alias, awsName: name, copied: name, plans: true, history: true})
	}
	if p.Jenkins != nil {
		out = append(out, resource{
			kind: dectlcli.KindJenkins, awsName: p.Jenkins.JobPath, copied: p.Jenkins.JobPath, logs: true, actions: p.Jenkins.Actions,
		})
	}
	for _, alias := range slices.Sorted(maps.Keys(p.S3)) {
		uri := "s3://" + p.S3[alias].Bucket
		out = append(out, resource{kind: dectlcli.KindS3, alias: alias, awsName: uri, copied: uri})
	}
	return out
}

// run is one run of a resource, whatever dectl calls it: a Glue job run, an execution, a
// snapshot or a build.
type run struct {
	// id is what the row draws, and handle is what logs takes for it.
	id, handle, state, note string
	started, ended          time.Time
}

// readRuns reads r's runs, newest first: its last historyLimit, or an Iceberg table's newest
// snapshot, or a Jenkins job's last build.
func readRuns(ctx context.Context, runner dectlcli.Runner, pipeline string, r resource) ([]run, error) {
	var runs []run
	switch {
	case r.kind == dectlcli.KindGlue:
		got, err := runner.GlueRuns(ctx, pipeline, r.alias, historyLimit)
		for _, g := range got {
			runs = append(runs, run{id: g.ID, handle: g.ID, state: g.State, started: g.Started.Time, ended: g.Completed.Time})
		}
		return runs, err
	case r.kind == dectlcli.KindSfn:
		got, err := runner.SfnRuns(ctx, pipeline, r.alias, historyLimit)
		for _, e := range got {
			runs = append(runs, run{id: e.Name, handle: e.ARN, state: e.Status, started: e.Started.Time, ended: e.Stopped.Time})
		}
		return runs, err
	case r.kind == dectlcli.KindLambda && r.durable:
		got, err := runner.DurableExecutions(ctx, pipeline, r.alias, historyLimit)
		for _, e := range got {
			runs = append(runs, run{
				id: e.Name, handle: e.Name, state: e.Status, note: "version " + e.Version, started: e.Started.Time, ended: e.Ended.Time,
			})
		}
		return runs, err
	case r.kind == dectlcli.KindIceberg:
		got, err := runner.IcebergSnapshots(ctx, pipeline, r.alias, 1)
		for _, s := range got {
			id := strconv.FormatInt(s.SnapshotID, 10)
			note := fmt.Sprintf("+%d records, %d in all", s.AddedRecords, s.TotalRecords)
			runs = append(runs, run{id: id, handle: id, state: s.Operation, note: note, started: s.Timestamp.Time})
		}
		return runs, err
	case r.kind == dectlcli.KindJenkins:
		build, err := runner.JenkinsStatus(ctx, pipeline)
		if err != nil {
			return nil, err
		}
		state := build.Result
		if build.Building {
			state = "BUILDING"
		}
		return []run{{id: build.Build, handle: string(build.Number), state: state}}, nil
	}
	return nil, nil
}

// readIcebergHistory is an Iceberg table's snapshot log, newest first.
func readIcebergHistory(ctx context.Context, runner dectlcli.Runner, pipeline string, r resource) ([]run, error) {
	got, err := runner.IcebergHistory(ctx, pipeline, r.alias)
	runs := make([]run, 0, len(got))
	for _, entry := range slices.Backward(got) {
		id := strconv.FormatInt(entry.SnapshotID, 10)
		note := "on the current lineage"
		if !entry.IsCurrentAncestor {
			note = "rolled back"
		}
		runs = append(runs, run{id: id, handle: id, state: entry.Operation, note: note, started: entry.Timestamp.Time})
	}
	return runs, err
}

// Resources is the resources tab: one pipeline's resources, grouped by kind, each row with its
// newest run. enter opens a resource's history in the tab, and esc comes back.
type Resources struct {
	s          *session
	generation int
	pipeline   string

	config *gotermboard.Source[dectlcli.Pipeline]
	rows   map[string]*gotermboard.Source[[]run]
	// drilled is the key of the resource whose history the tab shows, or empty.
	drilled string
	// history is an Iceberg table's snapshot log while the tab shows it, which its row reads none of.
	history *gotermboard.Source[[]run]
	// shownRuns is the last frame's history rows, by key.
	shownRuns map[string]run

	writes   keywrites.Writes
	underWay string
	// cursor is the key of the line under the cursor, as gotermboard.CursorBoard tells it.
	cursor string
}

func (b *Resources) CursorOn(key string) { b.cursor = key }

func newResources(s *session) *Resources {
	b := &Resources{s: s, generation: s.generation, rows: map[string]*gotermboard.Source[[]run]{}}
	if s.used.Pipeline != "" {
		b.open(s.used.Pipeline)
	}
	return b
}

// open shows pipeline, reading every row of it afresh.
func (b *Resources) open(pipeline string) {
	b.pipeline = pipeline
	b.s.used.Pipeline = pipeline
	b.s.used.keep()
	b.reset()
}

// reset drops every read, for a new pipeline or environment.
func (b *Resources) reset() {
	b.rows = map[string]*gotermboard.Source[[]run]{}
	b.drilled, b.history, b.config = "", nil, nil
	if b.pipeline == "" {
		return
	}
	runner, pipeline := b.s.runner(), b.pipeline
	name := "config " + pipeline
	b.config = gotermboard.NewSource(name, rowsEvery, func(ctx context.Context) (dectlcli.Pipeline, string, error) {
		var p dectlcli.Pipeline
		err := b.s.reading(name, func() (err error) { p, err = runner.Pipeline(ctx, pipeline); return err })
		return p, "", err
	})
}

func (b *Resources) rowSource(r resource) *gotermboard.Source[[]run] {
	runner, pipeline, name := b.s.runner(), b.pipeline, r.name()
	return gotermboard.NewSource(name, rowsEvery, func(ctx context.Context) ([]run, string, error) {
		var runs []run
		err := b.s.reading(name, func() (err error) { runs, err = readRuns(ctx, runner, pipeline, r); return err })
		return runs, "", err
	})
}

func (b *Resources) historySource(r resource) *gotermboard.Source[[]run] {
	runner, pipeline, name := b.s.runner(), b.pipeline, r.name()+" history"
	return gotermboard.NewSource(name, rowsEvery, func(ctx context.Context) ([]run, string, error) {
		var runs []run
		err := b.s.reading(name, func() (err error) { runs, err = readIcebergHistory(ctx, runner, pipeline, r); return err })
		return runs, "", err
	})
}

// sync follows the session and the config's last read. A new environment drops every read, and
// the first pipeline opens where none was kept. Each of the config's resources then gets a read.
func (b *Resources) sync() {
	if b.generation != b.s.generation {
		b.generation = b.s.generation
		b.reset()
	}
	if b.pipeline == "" {
		if pipelines := b.s.pipelines.Value(); len(pipelines) > 0 {
			b.open(pipelines[0].Pipeline)
		}
	}
	wanted := map[string]bool{}
	for _, r := range b.resources() {
		if !r.readsRuns() {
			continue
		}
		wanted[r.key()] = true
		if b.rows[r.key()] == nil {
			b.rows[r.key()] = b.rowSource(r)
		}
	}
	maps.DeleteFunc(b.rows, func(key string, _ *gotermboard.Source[[]run]) bool { return !wanted[key] })
}

// resources is the pipeline's resources as its config's last read names them.
func (b *Resources) resources() []resource {
	if b.config == nil {
		return nil
	}
	return resourcesOf(b.config.Value(), b.s.environment.Value())
}

func (b *Resources) resource(key string) (resource, bool) {
	for _, r := range b.resources() {
		if r.key() == key {
			return r, true
		}
	}
	return resource{}, false
}

// Sources is gotermboard.Board's. While any row's newest run is under way, each row reads every
// runningEvery rather than every rowsEvery.
func (b *Resources) Sources() []gotermboard.Refresher {
	b.sync()
	sources := []gotermboard.Refresher{b.s.environment}
	if b.config == nil {
		return append(sources, b.s.pipelines)
	}
	sources = append(sources, b.config)
	running, now := b.anyRunning(), time.Now()
	for _, r := range b.resources() {
		row := b.rows[r.key()]
		if row == nil {
			continue
		}
		if running && now.Sub(row.Status().TriedAt) >= runningEvery {
			row.Force()
		}
		sources = append(sources, row)
	}
	if b.history != nil {
		sources = append(sources, b.history)
	}
	return sources
}

func (b *Resources) Groupings() []string { return nil }

// Look is gotermboard.LookBoard's. A row opens its names in place, so no side panel repeats them.
func (b *Resources) Look(int) gotermboard.Look { return gotermboard.Look{NoSidePanel: true} }

func (b *Resources) UnderWay() string { return b.underWay }

func (b *Resources) anyRunning() bool {
	for _, row := range b.rows {
		if runs := row.Value(); len(runs) > 0 && running(runs[0].state) {
			return true
		}
	}
	return false
}

// running says a run's state is still under way.
func running(state string) bool {
	return slices.Contains([]string{"STARTING", "RUNNING", "STOPPING", "WAITING", "PENDING", "BUILDING"}, state)
}

// stateCode colors a state: green once it worked, red once it failed, yellow while it runs.
func stateCode(state string) string {
	switch {
	case running(state):
		return gotermboard.Yellow
	case slices.Contains([]string{"SUCCEEDED", "SUCCESS"}, state):
		return gotermboard.Green
	case slices.Contains([]string{"FAILED", "FAILURE", "ERROR", "TIMEOUT", "TIMED_OUT", "ABORTED", "STOPPED", "UNSTABLE"}, state):
		return gotermboard.Red
	}
	return ""
}

// clock is a moment as the row draws it: the time today, or the day and time before today.
func clock(t, now time.Time) string {
	if t.IsZero() {
		return "—"
	}
	local := t.Local()
	if local.YearDay() == now.Local().YearDay() && local.Year() == now.Local().Year() {
		return local.Format("15:04 MST")
	}
	return local.Format("Jan 2 15:04 MST")
}

func (b *Resources) statuses() []gotermboard.Status {
	var statuses []gotermboard.Status
	for _, source := range b.Sources() {
		statuses = append(statuses, source.Status())
	}
	return statuses
}

// settle lets go of each written row once a read that began after its write ended has landed.
func (b *Resources) settle(now time.Time) {
	pending := b.writes.PendingRows()
	if len(pending) == 0 {
		return
	}
	readFrom := now
	for key := range pending {
		row := b.rows[key]
		if row == nil {
			continue
		}
		status := row.Status()
		if status.Reading || status.Fault != "" {
			return
		}
		if status.TriedAt.Before(readFrom) {
			readFrom = status.TriedAt
		}
	}
	b.writes.Settle(readFrom)
}

func (b *Resources) strip(now time.Time) []gotermboard.Line {
	strip := []gotermboard.Line{b.s.header("resources", b.pipeline, b.statuses(), now)}
	if line := b.writes.Line(now); len(line) > 0 {
		strip = append(strip, line)
	}
	return strip
}

var resourceColumns = []gotermboard.Column{
	{Title: "RESOURCE"}, {Title: "KIND"}, {Title: "LAST RUN"}, {Title: "STATE"}, {Title: "STARTED"}, {Title: "ENDED"},
}

// Frame is gotermboard.Board's.
func (b *Resources) Frame(now time.Time, _ string) gotermboard.Frame {
	b.sync()
	b.writes.SayEnded()
	b.settle(now)
	strip := b.strip(now)
	if faults := b.s.shapeFaults(); len(faults) > 0 {
		return shapeFrame(strip, faults, b.s.options.Version)
	}
	if b.drilled != "" {
		if r, ok := b.resource(b.drilled); ok {
			return b.historyFrame(strip, r, now)
		}
		b.drilled, b.history = "", nil
	}
	frame := gotermboard.Frame{Strip: strip, Columns: resourceColumns}
	if waiting, ok := b.waiting(); ok {
		frame.Groups = []gotermboard.Group{waiting}
		return frame
	}
	groups := map[string]*gotermboard.Group{}
	for _, r := range b.resources() {
		group, ok := groups[r.kind]
		if !ok {
			group = &gotermboard.Group{Key: "kind/" + r.kind, Title: gotermboard.Line{gotermboard.C(r.kind, gotermboard.Bold)}, Counted: true}
			groups[r.kind] = group
		}
		group.Rows = append(group.Rows, b.resourceRow(r, now))
		group.Count++
		if frame.StartAt == "" && r.history {
			frame.StartAt = r.key()
		}
	}
	for _, kind := range kindOrder {
		if group, ok := groups[kind]; ok {
			frame.Groups = append(frame.Groups, *group)
		}
	}
	return frame
}

// waiting is the group drawn where the rows would be, while the pipeline's config has no read.
func (b *Resources) waiting() (gotermboard.Group, bool) {
	line := func(text, code string) (gotermboard.Group, bool) {
		return gotermboard.Group{Key: "waiting", Title: gotermboard.Line{gotermboard.C(text, code)}}, true
	}
	if b.config == nil {
		status := b.s.pipelines.Status()
		switch {
		case status.Fault != "":
			return line("dectl list --json failed: "+status.Fault, gotermboard.Red)
		case !status.ReadAt.IsZero():
			return line("the config holds no pipeline: dectl config edit NAME writes one", "")
		}
		return line("reading the pipelines", "")
	}
	status := b.config.Status()
	switch {
	case !status.ReadAt.IsZero():
		return gotermboard.Group{}, false
	case status.Fault != "":
		return line(b.s.runner().Line(b.pipeline, "list", "--json")+" failed: "+status.Fault, gotermboard.Red)
	}
	return line("reading "+b.pipeline, "")
}

func (b *Resources) resourceRow(r resource, now time.Time) gotermboard.Row {
	alias := r.alias
	if alias == "" {
		alias = "job"
	}
	row := gotermboard.Row{Key: r.key(), Cells: []gotermboard.Cell{gotermboard.C(alias, ""), gotermboard.C(r.kind, "")}}
	names := r.awsName
	if r.where != "" {
		names += " · " + r.where
	}
	if r.kind != dectlcli.KindS3 {
		row.Detail = []gotermboard.Cell{gotermboard.C(names, "")}
	}
	source := b.rows[r.key()]
	switch {
	case r.kind == dectlcli.KindS3:
		return withCells(row, gotermboard.C(r.awsName, ""))
	case source == nil:
		return withCells(row, gotermboard.C("no run history", ""))
	}
	status, runs := source.Status(), source.Value()
	switch {
	case status.ReadAt.IsZero() && status.Fault != "":
		return withCells(row, gotermboard.C(status.Fault, gotermboard.Red))
	case status.ReadAt.IsZero():
		return withCells(row, gotermboard.C("reading", ""))
	case len(runs) == 0:
		row = withCells(row, gotermboard.C("no runs", ""))
	default:
		newest := runs[0]
		row = withCells(row,
			gotermboard.C(newest.id, ""), gotermboard.C(newest.state, stateCode(newest.state)),
			gotermboard.C(clock(newest.started, now), ""), gotermboard.C(clock(newest.ended, now), ""))
	}
	if status.Fault != "" {
		row.Second = gotermboard.Line{
			gotermboard.Ticking("read "+gotermboard.Ago(now.Sub(status.ReadAt))+" ago", gotermboard.Red),
			gotermboard.C("the newest read failed: "+status.Fault, gotermboard.Red),
		}
	}
	return row
}

func withCells(row gotermboard.Row, cells ...gotermboard.Cell) gotermboard.Row {
	row.Cells = append(row.Cells, cells...)
	return row
}

// historyRuns is the drilled resource's runs and the read they came from.
func (b *Resources) historyRuns(r resource) (*gotermboard.Source[[]run], []run) {
	source := b.rows[r.key()]
	if r.kind == dectlcli.KindIceberg {
		source = b.history
	}
	if source == nil {
		return nil, nil
	}
	runs := source.Value()
	return source, runs
}

func (b *Resources) historyFrame(strip []gotermboard.Line, r resource, now time.Time) gotermboard.Frame {
	strip = append(strip, gotermboard.Line{gotermboard.C("history of "+r.name()+" · esc returns to "+b.pipeline+"'s resources", "")})
	columns := []gotermboard.Column{{Title: "RUN"}, {Title: "STATE"}, {Title: "STARTED"}, {Title: "ENDED"}, {Title: "NOTE"}}
	if r.kind == dectlcli.KindIceberg {
		columns = []gotermboard.Column{{Title: "SNAPSHOT"}, {Title: "OPERATION"}, {Title: "COMMITTED"}, {Title: "ENDED"}, {Title: "LINEAGE"}}
	}
	source, runs := b.historyRuns(r)
	group := gotermboard.Group{Key: "history", Title: gotermboard.Line{gotermboard.C(r.name(), gotermboard.Bold)}, Count: len(runs), Counted: true}
	b.shownRuns = map[string]run{}
	for _, x := range runs {
		key := "run/" + x.id
		b.shownRuns[key] = x
		group.Rows = append(group.Rows, gotermboard.Row{Key: key, Cells: []gotermboard.Cell{
			gotermboard.C(x.id, ""), gotermboard.C(x.state, stateCode(x.state)),
			gotermboard.C(clock(x.started, now), ""), gotermboard.C(clock(x.ended, now), ""), gotermboard.C(x.note, ""),
		}})
	}
	if source != nil && len(runs) == 0 {
		status := source.Status()
		text, code := "reading", ""
		switch {
		case status.Fault != "":
			text, code = status.Fault, gotermboard.Red
		case !status.ReadAt.IsZero():
			text = "no runs"
		}
		group.Below = []gotermboard.Line{{gotermboard.C(text, code)}}
	}
	frame := gotermboard.Frame{Strip: strip, Columns: columns, Groups: []gotermboard.Group{group}}
	if len(runs) > 0 {
		frame.StartAt = "run/" + runs[0].id
	}
	return frame
}

// shapeFrame is the tab while dectl prints a document in a shape unknown to this board, which
// a dectl and a dectl-tui of different releases do.
func shapeFrame(strip []gotermboard.Line, faults []shapeFault, version string) gotermboard.Frame {
	group := gotermboard.Group{Key: "shape", Title: gotermboard.Line{gotermboard.C("dectl and dectl-tui disagree on a document's shape", gotermboard.BoldRed)}}
	for _, fault := range faults {
		group.Below = append(group.Below, gotermboard.Line{gotermboard.C(fault.err.Error(), gotermboard.Red)})
	}
	group.Below = append(group.Below,
		gotermboard.Line{gotermboard.C("dectl --version: "+faults[0].dectl, "")},
		gotermboard.Line{gotermboard.C("dectl-tui --version: dectl-tui "+version, "")},
		gotermboard.Line{gotermboard.C("update dectl: dectl update", "")},
		gotermboard.Line{gotermboard.C("update dectl-tui: "+installLine, "")},
	)
	return gotermboard.Frame{Strip: strip, Columns: resourceColumns, Groups: []gotermboard.Group{group}}
}

// installLine is how dectl-tui updates, through whatever installed it.
const installLine = "go install github.com/datapointchris/dectl/tui/cmd/dectl-tui@latest, or take the newest tui/v release"

// ReadAll reads every source once, in order, for a printed frame: the environment, the
// pipeline's config, then each row. It answers each read that failed.
func (b *Resources) ReadAll(ctx context.Context) error {
	gotermboard.RefreshAll(ctx, b.s.environment)
	if b.config == nil {
		gotermboard.RefreshAll(ctx, b.s.pipelines)
	}
	b.sync()
	if b.config != nil {
		gotermboard.RefreshAll(ctx, b.config)
		b.sync()
	}
	var rows []gotermboard.Refresher
	for _, row := range b.rows {
		rows = append(rows, row)
	}
	if b.history != nil {
		rows = append(rows, b.history)
	}
	gotermboard.RefreshAll(ctx, rows...)
	return readFaults(b.Sources())
}

// readFaults joins each source's fault into one error, naming the source.
func readFaults(sources []gotermboard.Refresher) error {
	var errs []error
	for _, source := range sources {
		if status := source.Status(); status.Fault != "" {
			errs = append(errs, errors.New(status.Name+": "+status.Fault))
		}
	}
	return errors.Join(errs...)
}

// Snapshot is gotermboard.SnapshotBoard's: what the frame draws, as data.
func (b *Resources) Snapshot(time.Time) Snapshot {
	snapshot := b.s.snapshot("resources")
	snapshot.Pipeline = b.pipeline
	for _, r := range b.resources() {
		row := ResourceSnapshot{Kind: r.label(), Alias: r.alias, AWSName: r.awsName}
		if r.kind == dectlcli.KindS3 {
			row.LastRun = r.awsName
		}
		if source := b.rows[r.key()]; source != nil {
			status := source.Status()
			row.Fault = status.Fault
			row.ReadAt = dectlcli.Time{Time: status.ReadAt}
			if runs := source.Value(); len(runs) > 0 {
				row.LastRun, row.State = runs[0].id, runs[0].state
				row.Started, row.Ended = dectlcli.Time{Time: runs[0].started}, dectlcli.Time{Time: runs[0].ended}
			}
		}
		snapshot.Resources = append(snapshot.Resources, row)
	}
	if b.config != nil {
		snapshot.Fault = b.config.Status().Fault
	}
	return snapshot
}
