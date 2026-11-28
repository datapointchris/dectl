// Package board is dectl-tui's two tabs: pipelines, and one pipeline's resources. Each row is
// read through one of dectl's --json verbs, and each key runs one of dectl's verbs, so the board
// can do nothing that the CLI cannot.
package board

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"sync"
	"time"

	"github.com/datapointchris/gotermboard"

	"github.com/datapointchris/dectl/tui/dectlcli"
)

// Options is what the program hands the board.
type Options struct {
	// Dectl is the dectl program's path.
	Dectl string
	// Env names the environment for every command, and is empty for the config's default.
	Env string
	// EnvFromVariable says DECTL_ENV chose Env rather than --env.
	EnvFromVariable bool
	NoInput         bool
	// Version is this program's version, which the shape fault names.
	Version string
	// StateDir is where the board keeps the pipeline and the payloads last used. Empty keeps nothing.
	StateDir string
}

// The paces of the reads. A row reads every rowsEvery, and every runningEvery while any row's
// newest run is under way.
const (
	rowsEvery    = 30 * time.Second
	runningEvery = 5 * time.Second
	// readsAtOnce is how many reads run at once, so a pipeline's rows fan out a few at a time.
	readsAtOnce = 4
)

// session is what both tabs share: the dectl they run, the environment it runs under, and the
// config's pipelines. A switch of environment bumps generation, and each tab rebuilds its
// sources on seeing a new one, so no row drawn holds another environment's read.
type session struct {
	ctx     context.Context
	options Options
	// env is what each read passes as --env, and empty where dectl resolves the config's default.
	// chosen is the environment that the root's --env or a switch named.
	env, chosen string
	// fromVariable says DECTL_ENV chose env, until a switch names another.
	fromVariable bool
	switched     bool
	generation   int

	environment *gotermboard.Source[dectlcli.Environment]
	pipelines   *gotermboard.Source[[]dectlcli.Pipeline]

	slots chan struct{}
	used  *lastUsed

	mu     sync.Mutex
	shapes map[string]shapeFault
	// defaultEnv is the config's default environment from the last read of it, which a switch
	// keeps, because the read under the new environment has not landed yet.
	defaultEnv string
}

// shapeFault is an undecodable document, with the version of dectl that printed it.
type shapeFault struct {
	err   *dectlcli.ShapeError
	dectl string
}

func newSession(ctx context.Context, options Options) *session {
	s := &session{
		ctx:          ctx,
		options:      options,
		env:          options.Env,
		chosen:       options.Env,
		fromVariable: options.EnvFromVariable,
		slots:        make(chan struct{}, readsAtOnce),
		used:         readLastUsed(options.StateDir),
		shapes:       map[string]shapeFault{},
	}
	s.newSources()
	return s
}

func (s *session) runner() dectlcli.Runner {
	return dectlcli.Runner{Program: s.options.Dectl, Env: s.env, EnvFromVariable: s.fromVariable, NoInput: s.options.NoInput}
}

func (s *session) newSources() {
	runner := s.runner()
	s.environment = gotermboard.NewSource("environment", 5*time.Minute, func(ctx context.Context) (dectlcli.Environment, string, error) {
		var env dectlcli.Environment
		err := s.reading("environment", func() (err error) { env, err = runner.Environment(ctx); return err })
		if err == nil {
			s.mu.Lock()
			s.defaultEnv = env.DefaultEnvironment
			s.mu.Unlock()
		}
		return env, "", err
	})
	s.pipelines = gotermboard.NewSource("pipelines", rowsEvery, func(ctx context.Context) ([]dectlcli.Pipeline, string, error) {
		var pipelines []dectlcli.Pipeline
		err := s.reading("pipelines", func() (err error) { pipelines, err = runner.Pipelines(ctx); return err })
		return pipelines, "", err
	})
}

// reading runs read in one of the read slots, and keeps or clears the shape fault named name.
func (s *session) reading(name string, read func() error) error {
	select {
	case s.slots <- struct{}{}:
	case <-s.ctx.Done():
		return s.ctx.Err()
	}
	err := read()
	<-s.slots
	var shape *dectlcli.ShapeError
	isShape := errors.As(err, &shape)
	var version string
	if isShape {
		version = s.runner().Version(s.ctx)
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if isShape {
		s.shapes[name] = shapeFault{err: shape, dectl: version}
	} else {
		delete(s.shapes, name)
	}
	return err
}

// shapeFaults is every read whose document this board could not decode, in name order.
func (s *session) shapeFaults() []shapeFault {
	s.mu.Lock()
	defer s.mu.Unlock()
	names := make([]string, 0, len(s.shapes))
	for name := range s.shapes {
		names = append(names, name)
	}
	slices.Sort(names)
	faults := make([]shapeFault, 0, len(names))
	for _, name := range names {
		faults = append(faults, s.shapes[name])
	}
	return faults
}

// switchTo runs every later read under env. The config's default passes no --env, so dectl
// resolves it as a run with no flag does.
func (s *session) switchTo(env string) {
	s.chosen = env
	if env == s.defaultEnvironment() {
		env = ""
	}
	s.env, s.switched, s.fromVariable = env, true, false
	s.generation++
	s.mu.Lock()
	s.shapes = map[string]shapeFault{}
	s.mu.Unlock()
	s.newSources()
}

func (s *session) defaultEnvironment() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.defaultEnv
}

// activeEnvironment is the environment's name, where it came from, and whether it is away from
// the config's default, which the header draws red and the deploy keys ask before acting in.
// Before the environment's read lands, the name is the one switched to, and an environment
// whose default is unknown counts as away, so a deploy asks rather than guesses.
func (s *session) activeEnvironment() (name, from string, away bool) {
	env, defaultEnv := s.environment.Value(), s.defaultEnvironment()
	name, from = env.Environment, "from "+env.Source
	if name == "" {
		name, from = cmp.Or(s.chosen, defaultEnv), "reading"
	}
	if s.switched {
		from = "switched"
	}
	return name, from, name == "" || defaultEnv == "" || name != defaultEnv
}

// header is a tab's first strip line: the tab, the pipeline, the environment and the region.
func (s *session) header(tab, pipeline string, statuses []gotermboard.Status, now time.Time) gotermboard.Line {
	line := gotermboard.Line{gotermboard.C("dectl · "+tab, gotermboard.Bold), gotermboard.C("   ", "")}
	if pipeline != "" {
		line = append(line, gotermboard.C(pipeline+" · ", ""))
	}
	name, from, away := s.activeEnvironment()
	if name == "" {
		line = append(line, gotermboard.C("reading the environment", ""))
	} else {
		code := ""
		if away {
			code = gotermboard.BoldRed
		}
		line = append(line, gotermboard.C(name, code), gotermboard.C(" ("+from+")", ""))
		if region := s.environment.Value().Region; region != "" {
			line = append(line, gotermboard.C(" · "+region, ""))
		}
	}
	return append(append(line, gotermboard.C("   ", "")), gotermboard.ReadStatus(statuses, now)...)
}

// SnapshotVersion is the schema_version of schemas/tui-snapshot.schema.json.
const SnapshotVersion = 1

// Snapshot is what a tab draws, as data: --json prints it.
type Snapshot struct {
	SchemaVersion      int                `json:"schema_version"`
	View               string             `json:"view"`
	Environment        string             `json:"environment"`
	Source             string             `json:"source"`
	DefaultEnvironment string             `json:"default_environment"`
	Region             string             `json:"region"`
	Pipeline           string             `json:"pipeline"`
	Pipelines          []PipelineCounts   `json:"pipelines"`
	Resources          []ResourceSnapshot `json:"resources"`
	Fault              string             `json:"fault"`
}

// PipelineCounts is one pipeline with how many resources of each kind it configures.
type PipelineCounts struct {
	Pipeline string         `json:"pipeline"`
	Counts   map[string]int `json:"counts"`
}

// ResourceSnapshot is one resource row. Its times are RFC 3339, and null where it has none.
type ResourceSnapshot struct {
	Kind       string        `json:"kind"`
	Alias      string        `json:"alias"`
	AWSName    string        `json:"aws_name"`
	Identifier string        `json:"identifier"`
	LastRun    string        `json:"last_run"`
	State      string        `json:"state"`
	Started    dectlcli.Time `json:"started"`
	Ended      dectlcli.Time `json:"ended"`
	ReadAt     dectlcli.Time `json:"read_at"`
	Fault      string        `json:"fault"`
}

func (s *session) snapshot(view string) Snapshot {
	env := s.environment.Value()
	return Snapshot{
		SchemaVersion: SnapshotVersion, View: view, Environment: env.Environment, Source: env.Source, DefaultEnvironment: env.DefaultEnvironment,
		Region: env.Region, Pipelines: []PipelineCounts{}, Resources: []ResourceSnapshot{},
	}
}

// lastUsed is what the board keeps between runs: the pipeline it showed, and each resource's
// latest payload in each environment. gotermboard's display file keeps only its own keys,
// so these sit in a file of their own beside it.
type lastUsed struct {
	path     string
	Pipeline string `json:"pipeline,omitempty"`
	// Payloads is keyed by environment, pipeline, kind and alias, and an empty value is {}.
	Payloads map[string]string `json:"payloads,omitempty"`
}

const lastUsedFile = "tui-last-used.json"

func readLastUsed(dir string) *lastUsed {
	used := &lastUsed{Payloads: map[string]string{}}
	if dir == "" {
		return used
	}
	used.path = filepath.Join(dir, lastUsedFile)
	if data, err := os.ReadFile(used.path); err == nil {
		_ = json.Unmarshal(data, used)
	}
	if used.Payloads == nil {
		used.Payloads = map[string]string{}
	}
	return used
}

// keep makes change, and writes it into the file over what another board wrote since this one
// read it. The write goes to a temporary file renamed over the old one, so a board that stops
// mid-write leaves the old file whole. A board that cannot write it carries on without it.
func (u *lastUsed) keep(change func(*lastUsed)) {
	change(u)
	if u.path == "" {
		return
	}
	dir := filepath.Dir(u.path)
	latest := readLastUsed(dir)
	change(latest)
	*u = *latest
	data, err := json.MarshalIndent(latest, "", "  ")
	if err != nil {
		return
	}
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return
	}
	written, err := os.CreateTemp(dir, lastUsedFile+".*")
	if err != nil {
		return
	}
	_, err = written.Write(append(data, '\n'))
	if closeErr := written.Close(); err != nil || closeErr != nil {
		_ = os.Remove(written.Name())
		return
	}
	if err := os.Rename(written.Name(), u.path); err != nil {
		_ = os.Remove(written.Name())
	}
}

func payloadKey(env, pipeline string, r resource) string {
	return env + "/" + pipeline + "/" + r.Kind + "/" + r.Alias
}
