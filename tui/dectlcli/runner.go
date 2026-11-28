// Package dectlcli runs the dectl CLI and decodes what its --json verbs print. Every AWS call the
// board makes is one of these runs, so dectl stays the one owner of each.
package dectlcli

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"slices"
	"strings"
	"time"

	"github.com/datapointchris/gotermboard"
)

// ReadDeadline is how long one read may run before the board gives up on it. A write has no
// deadline of the board's, because dectl bounds each of its own waits, such as a Lambda's timeout.
const ReadDeadline = 30 * time.Second

// Runner runs dectl with the root options that dectl handed the board.
type Runner struct {
	// Program is dectl's path.
	Program string
	// Env names the environment for each command. Empty passes none, so dectl resolves its
	// config's default.
	Env string
	// EnvFromVariable says DECTL_ENV chose Env. Each command then gets it as DECTL_ENV rather than
	// --env, so dectl still reports the variable as the environment's source.
	EnvFromVariable bool
	NoInput         bool
}

// Argv is the arguments that run verb: the root options, then the verb's words.
func (r Runner) Argv(verb ...string) []string {
	var args []string
	if r.Env != "" && !r.EnvFromVariable {
		args = append(args, "--env", r.Env)
	}
	if r.NoInput {
		args = append(args, "--no-input")
	}
	return append(args, verb...)
}

// Command is dectl running verb in the background, in a session of its own. With no controlling
// terminal, a prompt such as an MFA code's fails at once rather than drawing over the board.
func (r Runner) Command(ctx context.Context, verb ...string) *exec.Cmd {
	cmd := r.HandOverCommand(ctx, verb...)
	detach(cmd)
	return cmd
}

// HandOverCommand is dectl running verb on the board's terminal, for a command the board hands
// the terminal to. Its environment holds DECTL_ENV only where the variable chose Env. A switch of
// environment drops it, so a variable the shell still holds cannot outrank the switch.
func (r Runner) HandOverCommand(ctx context.Context, verb ...string) *exec.Cmd {
	cmd := exec.CommandContext(ctx, r.Program, r.Argv(verb...)...)
	cmd.Env = slices.DeleteFunc(os.Environ(), func(kv string) bool { return strings.HasPrefix(kv, "DECTL_ENV=") })
	if r.EnvFromVariable && r.Env != "" {
		cmd.Env = append(cmd.Env, "DECTL_ENV="+r.Env)
	}
	return cmd
}

// Line is verb as a person would type it, for a message naming the command.
func (r Runner) Line(verb ...string) string {
	words := append([]string{"dectl"}, r.Argv(verb...)...)
	if r.EnvFromVariable && r.Env != "" {
		words = append([]string{"DECTL_ENV=" + r.Env}, words...)
	}
	return strings.Join(words, " ")
}

// ReadError is a read that dectl refused or that gave no answer in time. Said is the last line it
// wrote to stderr, or why it gave none.
type ReadError struct {
	Verb []string
	Said string
}

func (e *ReadError) Error() string { return e.Said }

// ShapeError is a document printed by a dectl of another version, in a shape unknown to this board.
type ShapeError struct {
	Verb []string
	Err  error
}

func (e *ShapeError) Error() string {
	return "dectl " + strings.Join(e.Verb, " ") + " printed a shape unknown to this board: " + e.Err.Error()
}

// read runs verb under ReadDeadline and decodes what it printed into into. documentOnExit is an
// exit code at which verb still prints its document, such as jenkins status on a failed build.
func (r Runner) read(ctx context.Context, into any, documentOnExit int, verb ...string) error {
	ctx, cancel := context.WithTimeout(ctx, ReadDeadline)
	defer cancel()
	cmd := r.Command(ctx, verb...)
	var stdout, stderr bytes.Buffer
	cmd.Stdout, cmd.Stderr = &stdout, &stderr
	err := cmd.Run()
	if errors.Is(ctx.Err(), context.DeadlineExceeded) {
		return &ReadError{Verb: verb, Said: fmt.Sprintf("dectl %s gave no answer in %s", strings.Join(verb, " "), ReadDeadline)}
	}
	var exit *exec.ExitError
	printed := errors.As(err, &exit) && documentOnExit != 0 && exit.ExitCode() == documentOnExit && stdout.Len() > 0
	if err != nil && !printed {
		return &ReadError{Verb: verb, Said: gotermboard.LastLine(stderr.Bytes(), err)}
	}
	if err := json.Unmarshal(stdout.Bytes(), into); err != nil {
		return &ShapeError{Verb: verb, Err: err}
	}
	return nil
}

// Version is what dectl --version prints, or why it printed nothing.
func (r Runner) Version(ctx context.Context) string {
	ctx, cancel := context.WithTimeout(ctx, ReadDeadline)
	defer cancel()
	cmd := exec.CommandContext(ctx, r.Program, "--version")
	detach(cmd)
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	out, err := cmd.Output()
	if err != nil {
		return "dectl --version failed: " + gotermboard.LastLine(stderr.Bytes(), err)
	}
	return strings.TrimSpace(string(out))
}

// Environment is env --json.
func (r Runner) Environment(ctx context.Context) (Environment, error) {
	var env Environment
	verb := []string{"env", "--json"}
	if err := r.read(ctx, &env, 0, verb...); err != nil {
		return env, err
	}
	if env.Environment == "" || env.DefaultEnvironment == "" {
		return env, &ShapeError{Verb: verb, Err: errors.New("it names no environment and no default_environment")}
	}
	return env, nil
}

// Pipelines is list --json: every pipeline in the config.
func (r Runner) Pipelines(ctx context.Context) ([]Pipeline, error) {
	var pipelines []Pipeline
	err := r.read(ctx, &pipelines, 0, "list", "--json")
	return pipelines, err
}

// Pipeline is PIPELINE list --json, which reads that pipeline's file alone, so a broken sibling
// leaves it readable.
func (r Runner) Pipeline(ctx context.Context, name string) (Pipeline, error) {
	var pipeline Pipeline
	verb := []string{name, "list", "--json"}
	if err := r.read(ctx, &pipeline, 0, verb...); err != nil {
		return pipeline, err
	}
	if pipeline.Pipeline != name {
		return pipeline, &ShapeError{Verb: verb, Err: fmt.Errorf("it names pipeline %q", pipeline.Pipeline)}
	}
	return pipeline, nil
}

// GlueRuns is glue ALIAS runs --limit N --json, newest first.
func (r Runner) GlueRuns(ctx context.Context, pipeline, alias string, limit int) ([]GlueRun, error) {
	var runs []GlueRun
	err := r.read(ctx, &runs, 0, pipeline, KindGlue, alias, "runs", "--limit", fmt.Sprint(limit), "--json")
	return runs, err
}

// SfnRuns is sfn ALIAS runs --limit N --json, newest first.
func (r Runner) SfnRuns(ctx context.Context, pipeline, alias string, limit int) ([]SfnRun, error) {
	var runs []SfnRun
	err := r.read(ctx, &runs, 0, pipeline, KindSfn, alias, "runs", "--limit", fmt.Sprint(limit), "--json")
	return runs, err
}

// DurableExecutions is lambda ALIAS executions --limit N --json, newest first.
func (r Runner) DurableExecutions(ctx context.Context, pipeline, alias string, limit int) ([]DurableExecution, error) {
	var executions []DurableExecution
	err := r.read(ctx, &executions, 0, pipeline, KindLambda, alias, "executions", "--limit", fmt.Sprint(limit), "--json")
	return executions, err
}

// IcebergSnapshots is iceberg ALIAS snapshots --limit N --json, newest first.
func (r Runner) IcebergSnapshots(ctx context.Context, pipeline, alias string, limit int) ([]IcebergSnapshot, error) {
	var snapshots []IcebergSnapshot
	err := r.read(ctx, &snapshots, 0, pipeline, KindIceberg, alias, "snapshots", "--limit", fmt.Sprint(limit), "--json")
	return snapshots, err
}

// IcebergHistory is iceberg ALIAS history --json: the table's snapshot log, oldest first.
func (r Runner) IcebergHistory(ctx context.Context, pipeline, alias string) ([]IcebergHistoryEntry, error) {
	var entries []IcebergHistoryEntry
	err := r.read(ctx, &entries, 0, pipeline, KindIceberg, alias, "history", "--json")
	return entries, err
}

// JenkinsStatus is jenkins status --json: the job's last build. It exits 3 on a build that did
// not succeed and still prints the build.
func (r Runner) JenkinsStatus(ctx context.Context, pipeline string) (JenkinsBuild, error) {
	var build JenkinsBuild
	err := r.read(ctx, &build, 3, pipeline, KindJenkins, "status", "--json")
	return build, err
}

// Payloads is KIND ALIAS payloads list --json: the resource's named payloads, by name.
func (r Runner) Payloads(ctx context.Context, pipeline, kind, alias string) ([]Payload, error) {
	var payloads []Payload
	err := r.read(ctx, &payloads, 0, pipeline, kind, alias, "payloads", "list", "--json")
	return payloads, err
}
