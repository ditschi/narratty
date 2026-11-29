package main

import (
	"bufio"
	"errors"
	"fmt"
	"net"
	"os"
	"os/exec"
	"os/signal"
	"strings"
	"syscall"
	"time"
)

func serve(socket, workdir string, once bool) error {
	abstract := strings.HasPrefix(socket, "@")
	if !abstract {
		_ = os.Remove(socket)
	}
	listener, err := net.Listen("unix", socket)
	if err != nil {
		return err
	}
	if !abstract {
		// The recorder runs as another user in another container.
		if err := os.Chmod(socket, 0o777); err != nil {
			return err
		}
	}
	stop := make(chan os.Signal, 1)
	signal.Notify(stop, syscall.SIGTERM, syscall.SIGINT)
	go func() {
		<-stop
		listener.Close()
	}()
	for {
		conn, err := listener.Accept()
		if err != nil {
			if errors.Is(err, net.ErrClosed) {
				return nil
			}
			return err
		}
		if once { // one connection at a time; pings do not count
			if handle(conn, workdir) {
				listener.Close()
				return nil
			}
			continue
		}
		go handle(conn, workdir)
	}
}

func mergeEnv(base []string, overrides map[string]string) []string {
	env := make([]string, 0, len(base)+len(overrides))
	for _, entry := range base {
		name, _, _ := strings.Cut(entry, "=")
		if _, replaced := overrides[name]; !replaced {
			env = append(env, entry)
		}
	}
	for name, value := range overrides {
		env = append(env, name+"="+value)
	}
	return env
}

// handle serves one connection; it reports whether a shell ran.
func handle(conn net.Conn, workdir string) bool {
	defer conn.Close()
	reader := bufio.NewReader(conn)
	out := &frameWriter{w: conn}
	h, err := readHeader(reader)
	if err != nil {
		_ = out.write(frameError, []byte(err.Error()))
		return false
	}
	if h.Ping {
		_ = out.exit(0)
		return false
	}
	if len(h.Argv) == 0 {
		_ = out.write(frameError, []byte("no command given"))
		return false
	}
	if h.Cwd == "" {
		h.Cwd = workdir
	}
	cmd, master, err := startShell(h)
	if err != nil {
		_ = out.write(frameError, []byte(err.Error()))
		return false
	}
	defer master.Close()
	shell{reader: reader, out: out, cmd: cmd, master: master}.run()
	return true
}

// startShell starts the header's command in a new pseudo-terminal and returns the
// command and the terminal's master side.
func startShell(h header) (*exec.Cmd, *os.File, error) {
	master, slave, err := openPTY()
	if err != nil {
		return nil, nil, err
	}
	_ = setSize(master, h.Rows, h.Cols)
	cmd := exec.Command(h.Argv[0], h.Argv[1:]...)
	cmd.Env = mergeEnv(os.Environ(), h.Env)
	cmd.Dir = h.Cwd
	cmd.Stdin, cmd.Stdout, cmd.Stderr = slave, slave, slave
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true, Setctty: true, Ctty: 0}
	err = cmd.Start()
	slave.Close()
	if err != nil {
		master.Close()
		return nil, nil, fmt.Errorf("cannot start %s: %v", h.Argv[0], err)
	}
	return cmd, master, nil
}

// shell is a running shell command, its pseudo-terminal and the client's connection.
type shell struct {
	reader *bufio.Reader
	out    *frameWriter
	cmd    *exec.Cmd
	master *os.File
}

// run relays between client and shell until the shell has ended, then sends its
// exit code.
func (s shell) run() {
	go s.forwardInput()
	drained := s.forwardOutput()
	_ = s.cmd.Wait()
	// Background jobs may keep the terminal open; do not wait for them for long.
	select {
	case <-drained:
	case <-time.After(300 * time.Millisecond):
		_ = s.master.SetReadDeadline(time.Now())
		<-drained
	}
	_ = s.out.exit(exitCode(s.cmd.ProcessState))
}

// forwardInput passes keystrokes and size changes from the client to the shell.
func (s shell) forwardInput() {
	for {
		kind, payload, err := readFrame(s.reader)
		if err != nil { // the client went away: hang up like a closed terminal
			_ = syscall.Kill(-s.cmd.Process.Pid, syscall.SIGHUP)
			return
		}
		switch kind {
		case frameInput:
			_, _ = s.master.Write(payload)
		case frameResize:
			if rows, cols, ok := decodeResize(payload); ok {
				_ = setSize(s.master, rows, cols)
			}
		}
	}
}

// forwardOutput passes the terminal's output to the client; the channel closes
// once every process has closed the terminal or the client is gone.
func (s shell) forwardOutput() <-chan struct{} {
	drained := make(chan struct{})
	go func() {
		defer close(drained)
		buf := make([]byte, 32*1024)
		for {
			n, err := s.master.Read(buf)
			if n > 0 && s.out.write(frameOutput, buf[:n]) != nil {
				return
			}
			if err != nil { // EIO once every process has closed the terminal
				return
			}
		}
	}()
	return drained
}

func exitCode(state *os.ProcessState) int {
	if status, ok := state.Sys().(syscall.WaitStatus); ok && status.Signaled() {
		return 128 + int(status.Signal())
	}
	return state.ExitCode()
}

func pingOnce(socket string) error {
	conn, err := net.DialTimeout("unix", socket, time.Second)
	if err != nil {
		return err
	}
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(2 * time.Second))
	if err := writeHeader(conn, header{Ping: true}); err != nil {
		return err
	}
	kind, payload, err := readFrame(conn)
	if err != nil {
		return err
	}
	if kind != frameExit || decodeExit(payload) != 0 {
		return errors.New("unexpected answer")
	}
	return nil
}
