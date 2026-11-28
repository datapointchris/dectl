//go:build !unix

package dectlcli

import "os/exec"

// detach leaves cmd as it is where no session can be started apart from the terminal.
func detach(*exec.Cmd) {}
