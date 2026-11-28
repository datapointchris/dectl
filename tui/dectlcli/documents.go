package dectlcli

import (
	"encoding/json"
	"fmt"
	"strconv"
	"time"
)

// The resource words of dectl's grammar, as PIPELINE RESOURCE ALIAS VERB spells them.
const (
	KindGlue    = "glue"
	KindLambda  = "lambda"
	KindSfn     = "sfn"
	KindS3      = "s3"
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

// Pipeline is one pipeline of list --json: each resource by its alias, under the AWS name the
// environment resolves it to.
type Pipeline struct {
	Pipeline string                  `json:"pipeline"`
	Glue     map[string]GlueJob      `json:"glue"`
	Lambda   map[string]Lambda       `json:"lambda"`
	Sfn      map[string]StateMachine `json:"sfn"`
	S3       map[string]Bucket       `json:"s3"`
	Iceberg  map[string]IcebergTable `json:"iceberg"`
	Jenkins  *JenkinsJob             `json:"jenkins"`
	Monitor  Monitor                 `json:"monitor"`
}

// Paths is each path field of a resource, resolved to the files it names.
type Paths map[string][]string

type GlueJob struct {
	Name       string   `json:"name"`
	ScriptURIs []string `json:"script_uris"`
	Paths      Paths    `json:"paths"`
}

type Lambda struct {
	Name      string `json:"name"`
	Durable   bool   `json:"durable"`
	SourceDir string `json:"source_dir"`
	Paths     Paths  `json:"paths"`
}

type StateMachine struct {
	Name string `json:"name"`
	// DefinitionFile is empty where the machine names none, and then dectl has no plan or deploy for it.
	DefinitionFile string `json:"definition_file"`
	Paths          Paths  `json:"paths"`
}

type Bucket struct {
	Bucket string `json:"bucket"`
}

type IcebergTable struct {
	Database string `json:"database"`
	Table    string `json:"table"`
}

type JenkinsJob struct {
	JobPath string   `json:"job_path"`
	Actions []string `json:"actions"`
}

// Monitor is the resources that monitor tails, by alias.
type Monitor struct {
	Lambdas       []string `json:"lambdas"`
	StepFunctions []string `json:"step_functions"`
}

type GlueRun struct {
	ID        string `json:"id"`
	State     string `json:"state"`
	Started   Time   `json:"started"`
	Completed Time   `json:"completed"`
}

type SfnRun struct {
	Name    string `json:"name"`
	Status  string `json:"status"`
	Started Time   `json:"started"`
	Stopped Time   `json:"stopped"`
	ARN     string `json:"arn"`
}

type DurableExecution struct {
	Name    string `json:"name"`
	Status  string `json:"status"`
	Version string `json:"version"`
	Started Time   `json:"started"`
	Ended   Time   `json:"ended"`
	ARN     string `json:"arn"`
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

// Time is a moment as dectl prints one: Python's str() of a datetime, such as
// 2026-11-28 09:12:00.123000+00:00, or null where the service gave none, which reads as zero.
type Time struct{ time.Time }

// timeLayouts are the forms dectl prints. Parsing takes fractional seconds after the seconds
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
