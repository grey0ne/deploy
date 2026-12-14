package main

import (
	"bufio"
	"bytes"
	"crypto/tls"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"strings"
	"time"
)

// SMTP with STARTTLS terminated by the proxy (a port with protocol smtp). The proxy holds the
// dialog until the client starts TLS: its own greeting, EHLO/HELO, NOOP, RSET, QUIT, STARTTLS.
// Then:
//
//   - after STARTTLS and the handshake, it opens the port stream to a node with the TLS
//     parameters in the headers, drops the node's greeting and carries the decrypted session:
//     the client starts again with EHLO (RFC 3207), so the node sees an ordinary session;
//   - at the first other command of a client without TLS, it opens the stream without TLS
//     headers, drops the node's greeting, replays the client's EHLO/HELO (its reply dropped
//     too), sends the command and carries the rest.
//
// The node never offers STARTTLS itself (it has no TLS on that port). Bytes a client sends after
// STARTTLS before the handshake are a command injection (CVE-2011-0411): the connection is
// closed.
const (
	smtpMaxLine        = 1000 // RFC 5321 text line, CRLF included
	smtpMaxPreCommands = 20
	smtpCommandTimeout = 60 * time.Second
)

var errSMTPClosed = errors.New("smtp: closed by the proxy")

func (p *Proxy) serveSMTP(conn net.Conn, port *Port, header http.Header) error {
	host := port.TLSDomain
	in := bufio.NewReaderSize(conn, smtpMaxLine)
	say := func(lines ...string) error {
		var b strings.Builder
		for _, line := range lines {
			b.WriteString(line + "\r\n")
		}
		conn.SetWriteDeadline(time.Now().Add(smtpCommandTimeout)) //nolint:errcheck
		_, err := io.WriteString(conn, b.String())
		return err
	}
	if err := say("220 " + host + " ESMTP"); err != nil {
		return err
	}
	var hello string // the client's last EHLO/HELO line
	for range smtpMaxPreCommands {
		conn.SetReadDeadline(time.Now().Add(smtpCommandTimeout)) //nolint:errcheck
		line, err := in.ReadSlice('\n')
		if errors.Is(err, bufio.ErrBufferFull) {
			say("500 5.5.2 Line too long") //nolint:errcheck
			return errSMTPClosed
		}
		if err != nil {
			return err
		}
		command := strings.TrimRight(string(line), "\r\n")
		verb, _, _ := strings.Cut(command, " ")
		switch strings.ToUpper(verb) {
		case "EHLO":
			hello = command
			err = say("250-"+host, "250-8BITMIME", "250 STARTTLS")
		case "HELO":
			hello = command
			err = say("250 " + host)
		case "NOOP", "RSET":
			err = say("250 2.0.0 OK")
		case "QUIT":
			say("221 2.0.0 Bye") //nolint:errcheck
			return nil
		case "STARTTLS":
			if in.Buffered() > 0 {
				say("554 5.5.1 Commands after STARTTLS") //nolint:errcheck
				return errSMTPClosed
			}
			if err := say("220 2.0.0 Ready to start TLS"); err != nil {
				return err
			}
			conn.SetDeadline(time.Time{}) //nolint:errcheck
			tlsConn := tls.Server(conn, p.portTLSConfig(host))
			if err := handshake(tlsConn); err != nil {
				return err
			}
			setTLSHeaders(header, tlsConn.ConnectionState())
			err := p.carry(tlsConn, tlsConn, port.Node, header, func(_ *nodeStream, fromNode *bufio.Reader) error {
				return expectReply(fromNode, "220")
			})
			if err != nil && !errors.Is(err, io.EOF) && !errors.Is(err, net.ErrClosed) {
				io.WriteString(tlsConn, "421 4.3.0 Service not available, try again later\r\n") //nolint:errcheck
			}
			return err
		default:
			if hello == "" {
				err = say("503 5.5.1 EHLO first")
				break
			}
			conn.SetDeadline(time.Time{}) //nolint:errcheck
			err := p.carry(conn, in, port.Node, header, func(stream *nodeStream, fromNode *bufio.Reader) error {
				if err := expectReply(fromNode, "220"); err != nil {
					return err
				}
				if _, err := io.WriteString(stream, hello+"\r\n"); err != nil {
					return err
				}
				if err := expectReply(fromNode, "250"); err != nil {
					return err
				}
				_, err := io.WriteString(stream, command+"\r\n")
				return err
			})
			if err != nil && !errors.Is(err, io.EOF) && !errors.Is(err, net.ErrClosed) {
				say("421 4.3.0 Service not available, try again later") //nolint:errcheck
			}
			return err
		}
		if err != nil {
			return err
		}
	}
	say("421 4.7.0 Too many commands without TLS or mail") //nolint:errcheck
	return errSMTPClosed
}

// expectReply reads one SMTP reply (its continuation lines too) and checks its code.
func expectReply(r *bufio.Reader, code string) error {
	for {
		line, err := r.ReadSlice('\n')
		if err != nil {
			return fmt.Errorf("smtp: the node's reply: %w", err)
		}
		if len(line) < 4 || !bytes.HasPrefix(line, []byte(code)) {
			return fmt.Errorf("smtp: the node replied %q, %s expected", bytes.TrimSpace(line), code)
		}
		if line[3] == ' ' || line[3] == '\r' || line[3] == '\n' {
			return nil
		}
	}
}
