//go:build unix

package dectlcli

import (
	"os/exec"
	"syscall"
)

// detach starts cmd in a session of its own, which has no controlling terminal.
func detach(cmd *exec.Cmd) {
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
}
