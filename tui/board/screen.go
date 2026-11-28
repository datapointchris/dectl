package board

import (
	"context"
	"io"
	"path/filepath"

	tea "charm.land/bubbletea/v2"
	"github.com/datapointchris/gotermboard"
	"github.com/datapointchris/gotermboard/keywrites"
	"github.com/datapointchris/gotermstyle"
)

// The tabs, in the order tab cycles them.
const (
	TabPipelines = "pipelines"
	TabResources = "resources"
)

// TabNames is every tab's name, in order.
var TabNames = []string{TabPipelines, TabResources}

// The size --once draws at where neither the environment nor a terminal gives one.
const (
	onceWidth  = 160
	onceHeight = 48
)

// Screen is the board's Bubble Tea model: the tabs, and the move to the resources tab that enter
// on a pipeline asks for.
type Screen struct {
	tabs      *gotermboard.Tabs
	pipelines *Pipelines
	resources *Resources
}

// New builds the board opening on view, or on the tab it last showed where view is empty.
func New(ctx context.Context, options Options, pal gotermstyle.Palette, view string) (*Screen, error) {
	s := newSession(ctx, options)
	resources := newResources(s)
	pipelines := &Pipelines{s: s, resources: resources}
	tabs, err := gotermboard.NewTabs([]gotermboard.Tab{
		{Name: TabPipelines, Board: pipelines},
		{Name: TabResources, Board: resources},
	}, pal, view)
	if err != nil {
		return nil, err
	}
	if options.StateDir != "" {
		tabs.RemembersDisplayIn(filepath.Join(options.StateDir, "tui-display.json"))
	}
	return &Screen{tabs: tabs, pipelines: pipelines, resources: resources}, nil
}

func (s *Screen) Init() tea.Cmd { return s.tabs.Init() }

func (s *Screen) Update(msg tea.Msg) (tea.Model, tea.Cmd) {
	if _, ok := msg.(showResources); ok {
		msg = tea.KeyPressMsg{Code: tea.KeyTab}
	}
	_, cmd := s.tabs.Update(msg)
	return s, cmd
}

func (s *Screen) View() tea.View { return s.tabs.View() }

// readsLanded tells each tab that ReadAll's reads landed outside the program's loop, so it
// draws them.
type readsLanded struct{}

// ReadAll reads every source of the tab named view once, answering each read that failed.
func (s *Screen) ReadAll(ctx context.Context, view string) error {
	read := s.resources.ReadAll
	if view == TabPipelines {
		read = s.pipelines.ReadAll
	}
	err := read(ctx)
	s.Update(readsLanded{})
	return err
}

// Print prints the tab named view once: its snapshot as JSON, or one frame.
func (s *Screen) Print(out io.Writer, view string, asJSON bool, pal gotermstyle.Palette) error {
	if view == TabPipelines {
		return gotermboard.PrintTab(out, asJSON, s.pipelines, pal, onceWidth, onceHeight)
	}
	return gotermboard.PrintTab(out, asJSON, s.resources, pal, onceWidth, onceHeight)
}

// AwaitWrites waits for every run that a key started, answering how each ended.
func (s *Screen) AwaitWrites(announce func(doing []string)) []keywrites.Ended {
	return s.resources.AwaitWrites(announce)
}
