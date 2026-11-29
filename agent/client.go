package main

import (
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"os/signal"
	"strconv"
	"syscall"
)

func connect(socket string, argv, forward []string, cwd string) (int, error) {
	conn, err := net.Dial("unix", socket)
	if err != nil {
		return 1, err
	}
	defer conn.Close()
	h := header{Argv: argv, Env: map[string]string{}, Cwd: cwd}
	h.forward(forward)
	term := stdinTerminal()
	h.Rows, h.Cols = term.size()
	if err := writeHeader(conn, h); err != nil {
		return 1, err
	}
	out := &frameWriter{w: conn}
	if term.tty {
		defer term.watch(out)()
	}
	go out.sendStdin()
	return receive(conn)
}

// forward copies the named client variables that are set into the header.
func (h *header) forward(names []string) {
	for _, name := range names {
		if value, ok := os.LookupEnv(name); ok {
			h.Env[name] = value
		}
	}
}

// terminal is the client's standard input, which may or may not be a terminal.
type terminal struct {
	fd  uintptr
	tty bool
}

func stdinTerminal() terminal {
	fd := os.Stdin.Fd()
	return terminal{fd: fd, tty: isTerminal(fd)}
}

// size is the terminal's size, or $LINES and $COLUMNS when stdin is no terminal.
func (t terminal) size() (rows, cols uint16) {
	if t.tty {
		rows, cols, _ = getSize(t.fd)
		return rows, cols
	}
	return envSize("LINES"), envSize("COLUMNS")
}

// watch puts the terminal in raw mode and forwards its size changes; the returned
// function undoes both.
func (t terminal) watch(out *frameWriter) func() {
	restore, rawErr := makeRaw(t.fd)
	resized := make(chan os.Signal, 1)
	signal.Notify(resized, syscall.SIGWINCH)
	go func() {
		for range resized {
			if rows, cols, err := getSize(t.fd); err == nil {
				_ = out.resize(rows, cols)
			}
		}
	}()
	return func() {
		signal.Stop(resized)
		if rawErr == nil {
			restore()
		}
	}
}

// sendStdin forwards keystrokes to the shell until stdin or the connection ends.
func (f *frameWriter) sendStdin() {
	buf := make([]byte, 4096)
	for {
		n, err := os.Stdin.Read(buf)
		if n > 0 && f.write(frameInput, buf[:n]) != nil {
			return
		}
		if err != nil {
			return
		}
	}
}

// receive writes the shell's output to stdout and returns its exit code.
func receive(conn net.Conn) (int, error) {
	for {
		kind, payload, err := readFrame(conn)
		if err != nil {
			return 1, connectionError(err)
		}
		switch kind {
		case frameOutput:
			if _, err := os.Stdout.Write(payload); err != nil {
				return 1, err
			}
		case frameExit:
			return decodeExit(payload), nil
		case frameError:
			return 1, fmt.Errorf("%s", payload)
		}
	}
}

func connectionError(err error) error {
	if errors.Is(err, io.EOF) || errors.Is(err, io.ErrUnexpectedEOF) {
		return errors.New("the agent closed the connection")
	}
	return err
}

func envSize(name string) uint16 {
	value, err := strconv.ParseUint(os.Getenv(name), 10, 16)
	if err != nil {
		return 0
	}
	return uint16(value)
}
