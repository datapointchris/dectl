package dectlcli

import (
	"encoding/json"
	"fmt"
	"strconv"
	"time"
)

// The resource words of dectl's grammar whose run history the board decodes.
const (
	KindGlue    = "glue"
	KindLambda  = "lambda"
	KindSfn     = "sfn"
	KindIceberg = "iceberg"
	KindJenkins = "jenkins"
)

// Environment is env --json: the environment this run of dectl resolved, where it came from, and
// the config's defaults.
type Environment struct {
	Environment        string   `json:"environment"`
	Source             string   `json:"source"`
	DefaultEnvironment string   `json:"default_environment"`
	AccountID          string   `json:"account_id"`
	Region             string   `json:"region"`
	Environments       []string `json:"environments"`
	AWSProfile         string   `json:"aws_profile"`
}

// Pipeline is one pipeline of list --json. The board reads only its resources and its monitor.
type Pipeline struct {
	Pipeline  string     `json:"pipeline"`
	Resources []Resource `json:"resources"`
	Monitor   Monitor    `json:"monitor"`
}

// Resource is one entry of a pipeline's resources: what names it, and the verbs dectl has for it.
type Resource struct {
	Kind string `json:"kind"`
	// Alias is empty for a kind held without aliases, such as jenkins.
	Alias   string `json:"alias"`
	AWSName string `json:"aws_name"`
	// Code is the scripts, source or definition it runs.
	Code []string `json:"code"`
	// Identifier is what y copies: its ARN, its s3:// URI, or its AWS name.
	Identifier string   `json:"identifier"`
	Verbs      []string `json:"verbs"`
	// Actions are the commands the config names for it, such as a Jenkins job's.
	Actions []string `json:"actions"`
}

// Monitor is the resources that monitor tails, by alias.
type Monitor struct {
	Lambdas       []string `json:"lambdas"`
	StepFunctions []string `json:"step_functions"`
}

// Outcome is how a finished run ended, as dectl decides it from its service's states.
const (
	OutcomeSucceeded = "succeeded"
	OutcomeFailed    = "failed"
)

type GlueRun struct {
	ID       string `json:"id"`
	Status   string `json:"status"`
	Finished bool   `json:"finished"`
	Outcome  string `json:"outcome"`
	Started  Time   `json:"started"`
	Ended    Time   `json:"ended"`
}

type SfnRun struct {
	Name     string `json:"name"`
	Status   string `json:"status"`
	Finished bool   `json:"finished"`
	Outcome  string `json:"outcome"`
	Started  Time   `json:"started"`
	Ended    Time   `json:"ended"`
	ARN      string `json:"arn"`
}

type DurableExecution struct {
	Name     string `json:"name"`
	Status   string `json:"status"`
	Finished bool   `json:"finished"`
	Outcome  string `json:"outcome"`
	Version  string `json:"version"`
	Started  Time   `json:"started"`
	Ended    Time   `json:"ended"`
	ARN      string `json:"arn"`
}

type IcebergSnapshot struct {
	SnapshotID   int64  `json:"snapshot_id"`
	Timestamp    Time   `json:"timestamp"`
	Operation    string `json:"operation"`
	AddedRecords int64  `json:"added_records"`
	TotalRecords int64  `json:"total_records"`
}

type IcebergHistoryEntry struct {
	Timestamp         Time   `json:"timestamp"`
	SnapshotID        int64  `json:"snapshot_id"`
	Operation         string `json:"operation"`
	IsCurrentAncestor bool   `json:"is_current_ancestor"`
}

type JenkinsBuild struct {
	Build    string      `json:"build"`
	Number   BuildNumber `json:"number"`
	Building bool        `json:"building"`
	Result   string      `json:"result"`
	Finished bool        `json:"finished"`
	Outcome  string      `json:"outcome"`
}

type Payload struct {
	Name string `json:"name"`
	Path string `json:"path"`
}

// BuildNumber is a Jenkins build's number. dectl prints Jenkins's own, a number, or the placeholder
// it writes where Jenkins gave none.
type BuildNumber string

func (n *BuildNumber) UnmarshalJSON(b []byte) error {
	var number int64
	if err := json.Unmarshal(b, &number); err == nil {
		*n = BuildNumber(strconv.FormatInt(number, 10))
		return nil
	}
	var text string
	if err := json.Unmarshal(b, &text); err != nil {
		return fmt.Errorf("a build number is a number or a string, not %s", b)
	}
	*n = BuildNumber(text)
	return nil
}

// Time is a moment as dectl prints one: the UTC instant in ISO 8601, such as
// 2026-11-28T09:12:00.123000Z, or null where the service gave none, which reads as zero.
type Time struct{ time.Time }

// timeLayouts are the forms a dectl prints. The first two are an older dectl's, Python's str() of
// a datetime, so a board still reads one. Parsing takes fractional seconds after the seconds
// whether or not the layout names them, and a time with no offset reads as UTC.
var timeLayouts = []string{"2006-01-02 15:04:05Z07:00", "2006-01-02 15:04:05", time.RFC3339Nano}

func (t *Time) UnmarshalJSON(b []byte) error {
	if string(b) == "null" {
		return nil
	}
	var text string
	if err := json.Unmarshal(b, &text); err != nil {
		return fmt.Errorf("a time is a string, not %s", b)
	}
	for _, layout := range timeLayouts {
		if parsed, err := time.Parse(layout, text); err == nil {
			t.Time = parsed
			return nil
		}
	}
	return fmt.Errorf("%q is no time that dectl prints", text)
}

func (t Time) MarshalJSON() ([]byte, error) {
	if t.IsZero() {
		return []byte("null"), nil
	}
	return json.Marshal(t.UTC().Format(time.RFC3339))
}
