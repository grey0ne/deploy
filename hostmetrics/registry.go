package main

import (
	"bufio"
	"io"
	"math"
	"slices"
	"strconv"
	"strings"
)

// Metric types of the text format.
const (
	counter = "counter"
	gauge   = "gauge"
)

type sample struct {
	labels []string // name, value, name, value, …
	value  float64
}

type family struct {
	name, typ, help string
	samples         []sample
}

// registry collects the samples of one scrape and writes them in the Prometheus text format.
type registry struct {
	families map[string]*family
}

func newRegistry() *registry { return &registry{families: map[string]*family{}} }

// add appends a sample; labels are name/value pairs. The first call of a family sets its type
// and help.
func (r *registry) add(name, typ, help string, value float64, labels ...string) {
	f, ok := r.families[name]
	if !ok {
		f = &family{name: name, typ: typ, help: help}
		r.families[name] = f
	}
	f.samples = append(f.samples, sample{labels: labels, value: value})
}

// write outputs the families sorted by name, each with # HELP and # TYPE.
func (r *registry) write(w io.Writer) error {
	names := make([]string, 0, len(r.families))
	for name := range r.families {
		names = append(names, name)
	}
	slices.Sort(names)
	bw := bufio.NewWriter(w)
	for _, name := range names {
		f := r.families[name]
		bw.WriteString("# HELP " + name + " " + escapeHelp(f.help) + "\n")
		bw.WriteString("# TYPE " + name + " " + f.typ + "\n")
		for _, s := range f.samples {
			bw.WriteString(name)
			if len(s.labels) > 0 {
				bw.WriteByte('{')
				for i := 0; i+1 < len(s.labels); i += 2 {
					if i > 0 {
						bw.WriteByte(',')
					}
					bw.WriteString(s.labels[i] + `="` + escapeLabel(s.labels[i+1]) + `"`)
				}
				bw.WriteByte('}')
			}
			bw.WriteString(" " + formatValue(s.value) + "\n")
		}
	}
	return bw.Flush()
}

var (
	labelEscaper = strings.NewReplacer(`\`, `\\`, `"`, `\"`, "\n", `\n`)
	helpEscaper  = strings.NewReplacer(`\`, `\\`, "\n", `\n`)
)

func escapeLabel(s string) string { return labelEscaper.Replace(s) }
func escapeHelp(s string) string  { return helpEscaper.Replace(s) }

func formatValue(v float64) string {
	switch {
	case math.IsNaN(v):
		return "NaN"
	case math.IsInf(v, 1):
		return "+Inf"
	case math.IsInf(v, -1):
		return "-Inf"
	case v == math.Trunc(v) && math.Abs(v) < 1e15:
		return strconv.FormatInt(int64(v), 10)
	case math.Abs(v) >= 1e-4 && math.Abs(v) < 1e15:
		return strconv.FormatFloat(v, 'f', -1, 64)
	}
	return strconv.FormatFloat(v, 'g', -1, 64)
}
